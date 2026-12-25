"""How the coming night may really end: a range round the plan, and whether it
may have to buy. From this install's own recorded misses (energy_ledger.py).

Pure functions, no Home Assistant imports. Nothing in the Solver reads it.

**One number for the end.** A night that reaches the reserve stops falling and
buys instead, so the level alone hides how bad it was. Here what it bought
counts as points below: `level - bought / kWh per point`. Under the reserve
means it had to buy.

**The range** is the spread of the last 30 misses, laid round tonight's plan. It
is not centred on the plan: if nights have been ending lower, so does the range.
After rough nights it is widened, because rough nights come together; without
that, "8 in 10" held on clearly fewer nights just when it mattered.

**It says nothing before 14 nights.** A range made from the house's history
alone, which could be shown from the first day, was tried: it held on barely
more than half the nights it should have, because the house is not the only
thing that misses.

**The chance of buying** is the share of those misses that would take tonight
under the reserve, pulled towards how often it really happens here. Its skill is
modest, so it is given in words, with how it has done beside it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from .energy_ledger import number

FEWEST = 14
NIGHTS = 30
#: "8 in 10".
COVER = 0.8
_RECENT = 5
_WIDEST = 2.5
#: Points under the reserve that count as having had to buy.
SHORT = 0.5
#: Nights' worth of weight for how often it happens here.
_USUAL_WEIGHT = 15


def end_position(level: Any, bought: Any, kwh_per_point: float) -> float | None:
    """The level, less what was bought, in points."""
    lv, kwh = number(level), number(bought)
    if lv is None or kwh is None or kwh_per_point <= 0:
        return None
    return lv - kwh / kwh_per_point


def with_a_car(
    planned: Mapping[str, Any], real: Mapping[str, Any] | None = None
) -> bool:
    """Whether a car charged, or was planned to. What is bought for it can't be
    told from what the house had to buy, so such a night says nothing here."""
    cars = (planned.get("cars"), (real or {}).get("cars_outside"))
    return any(abs(number(c) or 0.0) >= 0.5 for c in cars)


def _misses(nights: Sequence[Mapping[str, Any]], k: float) -> list[float]:
    """Real end less planned end, newest first, points."""
    out = []
    for n in reversed(nights):
        plan, real = n.get("plan") or {}, n.get("real") or {}
        if with_a_car(plan, real):
            continue
        a = end_position(plan.get("level_end"), plan.get("grid_in"), k)
        b = end_position(real.get("level_end"), real.get("grid_in"), k)
        if a is not None and b is not None:
            out.append(b - a)
        if len(out) == NIGHTS:
            break
    return out


def _widened(misses: Sequence[float]) -> list[float]:
    size = sorted(abs(m) for m in misses)
    # One freak night among them must not hide that the last few were rough.
    cap = size[min(len(size) - 1, math.ceil(0.95 * len(size)) - 1)]
    usual = sum(min(s, cap) for s in size) / len(size)
    recent = sum(abs(m) for m in misses[:_RECENT]) / min(len(misses), _RECENT)
    factor = min(max(recent / max(usual, 0.1), 1.0), _WIDEST)
    return [m * factor for m in misses]


def _bounds(values: Sequence[float]) -> tuple[float, float]:
    """The two ends that hold COVER of the next one (n + 1, not n)."""
    v = sorted(values)
    i = math.ceil((1 + COVER) / 2 * (len(v) + 1)) - 1
    i = min(i, len(v) - 1)
    return v[len(v) - 1 - i], v[i]


def was_short(night: Mapping[str, Any], k: float) -> bool | None:
    """Whether a recorded night had to buy, by the reserve it had then."""
    real = night.get("real") or {}
    if with_a_car(night.get("plan") or {}, real):
        return None
    end = end_position(real.get("level_end"), real.get("grid_in"), k)
    floor = number((night.get("range") or {}).get("reserve"))
    return None if end is None or floor is None else end < floor - SHORT


def tonight(
    planned: Mapping[str, Any],
    nights: Sequence[Mapping[str, Any]],
    *,
    reserve: float,
    kwh_per_point: float,
) -> dict[str, Any]:
    """What to expect of the night `planned` (energy_ledger.capture), from the
    nights recorded, oldest first."""
    out: dict[str, Any] = {"reserve": round(reserve, 1)}
    if with_a_car(planned):
        return {**out, "car": True}
    middle = end_position(
        planned.get("level_end"), planned.get("grid_in"), kwh_per_point
    )
    misses = _misses(nights, kwh_per_point)
    if middle is None:
        return out
    if len(misses) < FEWEST:
        return {**out, "nights": len(misses), "needs": FEWEST}
    spread = _widened(misses)
    low, high = (middle + x for x in _bounds(spread))
    under = sum(middle + m < reserve - SHORT for m in spread)
    share = (under + 0.5) / (len(spread) + 1)
    known = [s for s in (was_short(n, kwh_per_point) for n in nights) if s is not None]
    usual = (sum(known) + 1) / (len(known) + 2) if known else share
    chance = (share * NIGHTS + usual * _USUAL_WEIGHT) / (NIGHTS + _USUAL_WEIGHT)
    out.update(
        nights=len(misses),
        # In points with buying counted, to judge it by in the morning.
        position_low=round(low, 1),
        position_high=round(high, 1),
        # What the owner will see: a night that falls short stops at the reserve.
        level_low=round(min(max(low, reserve), 100.0), 1),
        level_high=round(min(max(high, reserve), 100.0), 1),
        may_buy_kwh=round(max(0.0, reserve - low) * kwh_per_point, 1),
        buying=_words(chance),
        buying_chance=round(chance, 2),
    )
    return out


def _words(chance: float) -> str:
    if chance < 0.2:
        return "unlikely"
    return "possible" if chance < 0.5 else "more likely than not"


def judge(
    expected: Mapping[str, Any], real: Mapping[str, Any], kwh_per_point: float
) -> dict[str, Any]:
    """The range as it was given, and whether the night kept to it."""
    out = dict(expected)
    if with_a_car({}, real):
        return out
    low, high = number(out.get("position_low")), number(out.get("position_high"))
    end = end_position(real.get("level_end"), real.get("grid_in"), kwh_per_point)
    if low is None or high is None or end is None:
        return out
    # The bounds were rounded to a tenth.
    out["held"] = low - 0.05 <= end <= high + 0.05
    return out


def track(nights: Sequence[Mapping[str, Any]]) -> dict[str, int] | None:
    """How often the range held, of the last 30 nights that had one."""
    held = [
        bool(r["held"]) for r in ((n.get("range") or {}) for n in nights) if "held" in r
    ][-NIGHTS:]
    return {"held": sum(held), "of": len(held)} if held else None


def sentence(t: Mapping[str, Any]) -> str:
    """Tonight in words, for the card."""
    if t.get("car"):
        return (
            "No range tonight: the plan also charges a car, and what is bought for "
            "it can't be told from what the house needs."
        )
    if "needs" in t:
        return (
            f"No range yet: it needs {t['needs']} recorded nights, and has "
            f"{t['nights']}."
        )
    if "level_low" not in t:
        return ""
    low, high = t["level_low"], t["level_high"]
    text = (
        f"The battery will most likely end the night between {low:.0f} and "
        f"{high:.0f} % (8 nights in 10). "
        if round(high) > round(low)
        else f"The battery will most likely end the night at its reserve, {low:.0f} %. "
    )
    text += f"Having to buy is {t['buying']}"
    if t["may_buy_kwh"] >= 0.5:
        text += f"; 1 night in 10, {t['may_buy_kwh']:.0f} kWh or more"
    return text + "."
