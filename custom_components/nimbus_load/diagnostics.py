"""Diagnostics platform for Nimbus.

Lets a household attach a real, structured dump to a bug report (Settings ->
Devices & Services -> Nimbus -> the three-dot menu -> Download diagnostics)
instead of copy-pasting entity states by hand -- this is exactly how several
real Nimbus bugs this project has fixed were actually found and reported
(e.g. the 2026-08-15 stale-persisted-model crash, the 2026-08-22 wizard-skip
gap Mark Purcell hit on his own fresh install).

2026-08-24, direct household + Mark Purcell instruction, after a full
session of real investigation repeatedly blocked on "please paste
sensor.X's attributes" round trips: "diagnostics must have everything in
it incl pre-set values" / "get more data into the diagnostic file so we
can actually understand the reason its making decisions rather than just
speculation without any data to backup." This file used to deliberately
EXCLUDE the Solver's own config values (capacity, max charge/discharge,
costs, risk_aversion -- none of it lived in entry.options at all, only on
live number.nimbus_solver_* entities, so it was invisible here) and every
forecast array (explicitly reasoned as "already visible on the entity
itself, and would bloat this dump"). Both exclusions are gone: this is a
downloaded debug file, not a live HA entity attribute subject to the
16384-byte recorder limit -- there's no real reason to hold data back
from it. A live entity's own forecast also keeps moving (every solve
cycle), so "already visible on the entity" was never actually true for a
diagnostics dump investigated any time after it was generated -- this
file is a genuine snapshot precisely because the entity isn't.

TO_REDACT is deliberately empty, not omitted -- Nimbus has no external
service credentials, API keys, or tokens anywhere in its config (confirmed
throughout quality_scale.yaml's own reauthentication-flow/inject-websession
exemptions: it reads local HA sensor states only). Entity IDs are left
unredacted on purpose, matching the standard HA convention for this class
of integration -- they're needed for real debugging and aren't secrets.
Kept as an explicit empty tuple (not skipping async_redact_data entirely)
so a future config field that IS sensitive flows through the redaction
path automatically rather than needing this file retrofitted.

One exception (#2681): another integration can put a person's email in an
entity's id and friendly name, and this dump copies entity ids and names. So
the whole dump is scrubbed of email addresses and their entity-id form
(`scrub_emails`); the stored config keeps the real values.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from . import availability, load_run_state, settings_history
from .const import (
    CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
    CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
    CONF_BATTERY_PARTICIPANT_CHARGE_LIMIT_ENTITY,
    CONF_BATTERY_PARTICIPANT_SOC_SENSOR,
    DOMAIN,
    SUBENTRY_TYPE_BATTERY_PARTICIPANT,
    SUBENTRY_TYPE_CONTROLLABLE_LOAD,
)
from .coordinator import NimbusConfigEntry
from .solver_inputs import ev_availability

TO_REDACT: tuple[str, ...] = ()

#: An email address, as another integration may put one in an entity's name (#2681).
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _slug(text: str) -> str:
    """The form Home Assistant gives a name inside an entity id.

    A plain-ASCII stand-in for Home Assistant's own `slugify`: exact for an
    ASCII address (the case #2681 fixes); a non-ASCII local part would be
    transliterated differently by Home Assistant and not matched here."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def scrub_emails(payload: Any, extra_text: tuple[str, ...] = ()) -> Any:
    """`payload` with every email address, and its entity-id form, replaced (#2681).

    Nimbus holds no secrets of its own (TO_REDACT stays empty), but another integration
    can put a person's email in an entity's id and friendly name, and the dump copies
    entity ids and names. The addresses are found in the payload itself and in
    `extra_text` (every entity's friendly name on the install), so an entity id is
    caught even where no name in the dump shows the address. Only the written-out dump
    changes; stored config, matching and state keep the real values."""
    found: set[str] = set()

    def walk(o: Any) -> None:
        if isinstance(o, str):
            found.update(_EMAIL.findall(o))
        elif isinstance(o, dict):
            for k, v in o.items():
                walk(k)
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)

    walk(payload)
    for text in extra_text:
        found.update(_EMAIL.findall(text))
    pairs = sorted(
        {(e, "<email redacted>") for e in found}
        | {(_slug(e), "email_redacted") for e in found if _slug(e)},
        key=lambda pr: -len(pr[0]),
    )
    if not pairs:
        return payload

    def clean(o: Any) -> Any:
        if isinstance(o, str):
            for old, new in pairs:
                o = o.replace(old, new)
            return o
        if isinstance(o, dict):
            return {clean(k): clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if isinstance(o, tuple):
            return tuple(clean(v) for v in o)
        return o

    return clean(payload)


_SOLVER_ENTITY_ID = "sensor.nimbus_solver_battery_forecast"
_HOUSEHOLD_LOAD_ENTITY_ID = "sensor.nimbus_household_load_total_forecast"
_SOLVER_CONFIG_ENTITY_ID = "sensor.nimbus_solver_config"
# nimbus issue #496: the flex family and the offer curve. The two
# parents are read by fixed id (they are hub-level singletons, like the
# three above); the flex SIGNAL children are not -- see
# _flex_diagnostics() for why those go through the entity registry.
_FLEX_REPORT_ENTITY_ID = "sensor.nimbus_flex_report"
_FLEX_SIGNALS_ENTITY_ID = "sensor.nimbus_flex_signals"
_OFFER_CURVE_ENTITY_ID = "sensor.nimbus_offer_curve"
# nimbus issue #496's third diagnostics criterion, "the last record
# (sub-issue 6)" -- unblocked by #495's own emitter.
_FLEX_TELEMETRY_ENTITY_ID = "sensor.nimbus_flex_telemetry"
#: Solar Lab's own forecast (#2731).
_SOLAR_FORECASTER_ENTITY_ID = "sensor.nimbus_solar_forecast"


async def _controllable_load_diagnostics(
    hass: HomeAssistant, entry: NimbusConfigEntry, subentry_id: str
) -> dict[str, Any]:
    """nimbus issue #623 (Mark Purcell, real finding: reconfiguring the
    Hot Water Heat Pump had to reconstruct its current values from notes
    and entity attributes, because a controllable_load subentry has no
    forecast coordinator and was therefore entirely absent from this
    dump). The full persisted LoadRunState -- commanded state, hold,
    activations, delivered today, thermal rates, and the last-published
    plan_forecast -- IS this load's own durable, inspectable state, the
    same store NimbusControllableLoadStateSensor's own attributes read
    from (sensor.py). Reads the SAME Store apply_commanded_state_guard()
    writes to. A load that's never been solved yet (subentry just
    created) reads back LoadRunStateStore's own honest all-defaults
    fresh state, not a crash."""
    store = load_run_state.LoadRunStateStore(
        store=Store(hass, 1, f"{DOMAIN}_{entry.entry_id}_load_run_state")
    )
    state = await store.async_read(subentry_id)
    return state.to_dict()


def _battery_participant_diagnostics(
    hass: HomeAssistant, data: dict[str, Any]
) -> dict[str, Any]:
    """nimbus issue #623: a battery_participant subentry has no
    persisted store the way a controllable_load does (build_extra_
    batteries() in solver_writer.py reads its soc_sensor/available_
    entity fresh from hass.states every solve, nothing durable) -- so
    "the last resolved availability/SoC the solve used" means reading
    those same two live entities the same way, right here. Deliberately
    NOT a duplicate of build_extra_batteries()'s own full BatteryConfig
    resolution (capacity clamping, departure-deadline period resolution,
    shared-charger grouping) -- this is a diagnostic read-out of the raw
    inputs a support request needs to see, not a second copy of the LP
    config builder to keep in sync with the real one."""
    soc_sensor = data.get(CONF_BATTERY_PARTICIPANT_SOC_SENSOR)
    soc_state = hass.states.get(soc_sensor) if soc_sensor else None
    available_entity = data.get(CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY)
    available_state = hass.states.get(available_entity) if available_entity else None
    charge_limit_entity = data.get(CONF_BATTERY_PARTICIPANT_CHARGE_LIMIT_ENTITY)
    charge_limit_state = (
        hass.states.get(charge_limit_entity) if charge_limit_entity else None
    )
    live: dict[str, Any] = {
        "soc_sensor": soc_sensor,
        "soc_sensor_state": soc_state.state if soc_state else None,
        "available_entity": available_entity,
        "available_entity_state": available_state.state if available_state else None,
        # Same resolution build_extra_batteries() itself uses: no entity
        # configured -> always available; otherwise one of its available
        # states (availability.py), anything else not available.
        "available": (
            True
            if not available_entity
            else available_state is not None
            and availability.is_available(
                available_state.state,
                availability.available_states(
                    available_entity,
                    data.get(CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES),
                ),
            )
        ),
        "charge_limit_entity": charge_limit_entity,
        "charge_limit_entity_state": (
            charge_limit_state.state if charge_limit_state else None
        ),
    }
    # #2652: only for a participant that uses the charger model, so every
    # other participant's read-out is unchanged.
    if ev_availability.model_configured(data):
        live["ev_availability"] = _ev_availability_diagnostics(hass, data)
    return live


def _ev_availability_diagnostics(
    hass: HomeAssistant, data: dict[str, Any]
) -> dict[str, Any]:
    """#2652: where the plan reads this car to be right now, from the same
    reader and the same model the solve uses, over one period starting now
    (the per-period limits belong to a solve's own periods)."""
    from . import solver_shared

    now = solver_shared._local(datetime.now(UTC))
    reading = ev_availability.read(data, hass.states.get, now)
    settings = ev_availability.settings_from(data)
    schedule = ev_availability.schedule(settings, reading, [now])
    return {
        "state": schedule.state,
        "charge_limit_now_kw": schedule.charge_kw[0],
        "discharge_limit_now_kw": schedule.discharge_kw[0],
        "main_charger_assumed_from": (
            schedule.main_charger_from.isoformat()
            if schedule.main_charger_from
            else None
        ),
        "plugged_only_window": (
            [moment.isoformat() for moment in schedule.window]
            if schedule.window
            else None
        ),
        "session_budget_kwh": reading.session_budget_kwh,
        "session_discharged_kwh": reading.session_discharged_kwh,
        "session_budget_left_kwh": schedule.budget_left_kwh,
        "entity_states": {
            entity_id: getattr(hass.states.get(entity_id), "state", None)
            for entity_id, _reader in ev_availability.watch_readers(data)
        },
    }


def _solver_config_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """The Solver's own FULL resolved config -- every field
    _SOLVER_ALL_KEYS covers (sensor.py's own NimbusSolverConfigSensor),
    battery capacity/min-max SoC/efficiency/costs/salvage/degradation
    cost/P2P bonus blocks/network fee schedule/risk_aversion, ALL of it,
    not a curated subset.

    Reads the bridge sensor's own live attributes directly rather than
    re-deriving anything -- that sensor's own _resolve() already handles
    "read the live number.nimbus_solver_* entity if this key is
    dashboard-adjustable, otherwise read entry.options" per field, which
    is exactly the logic that would otherwise have to be duplicated
    here. Genuinely unconfigured (Solver settings wizard never run) ->
    an honest {"configured": False}, not a crash -- same convention as
    _solver_diagnostics() below.
    """
    state = hass.states.get(_SOLVER_CONFIG_ENTITY_ID)
    if state is None:
        return {"configured": False}
    return {"configured": True, "native_value": state.state, **dict(state.attributes)}


def _solver_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """Health-at-a-glance for the Solver PLUS its full real plan (both
    the standalone cron/HAOS-add-on path and the native in-process
    runtime push the exact same two entities, so this works identically
    either way) -- added 2026-08-23 in direct response to Mark Purcell
    asking for exactly this to debug a real solver crash/flatline he
    hit on his own install (nimbus issue #63). The Solver has no
    in-memory Python object this file could reach into
    (solver_runtime.py's own async_run_solve() returns a bare
    True/False and keeps nothing else) -- its only durable, inspectable
    state IS these two live HA entities, so reading them directly is
    the correct source of truth, not a workaround.

    Includes each entity's own full `forecast` array as of 2026-08-24
    (previously excluded -- see this module's own top docstring for
    why that reasoning didn't hold up). Neither entity existing yet
    (Solver settings never configured, or the very first cycle hasn't
    run) resolves to `None`, not a crash.

    2026-08-25 (nimbus issue #116, Mark Purcell): this used to hand-pick
    a curated subset of solver_attrs by name. That allowlist genuinely
    stopped tracking solver_writer.py's own output -- `cost_breakdown`
    (v0.82 #149) and `load_forecast_source_used` (v0.83 #148) both landed
    correctly on the real live entity but stayed `null` here because
    nobody remembered to add their names to this list too, producing a
    real false-negative: a diagnostic reader would see `null` on a field
    the changelog says shipped and reasonably conclude the fix hadn't
    landed. Fixed by spreading the entity's ENTIRE real attribute dict in
    first, so any current or future attribute solver_writer.py publishes
    is automatically visible here with zero maintenance -- this closes
    the whole class of bug, not just these two fields. The two explicit
    keys below stay as deliberate overrides layered on top of the spread
    (not a replacement for it): they merge in the household-load
    entity's own copy when the solver entity itself is missing or
    doesn't have that attribute, which a blind spread of solver_attrs
    alone can't express.
    """
    from . import solver_plan, solver_shared

    solver_state = hass.states.get(_SOLVER_ENTITY_ID)
    load_state = hass.states.get(_HOUSEHOLD_LOAD_ENTITY_ID)
    # nimbus #1797: this install's own plan, as this process last posted it,
    # before the state machine -- where another install's mirrored entity
    # can overwrite the id (devhub carries production's plan there).
    # Only a post made into THIS Home Assistant: the cache is process-wide.
    posted = (
        solver_shared.last_posted(_SOLVER_ENTITY_ID)
        if solver_shared.NATIVE.hass is hass
        else None
    )
    if solver_state is None and load_state is None and posted is None:
        return {"configured": False}

    if posted is not None:
        plan_state, solver_attrs = posted[0], posted[1]
        plan_source = "this_install"
    else:
        plan_state = solver_state.state if solver_state else None
        solver_attrs = solver_state.attributes if solver_state else {}
        plan_source = "state_machine"
    load_attrs = load_state.attributes if load_state else {}
    return {
        "configured": True,
        "entity_found": solver_state is not None or posted is not None,
        "state": plan_state,
        "plan_source": plan_source,
        # nimbus #2684: the shadow prices per constraint and per battery.
        # In full here: every binding constraint, and each battery's value
        # of stored energy for every period (too large for an attribute).
        # Only beside this install's own plan, never another's.
        **(
            solver_shared.diagnostics_extras(_SOLVER_ENTITY_ID)
            if posted is not None
            else {}
        ),
        **dict(solver_attrs),
        # Real, direct answer to "is my load forecast actually feeding
        # the solver, or silently falling back to something wrong" --
        # the exact question nimbus issue #66 was about. Explicit
        # overrides (not covered by the spread above): fall back to the
        # household-load entity's own copy when the solver entity is
        # missing or doesn't carry this attribute.
        "load_forecast_source_error": load_attrs.get("load_forecast_source_error")
        or solver_attrs.get("load_forecast_source_error"),
        "load_failed_entities": load_attrs.get("failed_load_entities")
        or solver_attrs.get("failed_load_entities"),
        # Full real plan, not a slice or a summary -- see module
        # docstring: this is a snapshot, the live entity keeps moving.
        "forecast": solver_attrs.get("forecast", []),
        "household_load_forecast": load_attrs.get("forecast", []),
        # nimbus #1654 step 1: the Hold check's verdicts counted per local
        # day of this process's solves (empty for another install's plan).
        "hold_check_daily_counts": (
            solver_plan.hold_check_daily_counts() if posted is not None else {}
        ),
    }


def _flex_diagnostics(hass: HomeAssistant, entry: NimbusConfigEntry) -> dict[str, Any]:
    """The flex family, for nimbus issue #496's diagnostics criterion.

    Two different shapes, because the two sensors are built differently
    and a single approach captures nothing for one of them:

    - **`sensor.nimbus_flex_report`** carries its whole payload as
      attributes (`offered_*`, `realised_*`, `envelope_curtailment_kwh`,
      `price_response_curve`), so its entire dict is spread in the same
      way `_solver_diagnostics()` does. Deliberately a spread and not an
      allowlist: nimbus issue #116 is exactly the bug where a curated
      list here stopped tracking `solver_writer.py`'s real output and two
      shipped fields read `null` in diagnostics while live on the entity,
      which reads as "the fix didn't land".
    - **`sensor.nimbus_flex_signals`** carries **both**: a real parent
      payload AND flattened children, so it needs both mechanisms.
      `publish_flex_signals()` posts ten scalars (all covered by
      `FLATTENED_ATTRS_FLEX`) plus `battery_signals`, `load_signals` and
      `generated_at`, which are NOT flattened anywhere. This docstring
      previously claimed the parent held "no payload attributes at all";
      that was measured wrong, and for as long as it stood those three
      fields were silently absent from every dump (nimbus issue #1141 --
      the #116 failure class again, relocated to the seam between the two
      mechanisms rather than living inside either). So the parent's own
      attributes are spread here, minus the keys already flattened, and
      the children are still resolved individually below.

    The children are resolved through the **entity registry by
    unique_id**, never by building `sensor.nimbus_flex_<suffix>` as a
    string. Same reasoning Mark Purcell gave on #768 for the controllable
    load's power sensor: a name-built id works on the install it was
    written on and breaks wherever HA has suffixed the entity_id after a
    collision -- which is precisely the situation on any install carrying
    duplicate Nimbus entities. The suffix list comes from
    `sensor_flattened.FLATTENED_ATTRS_FLEX` itself rather than being
    retyped here, so a new flex signal appears in diagnostics with no
    maintenance.
    """
    from homeassistant.helpers import entity_registry as er

    from . import sensor_flattened

    report_state = hass.states.get(_FLEX_REPORT_ENTITY_ID)
    signals_state = hass.states.get(_FLEX_SIGNALS_ENTITY_ID)
    registry = er.async_get(hass)

    # The signals parent's own payload, minus whatever already has a
    # flattened child of its own (nimbus issue #1141). The exclusion is
    # DERIVED from FLATTENED_ATTRS_FLEX rather than hand-listed, so it
    # cannot drift out of step with the flattening the way #116's curated
    # allowlist did -- add a flattened row and it drops out of here for
    # free; add a new parent-only field and it appears here for free.
    _flattened_keys = {
        spec.source_key for spec in sensor_flattened.FLATTENED_ATTRS_FLEX
    }
    signals_payload: dict[str, Any] = (
        {
            key: value
            for key, value in signals_state.attributes.items()
            if key not in _flattened_keys
        }
        if signals_state is not None
        else {}
    )

    signals: dict[str, Any] = {}
    for spec in sensor_flattened.FLATTENED_ATTRS_FLEX:
        unique_id = f"{entry.entry_id}_nimbus_flex_{spec.entity_id_suffix}"
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        if entity_id is None:
            signals[spec.entity_id_suffix] = None
            continue
        state = hass.states.get(entity_id)
        signals[spec.entity_id_suffix] = {
            "entity_id": entity_id,
            "state": state.state if state is not None else None,
        }

    return {
        # Spread first, so a payload key can never shadow a structural one
        # below even if publish_flex_signals() ever posts a colliding name.
        **signals_payload,
        "report_entity_found": report_state is not None,
        "report_state": report_state.state if report_state is not None else None,
        # Full spread, see docstring -- never an allowlist.
        "report": dict(report_state.attributes) if report_state is not None else None,
        "signals_entity_found": signals_state is not None,
        "signals_state": signals_state.state if signals_state is not None else None,
        "signals": signals,
    }


def _offer_curve_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """The offer curve, for the same #496 criterion -- this is where the
    sweep timings and the ranging output actually live.

    `sweep_seconds` is already published on this entity, so the "sweep
    timings" half of that criterion needs no new computation, only
    surfacing. `import_curve`/`export_curve`/`price_limits` come along in
    the same spread, which is what makes a degenerate or empty curve
    visible in a dump rather than only on a dashboard.

    Absent when the offer curve is switched off (it is opt-in, #494), so
    a missing entity resolves to `enabled: False` rather than a crash or
    a silently empty block.
    """
    state = hass.states.get(_OFFER_CURVE_ENTITY_ID)
    if state is None:
        return {"enabled": False}
    return {
        "enabled": True,
        "state": state.state,
        **dict(state.attributes),
    }


def _flex_telemetry_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """The last emitted `nem-flex-telemetry` record -- nimbus issue #496's
    third diagnostics criterion, *"Diagnostics contain the last emitted
    record and it validates against schema v2.0"*.

    The record is dumped VERBATIM, as the single nested `record` object the
    sensor carries. Not spread, not filtered, not re-ordered: the criterion
    is that what lands in a dump validates, and the only way to be sure of
    that is for the dump to hold the same closed object the schema test
    validates (`additionalProperties: false` means any reshaping here could
    invalidate a record that was perfectly valid on the entity).

    `enabled: False` when the entity does not exist -- the switch is off by
    default (#496), so an absent record is the normal state and not a
    fault, same posture as `_offer_curve_diagnostics()` above.
    """
    state = hass.states.get(_FLEX_TELEMETRY_ENTITY_ID)
    if state is None:
        return {"enabled": False}
    record = state.attributes.get("record")
    return {
        "enabled": True,
        "interval_start_utc": state.state,
        "record": record if isinstance(record, dict) else None,
        "clamped_fields": list(state.attributes.get("clamped_fields") or []),
        "generated_at": state.attributes.get("generated_at"),
        "nimbus_version": state.attributes.get("nimbus_version"),
    }


def _solar_forecaster_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """Solar Lab's own forecast: its rows, today and day totals as the card
    shows them, and the plan days the Solver's solar forecast does not reach.
    #2731: whether a day's total matches the curve could not be checked from a
    download without them. `enabled: False` while the forecaster is off."""
    import sys

    module = sys.modules.get(f"{__package__}.solver_inputs.solar") or sys.modules.get(
        "solver_inputs.solar"
    )
    try:
        days = list(module.days_without_solar()) if module is not None else []
    except Exception:  # noqa: BLE001 - a diagnostics read must never fail
        days = []
    state = hass.states.get(_SOLAR_FORECASTER_ENTITY_ID)
    if state is None:
        return {"enabled": False, "days_without_solar": days}
    return {
        "enabled": True,
        "state": state.state,
        **dict(state.attributes),
        "days_without_solar": days,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: NimbusConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Nimbus hub config entry.

    nimbus issue #623 (Mark Purcell, real finding on his own six-
    subentry install): this used to iterate `entry.runtime_data` (the
    forecast coordinators) directly, so `controllable_load`, `battery_
    participant`, `power_source`, `pv_string`, and `battery_tower`
    subentries -- every one of which has no forecast coordinator --
    never appeared at all. Now iterates `entry.subentries.values()`
    directly (every real subentry, regardless of type), and attaches a
    `coordinator` block only where `runtime_data` actually has one for
    that id -- byte-identical output for the two coordinator-backed
    types (`load`/`power_signal`), a real one for every other type
    instead of total silence."""
    # An entry that is reloading (or failed to load) has no runtime_data;
    # its settings and subentries are still worth reporting (29 Oct 2026:
    # a download during a reload returned a server error).
    coordinators = getattr(entry, "runtime_data", None) or {}

    subentries: list[dict[str, Any]] = []
    for subentry_id, subentry in entry.subentries.items():
        entry_diag: dict[str, Any] = {
            "subentry_id": subentry_id,
            "subentry_type": subentry.subentry_type,
            "title": subentry.title,
            "config": async_redact_data(dict(subentry.data), TO_REDACT),
        }
        coordinator = coordinators.get(subentry_id)
        if coordinator is not None:
            data = coordinator.data or {}
            # Full real forecast array, not just point-count/first/last
            # time (2026-08-24 -- see this module's own top docstring
            # for why the earlier "already visible on the entity, would
            # bloat this dump" exclusion didn't hold up). first/last
            # time kept alongside the full array as a cheap, still-
            # useful at-a-glance summary.
            forecast = data.get("forecast") or []
            entry_diag["coordinator"] = {
                "last_update_success": coordinator.last_update_success,
                "mode": data.get("mode"),
                "trained_at": data.get("trained_at"),
                "training_points": data.get("training_points"),
                "model_type": data.get("model_type"),
                "near_model_type": data.get("near_model_type"),
                "validation_mae": data.get("validation_mae"),
                "validation_mase": data.get("validation_mase"),
                "forecast_point_count": len(forecast),
                "forecast_first_time": forecast[0]["time"] if forecast else None,
                "forecast_last_time": forecast[-1]["time"] if forecast else None,
                "forecast": forecast,
            }
        elif subentry.subentry_type == SUBENTRY_TYPE_CONTROLLABLE_LOAD:
            entry_diag["load_run_state"] = await _controllable_load_diagnostics(
                hass, entry, subentry_id
            )
        elif subentry.subentry_type == SUBENTRY_TYPE_BATTERY_PARTICIPANT:
            entry_diag["live_resolution"] = _battery_participant_diagnostics(
                hass, subentry.data
            )
        subentries.append(entry_diag)

    names: tuple[str, ...] = ()
    all_states = getattr(hass.states, "async_all", None)
    if all_states is not None:
        names = tuple(
            str(st.attributes.get("friendly_name", "")) for st in all_states()
        )
    return scrub_emails(
        {
            "entry": {
                "title": entry.title,
                "options": async_redact_data(dict(entry.options), TO_REDACT),
                # nimbus issue #2656: every dated setting change, newest last.
                "settings_history": await settings_history.async_load(
                    hass, entry.entry_id
                ),
            },
            "subentries": subentries,
            "solver": _solver_diagnostics(hass),
            "solver_config": _solver_config_diagnostics(hass),
            # nimbus issue #496's diagnostics criterion, now in all three of
            # its parts: the flex family's own payload and ranging/degeneracy
            # flags, the offer curve's sweep timings, and -- since #495's
            # emitter landed -- the last emitted telemetry record itself.
            "flex": _flex_diagnostics(hass, entry),
            "offer_curve": _offer_curve_diagnostics(hass),
            "flex_telemetry": _flex_telemetry_diagnostics(hass),
            "solar_forecaster": _solar_forecaster_diagnostics(hass),
        },
        names,
    )
