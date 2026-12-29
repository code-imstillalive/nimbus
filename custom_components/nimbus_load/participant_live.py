"""A car's departure time and required charge as entities (household and
Chris, 13 Dec 2026: "is it possible to have entities for these 2, to make
changing them regularly far easier?" -- for everyone).

Each Battery Participant gets:

- `time.nimbus_<car>_departure` -- when the car must be ready;
- `number.nimbus_<car>_required_charge_by_departure` -- the charge (%) it
  must hold by then; 0 means no deadline.

Changing one needs no reload: the next solve reads them, the same way a
Controllable Load's live numbers are read (#645). The car's Configure form
keeps its two fields: the latest edit wins. A Configure save is newer than
the entity's value when the form's value changed since the entity last saw
it, so the entity takes the form's value on that reload.

Pure helpers here have no Home Assistant import, so the solver can use them.
"""

from __future__ import annotations

import math
import re
from typing import Any

DEPARTURE_KEY = "battery_participant_departure_hour"
REQUIRED_KEY = "battery_participant_must_have_soc_by_departure_percent"

TIME_SUFFIX = "departure"
NUMBER_SUFFIX = "required_charge_by_departure"

START_COST_KEY = "battery_participant_charge_start_cost"
START_COST_SUFFIX = "charger_start_cost"
#: $ per start for a car: more than the few cents a re-plan gains by
#: swapping solar between the house battery and the car, far less than a
#: real price step. A stationary battery starts at 0.
DEFAULT_CAR_START_COST = 0.10
MIN_CHARGE_KEY = "battery_participant_charge_min_kw"
MIN_CHARGE_SUFFIX = "charger_minimum_kw"
#: A car charger's least charge: 6 A on one phase. A three-phase charger's
#: is about 4.1 kW, which is why each car has its own setting.
DEFAULT_CAR_MIN_CHARGE_KW = 1.4
AWAKE_KEY = "battery_participant_charge_awake_kw"
AWAKE_SUFFIX = "car_awake_draw_kw"
#: What a car draws at the wall while it is awake to charge, on top of the
#: charge (purcell-lab nimbus-issues #42). 0 (off) until the household sets
#: it: a car whose charging efficiency was measured wall to battery already
#: counts it.
DEFAULT_CAR_AWAKE_KW = 0.0

#: Before anything is set: 07:00, and no deadline.
DEFAULT_DEPARTURE_HOURS = 7.0


def slug(title: str) -> str:
    """The same slug as every other per-subentry entity (solver_writer's
    `_slug_for_controllable_load_entity_id`)."""
    out = re.sub(r"[^a-z0-9]+", "_", str(title).lower()).strip("_")
    return out or "load"


def time_entity_id(title: str) -> str:
    return f"time.nimbus_{slug(title)}_{TIME_SUFFIX}"


def number_entity_id(title: str) -> str:
    return f"number.nimbus_{slug(title)}_{NUMBER_SUFFIX}"


#: On "Report as: Automatic", any of these set makes a participant a car
#: (purcell-lab nimbus-issues#36, Mark's site 21 Dec 2026: both cars on
#: Automatic, their departure in the live entities rather than the wizard,
#: so they got no start cost or charger minimum). A trip calendar, a charger
#: session entity or a "this car is on the charger" entity only describe a car.
#: Not the availability entity: a stationary battery can have one too (an
#: online sensor), Mark Purcell's review, 21 Dec 2026.
CAR_KEYS = (
    "battery_participant_trip_calendar_entity",
    "battery_participant_session_entity",
    "battery_participant_charger_car_entity",
    "battery_participant_second_charger_car_entity",
)


def is_car(data: dict) -> bool:
    """A car: set as a vehicle, or on Automatic with a wizard departure hour
    or any of `CAR_KEYS` set. Report as Stationary wins either way. The one
    rule for the start cost, the charger minimum and flex telemetry
    (sensor.py)."""
    kind = data.get("battery_participant_asset_kind") or "auto"
    if kind == "vehicle":
        return True
    if kind == "stationary":
        return False
    return data.get(DEPARTURE_KEY) is not None or any(
        bool(data.get(key)) for key in CAR_KEYS
    )


def start_cost_entity_id(title: str) -> str:
    return f"number.nimbus_{slug(title)}_{START_COST_SUFFIX}"


def min_charge_entity_id(title: str) -> str:
    return f"number.nimbus_{slug(title)}_{MIN_CHARGE_SUFFIX}"


def _live_number(states: Any, entity_id: str, default: float) -> float:
    """A number entity's value when readable and not negative, else `default`."""
    if states is None:
        return default
    entity = states.get(entity_id)
    if entity is None:
        return default
    try:
        value = float(entity.state)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value >= 0.0 else default


def start_cost(data: dict, title: str | None, states: Any, is_car: bool) -> float:
    """A car's charger start cost: its live entity when readable, else the
    default. Anything that is not a car has none: an entity left behind by
    a car since set as stationary is not read."""
    if not is_car:
        return 0.0
    if not title:
        return DEFAULT_CAR_START_COST
    return _live_number(states, start_cost_entity_id(title), DEFAULT_CAR_START_COST)


def min_charge_kw(data: dict, title: str | None, states: Any, is_car: bool) -> float:
    """The least a car's charger runs at while it charges (kW): its live
    entity when readable, else the default. 0 for anything not a car."""
    if not is_car:
        return 0.0
    if not title:
        return DEFAULT_CAR_MIN_CHARGE_KW
    return _live_number(states, min_charge_entity_id(title), DEFAULT_CAR_MIN_CHARGE_KW)


def awake_entity_id(title: str) -> str:
    return f"number.nimbus_{slug(title)}_{AWAKE_SUFFIX}"


def awake_kw(data: dict, title: str | None, states: Any, is_car: bool) -> float:
    """What a car draws while awake to charge (kW, nimbus-issues #42): its
    live entity when readable, else 0. 0 for anything not a car."""
    if not is_car or not title:
        return 0.0
    return _live_number(states, awake_entity_id(title), DEFAULT_CAR_AWAKE_KW)


def state_hours(state: Any) -> float | None:
    """A time entity's state ("07:30:00") as hours (7.5), None if unreadable."""
    try:
        parts = str(state).split(":")
        return int(parts[0]) + int(parts[1]) / 60
    except (IndexError, TypeError, ValueError):
        return None


def state_percent(state: Any) -> float | None:
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return value if 0.0 <= value <= 100.0 else None


def entity_ids(subentry_id: str, title: str | None) -> dict[str, tuple[str, str]]:
    """This car's live entities: the id made from its title -> (domain, unique
    id), so a renamed car's are still found."""
    if not title:
        return {}
    return {
        time_entity_id(title): ("time", f"{subentry_id}_{DEPARTURE_KEY}"),
        number_entity_id(title): ("number", f"{subentry_id}_{REQUIRED_KEY}"),
        start_cost_entity_id(title): ("number", f"{subentry_id}_{START_COST_KEY}"),
        min_charge_entity_id(title): ("number", f"{subentry_id}_{MIN_CHARGE_KEY}"),
        awake_entity_id(title): ("number", f"{subentry_id}_{AWAKE_KEY}"),
    }


def resolve(data: dict, title: str | None, states: Any) -> dict:
    """`data` with the two live entities' values on top. `states` is
    `hass.states` (anything with `.get(entity_id)`), or None.

    Only both entities readable changes anything: then a required charge
    of 0 clears the deadline, and otherwise both entity values are used.
    A missing or unavailable entity leaves the form's values in force."""
    if states is None or not title:
        return data
    t = states.get(time_entity_id(title))
    n = states.get(number_entity_id(title))
    if t is None or n is None:
        return data
    hours = state_hours(t.state)
    percent = state_percent(n.state)
    if hours is None or percent is None:
        return data
    out = dict(data)
    if percent <= 0.0:
        out[DEPARTURE_KEY] = None
        out[REQUIRED_KEY] = None
    else:
        out[DEPARTURE_KEY] = hours
        out[REQUIRED_KEY] = percent
    return out


def departure_index(
    period_starts: list, departure_hours: float, local: Any
) -> int | None:
    """The first period at or after the departure time of day: the first
    period in the departure hour starting at or after its minute, else the
    first period in that hour (a 30-minute period that began at :00 for a
    07:20 departure). `local` converts a period start to local time."""
    hour = int(departure_hours)
    minute = round((departure_hours - hour) * 60)
    first_in_hour = None
    for idx, start in enumerate(period_starts):
        when = local(start)
        if when.hour != hour:
            continue
        if when.minute >= minute:
            return idx
        if first_in_hour is None:
            first_in_hour = idx
    return first_in_hour


def initial(stored: dict | None, form_value: Any, default: Any) -> tuple[Any, Any]:
    """(value to show, form value seen) at setup. A form value that changed
    since it was last seen is a newer edit and wins; otherwise the
    entity's own last value stays."""
    if stored and "value" in stored:
        if form_value != stored.get("form"):
            return (
                form_value if form_value is not None else stored["value"]
            ), form_value
        return stored["value"], form_value
    return (form_value if form_value is not None else default), form_value
