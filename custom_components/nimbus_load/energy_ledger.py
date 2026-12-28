"""The nightly record: what the plan said the night would do, what the meters
say it did, and where every kWh went.

Pure functions, no Home Assistant imports. `night_record.py` feeds them.

The night is taken from the plan itself: the longest run of clock hours in
which the battery is discharging, or the sun gives less than the house uses and
the battery isn't being charged. So it fits any latitude, season, tariff and set
of blocks, and no hour is named here.

**One balance, nothing folded away:**

    battery out - battery in + solar + bought
        = house + cars outside the house meter + exported + REMAINDER

The remainder is what no reading accounts for: conversion between the battery's
terminals and the meter, a load the house meter doesn't see, or two meters that
disagree. It is always shown as its own line, never hidden in another one.

**Two opinions.** The balance uses the meters the plan itself is made from. The
Energy dashboard's counters, where there are any, are the second opinion: a term
on which the two differ is named (`second_opinion`), because a plan can only be
as right as the meter it is judged by.

**The miss** is judged on the whole night: the battery level it ended at, plus
buying the plan didn't foresee, in kWh. Its causes (starting level, house,
export, solar, battery and losses) always add up to it, because one patched on
its own can make the plan worse: they partly cancel.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

HOUR = timedelta(hours=1)
#: Shorter runs than this are not a night (a cloudy hour, a price spike).
MIN_NIGHT_HOURS = 4
#: A longer run than this has a day in it: in a dark winter the sun may not
#: cover the house for days (nimbus #2895, noosso).
MAX_NIGHT_HOURS = 18
#: What such a night keeps of the light on either side of the dark.
LIGHT_KEPT_HOURS = 2
#: Less sun than this in an hour is dark, kWh.
DARK_KWH = 0.05
#: How far ahead the night is looked for.
LOOK_AHEAD_HOURS = 30
#: A run starting later than this is the night after.
LATEST_START_HOURS = 18
#: An hour exporting less than this is "quiet".
QUIET_EXPORT_KWH = 0.3
#: Nights kept, and needed before a night can be called unusual.
KEEP_NIGHTS = 90
WATCH_MIN_NIGHTS = 7
WATCH_NIGHTS = 14
#: The smallest change worth a word: kW in quiet hours, share of what flowed
#: in exporting hours. Below these the meters' own noise is as large.
WATCH_QUIET_KW = 0.07
WATCH_SHARE = 0.005

TERMS = ("house", "solar", "grid_in", "grid_out", "battery_out", "battery_in")


def number(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _spans(
    rows: Sequence[Mapping[str, Any]],
) -> list[tuple[datetime, datetime, Mapping[str, Any]]]:
    """The published plan's rows with when each starts and ends."""
    spans = []
    for row in rows:
        when = row.get("time")
        if isinstance(when, str):
            try:
                when = datetime.fromisoformat(when)
            except ValueError:
                continue
        hours = number(row.get("hours"))
        if isinstance(when, datetime) and hours:
            spans.append((when, when + timedelta(hours=hours), row))
    return spans


def home_rows(
    rows: Sequence[Mapping[str, Any]], batteries: Any
) -> list[Mapping[str, Any]]:
    """The plan's rows for the home battery alone. The published ones add every
    battery up, so with a car in the plan their level is home and car mixed,
    which no meter reads. What the plan gives the cars becomes `cars_kw`."""
    if not isinstance(batteries, list) or len(batteries) < 2:
        return list(rows)

    def by_time(battery: Mapping[str, Any]) -> dict[Any, Mapping[str, Any]]:
        return {r.get("time"): r for r in battery.get("forecast") or []}

    home, *cars = [by_time(b) for b in batteries]
    out = []
    for row in rows:
        when = row.get("time")
        mine, theirs = home.get(when), [car.get(when) for car in cars]
        if mine is None or any(r is None for r in theirs):
            continue  # not known for each battery: a gap, never a mixture
        into_cars = sum(
            (number(r.get("charge_kw")) or 0.0) - (number(r.get("discharge_kw")) or 0.0)
            for r in theirs
            if r is not None
        )
        out.append(
            {
                **row,
                "soc_pct": mine.get("soc_pct"),
                "battery_kw": (number(row.get("battery_kw")) or 0.0) + into_cars,
                "cars_kw": into_cars,
            }
        )
    return out


def hourly_plan(
    rows: Sequence[Mapping[str, Any]], first: datetime, count: int
) -> list[dict[str, float]]:
    """The published plan as whole clock hours from `first`, kWh per hour, with
    the battery level at each hour's end. Stops at the first hour the plan
    doesn't cover in full."""
    spans = _spans(rows)
    keys = {
        "house": "load_kw",
        "solar": "solar_kw",
        "grid_in": "grid_import_kw",
        "grid_out": "grid_export_kw",
        "battery": "battery_kw",
        "cars": "cars_kw",
    }
    out: list[dict[str, float]] = []
    for i in range(count):
        a, b = first + i * HOUR, first + (i + 1) * HOUR
        hour = dict.fromkeys(keys, 0.0)
        covered, level = 0.0, None
        for start, end, row in spans:
            overlap = (min(end, b) - max(start, a)).total_seconds() / 3600
            if overlap <= 0:
                continue
            covered += overlap
            for name, key in keys.items():
                hour[name] += overlap * (number(row.get(key)) or 0.0)
            # A row's level is the one at its end.
            if end <= b + timedelta(minutes=2):
                level = number(row.get("soc_pct"))
        if covered < 0.98 or level is None:
            break
        hour["level"] = level
        out.append(hour)
    return out


def _dark_part(
    plan: Sequence[Mapping[str, float]], run: tuple[int, int]
) -> tuple[int, int]:
    """The night in a run with a day in it: its longest dark stretch and up to
    LIGHT_KEPT_HOURS of light at each end. The run itself when it is all dark
    (snow on the panels) or never dark."""
    a, b = run
    best, start = (a, a), a
    for i in range(a, b + 1):
        if i == b or plan[i]["solar"] > DARK_KWH:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = i + 1
    if best in ((a, a), run):
        return run
    return max(a, best[0] - LIGHT_KEPT_HOURS), min(b, best[1] + LIGHT_KEPT_HOURS)


def find_night(plan: Sequence[Mapping[str, float]]) -> tuple[int, int] | None:
    """(first hour, one past the last) of the night in an hourly plan."""
    best: tuple[int, int] | None = None
    start: int | None = None
    for i in range(len(plan) + 1):
        dark = i < len(plan) and (
            plan[i]["battery"] > 0.05
            or (plan[i]["solar"] < plan[i]["house"] and plan[i]["battery"] > -0.5)
        )
        if dark and start is None:
            start = i
        elif not dark and start is not None:
            if start < LATEST_START_HOURS and (
                best is None or i - start > best[1] - best[0]
            ):
                best = (start, i)
            start = None
    if best is None or best[1] - best[0] < MIN_NIGHT_HOURS:
        return None
    if best[1] - best[0] > MAX_NIGHT_HOURS:
        best = _dark_part(plan, best)
    # A run the plan's horizon cuts off has no known end.
    return None if best[1] == len(plan) else best


def capture(
    rows: Sequence[Mapping[str, Any]],
    now: datetime,
    level_now: float | None,
    batteries: Any = None,
) -> dict[str, Any] | None:
    """The coming night as this plan sees it, or None when there isn't one.

    `batteries` is the plan's own list of each battery's forecast, home first."""
    rows = home_rows(rows, batteries)
    # In UTC: hours counted in a time zone skip or repeat one on the night the
    # clocks change, and the night before summer time was never recorded.
    zone = now.tzinfo
    now = now.astimezone(UTC)
    # Clock hours where the zone is a whole number of hours from UTC; a half-hour
    # zone's night starts on its half hour, as Home Assistant's statistics do.
    first = now.replace(minute=0, second=0, microsecond=0) + HOUR
    plan = hourly_plan(rows, first, LOOK_AHEAD_HOURS)
    night = find_night(plan)
    if night is None:
        return None
    a, b = night
    if a:
        level: float | None = plan[a - 1]["level"]
    else:
        # The night starts at the next hour: the plan's level on the way there.
        ends = [
            number(row.get("soc_pct"))
            for _start, end, row in _spans(rows)
            if now <= end <= first + timedelta(minutes=2)
        ]
        level = ends[-1] if ends else level_now
    if level is None:
        return None
    return {
        "start": (first + a * HOUR).astimezone(zone).isoformat(),
        "end": (first + b * HOUR).astimezone(zone).isoformat(),
        "captured_at": now.astimezone(zone).isoformat(),
        "level_start": round(level, 2),
        "level_end": round(plan[b - 1]["level"], 2),
        **{
            name: round(sum(h[name] for h in plan[a:b]), 3)
            for name in ("house", "solar", "grid_in", "grid_out", "cars")
        },
    }


def remainder_of(hour: Mapping[str, float | None]) -> float | None:
    """What an hour's (or a night's) readings leave unaccounted for, kWh.
    `cars_outside` is what the cars took less what they gave."""
    v = [number(hour.get(t)) for t in TERMS]
    if any(x is None for x in v):
        return None
    house, solar, bought, sold, out, back = (x or 0.0 for x in v)
    return (
        out
        - back
        + solar
        + bought
        - sold
        - house
        - (number(hour.get("cars_outside")) or 0.0)
    )


def _sum(hours: Sequence[Mapping[str, float | None]], term: str) -> float | None:
    values = [number(h.get(term)) for h in hours]
    if not values or any(v is None for v in values):
        return None
    return sum(v or 0.0 for v in values)


def second_opinion(
    real: Mapping[str, float | None], counters: Mapping[str, float | None]
) -> dict[str, dict[str, float]]:
    """Where the Energy dashboard's counters differ from the meters by more
    than 3 % and 1 kWh over the night: {term: {meter, counter, percent}}. A
    counter more than half out was reset or restarted, and says nothing."""
    out: dict[str, dict[str, float]] = {}
    for term, value in real.items():
        meter, counter = number(value), number(counters.get(term))
        if meter is None or counter is None or meter < 1.0:
            continue
        gap = counter - meter
        if max(1.0, 0.03 * meter) < abs(gap) < 0.5 * meter:
            out[term] = {
                "meter_kwh": round(meter, 2),
                "counter_kwh": round(counter, 2),
                "percent": round(100 * gap / meter, 1),
            }
    return out


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits) + 0.0


def settle(
    planned: Mapping[str, Any],
    hours: Sequence[Mapping[str, float | None]],
    *,
    level_start: float | None,
    level_end: float | None,
    kwh_per_point: float,
    counters: Mapping[str, float | None] | None = None,
) -> dict[str, Any]:
    """The night's record from its plan and its measured hours.

    `kwh_per_point` is what the plan's own settings (capacity, health,
    efficiency) say 1 % of the battery delivers."""
    real = {t: _sum(hours, t) for t in TERMS}
    cars = _sum(hours, "cars_outside") or 0.0
    record: dict[str, Any] = {
        "night": str(planned["start"])[:10],
        "start": planned["start"],
        "end": planned["end"],
        "plan": {
            k: planned.get(k)
            for k in (
                "captured_at",
                "house",
                "solar",
                "grid_in",
                "grid_out",
                "cars",
                "level_start",
                "level_end",
            )
        },
        "real": {
            **{t: _r(v) for t, v in real.items()},
            "cars_outside": _r(cars),
            "level_start": _r(level_start, 1),
            "level_end": _r(level_end, 1),
        },
        "missing": sorted(t for t, v in real.items() if v is None)
        + (["battery_level"] if level_start is None or level_end is None else []),
    }

    disagree = second_opinion(real, counters or {})
    if disagree:
        record["second_opinion"] = disagree

    # The balance, whole night and by state.
    left = [remainder_of(h) for h in hours]
    if hours and all(x is not None for x in left):
        flows = [
            sum(number(h.get(t)) or 0.0 for t in ("battery_out", "solar", "grid_in"))
            for h in hours
        ]
        quiet = [(number(h.get("grid_out")) or 0.0) < QUIET_EXPORT_KWH for h in hours]
        quiet_left = [x or 0.0 for x, q in zip(left, quiet, strict=True) if q]
        busy_left = [x or 0.0 for x, q in zip(left, quiet, strict=True) if not q]
        busy_flow = sum(f for f, q in zip(flows, quiet, strict=True) if not q)
        record["balance"] = {
            "remainder_kwh": _r(sum(x or 0.0 for x in left)),
            "quiet_hours": len(quiet_left),
            "quiet_kw": _r(sum(quiet_left) / len(quiet_left), 3)
            if quiet_left
            else None,
            "exporting_share": _r(sum(busy_left) / busy_flow, 4)
            if busy_flow > 1.0
            else None,
        }

    house, solar, bought, sold = (
        real[t] for t in ("house", "solar", "grid_in", "grid_out")
    )
    if (
        house is None
        or solar is None
        or bought is None
        or sold is None
        or level_start is None
        or level_end is None
    ):
        return record

    drop = level_start - level_end
    delivered = house + cars + sold - bought - solar
    if drop >= 10.0:
        record["battery"] = {
            "delivered_kwh": _r(delivered),
            "points_used": _r(drop, 1),
            "kwh_per_point": _r(delivered / drop, 4),
            "kwh_per_point_planned": _r(kwh_per_point, 4),
        }

    k = kwh_per_point
    miss = (level_end - planned["level_end"]) * k - (bought - planned["grid_in"])
    causes = {
        "starting_level": (level_start - planned["level_start"]) * k,
        # A car inside the house meter is in the house's reading, so the plan's
        # house and cars are judged together against the meters' house and cars.
        "house": planned["house"] + (number(planned.get("cars")) or 0.0) - house - cars,
        "export": planned["grid_out"] - sold,
        "solar": solar - planned["solar"],
    }
    causes["battery_and_losses"] = miss - sum(causes.values())
    record["miss_kwh"] = _r(miss)
    record["causes_kwh"] = {name: _r(v) for name, v in causes.items()}
    return record


def _unusual(
    value: float | None, past: Sequence[float], floor: float
) -> tuple[float, float] | None:
    """(change from normal, normal) when `value` is outside its usual range."""
    if value is None or len(past) < WATCH_MIN_NIGHTS:
        return None
    usual = median(past)
    spread = 1.4826 * median(abs(p - usual) for p in past)
    change = value - usual
    return (change, usual) if abs(change) > max(3 * spread, floor) else None


def watch(record: Mapping[str, Any], past: Sequence[Mapping[str, Any]]) -> dict:
    """Is energy going somewhere no reading sees? Compares the night's
    remainder with the nights before it, oldest first.

    A steady load the house meter misses moves the quiet hours; a meter that
    disagrees moves the exporting hours, in proportion to what flows. One odd
    night is "check"; the second in a row, the same way, is "alert"."""

    def values(key: str) -> list[float]:
        out = []
        for r in past:
            b = r.get("balance") or {}
            # A night already called unusual must not become the new normal
            # before it has settled in: the median takes care of the rest.
            v = number(b.get(key))
            if v is not None:
                out.append(v)
        return out[-WATCH_NIGHTS:]

    balance = record.get("balance")
    if not balance:
        return {"status": "not_measured"}
    seen = max(len(values("quiet_kw")), len(values("exporting_share")))
    quiet = _unusual(
        number(balance.get("quiet_kw")), values("quiet_kw"), WATCH_QUIET_KW
    )
    share = _unusual(
        number(balance.get("exporting_share")), values("exporting_share"), WATCH_SHARE
    )
    if quiet is None and share is None:
        if seen < WATCH_MIN_NIGHTS:
            return {"status": "learning", "nights": seen}
        return {"status": "normal", "nights": seen}
    if quiet is not None:
        kind, change = "quiet_hours", quiet[0]
        watts = round(abs(change) * 1000, -1)
        text = (
            f"about {watts:.0f} W more than usual is going somewhere the house "
            "meter doesn't see, all through the quiet hours"
            if change > 0
            else f"the quiet hours have about {watts:.0f} W less unaccounted for "
            "than usual"
        )
        if share is not None:
            text += "; the exporting hours moved too, so it may be a meter"
    else:
        assert share is not None
        kind, change = "exporting_hours", share[0]
        text = (
            f"while exporting, the meters disagree by about {abs(change) * 100:.1f} % "
            "more than usual; the quiet hours are normal, so a meter is more likely "
            "than a load"
        )
    before = (past[-1].get("watch") or {}) if past else {}
    again = (
        before.get("kind") == kind
        and (number(before.get("change")) or 0.0) * change > 0
    )
    return {
        "status": "alert" if again else "check",
        "kind": kind,
        "change": _r(change, 4),
        "text": text,
    }


_CAUSE_WORDS = {
    "starting_level": ("it started fuller", "it started lower"),
    "house": ("the house used less", "the house used more"),
    "export": ("less was exported", "more was exported"),
    "solar": ("more solar came in", "less solar came in"),
    "battery_and_losses": (
        "the battery and losses did better",
        "the battery and losses did worse",
    ),
}


_TERM_WORDS = {
    "house": "house",
    "solar": "solar",
    "grid_in": "import",
    "grid_out": "export",
    "battery_out": "battery discharge",
    "battery_in": "battery charge",
}


def summary(record: Mapping[str, Any]) -> str:
    """The night in plain words."""
    plan, real = record["plan"], record["real"]
    miss = record.get("miss_kwh")
    if miss is None:
        what = ", ".join(str(m).replace("_", " ") for m in record["missing"])
        return f"Not enough readings to judge this night (missing: {what})."

    def bought(v: float) -> str:
        return f" after buying {v:.1f} kWh" if v >= 0.3 else ""

    planned_end = f"{plan['level_end']:.0f} %{bought(plan['grid_in'])}"
    real_end = f"{real['level_end']:.0f} %{bought(real['grid_in'])}"
    out = [f"Planned to end at {planned_end}; ended at {real_end}."]
    if abs(miss) < 0.5:
        out.append("The plan was right to within half a kWh.")
    else:
        out.append(
            f"That is {abs(miss):.1f} kWh {'better' if miss > 0 else 'worse'} "
            "than planned."
        )
    causes = sorted(record["causes_kwh"].items(), key=lambda c: -abs(c[1]))
    told = [
        f"{_CAUSE_WORDS[name][0 if v > 0 else 1]} ({v:+.1f})"
        for name, v in causes
        if abs(v) >= 0.5
    ]
    if plan.get("cars") or real.get("cars_outside"):
        told = [t.replace("the house used", "the house and cars used") for t in told]
    if told:
        out.append("Why, in kWh: " + ", ".join(told) + ".")
    balance = record.get("balance")
    if balance:
        out.append(
            f"{balance['remainder_kwh']:.1f} kWh is in no reading "
            "(conversion, or a load no meter sees)."
        )
    for term, d in (record.get("second_opinion") or {}).items():
        out.append(
            f"The Energy dashboard's {_TERM_WORDS[term]} counter reads "
            f"{abs(d['percent']):.0f} % {'more' if d['percent'] > 0 else 'less'} "
            f"than the meter ({d['counter_kwh']:.1f} against {d['meter_kwh']:.1f} kWh)."
        )
    seen = record.get("watch") or {}
    if seen.get("text"):
        out.append(
            ("Two nights running: " if seen["status"] == "alert" else "Worth a look: ")
            + seen["text"]
            + "."
        )
    return " ".join(out)
