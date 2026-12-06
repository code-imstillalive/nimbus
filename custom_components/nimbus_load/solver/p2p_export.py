"""Shared P2P export-commitment mechanism: **the live solve path uses it**.

## Deployment scope -- LIVE on every real solve (corrected 10 Oct 2026, #1683)

`network.py` builds every plan through these functions, so a change here is a
change to real dispatch on every install:

- `charging_ub_during_fixed_window`, `grid_export_bounds`, `has_export_bonus`,
  `add_export_bonus_variable`, `add_export_bonus_le_export_constraint`,
  `set_export_bonus_cost`, `add_export_bonus_cumulative_caps`: called by
  `network._build_plan_once` since 01e42f53 (4 Sep 2026, "Fix #355:
  network.py now calls the shared p2p_export helpers");
- `grid_import_ub`: called there since #1610 (v0.94.442, "a P2P block is
  net export"), last changed by #1674 (v0.94.445);
- `realized_export_bonus_credit`: used by `quality_report.py` and
  `regret.py` to score what was actually earned.

`stochastic.py` (Track A2) uses the same functions; only that two-stage
planner is a devhub-side experiment.

**This header used to say the opposite** ("zero live callers in production",
"devhub only", "network.py ... nothing here may touch it"). That was true
when the module was first extracted from `network.py` for `stochastic.py`,
and stopped being true when #355 made `network.py` call it. A reviewer who
trusted the old header could under-scrutinise a change that reaches every
battery (Mark Purcell, #1683). Review changes here as dispatch changes.

## Origin

Extracted from `network.py`'s own live-tested P2P logic so that
`solver/stochastic.py` could reason about a P2P export commitment (a fixed,
pre-committed nightly rate; see `GridConfig.fixed_export_kw` in
`elements.py`) the same way `build_plan()` does, both with and without a
P2P plan configured. Every function here is a no-op whenever the relevant
`GridConfig` field is None, the same "off by default, on only when
configured" convention as every other optional mechanism.

## What's replicated here, and why each piece is needed together

Three real mechanisms, all from network.py's own live-tested logic
(2026-08-20 onward -- see that module's own docstring for the full real
household finding behind each):

1. **Hard charge gate** (`charging_ub_during_fixed_window`) -- a period
   under a fixed export commitment must NEVER also charge, regardless of
   how attractive a downstream incentive (terminal value, a cheap import
   price) makes it look on paper. Real live incident, 2026-08-22: without
   this, the LP found a case where charging during a committed-export
   window looked profitable on paper (net_cost going positive) purely
   because charging was never taken off the table, not because it was
   ever a real economically rational trade.
2. **Export bounds pinning** (`grid_export_bounds`) -- forces that
   period's own grid_export[t] variable to EXACTLY the committed rate
   (both lb and ub), rather than leaving it as a free decision the LP
   could re-optimize away from mid-window whenever a momentarily higher
   price elsewhere looks tempting. Real, live household finding,
   2026-08-20: P2P is a matching arrangement, not a price-taking market --
   a CONSISTENT, pre-committed delivery rate is itself part of what earns
   the rate. Chasing the momentary best price doesn't execute a smarter
   version of the deal, it breaks it.
3. **Two-tier export bonus** (`add_export_bonus_variable`,
   `add_export_bonus_le_export_constraint`, `set_export_bonus_cost`,
   `add_export_bonus_cumulative_caps`) -- the first ~N kWh of real export
   each real calendar day earns close to the true achieved P2P rate,
   anything beyond that reverts to plain spot. Capped PER REAL CALENDAR
   DAY (a real bug, found and fixed 2026-08-17 in network.py, replicated
   here identically: a single global cap across a multi-day horizon lets
   the LP front-load the entire bonus into the first night it sees and
   starve every later night). Includes the same LATEST-preferred tie-
   breaker (2026-08-20, direct household correction: "our window closes
   0.00 not 23.50... period") for when export_bonus_price is near-flat
   within a day and the LP would otherwise pick an arbitrary, scattered
   ON/OFF pattern with no real economic meaning.

All three interact: (1) and (2) only ever matter for periods where
fixed_export_kw is actually set (GridConfig.fixed_export_kw is None ->
neither function does anything); (3) is a genuinely separate,
independently optional mechanism (a household can have
export_bonus_price/volume configured without ever using fixed_export_kw,
or vice versa -- see tests/v2/solver/test_stochastic_p2p.py's scenario matrix,
which exercises all four real on/off combinations explicitly, not just
the "both on" case).

## Why this doesn't also need the wash-trade / combined-direction caps

network.py's own SAME-PERIOD WASH-TRADE PREVENTION and combined-direction
constraints (see that module's own docstring) are NOT part of this
module -- stochastic.py already independently replicates the two
wash-trade constraints itself (see stochastic.py's own
_add_period_vars_and_constraints, "Same-period wash-trade prevention...
both required, replicated here identically"), and neither wash-trade
constraint changes shape or needs new logic when fixed_export_kw/
export_bonus are layered on top of it -- they operate on grid_export[t]/
charge[t]/discharge[t] exactly the same way regardless of whether those
variables happen to be pinned or bonus-eligible this period. Only the
P2P-specific mechanisms above are new enough, and interdependent enough
(the hard gate, the pinning, and the per-day-grouped cap+tie-breaker all
reference each other's state), to warrant a real shared module rather
than being hand-copied a second time the way the simpler wash-trade
constraints already were.
"""

from __future__ import annotations

from datetime import date, datetime

import numpy as np
from numpy.typing import NDArray

from .elements import GridConfig, PeriodGrid
from .lp import LPProblem

# Same constant, same reasoning, as network.py's own _TIE_BREAK_EPSILON --
# deliberately NOT re-derived independently. See that module's own comment
# for the full "can only ever break a genuine tie, never override a real
# price difference" guarantee this size is chosen to preserve.
TIE_BREAK_EPSILON: float = 1e-7

# nimbus #1964 (Mark Purcell's decision): on the secondary channel the
# latest-preferred order is a lexicographic tie-break, so its size only
# ranks it within the secondary objective; it never meets a real price.
# 1e-7 per rank there fell inside HiGHS's tolerance and the bonus scattered
# ON/OFF/ON when the cap left a partial period. This spans the whole day's
# order across at most this much per kWh, so adjacent periods differ by
# well above solver tolerance at any period count a day can have.
SECONDARY_TIE_BREAK_SPAN: float = 1e-3


def charging_ub_during_fixed_window(
    t: int, grid: GridConfig, max_charge_kw: float
) -> float:
    """The real upper bound for battery_charge[t]'s own LP variable --
    0.0 (a hard, mathematically-impossible-to-choose gate, not merely
    costed against) whenever period t falls under a real fixed export
    commitment, else the normal max_charge_kw ceiling. Verbatim logic
    from network.py's own charge[] variable construction."""
    if grid.fixed_export_kw is not None and not np.isnan(grid.fixed_export_kw[t]):
        return 0.0
    return max_charge_kw


def falls_short_freely(t: int, grid: GridConfig) -> bool:
    """Whether period t's commitment may fall short at no extra cost
    (`GridConfig.fixed_export_optional`): network.py's short-block pass asks
    this of a block the battery cannot fund, to learn how much of it is
    worth delivering. False for every caller's own input."""
    return grid.fixed_export_optional is not None and bool(
        grid.fixed_export_optional[t]
    )


def grid_export_bounds(
    t: int, grid: GridConfig, export_limit_kw: float, override_p2p: bool = False
) -> tuple[float, float]:
    """The real (lb, ub) pair for grid_export[t]'s own LP variable -- both
    pinned to the exact committed rate whenever period t falls under a
    real fixed export commitment, else the normal [0, export_limit_kw]
    bounds. Verbatim logic from network.py's own grid_export[] variable
    construction.

    nimbus issue #694: `override_p2p=True` (network.py passes this only
    for period 0, only when the household's price-spike override --
    issue #567 -- is genuinely active that period) changes a real P2P
    commitment's pin from an EXACT value (lb=ub) to a FLOOR (lb=pinned,
    ub=export_limit_kw) -- P2P's own committed rate is still honestly
    delivered as a guaranteed minimum ("p2p to remain", the household's
    own words), but export can now rise above it toward the physical/
    export-limit ceiling to carry whatever extra the spike override's
    separately hard-pinned higher battery_discharge[0] produces. Without
    this, a genuine spike (typically pricier than any pre-committed P2P
    rate) could never actually get more energy out than the P2P
    commitment already had it doing. No P2P commitment this period
    (fixed_export_kw is None/NaN) is unaffected either way -- normal
    [0, export_limit_kw] bounds regardless of override_p2p, so a
    household with no P2P at all sees zero change here."""
    if grid.fixed_export_kw is not None and not np.isnan(grid.fixed_export_kw[t]):
        pinned = float(grid.fixed_export_kw[t])
        if override_p2p:
            return pinned, export_limit_kw
        if falls_short_freely(t, grid):
            return 0.0, pinned
        # nimbus issue #956: an optional per-period ceiling turns the
        # exact pin into a band. Absent (None/NaN) -- which is every live
        # forward-planning solve -- this is byte-identical to lb == ub.
        if grid.fixed_export_max_kw is not None and not np.isnan(
            grid.fixed_export_max_kw[t]
        ):
            return pinned, max(pinned, float(grid.fixed_export_max_kw[t]))
        return pinned, pinned
    return 0.0, export_limit_kw


def grid_import_ub(
    t: int, grid: GridConfig, import_limit_kw: float, override_p2p: bool = False
) -> float:
    """grid_import[t]'s upper bound: 0 inside a P2P-pinned period, else the
    normal import limit.

    A household's P2P block is a commitment to NET export at the meter --
    the reference household's rule, stated 2026-10-07: "12 kW to the grid,
    the house on top". The pin on grid_export[t] alone is gross export, and
    with grid_import[t] free in the same period the LP could buy the house
    load from the grid while still counting the full pinned export. A
    single net meter sees export minus import, so the household delivered
    10.6-10.9 kW, not 12, every interval the import price fell below what
    the LP valued stored battery energy at. Measured on production
    2026-10-07 21:11 AEST onward (buy price 18.4c); a replay of that solve
    with import capped at 0 in pinned periods put the battery back at
    13.2 kW, grid import 0, net export 12.

    Feasibility is unchanged: `grid_import_excess[t]` (#390) still exists
    and is unbounded at a heavy penalty, so the HOUSE is always covered.
    The block's export is not: the wash-trade rule forbids import from
    funding export, so a block the battery cannot fund used to make the
    whole solve infeasible (nimbus #1761). network.py's `block_short[t]`
    now lets the block fall short at a price above every other way out.

    `override_p2p` (#694, price-spike override at period 0) leaves the
    normal limit: the spike path already pins discharge high, and its own
    floor-not-pin semantics should not be tightened here. No commitment
    (fixed_export_kw None/NaN) is unaffected.

    Only a positive pin is a commitment. The post-window self-consume hours
    are pinned to 0.0 kW (no export after the block), and the inverter in
    Self-Consume still imports when the battery cannot carry the house.
    Forbidding import there made the plan hoard battery for 00:00-04:00 and
    book penalised import inside the block instead, on evenings the battery
    could not cover both (reference household, 0.94.444 plan for 12 Oct)."""
    if (
        not override_p2p
        and grid.fixed_export_kw is not None
        and not np.isnan(grid.fixed_export_kw[t])
        and grid.fixed_export_kw[t] > 0.0
        and not falls_short_freely(t, grid)
    ):
        return 0.0
    return import_limit_kw


def has_export_bonus(grid: GridConfig) -> bool:
    """Whether the two-tier export bonus mechanism is configured at all --
    both export_bonus_price and export_bonus_volume_kwh must be given
    together (GridConfig's own __post_init__ already enforces this), so
    checking either is sufficient."""
    return (
        grid.export_bonus_price is not None and grid.export_bonus_volume_kwh is not None
    )


def realized_export_bonus_credit(
    *,
    grid_export_kw: NDArray[np.float64],
    hours: NDArray[np.float64],
    grid: GridConfig,
    period_starts: list[datetime] | None,
) -> float:
    """What a GIVEN export profile would earn from the two-tier bonus, in
    dollars -- the retrospective counterpart to the LP mechanism above.

    nimbus issue #1015. The LP *chooses* which periods to claim each
    day's capped bonus volume in; a retrospective evaluator has the
    export profile handed to it and only has to account for it. Both
    must answer the same question the same way, or a counterfactual
    scored here is not comparable to one the LP produced.

    **Allocation rule, and why it matches.** Within each real calendar
    day, the capped volume goes to that day's highest-premium periods
    first, up to each period's own actual export. That is exactly what
    the revenue-maximising LP does -- claiming bonus volume is strictly
    free money wherever `export_bonus_price[t] > 0`, so it fills the
    most valuable eligible periods first -- and it is also how real
    nightly settlement behaves, since the premium applies to the day's
    eligible volume rather than to particular periods. Ties break toward
    the LATER period, mirroring network.py's own latest-preferred
    tie-break rather than inventing a second convention.

    **Per calendar day, not per horizon** -- the same distinction
    `add_export_bonus_cumulative_caps()` exists to enforce, and for the
    same reason: one whole-horizon cap lets a multi-day window spend its
    entire allocation on the first night and behave as exhausted
    thereafter, which is not how a nightly-resetting program works.
    Falls back to one global allocation when `period_starts` is None,
    matching that function's own honest fallback.

    Returns 0.0 when the bonus is not configured, so callers need not
    branch. Never negative: periods with a non-positive premium are
    skipped rather than allowed to subtract revenue.
    """
    if not has_export_bonus(grid):
        return 0.0
    # mypy issue #384: has_export_bonus() already established both are
    # non-None -- same assert convention as the functions above.
    assert grid.export_bonus_price is not None
    assert grid.export_bonus_volume_kwh is not None

    price = np.asarray(grid.export_bonus_price, dtype=np.float64)
    cap_kwh = float(grid.export_bonus_volume_kwh)
    n = len(hours)
    if cap_kwh <= 0.0 or n == 0:
        return 0.0

    if period_starts is None:
        groups: list[list[int]] = [list(range(n))]
    else:
        by_day: dict[date, list[int]] = {}
        for t in range(n):
            by_day.setdefault(period_starts[t].date(), []).append(t)
        groups = list(by_day.values())

    total = 0.0
    for day_indices in groups:
        remaining_kwh = cap_kwh
        for t in sorted(day_indices, key=lambda i: (-float(price[i]), -i)):
            if remaining_kwh <= 0.0:
                break
            premium = float(price[t])
            if premium <= 0.0:
                # Sorted descending, so everything after this is also
                # non-positive -- nothing left worth claiming today.
                break
            exported_kwh = float(grid_export_kw[t]) * float(hours[t])
            if exported_kwh <= 0.0:
                continue
            claimed_kwh = min(exported_kwh, remaining_kwh)
            total += claimed_kwh * premium
            remaining_kwh -= claimed_kwh
    return total


def add_export_bonus_variable(p: LPProblem, name: str, export_limit_kw: float) -> str:
    """Create one export_bonus LP variable for a given period -- bounded
    by export_limit_kw at construction (the same physical ceiling as
    grid_export itself). The real "can't exceed this period's own actual
    export" constraint is added separately, once grid_export[t]'s own
    variable name is known -- see add_export_bonus_le_export_constraint."""
    return p.add_variable(name, lb=0.0, ub=export_limit_kw)


def add_export_bonus_le_export_constraint(
    p: LPProblem, export_bonus_var: str, grid_export_var: str
) -> None:
    """export_bonus[t] <= grid_export[t] -- can't claim bonus volume for
    export that didn't actually happen this period. Verbatim from
    network.py's own constraint (4)."""
    p.add_ub_constraint({export_bonus_var: 1.0, grid_export_var: -1.0}, 0.0)


def set_export_bonus_cost(
    p: LPProblem,
    export_bonus_var: str,
    t: int,
    grid: GridConfig,
    hours: NDArray[np.float64],
    *,
    weight: float = 1.0,
) -> None:
    """The extra revenue credit export_bonus[t] earns, on top of whatever
    grid_export[t] already earns at the base export_price[t] rate.
    Verbatim from network.py's own cost-term loop, extended with an
    optional `weight` (default 1.0, a no-op -- network.py's own single-
    scenario build_plan() never needs anything else) so a multi-scenario
    caller like stochastic.py can scale each scenario's own bonus revenue
    by its real probability weight, exactly like every other cost term in
    that scenario already is."""
    # mypy issue #384: every real call site only reaches this function
    # after has_export_bonus(grid) is already True, but that's an
    # external guard mypy can't see from in here -- asserting it directly
    # narrows export_bonus_price AND catches a genuine caller mistake
    # (calling this without checking has_export_bonus first) rather than
    # crashing on a less obvious TypeError two lines down.
    assert grid.export_bonus_price is not None, (
        "set_export_bonus_cost() called without has_export_bonus(grid) being true"
    )
    p.set_cost(export_bonus_var, -weight * float(grid.export_bonus_price[t]) * hours[t])


def add_export_bonus_cumulative_caps(
    p: LPProblem,
    export_bonus_vars: dict[int, str],
    periods: PeriodGrid,
    grid: GridConfig,
    *,
    label: str = "",
    use_secondary: bool = False,
) -> None:
    """The per-real-calendar-day cumulative cap + latest-preferred
    tie-breaker, verbatim from network.py's own post-loop block (see that
    module's own docstring, "TWO-TIER EXPORT BONUS" and the tie-breaker's
    own extensive comment, for the full "why per-day not global" and "why
    latest not earliest" reasoning -- both real, live household findings,
    not design choices made in the abstract).

    `export_bonus_vars`: a dict mapping REAL, ABSOLUTE period index (i.e.
    matching `periods.period_starts`' own indexing) to that period's own
    export_bonus LP variable name. Deliberately a dict, not a list indexed
    from 0, so a caller solving only a SUBSET of periods.n_periods (e.g.
    stochastic.py's own stage-2 range, which starts partway through the
    full horizon) can pass exactly the periods it actually built
    variables for, while `periods.period_starts[t]` still resolves each
    one to its own real calendar date correctly.

    `label`: an optional suffix folded into each constraint's own name
    (e.g. a scenario index) -- needed for READABILITY only, not LP
    correctness (lp.py's own add_ub_constraint() docstring is explicit
    that a constraint's `name` is "purely for readability, never
    required" -- every call always appends a genuinely independent row
    regardless of name collisions, confirmed directly against lp.py's own
    source and by a live mutation test before this was shipped, not
    assumed). Without a distinct `label` per scenario, two scenarios'
    own per-day cap rows would collide on the SAME name (e.g. both named
    "export_bonus_cap_2026-08-20"), which would silently make one
    scenario's own real shadow price unreachable in `LPResult.duals`
    (whichever name is looked up last wins) even though both rows are
    still fully, independently enforced in the actual solve -- this is
    the one real, if minor, consequence `label` guards against, not a
    correctness risk to the dispatch decision itself. Empty string (the
    default) is a plain, unmodified name, matching build_plan() itself
    when only ever called once per real solve.

    Falls back to ONE global constraint (network.py's own pre-2026-08-17
    behaviour) when `periods.start is None` -- no way to know where a
    real day boundary falls without real timestamps, matching
    build_plan()'s own honest fallback exactly. No-op when
    `export_bonus_vars` is empty (nothing to cap).
    """
    if not export_bonus_vars:
        return
    # mypy issue #384: every real call site only reaches this function
    # after has_export_bonus(grid) is already True -- same reasoning as
    # set_export_bonus_cost()'s own identical assert above.
    assert grid.export_bonus_volume_kwh is not None, (
        "add_export_bonus_cumulative_caps() called without "
        "has_export_bonus(grid) being true"
    )
    starts = periods.period_starts
    if starts is None:
        ordered = sorted(export_bonus_vars)
        terms = {export_bonus_vars[t]: periods.hours[t] for t in ordered}
        p.add_ub_constraint(
            terms,
            float(grid.export_bonus_volume_kwh),
            name=f"export_bonus_cap_global{label}",
        )
        _rank_latest_first(p, export_bonus_vars, ordered, use_secondary)
        return

    # mypy issue #384: was dict[object, list[int]] -- `object` has no
    # .isoformat(), but the real key type (from starts[t].date()) is
    # datetime.date, which does. A real, precise annotation, not a
    # suppression.
    by_day: dict[date, list[int]] = {}
    for t in export_bonus_vars:
        by_day.setdefault(starts[t].date(), []).append(t)

    for day_date, day_indices in by_day.items():
        day_indices_sorted = sorted(day_indices)
        terms = {export_bonus_vars[t]: periods.hours[t] for t in day_indices_sorted}
        p.add_ub_constraint(
            terms,
            float(grid.export_bonus_volume_kwh),
            name=f"export_bonus_cap_{day_date.isoformat()}{label}",
        )
        # LATEST-preferred (see this module's own docstring) -- rank+1
        # grows with real chronological order within the day, so the
        # LAST real period of the day gets the most negative (most
        # preferred) cost.
        _rank_latest_first(p, export_bonus_vars, day_indices_sorted, use_secondary)


def _rank_latest_first(
    p: LPProblem,
    export_bonus_vars: dict[int, str],
    ordered: list[int],
    use_secondary: bool,
) -> None:
    """Prefer the latest periods for the capped bonus volume. On the primary
    channel (a plain solve), a 1e-7-per-rank nudge, as before. On the
    secondary channel (#696's lexicographic/calibrated solves, what
    production runs), the same order spread over SECONDARY_TIE_BREAK_SPAN
    (nimbus #1964), with nothing added to the real objective."""
    n = len(ordered)
    for rank, t in enumerate(ordered):
        if use_secondary:
            p.set_secondary_cost(
                export_bonus_vars[t], -SECONDARY_TIE_BREAK_SPAN * (rank + 1) / n
            )
        else:
            p.set_cost(export_bonus_vars[t], -TIE_BREAK_EPSILON * (rank + 1))
