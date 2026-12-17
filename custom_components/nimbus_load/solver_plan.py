"""Plan assembly: every `solver_inputs/*` output plus `cfg` resolved into the
`elements.*Config` objects `network.build_plan()` consumes, and the solve itself
(nimbus issue #1303, spec 004 -- Phase 4 of #1298).

## This phase cannot be proved the way Phases 1-3 were

Phases 1-3 relocated existing NAMED functions, so they could be *proved*: strip
the inserted prefixes and the bytes match; after `ruff format`, `ast.dump()`
matches. Identity.

Phase 4 has no pre-existing function to compare against. It lifts a contiguous
span of `main()`'s own body into a new one, and **the parameterisation is the
change** -- names that were `main()` locals become arguments. No "strip the
prefixes and diff" applies. Safety here rests entirely on behavioural
equivalence via the golden master, plus the deliberate mutation check in
`tests/v2/orchestration/test_plan_assembly.py`. #1380's review made exactly this
point and asked for it to be stated where the code lives.

## Why a result object rather than `-> network.Plan`

Spec 004 declares the return as `network.Plan`. Measured against `main()` at
`b181403`, that is seven outputs short: the rest of `main()` reads **eight**
names this span binds, and all but `plan` itself feed `publish_plan()`'s own
argument list. A `-> network.Plan`-only signature raises `NameError` at the first
post-span read. None of the eight is also bound before the span, so nothing
would silently fall back to a stale value -- the omission is loud, not subtle.

`PlanAssembly` is a `@dataclass(frozen=True)` because that is already this
codebase's convention for a sub-system's own output: `resolve_soc_envelope()`,
`build_load_arrays()` and `build_price_arrays()` all return one. (Spec 004 itself
notes that `build_solar_arrays()` returning a plain tuple is the inconsistent
one.)

## Why `previous_plan` is a parameter and not a call

`main()` used to call `load_previous_plan()` *inside* this span. That function
stays in `solver_writer.py` -- layer 4, above this module -- so calling it from
here would be an upward dependency needing an `import-linter` exception.
Hoisting the call into `main()` and passing the result removes it entirely, and
is observationally identical: everything the call now crosses
(`elements.*Config` construction, `terminal_value_breakpoints_for`,
`midnight_boundary_period_indices`, `fetch_p2p_fixed_export_kw`) is pure
computation, verified to do no I/O. The only write to `PLAN_STATE_PATH` is
`save_plan_state()`, which runs later inside `publish_plan()`.

**The consequence worth stating: this module has NO `_solver_writer()` seam.**
Unlike every other module extracted by #1298, nothing here reaches back up into
`solver_writer.py`, so there is no deferred-import trap to get wrong and
`nimbus-layers` gains no new `ignore_imports` exception.

## The flat keyword-only inputs

Confirmed by #1380's review ("keep the flat keyword-only signature") over a
`PlanAssemblyInputs` bundle, which would not reduce coupling and would invent a
type with no reuse. Keyword-only so call-site order cannot drift -- but note that
keyword-only does **not** protect against a *transposition* between two
same-shaped arguments, and 18 of them sit in a group where a swap is
type-correct: 8 per-period price arrays, 3 load, 3 solar, 4 scalar kW. That is
what the mutation check exists for.

One correction to spec 004's own grouping while we are here: it lists
`import_limit_kw`/`export_limit_kw` among "4 scalar kW limits". They are not
scalars. `resolve_envelope_limit_kw()` returns `list[float]` and
`GridConfig.import_limit_kw` is declared `float | NDArray[np.float64]`, because
#493's dynamic operating envelopes made them per-period arrays. Annotating them
`float` type-checks against nothing real -- mypy caught it immediately.

## Why mypy still reports six errors at `main()`'s call to this function

`LoadArrays` and `PriceArrays` (`solver_inputs/load.py`, `solver_inputs/prices.py`)
declare **every field as `object`**, so `main()`'s `load_kw`, `load_lower_kw`,
`load_upper_kw`, `export_bonus_price` and `p2p_recent_volume_kwh` are all
`object` locals. Passing them into honestly-typed parameters is an error that did
not exist while the code was inline, because inline there was no typed boundary
to cross -- `np.array(x)` accepts `object` happily.

Those six are upstream looseness becoming VISIBLE, not looseness introduced here,
and the fix is to tighten those two dataclasses -- which spec 004's own Non-goals
explicitly exclude from this phase. Annotating these parameters `object` to make
the count go down would hide exactly the information the mutation check depends
on, so it is deliberately not done. CI's strict `solver/`+`ml/` gate is unchanged
at 6 pre-existing findings; the whole-package job is advisory (`|| true`).
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import logging
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from numpy.typing import NDArray

try:
    from . import solver_shared
    from .solver import elements, lp, network, pin_blockers, stochastic_dispatch
    from .solver_inputs import extra_batteries as extra_batteries_inputs
    from .solver_inputs.battery_soc import SocEnvelope, resolve_overnight_need
    from .solver_inputs.controllable_loads import build_controllable_loads
    from .solver_shared import (
        _cfg_num,
        _local,
        charge_by_target_indices,
        fetch_p2p_fixed_export_kw,
    )
except ImportError:  # pragma: no cover - standalone/cron path
    import solver_shared  # type: ignore[no-redef]
    from solver import (  # type: ignore[no-redef]
        elements,
        lp,
        network,
        pin_blockers,
        stochastic_dispatch,
    )
    from solver_inputs import (  # type: ignore[no-redef]
        extra_batteries as extra_batteries_inputs,
    )
    from solver_inputs.battery_soc import (  # type: ignore[no-redef]
        SocEnvelope,
        resolve_overnight_need,
    )
    from solver_inputs.controllable_loads import (  # type: ignore[no-redef]
        build_controllable_loads,
    )
    from solver_shared import (  # type: ignore[no-redef]
        _cfg_num,
        _local,
        charge_by_target_indices,
        fetch_p2p_fixed_export_kw,
    )


# Confidence-aware dispatch (2026-08-17, real "keep building the Solver's
# own real inputs" ask). Nimbus's own Forecaster sensors already carry a
# real, genuine lower/upper confidence band per forecast point
# (confirmed live: sensor.nimbus_combined_total_dc_power_forecast's own
# forecast array has {time, value, lower, upper} keys) -- built and
# validated as part of the Forecaster's own GBRT-quantile / calibrated-
# residual machinery, not invented for this. network.py's own
# build_plan() has had a fully-built, tested risk_aversion mechanism for
# exactly this since before this writer ever ran (see its own
# "CONFIDENCE-AWARE DISPATCH" docstring section) -- it was simply never
# wired up: this writer used to call resample_forecast(..., "value", ...)
# only, silently discarding the real lower/upper fields sitting right
# there in the same response.
#
# 0.25 is a real, deliberately MODEST choice, not the mechanism's own
# default-safe 0.0 (would waste real, already-computed data) or its
# extreme 1.0 (would plan for the full pessimistic bound every period,
# regardless of how tight/confident that period's own real forecast is
# -- this project's own many prior sessions of P2P dispatch tuning were
# all done against risk_aversion=0.0 behaviour; jumping straight to an
# aggressive setting risks visibly changing already-tuned dispatch
# timing on the very first deploy of a brand-new, never-live-tested
# mechanism). A real, tunable lever going forward -- raise it if the
# Solver is later found under-provisioning against real forecast misses,
# lower it (back to 0.0) if 0.25 is ever found overly conservative.
#
# 2026-08-21 (task #128): this is now only the FALLBACK default, read
# once at deploy time -- the LIVE value comes from
# number.nimbus_solver_risk_aversion (dashboard-editable, per the direct
# household ask for "a flexible sliding charging urgency control"),
# fetched fresh from cfg on every solve. See main()'s own risk_aversion=
# read for the exact fallback logic (falls back to this constant only if
# the live entity is somehow unavailable, not on every run).
RISK_AVERSION = 0.25


def terminal_value_checkpoints(cfg: dict, grid_times: list[datetime]) -> list[int]:
    """Where the battery's terminal-value curve applies: the horizon's last
    period always; and, while a P2P block is configured, the moment each day's
    first block opens.

    What the curve protects between those days (22 Aug 2026) is energy for the
    next committed window: without it the plan kept selling past a window's
    close at little more than the discharge cost, and came to the next window
    short. So it is measured where that window opens. Energy sold at 21:00 or
    at 01:00 leaves the same for tomorrow's 17:00 block, and the plan takes the
    better price; energy that solar or cheap import refills before the block
    costs nothing to sell.

    Until 4 Dec 2026 it was measured at every midnight instead, which paid for
    energy merely held through midnight: a tester's plan skipped 13.2 c at
    21:00 to sell at 12.2 c at 01:00 (with blocks), as another's had skipped
    15.0-15.6 c before midnight for 12.2-12.9 c after it (29 Nov 2026, no
    blocks: since then no midnight credit without blocks).
    """
    last = [len(grid_times) - 1]
    blocks = solver_shared._configured_p2p_blocks(cfg)
    if not blocks:
        return last
    opening_minute = min(start for _rate, start, _end in blocks)
    return sorted(set(block_opening_period_indices(grid_times, opening_minute) + last))


def block_opening_period_indices(
    grid_times: list[datetime], opening_minute: int
) -> list[int]:
    """The period index whose end is the moment the day's first P2P block opens
    (`opening_minute`, local minutes of the day), for every such moment inside
    the horizon: `soc[idx]` is the battery's state as that block opens.

    A period that spans the opening counts as ending at it (the period that
    contains the opening's start is the one before the block's first period).
    An opening at or before the horizon's first period's start is not in it.
    """
    indices: list[int] = []
    for t in range(len(grid_times) - 1):
        start, end = _local(grid_times[t]), _local(grid_times[t + 1])
        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        for d in (day, day + timedelta(days=1)):
            opening = d + timedelta(minutes=opening_minute)
            if start < opening <= end:
                indices.append(t)
    return sorted(set(indices))


def block_need_caps_kwh(
    cfg: dict,
    grid_times: list[datetime],
    checkpoints: list[int],
    period_hours: list[float],
    load_kw: list[float],
    discharge_efficiency: float,
    load_upper_kw: list[float] | None = None,
) -> dict[int, float] | None:
    """What each block-opening checkpoint may credit: the kWh that evening
    needs from the battery, the blocks' energy and the house until the
    evening's last block closes, at the battery's discharge efficiency
    (5 Dec 2026, a reviewer's note on #2748: a credit on every stored kWh
    held back energy a small spike a few cents above the evening would
    have paid for, though the block could never use it). The horizon's last
    period is not capped. None without blocks.

    The house part uses the load forecast's upper band where there is one
    (`load_upper_kw`), never below the central forecast: a block is a
    commitment, so the cap must not leave the battery short of it on an
    evening the house uses more than forecast (6 Dec 2026, review).
    Evening solar is not counted, which overstates the need slightly: the
    safe side. A block always ends by midnight, since a block whose end is
    not after its start is not configured (`_configured_p2p_blocks`).
    """
    blocks = solver_shared._configured_p2p_blocks(cfg)
    if not blocks:
        return None
    n = len(grid_times)
    opening_minute = min(start for _rate, start, _end in blocks)
    closing_minute = max(end for _rate, _start, end in blocks)
    eff = max(min(discharge_efficiency, 1.0), 1e-6)
    caps: dict[int, float] = {}
    for idx in checkpoints:
        if idx >= n - 1:
            continue
        opened = _local(grid_times[idx + 1])
        day = opened.replace(hour=0, minute=0, second=0, microsecond=0)
        if (opened - day).total_seconds() / 60 < opening_minute:
            day -= timedelta(
                days=1
            )  # a period spanning the opening ends a little after it
        closes = day + timedelta(minutes=closing_minute)
        need = 0.0
        for t in range(idx + 1, n):
            start = _local(grid_times[t])
            if start >= closes:
                break
            minute = (start - day).total_seconds() / 60
            rate = sum(r for r, s, e in blocks if s <= minute < e)
            house = float(load_kw[t])
            if load_upper_kw is not None and t < len(load_upper_kw):
                house = max(house, float(load_upper_kw[t]))
            need += (rate + max(house, 0.0)) * float(period_hours[t])
        caps[idx] = need / eff
    return caps


def midnight_boundary_period_indices(grid_times: list[datetime]) -> list[int]:
    """Real, direct fix for the 2026-08-22 finding (shadow-mode chart
    evidence): the Solver's own plan kept discharging for ~1hr PAST the
    real P2P window's close, at essentially unchanged export price.
    Root cause: terminal_value_breakpoints only ever protected soc at
    the horizon's own true FINAL period (see terminal_value_period_
    indices' own docstring, nimbus repo elements.py) -- every OTHER day
    boundary in this multi-day horizon had nothing telling the LP
    tomorrow has its own P2P opportunity too, so with discharge_cost
    held at a real, deliberately tiny $0.01/kWh, any export price above
    that stayed "profitable" forever and it just kept selling toward
    the floor.

    Returns the period index immediately BEFORE each real local
    midnight -- i.e. soc[idx] represents the battery's state at the
    exact moment a real day (and this household's own real P2P window)
    closes, the correct anchor for "how much should be held back going
    into tomorrow". grid_times[t].hour is already real local AEST (see
    build_tiered_grid -- 'now' is built from LOCAL_TZ, not UTC), so
    no timezone conversion is needed here. Works correctly regardless of
    which tier a given midnight falls in -- the 5-min Tier1 region and
    the 1-hour Tier2 region both break exactly on real hour boundaries,
    so "the period right before an hour-0 period" is always well-
    defined either way.
    """
    indices = []
    for t in range(len(grid_times) - 1):
        if _local(grid_times[t]).hour != 0 and _local(grid_times[t + 1]).hour == 0:
            indices.append(t)
    return indices


def terminal_value_breakpoints_for(
    base_rate: float, min_soc_kwh: float, max_soc_kwh: float
) -> list:
    """Concave piecewise-linear terminal value (Solver audit item #7,
    Nimbus PR #35) -- switched on live 2026-08-19, replacing the flat
    salvage_value mechanism above. Proven on 2 real household nights
    (2026-08-16/17) to be ~$3.12-3.15/day MORE profitable AND to avoid
    the flat mechanism's own confirmed real pathology: driving straight
    to a hard SoC corner every night (100% or the floor) with zero
    smooth transition -- the exact same class of behaviour HAEO itself
    was caught live doing on 2026-08-19 (different root cause -- a
    drifted 100% efficiency setting -- but the identical symptom).

    Same 3-segment shape already validated this session in
    scripts/research/forward_value_comparison.py's own real-data
    comparison, calibrated here to the SAME average $/kWh as whatever
    flat salvage_value rate it replaces (base_rate), so switching this
    on reflects a change in CURVATURE, not a change in how much total
    terminal value is being modeled -- the household isn't being handed
    a different valuation, just a smoother one.
    """
    above_floor = max_soc_kwh - min_soc_kwh
    return [
        (above_floor * 0.15, base_rate * 2.2),
        (above_floor * 0.55, base_rate * 1.0),
        (above_floor * 0.30, base_rate * 0.35),
    ]


# nimbus issue #489: HiGHS ranging (what `switch.nimbus_solver_flex_signals_
# enabled` turns on) was measured on a real install at ~9x solve time -- a
# median of 1.16 s became 10.3 s -- and it ran on EVERY solve, which on the
# native runtime is one every ~17 seconds. That cost is why the switch cannot
# be left on, and so why every flex sensor reads `unknown` in practice.
#
# The signals do not need that cadence. What consumes them is the
# nem-flex-telemetry record, which is one record per 5-minute NEM interval
# (#495, `last_complete_interval_start()`), and a grid-operator/aggregator
# surface whose natural unit is the same 5-minute dispatch interval. Ranging
# the first solve of each interval gives every record the same inputs it gets
# today while paying for ranging once per interval rather than ~18 times.
#
# Keyed on the UTC 5-minute slot of `now`, and recorded only once a solve has
# actually produced signals -- so a ranging solve that fails is retried on the
# next cycle rather than skipping the interval. A mutated dict rather than a
# rebound name, for #1437's reason: tests and callers can hold a reference.
#
# The standalone/cron deployment runs one process per solve, so this state
# never survives between its solves and it ranges every run, exactly as it
# always has. Only the long-lived native runtime is changed.
FLEX_RANGING_INTERVAL_SECONDS = 300
_FLEX_RANGING_STATE: dict[str, int | None] = {"slot": None}


def _flex_ranging_slot(now: datetime) -> int:
    return int(now.timestamp() // FLEX_RANGING_INTERVAL_SECONDS)


def flex_ranging_due(now: datetime) -> bool:
    """True unless this 5-minute interval already has a ranging solve."""
    return _FLEX_RANGING_STATE["slot"] != _flex_ranging_slot(now)


def reset_flex_ranging_state() -> None:
    """Forget which interval last ranged -- the next call is due."""
    _FLEX_RANGING_STATE["slot"] = None


# nimbus issue #1797: two-stage stochastic dispatch in the main solve
# (solver/stochastic_dispatch.py has the model and why it is built this way).
#
# switch.nimbus_solver_stochastic_dispatch OFF (the default): the
# deterministic plan drives dispatch exactly as before, and the stochastic
# solve runs in SHADOW, at most once per STOCHASTIC_SHADOW_INTERVAL_SECONDS,
# publishing only its summary. Measured on the reference household's live
# inputs (16 Oct 2026, 204 periods): 2.6 s for the stochastic solve against
# 0.5 s deterministic without the offer curve, 11-14 s with two deferrable
# loads (a MIP). The shadow solve runs on its own background thread, started
# AFTER the cycle has its deterministic plan and returning immediately: the
# plan the household dispatches on is never held back by a number nobody acts
# on, and `solve_seconds` stays the live solve's. Each cycle publishes the
# most recent finished summary (it carries its own `computed_at`), so the
# attribute does not flicker between solves. A shadow solve slower than
# STOCHASTIC_SLOW_SECONDS backs off to once an hour.
#
# ON: the stochastic plan replaces the deterministic one for publishing and
# dispatch, every cycle, solved in-line under a total budget of
# STOCHASTIC_DRIVE_BUDGET_SECONDS (every joint call build_plan() makes, not
# one). The deterministic solve still runs first, so there is always a plan to
# fall back to. A cycle publishes the deterministic plan, and says why in
# `fallback_reason`, when the stochastic solve:
#   * raises, is not optimal, or runs out of budget;
#   * was built on the solar ENVELOPE rather than a calibrated p10/p90 (#1807)
#     -- its "p10/p90" are nominal, so the hedge it computes is too;
#   * relaxed a thermal deadline, or left flows two-way, where the
#     deterministic plan did not -- drive never dispatches a weaker plan;
#   * does not honour its own non-anticipativity (gap above tolerance) or has
#     a non-finite scenario cost.
# After any fallback the next attempt waits STOCHASTIC_SHADOW_INTERVAL_SECONDS,
# doubling on each consecutive one up to STOCHASTIC_SLOW_BACKOFF_SECONDS, so an
# install that cannot afford it (a large MIP) is not paying for it every 15 s.
# Each reason is logged once until it changes or a stochastic plan drives.
#
# Switching modes resets the cadence: the next cycle is due at once, and no
# summary from the other mode is ever re-published under the new one.
#
# In-process state, like _FLEX_RANGING_STATE above: the standalone/cron copy
# runs one process per solve and has no stochastic solve.
STOCHASTIC_SHADOW_INTERVAL_SECONDS = 300
STOCHASTIC_SLOW_SECONDS = 20.0
STOCHASTIC_SLOW_BACKOFF_SECONDS = 3600
STOCHASTIC_DRIVE_BUDGET_SECONDS = 10.0
# Shadow solves get the per-call limit and a total budget of their own; they
# run off the dispatch path, so they can afford a MIP.
STOCHASTIC_SHADOW_BUDGET_SECONDS = 30.0
# #2025 (Mark Purcell's backstop): a cycle whose deterministic solve alone
# took at least this share of the shadow budget skips the shadow solve. The
# joint problem is three copies of that one, so it cannot fit the budget,
# and a shadow computation must never cost more than it is worth. Drive mode
# skips at the same share of its own budget (#2047).
STOCHASTIC_SHADOW_SKIP_SHARE = 0.5
# Kept for the shadow slow-solve threshold's history: a drive solve is bounded
# by STOCHASTIC_DRIVE_BUDGET_SECONDS instead.
STOCHASTIC_DRIVE_TIME_LIMIT_SECONDS = STOCHASTIC_DRIVE_BUDGET_SECONDS
# True runs the shadow solve on its own thread. solver_runtime._ensure_ready()
# turns it on in Home Assistant; everywhere else (the cron copy, tests, the
# golden master) the shadow solve stays in-line and deterministic.
STOCHASTIC_SHADOW_IN_BACKGROUND = False
_STOCHASTIC_LOCK = threading.Lock()
_STOCHASTIC_STATE: dict[str, Any] = {
    "mode": None,
    "last_run": None,
    "last_seconds": None,
    "summary": None,
    "last_fallback": None,
    "consecutive_fallbacks": 0,
    "thread": None,
    # stochastic_dispatch.detail_attribute() of the solve behind `summary`:
    # each scenario's SoC and battery path. Served by the response-only
    # nimbus_load.get_stochastic_summary, never published as an attribute.
    "detail": None,
    # stochastic_dispatch.paths_attribute() of the same solve as `summary`,
    # published as the `stochastic_paths` attribute.
    "paths": None,
}


def reset_stochastic_state() -> None:
    """Forget the last stochastic solve -- the next call is due. A shadow
    solve still running finishes into the reset state harmlessly: its result
    is dropped (see `_store_shadow_result`)."""
    with _STOCHASTIC_LOCK:
        _STOCHASTIC_STATE.update(
            mode=None,
            last_run=None,
            last_seconds=None,
            summary=None,
            last_fallback=None,
            consecutive_fallbacks=0,
            thread=None,
            detail=None,
            paths=None,
        )


def stochastic_paths_for(summary: dict | None) -> dict | None:
    """The scenario SoC paths of the solve behind `summary` (this exact
    summary object), or None -- so a published `stochastic_paths` never
    belongs to a different solve than the `stochastic` beside it."""
    if summary is None:
        return None
    with _STOCHASTIC_LOCK:
        if _STOCHASTIC_STATE["summary"] is summary:
            return _STOCHASTIC_STATE["paths"]
    return None


def stochastic_snapshot() -> dict[str, Any]:
    """A copy of the in-process stochastic state for the response-only
    `nimbus_load.get_stochastic_summary` service: the latest summary, the
    per-scenario detail behind it, and the cadence. Reads this process's
    own state, so on an install whose plan sensor is overwritten by a
    mirrored copy it still shows the install's own solve."""
    with _STOCHASTIC_LOCK:
        state = _STOCHASTIC_STATE
        thread = state["thread"]
        last_run = state["last_run"]
        return copy.deepcopy(
            {
                "mode": state["mode"],
                "summary": state["summary"],
                "detail": state["detail"],
                "last_run": None if last_run is None else last_run.isoformat(),
                "last_fallback": state["last_fallback"],
                "consecutive_fallbacks": state["consecutive_fallbacks"],
                "shadow_running": thread is not None and thread.is_alive(),
                "shadow_in_background": STOCHASTIC_SHADOW_IN_BACKGROUND,
            }
        )


def wait_for_stochastic_shadow(timeout: float | None = None) -> bool:
    """Block until the running shadow solve (if any) finishes. True when none
    is running afterwards. For tests and orderly shutdown; the live cycle
    never waits."""
    with _STOCHASTIC_LOCK:
        thread = _STOCHASTIC_STATE["thread"]
    if thread is None:
        return True
    thread.join(timeout)
    return not thread.is_alive()


def stochastic_settings(cfg: dict) -> dict[str, Any]:
    """The stochastic solve's tuning dials (nimbus #1797), from the dashboard
    numbers in `cfg`, each clamped to its entity's own range. The defaults are
    the values these were hardcoded to before they became settings."""

    def num(key: str, default: float, lo: float, hi: float) -> float:
        return min(max(float(solver_shared._cfg_num(cfg, key, default)), lo), hi)

    tail = num("solver_stochastic_tail_weight", 0.3, 0.05, 0.45)
    return {
        "weights": (tail, 1.0 - 2.0 * tail, tail),
        "stage1_minutes": num(
            "solver_stochastic_stage1_minutes",
            stochastic_dispatch.STAGE1_MINUTES,
            5.0,
            120.0,
        ),
        "drive_budget_seconds": num(
            "solver_stochastic_drive_budget_seconds",
            STOCHASTIC_DRIVE_BUDGET_SECONDS,
            2.0,
            60.0,
        ),
        "interval_seconds": 60.0
        * num(
            "solver_stochastic_shadow_interval_minutes",
            STOCHASTIC_SHADOW_INTERVAL_SECONDS / 60.0,
            1.0,
            60.0,
        ),
    }


def run_stochastic_dispatch(
    cfg: dict,
    *,
    now: datetime,
    plan: network.Plan,
    build_kwargs: dict[str, Any],
    deterministic_seconds: float,
) -> tuple[network.Plan, dict | None]:
    """The plan to publish and the `stochastic` summary for it.

    Returns `plan` itself unless the switch is on and the stochastic solve
    produced a plan at least as safe as `plan`, in budget. See the comment
    above for the cadence and fallback rules."""
    drive = bool(cfg.get("solver_stochastic_dispatch", False))
    mode = "drive" if drive else "shadow"
    state = _STOCHASTIC_STATE
    with _STOCHASTIC_LOCK:
        if state["mode"] != mode:
            # A toggle: the other mode's summary and cadence do not carry over.
            state.update(
                mode=mode,
                last_run=None,
                last_seconds=None,
                summary=None,
                last_fallback=None,
                consecutive_fallbacks=0,
                detail=None,
                paths=None,
            )
    if plan.status != "optimal":
        return plan, _stochastic_fallback(
            mode, now, "deterministic_not_optimal", plan, deterministic_seconds
        )
    settings = stochastic_settings(cfg)
    if drive:
        return _run_drive(now, plan, build_kwargs, deterministic_seconds, settings)
    return plan, _run_shadow(now, plan, build_kwargs, deterministic_seconds, settings)


def _due(now: datetime, wait: float) -> bool:
    last_run = _STOCHASTIC_STATE["last_run"]
    if last_run is None:
        return True
    elapsed = (now - last_run).total_seconds()
    return elapsed < 0 or elapsed >= wait


def _run_shadow(
    now: datetime,
    plan: network.Plan,
    build_kwargs: dict[str, Any],
    deterministic_seconds: float,
    settings: dict[str, Any],
) -> dict | None:
    """Start a shadow solve when one is due and none is running; return the
    latest finished summary (or a placeholder before the first)."""
    state = _STOCHASTIC_STATE
    if deterministic_seconds >= STOCHASTIC_SHADOW_SKIP_SHARE * (
        STOCHASTIC_SHADOW_BUDGET_SECONDS
    ):
        _log_fallback_once(
            "deterministic_too_slow",
            f"the main plan alone took {deterministic_seconds:.1f} s of the "
            f"{STOCHASTIC_SHADOW_BUDGET_SECONDS:.0f} s shadow budget, so no "
            "shadow solve this cycle; dispatch is unaffected",
        )
        return _stochastic_fallback(
            "shadow", now, "deterministic_too_slow", plan, deterministic_seconds
        )
    with _STOCHASTIC_LOCK:
        last_seconds = state["last_seconds"]
        slow = last_seconds is not None and last_seconds > STOCHASTIC_SLOW_SECONDS
        wait = STOCHASTIC_SLOW_BACKOFF_SECONDS if slow else settings["interval_seconds"]
        thread = state["thread"]
        running = thread is not None and thread.is_alive()
        start = not running and _due(now, wait)
        if start:
            state["last_run"] = now
    if start:
        # The background solve reads copies: the cycle goes on to mutate its
        # own plan (apply_commanded_state_guard) and may rebuild inputs.
        job_kwargs = copy.deepcopy(build_kwargs)
        det = _deterministic_facts(plan, deterministic_seconds)
        blend_weight = plan.calibration_weight_used
        if STOCHASTIC_SHADOW_IN_BACKGROUND:
            worker = threading.Thread(
                target=_shadow_job,
                args=(now, job_kwargs, blend_weight, det, settings),
                name="nimbus_stochastic_shadow",
                daemon=True,
            )
            with _STOCHASTIC_LOCK:
                state["thread"] = worker
            worker.start()
        else:
            _shadow_job(now, job_kwargs, blend_weight, det, settings)
    with _STOCHASTIC_LOCK:
        summary = state["summary"]
    if summary is not None:
        return summary
    return _stochastic_fallback(
        "shadow", now, "shadow_solve_pending", plan, deterministic_seconds
    )


def _deterministic_facts(plan: network.Plan, deterministic_seconds: float) -> dict:
    """What the summary needs from the deterministic plan, read now so a
    background job never touches the live plan object."""
    return {
        "plan": copy.deepcopy(plan),
        "seconds": float(deterministic_seconds),
    }


def _shadow_job(
    now: datetime,
    build_kwargs: dict[str, Any],
    blend_weight: float | None,
    det: dict,
    settings: dict[str, Any],
) -> None:
    """One shadow solve; never raises (it may run on its own thread)."""
    reason: str | None
    try:
        result = stochastic_dispatch.build_stochastic_plan(
            build_kwargs,
            blend_weight=blend_weight,
            budget_seconds=STOCHASTIC_SHADOW_BUDGET_SECONDS,
            weights=settings["weights"],
            stage1_minutes=settings["stage1_minutes"],
        )
    except Exception as err:  # noqa: BLE001 -- a shadow failure must not escape its thread
        solver_shared._LOGGER.debug(
            "Nimbus #1797: shadow stochastic solve raised", exc_info=True
        )
        reason = f"error:{type(err).__name__}"
        _log_fallback_once(
            reason, "shadow summary only; dispatch is unaffected", err=err
        )
        summary = _stochastic_fallback(
            "shadow", now, reason, det["plan"], det["seconds"]
        )
        _store_shadow_result(now, None, summary, reason, None, None)
        return
    reason = _refusal_reason(result, det["plan"], drive=False)
    if reason is not None and reason != "no_solar_band":
        _log_fallback_once(
            reason, "shadow summary only; dispatch is unaffected", result=result
        )
    summary = stochastic_dispatch.summary_attribute(
        result,
        mode="shadow",
        deterministic_plan=det["plan"],
        deterministic_solve_seconds=det["seconds"],
        drives_dispatch=False,
        fallback_reason=reason,
        computed_at=now.isoformat(),
        grid=build_kwargs["grid"],
        hours=build_kwargs["periods"].hours,
    )
    _store_shadow_result(
        now,
        result.solve_seconds,
        summary,
        reason,
        stochastic_dispatch.detail_attribute(result),
        stochastic_dispatch.paths_attribute(result),
    )


def _store_shadow_result(
    started: datetime,
    seconds: float | None,
    summary: dict,
    reason: str | None,
    detail: dict | None,
    paths: dict | None,
) -> None:
    with _STOCHASTIC_LOCK:
        state = _STOCHASTIC_STATE
        # A reset or a switch to drive since this job started: drop it.
        if state["mode"] != "shadow" or state["last_run"] != started:
            return
        state.update(
            last_seconds=seconds,
            summary=summary,
            last_fallback=reason,
            detail=detail,
            paths=paths,
        )


def _run_drive(
    now: datetime,
    plan: network.Plan,
    build_kwargs: dict[str, Any],
    deterministic_seconds: float,
    settings: dict[str, Any],
) -> tuple[network.Plan, dict]:
    state = _STOCHASTIC_STATE
    budget = float(settings["drive_budget_seconds"])
    if deterministic_seconds >= STOCHASTIC_SHADOW_SKIP_SHARE * budget:
        # #2047 (Mark Purcell): the shadow's backstop (#2025), on the dispatch
        # path. The main plan is already computed and is what this publishes;
        # the backoff is untouched, since nothing was tried.
        _log_fallback_once(
            "deterministic_too_slow",
            f"the main plan alone took {deterministic_seconds:.1f} s of the "
            f"{budget:.0f} s drive budget, so no stochastic solve this cycle; "
            "this cycle publishes the deterministic plan",
        )
        return plan, _stochastic_fallback(
            "drive", now, "deterministic_too_slow", plan, deterministic_seconds
        )
    with _STOCHASTIC_LOCK:
        n_fail = int(state["consecutive_fallbacks"])
        wait = (
            0.0
            if n_fail == 0
            else min(
                settings["interval_seconds"] * 2 ** (n_fail - 1),
                STOCHASTIC_SLOW_BACKOFF_SECONDS,
            )
        )
        due = _due(now, wait)
        if due:
            state["last_run"] = now
        last_fallback = state["last_fallback"]
    if not due:
        return plan, _stochastic_fallback(
            "drive",
            now,
            f"cooldown_after:{last_fallback}",
            plan,
            deterministic_seconds,
        )
    action = "this cycle publishes the deterministic plan"
    reason: str | None
    try:
        result = stochastic_dispatch.build_stochastic_plan(
            build_kwargs,
            blend_weight=plan.calibration_weight_used,
            budget_seconds=settings["drive_budget_seconds"],
            weights=settings["weights"],
            stage1_minutes=settings["stage1_minutes"],
        )
    except Exception as err:  # noqa: BLE001 -- never break the deterministic plan
        solver_shared._LOGGER.debug(
            "Nimbus #1797: drive stochastic solve raised", exc_info=True
        )
        reason = f"error:{type(err).__name__}"
        _log_fallback_once(reason, action, err=err)
        summary = _stochastic_fallback(
            "drive", now, reason, plan, deterministic_seconds
        )
        _record_drive(None, reason)
        return plan, summary
    reason = _refusal_reason(result, plan, drive=True)
    published = plan
    if reason is None and result.plan is not None:
        published = _with_deterministic_signals(result.plan, plan)
    elif reason is not None and reason != "no_solar_band":
        _log_fallback_once(reason, action, result=result)
    _record_drive(result.solve_seconds, reason)
    summary = stochastic_dispatch.summary_attribute(
        result,
        mode="drive",
        deterministic_plan=plan,
        deterministic_solve_seconds=deterministic_seconds,
        drives_dispatch=published is not plan,
        fallback_reason=reason,
        computed_at=now.isoformat(),
        grid=build_kwargs["grid"],
        hours=build_kwargs["periods"].hours,
    )
    if published is not plan:
        summary["signals_from"] = "deterministic"
    with _STOCHASTIC_LOCK:
        _STOCHASTIC_STATE["summary"] = summary
        _STOCHASTIC_STATE["detail"] = stochastic_dispatch.detail_attribute(result)
        _STOCHASTIC_STATE["paths"] = stochastic_dispatch.paths_attribute(result)
    return published, summary


def _record_drive(seconds: float | None, reason: str | None) -> None:
    with _STOCHASTIC_LOCK:
        state = _STOCHASTIC_STATE
        state["last_seconds"] = seconds
        if reason is None:
            state["consecutive_fallbacks"] = 0
            state["last_fallback"] = None
        else:
            # "no_solar_band" is the ordinary nothing-to-hedge case (night,
            # no band): retry next cycle, not after a backoff.
            if reason != "no_solar_band":
                state["consecutive_fallbacks"] = int(state["consecutive_fallbacks"]) + 1
            state["last_fallback"] = reason


def _refusal_reason(
    result: stochastic_dispatch.StochasticResult,
    deterministic: network.Plan,
    *,
    drive: bool,
) -> str | None:
    """Why `result` must not be published (in drive) or be trusted (in
    shadow, where the same reasons are reported), or None."""
    if result.status == "no_band":
        return "no_solar_band"
    if result.status != "optimal" or result.plan is None:
        return f"stochastic_{result.status}"
    costs = list(result.scenario_costs.values())
    if result.expected_cost is None or not all(
        np.isfinite(c) for c in [*costs, result.expected_cost]
    ):
        return "scenario_cost_not_finite"
    gap = result.nonanticipativity_max_gap
    if gap is None or gap > stochastic_dispatch.NONANTICIPATIVITY_TOLERANCE:
        return "nonanticipativity_violated"
    if result.thermal_guarantee_relaxed and not deterministic.thermal_guarantee_relaxed:
        return "thermal_guarantee_relaxed"
    if result.direction_exclusivity in (
        "declined",
        "still_two_way",
    ) and deterministic.direction_exclusivity not in ("declined", "still_two_way"):
        return f"direction_{result.direction_exclusivity}"
    if drive and result.solar_band != "calibrated":
        return "solar_band_not_calibrated"
    return None


def _with_deterministic_signals(
    stochastic_plan: network.Plan, deterministic: network.Plan
) -> network.Plan:
    """The joint model computes no ranging or offer curve (sweeping one
    scenario's price would misprice it); every signal field is taken from the
    deterministic solve, all from ONE source, so no published signal set mixes
    the two."""
    return dataclasses.replace(
        stochastic_plan,
        offer_curve_import=deterministic.offer_curve_import,
        offer_curve_export=deterministic.offer_curve_export,
        offer_curve_import_ranging=deterministic.offer_curve_import_ranging,
        offer_curve_export_ranging=deterministic.offer_curve_export_ranging,
        offer_curve_sweep_seconds=deterministic.offer_curve_sweep_seconds,
        offer_curve_deferred=deterministic.offer_curve_deferred,
        grid_signals=deterministic.grid_signals,
        battery_signals=deterministic.battery_signals,
        load_signals=deterministic.load_signals,
    )


def _log_fallback_once(
    reason: str,
    action: str,
    *,
    result: stochastic_dispatch.StochasticResult | None = None,
    err: BaseException | None = None,
) -> None:
    """One WARNING per reason until it changes or a stochastic plan drives
    (solver/lp.py keeps its own diagnostics quiet on the joint solve)."""
    with _STOCHASTIC_LOCK:
        if _STOCHASTIC_STATE["last_fallback"] == reason:
            return
        _STOCHASTIC_STATE["last_fallback"] = reason
    if err is not None:
        solver_shared._LOGGER.warning(
            "Nimbus #1797: stochastic solve raised %s: %s (fallback_reason=%s) -- %s",
            type(err).__name__,
            err,
            reason,
            action,
        )
        return
    solver_shared._LOGGER.warning(
        "Nimbus #1797: stochastic plan not used "
        "(fallback_reason=%s, status=%s, raw_status=%s, %.2f s) -- %s",
        reason,
        None if result is None else result.status,
        None if result is None else result.raw_status,
        0.0 if result is None else result.solve_seconds,
        action,
    )


def _stochastic_fallback(
    mode: str,
    now: datetime,
    reason: str,
    plan: network.Plan,
    deterministic_seconds: float,
) -> dict:
    """A summary for a cycle with no stochastic solve to report."""
    return {
        "mode": mode,
        "status": "skipped",
        "drives_dispatch": False,
        "fallback_reason": reason,
        "deterministic_total_cost": None
        if plan.total_cost is None
        else round(float(plan.total_cost), 4),
        "deterministic_solve_seconds": round(float(deterministic_seconds), 4),
        "computed_at": now.isoformat(),
    }


# nimbus issue #1417: the period-0 pin instrument.
#
# The charge-window chatter is period[0] of consecutive plans crossing the
# dispatch automation's +/-0.05 kW deadband. #1406's reshaped proximal anchor
# already prices a 40 kW deviation on period[0] at ~$1.80, ~66x what a
# degenerate flip at the p90 adjacent-period spread can earn -- so the
# crossings that remain are mostly NOT ties the anchor fails to catch, or at
# least the published data cannot show they are. Three candidates, with
# opposite remedies: a genuine re-plan on new inputs (leave the LP alone; the
# fix is hysteresis in the automation), an anchor pulling toward a moved
# baseline, or a tie in something the anchor does not cover.
#
# This separates them. On a solve whose period[0] lands in a different
# deadband class from the previous plan's period[0], re-solve once with
# period[0] pinned to the previous value and log the objective difference:
#
#   delta ~ 0              -> a tie: the anchor should have held it
#   delta large            -> the new period[0] is genuinely better; read the
#                             logged inputs against the previous line to tell
#                             "the forecast moved" from "it did not"
#   delta None, pinned     -> the previous setpoint is infeasible under the
#   status=infeasible         current model. The listed checks explain
#                             sufficient period-0 violations where available;
#                             they do not establish that the observed direction
#                             reversal was the only feasible alternative (a
#                             smaller same-direction setpoint, or zero, may
#                             still have been feasible). `blocked_by(<battery>)=`
#                             names the participant -- batteries[0] only, by its
#                             solver name -- and each period-0 check it fails
#                             (#1577, solver/pin_blockers.py): battery power or
#                             power curve, SoC headroom or reserve, a shared
#                             charger, the grid export limit or a fixed P2P
#                             export commitment. `unexplained_at_period0` means
#                             no single period-0 check explains it; it is NOT
#                             evidence that a device is safe to control or that
#                             a limit should be relaxed. Nothing reads these
#                             fields: they are a log line, never a Repair, a
#                             limit change or a dispatch input. Computed by
#                             arithmetic, no extra solve, and only on this
#                             already-infeasible branch.
#
# The pin is a restriction of the same problem, so delta >= 0 by construction
# (to solver tolerance). The published plan is never touched: the re-solve's
# only output is one log line.
#
# OFF unless its own logger is at DEBUG. Turn it on with
#   logger.set_level: {custom_components.nimbus_load.solver_plan.period0_pin: debug}
# which is a plain HA service, needs no new entity or option, and resets on
# restart. Pinned to INFO at import so setting the whole integration to DEBUG
# does NOT quietly add a re-solve to every crossing cycle. Cost when on: one
# extra solve per crossing (~7/hour on the reference household's charge
# window), with ranging and the offer curve off in the re-solve.
DISPATCH_DEADBAND_KW = 0.05
PERIOD0_PIN_LOGGER = logging.getLogger(f"{__name__}.period0_pin")
if PERIOD0_PIN_LOGGER.level == logging.NOTSET:
    PERIOD0_PIN_LOGGER.setLevel(logging.INFO)


def _deadband_class(net_kw: float) -> int:
    """The dispatch automation's own three-way read of period[0]:
    +1 Discharge, -1 Charge, 0 Self-Consume."""
    if net_kw > DISPATCH_DEADBAND_KW:
        return 1
    if net_kw < -DISPATCH_DEADBAND_KW:
        return -1
    return 0


def _plan_mode(plan, idx: int = 0, home=None, soc_start_kwh=None) -> str | None:
    """The mode `plan` means at period `idx` (solver_shared.dispatch_mode);
    None when the plan cannot be read.

    `home` is the home battery's BatteryConfig: with it, what the battery can
    take and give by itself that period is known (its power limits, and its
    room and energy at the period's start: `soc_start_kwh`, else the plan's
    own SoC before `idx`, else the battery's initial SoC). Without it (a test
    plan, a diagnostic) the battery is taken as never full and never empty."""
    try:
        batteries = list(getattr(plan, "batteries", None) or [])
        if len(batteries) > 1:
            # the home battery's own power; the others are part of the house
            battery = float(batteries[0].discharge_kw[idx]) - float(
                batteries[0].charge_kw[idx]
            )
        else:
            battery = float(plan.battery_discharge_kw[idx]) - float(
                plan.battery_charge_kw[idx]
            )
        grid_net = float(plan.grid_import_kw[idx]) - float(plan.grid_export_kw[idx])
    except (AttributeError, IndexError, TypeError, ValueError):
        return None
    if home is None:
        return solver_shared.dispatch_mode(battery_kw=battery, grid_net_kw=grid_net)
    try:
        if soc_start_kwh is None:
            if idx == 0:
                soc_start_kwh = float(home.initial_soc_kwh)
            elif batteries:
                soc_start_kwh = float(batteries[0].soc_kwh[idx - 1])
            else:
                soc_start_kwh = float(plan.battery_soc_kwh[idx - 1])
        hours = float(plan.periods.hours[idx])
        max_charge, max_discharge = (
            float(home.max_charge_kw),
            float(home.max_discharge_kw),
        )
        if home.charge_limit_kw_by_period is not None:
            max_charge = min(max_charge, float(home.charge_limit_kw_by_period[idx]))
        if home.discharge_limit_kw_by_period is not None:
            max_discharge = min(
                max_discharge, float(home.discharge_limit_kw_by_period[idx])
            )
        if not home.available:
            max_charge = max_discharge = 0.0
        charge_cap, discharge_cap = solver_shared.battery_caps_kw(
            soc_start_kwh=soc_start_kwh,
            hours=hours,
            min_soc_kwh=float(home.min_soc_kwh),
            max_soc_kwh=float(home.max_soc_kwh),
            max_charge_kw=max_charge,
            max_discharge_kw=max_discharge,
            charge_efficiency=float(home.charge_efficiency),
            discharge_efficiency=float(home.discharge_efficiency),
        )
    except (AttributeError, IndexError, TypeError, ValueError):
        return solver_shared.dispatch_mode(battery_kw=battery, grid_net_kw=grid_net)
    return solver_shared.dispatch_mode(
        battery_kw=battery,
        grid_net_kw=grid_net,
        charge_cap_kw=charge_cap,
        discharge_cap_kw=discharge_cap,
    )


def site_modes(plan, home=None) -> tuple[str, ...]:
    """Every period's mode (`_plan_mode`), for the plan to carry
    (`Plan.site_modes`); () when the plan cannot be read."""
    try:
        n = len(plan.periods.hours)
    except (AttributeError, TypeError):
        return ()
    modes: list[str] = []
    for i in range(n):
        mode = _plan_mode(plan, i, home)
        if mode is None:
            return ()
        modes.append(mode)
    return tuple(modes)


def _period0_net_kw(plan, idx: int = 0) -> float | None:
    """The home battery's net kW (+ discharge, - charge) in period `idx`.

    Its own power when the plan carries several batteries, as `_plan_mode`
    reads it (the others are part of the house), else the plan's total. The
    home battery's keep rules pin batteries[0] at this. It was the total for
    every plan (13 Dec 2026): harmless while a stored plan held only that
    total, but with every battery stored a home battery beside a car at
    11 kW would be compared by its own mode and then pinned at the sum.
    """
    try:
        batteries = list(getattr(plan, "batteries", None) or [])
        if len(batteries) > 1:
            return float(batteries[0].discharge_kw[idx]) - float(
                batteries[0].charge_kw[idx]
            )
        return float(plan.battery_discharge_kw[idx]) - float(
            plan.battery_charge_kw[idx]
        )
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


def _anchor_target_kw(plan, previous_plan) -> tuple[int | None, float | None]:
    """The previous-plan period the proximal anchor actually ties the new
    period[0] to, and its net kW.

    Not necessarily the previous plan's period[0]: `_align_previous_periods()`
    maps a new period to whichever OLD period's interval contains its start,
    so once a minute boundary has passed between two solves, new[0] is
    anchored to old[1]. If old[0] and old[1] differ, a crossing can be the
    previous plan's OWN scheduled change rather than a re-plan -- the
    distinction the first live readings (#1417, 1 Oct) needed to make.
    """
    try:
        mapping = network._align_previous_periods(plan.periods, previous_plan)
    except Exception:  # noqa: BLE001 - diagnostic only, never fatal
        solver_shared._LOGGER.debug(
            "Nimbus #1417 period0 pin: anchor alignment unavailable", exc_info=True
        )
        return None, None
    idx = mapping.get(0)
    if idx is None:
        return None, None
    return idx, _period0_net_kw(previous_plan, idx)


# A kW margin so float noise in two solves' period-0 export is not a
# difference (the dispatch deadband's own order of magnitude is far above it).
_EXPORT_FLOOR_TOL_KW = 0.01


def _sells_below_floor_instead(plan, pinned, export_floor: float) -> bool:
    """True when keeping `pinned` would export more in period 0 than the free
    `plan`, at a period-0 export price below `export_floor`. Never raises."""
    if export_floor <= 0:
        return False
    try:
        price0 = float(plan.effective_export_price[0])
        extra = float(pinned.grid_export_kw[0]) - float(plan.grid_export_kw[0])
    except (AttributeError, IndexError, TypeError, ValueError):
        return False
    return price0 < export_floor and extra > _EXPORT_FLOOR_TOL_KW


def _charges_from_grid_instead(plan, pinned) -> bool:
    """True when keeping `pinned` would charge the battery in period 0 and
    import more there than the free `plan` does: the kept charge would be
    bought from the grid. Never raises."""
    try:
        pinned_kw = _period0_net_kw(pinned)
        extra = float(pinned.grid_import_kw[0]) - float(plan.grid_import_kw[0])
    except (AttributeError, IndexError, TypeError, ValueError):
        return False
    if pinned_kw is None:
        return False
    return pinned_kw < -DISPATCH_DEADBAND_KW and extra > DISPATCH_DEADBAND_KW


def _surplus_charge_pin(plan, pinned, prev_kw, resolve_pinned, margin):
    """The previous charge, cut to what it can take without importing more
    in period 0 than the free `plan`, kept when it is still a charge and
    within `margin`. None otherwise. Never raises.

    The previous charge's kW was planned against an earlier solar reading.
    Kept whole, it buys the difference from the grid, so `grid_charge`
    refuses it; released, the free plan goes idle with the surplus exported
    below the floor, and the next solve's `export_floor` refuses holding
    idle. At midday the two alternated charge and idle every few minutes,
    each switch worth under a cent. A charge the surplus can carry stops
    that without buying anything the free plan would not buy."""
    try:
        extra = float(pinned.grid_import_kw[0]) - float(plan.grid_import_kw[0])
        cut_kw = min(0.0, float(prev_kw) + extra)
        if _deadband_class(cut_kw) != -1:
            return None
        cut = resolve_pinned(cut_kw)
        if (
            getattr(cut, "status", None) != "optimal"
            or cut.total_cost is None
            or plan.total_cost is None
            or _charges_from_grid_instead(plan, cut)
        ):
            return None
        delta = float(cut.total_cost) - float(plan.total_cost)
    except Exception:  # noqa: BLE001 - a stability aid must not fail a solve
        solver_shared._LOGGER.debug(
            "Nimbus #1654 period0 hysteresis: surplus charge re-solve failed",
            exc_info=True,
        )
        return None
    if delta > margin:
        return None
    return dataclasses.replace(
        cut,
        period0_hysteresis="kept_from_surplus",
        period0_hysteresis_delta=round(delta, 4),
    )


#: A power limit relaxed out of the way when diagnosing (#2127), kW.
_RELAXED_KW = 1000.0
#: The diagnosis runs at most this often while plans stay infeasible, s.
INFEASIBLE_DIAGNOSIS_EVERY_S = 600.0
#: ... and gives up after this long, keeping what it found, s.
INFEASIBLE_DIAGNOSIS_BUDGET_S = 20.0
_LAST_DIAGNOSIS: dict[str, Any] = {"at": None, "key": None, "causes": None}


def _settings_key(batteries: list, grid: Any) -> tuple:
    """The hard settings _relaxations() relaxes, to 0.1 kW / kWh: a change in
    any of them means a new diagnosis, not the last one's answer (Mark
    Purcell's review of #2127)."""

    def r(value: Any) -> Any:
        if value is None:
            return None
        return tuple(np.round(np.ravel(np.asarray(value, dtype=float)), 1))

    return (
        tuple(
            (
                b.name,
                r(b.min_soc_kwh),
                r(b.max_soc_kwh),
                r(b.max_charge_kw),
                r(b.max_discharge_kw),
                r(b.shared_charger_max_kw),
                r(b.must_have_soc_kwh),
                r(b.reserve_kwh),
                r(b.charge_by_kwh),
                r(b.period0_pin_net_kw),
                r(b.spike_override_discharge_kw),
            )
            for b in batteries
        ),
        r(grid.import_limit_kw),
        r(grid.export_limit_kw),
        grid.fixed_export_kw is not None,
        r(grid.min_export_kwh),
    )


def _battery_relaxations(batteries: list, i: int, grid: Any):
    """`_relaxations()` for battery `i`: each of its hard settings."""
    b = batteries[i]

    def swap(**changes):
        relaxed = list(batteries)
        relaxed[i] = dataclasses.replace(b, **changes)
        return relaxed, grid

    who = f" ({b.name})"
    if b.min_soc_kwh > 0 or b.max_soc_kwh < b.capacity_kwh:
        yield (
            "Battery Min SoC / Battery Max SoC" + who,
            *swap(min_soc_kwh=0.0, max_soc_kwh=b.capacity_kwh),
        )
    yield (
        "Max Charge Power / Max Discharge Power" + who,
        *swap(
            max_charge_kw=_RELAXED_KW,
            max_discharge_kw=_RELAXED_KW,
            charge_power_curve=None,
            discharge_power_curve=None,
            shared_charger_group=None,
            shared_charger_max_kw=None,
        ),
    )
    if b.must_have_soc_kwh is not None:
        yield (
            "departure target" + who,
            *swap(must_have_soc_kwh=None, must_have_soc_by_period_index=None),
        )
    if b.reserve_kwh > 0:
        yield "Battery Reserve" + who, *swap(reserve_kwh=0.0)
    if b.charge_by_kwh > 0:
        yield "Charge To / Charge By" + who, *swap(charge_by_kwh=0.0)
    if b.period0_pin_net_kw is not None:
        yield "the setpoint held for now" + who, *swap(period0_pin_net_kw=None)
    if b.spike_override_discharge_kw:
        yield "price spike discharge" + who, *swap(spike_override_discharge_kw=None)


def _relaxations(batteries: list, grid: Any):
    """(the setting as the household knows it, batteries, grid) with that one
    setting relaxed out of the way, for each hard setting the plan has."""
    for i in range(len(batteries)):
        yield from _battery_relaxations(batteries, i, grid)
    yield (
        "Grid Max Import",
        batteries,
        dataclasses.replace(grid, import_limit_kw=_RELAXED_KW),
    )
    yield (
        "Grid Max Export",
        batteries,
        dataclasses.replace(grid, export_limit_kw=_RELAXED_KW),
    )
    if grid.fixed_export_kw is not None or grid.min_export_kwh:
        yield (
            "the committed P2P export",
            batteries,
            dataclasses.replace(
                grid,
                fixed_export_kw=None,
                fixed_export_max_kw=None,
                min_export_kwh=None,
            ),
        )


def infeasible_causes(rebuild, batteries: list, grid: Any) -> tuple[str, ...]:
    """nimbus #2127: each setting that, relaxed on its own, makes a plan
    possible. `rebuild(batteries, grid)` re-solves the same problem with
    those configs. Stops at INFEASIBLE_DIAGNOSIS_BUDGET_S with what it has."""
    started = time.monotonic()
    causes = []
    for name, relaxed_batteries, relaxed_grid in _relaxations(batteries, grid):
        if time.monotonic() - started > INFEASIBLE_DIAGNOSIS_BUDGET_S:
            break
        try:
            status = rebuild(relaxed_batteries, relaxed_grid).status
        except Exception:  # noqa: BLE001 -- a diagnosis never fails the cycle
            solver_shared._LOGGER.debug(
                "Nimbus #2127: relaxing %s did not solve", name, exc_info=True
            )
            continue
        if status == "optimal":
            causes.append(name)
    return tuple(causes)


def _diagnosed(plan, rebuild, batteries: list, grid: Any):
    """`plan` with its infeasible causes: diagnosed again when the settings
    change or INFEASIBLE_DIAGNOSIS_EVERY_S has passed, the last answer reused
    in between."""
    if plan.status != "infeasible":
        _LAST_DIAGNOSIS.update(at=None, key=None, causes=None)
        return plan
    at = _LAST_DIAGNOSIS["at"]
    key = _settings_key(batteries, grid)
    if (
        at is None
        or key != _LAST_DIAGNOSIS["key"]
        or time.monotonic() - at >= INFEASIBLE_DIAGNOSIS_EVERY_S
    ):
        _LAST_DIAGNOSIS.update(
            at=time.monotonic(),
            key=key,
            causes=infeasible_causes(rebuild, batteries, grid),
        )
    return dataclasses.replace(plan, infeasible_causes=_LAST_DIAGNOSIS["causes"])


# nimbus #1654 step 2 (Mark Purcell, 3 Dec 2026): a switch is judged over how
# long the new direction is expected to last -- the free plan's run of periods
# in period 0's direction, up to this long -- not over a one-minute period 0.
# 2 Dec 2026 08:07: kept idle for $0.0019 (one minute's worth) while the house
# imported ~2.2 kW until 08:15.
PERIOD0_DWELL_CAP_H = 0.25
# The backstop that keeps what #1654 was for (18 Oct: 26 mode commands in 91
# minutes): after this many direction switches in the last hour, a switch the
# margin would allow is held off while keeping the previous direction is
# feasible.
PERIOD0_SWITCHES_PER_HOUR = 6
_PERIOD0_SWITCHES: list[float] = []


def _dwell_periods(plan, home=None) -> int:
    """How many periods from period 0 the plan stays in period 0's mode
    (`_plan_mode`: self-consume, hold, import, export), up to
    PERIOD0_DWELL_CAP_H. At least 1."""
    try:
        hours = [float(h) for h in plan.periods.hours]
    except (AttributeError, TypeError, ValueError):
        return 1
    want = _plan_mode(plan, 0, home)
    if not hours or want is None:
        return 1
    k, spent = 0, 0.0
    for i, h in enumerate(hours):
        if _plan_mode(plan, i, home) != want or spent >= PERIOD0_DWELL_CAP_H - 1e-9:
            break
        k += 1
        spent += h
    return max(k, 1)


# nimbus #1654 step 1 (Mark Purcell, 3 Dec 2026): Hold only when it pays. When
# period 0 holds the battery idle while the grid imports, the problem is
# re-solved with the battery covering that import for as long as the hold
# would last (the dwell, up to PERIOD0_DWELL_CAP_H). The re-solve counts the
# battery's later value, its losses and the discharge cost through the whole
# plan. If covering the import costs less than holding, by more than
# HOLD_CHECK_TOLERANCE, the Hold does not pay and Self-Consume is published.
# Not the stored-energy dual: at a SoC limit it reads only one side (the value
# of ADDING a kWh), so a full battery saved for the evening read as nearly
# worthless (found in the golden master, 3 Dec 2026). The Min SoC and the
# reserve are a hard floor in this test, whatever their price or hours.
HOLD_CHECK_TOLERANCE = 0.001  # $ over the dwell: a tie keeps the plan's Hold
# The mode the Hold check last published while period 0 held and imported:
# "hold", "self_consume", or None (period 0 was not holding).
_PERIOD0_HOLD_LAST: dict = {"mode": None}


def _hold_mode(verdict) -> str | None:
    if verdict in ("self_consume", "self_consume_switch_cap"):
        return "self_consume"
    if verdict in ("pays", "floor", "no_check", "hold_kept_switch_cap"):
        return "hold"
    return None


# Record-only Hold check flips (HOLD_CHECK_ACTS False): the times a flip would
# have been sent, kept apart from _PERIOD0_SWITCHES so they never use up the
# live direction backstop (Mark Purcell's review, 5 Dec 2026).
_PERIOD0_HOLD_SHADOW_SWITCHES: list[float] = []

# nimbus #1654 step 1 (Mark Purcell's review, 6 Dec 2026): how many solves
# gave each Hold check verdict, per local day of the plan, so the record-only
# week can be judged on numbers rather than by reading attributes by hand.
# Kept in memory for the last PERIOD0_HOLD_DAILY_DAYS days, so a restart
# starts it again. Shown in the diagnostics download (hold_check_daily_counts).
PERIOD0_HOLD_DAILY_DAYS = 8
_PERIOD0_HOLD_DAILY: dict[str, dict[str, int]] = {}


def _tally_hold_check(day: str, plan) -> None:
    counts = _PERIOD0_HOLD_DAILY.setdefault(day, {})
    verdict = str(getattr(plan, "period0_hold_check", "not_holding"))
    counts[verdict] = counts.get(verdict, 0) + 1
    if getattr(plan, "period0_hold_check_would_cap", None):
        counts["would_cap"] = counts.get("would_cap", 0) + 1
    counts["solves"] = counts.get("solves", 0) + 1
    for old in sorted(_PERIOD0_HOLD_DAILY)[:-PERIOD0_HOLD_DAILY_DAYS]:
        del _PERIOD0_HOLD_DAILY[old]


def hold_check_daily_counts() -> dict[str, dict[str, int]]:
    """The Hold check's verdict counts per local day (see _tally_hold_check)."""
    return {day: dict(c) for day, c in sorted(_PERIOD0_HOLD_DAILY.items())}


def period0_hold_check(
    plan,
    resolve_pinned,
    *,
    initial_soc_kwh,
    floor_kwh,
    discharge_efficiency,
    max_discharge_kw,
    now_s=None,
    acts=None,
    day=None,
    min_saving_per_kwh=0.0,
):
    """`plan` with `period0_hold_check` set (see HOLD_CHECK_TOLERANCE). Never
    raises: on any failure the plan's Hold stands ("no_check").

    A flip between Hold and Self-Consume is a mode change at the inverter, so
    when the check acts (`acts`, default solver_shared.HOLD_CHECK_ACTS) it
    counts as a switch (Mark Purcell's review, 5 Dec 2026): with the live
    solve's clock (`now_s`), each flip goes into the same
    PERIOD0_SWITCHES_PER_HOUR backstop as a direction switch, and a flip the
    backstop refuses keeps the mode last published ("hold_kept_switch_cap"
    keeps the Hold, "self_consume_switch_cap" keeps Self-Consume). If a solve
    makes both a direction switch and a Hold flip, they are two entries with
    the same `now_s`: two mode changes at the inverter.

    While the check is record-only (`acts` False) its flips never reach the
    inverter, so they are not counted against the live backstop and the cap
    is not applied: the uncapped verdict is published, and
    `period0_hold_check_would_cap` is set True on a flip that acting would
    have had refused (live switches plus the record-only flips in the last
    hour at the cap). A plan the direction backstop kept
    ("kept_switch_cap") is never turned into Self-Consume
    ("hold_kept_switch_cap"). Without `now_s` (a test, a diagnostic) nothing
    is counted and there is no backstop.

    `min_saving_per_kwh` is the owner's Hold Minimum Saving
    (`solver_hold_min_saving`, nimbus-issues #29): above 0, a Hold stands
    only when it saves at least this per kWh the battery would have
    covered over the dwell, and the check acts (solver_shared.
    hold_check_acts). 0 keeps the record-only check as it was."""
    if acts is None:
        acts = solver_shared.hold_check_acts(min_saving_per_kwh)
    out = _period0_hold_check(
        plan,
        resolve_pinned,
        initial_soc_kwh=initial_soc_kwh,
        floor_kwh=floor_kwh,
        discharge_efficiency=discharge_efficiency,
        max_discharge_kw=max_discharge_kw,
        min_saving_per_kwh=min_saving_per_kwh,
    )
    if (
        out.period0_hold_check == "self_consume"
        and getattr(out, "period0_hysteresis", None) == "kept_switch_cap"
    ):
        out = dataclasses.replace(out, period0_hold_check="hold_kept_switch_cap")
    if now_s is None:
        return out
    new, last = _hold_mode(out.period0_hold_check), _PERIOD0_HOLD_LAST["mode"]
    if new is not None and last is not None and new != last:
        if acts:
            if _switches_in_last_hour(now_s) >= PERIOD0_SWITCHES_PER_HOUR:
                out = dataclasses.replace(
                    out,
                    period0_hold_check=(
                        "hold_kept_switch_cap"
                        if last == "hold"
                        else "self_consume_switch_cap"
                    ),
                )
                new = last
            else:
                _PERIOD0_SWITCHES.append(now_s)
        else:
            _PERIOD0_HOLD_SHADOW_SWITCHES[:] = [
                t for t in _PERIOD0_HOLD_SHADOW_SWITCHES if now_s - t < 3600.0
            ]
            in_hour = _switches_in_last_hour(now_s) + len(_PERIOD0_HOLD_SHADOW_SWITCHES)
            if in_hour >= PERIOD0_SWITCHES_PER_HOUR:
                out = dataclasses.replace(out, period0_hold_check_would_cap=True)
                new = last  # acting would have kept the last mode
            else:
                _PERIOD0_HOLD_SHADOW_SWITCHES.append(now_s)
    _PERIOD0_HOLD_LAST["mode"] = new
    if day is not None:
        _tally_hold_check(day, out)
    return out


def _period0_hold_check(
    plan,
    resolve_pinned,
    *,
    initial_soc_kwh,
    floor_kwh,
    discharge_efficiency,
    max_discharge_kw,
    min_saving_per_kwh=0.0,
):
    try:
        net = _period0_net_kw(plan)
        importing = float(plan.grid_import_kw[0]) - float(plan.grid_export_kw[0])
    except (AttributeError, IndexError, TypeError, ValueError):
        return plan
    if net is None or _deadband_class(net) != 0 or importing <= DISPATCH_DEADBAND_KW:
        return dataclasses.replace(plan, period0_hold_check="not_holding")
    dwell = _dwell_periods(plan)
    try:
        hours = sum(float(h) for h in list(plan.periods.hours)[:dwell])
    except (AttributeError, TypeError, ValueError):
        hours = PERIOD0_DWELL_CAP_H
    cover_kw = min(importing, float(max_discharge_kw))
    # the hard floor: covering the import would take the battery to its Min
    # SoC or reserve within the dwell
    lookahead = max(
        hours, PERIOD0_DWELL_CAP_H
    )  # a near floor counts, however short the dwell
    if initial_soc_kwh - cover_kw * lookahead / discharge_efficiency <= floor_kwh:
        return dataclasses.replace(plan, period0_hold_check="floor")
    try:
        covered = (
            resolve_pinned(cover_kw, dwell)
            if dwell > 1 and _takes_periods(resolve_pinned)
            else resolve_pinned(cover_kw)
        )
    except Exception:  # noqa: BLE001 - a check must not fail a solve
        solver_shared._LOGGER.debug(
            "Nimbus #1654 hold check: re-solve raised", exc_info=True
        )
        return dataclasses.replace(plan, period0_hold_check="no_check")
    if (
        getattr(covered, "status", None) != "optimal"
        or covered.total_cost is None
        or plan.total_cost is None
    ):
        return dataclasses.replace(plan, period0_hold_check="no_check")
    delta = float(covered.total_cost) - float(plan.total_cost)
    # nimbus-issues #29: with the owner's Hold Minimum Saving set, the Hold
    # must save at least that per kWh the battery would have covered over
    # the dwell; a smaller saving, or a tie, self-consumes.
    min_saving = max(0.0, float(min_saving_per_kwh or 0.0))
    if min_saving > 0.0:
        verdict = "self_consume" if delta < min_saving * cover_kw * hours else "pays"
    else:
        verdict = "self_consume" if delta < -HOLD_CHECK_TOLERANCE else "pays"
    return dataclasses.replace(
        plan, period0_hold_check=verdict, period0_hold_check_delta=round(delta, 4)
    )


def _takes_periods(resolve_pinned) -> bool:
    """True when `resolve_pinned` takes the dwell as a second argument (the
    live solve's does); one that takes only the kW pins period 0 alone."""
    try:
        params = list(inspect.signature(resolve_pinned).parameters.values())
    except (TypeError, ValueError):
        return False
    return len(params) >= 2 or any(p.kind is p.VAR_POSITIONAL for p in params)


def _switches_in_last_hour(now_s: float) -> int:
    _PERIOD0_SWITCHES[:] = [t for t in _PERIOD0_SWITCHES if now_s - t < 3600.0]
    return len(_PERIOD0_SWITCHES)


def _note_switch(out, now_s: float):
    if out.period0_hysteresis in ("switched", "export_floor", "grid_charge", "blocked"):
        _PERIOD0_SWITCHES.append(now_s)
    return out


def period0_direction_hysteresis(
    plan,
    previous_plan,
    resolve_pinned,
    margin,
    *,
    pin_blocked=None,
    export_floor=0.0,
    now_s=None,
    home=None,
):
    """#1654 option A with step 2 (see _dwell_periods and the cap above);
    the rules below are unchanged. `now_s` is the live solve's monotonic
    clock: given, every switch published is counted and the
    PERIOD0_SWITCHES_PER_HOUR backstop applies; not given (a test, a
    diagnostic), nothing is counted and there is no backstop. `home` is the
    home battery's config, for the modes (`_plan_mode`)."""
    out = _period0_direction_hysteresis(
        plan,
        previous_plan,
        resolve_pinned,
        margin,
        pin_blocked=pin_blocked,
        export_floor=export_floor,
        now_s=now_s,
        home=home,
    )
    return out if now_s is None else _note_switch(out, now_s)


def _period0_direction_hysteresis(
    plan,
    previous_plan,
    resolve_pinned,
    margin,
    *,
    pin_blocked=None,
    export_floor=0.0,
    now_s=None,
    home=None,
):
    """nimbus issue #1654, option A: keep the previous mode when a switch
    is worth less than `margin` ($ over the horizon).

    The previous mode is the one the previous plan meant for the new period
    0's start (the proximal anchor's own alignment): self-consume, hold,
    import or export (`_plan_mode`). The same mode is no
    switch, published as `same_mode`. When the new plan's mode differs, the
    problem is re-solved with batteries[0] pinned at that previous kW
    (`resolve_pinned`, the #1417 instrument's re-solve), and the pinned plan
    is kept when it costs at most `margin` more. 18 Oct 05:25-06:56: every
    flip at the reserve floor was under 1c, and the inverter got 26 mode
    commands. Returns the plan to publish, with `period0_hysteresis` set.
    Never raises: on any failure the free plan stands.

    `pin_blocked(pin_net_kw)` (#773, 19 Oct devhub dump), when given, lists
    the period-0 constraints the pin provably violates
    (`pin_blockers.period0_pin_blockers`, arithmetic, no solve). A non-empty
    list means the previous direction is not available at all, so the plan
    is published as `blocked` without the pinned re-solve. Before this the
    re-solve ran anyway, came back infeasible, and was logged and dumped as
    a #773 solver failure: a charge pin from the previous plan landing on a
    period where a fixed export commitment forbids charging.

    `export_floor` (household, 20 Oct 2026; GridConfig.export_floor_price):
    the pinned plan is not kept when it exports more in period 0 than the
    free plan does while period 0's export price is below the floor. The
    floor's penalty alone cannot carry that over the margin when period 0 is
    short: on 20 Oct period 0 was one minute, so holding the battery idle
    while 6.5 kW of solar was exported cost under a cent, and the margin
    kept it idle solve after solve. Published as `export_floor`.

    Nor is a pinned CHARGE kept when it imports more in period 0 than the
    free plan (nimbus #2066, reference household 26 Oct 2026). At 07:23
    solar fell from 1.15 kW to 0.06 kW under cloud; the previous plan's
    0.2 kW solar charge, kept for $0.0002, became a 0.17 kW charge from the
    grid at 15.1 c while the forecast sun two hours ahead cost 6.5 c. A
    pin exists to stop the inverter chattering, not to buy energy the free
    plan would not buy. Published as `grid_charge`, unless the charge cut
    to what the period-0 surplus carries is still a charge within the
    margin: that is kept, as `kept_from_surplus`.
    """
    if margin <= 0:
        return dataclasses.replace(plan, period0_hysteresis="off")
    if previous_plan is None or getattr(plan, "status", None) != "optimal":
        return dataclasses.replace(plan, period0_hysteresis="no_previous")
    _idx, prev_kw = _anchor_target_kw(plan, previous_plan)
    new_kw = _period0_net_kw(plan)
    if prev_kw is None or new_kw is None:
        return dataclasses.replace(plan, period0_hysteresis="no_previous")
    # Modes, not kW (Mark Purcell, 6 Dec 2026): a self-consumption plan
    # followed by another is no switch at all, whichever way solar moved the
    # battery's sign, and nothing is pinned.
    # The previous plan's period is the one running now, so the battery's
    # state for it is this solve's own starting SoC.
    prev_mode = _plan_mode(
        previous_plan,
        _idx,
        home,
        soc_start_kwh=None if home is None else float(home.initial_soc_kwh),
    )
    new_mode = _plan_mode(plan, 0, home)
    if prev_mode is not None and prev_mode == new_mode:
        return dataclasses.replace(plan, period0_hysteresis="same_mode")
    if prev_mode is None and _deadband_class(prev_kw) == _deadband_class(new_kw):
        return dataclasses.replace(plan, period0_hysteresis="same_mode")
    if pin_blocked is not None:
        try:
            blockers = pin_blocked(prev_kw)
        except Exception:  # noqa: BLE001 - a stability aid must not fail a solve
            solver_shared._LOGGER.debug(
                "Nimbus #1654 period0 hysteresis: blocker check raised", exc_info=True
            )
            blockers = []
        if blockers:
            solver_shared._LOGGER.debug(
                "Nimbus #1654 period0 hysteresis: previous %.3f kW blocked by %s",
                prev_kw,
                "; ".join(blockers),
            )
            return dataclasses.replace(plan, period0_hysteresis="blocked")
    # step 2: keep the previous direction over as long as the new one would
    # last (one period when period 0 alone covers PERIOD0_DWELL_CAP_H)
    dwell = _dwell_periods(plan, home)
    try:
        pinned = (
            resolve_pinned(prev_kw, dwell)
            if dwell > 1 and _takes_periods(resolve_pinned)
            else resolve_pinned(prev_kw)
        )
    except Exception:  # noqa: BLE001 - a stability aid must not fail a solve
        solver_shared._LOGGER.debug(
            "Nimbus #1654 period0 hysteresis: pinned re-solve raised", exc_info=True
        )
        return dataclasses.replace(plan, period0_hysteresis="switched")
    if (
        getattr(pinned, "status", None) != "optimal"
        or pinned.total_cost is None
        or plan.total_cost is None
    ):
        return dataclasses.replace(plan, period0_hysteresis="switched")
    delta = float(pinned.total_cost) - float(plan.total_cost)
    if _sells_below_floor_instead(plan, pinned, export_floor):
        return dataclasses.replace(
            plan,
            period0_hysteresis="export_floor",
            period0_hysteresis_delta=round(delta, 4),
        )
    if _charges_from_grid_instead(plan, pinned):
        kept = _surplus_charge_pin(plan, pinned, prev_kw, resolve_pinned, margin)
        if kept is not None:
            return kept
        return dataclasses.replace(
            plan,
            period0_hysteresis="grid_charge",
            period0_hysteresis_delta=round(delta, 4),
        )
    if delta <= margin:
        return dataclasses.replace(
            pinned, period0_hysteresis="kept", period0_hysteresis_delta=round(delta, 4)
        )
    if now_s is not None and _switches_in_last_hour(now_s) >= PERIOD0_SWITCHES_PER_HOUR:
        # the backstop: enough mode changes this hour; keep what is running
        return dataclasses.replace(
            pinned,
            period0_hysteresis="kept_switch_cap",
            period0_hysteresis_delta=round(delta, 4),
        )
    return dataclasses.replace(
        plan, period0_hysteresis="switched", period0_hysteresis_delta=round(delta, 4)
    )


# A participant (an EV) is "charging" or "discharging" in period 0 beyond this
# many kW, else idle.
_PARTICIPANT_STATE_KW = 0.05


def _participant_state(kw: float | None) -> str | None:
    if kw is None:
        return None
    if kw < -_PARTICIPANT_STATE_KW:
        return "charging"
    if kw > _PARTICIPANT_STATE_KW:
        return "discharging"
    return "idle"


def _battery_net_kw(plan, name: str, idx: int) -> float | None:
    """One battery's net kW (+ discharge, - charge) in period `idx`."""
    for b in getattr(plan, "batteries", None) or []:
        if getattr(b, "name", None) == name:
            try:
                return float(b.discharge_kw[idx]) - float(b.charge_kw[idx])
            except (AttributeError, IndexError, TypeError, ValueError):
                return None
    return None


def _cover_periods(plan, cap_h: float) -> int:
    """Periods from period 0 that cover `cap_h` hours. At least 1."""
    try:
        hours = [float(h) for h in plan.periods.hours]
    except (AttributeError, TypeError, ValueError):
        return 1
    k, spent = 0, 0.0
    for h in hours:
        if spent >= cap_h - 1e-9:
            break
        k += 1
        spent += h
    return max(k, 1)


_HOME_PERIOD0_FIELDS = (
    "period0_hysteresis",
    "period0_hysteresis_delta",
    "period0_hold_check",
    "period0_hold_check_delta",
    "period0_hold_check_would_cap",
)


def _anchor_plan(previous_plan, all_batteries):
    """`previous_plan` as the solve is tied to it (the proximal anchor): with
    the home battery's own previous plan, and without the participants'.

    Every battery's previous plan is stored (13 Dec 2026) so the keep rules
    know what each was doing. Before, the store held their sum under the home
    battery's name, so the home battery was tied to home + car (16 kW for a
    5 kW battery) and a car to nothing. The home battery is now tied to its
    own plan. A participant is still tied to nothing, on what was measured
    with it tied to its own (one car on spare solar, re-solved each minute
    for 2 hours): plugged in after half an hour, the car was held at its
    previous zero and took 1.1 kWh where it takes 3.2 untied; each change of
    the solar forecast went to the grid, not the car (2.8 to 3.8 kWh exported
    against 0.7 to 3.1); and with two cars the home battery's mode changed 10
    times against none. A participant's continuity is its keep rule
    (`period0_participant_hysteresis`).
    """
    batteries = list(getattr(previous_plan, "batteries", None) or [])
    if len(batteries) <= 1 or not all_batteries:
        return previous_plan
    home = all_batteries[0].name
    return dataclasses.replace(
        previous_plan, batteries=[b for b in batteries if b.name == home]
    )


def _home_pin_resolver(build, all_batteries):
    """The re-solve the home battery's keep rule (#1654) asks for:
    `build(batteries)` with the home battery pinned at `pin_kw` for
    `pin_periods`.

    Beside a participant the home battery charges first and fills while the
    sun is still up (network.HOME_FIRST_EARLINESS_FACTOR). Holding its last
    charge rate for the dwell can then be more than it has room for: that
    attempt cannot solve, the rule lets the switch through, and it is no
    solver fault (no #773 error, model dump or five-minute cooldown, in
    which the live plan has no tie-breaks). With no participant there for
    this solve the attempt runs exactly as it did."""

    def _pin_home(pin_kw, pin_periods=1):
        pinned = [
            dataclasses.replace(
                all_batteries[0],
                period0_pin_net_kw=pin_kw,
                period0_pin_periods=pin_periods,
            ),
            *all_batteries[1:],
        ]
        if not any(b.available for b in all_batteries[1:]):
            return build(pinned)
        with lp._quiet_diagnostics():
            return build(pinned)

    return _pin_home


def _keep_rule_batteries(
    all_batteries, name, pin_kw, pin_periods=1, *, home_kept_kw=None
):
    """The batteries for the cars' keep-rule re-solve: `name` pinned at
    `pin_kw` for `pin_periods`, every other battery as it is; except that a
    home battery its own rule has just kept (`home_kept_kw`, its period-0
    kW in that kept plan) stays held there for period 0, unless it carries
    a pin already.

    Otherwise the home battery is left free (14 Dec 2026). #2794 held it for period 0
    at the fleet's sum (16 kW for a 5 kW battery beside a car at 11 kW: the
    re-solve never solved), then this held it at what the free plan chose
    for it. Held, it could not take up what the kept participant no longer
    needed to cover: measured, a kept car bought from the grid for a period
    and the home battery's mode changed 13 times in 2 hours beside two
    cars, against none with it free.
    """
    batteries = []
    for i, b in enumerate(all_batteries):
        if b.name == name:
            b = dataclasses.replace(
                b, period0_pin_net_kw=pin_kw, period0_pin_periods=pin_periods
            )
        elif i == 0 and home_kept_kw is not None and b.period0_pin_net_kw is None:
            b = dataclasses.replace(b, period0_pin_net_kw=home_kept_kw)
        batteries.append(b)
    return batteries


# How long a participant's stop can be put off in a row (14 Dec 2026). Each
# keep costs under the margin, but nothing bounded how many: a stop could be
# put off at every solve for hours. After this long kept without a break, the
# stop goes through; the participant can be kept again once it has stopped
# or the plan has wanted it charging on its own.
PARTICIPANT_KEEP_CAP_S = 1800.0
# participant name -> the monotonic second its present run of keeps began
_PARTICIPANT_KEPT_SINCE: dict[str, float] = {}


def period0_participant_hysteresis(
    plan, previous_plan, participants, resolve_pinned, margin, *, now_s=None
):
    """A participant's period-0 keep rule (a tester's EV, 12 Dec 2026).

    The plan switched a car between charging at 11 kW and idle every couple of
    minutes, because charging it now and selling now were worth almost the same.
    Each switch starts or stops the charger. For each participant that the
    previous plan had CHARGING now and the new plan would stop, the problem
    is re-solved with that participant pinned at its previous kW for up to
    PERIOD0_DWELL_CAP_H (`resolve_pinned(name, kw, periods)`), and the
    pinned plan is kept when it costs at most `margin` more. Only a stop of
    charging is put off: a start, a reversal, and the end of a discharge
    follow the new plan at once. `now_s` is the live solve's monotonic
    clock: given, a stop is put off for at most PARTICIPANT_KEEP_CAP_S in a
    row (verdict `cap`); not given (a test), there is no such limit. What
    the participant was doing is the previous plan's period that was
    dispatched (`network._anchor_source`), read from its own stored plan
    (`solver_writer.load_previous_plan`). A pin that cannot hold (the car
    unplugged or full, a commitment) does not solve or does not hold it, and
    the new plan stands. Never raises. Returns the plan to publish, with
    `participant_hysteresis` set.
    """
    if (
        margin <= 0
        or previous_plan is None
        or getattr(plan, "status", None) != "optimal"
    ):
        return plan
    try:
        mapping = network._align_previous_periods(plan.periods, previous_plan)
    except Exception:  # noqa: BLE001 - a stability aid must not fail a solve
        solver_shared._LOGGER.debug(
            "Nimbus participant hysteresis: alignment unavailable", exc_info=True
        )
        return plan
    idx = mapping.get(0)
    if idx is None:
        return plan
    # What the charger is doing now is the period DISPATCHED one solve ago,
    # as for the proximal anchor (#1576), not a later period of that plan.
    idx = network._anchor_source(0, idx)
    verdicts: dict = {}
    for b in participants:
        name = getattr(b, "name", None)
        if name is None or getattr(b, "period0_pin_net_kw", None) is not None:
            continue
        prev_kw = _battery_net_kw(previous_plan, name, idx)
        new_kw = _battery_net_kw(plan, name, 0)
        if prev_kw is None or new_kw is None:
            continue
        prev_state, new_state = _participant_state(prev_kw), _participant_state(new_kw)
        if prev_state == new_state:
            # charging by the plan's own choice, or stopped: no run of keeps
            _PARTICIPANT_KEPT_SINCE.pop(name, None)
            continue
        # Only a stop is put off (13 Dec 2026, measured once the rule could
        # act). A start never waits: each quarter hour of holding a car idle
        # under spare solar costs under the margin, every solve, so a car
        # plugged in would not start. Nor does a reversal: a battery kept
        # discharging at 0.09 kW was not charged for 11 hours.
        # Nor is the end of a DISCHARGE put off (14 Dec 2026): a second
        # battery was kept discharging for hours, a stop put off at every
        # solve, carrying the house in the home battery's place (2.29 kWh
        # out of it overnight against 0.80).
        if new_state != "idle" or prev_state != "charging":
            _PARTICIPANT_KEPT_SINCE.pop(name, None)
            continue
        if (
            now_s is not None
            and name in _PARTICIPANT_KEPT_SINCE
            and now_s - _PARTICIPANT_KEPT_SINCE[name] >= PARTICIPANT_KEEP_CAP_S
        ):
            _PARTICIPANT_KEPT_SINCE.pop(name, None)
            verdicts[name] = "cap"
            continue
        try:
            # A pin that cannot hold (a car that is full, a lower charger
            # limit) makes this re-solve infeasible, and that is handled just
            # below. Quiet, so it is not reported as a solver failure (#773)
            # and does not start the solver's 5-minute cooldown, which takes
            # the tie-break away from the live plan.
            with lp._quiet_diagnostics():
                pinned = resolve_pinned(
                    name, prev_kw, _cover_periods(plan, PERIOD0_DWELL_CAP_H)
                )
        except Exception:  # noqa: BLE001 - a stability aid must not fail a solve
            solver_shared._LOGGER.debug(
                "Nimbus participant hysteresis: pinned re-solve raised", exc_info=True
            )
            pinned = None
        if (
            pinned is None
            or getattr(pinned, "status", None) != "optimal"
            or pinned.total_cost is None
            or plan.total_cost is None
            # The pin must have held: the solve leaves one out where period 0
            # is already decided (the car unplugged), and a plan that does
            # not keep the participant is not "kept".
            or _participant_state(_battery_net_kw(pinned, name, 0))
            != _participant_state(prev_kw)
        ):
            verdicts[name] = "failed"
            continue
        delta = float(pinned.total_cost) - float(plan.total_cost)
        if delta <= margin:
            verdicts[name] = "kept"
            if now_s is not None:
                _PARTICIPANT_KEPT_SINCE.setdefault(name, now_s)
            # the home battery's own period-0 verdicts stay as they were
            plan = dataclasses.replace(
                pinned, **{f: getattr(plan, f) for f in _HOME_PERIOD0_FIELDS}
            )
        else:
            verdicts[name] = "switched"
        if verdicts[name] != "kept":
            _PARTICIPANT_KEPT_SINCE.pop(name, None)
    if not verdicts:
        return plan
    return dataclasses.replace(plan, participant_hysteresis=verdicts)


def period0_crossing_delta(
    plan,
    previous_plan,
    resolve_pinned,
    *,
    inputs: dict | None = None,
    explain_infeasible=None,
    pin_participant: str | None = None,
) -> dict | None:
    """Measure one crossing -- see the comment block above.

    `resolve_pinned(pin_net_kw)` must re-solve the SAME problem with
    batteries[0] pinned at period 0 and return that plan. `inputs` (this
    solve's period-0 prices, solar and load) is logged so consecutive lines
    show whether the forecast moved between two crossing solves.
    `explain_infeasible(pin_net_kw)` (#1577), called ONLY when the pinned
    re-solve comes back `infeasible`, returns the list of period-0 constraints
    the pin violates; it is never consulted on a feasible pin.
    `pin_participant` is the solver name of the battery the pin (and so the
    explanation) applies to -- batteries[0], the only one pinned. Returns the logged
    record, or None when there is nothing to measure (instrument off, no
    previous plan, a failed solve, or no crossing). Never raises: a
    diagnostic must not be able to take a solve down.
    """
    if not PERIOD0_PIN_LOGGER.isEnabledFor(logging.DEBUG):
        return None
    if previous_plan is None or getattr(plan, "status", None) != "optimal":
        return None
    new_kw = _period0_net_kw(plan)
    prev_kw = _period0_net_kw(previous_plan)
    if new_kw is None or prev_kw is None:
        return None
    if _deadband_class(new_kw) == _deadband_class(prev_kw):
        return None
    try:
        pinned = resolve_pinned(prev_kw)
    except Exception:  # noqa: BLE001 - diagnostic only, never fatal
        solver_shared._LOGGER.debug(
            "Nimbus #1417 period0 pin: diagnostic re-solve raised", exc_info=True
        )
        return None
    anchor_idx, anchor_kw = _anchor_target_kw(plan, previous_plan)
    record = {
        "new_period0_kw": round(new_kw, 3),
        "prev_period0_kw": round(prev_kw, 3),
        # What the proximal anchor ties new[0] to (see _anchor_target_kw):
        # None index = the anchor is not bearing on period 0 at all.
        "anchor_prev_index": anchor_idx,
        "anchor_target_kw": None if anchor_kw is None else round(anchor_kw, 3),
        "pinned_status": getattr(pinned, "status", None),
        "free_objective": plan.total_cost,
        "pinned_objective": getattr(pinned, "total_cost", None),
        "delta_objective": None,
        # nimbus issue #1577: which constraint(s) an infeasible pin hit.
        # None on every non-infeasible pin -- the explainer is not called.
        "pinned_blockers": None,
        # Which battery the pin and its explanation cover: batteries[0] only,
        # by solver name, so a blocker never reads as every battery's.
        "pinned_participant": pin_participant,
        "inputs": {
            k: (None if v is None else round(float(v), 4))
            for k, v in (inputs or {}).items()
        },
    }
    if record["pinned_status"] == "optimal" and None not in (
        record["free_objective"],
        record["pinned_objective"],
    ):
        record["delta_objective"] = round(
            float(record["pinned_objective"]) - float(record["free_objective"]), 4
        )
    if record["pinned_status"] == "infeasible" and explain_infeasible is not None:
        try:
            record["pinned_blockers"] = list(explain_infeasible(prev_kw)) or [
                pin_blockers.UNEXPLAINED
            ]
        except Exception:  # noqa: BLE001 - diagnostic only, never fatal
            solver_shared._LOGGER.debug(
                "Nimbus #1577 period0 pin: blocker explanation raised", exc_info=True
            )
    PERIOD0_PIN_LOGGER.debug(
        "Nimbus #1417 period0 crossing: new=%+.3f kW prev=%+.3f kW "
        "anchor=prev[%s]=%s kW delta_objective=%s (pinned status=%s) inputs=%s%s",
        new_kw,
        prev_kw,
        record["anchor_prev_index"],
        record["anchor_target_kw"],
        record["delta_objective"],
        record["pinned_status"],
        record["inputs"],
        ""
        if record["pinned_blockers"] is None
        else f" blocked_by({record['pinned_participant']})="
        + "; ".join(record["pinned_blockers"]),
    )
    return record


def reserve_window_indices(
    grid_times: list[datetime], start_hour: float, end_hour: float
) -> frozenset[int] | None:
    """nimbus #1654: the periods whose local start time falls in the daily
    reserve window [start_hour, end_hour). Equal hours = None (all day, the
    original reserve); start > end wraps midnight."""
    if start_hour == end_hour:
        return None
    out = set()
    for i, t in enumerate(grid_times):
        local = _local(t)
        h = local.hour + local.minute / 60.0
        inside = (
            start_hour <= h < end_hour
            if start_hour < end_hour
            else (h >= start_hour or h < end_hour)
        )
        if inside:
            out.add(i)
    return frozenset(out)


@dataclass(frozen=True)
class PlanAssembly:
    """What `assemble_and_solve_plan()` produces that the rest of `main()` still
    needs. Measured, not guessed: these are exactly the names the span binds and
    the code after it reads -- see this module's own docstring for why spec 004's
    `-> network.Plan` was seven outputs short.

    `solve_started` is a `time.monotonic()` stamp taken at the same point in the
    sequence as before, so the solve duration `publish_plan()` derives from it
    still covers the cfg reads and `build_controllable_loads()` exactly as it did
    inline.
    """

    plan: network.Plan
    grid: elements.GridConfig
    all_batteries: list[elements.BatteryConfig]
    fleet_capacity_kwh: float
    solve_started: float
    risk_aversion: float
    import_price_risk_aversion: float
    export_price_risk_aversion: float
    # nimbus issue #489: the switch is on but this interval already ranged, so
    # `plan.grid_signals` is None by design this cycle. The flex publishers use
    # it to hold their last payload instead of letting the sensors go stale --
    # which is exactly what they should NOT do when the switch is off.
    flex_ranging_deferred: bool = False
    # nimbus #1797: the scenario SoC paths of the solve behind `stochastic`,
    # published as `stochastic_paths`; None when there are none.
    stochastic_paths: dict | None = None
    # nimbus #1797: run_stochastic_dispatch()'s summary, published as the
    # `stochastic` attribute; None when it has not run.
    stochastic: dict | None = None


#: Caps already warned about, so one over-limit block logs once, not every solve.
_FIXED_EXPORT_CAPS_WARNED: set[tuple[float, float]] = set()


def cap_fixed_export_at_limit(
    fixed_export_kw: list[float] | None, export_limit_kw: float | list[float]
) -> list[float] | None:
    """A P2P block's rate above that period's export limit, capped at the limit.

    A tester (29 Nov 2026) set a 21 kW block against a 20 kW export limit;
    `GridConfig` rejects a fixed export above the limit, so every solve failed
    and every Nimbus sensor went unavailable. The plan cannot export more than
    the limit anyway, so the block is held at the limit and the household is
    told once in the log. NaN (no block in that period) is left alone.
    """
    if fixed_export_kw is None:
        return None
    n = len(fixed_export_kw)
    limits = (
        [float(x) for x in export_limit_kw]
        if isinstance(export_limit_kw, (list, tuple, np.ndarray))
        else [float(export_limit_kw)] * n
    )
    out = []
    for value, limit in zip(fixed_export_kw, limits, strict=False):
        v = float(value)
        if not np.isnan(v) and v > limit:
            key = (round(v, 3), round(limit, 3))
            if key not in _FIXED_EXPORT_CAPS_WARNED:
                _FIXED_EXPORT_CAPS_WARNED.add(key)
                solver_shared._LOGGER.warning(
                    "Nimbus Solver: a P2P block of %.2f kW is above the export limit "
                    "of %.2f kW; planning it at %.2f kW. Lower the block's rate to "
                    "the limit or below to clear this.",
                    v,
                    limit,
                    limit,
                )
            v = limit
        out.append(v)
    out.extend(float(x) for x in fixed_export_kw[len(out) :])
    return out


def spike_export_ceiling(
    cfg: dict,
    fixed_export_kw: list[float] | None,
    import_price: list[float],
    export_limit_kw: list[float],
) -> list[float] | None:
    """Per-period ceiling on a P2P block's export where a price spike is
    forecast (household, 11 Oct 2026), or None.

    A P2P block pins export to its rate exactly. With a QLD spike in the
    forecast for 12 Oct 17:30-20:30 (~$21/kWh sell), the plan could not
    sell more than 11.5 kW in those hours, so it sold its spare 15 kWh at
    16:30 for 47c instead. The live spike override (#694) already turns the
    pin into a floor, but only for period 0 and only on the live price.

    Here the same applies to every block period whose FORECAST import price
    is at or above the household's spike threshold, while the override is
    armed: the block rate stays a floor (P2P is still delivered) and export
    may rise to that period's export limit. Every other period keeps its
    exact pin (NaN here). Unarmed, no threshold, or no block: None, so the
    plan is byte-identical to before.
    """
    if fixed_export_kw is None or not cfg.get("solver_price_spike_override_armed"):
        return None
    threshold = _cfg_num(cfg, "solver_price_spike_threshold", 0.0)
    if threshold <= 0:
        return None
    ceiling = [float("nan")] * len(fixed_export_kw)
    widened = False
    for t, pinned in enumerate(fixed_export_kw):
        if pinned is None or np.isnan(pinned) or pinned <= 0:
            continue
        if t < len(import_price) and import_price[t] >= threshold:
            limit = float(export_limit_kw[t])
            if limit > pinned:
                ceiling[t] = limit
                widened = True
    return ceiling if widened else None


# The margin a spike night keeps above the expected matched P2P volume
# (household, 12 Oct 2026: "10% over matched... the rest is up for grabs").
SPIKE_NIGHT_P2P_MARGIN = 0.10


def spike_night_block_floor(
    cfg: dict,
    fixed_export_kw: list[float] | None,
    import_price: list[float],
    grid_times: list[datetime],
    matched_kwh: float,
) -> list[float] | None:
    """`fixed_export_kw` with each P2P block that has a forecast price spike
    lowered to the expected matched P2P volume plus SPIKE_NIGHT_P2P_MARGIN,
    while the spike override is armed (household, 12 Oct 2026).

    A block commits a rate for its whole window, but only the matched part
    earns the P2P bonus; the rest sells at spot. On 12 Oct the reference
    household's 11.5 kW block (80.5 kWh) had ~45.7 kWh matched, so 35 kWh
    sold at 0.47-1.05 $/kWh while a $13-21/kWh spike was capped by the
    battery running out. On a spike night the block delivers
    rate x min(1, (1 + margin) x matched / committed), where committed is
    every block's daily energy (`p2p_blocks_daily_energy_kwh`), so each
    block keeps its share. 12 Oct: 11.5 x 1.1 x 45.7 / 80.5 = 7.2 kW.
    The lowered rate is a floor in spike periods (`spike_export_ceiling`),
    so everything above it is free for the spike, re-planned every solve.

    Applied per block and per day, only on a day whose block periods hold
    a spike (forecast import price at or above the spike threshold). A
    block on another day keeps its rate. Unarmed, no threshold, no matched
    volume, or no spike in a block: the input unchanged.
    """
    if fixed_export_kw is None or not cfg.get("solver_price_spike_override_armed"):
        return fixed_export_kw
    threshold = _cfg_num(cfg, "solver_price_spike_threshold", 0.0)
    committed = solver_shared.p2p_blocks_daily_energy_kwh(cfg)
    if threshold <= 0 or matched_kwh <= 0 or committed <= 0:
        return fixed_export_kw
    share = min(1.0, (1.0 + SPIKE_NIGHT_P2P_MARGIN) * matched_kwh / committed)
    if share >= 1.0:
        return fixed_export_kw
    blocks = solver_shared._configured_p2p_blocks(cfg)

    def block_of(t: int) -> int | None:
        local = _local(grid_times[t])
        minute = local.hour * 60 + local.minute
        for b, (_rate, start, end) in enumerate(blocks):
            if start <= minute < end:
                return b
        return None

    out = list(fixed_export_kw)
    groups: dict[tuple[date, int], list[int]] = {}
    for t, pinned in enumerate(out):
        if pinned is None or np.isnan(pinned) or pinned <= 0 or t >= len(grid_times):
            continue
        b = block_of(t)
        if b is not None:
            groups.setdefault((_local(grid_times[t]).date(), b), []).append(t)
    for periods in groups.values():
        if any(t < len(import_price) and import_price[t] >= threshold for t in periods):
            for t in periods:
                out[t] = out[t] * share
    return out


def charge_taper_curve(
    cfg: dict,
    capacity_kwh: float,
    min_soc_kwh: float,
    max_soc_kwh: float,
    max_charge_kw: float,
) -> list[tuple[float, float]] | None:
    """The charge ceiling near full (household, 12 Oct 2026), as the
    `BatteryConfig.charge_power_curve` points the LP enforces.

    Flat at `max_charge_kw` up to the taper start (percent of capacity), then a
    straight line down to `power at full` percent of `max_charge_kw` at 100%,
    cut at `max_soc_kwh`. None (no taper) when the start is 100 or not inside
    the SoC range, or the line would not fall. Before this the plan charged at
    40 kW to 98.7% on the reference household, which measured ~24 kW at 92-96%
    and ~8 kW at 99%.
    """
    start_pct = _cfg_num(cfg, "solver_charge_taper_start_percent", 90.0)
    full_pct = _cfg_num(cfg, "solver_charge_power_at_full_percent", 10.0)
    if capacity_kwh <= 0 or max_charge_kw <= 0 or start_pct >= 100:
        return None
    start_kwh = capacity_kwh * max(start_pct, 0.0) / 100.0
    full_kw = max_charge_kw * min(max(full_pct, 0.0), 100.0) / 100.0
    if full_kw >= max_charge_kw or not (min_soc_kwh < start_kwh < max_soc_kwh):
        return None
    slope = (full_kw - max_charge_kw) / (capacity_kwh - start_kwh)
    at_max = max(max_charge_kw + slope * (max_soc_kwh - start_kwh), 0.0)
    return [
        (min_soc_kwh, max_charge_kw),
        (start_kwh, max_charge_kw),
        (max_soc_kwh, at_max),
    ]


def assemble_and_solve_plan(
    cfg: dict,
    *,
    now: datetime,
    grid_times: list[datetime],
    period_hours_arr: list[float],
    n_periods: int,
    soc_envelope: SocEnvelope,
    capacity_kwh: float,
    max_charge_kw: float,
    max_discharge_kw: float,
    charge_cost: float,
    discharge_cost_arr: NDArray[np.float64],
    salvage_value: float,
    spike_override_kw: float | None,
    import_price: list[float],
    export_price: list[float],
    import_limit_kw: list[float],
    export_limit_kw: list[float],
    export_bonus_price: list[float],
    p2p_recent_volume_kwh: float,
    import_price_upper: list[float] | None,
    export_price_lower: list[float] | None,
    solar_kw: list[float],
    solar_lower_kw: list[float],
    solar_upper_kw: list[float],
    load_kw: list[float],
    load_lower_kw: list[float],
    load_upper_kw: list[float],
    previous_plan: network.Plan | None,
    solar_p10_kw: list[float] | None = None,
    solar_p90_kw: list[float] | None = None,
) -> PlanAssembly:
    """Builds every `elements.*Config` from the resolved inputs and solves.

    Moved verbatim from `main()` (`solver_writer.py:12469`-`12712` at `b181403`). The
    body below is byte-for-byte that span apart from four deliberate edits, each
    applied with an exact-occurrence assertion by the build script:
    `previous_plan = load_previous_plan()` dropped (it is a parameter now), the
    two `_LOGGER` uses qualified as `solver_shared._LOGGER`, the four unpacked
    SoC scalars read off `soc_envelope` instead, and the `return` appended.
    """
    # nimbus issue #2651: the overnight need; premium 0 (the default) = off.
    need_target_kwh, need_premium = resolve_overnight_need(
        premium=_cfg_num(cfg, "solver_battery_need_premium", 0.0),
        contingency_percent=_cfg_num(
            cfg, "solver_battery_need_contingency_percent", 0.0
        ),
        load_kw=load_kw,
        solar_kw=solar_kw,
        period_hours=period_hours_arr,
        capacity_kwh=capacity_kwh,
        soc_envelope=soc_envelope,
        max_charge_kw=max_charge_kw,
        max_discharge_kw=max_discharge_kw,
    )
    battery = elements.BatteryConfig(
        name="home",  # nimbus issue #467: single real household battery, see battery_cfg's own comment above
        capacity_kwh=capacity_kwh,
        initial_soc_kwh=soc_envelope.initial_soc_kwh,
        min_soc_kwh=soc_envelope.min_soc_kwh,
        max_soc_kwh=soc_envelope.max_soc_kwh,
        max_charge_kw=max_charge_kw,
        max_discharge_kw=max_discharge_kw,
        # solver_efficiency_percent is a single ROUND-TRIP figure (see
        # hub_options.py's own field help text: "combined battery-
        # chemistry + inverter conversion losses"), but BatteryConfig
        # wants separate charge_efficiency/discharge_efficiency -- split
        # geometrically (charge_eff = discharge_eff = sqrt(round_trip)),
        # the standard, defensible simplification when only one combined
        # number is known. min(..., 0.999) is a real, defensive clamp --
        # the config-flow's own help text already warns against ever
        # entering 100%, but a stale/mistaken 100% entry would otherwise
        # crash the solver's own structural degeneracy guard rather than
        # just quietly degrade to "solver treats this as effectively
        # lossless," so this floor is deliberately kept even though a
        # correctly-filled-in form should never actually need it.
        #
        # Named here (not just inlined) so the SAME value can be surfaced
        # on the pushed diagnostic entity below -- nimbus issue #168 (Mark
        # Purcell, 2026-08-25): "a user reading solver_efficiency_percent
        # = 95 would reasonably interpret it as one-way... and get the
        # arithmetic wrong" without this documented on the entity itself.
        charge_efficiency=soc_envelope.charge_discharge_efficiency,
        discharge_efficiency=soc_envelope.charge_discharge_efficiency,
        charge_cost=charge_cost,
        discharge_cost=discharge_cost_arr,
        salvage_value=salvage_value,  # required field, but overridden by terminal_value_breakpoints below when set
        terminal_value_breakpoints=terminal_value_breakpoints_for(
            salvage_value, soc_envelope.min_soc_kwh, soc_envelope.max_soc_kwh
        ),
        # The true final period; every real day boundary too while a P2P
        # block is configured -- see terminal_value_checkpoints().
        terminal_value_period_indices=(
            checkpoints := terminal_value_checkpoints(cfg, grid_times)
        ),
        # with P2P blocks, the opening credits only what that evening needs
        terminal_value_period_caps_kwh=block_need_caps_kwh(
            cfg,
            grid_times,
            checkpoints,
            period_hours_arr,
            load_kw,
            soc_envelope.charge_discharge_efficiency,
            load_upper_kw,
        ),
        # Real economic cycle-wear cost (Track B2, 2026-08-22). 0.0
        # (unconfigured, the default) is a genuine no-op -- see
        # BatteryConfig's own degradation_cost_per_kwh docstring.
        degradation_cost_per_kwh=_cfg_num(cfg, "solver_degradation_cost_per_kwh", 0.0),
        # nimbus issue #1654: the soft reserve; 0 / 0 = off.
        reserve_kwh=capacity_kwh
        * _cfg_num(cfg, "solver_battery_reserve_percent", 0.0)
        / 100.0,
        reserve_release_price=_cfg_num(
            cfg, "solver_battery_reserve_release_price", 0.0
        ),
        reserve_period_indices=reserve_window_indices(
            grid_times,
            _cfg_num(cfg, "solver_battery_reserve_start_hour", 0.0),
            _cfg_num(cfg, "solver_battery_reserve_end_hour", 0.0),
        ),
        need_target_kwh=need_target_kwh,
        need_premium=need_premium,
        # Household, 14 Oct 2026: "charge by"; 0 % = off.
        charge_by_kwh=capacity_kwh
        * _cfg_num(cfg, "solver_charge_by_percent", 0.0)
        / 100.0,
        # Household, 15 Oct 2026: the deadline and an hour before it.
        charge_by_period_indices=charge_by_target_indices(
            grid_times,
            period_hours_arr,
            _cfg_num(cfg, "solver_charge_by_hour", 16.0),
        ),
        spike_override_discharge_kw=spike_override_kw,
        charge_power_curve=charge_taper_curve(
            cfg,
            capacity_kwh,
            soc_envelope.min_soc_kwh,
            soc_envelope.max_soc_kwh,
            max_charge_kw,
        ),
    )
    fixed_export_kw = spike_night_block_floor(
        cfg,
        fetch_p2p_fixed_export_kw(cfg, grid_times),
        import_price,
        grid_times,
        p2p_recent_volume_kwh,
    )
    fixed_export_kw = cap_fixed_export_at_limit(fixed_export_kw, export_limit_kw)
    spike_ceiling = spike_export_ceiling(
        cfg, fixed_export_kw, import_price, export_limit_kw
    )
    grid = elements.GridConfig(
        import_price=np.array(import_price),
        export_price=np.array(export_price),
        import_limit_kw=import_limit_kw,
        export_limit_kw=export_limit_kw,
        export_bonus_price=np.array(export_bonus_price),
        export_bonus_volume_kwh=p2p_recent_volume_kwh,
        fixed_export_kw=np.array(fixed_export_kw)
        if fixed_export_kw is not None
        else None,
        fixed_export_max_kw=np.array(spike_ceiling)
        if spike_ceiling is not None
        else None,
        import_price_upper=np.array(import_price_upper)
        if import_price_upper is not None
        else None,
        export_price_lower=np.array(export_price_lower)
        if export_price_lower is not None
        else None,
        # Household, 20 Oct 2026: "Don't sell below" (see GridConfig).
        export_floor_price=max(
            0.0,
            _cfg_num(
                cfg,
                "solver_export_floor_price",
                0.0,  # const.DEFAULT_SOLVER_EXPORT_FLOOR_PRICE
            ),
        ),
        # nimbus #2228: cost on battery energy sold to the grid.
        battery_sell_margin=max(
            0.0,
            _cfg_num(
                cfg,
                "solver_battery_sell_margin",
                0.0,  # const.DEFAULT_SOLVER_BATTERY_SELL_MARGIN
            ),
        ),
    )
    solar = elements.SolarConfig(
        forecast_kw=np.array(solar_kw),
        lower_kw=np.array(solar_lower_kw),
        upper_kw=np.array(solar_upper_kw),
        # nimbus issue #1807: calibrated quantiles, both or neither.
        p10_kw=np.array(solar_p10_kw)
        if solar_p10_kw is not None and solar_p90_kw is not None
        else None,
        p90_kw=np.array(solar_p90_kw)
        if solar_p10_kw is not None and solar_p90_kw is not None
        else None,
    )
    loads = [
        elements.LoadConfig(
            name="household_load_summed_18",
            forecast_kw=np.array(load_kw),
            lower_kw=np.array(load_lower_kw),
            upper_kw=np.array(load_upper_kw),
        )
    ]
    periods = elements.PeriodGrid(hours=np.array(period_hours_arr), start=grid_times[0])

    # Plan-to-plan stability (2026-08-16, see PLAN_STATE_PATH's own
    # comment). proximal_weight now reads live from cfg (2026-09-08,
    # number.nimbus_solver_proximal_weight_kw, dashboard-editable) --
    # falls back to network.py's own DEFAULT_PROXIMAL_WEIGHT_KW, the
    # exact value this always silently used before, so an already-
    # configured household sees zero behaviour change until they
    # actually tune it. Same real gap, same fix, as smoothness_weight
    # just below. max_rate_kw deliberately NOT used here -- a hard
    # cap risks suppressing the legitimate, large, real swing at the
    # actual 5pm P2P transition, and this Solver still only observes, it
    # doesn't control anything, so there's no real inverter to protect
    # from a rate-of-change perspective the way max_rate_kw exists for.
    solve_started = time.monotonic()
    # risk_aversion / import+export price_risk_aversion (2026-08-21, task
    # #128) -- now read live from cfg (number.nimbus_solver_risk_aversion
    # / _import_price_risk_aversion / _export_price_risk_aversion,
    # dashboard-editable), replacing the old hardcoded RISK_AVERSION=0.25
    # module constant. Falls back to that same 0.25 default for
    # risk_aversion (matches the constant's own original value exactly --
    # a no-op change for an already-configured household on first deploy)
    # and 0.0 (a complete no-op) for both price dials, which never
    # existed as a constant before. Split into two independent cfg reads
    # the same day this was first wired up (see nimbus's own network.py
    # docstring / number.py comment for the full "one shared scalar
    # forces charge/discharge hedging to move together" reasoning) --
    # this writer only ever had the single-scalar version live for a
    # brief window before the split, never a real production concern.
    risk_aversion = _cfg_num(cfg, "solver_risk_aversion", RISK_AVERSION)
    import_price_risk_aversion = _cfg_num(cfg, "solver_import_price_risk_aversion", 0.0)
    export_price_risk_aversion = _cfg_num(cfg, "solver_export_price_risk_aversion", 0.0)
    proximal_weight = _cfg_num(
        cfg, "solver_proximal_weight_kw", network.DEFAULT_PROXIMAL_WEIGHT_KW
    )
    # smoothness_weight (2026-08-20, real household finding: "why nimbus
    # decided to make such decisions and charge in bursts not
    # continuously") -- mechanism 4, same value/reasoning as
    # proximal_weight (mechanism 1) just above, just applied within this
    # solve's own timeline instead of across solves. Locally validated
    # (both repo's own scratchpad and nimbus's own committed tests):
    # eliminates a real, reconstructed degenerate burst at byte-identical
    # total_cost, and does NOT smear a genuine, large, real transition
    # (an 80kW price-step scenario, on or off, within $0.07 either way).
    # 2026-09-08 (real household finding, NUC1's own first day of live
    # dispatch -- see network.py's own _add_intraplan_smoothness_penalty
    # docstring for the exact confirmed-live symptom): now reads live
    # from cfg (number.nimbus_solver_intraplan_smoothness_weight_kw,
    # dashboard-editable) instead of always silently passing network.py's
    # own DEFAULT_SMOOTHNESS_WEIGHT_KW constant -- falls back to that same
    # constant, so an already-configured household sees zero behaviour
    # change until they actually tune it up.
    smoothness_weight = _cfg_num(
        cfg,
        "solver_intraplan_smoothness_weight_kw",
        network.DEFAULT_SMOOTHNESS_WEIGHT_KW,
    )
    # nimbus issue #692 (household, real live plan mishaps: a critically-
    # low battery sitting idle through a perfectly good charging price,
    # only charging later at an equal or worse one): the battery's own
    # earliness tie-break, same live-dashboard-first pattern as
    # proximal_weight/smoothness_weight just above -- falls back to
    # network.py's own default, so an already-configured household sees
    # zero behaviour change until they actually tune it.
    battery_charge_earliness_budget_kw = _cfg_num(
        cfg,
        "solver_battery_charge_earliness_budget_kw",
        network.DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    )
    # nimbus issue #486: real controllable_load subentries (sheddable/
    # deferrable/thermal kinds -- see build_controllable_loads()'s own
    # docstring), replacing the hardcoded empty lists this call used
    # to pass. Native-mode-only, a real no-op ([], [], []) in standalone/
    # cron mode -- see that function's own docstring for why.
    sheddable_loads, adequacy_loads, thermal_loads = build_controllable_loads(
        now, grid_times, n_periods, import_price, solar_kw=solar_kw, load_kw=load_kw
    )
    # nimbus issue #563: real battery_participant subentries, in
    # addition to the household's own single "home" battery above --
    # see build_extra_batteries()'s own docstring for the full "upgrade
    # is a no-op with zero subentries" story. Availability gating and the
    # shared-charger power constraint (items 2/3, deferred out of #566)
    # now live in BatteryConfig/network.py -- periods is passed through
    # so a configured departure_hour can be resolved to a real period
    # index against THIS solve's own horizon. "home" (batteries[0]) is
    # the only participant this P2P fixed-export window logic below ever
    # targets -- see BatteryConfig's own docstring / build_plan()'s own
    # "batteries" docstring paragraph for that explicit #467 stage-1
    # decision.
    all_batteries = [battery, *extra_batteries_inputs.build_extra_batteries(periods)]
    solver_shared._LOGGER.debug(
        "Nimbus #757 diag: main() all_batteries after merge = %s (periods=%r)",
        [b.name for b in all_batteries],
        "set" if periods is not None else None,
    )
    # nimbus issue #569 (Mark Purcell, found live within hours of #563
    # landing): plan.battery_soc_kwh is the SUMMED aggregate across every
    # battery (per #467 stage 1's own contract), but every percentage
    # derived from it downstream (soc_pct, equivalent_full_cycles) was
    # still dividing by capacity_kwh -- the "home" battery ALONE, a
    # holdover from before #563 ever existed. Real live symptom: with a
    # 40.3 kWh home pack + two 60 kWh EVs (160.3 kWh fleet), soc_pct read
    # 296% instead of ~75%, and a real household automation
    # (automation.nimbus_battery_soc_control_ecoflow) started rejecting
    # every write to number.ecoflow_backup_reserve_level (outside its
    # valid 22-100 range) every single solve. Fixed at the source: a real
    # fleet-total capacity, computed once here from the same battery list
    # build_plan() itself just solved against, threaded through publish_
    # plan() as its own parameter rather than overloading capacity_kwh
    # (which stays the home battery's own capacity for whatever legitimately
    # still needs just that -- see publish_plan()'s own parameter list).
    fleet_capacity_kwh = sum(b.capacity_kwh for b in all_batteries)
    # nimbus issue #494 (Signals 5/7 of #489): opt-in, off by default --
    # see const.py's own comment on CONF_SOLVER_OFFER_CURVE_ENABLED for
    # why. Same live-switch-first read as auto_include_known_solar (which
    # moved to solver_inputs/solar.py's build_solar_arrays() in #735
    # stage 1, so it is no longer "above" in this function).
    offer_curve_enabled = bool(cfg.get("solver_offer_curve_enabled"))
    # nimbus issue #496 (Signals 7/7 of #489): opt-in, off by default --
    # see const.py's own comment on CONF_SOLVER_FLEX_SIGNALS_ENABLED for
    # why this one is deliberately NOT just "same reasoning as offer
    # curve" -- a real, live capacity concern (#773), not only convention.
    flex_signals_switch_on = bool(cfg.get("solver_flex_signals_enabled"))
    # nimbus issue #489: once per 5-minute interval, not every solve -- see
    # FLEX_RANGING_INTERVAL_SECONDS above for the measured reason.
    flex_signals_enabled = flex_signals_switch_on and flex_ranging_due(now)
    flex_ranging_deferred = flex_signals_switch_on and not flex_signals_enabled
    if flex_ranging_deferred:
        solver_shared._LOGGER.debug(
            "Nimbus #489: flex signals already ranged for this 5-minute "
            "interval -- solving without ranging this cycle"
        )
    # nimbus issue #696, Stage 2: default TRUE (unlike offer_curve_
    # enabled above) -- see const.py's own comment on CONF_SOLVER_
    # CALIBRATED_OBJECTIVE_ENABLED for the full "household's own
    # explicit, repeated ask to make this the real default now" story.
    # network.build_plan()'s own solve_options= docstring covers the
    # one real scope boundary this switch doesn't override: a solve
    # that ends up a MIP (adequacy loads present, semi-continuous
    # default on) silently keeps today's hand-tuned-magnitude behavior
    # regardless of this switch's state.
    calibrated_objective_enabled = bool(
        cfg.get("solver_calibrated_objective_enabled", True)
    )
    solve_options = lp.CalibratedOptions() if calibrated_objective_enabled else None

    # What the solve itself is tied to (the proximal anchor): the home
    # battery's own previous plan, not the participants'.
    anchor_plan = _anchor_plan(previous_plan, all_batteries)

    # One call site for both the real solve and #1417's diagnostic re-solve, so
    # the re-solve can never drift from the problem it is meant to reproduce.
    def _build_kwargs(batteries, *, compute_offer_curve, compute_signals):
        return {
            "periods": periods,
            "grid": grid,
            "batteries": batteries,
            "solar": solar,
            "loads": loads,
            "sheddable_loads": sheddable_loads,
            "adequacy_loads": adequacy_loads,
            "thermal_loads": thermal_loads,
            "previous_plan": anchor_plan,
            "risk_aversion": risk_aversion,
            "import_price_risk_aversion": import_price_risk_aversion,
            "export_price_risk_aversion": export_price_risk_aversion,
            "proximal_weight": proximal_weight,
            "smoothness_weight": smoothness_weight,
            "battery_charge_earliness_budget_kw": battery_charge_earliness_budget_kw,
            "compute_offer_curve": compute_offer_curve,
            "compute_signals": compute_signals,
            "solve_options": solve_options,
        }

    def _build(batteries, *, compute_offer_curve, compute_signals):
        return network.build_plan(
            **_build_kwargs(
                batteries,
                compute_offer_curve=compute_offer_curve,
                compute_signals=compute_signals,
            )
        )

    # #2121: the offer curve is swept after the plan is published
    # (`network.complete_offer_curve()`), so neither dispatch nor
    # `deterministic_seconds` (#2058's drive budget) waits on it.
    offer_curve = "deferred" if offer_curve_enabled else False
    deterministic_started = time.monotonic()
    plan = _build(
        all_batteries,
        compute_offer_curve=offer_curve,
        compute_signals=flex_signals_enabled,
    )
    deterministic_seconds = time.monotonic() - deterministic_started
    # nimbus issue #1417: no-op unless its own logger is at DEBUG.
    period0_crossing_delta(
        plan,
        previous_plan,
        lambda pin_kw: _build(
            [
                dataclasses.replace(all_batteries[0], period0_pin_net_kw=pin_kw),
                *all_batteries[1:],
            ],
            compute_offer_curve=False,
            compute_signals=False,
        ),
        inputs={
            "import_price": import_price[0] if len(import_price) else None,
            "export_price": export_price[0] if len(export_price) else None,
            "solar_kw": solar_kw[0] if len(solar_kw) else None,
            "load_kw": load_kw[0] if len(load_kw) else None,
        },
        # nimbus issue #1577: arithmetic over the SAME configs the pinned
        # re-solve was built from; consulted only when that re-solve is
        # infeasible.
        explain_infeasible=lambda pin_kw: pin_blockers.period0_pin_blockers(
            pin_kw,
            batteries=all_batteries,
            grid=grid,
            hours0=float(periods.hours[0]),
            solar=solar,
            loads=loads,
            sheddable_loads=sheddable_loads,
            adequacy_loads=adequacy_loads,
            thermal_loads=thermal_loads,
            risk_aversion=risk_aversion,
        ),
        pin_participant=all_batteries[0].name,
    )
    # nimbus issue #1654, option A. Not over an existing period-0 pin (a P2P
    # commitment): that pin already decides period 0.
    if all_batteries and all_batteries[0].period0_pin_net_kw is None:
        now_s = time.monotonic()

        plan = period0_direction_hysteresis(
            plan,
            previous_plan,
            _home_pin_resolver(
                lambda pinned: _build(
                    pinned,
                    compute_offer_curve=offer_curve,
                    compute_signals=flex_signals_enabled,
                ),
                all_batteries,
            ),
            _cfg_num(
                cfg,
                "solver_period0_hysteresis",
                0.01,  # const.DEFAULT_SOLVER_PERIOD0_HYSTERESIS
            ),
            pin_blocked=lambda pin_kw: pin_blockers.period0_pin_blockers(
                pin_kw,
                batteries=all_batteries,
                grid=grid,
                hours0=float(periods.hours[0]),
                solar=solar,
                loads=loads,
                sheddable_loads=sheddable_loads,
                adequacy_loads=adequacy_loads,
                thermal_loads=thermal_loads,
                risk_aversion=risk_aversion,
            ),
            export_floor=grid.export_floor_price,
            now_s=now_s,
            home=all_batteries[0],
        )
        # nimbus #1654 step 1: does period 0's Hold while importing pay?
        home = all_batteries[0]
        plan = period0_hold_check(
            plan,
            lambda pin_kw, pin_periods=1: _build(
                [
                    dataclasses.replace(
                        home, period0_pin_net_kw=pin_kw, period0_pin_periods=pin_periods
                    ),
                    *all_batteries[1:],
                ],
                compute_offer_curve=False,
                compute_signals=False,
            ),
            initial_soc_kwh=float(home.initial_soc_kwh),
            floor_kwh=max(float(home.min_soc_kwh), float(home.reserve_kwh)),
            discharge_efficiency=float(home.discharge_efficiency),
            max_discharge_kw=float(home.max_discharge_kw),
            now_s=now_s,
            day=_local(grid_times[0]).date().isoformat(),
            min_saving_per_kwh=_cfg_num(
                cfg,
                "solver_hold_min_saving",
                0.0,  # const.DEFAULT_SOLVER_HOLD_MIN_SAVING
            ),
        )
    # A participant's (an EV's) period-0 keep rule. The home battery is free
    # in its re-solve, unless its own rule above has just kept it.
    if len(all_batteries) > 1 and getattr(plan, "status", None) == "optimal":
        home_kept_kw = (
            _period0_net_kw(plan)
            if str(getattr(plan, "period0_hysteresis", "")).startswith("kept")
            else None
        )

        def _pin_participant(name, pin_kw, pin_periods=1):
            return _build(
                _keep_rule_batteries(
                    all_batteries,
                    name,
                    pin_kw,
                    pin_periods,
                    home_kept_kw=home_kept_kw,
                ),
                compute_offer_curve=offer_curve,
                compute_signals=flex_signals_enabled,
            )

        plan = period0_participant_hysteresis(
            plan,
            previous_plan,
            all_batteries[1:],
            _pin_participant,
            _cfg_num(
                cfg,
                "solver_period0_hysteresis",
                0.01,  # const.DEFAULT_SOLVER_PERIOD0_HYSTERESIS
            ),
            now_s=time.monotonic(),
        )
    # The mode each period means for the site, carried on the plan so the
    # publication and the keep rule read the same one.
    if all_batteries and getattr(plan, "status", None) == "optimal":
        plan = dataclasses.replace(plan, site_modes=site_modes(plan, all_batteries[0]))
    # nimbus #2127: name the settings that make no plan possible.
    plan = _diagnosed(
        plan,
        lambda batteries, relaxed_grid: network.build_plan(
            **{
                **_build_kwargs(
                    batteries, compute_offer_curve=False, compute_signals=False
                ),
                "grid": relaxed_grid,
            }
        ),
        all_batteries,
        grid,
    )
    if flex_signals_enabled and plan.grid_signals is not None:
        _FLEX_RANGING_STATE["slot"] = _flex_ranging_slot(now)
    # nimbus #1797: shadow (default) or drive. After #1417's instrument above,
    # which reads the deterministic plan it re-solves against.
    plan, stochastic_summary = run_stochastic_dispatch(
        cfg,
        now=now,
        plan=plan,
        build_kwargs=_build_kwargs(
            all_batteries,
            compute_offer_curve=False,
            compute_signals=False,
        ),
        deterministic_seconds=deterministic_seconds,
    )
    solver_shared._LOGGER.debug(
        "Nimbus #757 diag: plan.batteries immediately after build_plan() returns = %s (status=%r)",
        [b.name for b in plan.batteries],
        plan.status,
    )

    return PlanAssembly(
        plan=plan,
        grid=grid,
        all_batteries=all_batteries,
        fleet_capacity_kwh=fleet_capacity_kwh,
        solve_started=solve_started,
        risk_aversion=risk_aversion,
        import_price_risk_aversion=import_price_risk_aversion,
        export_price_risk_aversion=export_price_risk_aversion,
        flex_ranging_deferred=flex_ranging_deferred,
        stochastic=stochastic_summary,
        stochastic_paths=stochastic_paths_for(stochastic_summary),
    )
