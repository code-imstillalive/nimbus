"""What learned prices would have earned this home (household, 27 Dec 2026).

A better forecast is not money: on one real home, a battery size learned to a
hair earned nothing in the plan. So the lessons in `solver_inputs/price_lessons`
are judged in the only unit that counts.

Two batteries that don't exist, `plain` and `learned`, start every day at the
real battery's level. Each hour the plan is solved once for each, from where it
stands: the same house, sun, blocks, limits and settings, and only the prices
differ. The hour is then played against the house, the sun and the prices as
they were. What the day cost each, and what is left in each battery, is the
answer: `saved` is what the learned prices were worth.

The home battery alone is played. What any other battery (a car) and the planned
loads do is taken from the real plan, the same for both, so it cancels out.

Pure: no Home Assistant, no I/O.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import numpy as np

try:
    from . import elements, network
except ImportError:  # pragma: no cover - standalone/cron path
    from solver import elements, network  # type: ignore[no-redef]

ARMS = ("plain", "learned")
#: An hour begins a new day here: the night is over, the cheap hours are ahead.
DAY_STARTS = 6
#: Hours of 24 that must have been played for a day to count.
MIN_HOURS = 20
#: Of each half hour, how much must have been measured.
MIN_SECONDS = 1200
#: Days the verdict is drawn from, and days kept.
NIGHTS = 14
KEEP_DAYS = 60
#: This many days running worse than plain is enough to stop.
BAD_RUN = 5
#: Below this a day is a draw, $.
DRAW = 0.02
_IDLE_KW = 0.1
_GRID_KW = 0.3


@dataclasses.dataclass(frozen=True)
class Half:
    """What a half hour really was: kW and $/kWh, means."""

    house: float
    sun: float
    other: float
    buy: float
    sell: float


def _first(value: Any) -> float:
    return float(np.asarray(value, dtype=float).ravel()[0])


def arm_kwargs(
    build_kwargs: dict[str, Any],
    plan: Any,
    kwh: float,
    buy: np.ndarray,
    sell: np.ndarray,
) -> dict[str, Any]:
    """The real solve's inputs for one battery that stands at `kwh`, at other
    prices. `plan`: the real one, for what everything else does."""
    grid = build_kwargs["grid"]
    home = build_kwargs["batteries"][0]
    n = len(build_kwargs["periods"].hours)
    up = buy - np.asarray(grid.import_price, float)
    down = sell - np.asarray(grid.export_price, float)
    bands: dict[str, Any] = {}
    if grid.import_price_upper is not None:
        bands["import_price_upper"] = np.maximum(
            np.asarray(grid.import_price_upper, float) + up, buy
        )
    if grid.export_price_lower is not None:
        bands["export_price_lower"] = np.minimum(
            np.asarray(grid.export_price_lower, float) + down, sell
        )
    return {
        **build_kwargs,
        "grid": dataclasses.replace(grid, import_price=buy, export_price=sell, **bands),
        "batteries": [
            dataclasses.replace(
                home,
                initial_soc_kwh=float(np.clip(kwh, 0.0, home.max_soc_kwh)),
                period0_pin_net_kw=None,
                spike_override_discharge_kw=None,
            )
        ],
        "loads": [_house(build_kwargs["loads"], other_kw(plan, home.name, n))],
        "sheddable_loads": None,
        "adequacy_loads": None,
        "thermal_loads": None,
        "previous_plan": None,
        "compute_offer_curve": False,
        "compute_signals": False,
    }


def _house(loads: Any, others: np.ndarray) -> elements.LoadConfig:
    """The house as one load, with what everything else is planned to draw. What
    a car gives comes off it, down to nothing."""

    def total(band: str | None) -> np.ndarray:
        rows = np.zeros(len(others))
        for x in loads or ():
            row = getattr(x, band) if band else None
            rows += np.asarray(x.forecast_kw if row is None else row, float)
        return np.maximum(rows + others, 0.0)

    known = any(x.lower_kw is not None or x.upper_kw is not None for x in loads or ())
    return elements.LoadConfig(
        name="house",
        forecast_kw=total(None),
        lower_kw=total("lower_kw") if known else None,
        upper_kw=total("upper_kw") if known else None,
    )


def other_kw(plan: Any, home: str, n: int) -> np.ndarray:
    """What the other batteries and the loads Nimbus plans draw, kW by period;
    below zero where a car gives."""
    out = np.zeros(n)
    for b in plan.batteries:
        if b.name != home:
            out += np.asarray(b.charge_kw, float) - np.asarray(b.discharge_kw, float)
    for load in (*plan.sheddable_loads, *plan.adequacy_loads, *plan.thermal_loads):
        served = getattr(load, "served_kw", None)
        served = getattr(load, "power_kw", None) if served is None else served
        if served is not None:
            out += np.asarray(served, float)
    return out


def next_hour(kwargs: dict[str, Any], seconds_left: float) -> list[list[float]] | None:
    """Solve, and return what the plan does in each half hour of what is left
    of this hour: [battery kW (+ gives), import kW, export kW, bonus $/kWh]."""
    plan = network.build_plan(**kwargs)
    if plan.status != "optimal" or plan.battery_soc_kwh is None:
        return None
    hours = np.asarray(kwargs["periods"].hours, float)
    end = np.cumsum(hours)
    start = end - hours
    gone = 1.0 - seconds_left / 3600.0
    grid = kwargs["grid"]
    bonus = (
        np.zeros(len(hours))
        if grid.export_bonus_price is None
        else np.asarray(grid.export_bonus_price, float)
    )
    bonus = np.where(np.asarray(plan.export_bonus_kw, float) > 1e-6, bonus, 0.0)
    rows = [
        np.asarray(plan.battery_discharge_kw, float)
        - np.asarray(plan.battery_charge_kw, float),
        np.asarray(plan.grid_import_kw, float),
        np.asarray(plan.grid_export_kw, float),
        bonus,
    ]
    out = []
    for half in (0, 1):
        a, b = max(half * 0.5 - gone, 0.0), max(half * 0.5 + 0.5 - gone, 0.0)
        w = np.clip(np.minimum(end, b) - np.maximum(start, a), 0.0, None)
        if w.sum() <= 0:  # this half was over before the plan was made
            w = (np.arange(len(hours)) == 0).astype(float)
        out.append([float((r * w).sum() / w.sum()) for r in rows])
    return out


def play(
    planned: list[list[float]],
    real: list[Half],
    battery: dict[str, float],
    kwh: float,
) -> tuple[float, float, float, float]:
    """The hour as it would have gone. Returns the battery's new level, what it
    cost, and the kWh bought and sold.

    An inverter given a plan does one of three things: charge or hold at the
    plan's power, sell what the plan sells over the real house, or simply cover
    the house."""
    cost = bought = sold = 0.0
    for (gives, imports, exports, bonus), was in zip(planned, real, strict=True):
        need = was.house + was.other - was.sun
        if imports > _GRID_KW and gives < _IDLE_KW:
            kw = gives
        elif exports > _GRID_KW and gives > _IDLE_KW:
            kw = need + exports
        else:
            kw = need
        # What it draws stays inside its own limit and the site's.
        most = max(-battery["charge_kw"], need - battery["import_kw"])
        kw = min(max(kw, most), battery["discharge_kw"])
        if kw > 0:
            out = min(kw * 0.5, max(kwh - battery["min_kwh"], 0.0) * battery["eff_out"])
            kwh -= out / battery["eff_out"]
        else:
            room = max(battery["max_kwh"] - kwh, 0.0) / battery["eff_in"]
            out = -min(-kw * 0.5, room)
            kwh -= out * battery["eff_in"]
        net = need * 0.5 - out
        if net > 0:
            cost += net * was.buy
            bought += net
        else:
            cost += net * (was.sell + bonus)
            sold -= net
    return kwh, cost, bought, sold


def battery_facts(battery: Any, grid: Any) -> dict[str, float]:
    return {
        "min_kwh": float(battery.min_soc_kwh),
        "max_kwh": float(battery.max_soc_kwh),
        "charge_kw": _first(battery.max_charge_kw),
        "discharge_kw": _first(battery.max_discharge_kw),
        "import_kw": _first(grid.import_limit_kw),
        "eff_in": float(battery.charge_efficiency),
        "eff_out": float(battery.discharge_efficiency),
    }


# ---- the days ---------------------------------------------------------------
def new_day(date: str, kwh: float) -> dict[str, Any]:
    return {
        "date": date,
        "hours": 0,
        "taught": True,
        "arms": {
            arm: {"kwh": kwh, "cost": 0.0, "bought": 0.0, "sold": 0.0} for arm in ARMS
        },
    }


def level_off(day: dict[str, Any], refill: float, facts: dict[str, float]) -> None:
    """What the fuller battery holds over the other is worth filling the other
    up at the day's cheap price; then both stand level."""
    lowest = min(a["kwh"] for a in day["arms"].values())
    for arm in day["arms"].values():
        arm["cost"] -= (arm["kwh"] - lowest) / facts["eff_in"] * refill
        arm["kwh"] = lowest


def closed(day: dict[str, Any]) -> dict[str, Any] | None:
    """The day's line for the record; None when too little of it was played."""
    if day["hours"] < MIN_HOURS or not day["taught"]:
        return None
    plain, learned = (day["arms"][a] for a in ARMS)
    return {
        "date": day["date"],
        "saved": round(plain["cost"] - learned["cost"], 3),
        "plain": round(plain["cost"], 2),
        "learned": round(learned["cost"], 2),
        "bought_plain": round(plain["bought"], 1),
        "bought_learned": round(learned["bought"], 1),
    }


def verdict(days: list[dict[str, Any]], needed: int = NIGHTS) -> dict[str, Any]:
    """What the last `needed` days say.

    `proven`: they earned money, on at least twice as many days as they lost
    it, and would have without the two best days. Days drawn at random with
    nothing to gain pass that, over 14 days, about 9 times in 100 (merely earning, on more
    good days than bad: 33); a gain like the reference home's, 77.
    `no_gain`: they earned nothing, or lost on more days, or on the last five
    running. `unproven`: in between. `watching`: too few days to say.
    """
    last = [d["saved"] for d in days[-needed:]]
    better = sum(s > DRAW for s in last)
    worse = sum(s < -DRAW for s in last)
    total = sum(last)
    # A gain that rests on one or two days is said so, and proves nothing.
    without_best = total - sum(sorted(last)[-2:]) if len(last) > 2 else None
    lately_bad = all(s < -DRAW for s in last[-BAD_RUN:])
    if len(last) < needed:
        status = "watching"
    elif total <= 0 or worse > better or lately_bad:
        status = "no_gain"
    elif better >= 2 * worse and without_best is not None and without_best > 0:
        status = "proven"
    else:
        status = "unproven"
    return {
        "status": status,
        "days": len(last),
        "days_needed": needed,
        "better": better,
        "worse": worse,
        "same": len(last) - better - worse,
        "total": round(total, 2),
        "per_day": round(total / len(last), 3) if last else None,
        "per_day_without_best_two": (
            round(without_best / (len(last) - 2), 3)
            if without_best is not None
            else None
        ),
    }
