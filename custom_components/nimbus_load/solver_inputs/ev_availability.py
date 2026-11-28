"""Charger-aware availability for a vehicle participant, recomputed from the
clock on every solve (#2652).

A Battery Participant used to be either available for the whole plan or held
out of its next hour. A car's real availability depends on where it is now:

* **On its charger, session running**: its full limits, now.
* **On its charger, session off**: nothing for the away hours (someone has to
  start it), then its full limits.
* **On its second charger** (a slower or charge-only one): that charger's own
  limits now; the main charger's after the swap hours, because the owner can
  move the car.
* **Not plugged in**: nothing for the away hours, or until its "return by"
  time if that is later, then its full limits.

Two more rules sit on top:

* **Plugged-in-only window** (say 22:00 to 06:00): in the current or next one,
  nobody moves a car, so each car has only what it is plugged into now. Later
  occurrences are unrestricted.
* **Per-plug discharge budget**: a car that ends a discharge session after so
  many kWh has only what is left of this plug-in until it is replugged. That
  holds for the dead band (replugging takes someone a while) and through the
  current or next plugged-in-only window; after the dead band a replug is
  assumed.

Every time above is measured from this solve's first period, so the windows
roll forward until the car is really moved, and a planned action behind one is
re-planned, not dropped.

Pure: no Home Assistant import. `read()` turns the participant's own entities
into a `Reading`; `schedule()` turns that into per-period limits the LP takes
as bounds (`BatteryConfig.charge_limit_kw_by_period` and its neighbours).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

try:
    from .. import availability
    from ..const import (
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
        CONF_BATTERY_PARTICIPANT_AWAY_HOURS,
        CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW,
        CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW,
        CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END,
        CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START,
        CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_CHARGE_KW,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_DISCHARGE_KW,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_SWAP_HOURS,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH,
        CONF_BATTERY_PARTICIPANT_SESSION_DEAD_BAND_HOURS,
        CONF_BATTERY_PARTICIPANT_SESSION_ENERGY_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_STATES,
        DEFAULT_PARTICIPANT_AWAY_HOURS,
        DEFAULT_PARTICIPANT_SESSION_DEAD_BAND_HOURS,
        DEFAULT_PARTICIPANT_SWAP_HOURS,
    )
except ImportError:  # pragma: no cover - standalone/cron path
    import availability  # type: ignore[no-redef]
    from const import (  # type: ignore[no-redef]
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
        CONF_BATTERY_PARTICIPANT_AWAY_HOURS,
        CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW,
        CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW,
        CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END,
        CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START,
        CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_CHARGE_KW,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_DISCHARGE_KW,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_SWAP_HOURS,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH,
        CONF_BATTERY_PARTICIPANT_SESSION_DEAD_BAND_HOURS,
        CONF_BATTERY_PARTICIPANT_SESSION_ENERGY_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
        CONF_BATTERY_PARTICIPANT_SESSION_STATES,
        DEFAULT_PARTICIPANT_AWAY_HOURS,
        DEFAULT_PARTICIPANT_SESSION_DEAD_BAND_HOURS,
        DEFAULT_PARTICIPANT_SWAP_HOURS,
    )

#: Where the car is, as the plan reads it.
ON_CHARGER = "on_charger"
SESSION_OFF = "on_charger_session_off"
ON_SECOND_CHARGER = "on_second_charger"
NOT_PLUGGED_IN = "not_plugged_in"

#: Less than this left of a per-plug budget counts as spent: a session that
#: stops a few Wh short cannot be restarted for them.
SPENT_KWH: float = 0.1

#: The settings that turn the model on. A participant with none of them is
#: planned exactly as before it existed.
MODEL_KEYS: tuple[str, ...] = (
    CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
    CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
    CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START,
    CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END,
    CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH,
)

#: The entities whose state decides the schedule, with the setting that lists
#: each one's "yes" states (None: any change of state counts). The re-solve
#: watcher (participant_watch.py) listens to these.
WATCHED_ENTITY_KEYS: tuple[tuple[str, str | None], ...] = (
    (
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
    ),
    (
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES,
    ),
    (CONF_BATTERY_PARTICIPANT_SESSION_ENTITY, CONF_BATTERY_PARTICIPANT_SESSION_STATES),
    (CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY, None),
    (CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY, None),
)

_ENERGY_TO_KWH: dict[str, float] = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}


@dataclass(frozen=True)
class Settings:
    """One participant's own figures. `max_*` are its main charger's."""

    max_charge_kw: float
    max_discharge_kw: float
    away_hours: float = DEFAULT_PARTICIPANT_AWAY_HOURS
    second_charge_kw: float = 0.0
    second_discharge_kw: float = 0.0
    swap_hours: float = DEFAULT_PARTICIPANT_SWAP_HOURS
    plugged_only_start: time | None = None
    plugged_only_end: time | None = None
    session_budget_kwh: float | None = None
    dead_band_hours: float = DEFAULT_PARTICIPANT_SESSION_DEAD_BAND_HOURS


@dataclass(frozen=True)
class Reading:
    """What the participant's entities say now."""

    on_charger: bool
    on_second_charger: bool = False
    #: None when no session entity is set: plugged in then means running.
    session_running: bool | None = None
    return_by: datetime | None = None
    second_charger_until: datetime | None = None
    #: None when unset or unreadable: read as nothing discharged yet.
    session_discharged_kwh: float | None = None


@dataclass(frozen=True)
class Schedule:
    """Per-period limits for one solve."""

    state: str
    charge_kw: tuple[float, ...]
    discharge_kw: tuple[float, ...]
    #: Periods in which the car draws through its second charger, so it is
    #: not on the shared (main) charger's group.
    off_shared_charger: frozenset[int]
    #: The periods that share what is left of this plug-in's budget, and how
    #: much that is. Empty and None with no budget, or with nothing left (the
    #: discharge limits are then already 0 in those periods).
    budget_periods: frozenset[int]
    budget_kwh: float | None
    #: When the plan first assumes the main charger again; None while on it.
    main_charger_from: datetime | None
    #: The plugged-in-only window this solve applies, if one is set.
    window: tuple[datetime, datetime] | None


def model_configured(data: Mapping[str, Any]) -> bool:
    """True when the participant sets anything that turns the model on."""
    return any(data.get(key) not in (None, "") for key in MODEL_KEYS)


def parse_time(value: object) -> time | None:
    """A form's time of day ("22:00:00", "22:00") as a `time`."""
    if isinstance(value, time):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return time.fromisoformat(value.strip())
    except ValueError:
        return None


def parse_when(value: object, now_local: datetime) -> datetime | None:
    """An entity state that names a moment, as an aware datetime: a
    timestamp, an input_datetime's local "YYYY-MM-DD HH:MM:SS", or a time of
    day alone (today's; once it has passed it says nothing)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        of_day = parse_time(text)
        if of_day is None:
            return None
        when = datetime.combine(now_local.date(), of_day)
    if when.tzinfo is None or now_local.tzinfo is None:
        # A naive clock (a caller with no timezone) compares naive times.
        when = when.replace(tzinfo=now_local.tzinfo)
    return when


def settings_from(data: Mapping[str, Any]) -> Settings:
    """The participant's saved fields as `Settings`, blanks at their defaults."""

    def _num(key: str, default: float) -> float:
        raw = data.get(key)
        try:
            return max(0.0, float(raw)) if raw not in (None, "") else default
        except (TypeError, ValueError):
            return default

    budget_raw = data.get(CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH)
    return Settings(
        max_charge_kw=_num(CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW, 0.0),
        max_discharge_kw=_num(CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW, 0.0),
        away_hours=_num(
            CONF_BATTERY_PARTICIPANT_AWAY_HOURS, DEFAULT_PARTICIPANT_AWAY_HOURS
        ),
        second_charge_kw=_num(
            CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_CHARGE_KW, 0.0
        ),
        second_discharge_kw=_num(
            CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_DISCHARGE_KW, 0.0
        ),
        swap_hours=_num(
            CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_SWAP_HOURS,
            DEFAULT_PARTICIPANT_SWAP_HOURS,
        ),
        plugged_only_start=parse_time(
            data.get(CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START)
        ),
        plugged_only_end=parse_time(
            data.get(CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END)
        ),
        session_budget_kwh=(
            None
            if budget_raw in (None, "")
            else _num(CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH, 0.0)
        ),
        dead_band_hours=_num(
            CONF_BATTERY_PARTICIPANT_SESSION_DEAD_BAND_HOURS,
            DEFAULT_PARTICIPANT_SESSION_DEAD_BAND_HOURS,
        ),
    )


def _matches(
    data: Mapping[str, Any],
    get_state: Callable[[str], Any],
    entity_key: str,
    states_key: str,
) -> bool | None:
    """Whether the entity under `entity_key` is in one of its "yes" states;
    None when no entity is set. A missing, unknown or unavailable entity is
    never a yes (availability.py)."""
    entity_id = data.get(entity_key)
    if not entity_id:
        return None
    state = get_state(entity_id)
    return state is not None and availability.is_available(
        getattr(state, "state", None),
        availability.available_states(entity_id, data.get(states_key)),
    )


def _energy_kwh(state: Any) -> float | None:
    """A session-energy entity's reading in kWh (Wh and MWh converted), or
    None when it is not a finite number."""
    raw = getattr(state, "state", None)
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    unit = str((getattr(state, "attributes", None) or {}).get("unit_of_measurement"))
    return abs(value) * _ENERGY_TO_KWH.get(unit.strip().casefold(), 1.0)


def read(
    data: Mapping[str, Any], get_state: Callable[[str], Any], now_local: datetime
) -> Reading:
    """The participant's entities, read once. `get_state` returns an entity's
    state object (`.state`, `.attributes`) or None."""
    on_charger = _matches(
        data,
        get_state,
        CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
    )
    on_second = _matches(
        data,
        get_state,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES,
    )

    def _when(key: str) -> datetime | None:
        entity_id = data.get(key)
        state = get_state(entity_id) if entity_id else None
        return parse_when(getattr(state, "state", None), now_local)

    energy_entity = data.get(CONF_BATTERY_PARTICIPANT_SESSION_ENERGY_ENTITY)
    return Reading(
        # No availability entity: always on its charger, as before.
        on_charger=True if on_charger is None else on_charger,
        on_second_charger=bool(on_second),
        session_running=_matches(
            data,
            get_state,
            CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
            CONF_BATTERY_PARTICIPANT_SESSION_STATES,
        ),
        return_by=_when(CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY),
        second_charger_until=_when(
            CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY
        ),
        session_discharged_kwh=(
            _energy_kwh(get_state(energy_entity)) if energy_entity else None
        ),
    )


def plugged_only_window(
    now_local: datetime, start: time | None, end: time | None
) -> tuple[datetime, datetime] | None:
    """The current or next occurrence of the daily window, in local time.
    An end at or before the start runs past midnight."""
    if start is None or end is None or start == end:
        return None
    for offset in (-1, 0, 1):
        day = now_local.date() + timedelta(days=offset)
        begins = datetime.combine(day, start, tzinfo=now_local.tzinfo)
        ends = datetime.combine(
            day + timedelta(days=1 if end <= start else 0),
            end,
            tzinfo=now_local.tzinfo,
        )
        if ends > now_local:
            return begins, ends
    return None  # pragma: no cover - tomorrow's window always ends later


def away_until(settings: Settings, reading: Reading, now: datetime) -> datetime:
    """When a car that is not plugged in is planned back: after the away
    hours, or at its "return by" time if that is later."""
    back = now + timedelta(hours=settings.away_hours)
    if reading.return_by is not None and reading.return_by > back:
        return reading.return_by
    return back


def schedule(
    settings: Settings,
    reading: Reading,
    period_starts: Sequence[datetime],
    to_local: Callable[[datetime], datetime] = lambda moment: moment,
) -> Schedule:
    """This solve's per-period charge and discharge limits for one car.

    A period belongs to a window when it starts inside it, the rule the away
    hour has always used."""
    n = len(period_starts)
    if n == 0:
        return Schedule(ON_CHARGER, (), (), frozenset(), frozenset(), None, None, None)
    now = period_starts[0]
    window = plugged_only_window(
        to_local(now), settings.plugged_only_start, settings.plugged_only_end
    )
    in_window = [
        window is not None and window[0] <= to_local(start) < window[1]
        for start in period_starts
    ]
    main = (settings.max_charge_kw, settings.max_discharge_kw)
    second = (settings.second_charge_kw, settings.second_discharge_kw)
    # Once it can be moved, the car takes whichever charger suits the plan.
    either = (max(main[0], second[0]), max(main[1], second[1]))
    nothing = (0.0, 0.0)

    limits: list[tuple[float, float]]
    off_shared: set[int] = set()
    main_from: datetime | None = None
    if reading.on_charger:
        state = ON_CHARGER
        limits = [main] * n
        if reading.session_running is False:
            state = SESSION_OFF
            main_from = now + timedelta(hours=settings.away_hours)
            limits = [nothing if start < main_from else main for start in period_starts]
    elif reading.on_second_charger:
        state = ON_SECOND_CHARGER
        main_from = now + timedelta(hours=settings.swap_hours)
        until = reading.second_charger_until
        if until is not None and until > main_from:
            main_from = until
        limits = []
        for t, start in enumerate(period_starts):
            if start < main_from or in_window[t]:
                limits.append(second)
                off_shared.add(t)
            else:
                limits.append(either)
    else:
        state = NOT_PLUGGED_IN
        main_from = away_until(settings, reading, now)
        limits = [
            nothing if start < main_from or in_window[t] else either
            for t, start in enumerate(period_starts)
        ]

    charge = [c for c, _ in limits]
    discharge = [d for _, d in limits]
    budget_periods: frozenset[int] = frozenset()
    budget_kwh: float | None = None
    if reading.on_charger and settings.session_budget_kwh is not None:
        left = settings.session_budget_kwh - (reading.session_discharged_kwh or 0.0)
        replug_by = now + timedelta(hours=settings.dead_band_hours)
        held = frozenset(
            t
            for t, start in enumerate(period_starts)
            if start < replug_by or in_window[t]
        )
        if left < SPENT_KWH:
            for t in held:
                discharge[t] = 0.0
        else:
            budget_periods, budget_kwh = held, left

    return Schedule(
        state=state,
        charge_kw=tuple(charge),
        discharge_kw=tuple(discharge),
        off_shared_charger=frozenset(off_shared),
        budget_periods=budget_periods,
        budget_kwh=budget_kwh,
        main_charger_from=main_from,
        window=window,
    )
