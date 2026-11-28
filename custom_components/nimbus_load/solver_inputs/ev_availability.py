"""Charger-aware availability for a vehicle participant, recomputed from the
clock on every solve (#2652).

A Battery Participant used to be either available for the whole plan or held
out of its next hour. A car's real availability depends on where it is now:

* **On its charger, session running**: its full limits, now.
* **On its charger, session off**: nothing for the away hours (someone has to
  start it), then its full limits.
* **On its second charger** (a slower or charge-only one): that charger's own
  limits now; the main charger's after the swap hours, because the owner can
  move the car (both directions, or discharge only: a setting).
* **Not plugged in**: nothing for the away hours, or until its "return by"
  time if that is later, then its full limits.

Two more rules sit on top:

* **Plugged-in-only window** (say 22:00 to 06:00): in the current or next one,
  nobody moves a car, so each car has only what it is plugged into now. Later
  occurrences are unrestricted.
* **Per-plug discharge budget**: a car that ends a discharge session after so
  much energy has only what is left of this plug-in until it is really
  replugged. With no replug interval set, that holds for the whole plan: no
  replug is assumed. With one set, what is left covers the first interval
  (and the current or next plugged-in-only window), and each later interval
  gets one plug-in's budget at most, never open-ended power.

Every time above is measured from this solve's first period, so the windows
roll forward until the car is really moved, and a planned action behind one is
re-planned, not dropped.

Which car is on a charger two cars share is the installer's to say: the
optional "this car is the one on it" entity (a template that matches the
charger's reading of the connected car to this car, for instance). A sensor
with no on/off state, such as a charger's power, is read against a threshold.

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
    from .. import const as c
except ImportError:  # pragma: no cover - standalone/cron path
    import availability  # type: ignore[no-redef]
    import const as c  # type: ignore[no-redef]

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
    c.CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
    c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
    c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_CAR_ENTITY,
    c.CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START,
    c.CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END,
    c.CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH,
    c.CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_AH,
)

#: The entities whose state says where the car is: (entity setting, the
#: setting listing its "yes" states, the setting holding its threshold).
_STATE_ENTITIES: tuple[tuple[str, str | None, str | None], ...] = (
    (
        c.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
        c.CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
        None,
    ),
    (c.CONF_BATTERY_PARTICIPANT_CHARGER_CAR_ENTITY, None, None),
    (
        c.CONF_BATTERY_PARTICIPANT_SESSION_ENTITY,
        c.CONF_BATTERY_PARTICIPANT_SESSION_STATES,
        c.CONF_BATTERY_PARTICIPANT_SESSION_ABOVE,
    ),
    (
        c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY,
        c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES,
        c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ABOVE,
    ),
    (c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_CAR_ENTITY, None, None),
)
#: The entities that hold a moment: any new value moves a window.
_WHEN_ENTITIES: tuple[str, ...] = (
    c.CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY,
    c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY,
)

_ENERGY_TO_KWH: dict[str, float] = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}
_CHARGE_TO_AH: dict[str, float] = {"ah": 1.0, "mah": 0.001}


@dataclass(frozen=True)
class Settings:
    """One participant's own figures. `max_*` are its main charger's."""

    max_charge_kw: float
    max_discharge_kw: float
    away_hours: float = c.DEFAULT_PARTICIPANT_AWAY_HOURS
    second_charge_kw: float = 0.0
    second_discharge_kw: float = 0.0
    swap_hours: float = c.DEFAULT_PARTICIPANT_SWAP_HOURS
    #: After the swap hours the car may only discharge on its main charger;
    #: it keeps charging at the second charger's rate.
    after_swap_discharge_only: bool = False
    plugged_only_start: time | None = None
    plugged_only_end: time | None = None
    #: How often a replug may be assumed; None: never.
    replug_hours: float | None = None


@dataclass(frozen=True)
class Reading:
    """What the participant's entities say now."""

    on_charger: bool
    on_second_charger: bool = False
    #: None when no session entity is set: plugged in then means running.
    session_running: bool | None = None
    return_by: datetime | None = None
    second_charger_until: datetime | None = None
    #: One plug-in's budget in kWh (an Ah budget converted at the pack
    #: voltage); None with no budget, or an Ah budget and no voltage.
    session_budget_kwh: float | None = None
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
    #: Each entry: periods that together discharge at most that many kWh.
    budgets: tuple[tuple[frozenset[int], float], ...]
    #: What is left of this plug-in's budget (0 once spent); None with no
    #: budget, or while the car is not on its charger.
    budget_left_kwh: float | None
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


def _number(raw: Any) -> float | None:
    """A finite number from a setting or an entity state, else None."""
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def settings_from(data: Mapping[str, Any]) -> Settings:
    """The participant's saved fields as `Settings`, blanks at their defaults."""

    def _num(key: str, default: float) -> float:
        value = _number(data.get(key))
        return default if value is None else max(0.0, value)

    replug = _number(data.get(c.CONF_BATTERY_PARTICIPANT_SESSION_REPLUG_HOURS))
    return Settings(
        max_charge_kw=_num(c.CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW, 0.0),
        max_discharge_kw=_num(c.CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW, 0.0),
        away_hours=_num(
            c.CONF_BATTERY_PARTICIPANT_AWAY_HOURS, c.DEFAULT_PARTICIPANT_AWAY_HOURS
        ),
        second_charge_kw=_num(
            c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_CHARGE_KW, 0.0
        ),
        second_discharge_kw=_num(
            c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_DISCHARGE_KW, 0.0
        ),
        swap_hours=_num(
            c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_SWAP_HOURS,
            c.DEFAULT_PARTICIPANT_SWAP_HOURS,
        ),
        after_swap_discharge_only=(
            data.get(c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_AFTER_SWAP)
            == c.PARTICIPANT_AFTER_SWAP_DISCHARGE_ONLY
        ),
        plugged_only_start=parse_time(
            data.get(c.CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START)
        ),
        plugged_only_end=parse_time(
            data.get(c.CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END)
        ),
        replug_hours=replug if replug is not None and replug > 0.0 else None,
    )


def state_reader(
    data: Mapping[str, Any],
    entity_id: str,
    states_key: str | None,
    above_key: str | None,
) -> Callable[[object], bool]:
    """How one entity's state text is read as yes or no: above its threshold
    (by size, so a charger reporting charging as negative power still
    counts) when one is set, else one of its listed states, else its kind's
    standard one. Missing, unknown and unavailable are never a yes."""
    above = _number(data.get(above_key)) if above_key else None
    if above is not None:
        threshold = above

        def _above(state: object) -> bool:
            value = _number(state)
            return value is not None and abs(value) > threshold

        return _above
    states = availability.available_states(
        entity_id, data.get(states_key) if states_key else None
    )
    return lambda state: availability.is_available(state, states)


def _as_is(state: object) -> object:
    return state


def watch_readers(
    data: Mapping[str, Any],
) -> list[tuple[str, Callable[[object], object]]]:
    """The entities whose change moves this participant's schedule, each with
    how its state is read (participant_watch.py): the state entities by what
    they mean, the two times by any new value. Not the session counter,
    which moves all through a session."""
    found: list[tuple[str, Callable[[object], object]]] = []
    for entity_key, states_key, above_key in _STATE_ENTITIES:
        entity_id = data.get(entity_key)
        if isinstance(entity_id, str) and entity_id:
            found.append(
                (entity_id, state_reader(data, entity_id, states_key, above_key))
            )
    for entity_key in _WHEN_ENTITIES:
        entity_id = data.get(entity_key)
        if isinstance(entity_id, str) and entity_id:
            found.append((entity_id, _as_is))
    return found


def _yes(
    data: Mapping[str, Any], get_state: Callable[[str], Any], index: int
) -> bool | None:
    """Whether `_STATE_ENTITIES[index]`'s entity says yes; None when unset."""
    entity_key, states_key, above_key = _STATE_ENTITIES[index]
    entity_id = data.get(entity_key)
    if not entity_id:
        return None
    read_state = state_reader(data, entity_id, states_key, above_key)
    return read_state(getattr(get_state(entity_id), "state", None))


def _both(first: bool | None, second: bool | None) -> bool | None:
    """Two optional conditions that must both hold; None when neither is set."""
    if first is None:
        return second
    return first if second is None else first and second


def _unit(state: Any) -> str:
    unit = (getattr(state, "attributes", None) or {}).get("unit_of_measurement")
    return str(unit or "").strip().casefold()


def _session_kwh(
    data: Mapping[str, Any], get_state: Callable[[str], Any]
) -> tuple[float | None, float | None]:
    """One plug-in's budget and what this plug-in has discharged, both in
    kWh. A budget or a counter in Ah is converted at the pack voltage (its
    sensor when readable, else the entered figure)."""
    volts: float | None = None
    voltage_entity = data.get(c.CONF_BATTERY_PARTICIPANT_SESSION_PACK_VOLTAGE_ENTITY)
    if voltage_entity:
        volts = _number(getattr(get_state(voltage_entity), "state", None))
    if volts is None or volts <= 0.0:
        volts = _number(data.get(c.CONF_BATTERY_PARTICIPANT_SESSION_PACK_VOLTAGE))
    if volts is not None and volts <= 0.0:
        volts = None

    budget: float | None = None
    budget_ah = _number(data.get(c.CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_AH))
    if budget_ah is not None:
        budget = None if volts is None else max(0.0, budget_ah) * volts / 1000.0
    else:
        budget_kwh = _number(data.get(c.CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH))
        budget = None if budget_kwh is None else max(0.0, budget_kwh)

    used: float | None = None
    counter = data.get(c.CONF_BATTERY_PARTICIPANT_SESSION_ENERGY_ENTITY)
    state = get_state(counter) if counter else None
    value = _number(getattr(state, "state", None))
    if value is not None:
        unit = _unit(state)
        if unit in _CHARGE_TO_AH:
            if volts is not None:
                used = abs(value) * _CHARGE_TO_AH[unit] * volts / 1000.0
        else:
            used = abs(value) * _ENERGY_TO_KWH.get(unit, 1.0)
    return budget, used


def read(
    data: Mapping[str, Any], get_state: Callable[[str], Any], now_local: datetime
) -> Reading:
    """The participant's entities, read once. `get_state` returns an entity's
    state object (`.state`, `.attributes`) or None."""
    # On a charger: its own entity says so, and, where two cars share the
    # charger, the "this car is the one on it" entity agrees.
    on_charger = _both(_yes(data, get_state, 0), _yes(data, get_state, 1))
    on_second = _both(_yes(data, get_state, 3), _yes(data, get_state, 4))

    def _when(key: str) -> datetime | None:
        entity_id = data.get(key)
        state = get_state(entity_id) if entity_id else None
        return parse_when(getattr(state, "state", None), now_local)

    budget, used = _session_kwh(data, get_state)
    return Reading(
        # Neither entity set: always on its charger, as before.
        on_charger=True if on_charger is None else on_charger,
        on_second_charger=bool(on_second),
        session_running=_yes(data, get_state, 2),
        return_by=_when(c.CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY),
        second_charger_until=_when(
            c.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY
        ),
        session_budget_kwh=budget,
        session_discharged_kwh=used,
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


def _budgets(
    settings: Settings,
    reading: Reading,
    period_starts: Sequence[datetime],
    in_window: Sequence[bool],
    main_from: datetime | None,
    discharge: list[float],
) -> tuple[tuple[tuple[frozenset[int], float], ...], float | None]:
    """The per-plug budget as groups of periods with a kWh allowance each,
    and what is left of this plug-in. Zeroes `discharge` where a spent
    plug-in leaves nothing.

    On its charger the car has what is left of this plug-in; anywhere else,
    one fresh plug-in from when it is assumed back. With no replug interval
    that allowance covers the rest of the plan. With one, it covers the first
    interval (and, on the charger, the plugged-in-only window: nobody replugs
    a car then), and each later interval gets one plug-in's budget."""
    budget = reading.session_budget_kwh
    if budget is None:
        return (), None
    now = period_starts[0]
    left: float | None = None
    if reading.on_charger:
        anchor = now
        left = budget - (reading.session_discharged_kwh or 0.0)
        left = 0.0 if left < SPENT_KWH else left
        first_kwh = left
    else:
        anchor = main_from or now
        first_kwh = budget
    interval = settings.replug_hours
    first: set[int] = set()
    later: dict[int, set[int]] = {}
    for t, start in enumerate(period_starts):
        if start < anchor:
            continue
        if interval is None:
            first.add(t)
            continue
        block = int((start - anchor) / timedelta(hours=interval))
        if block == 0 or (reading.on_charger and in_window[t]):
            first.add(t)
        else:
            later.setdefault(block, set()).add(t)
    groups: list[tuple[frozenset[int], float]] = []
    if first_kwh <= 0.0:
        for t in first:
            discharge[t] = 0.0
    elif first:
        groups.append((frozenset(first), first_kwh))
    groups.extend((frozenset(later[block]), budget) for block in sorted(later))
    return tuple(groups), left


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
        return Schedule(ON_CHARGER, (), (), frozenset(), (), None, None, None)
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
        swapped = (
            (second[0], either[1]) if settings.after_swap_discharge_only else either
        )
        limits = []
        for t, start in enumerate(period_starts):
            if start < main_from or in_window[t]:
                limits.append(second)
                off_shared.add(t)
            else:
                limits.append(swapped)
    else:
        state = NOT_PLUGGED_IN
        main_from = away_until(settings, reading, now)
        limits = [
            nothing if start < main_from or in_window[t] else either
            for t, start in enumerate(period_starts)
        ]

    discharge = [d for _, d in limits]
    budgets, left = _budgets(
        settings, reading, period_starts, in_window, main_from, discharge
    )
    return Schedule(
        state=state,
        charge_kw=tuple(c_kw for c_kw, _ in limits),
        discharge_kw=tuple(discharge),
        off_shared_charger=frozenset(off_shared),
        budgets=budgets,
        budget_left_kwh=left,
        main_charger_from=main_from,
        window=window,
    )
