"""Two-step setup, stage 2: setup gaps as Home Assistant Repairs
(nimbus #1574, design docs/design/two-step-setup.md §7).

A tester's first install (#1526) had six forecasts that never trained, a Wh
total used as a power sensor, and fees counted twice. Every one of those was
visible only to someone reading diagnostics or a notification they had already
dismissed. Repairs fix that: an entry under Settings → Repairs says what is
wrong and where to fix it, and **it goes away on its own once the condition
clears**, which a notification cannot do.

`evaluate_health` is pure, so a real install's state replays through it in
tests. `async_refresh_health` turns its answer into Repairs: it creates or
updates each current issue and deletes every Nimbus issue that no longer
applies. It runs at startup and every `REFRESH_INTERVAL`.

Conditions (stage 2):
- **forecast not trained:** a Load or Power Signal with no model once the hub
  has been up for `TRAIN_GRACE` (training runs at startup, so a fresh forecast
  is not reported while it is still being trained). The reason comes from the
  coordinator's own `last_retrain_error` when it has one.
- **energy sensor on a power input:** from `power_input_check` (#1562).
- **a non-power unit (A, kVA, ...) on a power input:** from `power_input_check`
  (#1643).
- **a price input frozen at forecast build** (LocalVolts Rate All Var): from
  `price_input_check` (#1661).
- **fees counted twice on top of LocalVolts Flex Up:** from
  `pricing_autodetect` (#1564).
- **a required Solver input is empty:** battery SoC, load forecast, solar
  forecast, import price, export price.
- **no regional spot forecast on an Australian-NEM install** (16 Oct 2026):
  from `pricing_autodetect.detect_missing_regional_forecast`.
- **battery or grid numbers still at their placeholder** (#1800): capacity,
  max charge, max discharge or max import still at the 0.1 floor a fresh
  install starts on (number.py). Grid max export is left out on purpose: a
  zero-export site can genuinely set it to the floor.
- **contradictory battery settings** (#1800): Min SoC at or above Max SoC, or
  a Charge By target above Max SoC.
- **an availability list that never matches** (#2014): a battery
  participant's availability entity reported states over the last
  `AVAILABILITY_WINDOW` and none of them is in the household's "States that
  mean available", so the participant reads as away on every cycle and is
  never planned. Checked only where a list is set or the entity is a plain
  sensor (see `availability.needs_listed_match`).
- **no whole-house sensor set** (#1998): the hub has a Load forecast but the
  whole-house cross-check field is blank, so no load gets the Forecaster's
  whole-house fixes (#6, #7). Since #1994 that field is the only way the
  Forecaster knows which load is the whole house.
- **a chosen entity that stopped reporting** (#2436, Mark Purcell): an entity
  picked in the wizard, on the hub or a part, that has read `unavailable` or
  `unknown`, or has not existed, for `UNAVAILABLE_GRACE`. The wizard accepts
  such an entity at submit (#2392: it may be racing to its first state after
  a restart); still silent an hour on, it is a removed or renamed device or a
  stopped integration. An availability entity is left out: `unavailable` can
  be its real answer (#2014).
- **no Nimbus Tabs card** (household, 6 Nov 2026): a dashboard in the UI's
  own storage shows Nimbus cards but none has the Tabs card, the one with
  "Check for updates", so a release's changed tabs never reach it. Tabs
  pasted before 0.94.507 lack it, and Nimbus may not add it (it writes no
  dashboard, hacs/default#12099). The Repair says how to add it; it reads
  the dashboards, writes nothing, and clears once the card is on one.

Both read the live number entities (the Solver tab's values), found by
unique_id `<entry_id>_<key>`, never by entity_id.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

try:
    from .const import (
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_CHARGER_CAR_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_CAR_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
        CONF_SOLVER_BATTERY_CAPACITY_KWH,
        CONF_SOLVER_BATTERY_MAX_SOC_PERCENT,
        CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
        CONF_SOLVER_BATTERY_SOC_SENSOR,
        CONF_SOLVER_CHARGE_BY_PERCENT,
        CONF_SOLVER_EXPORT_PRICE_SENSOR,
        CONF_SOLVER_GRID_MAX_IMPORT_KW,
        CONF_SOLVER_IMPORT_PRICE_SENSOR,
        CONF_SOLVER_LOAD_FORECAST_SENSOR,
        CONF_SOLVER_MAX_CHARGE_KW,
        CONF_SOLVER_MAX_DISCHARGE_KW,
        CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
        CONF_SOLVER_SOLAR_FORECAST_SENSOR,
        CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
        DOMAIN,
        SUBENTRY_TYPE_LOAD,
    )
except ImportError:  # pragma: no cover - standalone path
    from const import (  # type: ignore[no-redef]
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_CHARGER_CAR_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_CAR_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
        CONF_SOLVER_BATTERY_CAPACITY_KWH,
        CONF_SOLVER_BATTERY_MAX_SOC_PERCENT,
        CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
        CONF_SOLVER_BATTERY_SOC_SENSOR,
        CONF_SOLVER_CHARGE_BY_PERCENT,
        CONF_SOLVER_EXPORT_PRICE_SENSOR,
        CONF_SOLVER_GRID_MAX_IMPORT_KW,
        CONF_SOLVER_IMPORT_PRICE_SENSOR,
        CONF_SOLVER_LOAD_FORECAST_SENSOR,
        CONF_SOLVER_MAX_CHARGE_KW,
        CONF_SOLVER_MAX_DISCHARGE_KW,
        CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
        CONF_SOLVER_SOLAR_FORECAST_SENSOR,
        CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
        DOMAIN,
        SUBENTRY_TYPE_LOAD,
    )

_LOGGER = logging.getLogger(__name__)

TRAIN_GRACE = timedelta(minutes=30)
REFRESH_INTERVAL = timedelta(minutes=15)
# #2014: how far back an availability entity's states are read, and how often.
# A week: a correct list for a car kept at home matches at least once in it.
AVAILABILITY_WINDOW = timedelta(days=7)
AVAILABILITY_RECHECK = timedelta(hours=6)

KIND_NOT_TRAINED = "forecast_not_trained"
KIND_ENERGY_UNIT = "energy_unit_power_input"
KIND_NON_POWER_UNIT = "non_power_unit_power_input"
KIND_FROZEN_PRICE = "frozen_price_input"
KIND_FEES_DOUBLED = "fees_on_top_of_flex_up"
KIND_FEES_ON_TARIFF = "fees_on_top_of_pd7day_tariff"
KIND_SOLVER_INPUT = "solver_input_missing"
KIND_NO_REGIONAL_FORECAST = "regional_forecast_missing"
KIND_STUCK_REGIONAL_SPOT = "regional_spot_not_updating"
KIND_SETTLEMENT_STALE = "p2p_settlement_history_stale"
#: A settled P2P history normally runs one day behind its local day.
SETTLEMENT_STALE_AFTER_DAYS = 3
KIND_WHOLE_HOUSE_UNSET = "whole_house_sensor_unset"
KIND_TABS_CARD_MISSING = "tabs_card_missing"
KIND_AVAILABILITY_MISMATCH = "availability_states_never_match"
KIND_PLACEHOLDER_SETTINGS = "placeholder_settings"
KIND_CONTRADICTORY_SETTINGS = "contradictory_settings"
KIND_ENTITY_UNAVAILABLE = "configured_entity_unavailable"
KIND_NOT_RECORDED = "sensor_history_not_recorded"
#: The Solver's solar forecast has next to no solar for whole days of the
#: plan while another day has real solar: it stops short (#2731).
KIND_SOLAR_FORECAST_SHORT = "solar_forecast_stops_short"
#: How long a chosen entity may stay silent before it is reported (#2436):
#: well past a restart's race to first state.
UNAVAILABLE_GRACE = timedelta(hours=1)
# Home Assistant's own entity id shape (core.valid_entity_id).
_ENTITY_ID = re.compile(r"^(?!.+__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)$")
#: Settings whose entity can read `unavailable` as its real answer: an EV
#: away from home (#2014 reports a list that never matches instead), and
#: its session and second-charger entities, read the same way (#2652).
_UNAVAILABLE_IS_AN_ANSWER = frozenset(
    {
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_CHARGER_CAR_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_CAR_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
    }
)
# Nimbus could not make a plan for PLAN_FAILING_AFTER cycles in a row
# (household, 22 Oct 2026): the solver gave up, or proved no plan meets the
# settings. One Repair, worded by which; it clears on the next good plan.
KIND_PLAN_FAILING = "plan_failing"
KIND_PLAN_FAILING_ERROR = "plan_failing_error"
KIND_PLAN_FAILING_INFEASIBLE = "plan_failing_infeasible"
#: Five one-minute cycles: when the battery forecast also turns unavailable
#: on a solver that keeps giving up (solver_publish, #757).
PLAN_FAILING_AFTER = 5

# nimbus #1800: number.py's floor for these, which a fresh install starts on.
PLACEHOLDER_FLOOR = 0.1
# (key, what the household sees, where it is on the Solver tab).
_PLACEHOLDER_SETTINGS: tuple[tuple[str, str, str], ...] = (
    (CONF_SOLVER_BATTERY_CAPACITY_KWH, "Battery capacity", "Battery card"),
    (CONF_SOLVER_MAX_CHARGE_KW, "Max charge power", "Battery card"),
    (CONF_SOLVER_MAX_DISCHARGE_KW, "Max discharge power", "Battery card"),
    (CONF_SOLVER_GRID_MAX_IMPORT_KW, "Grid max import", "Grid and fees card"),
)
# Every number the two checks read, for async_refresh_health.
SETTING_KEYS: tuple[str, ...] = (
    *(key for key, _label, _where in _PLACEHOLDER_SETTINGS),
    CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
    CONF_SOLVER_BATTERY_MAX_SOC_PERCENT,
    CONF_SOLVER_CHARGE_BY_PERCENT,
)

# Required Solver inputs and the name the household sees for each.
_REQUIRED_SOLVER_INPUTS: tuple[tuple[str, str], ...] = (
    (CONF_SOLVER_BATTERY_SOC_SENSOR, "battery state of charge"),
    (CONF_SOLVER_LOAD_FORECAST_SENSOR, "household load forecast"),
    (CONF_SOLVER_SOLAR_FORECAST_SENSOR, "solar forecast"),
    (CONF_SOLVER_IMPORT_PRICE_SENSOR, "import price"),
    (CONF_SOLVER_EXPORT_PRICE_SENSOR, "export price"),
)


@dataclass(frozen=True)
class HealthIssue:
    """One Repair. `key` is unique within the hub (forms the issue_id)."""

    key: str
    kind: str  # the translation_key
    placeholders: Mapping[str, str] = field(default_factory=dict)


def evaluate_health(
    *,
    options: Mapping[str, Any],
    forecasts: Iterable[tuple[str, str, Mapping[str, Any] | None]],
    hub_up_for: timedelta,
    energy_unit_inputs: Iterable[tuple[str, str, str]] = (),
    non_power_unit_inputs: Iterable[tuple[str, str, str]] = (),
    frozen_price_inputs: Iterable[tuple[str, str, str]] = (),
    fees_doubled: tuple[str, str] | None = None,
    fees_on_tariff: tuple[str, str] | None = None,
    regional_forecast_missing: tuple[str, str] | None = None,
    stuck_regional_spot: tuple[str, int, int] | None = None,
    settlement_stale: tuple[str, str, int] | None = None,
    settings: Mapping[str, float] | None = None,
    has_load_forecast: bool = False,
    failed_streak: Mapping[str, Any] | None = None,
    availability_mismatches: Iterable[tuple[str, str, str, tuple[str, ...], str]] = (),
    tabs_card_missing: bool = False,
    unavailable_entities: Iterable[tuple[str, str, str]] = (),
    days_without_solar: Iterable[str] = (),
    not_recorded: Iterable[str] = (),
) -> list[HealthIssue]:
    """Every current setup gap. Pure.

    `forecasts` is (subentry_id, title, coordinator data or None) for each Load
    and Power Signal. `energy_unit_inputs` is power_input_check's
    (setting, entity_id, unit) list. `fees_doubled` is (flex_up entity, listed
    fees) from pricing_autodetect, or None; `fees_on_tariff` the same for a
    NEM PD7DAY import tariff (#1581). `settings` is the live value of each
    `SETTING_KEYS` number that exists; a missing one is not checked (#1800).
    `failed_streak` is solver_publish.failed_streak(): consecutive cycles
    without an optimal plan. `availability_mismatches` is (subentry_id,
    participant name, availability entity, states it reported, the configured
    list) for each participant whose list matched none of them (#2014).
    `tabs_card_missing` is `tabs_card_missing()` of the stored dashboards.
    `unavailable_entities` is `unavailable_too_long()`: (entity, where it is
    used, since when) for each chosen entity silent past `UNAVAILABLE_GRACE`.
    `stuck_regional_spot` is price_blend's (sensor, intervals with a value,
    retail intervals) when the regional spot sensor has stopped updating.
    `settlement_stale` is `settlement_history_stale()`: (sensor, newest settled
    day, days behind) when the P2P settlement history has stopped advancing.
    `days_without_solar` is the solver's `solar.days_without_solar()`: the
    plan's days (ISO dates) its solar forecast does not reach.
    `not_recorded` is `recording.not_recorded()`: sensors whose history Nimbus
    reads and Home Assistant is not keeping (nimbus-issues #63).
    """
    issues: list[HealthIssue] = []
    unrecorded = [f"- `{entity_id}`" for entity_id in not_recorded]
    if unrecorded:
        issues.append(
            HealthIssue(
                key=KIND_NOT_RECORDED,
                kind=KIND_NOT_RECORDED,
                placeholders={"sensors": "\n".join(unrecorded)},
            )
        )
    for entity_id, where, since in unavailable_entities:
        issues.append(
            HealthIssue(
                key=f"{KIND_ENTITY_UNAVAILABLE}_{entity_id}",
                kind=KIND_ENTITY_UNAVAILABLE,
                placeholders={"entity": entity_id, "where": where, "since": since},
            )
        )
    if tabs_card_missing:
        issues.append(
            HealthIssue(key=KIND_TABS_CARD_MISSING, kind=KIND_TABS_CARD_MISSING)
        )

    for subentry_id, name, entity_id, seen, listed in availability_mismatches:
        issues.append(
            HealthIssue(
                key=f"{KIND_AVAILABILITY_MISMATCH}_{subentry_id}",
                kind=KIND_AVAILABILITY_MISMATCH,
                placeholders={
                    "name": name,
                    "entity": entity_id,
                    "seen": ", ".join(seen),
                    "listed": listed or "(none)",
                    "days": str(AVAILABILITY_WINDOW.days),
                },
            )
        )

    if hub_up_for >= TRAIN_GRACE:
        for subentry_id, title, data in forecasts:
            data = data or {}
            if (
                data.get("trained_at")
                or data.get("forecast")
                or data.get("forecast_readiness") == "ready"
            ):
                continue  # trained, or a deterministic load that needs no model
            reason = data.get("last_retrain_error")
            if not reason and data.get("forecast_readiness") == "incomplete_rule":
                # nimbus #1575: an expected power without both schedule hours
                # is a configuration gap, not missing history.
                reason = (
                    "it has an expected power but not both schedule hours, so "
                    "its fixed-hours rule cannot run; set the start and end "
                    "hours, or remove the expected power to let it learn"
                )
            issues.append(
                HealthIssue(
                    key=f"{KIND_NOT_TRAINED}_{subentry_id}",
                    kind=KIND_NOT_TRAINED,
                    placeholders={
                        "name": title,
                        "reason": str(reason).strip()
                        if reason
                        else "it has not found enough usable history yet",
                    },
                )
            )

    frozen = list(frozen_price_inputs)
    if frozen:
        issues.append(
            HealthIssue(
                key=KIND_FROZEN_PRICE,
                kind=KIND_FROZEN_PRICE,
                placeholders={
                    "inputs": "\n".join(
                        f"- {label}: `{eid}` ({why})" for label, eid, why in frozen
                    )
                },
            )
        )

    non_power = list(non_power_unit_inputs)
    if non_power:
        issues.append(
            HealthIssue(
                key=KIND_NON_POWER_UNIT,
                kind=KIND_NON_POWER_UNIT,
                placeholders={
                    "inputs": "\n".join(
                        f"- {label}: `{eid}` reports {unit}"
                        for label, eid, unit in non_power
                    )
                },
            )
        )

    energy = list(energy_unit_inputs)
    if energy:
        issues.append(
            HealthIssue(
                key=KIND_ENERGY_UNIT,
                kind=KIND_ENERGY_UNIT,
                placeholders={
                    "inputs": "\n".join(
                        f"- {label}: `{eid}` reports {unit}"
                        for label, eid, unit in energy
                    )
                },
            )
        )

    if fees_doubled is not None:
        flex_up, listed = fees_doubled
        issues.append(
            HealthIssue(
                key=KIND_FEES_DOUBLED,
                kind=KIND_FEES_DOUBLED,
                placeholders={"flex_up": flex_up, "fees": listed},
            )
        )

    if fees_on_tariff is not None:
        tariff, listed = fees_on_tariff
        issues.append(
            HealthIssue(
                key=KIND_FEES_ON_TARIFF,
                kind=KIND_FEES_ON_TARIFF,
                placeholders={"tariff": tariff, "fees": listed},
            )
        )

    if regional_forecast_missing is not None:
        found, where = regional_forecast_missing
        issues.append(
            HealthIssue(
                key=KIND_NO_REGIONAL_FORECAST,
                kind=KIND_NO_REGIONAL_FORECAST,
                placeholders={"found": found, "where": where},
            )
        )

    if stuck_regional_spot is not None:
        sensor, covered, total = stuck_regional_spot
        issues.append(
            HealthIssue(
                key=KIND_STUCK_REGIONAL_SPOT,
                kind=KIND_STUCK_REGIONAL_SPOT,
                placeholders={
                    "sensor": sensor,
                    "covered": str(covered),
                    "total": str(total),
                },
            )
        )

    if settlement_stale is not None:
        sensor, newest, days = settlement_stale
        issues.append(
            HealthIssue(
                key=KIND_SETTLEMENT_STALE,
                kind=KIND_SETTLEMENT_STALE,
                placeholders={"sensor": sensor, "newest": newest, "days": str(days)},
            )
        )

    issues += _settings_issues(settings or {})

    if has_load_forecast and not options.get(
        CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR
    ):
        issues.append(
            HealthIssue(key=KIND_WHOLE_HOUSE_UNSET, kind=KIND_WHOLE_HOUSE_UNSET)
        )

    missing = [label for key, label in _REQUIRED_SOLVER_INPUTS if not options.get(key)]
    if missing:
        issues.append(
            HealthIssue(
                key=KIND_SOLVER_INPUT,
                kind=KIND_SOLVER_INPUT,
                placeholders={"inputs": ", ".join(missing)},
            )
        )

    short_days = [_day_words(d) for d in days_without_solar]
    if short_days:
        issues.append(
            HealthIssue(
                key=KIND_SOLAR_FORECAST_SHORT,
                kind=KIND_SOLAR_FORECAST_SHORT,
                placeholders={
                    "days": ", ".join(short_days[:-1]) + " and " + short_days[-1]
                    if len(short_days) > 1
                    else short_days[0]
                },
            )
        )

    plan_failing = _plan_failing_issue(failed_streak)
    if plan_failing is not None:
        issues.append(plan_failing)
    return issues


def _day_words(iso: str) -> str:
    """'2026-12-03' as 'Thu 3 Dec'; anything else as it came."""
    try:
        day = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{day:%a} {day.day} {day:%b}"


def _plan_failing_issue(streak: Mapping[str, Any] | None) -> HealthIssue | None:
    """The Repair for a solver that has not made a plan for
    PLAN_FAILING_AFTER cycles in a row, worded by why."""
    count = int((streak or {}).get("count") or 0)
    if count < PLAN_FAILING_AFTER:
        return None
    since = str((streak or {}).get("since") or "")
    try:
        since = datetime.fromisoformat(since).strftime("%H:%M")
    except ValueError:
        pass
    infeasible = (streak or {}).get("status") == "infeasible"
    placeholders = {
        "cycles": str(count),
        "since": since or "unknown",
        "reason": str((streak or {}).get("raw_status") or "not reported"),
    }
    if infeasible:
        placeholders["causes"] = _infeasible_causes_text((streak or {}).get("causes"))
    return HealthIssue(
        key=KIND_PLAN_FAILING,
        kind=KIND_PLAN_FAILING_INFEASIBLE if infeasible else KIND_PLAN_FAILING_ERROR,
        placeholders=placeholders,
    )


#: The Repair's advice when no diagnosis has run yet.
_CAUSES_UNKNOWN = (
    "Check for a recent change that cannot all be met at once: battery Min or "
    "Max SoC, charge or discharge limits, grid import or export limits, or a "
    "load that must run within a window."
)


def _infeasible_causes_text(causes: Any) -> str:
    """nimbus #2127: the settings the solver's diagnosis named, each of which
    on its own makes a plan possible when relaxed."""
    if causes is None:
        return _CAUSES_UNKNOWN
    if not causes:
        return (
            "Nimbus re-planned with each setting relaxed on its own, and none "
            "alone makes a plan possible: more than one setting conflicts. "
            + _CAUSES_UNKNOWN
        )
    return (
        "Nimbus re-planned with each setting relaxed on its own. A plan becomes "
        "possible when any one of these is relaxed: "
        + "; ".join(f"**{c}**" for c in causes)
        + ". Check which of them changed recently."
    )


def _solver_publish_module() -> Any:
    """The solver_publish the running solver loaded, or None: importing it
    here would load the whole solver on the event loop."""
    import sys

    return sys.modules.get(f"{__package__}.solver_publish") or sys.modules.get(
        "solver_publish"
    )


def settlement_history_stale(
    sensor: str | None, attributes: Mapping[str, Any] | None, today: date
) -> tuple[str, str, int] | None:
    """(sensor, newest settled day, days behind) when the P2P settlement
    history's newest settled day is more than SETTLEMENT_STALE_AFTER_DAYS
    before `today`, else None. The newest day is the sensor's `newest`
    attribute, or the newest key of its `history`. Unreadable data is not
    known to be wrong and answers None. Pure."""
    if not sensor or not attributes:
        return None
    newest = attributes.get("newest")
    if not newest:
        history = attributes.get("history")
        if isinstance(history, Mapping) and history:
            newest = max(str(k) for k in history)
    try:
        day = date.fromisoformat(str(newest))
    except ValueError:
        return None
    behind = (today - day).days
    if behind <= SETTLEMENT_STALE_AFTER_DAYS:
        return None
    return sensor, day.isoformat(), behind


def _settlement_stale(
    hass: Any, options: Mapping[str, Any]
) -> tuple[str, str, int] | None:
    """settlement_history_stale() of the configured sensor, today in HA's
    local time zone. Never raises."""
    sensor = options.get(CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR)
    try:
        state = hass.states.get(sensor) if sensor else None
        from homeassistant.util import dt as dt_util

        today = dt_util.now().date()
        return settlement_history_stale(
            sensor, getattr(state, "attributes", None), today
        )
    except Exception:  # noqa: BLE001 - a health read must never fail the refresh
        return None


def _solver_stuck_regional_spot() -> tuple[str, int, int] | None:
    """price_blend's stuck regional spot finding, only if the solver has
    already loaded it (importing it here would load the solver on the event
    loop)."""
    import sys

    module = sys.modules.get(
        f"{__package__}.solver_inputs.price_blend"
    ) or sys.modules.get("solver_inputs.price_blend")
    try:
        return module.stuck_regional_spot() if module is not None else None
    except Exception:  # noqa: BLE001 - a health read must never fail the refresh
        return None


def _solver_days_without_solar() -> list[str]:
    """The solar inputs' days without a solar forecast, only if the solver has
    already loaded them (importing them here would load the solver on the
    event loop)."""
    import sys

    module = sys.modules.get(f"{__package__}.solver_inputs.solar") or sys.modules.get(
        "solver_inputs.solar"
    )
    try:
        return list(module.days_without_solar()) if module is not None else []
    except Exception:  # noqa: BLE001 - a health read must never fail the refresh
        return []


def _solver_failed_streak() -> Mapping[str, Any] | None:
    """solver_publish's streak, only if the solver has already loaded it."""
    module = _solver_publish_module()
    try:
        return module.failed_streak() if module is not None else None
    except Exception:  # noqa: BLE001 - a health read must never fail the refresh
        return None


async def async_note_solve_outcome(hass: Any, entry: Any) -> None:
    """After each solve: refresh the Repairs at once when the "cannot make a
    plan" state flips, instead of waiting up to REFRESH_INTERVAL. Never
    raises."""
    try:
        failing = _plan_failing_issue(_solver_failed_streak()) is not None
        store = hass.data.setdefault(DOMAIN, {}).setdefault("setup_health", {})
        key = f"{entry.entry_id}:plan_failing"
        if store.get(key, False) != failing:
            store[key] = failing
            await async_refresh_health(hass, entry)
    except Exception:
        _LOGGER.debug("Nimbus: plan-failing check failed", exc_info=True)


def _settings_issues(settings: Mapping[str, float]) -> list[HealthIssue]:
    """nimbus #1800: placeholder and contradictory battery / grid numbers."""
    out: list[HealthIssue] = []
    placeholders = [
        f"- {label} ({where}) is {settings[key]:g}"
        for key, label, where in _PLACEHOLDER_SETTINGS
        if key in settings and settings[key] <= PLACEHOLDER_FLOOR
    ]
    if placeholders:
        out.append(
            HealthIssue(
                key=KIND_PLACEHOLDER_SETTINGS,
                kind=KIND_PLACEHOLDER_SETTINGS,
                placeholders={"settings": "\n".join(placeholders)},
            )
        )

    found: list[str] = []
    low = settings.get(CONF_SOLVER_BATTERY_MIN_SOC_PERCENT)
    high = settings.get(CONF_SOLVER_BATTERY_MAX_SOC_PERCENT)
    if low is not None and high is not None and low >= high:
        found.append(
            f"- Min SoC ({low:g}%) is not below Max SoC ({high:g}%): the "
            "battery has no room to work in."
        )
    target = settings.get(CONF_SOLVER_CHARGE_BY_PERCENT)
    if target is not None and high is not None and 0 < high < target:
        found.append(
            f"- Charge By's target ({target:g}%) is above Max SoC ({high:g}%): "
            "it can never be reached."
        )
    if found:
        out.append(
            HealthIssue(
                key=KIND_CONTRADICTORY_SETTINGS,
                kind=KIND_CONTRADICTORY_SETTINGS,
                placeholders={"settings": "\n".join(found)},
            )
        )
    return out


def _live_settings(hass: Any, entry: Any) -> dict[str, float]:
    """The live value of each SETTING_KEYS number, found by unique_id. Empty
    when they cannot be read: the other checks still run."""
    out: dict[str, float] = {}
    try:
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        for key in SETTING_KEYS:
            entity_id = registry.async_get_entity_id(
                "number", DOMAIN, f"{entry.entry_id}_{key}"
            )
            state = hass.states.get(entity_id) if entity_id else None
            if state is None:
                continue  # absent: not checked
            try:
                out[key] = float(state.state)
            except (AttributeError, TypeError, ValueError):
                continue  # absent, unknown or unavailable: not checked
    except Exception:  # the settings checks are skipped, nothing else
        _LOGGER.debug("Nimbus #1800: settings unreadable", exc_info=True)
        return {}
    return out


async def _async_availability_mismatches(
    hass: Any, entry: Any, state: dict[str, Any], now: datetime
) -> list[tuple[str, str, str, tuple[str, ...], str]]:
    """#2014: each battery participant whose availability list matched none of
    the states its entity reported over `AVAILABILITY_WINDOW`. Read from the
    recorder every `AVAILABILITY_RECHECK`; only that read is kept between
    refreshes, and the lists are matched against it on every refresh, so an
    edited list clears its Repair at once (Mark Purcell's review of #2055).
    An entity with no history yet is not reported."""
    try:
        from .availability import (
            available_states,
            needs_listed_match,
            unmatched_states,
        )
        from .const import (
            CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
            CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
            CONF_BATTERY_PARTICIPANT_NAME,
            SUBENTRY_TYPE_BATTERY_PARTICIPANT,
        )

        checks = []
        for subentry_id, sub in entry.subentries.items():
            if getattr(sub, "subentry_type", None) != SUBENTRY_TYPE_BATTERY_PARTICIPANT:
                continue
            data = dict(sub.data)
            entity_id = data.get(CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY)
            listed = data.get(CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES) or ""
            if entity_id and needs_listed_match(entity_id, listed):
                name = data.get(CONF_BATTERY_PARTICIPANT_NAME) or sub.title
                checks.append((subentry_id, str(name), entity_id, listed))
        found: list[tuple[str, str, str, tuple[str, ...], str]] = []
        if checks:
            entity_ids = tuple(sorted({c[2] for c in checks}))
            cached = state.get("availability")
            if (
                cached is not None
                and cached[1] == entity_ids
                and now - cached[0] < AVAILABILITY_RECHECK
            ):
                seen = cached[2]
            else:
                seen = await _async_states_seen(
                    hass, list(entity_ids), now - AVAILABILITY_WINDOW, now
                )
                state["availability"] = (now, entity_ids, seen)
            for subentry_id, name, entity_id, listed in checks:
                unmatched = unmatched_states(
                    seen.get(entity_id, ()), available_states(entity_id, listed)
                )
                if unmatched:
                    found.append((subentry_id, name, entity_id, unmatched, listed))
        return found
    except Exception:
        _LOGGER.debug("Nimbus: availability check failed", exc_info=True)
        return []


async def _async_states_seen(
    hass: Any, entity_ids: list[str], start: datetime, end: datetime
) -> dict[str, list[Any]]:
    from homeassistant.components.recorder import get_instance, history

    def _read() -> dict[str, list[Any]]:
        return history.get_significant_states(
            hass,
            start,
            end,
            entity_ids=entity_ids,
            significant_changes_only=False,
            no_attributes=True,
        )

    from . import recording

    for eid in entity_ids:
        recording.note_read(hass, eid)
    raw = await get_instance(hass).async_add_executor_job(_read)
    return {
        eid: [getattr(st, "state", None) for st in states]
        for eid, states in raw.items()
    }


def tabs_card_missing(configs: Iterable[Any]) -> bool:
    """Whether some dashboard shows Nimbus cards and none has the Nimbus Tabs
    card. The self-updating dashboard brings its own Help tab, so it counts as
    having the card. Pure: `configs` is each stored dashboard's config."""
    texts = [json.dumps(c) for c in configs if isinstance(c, Mapping)]
    return any('"custom:nimbus-' in t for t in texts) and not any(
        '"custom:nimbus-tabs-card"' in t or '"custom:nimbus"' in t for t in texts
    )


async def _async_dashboard_configs(hass: Any) -> list[Any]:
    """Every UI-stored dashboard's config, read only. YAML dashboards are
    left out: the Tabs card can't save to them."""
    lovelace = hass.data.get("lovelace")
    dashboards = getattr(lovelace, "dashboards", None)
    if dashboards is None and isinstance(lovelace, dict):
        dashboards = lovelace.get("dashboards")
    configs = []
    for dashboard in (dashboards or {}).values():
        if getattr(dashboard, "mode", None) != "storage":
            continue
        try:
            configs.append(await dashboard.async_load(False))
        except Exception:  # an empty dashboard has no config
            _LOGGER.debug("Nimbus: a dashboard could not be read", exc_info=True)
    return configs


def configured_entities(
    parts: Iterable[tuple[str, Mapping[str, Any]]], known_domains: Iterable[str]
) -> dict[str, list[tuple[str, str]]]:
    """Every entity the household chose (#2436): {entity_id: [(part, setting
    key), ...]} from the hub's options and each part's data. A value counts
    when it has Home Assistant's entity id shape and a domain this install
    knows, so a number or a time never does and no field list is kept by
    hand. Availability entities are left out (`_UNAVAILABLE_IS_AN_ANSWER`)."""
    domains = set(known_domains)
    out: dict[str, list[tuple[str, str]]] = {}
    for part, values in parts:
        for key, value in values.items():
            if key in _UNAVAILABLE_IS_AN_ANSWER:
                continue
            for item in value if isinstance(value, (list, tuple)) else (value,):
                if (
                    isinstance(item, str)
                    and _ENTITY_ID.match(item)
                    and item.split(".", 1)[0] in domains
                    and (part, key) not in out.get(item, [])
                ):
                    out.setdefault(item, []).append((part, key))
    return out


def unavailable_too_long(
    chosen: Mapping[str, list[tuple[str, str]]],
    read_state: Any,
    now: datetime,
    hub_since: datetime,
    label: Any = lambda _part, key: key,
    when: Any = str,
) -> list[tuple[str, str, str]]:
    """(entity, where it is used, since when) for each chosen entity that has
    read `unavailable` or `unknown`, or has not existed, for at least
    `UNAVAILABLE_GRACE` (#2436). `read_state(entity_id)` is (state,
    last_changed[, last_reported]) or None. Silence is counted from the later
    of its last change and the hub's start, so a restart never trips it.
    `unknown` that its integration reported within the grace is an answer,
    not silence: a spot rate on the unmatched share reads unknown for hours
    while import is fully matched. `label(part, key)` is how the setting is
    named in that part's own form."""
    out = []
    for entity_id, uses in sorted(chosen.items()):
        reading = read_state(entity_id)
        if reading is None:
            since = hub_since
        else:
            value, changed, *reported = reading
            if value not in ("unavailable", "unknown"):
                continue
            if (
                value == "unknown"
                and reported
                and reported[0] is not None
                and now - reported[0] < UNAVAILABLE_GRACE
            ):
                continue
            since = max(changed, hub_since)
        if now - since < UNAVAILABLE_GRACE:
            continue
        where = "\n".join(f"- {part}: {label(part, key)}" for part, key in uses)
        out.append((entity_id, where, when(since)))
    return out


_FIELD_LABELS: dict[tuple[str, str], str] | None = None
# A label's leading marker (the wizard's "🔴" for a required field) is the
# form's, not the setting's name.
_LABEL_MARKER = re.compile(r"^[^\w(]+")


def _field_labels() -> dict[tuple[str, str], str]:
    """Each wizard field's label by (form, key), from the shipped English
    translations, so a Repair names a setting as its own form does: the same
    key can be worded differently on two kinds of part (`load_sensor` is "Power
    sensor to learn from" on a Load, "Sensor to forecast" on a Power Signal;
    Mark Purcell, #2437 review). The hub's forms are "hub"; a part's is its
    subentry type. Read once; blocking I/O, so called from the executor."""
    global _FIELD_LABELS
    if _FIELD_LABELS is None:
        labels: dict[tuple[str, str], str] = {}
        try:
            from pathlib import Path

            data = json.loads(
                (Path(__file__).parent / "translations" / "en.json").read_text(
                    encoding="utf-8"
                )
            )

            def walk(node: Any, form: str) -> None:
                if isinstance(node, dict):
                    fields = node.get("data")
                    if isinstance(fields, dict):
                        for k, v in fields.items():
                            if isinstance(v, str):
                                labels.setdefault((form, k), _LABEL_MARKER.sub("", v))
                    for child in node.values():
                        walk(child, form)

            for section in ("config", "options"):
                walk(data.get(section), "hub")
            for kind, node in (data.get("config_subentries") or {}).items():
                walk(node, kind)
        except (OSError, ValueError):
            _LOGGER.debug("Nimbus: field labels unreadable", exc_info=True)
        _FIELD_LABELS = labels
    return _FIELD_LABELS


async def _async_unavailable_entities(
    hass: Any, entry: Any, state: dict, now: datetime
) -> list[tuple[str, str, str]]:
    """`unavailable_too_long()` for this hub's chosen entities. Never raises:
    an unreadable state machine leaves this check out of the cycle."""
    try:
        from homeassistant.util import dt as dt_util

        hub = entry.title or "Nimbus"
        parts = [(hub, dict(entry.options))]
        forms = {hub: "hub"}
        for sub_id, sub in entry.subentries.items():
            forms.setdefault(
                getattr(sub, "title", None) or sub_id,
                getattr(sub, "subentry_type", "hub"),
            )
        parts += [
            (
                getattr(sub, "title", None) or sub_id,
                dict(getattr(sub, "data", {}) or {}),
            )
            for sub_id, sub in entry.subentries.items()
        ]
        domains = {s.domain for s in hass.states.async_all()} | set(
            hass.config.components
        )
        chosen = configured_entities(parts, domains)
        if not chosen:
            return []
        labels = await hass.async_add_executor_job(_field_labels)

        def read_state(entity_id: str) -> tuple[str, datetime, datetime | None] | None:
            st = hass.states.get(entity_id)
            if st is None:
                return None
            return (st.state, st.last_changed, getattr(st, "last_reported", None))

        return unavailable_too_long(
            chosen,
            read_state,
            now,
            state["since"],
            label=lambda part, key: (
                labels.get((forms.get(part, "hub"), key))
                or labels.get(("hub", key), key)
            ),
            when=lambda t: dt_util.as_local(t).strftime("%d %b %H:%M"),
        )
    except Exception:  # a diagnostic never fails the refresh
        _LOGGER.debug("Nimbus: chosen-entity check failed", exc_info=True)
        return []


def _issue_id(entry_id: str, key: str) -> str:
    return f"{entry_id}_{key}"


async def async_refresh_health(
    hass: Any, entry: Any, *, now: datetime | None = None
) -> list[HealthIssue]:
    """Bring this hub's Repairs in line with `evaluate_health`. Never raises."""
    try:
        from homeassistant.helpers import issue_registry as ir

        from . import recording
        from .power_input_check import (
            find_energy_unit_inputs,
            find_non_power_unit_inputs,
        )
        from .price_input_check import find_frozen_price_inputs
        from .pricing_autodetect import (
            detect_fees_doubled,
            detect_fees_on_pd7day_tariff,
            detect_missing_regional_forecast,
        )

        store = hass.data.setdefault(DOMAIN, {}).setdefault("setup_health", {})
        state = store.setdefault(
            entry.entry_id, {"since": now or datetime.now(UTC), "ids": set()}
        )
        up_for = (now or datetime.now(UTC)) - state["since"]

        coordinators = getattr(entry, "runtime_data", None) or {}
        forecasts = []
        for subentry_id, coordinator in coordinators.items():
            sub = entry.subentries.get(subentry_id)
            title = getattr(sub, "title", None) or subentry_id
            forecasts.append((subentry_id, title, getattr(coordinator, "data", None)))

        issues = evaluate_health(
            options=dict(entry.options),
            forecasts=forecasts,
            hub_up_for=up_for,
            energy_unit_inputs=find_energy_unit_inputs(hass, entry),
            non_power_unit_inputs=find_non_power_unit_inputs(hass, entry),
            frozen_price_inputs=find_frozen_price_inputs(hass, dict(entry.options)),
            fees_doubled=detect_fees_doubled(hass, dict(entry.options)),
            fees_on_tariff=detect_fees_on_pd7day_tariff(hass, dict(entry.options)),
            regional_forecast_missing=detect_missing_regional_forecast(
                hass, dict(entry.options)
            ),
            stuck_regional_spot=_solver_stuck_regional_spot(),
            settlement_stale=_settlement_stale(hass, dict(entry.options)),
            settings=_live_settings(hass, entry),
            has_load_forecast=any(
                getattr(sub, "subentry_type", None) == SUBENTRY_TYPE_LOAD
                for sub in entry.subentries.values()
            ),
            failed_streak=_solver_failed_streak(),
            availability_mismatches=await _async_availability_mismatches(
                hass, entry, state, now or datetime.now(UTC)
            ),
            tabs_card_missing=tabs_card_missing(await _async_dashboard_configs(hass)),
            unavailable_entities=await _async_unavailable_entities(
                hass, entry, state, now or datetime.now(UTC)
            ),
            days_without_solar=_solver_days_without_solar(),
            not_recorded=recording.not_recorded(hass),
        )

        current = set()
        for issue in issues:
            issue_id = _issue_id(entry.entry_id, issue.key)
            current.add(issue_id)
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=issue.kind,
                translation_placeholders=dict(issue.placeholders),
            )
        for stale in state["ids"] - current:
            ir.async_delete_issue(hass, DOMAIN, stale)
        state["ids"] = current
        return issues
    except Exception:
        _LOGGER.debug("Nimbus: setup health refresh failed", exc_info=True)
        return []
