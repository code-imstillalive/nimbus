"""Learns from the price forecasts the plan used, and proves what that is worth
before it may be used (household, 27 Dec 2026: "Build it. For sure. All of it").

Three steps, each hour, after the solve and off the dispatch path:

1. **Learn** (`price_lessons`): what was forecast against what it cost.
2. **Prove** (`solver.price_whatif`): two batteries that don't exist, one planned
   on the forecast as it is and one on the corrected one, in dollars a day.
3. **Use**, only when both are true: the household's switch is on
   (`switch.nimbus_solver_price_learning_live`), and the last 14 counted days
   prove it (`price_whatif.verdict`). It stops by itself when they earn
   nothing, starts again when they are proved again, and says so each time.

`switch.nimbus_solver_price_learning_enabled` (on by default) is the whole of it:
off, nothing is learned, tested or used.

Until then no plan reads it: the prices the solve gets are the prices it got
before. Blocks, limits and settings are never touched, in use or not.

It runs only inside Home Assistant (`ENABLED`, set by solver_runtime): the
standalone script is one process a solve and can't remember an hour. Never
raises into a solve.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import threading
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import numpy as np

try:
    from .. import solver_shared
    from ..solver import price_whatif as whatif
    from .price_lessons import SLOT_SECONDS, PriceLessons, slot_of
except ImportError:  # pragma: no cover - standalone/cron path
    import solver_shared  # type: ignore[no-redef]
    from solver import price_whatif as whatif  # type: ignore[no-redef]
    from solver_inputs.price_lessons import (  # type: ignore[no-redef]
        SLOT_SECONDS,
        PriceLessons,
        slot_of,
    )

#: Set by solver_runtime inside Home Assistant.
ENABLED = False
#: Off in tests, so that an hour's work is done when the call returns.
IN_BACKGROUND = True
#: A machine that needs this long for the plan itself is spared two more.
TOO_SLOW_SECONDS = 20.0
#: What one solve saw stands for the time since the one before, up to this.
_MOST_SECONDS = 600.0
_CHEAP_HALVES = 6
SWITCH = "solver_price_learning_live"
ENABLED_KEY = "solver_price_learning_enabled"
DAYS_KEY = "solver_price_learning_days"
SIGNAL_UPDATED = "nimbus_load_price_learning"
_SAID = "Nimbus: price learning failed. The plan is not affected"

_LOCK = threading.RLock()


class _State:
    def __init__(self) -> None:
        self.lessons = PriceLessons()
        self.days: list[dict[str, Any]] = []
        self.day: dict[str, Any] | None = None
        self.sources: list[Any] | None = None
        self.stopped: dict[str, str] | None = None
        self.loaded = False
        # -- this run only
        self.seen: dict[int, list[float]] = {}
        self.last_seen: datetime | None = None
        self.last_solve: datetime | None = None
        self.shift: tuple[np.ndarray, np.ndarray] | None = None
        self.using = False
        self.in_use = False  # as saved, so a restart does not end it
        self.hour: int | None = None
        self.planned: dict[str, Any] | None = None
        self.worker: threading.Thread | None = None
        self.news: str | None = None
        self.off = False
        self.needed = whatif.NIGHTS
        self.too_slow = False
        self.wanted = False
        self.shown: dict[str, Any] = {}
        self.problem: str | None = None
        self.lesson_summary: dict[str, Any] = {}


_STATE = _State()


def reset() -> None:
    """Unload/test hook: nothing is carried into the next entry."""
    global _STATE
    with _LOCK:
        _STATE = _State()


def _path() -> str:
    return os.environ.get(
        "NIMBUS_SOLVER_PRICE_LEARNING_PATH", "/opt/nimbus_solver_price_learning.json"
    )


def _load(state: _State) -> bool:
    """Read the file once. False while it is there and can't be read: it is
    then left alone, never overwritten."""
    if state.loaded:
        return True
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except OSError:
        return False
    except ValueError:
        with contextlib.suppress(OSError):
            os.replace(_path(), f"{_path()}.unreadable")
        data = {}
    if isinstance(data, dict):
        state.lessons = PriceLessons.from_dict(data.get("lessons"))
        days = data.get("days")
        state.days = [d for d in days if isinstance(d, dict)] if days else []
        state.sources = data.get("sources")
        state.stopped = data.get("stopped")
        state.in_use = bool(data.get("in_use"))
        day = data.get("day")
        if isinstance(day, dict) and "arms" in day:
            day["gap"] = True  # Home Assistant was away: stand level again
            state.day = day
        state.lesson_summary = state.lessons.summary()
    state.loaded = True
    return True


def _save(state: _State) -> None:
    data = {
        "lessons": state.lessons.to_dict(),
        "days": state.days,
        "sources": state.sources,
        "stopped": state.stopped,
        "in_use": state.in_use,
        "day": state.day,
    }
    spare = f"{_path()}.tmp"
    with contextlib.suppress(OSError):
        with open(spare, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(spare, _path())


def _seconds(state_last: datetime | None, now: datetime) -> float:
    if state_last is None:
        return 0.0
    return min(max((now - state_last).total_seconds(), 0.0), _MOST_SECONDS)


def _failed(what: str, err: Exception) -> int:
    """Keep what went wrong for the sensor, until it works again: a learner that
    has stopped must not look like one that is busy. Returns the level to log it
    at: a warning once, then debug."""
    error = f"{what}: {err!r}"[:200]
    with _LOCK:
        new = _STATE.problem != error
        _STATE.problem = error
        _show(_STATE)
    return logging.WARNING if new else logging.DEBUG


# ---- in the solve -----------------------------------------------------------
def apply(
    cfg: dict[str, Any],
    local_now: datetime,
    local_times: Sequence[datetime],
    hours: Sequence[float],
    buy: list[float],
    sell: list[float],
) -> bool:
    """Remember this hour's forecast, and put the prices right when it is in
    use. `buy` and `sell` are the plan's own, changed in place only then. True
    when they were."""
    if not ENABLED:
        return False
    try:
        with _LOCK:
            state = _STATE
            if not _load(state):
                return False
            _follow_sources(state, cfg)
            state.off = not cfg.get(ENABLED_KEY, True)
            if state.off:
                _rest(state)
                return False
            state.needed = _days(cfg)
            lessons = state.lessons
            seconds = _seconds(state.last_seen, local_now)
            lessons.saw(local_now, seconds, float(buy[0]), float(sell[0]))
            state.last_seen = local_now
            lessons.heard(local_now, local_times, hours, buy, sell)
            fixed = [
                lessons.corrected(side, local_now, local_times, prices)
                for side, prices in (("buy", buy), ("sell", sell))
            ]
            state.shift = (
                np.array(fixed[0]) - np.array(buy, float),
                np.array(fixed[1]) - np.array(sell, float),
            )
            state.wanted = bool(cfg.get(SWITCH, False))
            status = whatif.verdict(state.days, state.needed)["status"]
            # Proof to begin; then in use until it stops earning, not until a
            # day makes the proof a little weaker.
            enough = status == "proven" or (state.in_use and status == "unproven")
            state.using = state.wanted and enough and lessons.ready()
            if state.wanted and state.using != state.in_use:
                state.news = "started" if state.using else "stopped"
                state.stopped = (
                    None
                    if state.using
                    else {"date": local_now.date().isoformat(), "why": status}
                )
            state.in_use = state.using
            if state.using:
                buy[:], sell[:] = fixed
            _show(state)
            return state.using
    except Exception as err:  # noqa: BLE001 -- learning must never break a solve
        solver_shared._LOGGER.log(
            _failed("prices left as they were", err), _SAID, exc_info=True
        )
        with _LOCK:
            _STATE.shift = None
            _STATE.using = False
        return False


def _days(cfg: dict[str, Any]) -> int:
    """The days the proof is drawn from: the setting, from 10 to 30."""
    try:
        return int(min(max(float(cfg.get(DAYS_KEY) or whatif.NIGHTS), 10), 30))
    except (TypeError, ValueError):
        return whatif.NIGHTS


def _rest(state: _State) -> None:
    """Switched off: nothing is learned, tested or used. What was learned stays
    in the file, and goes on from there when it is switched on again."""
    state.shift = state.planned = None
    state.using = state.in_use = False
    state.last_seen = state.last_solve = None
    if state.day is not None:
        state.day["gap"] = True
    _show(state)


def _follow_sources(state: _State, cfg: dict[str, Any]) -> None:
    """Another price sensor is another forecast: start again."""
    current = [
        cfg.get("solver_import_price_sensor"),
        cfg.get("solver_export_price_sensor"),
    ]
    if state.sources is not None and state.sources != current:
        state.lessons = PriceLessons()
        state.days = []
        state.day = state.planned = state.stopped = None
    state.sources = current


# ---- after the solve --------------------------------------------------------
def after_solve(
    local_now: datetime,
    plan: Any,
    build_kwargs: dict[str, Any],
    solve_seconds: float,
) -> None:
    """Note what this solve measured, and once an hour play the last hour and
    plan the next for both batteries. Never raises."""
    if not ENABLED:
        return
    try:
        with _LOCK:
            state = _STATE
            if not state.loaded or state.shift is None or plan.status != "optimal":
                return
            home = build_kwargs["batteries"][0]
            n = len(build_kwargs["periods"].hours)
            grid = build_kwargs["grid"]
            others = whatif.other_kw(plan, home.name, n)
            _note(
                state,
                local_now,
                [
                    sum(float(x.forecast_kw[0]) for x in build_kwargs["loads"] or ()),
                    float(build_kwargs["solar"].forecast_kw[0]),
                    float(others[0]),
                    float(np.asarray(grid.import_price)[0]),
                    float(np.asarray(grid.export_price)[0]),
                ],
            )
            hour = slot_of(local_now) // 2 * 2
            state.too_slow = solve_seconds >= TOO_SLOW_SECONDS
            busy = state.worker is not None and state.worker.is_alive()
            if state.hour == hour or busy or state.too_slow:
                return
            state.hour = hour
            shift = (state.shift[0].copy(), state.shift[1].copy())
            if len(shift[0]) != n:
                return
            job = (
                state,
                local_now,
                copy.deepcopy(plan),
                copy.deepcopy(build_kwargs),
                shift,
                state.using,
            )
        if IN_BACKGROUND:
            worker = threading.Thread(
                target=_hour, args=job, name="nimbus_price_whatif", daemon=True
            )
            with _LOCK:
                state.worker = worker
            worker.start()
        else:
            _hour(*job)
    except Exception as err:  # noqa: BLE001 -- learning must never break a solve
        solver_shared._LOGGER.log(
            _failed("what-if not started", err), _SAID, exc_info=True
        )


def _note(state: _State, local_now: datetime, values: list[float]) -> None:
    seconds = _seconds(state.last_solve, local_now)
    state.last_solve = local_now
    slot = slot_of(local_now)
    cell = state.seen.setdefault(slot, [0.0] * 6)
    cell[0] += seconds
    for i, value in enumerate(values, start=1):
        cell[i] += value * seconds
    for old in [k for k in state.seen if k < slot - 6]:
        del state.seen[old]


def _measured(state: _State, slot: int) -> whatif.Half | None:
    cell = state.seen.get(slot)
    if cell is None or cell[0] < whatif.MIN_SECONDS:
        return None
    return whatif.Half(*(v / cell[0] for v in cell[1:]))


def _hour(
    state: _State,
    local_now: datetime,
    plan: Any,
    build_kwargs: dict[str, Any],
    shift: tuple[np.ndarray, np.ndarray],
    in_use: bool,
) -> None:
    """One hour's work; may run on its own thread, so it never raises."""
    try:
        home, grid = build_kwargs["batteries"][0], build_kwargs["grid"]
        facts = whatif.battery_facts(home, grid)
        hour = slot_of(local_now) // 2 * 2
        with _LOCK:
            _play_last_hour(state, hour, facts)
            day = _turn_day(state, local_now, float(home.initial_soc_kwh), facts)
            taught = state.lessons.ready()
            levels = {a: x["kwh"] for a, x in day["arms"].items()}
        price = [
            np.asarray(grid.import_price, float),
            np.asarray(grid.export_price, float),
        ]
        if in_use:  # the real plan had the corrected ones
            price = [p - s for p, s in zip(price, shift)]
        left = 3600.0 - (
            local_now.minute * 60 + local_now.second + local_now.microsecond / 1e6
        )
        planned = {}
        for arm, extra in (("plain", 0.0), ("learned", 1.0)):
            planned[arm] = whatif.next_hour(
                whatif.arm_kwargs(
                    build_kwargs,
                    plan,
                    levels[arm],
                    price[0] + extra * shift[0],
                    price[1] + extra * shift[1],
                ),
                left,
            )
        with _LOCK:
            if state.day is not day:
                return
            day["taught"] = day["taught"] and taught
            state.planned = (
                None if None in planned.values() else {"hour": hour, "arms": planned}
            )
            state.lesson_summary = state.lessons.summary()
            _save(state)
            state.problem = None
            _show(state)
    except Exception as err:  # noqa: BLE001 -- see the docstring
        solver_shared._LOGGER.log(_failed("hour skipped", err), _SAID, exc_info=True)
        with _LOCK:
            state.planned = None


def _play_last_hour(state: _State, hour: int, facts: dict[str, float]) -> None:
    planned, day = state.planned, state.day
    state.planned = None
    if day is None:
        return
    first, second = _measured(state, hour - 2), _measured(state, hour - 1)
    if (
        planned is None
        or planned["hour"] != hour - 2
        or first is None
        or second is None
    ):
        day["gap"] = True  # both stand where the real battery is from now on
        return
    real = [first, second]
    for arm, x in day["arms"].items():
        x["kwh"], cost, bought, sold = whatif.play(
            planned["arms"][arm], real, facts, x["kwh"]
        )
        x["cost"] += cost
        x["bought"] += bought
        x["sold"] += sold
    day["hours"] += 1
    day["buys"] = [*day.get("buys", []), first.buy, second.buy]


def _turn_day(
    state: _State, local_now: datetime, real_kwh: float, facts: dict[str, float]
) -> dict[str, Any]:
    """Today's record: yesterday's closed when a new day has begun, and both
    batteries stood level again after a gap."""
    date = (local_now - timedelta(hours=whatif.DAY_STARTS)).date().isoformat()
    day = state.day
    if day is not None and (day["date"] != date or day.pop("gap", False)):
        cheap = sorted(day.get("buys", []))[:_CHEAP_HALVES]
        whatif.level_off(day, float(np.mean(cheap)) if cheap else 0.0, facts)
        for x in day["arms"].values():
            x["kwh"] = real_kwh
    if day is None or day["date"] != date:
        line = whatif.closed(day) if day is not None else None
        if line is not None:
            state.days = [*state.days, line][-whatif.KEEP_DAYS :]
        day = state.day = whatif.new_day(date, real_kwh)
    return day


# ---- for the sensor, the card and the switch --------------------------------
def take_news() -> str | None:
    """`started` or `stopped`, once, when the plan began to use the learned
    prices or left them. None otherwise."""
    with _LOCK:
        news, _STATE.news = _STATE.news, None
        return news


def _show(state: _State) -> None:
    """What the sensor says from now on. Made here, so that reading it never
    waits for a solve or for the disk."""
    out = whatif.verdict(state.days, state.needed)
    if state.off:
        out["status"] = "off"
    elif state.too_slow and not state.days:
        out["status"] = "too_slow"
    elif not state.lessons.ready() and not state.days:
        out["status"] = "learning"
    out["using"] = state.using
    if state.problem:
        out["problem"] = state.problem
    out["automatic"] = state.wanted
    if state.stopped and state.wanted:
        out["stopped"] = dict(state.stopped)
    out["lessons"] = state.lesson_summary
    out["daily"] = [{"date": d["date"], "saved": d["saved"]} for d in state.days[-30:]]
    if state.days:
        out["last_day"] = dict(state.days[-1])
    if state.day is not None:
        out["today_hours"] = state.day["hours"]
    state.shown = out


def view() -> dict[str, Any]:
    """What has been learned and what it is worth, {} before the first solve."""
    return _STATE.shown


__all__ = ["SLOT_SECONDS", "after_solve", "apply", "reset", "take_news", "view"]
