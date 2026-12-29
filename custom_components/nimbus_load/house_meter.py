"""The whole-house meter's history without what the Battery Participants
charged (a tester, 23 Dec 2026).

A car charging inside the house is in the whole-house meter, and it is also
planned on its own as a Battery Participant. `participants_charging_now_kw()`
(solver_inputs/extra_batteries.py) takes it off the plan's current minute;
the forecast still learned from the meter with the car in it, so a morning
the car usually charged was forecast at 13 kW and the car planned on top.
This is the same rule over a stretch of history. No Home Assistant imports.
"""

from __future__ import annotations

import math
from datetime import datetime

from .const import (
    PARTICIPANT_CHARGER_METERING_INSIDE,
    PARTICIPANT_CHARGER_METERING_OUTSIDE,
)

Events = list[tuple[datetime, float]]

#: The two sensors update at different moments: the room Automatic allows
#: before it calls a charge too big to be inside the meter.
METER_SLACK_KW = 0.5
METER_SLACK_SHARE = 0.10


def take_off(house_kw: float, charging: list[tuple[float, str | None]]) -> float:
    """`house_kw` less the charging that is inside the meter. `charging` is
    one (kW, metering setting) per participant."""
    room = house_kw
    total = 0.0
    for kw, metering in charging:
        if kw <= 0.0 or metering == PARTICIPANT_CHARGER_METERING_OUTSIDE:
            continue
        slack = max(METER_SLACK_KW, METER_SLACK_SHARE * kw)
        if metering != PARTICIPANT_CHARGER_METERING_INSIDE and kw > room + slack:
            continue
        room = max(0.0, room - kw)
        total += kw
    return max(0.0, house_kw - total) if total > 0.0 else house_kw


def while_home(charging: Events, home: list[tuple[datetime, bool]]) -> Events:
    """A car's charging history, zero while the car is somewhere else
    (nimbus-issues #43: a car charging elsewhere was taken off a house meter
    that never carried it). `home` is change-only, from its Availability
    sensor. Before the sensor's first record nothing is known, and the
    charging counts, as it does with no sensor at all."""
    if not charging or not home:
        return charging
    merged = [(t, 0, v) for t, v in charging] + [(t, 1, h) for t, h in home]
    merged.sort(key=lambda e: e[0])
    kw: float | None = None
    here = True
    out: Events = []
    for n, (t, i, v) in enumerate(merged):
        if i == 0:
            kw = v
        else:
            here = bool(v)
        if kw is None or (n + 1 < len(merged) and merged[n + 1][0] == t):
            continue
        out.append((t, kw if here else 0.0))
    return out


#: A charger reading less than this is idle.
CHARGING_KW = 0.1


def leave_out_before(
    house: Events,
    charger: Events,
    since: datetime,
    hourly_before: datetime | None = None,
) -> tuple[Events, Events]:
    """(`house`, `charger`) for a charger whose sensor is right only from
    `since` on. Before that day its reading is not taken off; the house has a
    gap (NaN) for as long as the charger shows charging, since how much of it
    was in the meter is not known (Mark Purcell, 29 Dec 2026). Points before
    `hourly_before` are hourly means, not changes."""
    trusted = [e for e in charger if e[0] >= since]
    first_change = since if hourly_before is None else min(since, hourly_before)
    if hourly_before is None:
        out: Events = []
        rest, changes = house, charger
    else:
        means = {t: v for t, v in charger if t < first_change}
        out = [
            (t, math.nan if means.get(t, 0.0) > CHARGING_KW else v)
            for t, v in house
            if t < first_change
        ]
        rest = [e for e in house if e[0] >= first_change]
        changes = [e for e in charger if e[0] >= hourly_before]
    # One walk over both: the house's own points, and where the charger starts
    # or stops before `since`, where it is taken to stop.
    walk = [(t, 1, v) for t, v in changes if t < since] + [(since, 1, 0.0)]
    walk = sorted([(t, 0, v) for t, v in rest] + walk, key=lambda e: e[0])
    held: float | None = None
    taking = 0.0
    points: dict[datetime, float] = {}
    for t, kind, v in walk:
        before = taking > CHARGING_KW
        if kind == 0:
            held = v
        else:
            taking = v if math.isfinite(v) else 0.0
        if held is not None and (kind == 0 or before != (taking > CHARGING_KW)):
            points[t] = math.nan if taking > CHARGING_KW else held
    last = next((v for t, v in reversed(changes) if t < since), 0.0)
    if last > 0.0 and (not trusted or trusted[0][0] > since):
        trusted.insert(0, (since, last))  # still charging as the day begins
    return out + sorted(points.items()), trusted


def without_charging(
    house: Events,
    cars: list[tuple[Events, str | None]],
    hourly_before: datetime | None = None,
) -> Events:
    """`_changes_without_charging`, and for the part before `hourly_before`
    (Home Assistant's hourly statistics) the hour's mean less each car's mean
    of the same hour. An hour a car has no mean for is an hour it did not
    report, asleep or away: it was held at its last charging power until it
    woke, and taken off the house all that time (26 Dec 2026)."""
    if hourly_before is None or not any(events for events, _m in cars):
        return _changes_without_charging(house, cars)
    by_hour = [
        ({t: v for t, v in events if t < hourly_before}, metering)
        for events, metering in cars
    ]
    older = [
        (
            t,
            v
            if not math.isfinite(v)
            else take_off(
                v,
                [
                    (kw if math.isfinite(kw := hours.get(t, 0.0)) else 0.0, metering)
                    for hours, metering in by_hour
                ],
            ),
        )
        for t, v in house
        if t < hourly_before
    ]
    return older + _changes_without_charging(
        [e for e in house if e[0] >= hourly_before],
        [([e for e in events if e[0] >= hourly_before], m) for events, m in cars],
    )


def _changes_without_charging(
    house: Events, cars: list[tuple[Events, str | None]]
) -> Events:
    """The house meter's change-only history with the cars' charging taken
    off: one point wherever the meter or a car changed, from the meter's first
    point on. A value holds until the next one. A gap (NaN) in the meter stays
    a gap; a gap in a car's reading counts as no charging, so the meter is
    used as it is. `cars` is one (charging kW history, metering) each."""
    if not house or not any(events for events, _m in cars):
        return house
    merged = [(t, 0, v) for t, v in house]
    for i, (events, _m) in enumerate(cars, start=1):
        merged += [(t, i, v) for t, v in events]
    merged.sort(key=lambda e: e[0])
    now = [0.0] * len(cars)
    metering = [m for _e, m in cars]
    meter: float | None = None
    out: Events = []
    for n, (t, i, v) in enumerate(merged):
        if i == 0:
            meter = v
        else:
            now[i - 1] = v if math.isfinite(v) else 0.0
        if meter is None or (n + 1 < len(merged) and merged[n + 1][0] == t):
            continue  # before the meter's first point, or more at this time
        if math.isfinite(meter):
            out.append((t, take_off(meter, list(zip(now, metering, strict=True)))))
        elif i == 0 or not out or math.isfinite(out[-1][1]):
            out.append((t, meter))
    return out
