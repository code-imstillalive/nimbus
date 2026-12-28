"""nimbus_load.retrain -- force an immediate retrain of one or more load/
power-signal coordinators, without waiting for the daily scheduled retrain
(coordinator.py's own async_track_time_change(hour=CONF_RETRAIN_HOUR_LOCAL,
...) wiring).

Nimbus issue #195 (Mark Purcell): every PR that changes anything upstream
of the trained model -- feature engineering, damping, seasonal-blend
construction, the candidate-model set, the validation split -- is only
actually live on an install after that install's own next scheduled
retrain hour. Verifying a fix landed correctly (or wanting to fold in the
latest training window without waiting) previously meant either waiting
up to 24h, or deleting the persisted .pkl and restarting HA to force the
"nothing on disk yet" bootstrap path -- invasive, and easy to get wrong.

Registered once, hub-level, from __init__.py's async_setup_entry (guarded
by hass.services.has_service() so a second hub setup/reload doesn't try
to register it twice) -- matching this file's own established pattern for
other logically-hub-wide things done from async_setup_entry (see
frontend.async_register_frontend / health.install_log_buffer_handler()
in __init__.py, both idempotent for the same reason).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from . import report_helper, solver_runtime
from .const import (
    CONF_CONTROLLABLE_LOAD_KIND,
    CONF_CONTROLLABLE_LOAD_NAME,
    CONF_CONTROLLABLE_LOAD_POWER_SENSOR,
    CONF_DEFERRABLE_DONE_ENTITY,
    CONF_DEFERRABLE_VALUE_PER_KWH_ENTITY,
    CONF_THERMAL_TEMPERATURE_ENTITY,
    DOMAIN,
    SUBENTRY_TYPE_CONTROLLABLE_LOAD,
)
from .coordinator import NimbusCoordinator

# Reused, not reimplemented -- nimbus issue #809 (Mark Purcell): the
# controllable_load wizard (flows/controllable_load_subentry.py) is a
# multi-field, config_subentries-based UI that this project has already
# found, live and repeatedly, to be fragile in ways that cost real
# household time to diagnose: a "+ Add" tap that looks identical to
# "Reconfigure" silently creating a duplicate load instead of editing the
# existing one, and optional NumberSelector fields that read as filled in
# the form but did not actually persist (both confirmed live migrating
# Mark's own "Hot Water Heat Pump" load to kind=thermal, 2026-09-13).
# Importing this schema builder directly -- rather than redefining the
# ~25 controllable-load fields a second time here -- guarantees the
# service accepts and validates EXACTLY what the wizard does, with zero
# risk of the two drifting apart, and gives MCP/automation callers (and
# `ha_call_service`) a single, atomic, single-shot alternative: one call
# either fully succeeds (and the response echoes back exactly what was
# persisted, for immediate verification) or raises, with no multi-step
# form state to silently lose a field in.
from .flows.controllable_load_subentry import _schema as _controllable_load_schema

_LOGGER = logging.getLogger(__name__)

SERVICE_RETRAIN = "retrain"

# nimbus issue #232 (Mark Purcell): "Simplest, don't use cron, use a
# service call to run optimisation." Direct response to the whole class
# of cron-phase-alignment problems #244/#247/#251 were built to
# mitigate -- rather than guessing when a real settlement tick is likely
# to have landed and waiting a bounded amount, an automation that
# genuinely watches the real price sensor's own state change can call
# this the instant a tick actually arrives, with zero guessing at all.
# Doesn't replace the periodic timer (a household still wants a solve
# even on a period with no price change, e.g. a real SoC/load update) --
# this is purely additive, an on-demand trigger alongside it.
SERVICE_SOLVE_NOW = "solve_now"

# nimbus issue #316 (Mark Purcell): the built-in scoring path only ever
# scores "yesterday", from a once-a-day scheduled tick that has no
# operator-facing knob. When the scorer silently freezes (issue #312),
# the IV&V feedback loop is "wait for midnight, hope it recovers,
# otherwise wait another 24 h." Splitting the scoring engine from the
# scheduling policy lets any caller -- Developer Tools UI, a diagnostic
# automation, a fixture-based regression test -- score any real
# historical window on demand, without touching the daily scorer's
# own semantics or timing.
SERVICE_COMPUTE_QUALITY_REPORT = "compute_quality_report"

# nimbus issue #1120: compute_quality_report() scores a window correctly
# and RETURNS it, writing nothing back -- so a day frozen under a
# superseded scoring formula cannot be corrected by anyone. This is the
# write-back half. Kept as its own service rather than a `persist` flag
# on that one because the history table is keyed by calendar DAY while
# that service scores arbitrary windows; see rescore_quality_history()'s
# own docstring for why rounding a window to a day key would be worse
# than not offering it.
SERVICE_RESCORE_HISTORY = "rescore_history"

# nimbus issue #1657 gate 2: hands back what the Solver decided on in a past
# window (see decision_inputs.py), so a replay can rebuild exactly what the LP
# saw. Read-only; nothing is solved.
SERVICE_EXPORT_DECISION_INPUTS = "export_decision_inputs"
# nimbus issue #2655 (golden rules Rule 6 step 1): test a proposed Solver setting
# on the last N real days against the live one before adopting it.
SERVICE_BACKTEST_SETTINGS_CHANGE = "backtest_settings_change"
# nimbus #1797: the stochastic solve's own in-process state, readable on an
# install whose plan sensor a mirror overwrites (devhub).
SERVICE_GET_STOCHASTIC_SUMMARY = "get_stochastic_summary"
SERVICE_REPLAY_PRICE_OFFSETS = "replay_price_offsets"
# nimbus #1574 (DC-004 step 5a): the device document's dry run and mode.
SERVICE_DEVICE_CONTRACT_PREVIEW = "device_contract_preview"
# HACS review (hacs/default#12099): the standard dashboard tabs, returned on
# request for the household to paste; Nimbus writes no dashboard itself.
SERVICE_GET_DASHBOARD = "get_dashboard"
SERVICE_DEVICE_CONTRACT_SET_MODE = "device_contract_set_mode"
SERVICE_DEVICE_CONTRACT_DISCOVER = "device_contract_discover"
SERVICE_DEVICE_CONTRACT_CONFIRM = "device_contract_confirm"
SERVICE_DEVICE_CONTRACT_SET_MODE_SCHEMA = vol.Schema(
    {vol.Required("mode"): vol.In(["legacy", "shadow", "active"])}
)
# DC-005: what the household accepted from `device_contract_discover`, named
# as discovery offered it; anything not offered is refused.
SERVICE_DEVICE_CONTRACT_CONFIRM_SCHEMA = vol.Schema(
    {
        vol.Required("revision"): vol.Coerce(int),
        vol.Required("choices"): vol.All(
            [
                vol.Schema(
                    {
                        vol.Required("kind"): str,
                        vol.Required("device"): str,
                        vol.Optional("role"): str,
                        vol.Optional("entity_id"): str,
                        vol.Optional("capacity"): {
                            vol.Required("value"): vol.Coerce(float),
                            vol.Required("unit"): str,
                            vol.Required("basis"): vol.In(["nominal", "usable"]),
                        },
                    }
                )
            ],
            vol.Length(min=1),
        ),
    }
)

# nimbus issue #495 (Signals 6/7 of #489): hands a caller the current
# `nem-flex-telemetry` schema-v2.0 record as a service RESPONSE, so a
# provider in Mark Purcell's own `nem-flex-telemetry` repo can pull one
# object rather than reassembling it from a dozen entity reads.
#
# Deliberately a READ of what `publish_flex_telemetry_record()` already
# published, not a second build. A service that rebuilt the record would
# be a second code path that can disagree with the sensor about the same
# interval -- the exact drift shape #116 and #1141 both were -- and it
# would also hand out a record built for whatever instant the call landed
# on rather than the boundary-aligned one the feed is keyed on.
SERVICE_FLEX_TELEMETRY_RECORD = "flex_telemetry_record"

# unique_id is built as f"{subentry_id}{suffix}" -- see __init__.py's own
# _async_rename_stale_forecast_entities(), which constructs it the other
# direction. Kept as a plain tuple here rather than importing a shared
# constant from __init__.py, to avoid a circular import between the two
# modules for two string literals.
_FORECAST_UNIQUE_ID_SUFFIXES = ("_load_forecast", "_signal_forecast")

SERVICE_RETRAIN_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_ENTITY_ID): cv.entity_ids},
)


def _coerce_datetime(value: object) -> datetime:
    """Accept either a real datetime (from a services.yaml datetime
    selector, which HA already parses before dispatch) or an ISO
    format string (from a raw YAML service call), and return a
    timezone-aware datetime. Kept as a plain module-level function
    rather than cv.datetime so this schema builds cleanly under the
    tests/_ha_stubs.py minimal cv module too (which only exposes
    cv.entity_ids). Real HA's cv.datetime does the same thing and
    also normalises tz.

    nimbus issue #345 (Mark Purcell): this used to return a NAIVE
    datetime unmodified whenever `value` was already a `datetime`
    object OR an ISO string with no offset -- exactly what HA's own
    `datetime:` selector in services.yaml produces, and what a hand-
    written YAML service call produces too. Comparing that naive value
    against the timezone-AWARE `dt_util.now()` in
    async_handle_compute_quality_report() raised a bare `TypeError`
    outside that function's own try block, surfacing as an opaque
    service error instead of the intended ServiceValidationError --
    and had it not raised, a naive datetime would have mis-windowed
    the recorder query by the local UTC offset. Both a bare `datetime`
    input and a string input are now normalised: an already-aware value
    passes through `dt_util.as_utc()` unchanged in effect; a naive one
    is anchored to HA's own configured local timezone before conversion
    (the honest assumption for a value with no explicit offset, not UTC
    -- these values reach this schema from a HA `datetime:` selector or
    a household's own local-time YAML, never a UTC API payload).
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            raise vol.Invalid(f"could not parse {value!r} as an ISO 8601 datetime")
    else:
        raise vol.Invalid(
            f"expected a datetime or an ISO 8601 string, got {type(value).__name__}"
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return dt_util.as_utc(parsed)


SERVICE_COMPUTE_QUALITY_REPORT_SCHEMA = vol.Schema(
    {
        vol.Required("start"): _coerce_datetime,
        vol.Required("end"): _coerce_datetime,
        vol.Optional("allow_partial", default=True): bool,
    }
)


def _coerce_kinds(value: object) -> list[str]:
    """`head`, `horizon`, or both, as a string or a list. A plain function
    for the same reason as `_coerce_datetime`: the test stubs' `cv` has no
    `ensure_list`."""
    items = [value] if isinstance(value, str) else list(value or [])  # type: ignore[call-overload]
    if not items or any(i not in ("head", "horizon") for i in items):
        raise vol.Invalid("kinds must be 'head', 'horizon', or both")
    return list(dict.fromkeys(items))


SERVICE_EXPORT_DECISION_INPUTS_SCHEMA = vol.Schema(
    {
        vol.Required("start"): _coerce_datetime,
        vol.Required("end"): _coerce_datetime,
        vol.Optional("kinds", default=["head", "horizon"]): _coerce_kinds,
    }
)

SERVICE_BACKTEST_SETTINGS_CHANGE_SCHEMA = vol.Schema(
    {
        vol.Required("changes"): dict,
        vol.Optional("days", default=14): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=60)
        ),
    }
)

SERVICE_GET_STOCHASTIC_SUMMARY_SCHEMA = vol.Schema({})
SERVICE_REPLAY_PRICE_OFFSETS_SCHEMA = vol.Schema({})

SERVICE_RESCORE_HISTORY_SCHEMA = vol.Schema(
    {
        # Defaults to 1 -- the narrowest useful call (just yesterday),
        # so an operator experimenting in Developer Tools pays one MILP
        # rather than a month of them by omission.
        vol.Optional("days", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=30)
        ),
        # nimbus issue #1208 (Mark Purcell, IV&V), implemented as the
        # shape he proposed: one ISO date, mapped to
        # rescore_quality_history(..., only_dates={date}) with the
        # look-back computed server-side.
        #
        # **Why this had to exist.** The Regret card's "Re-score with
        # settlement" button repairs ONE flagged day, and without a
        # per-date parameter its only way to reach a day N back was
        # `days=N` -- which scores every day in between. A row 10 days
        # old cost 10 oracle MILPs in one synchronous call, 30 at the
        # button's own clamp. That is the #773/#757 executor-starvation
        # shape the automatic sweep is explicitly gated against (one
        # repair per cycle), re-entering through the manual button as a
        # burst. Not a correctness bug -- the extra days rescore to the
        # same values -- but exactly the wasted compute the feature was
        # designed to avoid.
        #
        # Deliberately a single date rather than a list: the one caller
        # that needs it repairs one row, and a list invites precisely
        # the multi-MILP click this exists to stop.
        vol.Optional("date"): vol.All(str, vol.Length(min=10, max=10)),
    }
)

# nimbus issue #809 (Mark Purcell): a single-call, atomic alternative to
# the config_subentries wizard for a Controllable Load. `subentry_id` is
# the one field this schema adds beyond the wizard's own (see
# flows/controllable_load_subentry.py's _schema()) -- an explicit,
# unambiguous way to target an existing load for update that doesn't
# depend on its title matching byte-for-byte (the wizard's own title is
# free text a household can retype with different case/whitespace, e.g.
# "Hot Water Heat Pump" vs "Hot water Heat Pump " -- both real strings
# from this same session). Omitted entirely: create a new load, or
# (falling back to the wizard's own title= semantics) update the one
# existing controllable_load subentry whose title matches `name` exactly.
#
# The three entity-override fields below (power_sensor, thermal_
# temperature_entity, deferrable_done_entity) are the same #809 removed
# from the wizard's own schema -- they still default sensibly (to this
# load's own device_entity, or to nothing at all for power_sensor -- see
# solver_writer.py's build_controllable_loads()) without ever being set,
# but this service, unlike the simplified wizard, still accepts an
# explicit override for the household that genuinely needs one (a real
# done sensor that is not the commanded device, a plug/CT power sensor
# for monitoring). Plain `str`, not an EntitySelector -- HA's own
# selector validation is a UI concern, not a real-domain-membership
# check, and a bare string is enough for a schema-level shape check on a
# service call.
#
# deferrable_value_per_kwh_entity (nimbus issue #482): the same kind of
# rarely-needed, genuinely-advanced override -- a live entity (a
# template sensor, an input_number) whose current numeric state gates a
# price-gated load instead of a static fixed number. Was never in the
# wizard's own schema at all (added directly here, not removed from
# there like the other three) -- this is the ONLY place a household
# configures it. See CONF_DEFERRABLE_VALUE_PER_KWH_ENTITY's own const.py
# comment for the full override/fallback behaviour.
SERVICE_SET_CONTROLLABLE_LOAD = "set_controllable_load"


def _service_schema_from_wizard() -> vol.Schema:
    """The wizard's field set, with its FORM defaults stripped out.

    nimbus issue #1045. Reusing the wizard schema verbatim keeps the two
    surfaces from drifting, which is why it is done -- but a form default
    and a service default are not the same thing, and voluptuous does not
    distinguish them. `vol.Required(key, default=X)` **injects** X into
    the validated payload whenever the caller omits the key. On a form
    that is right: the field is rendered pre-filled and the human sees
    what they are submitting. On a service call it means the payload
    silently grows keys the caller never sent.

    That was invisible while the handler replaced the whole subentry
    (#1042) -- the injected values were simply part of the wipe. Once
    the handler started MERGING, they became overrides: calling the
    service to change one field applied
    `controllable_load_kind = "sheddable"` over a real deferrable load,
    because that is the wizard's first-option default. Confirmed live on
    a real install: a hot water load came back with every deferrable
    field intact and `kind: sheddable`, which routes it down the
    sheddable path and makes all of them dead. Worse than the wipe it
    replaced, because the config looks fine.

    So: every key becomes Optional with no default, and "what must be
    present" is enforced in the handler instead, where it can depend on
    whether this is a create or an update. A create still needs a kind;
    an update inherits the one already stored.
    """
    stripped: dict[Any, Any] = {}
    for key, value in _controllable_load_schema({}).schema.items():
        name = getattr(key, "schema", key)
        # None clears a field on an update (see the handler); the form's own
        # field types refused it.
        stripped[vol.Optional(name)] = vol.Any(None, value)
    stripped.update(
        {
            vol.Optional("subentry_id"): str,
            vol.Optional(CONF_CONTROLLABLE_LOAD_POWER_SENSOR): vol.Any(None, str),
            vol.Optional(CONF_THERMAL_TEMPERATURE_ENTITY): vol.Any(None, str),
            vol.Optional(CONF_DEFERRABLE_DONE_ENTITY): vol.Any(None, str),
            vol.Optional(CONF_DEFERRABLE_VALUE_PER_KWH_ENTITY): vol.Any(None, str),
        }
    )
    return vol.Schema(stripped)


SERVICE_SET_CONTROLLABLE_LOAD_SCHEMA = _service_schema_from_wizard()


def _all_coordinators(hass: HomeAssistant) -> dict[str, NimbusCoordinator]:
    """Every Nimbus coordinator across every hub config entry, keyed by
    subentry_id. In practice this integration is set up as a single hub,
    but nothing here assumes that -- merging across every entry is no
    more code and doesn't silently break if that ever changes.
    """
    merged: dict[str, NimbusCoordinator] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        merged.update(getattr(entry, "runtime_data", None) or {})
    return merged


def _coordinator_for_entity_id(
    hass: HomeAssistant,
    entity_id: str,
    all_coordinators: dict[str, NimbusCoordinator],
) -> NimbusCoordinator | None:
    """Resolve any entity owned by a Nimbus subentry back to its
    coordinator, via the entity registry's own unique_id -- the same
    subentry_id-derived shape __init__.py's rename helper already relies
    on, just read in the opposite direction.
    """
    registry = er.async_get(hass)
    registry_entry = registry.async_get(entity_id)
    if registry_entry is None or registry_entry.unique_id is None:
        return None
    for suffix in _FORECAST_UNIQUE_ID_SUFFIXES:
        if registry_entry.unique_id.endswith(suffix):
            subentry_id = registry_entry.unique_id[: -len(suffix)]
            return all_coordinators.get(subentry_id)
    return None


async def _async_handle_retrain(hass: HomeAssistant, call: ServiceCall) -> None:
    all_coordinators = _all_coordinators(hass)
    requested_entity_ids: list[str] | None = call.data.get(ATTR_ENTITY_ID)

    if not requested_entity_ids:
        targets = list(all_coordinators.values())
        if not targets:
            _LOGGER.warning(
                "Nimbus: retrain service called with no entity_id and no "
                "coordinators configured yet -- nothing to do"
            )
        return await _retrain_all(targets)

    targets = []
    unresolved: list[str] = []
    for entity_id in requested_entity_ids:
        coordinator = _coordinator_for_entity_id(hass, entity_id, all_coordinators)
        if coordinator is None:
            unresolved.append(entity_id)
        else:
            targets.append(coordinator)

    if unresolved:
        raise ServiceValidationError(
            f"Not a Nimbus load/power-signal entity, or not found: "
            f"{', '.join(unresolved)}",
            translation_domain=DOMAIN,
            translation_key="retrain_unknown_entities",
            translation_placeholders={
                "entities": ", ".join(unresolved),
            },
        )

    await _retrain_all(targets)


async def _retrain_all(coordinators: list[NimbusCoordinator]) -> None:
    # gather, not a plain loop -- retrains are independent per coordinator
    # (each one already self-guards re-entrancy via its own _retraining
    # flag) and this is a synchronous-triggered-by-a-user service call,
    # not the daily scheduler -- no reason to make someone retraining 18
    # loads wait for them one at a time.
    #
    # nimbus issue #365 (Mark Purcell): return_exceptions=True so one
    # coordinator's own failure can't abort every OTHER coordinator's
    # already-in-flight retrain, leaving the service call itself raise a
    # single opaque error with no indication which load(s) actually
    # failed. Coordinator.py's own _async_retrain() now catches and logs
    # everything internally (see that method's own comment) rather than
    # ever propagating, so this is belt-and-suspenders today -- kept as
    # a real guarantee against the shape of bug regardless of whether
    # that stays true.
    if coordinators:
        await asyncio.gather(
            *(c._async_retrain() for c in coordinators), return_exceptions=True
        )


async def _async_handle_solve_now(hass: HomeAssistant, call: ServiceCall) -> None:
    """Runs exactly one solve cycle, right now, reusing the identical
    `solver_runtime.async_run_solve()` call the periodic timer's own
    `_periodic_solve()` callback makes in __init__.py -- not a separate
    code path, so this can never drift from what the scheduled solve
    actually does. `async_run_solve()` already has its own internal
    concurrency guard (see its own docstring), so a service call landing
    while a periodic solve is mid-flight is a safe no-op, not a race.
    """
    # 29 Oct 2026, the reference household: a solve_now every minute that
    # met a running cycle logged "did not produce a successful solve" each
    # time, and counted as a tick overrun. The running cycle re-plans once
    # it finishes instead.
    if solver_runtime.request_follow_up_if_running():
        _LOGGER.debug(
            "Nimbus: solve_now found a cycle running; it re-plans when it ends"
        )
        return
    ok = await solver_runtime.async_run_solve(hass)
    if ok:
        # nimbus #1678: count it, so the cron and the in-block re-plan see
        # it in time_since_last_solve() and do not repeat it.
        solver_runtime.record_solve_completed(trigger_source="solve_now")
    if not ok:
        _LOGGER.warning(
            "Nimbus: solve_now service call did not produce a successful "
            "solve -- check sensor.nimbus_solver_battery_forecast's own "
            "status attribute for the real reason"
        )


_FLEX_TELEMETRY_NOT_PUBLISHED = (
    "sensor.nimbus_flex_telemetry has not published a record yet. One is "
    "built per completed 5-minute interval once the region and postcode "
    "prefix resolve (from the Companion App's geocoded location) and the "
    "Solver's solar, battery and whole-house sensors are set. The sensor's "
    "own reason attribute says which is missing."
)


async def _async_handle_flex_telemetry_record(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """The current `nem-flex-telemetry` schema-v2.0 record, as a service
    response (nimbus issue #495).

    A read of `sensor.nimbus_flex_telemetry`, never a rebuild -- see
    SERVICE_FLEX_TELEMETRY_RECORD's own comment for why that matters.
    `record: None` plus a `reason` when there is nothing published yet,
    rather than a raise: "flex signals are off" is the DEFAULT state of
    this integration, not a caller error, and a ServiceValidationError
    would make an ordinary configuration read look like a fault.
    """
    from . import solver_writer

    state = hass.states.get(solver_writer.FLEX_TELEMETRY_ENTITY_ID)
    if state is None:
        return {"record": None, "reason": _FLEX_TELEMETRY_NOT_PUBLISHED}
    record = state.attributes.get("record")
    if not isinstance(record, dict):
        # nimbus #1634: the publisher now says why there is no record.
        return {
            "record": None,
            "reason": state.attributes.get("reason") or _FLEX_TELEMETRY_NOT_PUBLISHED,
            "reason_code": state.attributes.get("reason_code"),
            "last_record_interval": state.attributes.get("last_record_interval"),
        }
    return {
        "record": record,
        "interval_start_utc": record.get("interval_start_utc"),
        "clamped_fields": list(state.attributes.get("clamped_fields") or []),
        "generated_at": state.attributes.get("generated_at"),
    }


# How long a scored window is answered from memory, and how many are kept.
# Long enough to cover a page load and a round of dashboard edits; short
# enough that a late P2P settlement shows on the card's Refresh soon after.
_QUALITY_REPORT_CACHE_SECONDS = 600
_QUALITY_REPORT_CACHE_SIZE = 16


def _quality_report_shared(hass: HomeAssistant) -> dict[str, Any]:
    """The lock and cache compute_quality_report shares across calls."""
    return hass.data.setdefault(
        f"{DOMAIN}_quality_report", {"lock": asyncio.Lock(), "cache": {}}
    )


async def _async_handle_compute_quality_report(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """Score an arbitrary [start, end] window using the same scoring
    engine main() uses for the daily "yesterday" scorer, and return
    the score dict as the service response.

    The scoring engine (solver_writer._compute_report_for_window) is
    genuinely blocking -- it reads real recorder history via urllib
    and runs a HiGHS MILP oracle solve. Runs in a worker via
    hass.async_add_executor_job(), same pattern solver_runtime.
    async_run_solve() already uses.

    Raises ServiceValidationError on shape errors (end <= start,
    window in the future, etc.), HomeAssistantError on genuine
    scoring failures (either power sensor missing, oracle infeasible,
    real history not available yet).
    """
    from homeassistant.exceptions import HomeAssistantError

    from . import solver_shared, solver_writer

    start: datetime = call.data["start"]
    end: datetime = call.data["end"]
    allow_partial: bool = call.data.get("allow_partial", True)

    if end <= start:
        raise ServiceValidationError(
            f"nimbus_load.compute_quality_report: end ({end.isoformat()}) "
            f"must be strictly after start ({start.isoformat()})",
            translation_domain=DOMAIN,
            translation_key="quality_report_end_not_after_start",
            translation_placeholders={
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
    now = dt_util.now()
    if end > now:
        raise ServiceValidationError(
            f"nimbus_load.compute_quality_report: end ({end.isoformat()}) "
            f"must not be in the future (now is {now.isoformat()})",
            translation_domain=DOMAIN,
            translation_key="quality_report_end_in_future",
            translation_placeholders={
                "end": end.isoformat(),
                "now": now.isoformat(),
            },
        )

    def _blocking() -> dict | None:
        cfg = solver_shared.fetch_solver_config()
        with report_helper.helper():
            return solver_writer._compute_report_for_window(
                cfg, start, end, allow_partial=allow_partial
            )

    # 5 Nov 2026: the Regret tab's three cards each ask for their day on
    # every render (a page load, and every save in the dashboard editor),
    # each one a full oracle MILP. Three at once took 15 s of solver time
    # on the test box; a tester's smaller box stalled for about five
    # minutes while they edited their tabs. One report runs at a time, and
    # a window scored in the last few minutes is answered from memory.
    shared = _quality_report_shared(hass)
    key = (start.isoformat(), end.isoformat(), allow_partial)
    async with shared["lock"]:
        hit = shared["cache"].get(key)
        if hit is not None and dt_util.utcnow().timestamp() - hit[0] < (
            _QUALITY_REPORT_CACHE_SECONDS
        ):
            result = hit[1]
        else:
            try:
                result = await hass.async_add_executor_job(_blocking)
            except Exception as e:
                raise HomeAssistantError(
                    f"nimbus_load.compute_quality_report: scoring failed for "
                    f"window [{start.isoformat()}, {end.isoformat()}]: {e}",
                    translation_domain=DOMAIN,
                    translation_key="quality_report_scoring_failed",
                    translation_placeholders={
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "error": str(e),
                    },
                ) from e
            if result is not None:
                shared["cache"][key] = (dt_util.utcnow().timestamp(), result)
                while len(shared["cache"]) > _QUALITY_REPORT_CACHE_SIZE:
                    shared["cache"].pop(next(iter(shared["cache"])))

    if result is None:
        raise HomeAssistantError(
            f"nimbus_load.compute_quality_report: cannot score window "
            f"[{start.isoformat()}, {end.isoformat()}] -- check that the "
            f"solar/battery/load power sensors are configured, real recorder "
            f"history exists for this window, and (with allow_partial=False) "
            f"the window is at least 24 hours long",
            translation_domain=DOMAIN,
            translation_key="quality_report_cannot_score",
            translation_placeholders={
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )

    window_hours = round((end - start).total_seconds() / 3600.0, 4)
    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "window_hours": window_hours,
        **result,
    }


def _find_controllable_load_subentry(
    entry: ConfigEntry, *, subentry_id: str | None, name: str
) -> ConfigSubentry | None:
    """Resolve the existing controllable_load subentry a
    set_controllable_load call should update, or None to create a new
    one. `subentry_id`, when given, is authoritative and unambiguous --
    it must exist and must be a controllable_load subentry, or this
    raises rather than silently falling through to a name search that
    could match the wrong load. Otherwise falls back to an exact title
    match, the same identity `flows/controllable_load_subentry.py`'s own
    wizard uses (`title=user_input[CONF_CONTROLLABLE_LOAD_NAME]`) --
    matching more than one subentry means the household already has a
    genuine duplicate (nimbus issue #809's own root cause) and picking
    one silently would be exactly the wrong instinct here.
    """
    if subentry_id is not None:
        candidate = entry.subentries.get(subentry_id)
        if (
            candidate is None
            or candidate.subentry_type != SUBENTRY_TYPE_CONTROLLABLE_LOAD
        ):
            raise ServiceValidationError(
                f"nimbus_load.set_controllable_load: no controllable_load "
                f"subentry with subentry_id {subentry_id!r}",
                translation_domain=DOMAIN,
                translation_key="controllable_load_subentry_not_found",
                translation_placeholders={
                    "subentry_id": repr(subentry_id),
                },
            )
        return candidate

    matches = [
        s
        for s in entry.subentries.values()
        if s.subentry_type == SUBENTRY_TYPE_CONTROLLABLE_LOAD and s.title == name
    ]
    if len(matches) > 1:
        raise ServiceValidationError(
            f"nimbus_load.set_controllable_load: {len(matches)} existing "
            f"controllable_load subentries are titled {name!r} -- pass "
            f"subentry_id to disambiguate which one to update "
            f"({', '.join(s.subentry_id for s in matches)})",
            translation_domain=DOMAIN,
            translation_key="controllable_load_name_ambiguous",
            translation_placeholders={
                "count": str(len(matches)),
                "name": repr(name),
                "subentry_ids": ", ".join(s.subentry_id for s in matches),
            },
        )
    return matches[0] if matches else None


async def _async_handle_rescore_history(hass: HomeAssistant, call: ServiceCall) -> dict:
    """Re-score the last N complete local days and write them back into
    the quality report's history table (nimbus issue #1120).

    The counterpart to compute_quality_report(), which scores a window
    correctly but returns it without persisting -- so a row frozen under
    a superseded scoring formula stays wrong forever. Deliberately
    explicit and bounded: each day is a full oracle MILP, so this is
    never automatic and never runs on upgrade.

    Blocking for the same reason compute_quality_report() is (real
    recorder reads over urllib, a HiGHS MILP per day), so it runs in a
    worker via hass.async_add_executor_job() rather than on the event
    loop.
    """
    from homeassistant.exceptions import HomeAssistantError

    from . import solver_shared, solver_writer

    days: int = call.data.get("days", 1)
    # nimbus issue #1208: one named date costs one oracle MILP, however
    # many days back it is. `back` is derived here rather than taken from
    # the caller so the client cannot ask for a window and a date that
    # disagree -- the date IS the request, and `days` is ignored when one
    # is given.
    date_str: str | None = call.data.get("date")
    only_dates: set[str] | None = None
    if date_str is not None:
        try:
            target = date.fromisoformat(date_str)
        except ValueError as e:
            raise ServiceValidationError(
                f"nimbus_load.rescore_history: date {date_str!r} is not an ISO "
                f"date (YYYY-MM-DD)",
                translation_domain=DOMAIN,
                translation_key="rescore_date_not_iso",
                translation_placeholders={
                    "date": repr(date_str),
                },
            ) from e
        back = (dt_util.now().date() - target).days
        if not 1 <= back <= 30:
            raise ServiceValidationError(
                f"nimbus_load.rescore_history: date {date_str!r} is {back} day(s) "
                f"back; only a complete past day within the last 30 can be "
                f"re-scored (a day still in progress has no full-day score yet, "
                f"and 30 is the service's own MILP ceiling)",
                translation_domain=DOMAIN,
                translation_key="rescore_date_out_of_range",
                translation_placeholders={
                    "date": repr(date_str),
                    "back": str(back),
                },
            )
        days = back
        only_dates = {date_str}

    # A re-score is a request for fresh figures: drop remembered reports.
    _quality_report_shared(hass)["cache"].clear()

    def _blocking() -> dict:
        cfg = solver_shared.fetch_solver_config()
        with report_helper.helper():
            return solver_writer.rescore_quality_history(
                cfg, dt_util.now(), days, only_dates=only_dates
            )

    try:
        result = await hass.async_add_executor_job(_blocking)
        # Into the archive now, not after the next plan (#2911). Never raises.
        from .quality_history_store import async_capture_quality_day

        for entry in hass.config_entries.async_entries(DOMAIN):
            await async_capture_quality_day(hass, entry.entry_id)
        return result
    except ValueError as e:
        # Shape errors (days out of range) are the caller's, not a failure
        # of the scorer -- surfaced as a validation error so the UI says
        # what to change rather than reporting an internal fault.
        raise ServiceValidationError(
            f"nimbus_load.rescore_history: {e}",
            translation_domain=DOMAIN,
            translation_key="rescore_invalid",
            translation_placeholders={
                "error": str(e),
            },
        ) from e
    except Exception as e:
        raise HomeAssistantError(
            "nimbus_load.rescore_history: rescoring "
            + (f"{date_str}" if date_str else f"the last {days} day(s)")
            + f" failed: {e}",
            translation_domain=DOMAIN,
            translation_key="rescore_failed",
            translation_placeholders={
                "what": (f"{date_str}" if date_str else f"the last {days} day(s)"),
                "error": str(e),
            },
        ) from e


async def _async_handle_backtest_settings_change(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus issue #2655: plan the last `days` real days with the live settings
    and with `changes`, score both under the live battery, return the comparison
    and its verdict ("beats", "does_not_beat", "not_enough_days", "untestable").
    Read-only; blocking work runs in an executor."""
    from homeassistant.exceptions import HomeAssistantError

    from . import solver_shared
    from .solver_reports import settings_backtest

    changes = dict(call.data["changes"])
    days = int(call.data["days"])
    now = dt_util.now()

    def _blocking() -> dict:
        cfg = solver_shared.fetch_solver_config()
        with report_helper.helper():
            return settings_backtest.compute_settings_change_backtest(
                cfg, now, changes, days
            )

    try:
        return await hass.async_add_executor_job(_blocking)
    except Exception as e:
        raise HomeAssistantError(
            f"nimbus_load.backtest_settings_change: {e}",
            translation_domain=DOMAIN,
            translation_key="backtest_settings_change_failed",
            translation_placeholders={"error": str(e)},
        ) from e


async def _async_handle_export_decision_inputs(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus issue #1657 gate 2: the stored decision inputs in a window.

    `kinds` of just `head` returns every solve trimmed to its first two hours
    (a full-horizon record included, trimmed); just `horizon` returns only the
    full-horizon records. A window longer than 24 hours is refused: it would
    be a very large response, and a caller can page. `series` (#1786) holds
    the price-source forecast series the records' source lines name.
    """
    from .decision_inputs_store import async_export

    entries = hass.config_entries.async_entries(DOMAIN)
    if len(entries) != 1:
        raise ServiceValidationError(
            "nimbus_load.export_decision_inputs: needs exactly one Nimbus hub",
            translation_domain=DOMAIN,
            translation_key="export_needs_one_hub",
        )
    start = dt_util.as_utc(call.data["start"])
    end = dt_util.as_utc(call.data["end"])
    try:
        return await async_export(
            hass, entries[0].entry_id, start, end, list(call.data["kinds"])
        )
    except ValueError as e:
        raise ServiceValidationError(
            f"nimbus_load.export_decision_inputs: {e}",
            translation_domain=DOMAIN,
            translation_key="export_invalid",
            translation_placeholders={
                "error": str(e),
            },
        ) from e


def _single_hub(hass: HomeAssistant, service: str) -> ConfigEntry:
    entries = hass.config_entries.async_entries(DOMAIN)
    if len(entries) != 1:
        raise ServiceValidationError(
            f"nimbus_load.{service}: needs exactly one Nimbus hub",
            translation_domain=DOMAIN,
            translation_key="service_needs_one_hub",
            translation_placeholders={
                "service": service,
            },
        )
    return entries[0]


async def _async_handle_device_contract_preview(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus #1574 (DC-004): the device document's dry run. Writes nothing."""
    from . import device_contract_ha

    return await device_contract_ha.async_preview(
        hass, _single_hub(hass, SERVICE_DEVICE_CONTRACT_PREVIEW)
    )


async def _async_handle_device_contract_set_mode(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus #1574 (DC-004): legacy <-> shadow. Writes only the device store."""
    from . import device_contract_ha

    return await device_contract_ha.async_set_mode(
        hass, _single_hub(hass, SERVICE_DEVICE_CONTRACT_SET_MODE), call.data["mode"]
    )


async def _async_handle_device_contract_discover(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus #1574 (DC-005): what discovery proposes. Writes nothing."""
    from . import device_contract_ha

    return await device_contract_ha.async_discover(
        hass, _single_hub(hass, SERVICE_DEVICE_CONTRACT_DISCOVER)
    )


async def _async_handle_device_contract_confirm(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus #1574 (DC-005): commit the household's accepted choices."""
    from . import device_contract_ha

    return await device_contract_ha.async_confirm(
        hass,
        _single_hub(hass, SERVICE_DEVICE_CONTRACT_CONFIRM),
        call.data["revision"],
        [dict(c) for c in call.data["choices"]],
    )


async def _async_handle_get_stochastic_summary(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus #1797: the latest two-stage stochastic summary, each
    scenario's SoC and battery path behind it, and the solve cadence --
    read from this process, not from the plan sensor, so it is this install's
    own solve even where a mirrored entity overwrites the sensor."""
    from . import solver_plan

    return solver_plan.stochastic_snapshot()


async def _async_handle_replay_price_offsets(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """nimbus #1786 (Mark Purcell, 1 Nov 2026): replay the consolidation's
    learned offsets over this install's stored price error history, scored
    with hindsight (today) and fairly (the offset known at forecast time), for
    each candidate memory. Reads the history file; changes nothing."""
    import json
    import os

    from .solver_inputs import price_error_history, price_offset_replay

    path = os.environ.get(
        "NIMBUS_SOLVER_PRICE_ERROR_HISTORY_PATH",
        hass.config.path("nimbus_solver_price_error_history.json"),
    )

    def _run() -> dict:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as err:
            return {"error": f"price error history not readable: {err}"}
        hist = price_error_history.PriceErrorHistory.from_dict(data)
        return price_offset_replay.replay(hist.samples, blend_sources=configured)

    # The rebuilt blend uses, at each lead, the sources the published blend
    # weights there (its `weights`), not every source the history holds.
    plan = hass.states.get("sensor.nimbus_solver_battery_forecast")
    pc_attr = (plan.attributes.get("price_consolidation") or {}) if plan else {}
    configured = {
        side: {
            bucket: list(w)
            for bucket, w in ((pc_attr.get(side) or {}).get("weights") or {}).items()
            if isinstance(w, dict)
        }
        for side in ("import", "export")
    }

    return await hass.async_add_executor_job(_run)


async def _async_handle_set_controllable_load(
    hass: HomeAssistant, call: ServiceCall
) -> dict:
    """Create or update one Controllable Load subentry in a single call,
    then reload the hub so number.py/sensor.py's own kind-filtered entity
    setup (async_setup_entry) actually picks up the change immediately --
    the config_subentries flow manager does this automatically when a
    household submits the wizard; calling `async_add_subentry`/
    `async_update_subentry` directly, as this does, does not, so it is
    done explicitly here rather than leaving a stale entity set behind
    until the next unrelated reload or restart.

    Returns the subentry_id and the exact data now persisted, so a caller
    (ha_call_service via MCP, an automation, Developer Tools) can confirm
    what actually saved in the same round trip -- directly closing the
    "no way to just ask what's saved" gap nimbus issue #809 was filed
    for.
    """
    from homeassistant.exceptions import HomeAssistantError

    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        raise HomeAssistantError(
            "nimbus_load.set_controllable_load: no Nimbus hub is configured "
            "yet -- set up the Nimbus integration first",
            translation_domain=DOMAIN,
            translation_key="controllable_load_no_hub",
        )
    entry = entries[0]

    data = dict(call.data)
    subentry_id = data.pop("subentry_id", None)
    name = data.get(CONF_CONTROLLABLE_LOAD_NAME)
    if not name:
        raise ServiceValidationError(
            "nimbus_load.set_controllable_load: 'controllable_load_name' is required",
            translation_domain=DOMAIN,
            translation_key="controllable_load_name_required",
        )

    # The kind can't be cleared: without one the load drops out of the plan.
    if data.get(CONF_CONTROLLABLE_LOAD_KIND, "") is None:
        del data[CONF_CONTROLLABLE_LOAD_KIND]

    existing = _find_controllable_load_subentry(
        entry, subentry_id=subentry_id, name=name
    )

    # nimbus issue #1045: the schema no longer injects a kind (see
    # _service_schema_from_wizard()), so CREATE has to ask for one here.
    # An UPDATE deliberately does not -- it inherits whatever is stored,
    # which is the whole point of a partial update.
    if existing is None and not data.get(CONF_CONTROLLABLE_LOAD_KIND):
        raise ServiceValidationError(
            "nimbus_load.set_controllable_load: 'controllable_load_kind' is "
            "required when creating a new Controllable Load (one of "
            "'sheddable', 'deferrable', 'thermal'). It is optional when "
            "updating an existing load, which keeps the kind it already has.",
            translation_domain=DOMAIN,
            translation_key="controllable_load_kind_required",
        )

    if existing is not None:
        # nimbus issue #1042: MERGE, never replace. This used to pass the
        # caller's payload through as the subentry's entire data, so
        # changing one field silently deleted every field the caller did
        # not repeat -- power, target, window hours, device entity, done
        # condition. A deferrable load left with no target and no window
        # has nothing to schedule and simply stops being planned, with
        # no error anywhere.
        #
        # Replace is correct for the WIZARD, which is where this schema
        # comes from: that form always renders every field pre-filled, so
        # a submit genuinely carries the complete config. A service call
        # does not -- its whole value is being scriptable from an
        # automation or an MCP tool, and those pass the one or two fields
        # they mean to change. Same silently-destructive shape this
        # project already documents for the hub options form.
        #
        # An explicit `None` still clears a field, so nothing becomes
        # unreachable -- it just has to be asked for now rather than
        # happening by omission.
        merged = {**existing.data, **data}
        merged = {k: v for k, v in merged.items() if v is not None}
        hass.config_entries.async_update_subentry(
            entry, existing, title=name, data=merged
        )
        data = merged
        result_subentry_id = existing.subentry_id
        created = False
    else:
        data = {k: v for k, v in data.items() if v is not None}
        new_subentry = ConfigSubentry(
            data=data,
            subentry_type=SUBENTRY_TYPE_CONTROLLABLE_LOAD,
            title=name,
            unique_id=None,
        )
        hass.config_entries.async_add_subentry(entry, new_subentry)
        result_subentry_id = new_subentry.subentry_id
        created = True

    await hass.config_entries.async_reload(entry.entry_id)

    return {
        "created": created,
        "subentry_id": result_subentry_id,
        "name": name,
        "kind": data.get(CONF_CONTROLLABLE_LOAD_KIND),
        "data": data,
    }


def async_register_services(hass: HomeAssistant) -> None:
    """Idempotent -- safe to call from every async_setup_entry run (hub
    add, edit, reload). HA's own service registry is domain-scoped, not
    entry-scoped, so a second registration for the same (domain, service)
    would otherwise raise on a hub reload.

    The services that write the configuration (set_controllable_load,
    device_contract_set_mode, device_contract_confirm) are admin-only
    (HACS review, hacs/default#12099, 2 Nov 2026).
    """
    if not hass.services.has_service(DOMAIN, SERVICE_RETRAIN):

        async def _handle_retrain(call: ServiceCall) -> None:
            await _async_handle_retrain(hass, call)

        hass.services.async_register(
            DOMAIN, SERVICE_RETRAIN, _handle_retrain, schema=SERVICE_RETRAIN_SCHEMA
        )

    if not hass.services.has_service(DOMAIN, SERVICE_SOLVE_NOW):

        async def _handle_solve_now(call: ServiceCall) -> None:
            await _async_handle_solve_now(hass, call)

        hass.services.async_register(DOMAIN, SERVICE_SOLVE_NOW, _handle_solve_now)

    if not hass.services.has_service(DOMAIN, SERVICE_COMPUTE_QUALITY_REPORT):

        async def _handle_compute_quality_report(call: ServiceCall):
            return await _async_handle_compute_quality_report(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_COMPUTE_QUALITY_REPORT,
            _handle_compute_quality_report,
            schema=SERVICE_COMPUTE_QUALITY_REPORT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_RESCORE_HISTORY):

        async def _handle_rescore_history(call: ServiceCall):
            return await _async_handle_rescore_history(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_RESCORE_HISTORY,
            _handle_rescore_history,
            schema=SERVICE_RESCORE_HISTORY_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_EXPORT_DECISION_INPUTS):

        async def _handle_export_decision_inputs(call: ServiceCall):
            return await _async_handle_export_decision_inputs(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_EXPORT_DECISION_INPUTS,
            _handle_export_decision_inputs,
            schema=SERVICE_EXPORT_DECISION_INPUTS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_BACKTEST_SETTINGS_CHANGE):

        async def _handle_backtest_settings_change(call: ServiceCall):
            return await _async_handle_backtest_settings_change(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_BACKTEST_SETTINGS_CHANGE,
            _handle_backtest_settings_change,
            schema=SERVICE_BACKTEST_SETTINGS_CHANGE_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_GET_DASHBOARD):

        async def _handle_get_dashboard(call: ServiceCall):
            from .forecaster_dashboard import async_dashboard_config

            return await async_dashboard_config(hass)

        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_DASHBOARD,
            _handle_get_dashboard,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_DEVICE_CONTRACT_PREVIEW):

        async def _handle_device_contract_preview(call: ServiceCall):
            return await _async_handle_device_contract_preview(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_DEVICE_CONTRACT_PREVIEW,
            _handle_device_contract_preview,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_DEVICE_CONTRACT_SET_MODE):

        async def _handle_device_contract_set_mode(call: ServiceCall):
            return await _async_handle_device_contract_set_mode(hass, call)

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_DEVICE_CONTRACT_SET_MODE,
            _handle_device_contract_set_mode,
            schema=SERVICE_DEVICE_CONTRACT_SET_MODE_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_DEVICE_CONTRACT_DISCOVER):

        async def _handle_device_contract_discover(call: ServiceCall):
            return await _async_handle_device_contract_discover(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_DEVICE_CONTRACT_DISCOVER,
            _handle_device_contract_discover,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_DEVICE_CONTRACT_CONFIRM):

        async def _handle_device_contract_confirm(call: ServiceCall):
            return await _async_handle_device_contract_confirm(hass, call)

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_DEVICE_CONTRACT_CONFIRM,
            _handle_device_contract_confirm,
            schema=SERVICE_DEVICE_CONTRACT_CONFIRM_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_GET_STOCHASTIC_SUMMARY):

        async def _handle_get_stochastic_summary(call: ServiceCall):
            return await _async_handle_get_stochastic_summary(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_STOCHASTIC_SUMMARY,
            _handle_get_stochastic_summary,
            schema=SERVICE_GET_STOCHASTIC_SUMMARY_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_REPLAY_PRICE_OFFSETS):

        async def _handle_replay_price_offsets(call: ServiceCall):
            return await _async_handle_replay_price_offsets(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_REPLAY_PRICE_OFFSETS,
            _handle_replay_price_offsets,
            schema=SERVICE_REPLAY_PRICE_OFFSETS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_FLEX_TELEMETRY_RECORD):

        async def _handle_flex_telemetry_record(call: ServiceCall):
            return await _async_handle_flex_telemetry_record(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_FLEX_TELEMETRY_RECORD,
            _handle_flex_telemetry_record,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_SET_CONTROLLABLE_LOAD):

        async def _handle_set_controllable_load(call: ServiceCall):
            return await _async_handle_set_controllable_load(hass, call)

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_SET_CONTROLLABLE_LOAD,
            _handle_set_controllable_load,
            schema=SERVICE_SET_CONTROLLABLE_LOAD_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )


def async_unregister_services(hass: HomeAssistant) -> None:
    """Removes every service `async_register_services()` registers -- the
    counterpart to
    `async_register_services()` above, called from `__init__.py`'s own
    `async_unload_entry()` on a successful unload.

    nimbus issue #365 (Mark Purcell, codebase review), item 1: before
    this existed, removing the (only, `single_config_entry: true`) hub
    left `nimbus_load.solve_now`/`retrain`/`compute_quality_report`
    registered and callable forever, with `solver_runtime.async_run_
    solve()` still bound via a stale `set_native_hass()` call from the
    now-removed entry -- a solve with no entities, hitting `ha_post_
    state()`'s raw-state fallback. Safe to call unconditionally on every
    unload (including a plain reload, not just a genuine removal): this
    integration only ever has at most one entry, so there is never a
    surviving sibling entry that still needs these services, and
    `async_register_services()`'s own `has_service()` guard makes the
    brief unregister-then-immediately-re-register within a reload a
    complete no-op from a caller's point of view.
    """
    for service in (
        SERVICE_RETRAIN,
        SERVICE_SOLVE_NOW,
        SERVICE_COMPUTE_QUALITY_REPORT,
        SERVICE_SET_CONTROLLABLE_LOAD,
        SERVICE_FLEX_TELEMETRY_RECORD,
        # nimbus issue #1376. Was missing here while registered above, so a
        # hub removal left nimbus_load.rescore_history callable forever --
        # exactly the #365 item-1 defect this function exists to prevent,
        # reintroduced for one service. #1368 spotted it and deferred the fix
        # to avoid undisclosed scope, which was right, but the follow-up it
        # promised was never filed.
        #
        # The count is deliberately no longer written down anywhere: this
        # tuple drifting from the registered set is the whole failure mode,
        # so test_services_register_and_unregister_are_symmetric derives both
        # sets from this module's own source instead.
        SERVICE_RESCORE_HISTORY,
        SERVICE_EXPORT_DECISION_INPUTS,
        SERVICE_BACKTEST_SETTINGS_CHANGE,
        SERVICE_GET_STOCHASTIC_SUMMARY,
        SERVICE_REPLAY_PRICE_OFFSETS,
        SERVICE_GET_DASHBOARD,
        SERVICE_DEVICE_CONTRACT_PREVIEW,
        SERVICE_DEVICE_CONTRACT_SET_MODE,
        SERVICE_DEVICE_CONTRACT_DISCOVER,
        SERVICE_DEVICE_CONTRACT_CONFIRM,
    ):
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
