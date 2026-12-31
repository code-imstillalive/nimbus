"""Assembles a Nimbus Solver LP from element configs, solves it, and
extracts a Plan.

Deliberately, this module NEVER writes anything anywhere -- no Modbus, no
HA entity, no automation trigger. build_plan() is a pure function: real
forecast/price inputs in, a Plan dataclass out. This is the "we will not
automate it to control anything... just to see how it behaves" boundary
the whole solver stage is currently operating inside -- enforced by this
module simply never importing anything HA-related, not by a runtime
check.

See the architecture sketch's own §2 for the three-layer design (Daily
Plan / Rolling Refinement / Safety Envelope) this module is the shared
core solve mechanism for -- this file implements ONE solve, callable at
whatever cadence/horizon a caller wants; layering is a caller-level
concern, not something build_plan() itself knows about.

## Stability mechanisms (2026-08-16, extended 2026-08-20)

A bare, single-solve LP is correct but not yet STABLE across repeated
re-solves -- the user's own explicit concern: "i do not want mistakes...
i do not want dumb algorithm - i want it to be clever and responsive but
smart wise naturally adaptive not chaotic." A rolling re-solve (Layer 2,
not yet built) will call build_plan() repeatedly on a shifting horizon;
without anything below, two near-tied optimal solutions from consecutive
solves are free to flip arbitrarily -- this is the exact same shape as
HAEO's own real, documented "flash"/replan spike behaviour (seen on
the reference household), and this project exists
specifically to not repeat that.

All three mechanisms are OFF by default (every new parameter defaults to
`None`/`0.0`/no-op) -- calling build_plan() with none of them given is
byte-for-byte the same single, bare LP solve as before this section
existed. Every existing caller (every test predating this section)
continues to work completely unchanged.

**1. Plan stability / proximal regularization** (`previous_plan`,
`proximal_weight`) -- a SOFT cost. For every period the new solve shares
a real, aligned wall-clock start time with the previous solve's own plan
(see PeriodGrid.period_starts's own docstring for why this alignment has
to be by real time, not array index), a small L1 penalty
(`proximal_weight`, in $ per kW of deviation -- a SWITCHING cost, NOT
$/kWh-equivalent and deliberately NOT scaled by period duration, see
nimbus #1406) is added on how far each of the 4 real dispatch variables
(battery charge/discharge, grid import/export) deviates from what the
previous solve planned for that SAME real moment.
This is expressed as the standard LP linearization of an absolute-value
penalty (a linear solver has no native |x| term): two nonnegative
"deviation" variables per (family, period), `dev_pos - dev_neg = new -
prev`, both costed at `proximal_weight`, so the LP is only ever charged
for whichever direction the deviation actually goes. When two solutions
are genuinely economically tied, this tips the LP toward the one closer
to the previous plan instead of an arbitrary vertex of the tie -- a real
structural fix for flip-flopping, not a heuristic patch on top of one.
Deliberately small relative to real economic signals (see
`DEFAULT_PROXIMAL_WEIGHT_KW`'s own docstring): a genuine price/cost
difference should always still win.

**2. Rate limiting** (`max_rate_kw`) -- a HARD cap, not a cost. Two
distinct applications of the same mechanism:
  - Cross-solve (period 0 only): if period 0 of the new grid aligns by
    real time to a period in `previous_plan`, each of the 4 dispatch
    variables is hard-bounded within `[prev_value - max_rate_kw,
    prev_value + max_rate_kw]` -- this is what actually protects the
    real inverter from being commanded to swing from e.g. -40kW to +40kW
    between two consecutive dispatch cycles, independent of whatever the
    LP would otherwise prefer. Requires `previous_plan`; silently skipped
    (not an error) if no aligned period-0 previous value exists (e.g.
    the very first solve ever).
  - Intra-plan (every consecutive pair within the new horizon): the SAME
    cap also bounds every period t's dispatch variables relative to
    period t-1's, for the whole new plan -- this needs no previous_plan
    at all (t-1 is itself a variable in the same LP), and directly
    protects against a chaotic-looking plan that swings hard between
    adjacent future periods, not just at the moment of dispatch.
  `max_rate_kw=None` (default) disables both -- current unconstrained
  behaviour.

**4. Intra-plan smoothness** (`smoothness_weight`, added 2026-08-20) -- a
SOFT cost, same L1-linearization technique as mechanism 1 above, but
comparing each period against its own immediately preceding period WITHIN
THE SAME SOLVE, not against a previous solve's plan. Real, direct finding
that motivated this: a single solve's own battery_kw swung -1.25 -> -33.15
-> -0.30 kW across three consecutive 5-minute periods while the real
import price was byte-identical the whole time -- genuine LP degeneracy (a
run of economically-tied periods has no cost preference for WHICH exact
minute-by-minute shape delivers the same total energy), not a real
decision. Deliberately NOT the same fix as enabling max_rate_kw's own
intra-plan half: nimbus_solver_forecast_writer.py already explicitly
declines to use max_rate_kw specifically because a HARD cap risks
smearing a genuine, large, real transition (the 5pm P2P boundary). This
mechanism is a soft nudge instead -- sized small enough (see
DEFAULT_SMOOTHNESS_WEIGHT_KW's own docstring) to only ever break a
genuine tie, never override a real multi-dollar economic decision.
`smoothness_weight=0.0` (the default) disables it -- current unconstrained
behaviour, byte-identical to before this mechanism existed.

## SAME-PERIOD WASH-TRADE PREVENTION (2026-08-16)

Direct real-data finding: elements.py's own `GridConfig` used to reject,
at config time, any period where `export_price > import_price` (see
`MIN_GRID_COST_SPREAD`'s old docstring, still readable in git history).
That guard existed for a real reason -- if the LP is free to set
`grid_import[t]` and `grid_export[t]` BOTH large in the same period,
whenever export_price exceeds import_price it finds genuine (if
unphysical) free profit: import cheap, instantly resell high, absorb
the leftover into the battery. But a REAL household's genuine P2P sale
price legitimately, routinely exceeds import price during its own real
5pm-midnight window -- that IS the entire economic point of selling
P2P. The old guard couldn't tell that apart from the free-money loop,
and rejected (or, via a caller-side clamp workaround tried first,
neutered) the real signal outright -- confirmed live: an early build of
this solver, fed the real un-clamped $0.50/kWh P2P price, proposed
almost no discharge into the real P2P window at all, because the
caller had to suppress the real price down near import-price levels
just to get past config validation.

Investigated properly (not just re-clamped) and found the free-money
loop actually has TWO independent pathways, both needing to be closed
structurally for this to be safe with a real, uncapped price signal:

1. **Direct grid pathway**: `grid_export[t]` funded straight from a
   same-period `grid_import[t]`, with the difference absorbed into
   `charge[t]`. Closed by: `grid_export[t] <= solar_used[t] +
   discharge[t]` -- export can only ever be funded by real solar
   surplus or genuine battery discharge, never directly by import in
   the same period. This is also just a more physically correct model
   regardless of price: a real household meter reports one NET flow per
   interval, never simultaneous gross import AND export.

2. **Battery-routed pathway**: closing (1) alone is NOT sufficient --
   the LP can still charge[t] heavily (funded by grid_import[t]) and
   discharge[t] in the SAME period (funded by that same fresh charge,
   since the existing SoC equation only tracks the NET change across a
   period, with no real physical ordering within it), then let that
   discharge[t] legitimately satisfy constraint (1) above. Confirmed by
   hand-computation against this project's own real live numbers
   (charge_cost=0.005, discharge_cost=0.09, import~0.01-0.07,
   export~0.50): this pathway alone is still worth roughly $1/period in
   free profit even with (1) in place. Closed by a second constraint:
   `discharge[t] * hours[t] / discharge_efficiency <= soc[t-1] -
   min_soc_kwh` (using `battery.initial_soc_kwh` in place of `soc[-1]`
   for t=0) -- discharge in period t can only draw on SoC that
   genuinely existed BEFORE that period's own charging, never on
   energy added in the same period. Real, physically-motivated
   simplification (charge happens, THEN discharge draws from what was
   already there), standard in the battery-LP literature specifically
   to avoid this exact unrealistic instant-round-trip class of bug.

Together, (1) and (2) make ANY same-period import-to-export or
charge-to-discharge round trip infeasible, REGARDLESS of price --
closing the free-money loop structurally rather than by rejecting or
clamping the price data. Genuine ACROSS-TIME arbitrage (charge cheap
in period t, discharge to sell high in a LATER period t+k) is
completely unaffected -- `soc[t-1]` in constraint (2) correctly reflects
every earlier period's real accumulated charge, however many periods
back it happened, so this is exactly the real, desired behaviour the
LP should be free to discover.

Deliberately still pure LP, no MILP/binary variables -- confirmed via
careful case analysis that a general "at most one of grid_import[t],
grid_export[t] is nonzero" complementarity constraint is NOT
representable as a pure LP in general (this is a known result, not
something a clever reformulation can route around), but this
household's REAL structure (a battery genuinely sitting between the
grid and any export) means the two constraints above are both
necessary AND sufficient for THIS topology specifically, without ever
needing a general complementarity mechanism.

## MINIMUM TOTAL EXPORT COMMITMENT (2026-08-17)

`GridConfig.min_export_kwh` (default `None` -- complete no-op) adds one
extra constraint: `sum(grid_export[t] * hours[t]) >= min_export_kwh`
across the whole horizon. Expressed to LPProblem (which only has `<=`)
the same way AdequacyLoadConfig's own deadline constraint already is --
negate both sides.

Why this exists: found live, doing a real regret/EPR analysis against a
real household's own P2P export program. That program is a FIXED,
pre-committed nightly revenue (LocalVolts matches against the
household's own known historical dispatch pattern, not reactively
per-interval -- see the reference household's own notes,
session 2026-08-09 "front-gap" investigation onward), not a plain
price-taking market. A first attempt modeled this as a flat export price
with NO volume cap -- the LP correctly, rationally exploited that as
free unlimited arbitrage (confirmed live: import price never exceeded
$0.316 the whole window against a flat $0.466 export price with no
ceiling, so the oracle wanted to cycle 204kWh through the battery
against a real ~10kWh load). Capping the volume by holding the REAL
settled P2P revenue as a FIXED credit (added identically to every
counterfactual, so it cancels out of every regret/EPR difference) fixed
the fake-arbitrage bug, but left a second, subtler gap: nothing forced a
perfect-foresight oracle to ALSO physically deliver the real committed
export volume to earn that fixed credit -- it could sit near-idle in the
residual (real spot export sits below real spot import most nights, so
there's no other reason to discharge) while still claiming the full
credit, which J_ach never got to do (it genuinely had to draw its own
SoC down, paying a real salvage-value opportunity cost, to deliver the
real matched volume). That gap systematically inflates regret / deflates
EPR for J* specifically. `min_export_kwh`, applied identically to
whichever scenarios are meant to represent "operating under this real
P2P commitment" (NOT the fully-idle J_ref reference case, which by
definition never enters into any export commitment at all), closes it:
the oracle is now forced to find the CHEAPEST way to deliver the same
real total export J_ach delivered, which is exactly the fair "how much
better could TIMING alone have done" comparison this analysis needs.

Genuinely unsatisfiable within the window's own `export_limit_kw *
sum(hours)` ceiling (or given the battery's own real energy capacity)
surfaces as a real `status="infeasible"` Plan, same as every other
structural constraint in this file -- not a silently-adjusted target.

## TWO-TIER EXPORT BONUS (2026-08-17)

`GridConfig.export_bonus_price`/`export_bonus_volume_kwh` (both `None` by
default -- complete no-op) model a real, confirmed household finding
that a flat blended export price gets fundamentally wrong: real P2P
revenue isn't "every kWh exported earns a diluted average rate," it's
"the first ~N kWh of real export each night earn close to the true
achieved rate (household-reported: 43-65c/kWh), anything beyond that
reverts to the much lower real spot rate." A caller that instead applies
a flat percentage discount uniformly (e.g. `match_fraction * p2p_rate +
(1-match_fraction) * spot_rate` on every kWh) systematically understates
the value of LATE-window export specifically -- confirmed live, this is
the direct, real cause of a household reporting the Solver's own
dispatch "landing prematurely" instead of continuing to sell hard right
to the edge of a real P2P window: a diluted-looking price gives the LP a
weaker reason to keep discharging late, when the true marginal revenue
of that late energy (if it lands within the real nightly volume cap) is
actually just as high as any earlier kWh.

Mechanically: `grid_export[t]` itself is completely unchanged -- still
the single real total-export variable used everywhere else in this file
(balance equation, wash-trade guards, stability mechanisms, reporting).
A separate `export_bonus[t]` variable, bounded by that SAME period's
real `grid_export[t]` (constraint 3, alongside the wash-trade guards --
can't claim bonus volume for export that didn't actually happen) and by
one cumulative constraint PER REAL CALENDAR DAY (`sum(export_bonus[t]*
hours[t]) <= export_bonus_volume_kwh`, for each day's own periods
separately -- NOT one constraint across the whole horizon; see the real
bug this caused, found and fixed the same day, right below the actual
constraint code), earns an EXTRA revenue credit of `export_bonus_price[t]`
on top of whatever `grid_export[t]` already earns at the base
`export_price[t]` rate. Since claiming bonus volume is
strictly free money whenever `export_bonus_price[t] > 0`, a revenue-
maximizing LP always claims as much of the capped bonus allocation as it
can, choosing WHICH real periods to claim it in based on genuine
economics -- not a crude, arbitrary even split -- naturally reproducing
"sell the real committed volume at the real rate, wherever in the window
that's most valuable to do, fall back to spot only once that's used up."

**3. Confidence-aware dispatch** (`risk_aversion`) -- adjusts which
NUMBER the LP treats as "the forecast" for Load/SheddableLoad/Solar
elements that carry a real `lower_kw`/`upper_kw` confidence band from
Nimbus's own Forecaster (see elements.py's own `_validate_confidence_band`
docstring). `risk_aversion=0.0` (default) uses the raw point forecast,
unchanged from before this existed. Since 12 Oct 2026 it applies to
SOLAR ONLY (the dashboard's "Solar forecast risk"): loads use their point
forecast. Leaning loads toward their upper band made a 1.1 -> 10.3 kW
house-load band budget ~2 kW of house load that never came, and pushed
charging past the import limit. Solar's risk-adjusted supply leans toward
its OWN lower bound (not structurally under-provisioning backup capacity by
over-trusting solar that might not show up). Both lean amounts scale
with the band's own real width (a tight, confident forecast barely
moves; a wide, uncertain one moves more) AND with `risk_aversion`
(0.0 = fully trust the point forecast, 1.0 = fully plan for the
pessimistic bound). Elements with no band at all (`lower_kw is None`)
are completely unaffected regardless of `risk_aversion`'s value.
"""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from . import p2p_export, shadow_prices
from .elements import (
    DEFAULT_ADEQUACY_SHORTFALL_PRICE,
    MIN_CHARGE_DISCHARGE_COST_SPREAD,
    AdequacyLoadConfig,
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SharedCircuitConfig,
    SheddableLoadConfig,
    SolarConfig,
    ThermalLoadConfig,
)
from .lp import (
    MAIN_PLAN_STALL_MIP_GAP,
    MAIN_PLAN_STALL_SECONDS,
    LPProblem,
    LPResult,
    SolveOptions,
    SweepRangingStep,
)


class LPSolveHook(Protocol):
    """nimbus issue #1797: replaces `_build_plan_once()`'s one `p.solve()`.

    Called with the fully built problem, the keyword arguments that solve
    would have used (`ranging`, `keep_basis`, `options`), and the two
    per-call build flags the `build_plan()` wrappers vary between calls, so
    a hook that builds sibling problems (the stochastic scenarios) builds
    them with the same flags. Returns the result `_build_plan_once()` then
    reads back through `p`'s own variable names."""

    def __call__(
        self,
        p: LPProblem,
        solve_kwargs: dict[str, Any],
        *,
        thermal_hard_deadline: bool,
        direction_binaries: frozenset[str],
    ) -> LPResult: ...


_LOGGER = logging.getLogger(__name__)

# Half of MIN_CHARGE_DISCHARGE_COST_SPREAD (elements.py) -- deliberately
# small enough that it can NEVER be mistaken for or override a genuine
# structural economic signal (the smallest real cost spread this
# codebase allows anywhere is 0.01 $/kWh), while still being large enough
# to reliably break an EXACT tie in the LP's own objective toward
# continuity rather than an arbitrary vertex. Only ever applied when a
# caller explicitly passes `previous_plan` -- see this module's own
# docstring for the full mechanism.
DEFAULT_PROXIMAL_WEIGHT_KW: float = 0.005

# Same principled derivation as DEFAULT_PROXIMAL_WEIGHT_KW just above (half
# of MIN_CHARGE_DISCHARGE_COST_SPREAD) -- same "small enough to never
# override a genuine economic signal" reasoning, applied to mechanism 4
# (intra-plan smoothness, see this module's own docstring) instead of
# mechanism 1. Deliberately the SAME value, not independently re-derived --
# both mechanisms answer the identical question ("is this deviation a real
# economic decision or an arbitrary tied vertex?"), just compared against a
# different reference point (the previous solve's plan vs. this solve's own
# immediately preceding period).
DEFAULT_SMOOTHNESS_WEIGHT_KW: float = 0.005

# nimbus issue #613 (Mark Purcell, item 2 of 3 -- item 1, exposing
# shadow_price/plan_shadow_price_forecast, shipped in v0.94.202): the
# "earliest-feasible timing within a materiality band" behaviour change.
# An AdequacyLoadConfig (deferrable load) is free today to satisfy its
# cumulative target_kwh from ANY period in [earliest_period,
# deadline_period] at zero direct cost -- when several periods are
# genuinely tied on real system cost (the exact scenario in #613's own
# report: two solves 4 hours apart both saw the marginal cost of a kWh
# under 0.2c and still deferred, because nothing in the objective valued
# earliness at all), the LP picks whichever tied vertex it happens to
# land on, which can be the LATEST feasible period just as easily as the
# earliest. This is the single-pass earliness-cost-term Mark's own issue
# proposes (the alternative being a two-pass epsilon-constraint re-solve,
# real solver work #494's own offer-curve sweep already shows is
# possible here, but strictly heavier for a plain scheduling preference).
#
# Deliberately NOT `MIN_CHARGE_DISCHARGE_COST_SPREAD` applied directly as
# a flat $/kWh-per-hour-of-delay rate: over a long window (a 24h HWS
# window, or #612's own multi-day repeating windows) that would let the
# cumulative earliness bias grow past 0.01 $/kWh -- the exact threshold
# this codebase everywhere else treats as "definitely a real economic
# difference" -- and start overriding genuine price signals instead of
# only breaking ties among them, the opposite of what "never override a
# genuine economic signal" (DEFAULT_PROXIMAL_WEIGHT_KW's own docstring)
# means. Normalizing by the SOLVE'S OWN horizon length below instead
# fixes the total earliness-driven cost spread, end to end across the
# whole plan, at exactly this one constant regardless of how long any
# individual load's own window is -- by construction it can never be
# mistaken for (or exceed) the smallest real price difference this
# codebase already treats as meaningful, no matter how far out a load's
# own deadline reaches.
DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW: float = MIN_CHARGE_DISCHARGE_COST_SPREAD

# nimbus issue #692 (household, live-observed 2026-09-10): #613's own
# earliness preference was scoped to adequacy_loads (deferrable loads)
# ONLY -- the battery's own charge decision has NEVER had an equivalent
# nudge. Real, direct evidence this is a genuine gap, not a theoretical
# one: a live devhub solve held battery_charge at EXACTLY 0 kW for 27
# minutes (13:23-13:50) at a roughly flat 6.1-8.4c/kWh price band, then
# jumped to near-max charge at 13:55 at 7.62c/kWh -- the IDENTICAL price
# 13:50 held 0kW at. Nothing in the objective distinguished those two
# moments; the LP was free to land on either. Separately, the real
# household's own battery SoC sensor sat at 2-4% (critically low) for
# the entire 11:00-12:00 hour while import price was a moderate,
# perfectly reasonable 6-9c/kWh the whole time, with NOTHING charging
# it -- the exact same "no reason to prefer now over an arbitrary later
# tied moment" degeneracy #613 fixed for loads, now confirmed on the
# battery's own charge variable too.
#
# HALF of MIN_CHARGE_DISCHARGE_COST_SPREAD -- deliberately matching
# DEFAULT_PROXIMAL_WEIGHT_KW/DEFAULT_SMOOTHNESS_WEIGHT_KW's own
# magnitude (0.005), NOT DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW's full
# spread (0.01), and this is a real, verified-not-arbitrary choice, not
# a copy-paste: a battery's own charge variable already carries TWO
# other soft, tiny tie-break costs (proximal_weight, smoothness_weight)
# competing on the exact same variable family -- an adequacy load has
# no such sibling mechanism to share magnitude with, since #613's own
# earliness term is the ONLY soft cost ever applied to adequacy_vars.
# Confirmed live by a real regression: at the full 0.01 spread, this
# term's own per-period gradient OUTWEIGHED smoothness_weight=0.005 in
# the flat-price smoothness scenario (now tests/v2/solver/
# test_solver_contracts.py's smoothness tests),
# reintroducing the exact jagged charge/discharge burst that mechanism
# exists to eliminate (front-loading charge until the battery's own
# max_soc_kwh ceiling forced a sudden drop to a much slower rate for
# the remainder of the horizon -- a real, hard-ceiling interaction a
# load's own target_kwh delivery, which has no equivalent capacity
# ceiling to slam into, never has to contend with). Halving to match
# smoothness_weight's own magnitude verified this jaggedness drops to
# exactly 0.0 in that same real scenario -- the two soft costs now
# genuinely coexist rather than one silently overpowering the other.
DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW: float = MIN_CHARGE_DISCHARGE_COST_SPREAD / 2

# House battery first (household, 13 Dec 2026: "House battery first always").
# On a site with participants (a car, a second battery), spare energy that
# can go to the home battery or to a participant for the same money goes to
# the home battery first; a participant takes what the home battery cannot
# (it is full, or at its charge rate). All of it only beside a participant
# that is there for this solve (plugged in) and only in the tie-break (secondary) objective, so a site with
# one battery is unchanged and no real price is outbid:
# - WHEN: the home battery's charge-earliness budget is this many times the
#   others' (0.2 against 0.005 $/kWh across the whole horizon), so of two
#   plans that fill both, the one that fills the home battery first wins;
# - HOW MUCH: each kWh charged into a participant carries that same 0.2
#   $/kWh, more than charging the home battery costs at any time in the
#   plan, so when there is not enough for both the home battery gets it
#   (without this the earliness cost alone sent it to the participant);
# - the home battery is tied to its previous plan (proximal_weight) for
#   period 0 only, and there doing MORE than that plan said, charging or
#   carrying the house, is free. Measured with the tie as it was: after a
#   car's departure charge had taken all the spare solar, the home
#   battery's plan of 0 kW held it idle while 4.4 kW was sold; and on a
#   morning with more sun than the previous plan expected it stayed on
#   that plan's slow ramp;
# - a kWh taken OUT of a participant that can discharge (a second battery)
#   carries the same 0.2 $/kWh. Without this and the line above the second
#   battery picked up every wobble of the house's use at night (measured:
#   73 starts and stops in 33 hours against 17).
# The size is measured: at 10x the anchor and the smoothness term (0.005
# $/kW and 0.005 $/kWh a step) still held a 5 kW home battery at 2.6 kW
# beside a car; at 40x it charges at 5 kW. These are tie-break weights, not
# prices: whatever their size they cannot move the plan's real cost by more
# than the slack the tie-break solve is given on it (lp.py's
# _LEX_PRIMARY_TIE_ABS_SLACK, $1e-7, and $1e-5 on its one retry: a
# thousandth of a cent). A car's required charge by its departure is a constraint,
# above every cost. With the calibrated objective off there is no tie-break
# objective and none of this is added: as real costs they would outbid
# prices.
HOME_FIRST_EARLINESS_FACTOR: float = 40.0

# nimbus issue #328 (Mark Purcell) -- multiplier applied to the LARGEST
# real $/kWh figure in play (peak import price, peak export price, and
# the highest terminal_value_breakpoints rate if configured) to derive
# the soft min/max-SoC penalty when a caller doesn't supply one
# explicitly. Needs to comfortably dominate every other $/kWh signal the
# LP sees so that (a) recovering toward min_soc is always more valuable
# than any real price arbitrage the LP could otherwise chase instead,
# and (b) the LP is never incentivised to deliberately let SoC drift
# below min_soc just to "unlock" more headroom in the terminal-value
# segment-fill construction below (see build_plan()'s own SoC-dynamics
# comment for the full reasoning on why this specific dominance
# property, not just "a big number", is what keeps that construction
# free of a real gaming vector). 10x is Mark's own proposed starting
# point, explicitly "not a defended value" in the issue -- taking the
# max across all three real price signals (rather than import price
# alone) is this implementation's own addition, since a household whose
# terminal-value rates or export prices happen to exceed its import
# price would otherwise get a penalty that doesn't actually dominate.
DEFAULT_SOFT_SOC_PENALTY_MULTIPLIER: float = 10.0


#: The `Plan` fields the offer curve fills (#2121).
_OFFER_CURVE_FIELDS = (
    "offer_curve_import",
    "offer_curve_export",
    "offer_curve_import_ranging",
    "offer_curve_export_ranging",
    "offer_curve_sweep_seconds",
)


def complete_offer_curve(plan: Plan) -> Plan:
    """`plan` with its deferred offer curve swept (#2121); unchanged when none
    is pending."""
    if plan.offer_curve_deferred is None:
        return plan
    return replace(plan, **plan.offer_curve_deferred(), offer_curve_deferred=None)


def excess_and_short_rates(
    import_price: Any, export_price: Any, bonus_price: Any = None
) -> tuple[float, float]:
    """($/kWh for importing over the limit, $/kWh a P2P block falls short).

    A short kWh (#1761) costs ten times the dearest import (at least $5) and
    more than it could earn or save anywhere else, so a block is delivered
    whenever something real can. The excess (#390) costs more still, also after
    the sale it would pay for: until 26 Dec 2026 it cost less, and a block
    bigger than the inverter can carry over the house was planned as delivered
    in full, the house "imported" beside the export, which one meter can't
    show."""

    def largest(prices: Any) -> float:
        return 0.0 if prices is None else float(np.max(np.abs(prices)))

    real = largest(import_price) + largest(export_price) + largest(bonus_price)
    base = max(10.0 * float(np.max(import_price)), 5.0)
    return 1.1 * base + 2.0 * real, base + real


#: A battery that starts under its minimum has this long to get back to it.
MIN_SOC_RECOVERY_HOURS = 24.0


def soc_floor_kwh(battery: BatteryConfig, hours: Any) -> NDArray[np.float64]:
    """The lowest level the plan may use at the end of each period, kWh:
    `min_soc_kwh`, or for a battery already under it, the level it is at now
    until MIN_SOC_RECOVERY_HOURS have gone by, or until `recovery_hours`, the
    time the plan is back over it (`_minimum_applies_once_back`).

    The penalty for being under the minimum counts in every period and beats
    any price, so such a battery was filled back up at once, at the evening's
    dearest price if that is when a sensor slipped 0.1 % under it (26 Dec
    2026). #328 asks for "charging at cheap import windows, waiting through
    export windows": it may now wait for the best one within a day, never goes
    lower meanwhile, and gives nothing out below where it is."""
    floor = np.full(len(hours), float(battery.min_soc_kwh))
    if battery.initial_soc_kwh < battery.min_soc_kwh:
        ends = np.cumsum(np.asarray(hours, dtype=np.float64))
        until = MIN_SOC_RECOVERY_HOURS
        if battery.recovery_hours is not None:
            until = min(until, float(battery.recovery_hours))
        floor[ends <= until + 1e-9] = max(0.0, float(battery.initial_soc_kwh))
    return floor


def soft_soc_penalty(
    import_price: Any, export_price: Any, other_rates: Any = ()
) -> float:
    """The derived soft min/max-SoC penalty, $/kWh (#328).

    DEFAULT_SOFT_SOC_PENALTY_MULTIPLIER times the largest price MAGNITUDE
    in play, floored at 0.01. Magnitude, not signed maximum (#2045): with
    every price negative (import -1, export -2) the signed maximum is -1,
    the 0.01 floor won, and a 0.10 $/kWh penalty lost to being paid 1 $/kWh
    to import -- both batteries filled to capacity past max_soc_kwh. A
    negative price pays as much per kWh as a positive one costs, so it has
    to be dominated the same way. With no price at all (no periods, no
    other rate) the floor is the answer, not a TypeError (Mark Purcell's
    review of #2054).
    """
    rates = [
        float(np.max(np.abs(np.asarray(a, dtype=np.float64))))
        for a in (import_price, export_price)
        if len(a)
    ]
    rates += [abs(float(r)) for r in other_rates]
    return DEFAULT_SOFT_SOC_PENALTY_MULTIPLIER * max([*rates, 0.01])


# How close two periods' own real start times need to be to count as
# "the same real moment" for cross-solve alignment (proximal
# regularization, rate limiting). 1 second comfortably absorbs any
# floating-point drift from repeated `timedelta` addition in
# PeriodGrid.period_starts across many periods, while being far tighter
# than any real re-solve cadence this project would ever use (minutes,
# not seconds) -- so it can never accidentally align two genuinely
# different periods.
_ALIGNMENT_TOLERANCE: timedelta = timedelta(seconds=1)


@dataclass(frozen=True)
class SheddableLoadPlan:
    name: str
    served_kw: NDArray[np.float64]
    shed_kw: NDArray[np.float64]
    # nimbus issue #484: propagated straight through from the input
    # SheddableLoadConfig's own subentry_id -- see that field's own
    # docstring (elements.py) for why.
    subentry_id: str | None = None


@dataclass(frozen=True)
class AdequacyLoadPlan:
    """One adequacy load's own real result: how much power it was
    actually scheduled to draw each period, the real cumulative energy
    delivered by its own deadline, and (nimbus issue #477) how much of
    `target_kwh` went unmet -- `shortfall_kwh` is 0.0 whenever the
    target was genuinely reachable within `shortfall_price`'s own
    economics (the common case); nonzero means the LP found it cheaper
    to pay `shortfall_price` per kWh than to fully serve the load, which
    is a real, priced decision now (see AdequacyLoadConfig's own
    docstring) rather than the whole plan going infeasible the way it
    used to before #477.

    nimbus issue #482 (price-gated loads, e.g. a Bitcoin miner: "what
    did the miner earn over what its energy was worth"): `profit_
    horizon` is `sum((value_per_kwh[t] - lambda(t)) * power[t] *
    hours[t])` across the whole solve horizon, where lambda(t) is the
    real whole-system marginal cost of a kWh (the same power_balance_
    t{t} dual #613's own shadow_price already exposes). None (not 0.0)
    for a load with no `value_per_kwh` configured at all -- "profit" is
    meaningless without a value to measure it against, same "never
    fabricate a number that isn't real" posture as every other optional
    field here.

    nimbus issue #483 (sub-issue 7 of #476, "shadow costing per
    device" -- "what does each controllable load cost to run"):
    `marginal_cost` is `sum(lambda(t) * power[t] * hours[t])` -- the
    same lambda(t) `profit_horizon` above already reads, but WITHOUT
    subtracting any credited value, and computed unconditionally (never
    None) since it needs no `value_per_kwh` to mean something: it's the
    honest "what this device's own energy was worth at the switchboard
    when it ran" -- near zero on curtailed/surplus PV, real tariff value
    at peak, battery-discharge value overnight. Deliberately a SEPARATE
    field from `profit_horizon`, not a re-derivation of it -- a load
    with no `value_per_kwh` configured still has a real marginal cost,
    it just has no "profit" to compare that cost against.
    """

    name: str
    power_kw: NDArray[np.float64]
    delivered_by_deadline_kwh: float
    shortfall_kwh: float
    # nimbus issue #484: propagated straight through from the input
    # AdequacyLoadConfig's own subentry_id -- see that field's own
    # docstring (elements.py) for why.
    subentry_id: str | None = None
    # nimbus issue #482 -- see this class's own docstring above.
    profit_horizon: float | None = None
    # nimbus issue #483 -- see this class's own docstring above.
    marginal_cost: float = 0.0


@dataclass(frozen=True)
class GridSignals:
    """Grid-operator signals from HiGHS ranging (nimbus issue #491,
    Signals 2/7 of #489, built on #490's own ranging plumbing) -- real
    numbers a grid operator/aggregator/the household's own telemetry
    can use, distinct from the plan's own dispatch decision itself.

    `grid_import_headroom_kw[t]`/`_kwh`: how much MORE import this
    period could be forced at the SAME marginal price before the plan
    itself would change -- `LPResult.bound_headroom("grid_import_{t}").up`,
    i.e. real ranging, not a guess. Zero (not missing) whenever
    `grid_import_excess_kw[t] > 0` (nimbus issue #390) -- the capped
    `grid_import_{t}` variable is already pinned at its own bound in
    that case, which ranging reports correctly by construction; no
    special-casing needed here. `grid_export_headroom_kw`/`_kwh`
    likewise for export.

    `forced_import_cost[t]`/`forced_export_cost[t]`: what one more kWh
    of forced import/export would cost the plan, $/kWh --
    `reduced_costs["grid_import_{t}"] / hours[t]`. Unlike the headroom
    fields above this does NOT strictly need ranging (reduced costs
    are already computed on every optimal solve) -- gated on
    `ranging_valid` anyway for one uniform, simple contract across this
    whole dataclass (nimbus issue #491's own acceptance criterion:
    "All signals None... when ranging_valid is false"). This IS nimbus
    issue #493's own "shadow_envelope_import_price"/"export" (Signals
    4/7 of #489) once `grid.import_limit_kw`/`export_limit_kw` is a
    real per-period array -- the identical reduced-cost-on-the-bound
    formula #493 itself specifies, already delivered by this field with
    no new computation needed; #493 doesn't get its own separate
    shadow-price field. Sign convention verified directly the same way
    as the plain-scalar-limit case: NEGATIVE when relaxing that period's
    own envelope would be a net benefit (e.g. real curtailed solar
    surplus behind a tight export cap), not positive as an isolated
    reading of #493's own informal note might suggest -- see this
    file's own #491 commit history for the full sign-convention
    reasoning, which applies identically here.

    `flex_available_up_kw`/`down`: the household-level number an
    aggregator could actually call on -- today simply the plan-
    consistent import/export headroom above; nimbus issue #493's own
    "min'd with the envelope" refinement is real, honestly-scoped
    follow-up work, not yet built (there is no envelope to min against
    until #493 lands), so these two fields are a real, useful signal on
    their own already, just not the final envelope-aware version #489's
    own design calls for.

    `load_headroom_up_kwh[t]`/`load_headroom_down_kwh[t]` (nimbus issue
    #492, Signals 3/7 of #489): how much MORE (or less) total load this
    period could genuinely absorb before this period's own real-time
    price λ(t) (the `power_balance_t{t}` row's own dual, already
    published as `shadow_price`) would change -- straight from
    `LPResult.rhs_headroom("power_balance_t{t}")`, the exact same RHS-
    ranging mechanism HAEO #465 calls `range_up` to pick its own
    marginal dual per step. Verified directly: a real 5 kW load against
    a 50 kW import cap with a fully-pinned battery reports `up=45`
    (room to grow before the import cap itself would bind) and
    `down=5` (room to shrink before the balance would need to start
    exporting instead) -- both real, physically-grounded numbers, not
    guesses.

    The whole object is `None` on `Plan.grid_signals` whenever ranging
    wasn't valid for that solve (a non-optimal Plan, or -- not expected
    in practice, since build_plan() always requests ranging -- a HiGHS
    version/edge case where ranging itself came back invalid) --
    unambiguous "not available" for an array-shaped field, the same
    reasoning `duals`/`reduced_costs` already apply via an empty dict,
    adapted for numpy arrays (which can't hold a per-element "unknown"
    the same way a dict entry simply not existing can).
    """

    grid_import_headroom_kw: NDArray[np.float64]
    grid_import_headroom_kwh: NDArray[np.float64]
    grid_export_headroom_kw: NDArray[np.float64]
    grid_export_headroom_kwh: NDArray[np.float64]
    # nimbus issue #496: whether the headroom figure beside this is an ANSWER
    # or a NON-ANSWER. True means `LPResult.bound_headroom()` had no entry for
    # that variable, in which case `_headroom_up()` returns 0.0 and the
    # published figure means nothing -- read it as "unknown", not as "no room".
    #
    # Why this is not `Headroom.degenerate`, which already exists and which
    # `LoadSignals.degenerate[t]` already publishes: that flag is set when
    # EITHER side of the ranging interval is zero-width. That is right for
    # `LoadSignals`, which builds its band from `h.down` AND `h.up`. These
    # fields publish only the UP side, and a grid variable resting at its own
    # lower bound has `down_raw == 0` as a matter of course -- so `degenerate`
    # would read True on nearly every period, including ones where `up` is a
    # perfectly real band, and would distinguish nothing.
    #
    # The clamped-up-side case needs no flag at all: `_headroom_from()` maps
    # anything < 1e-9 to exactly 0.0, so a published `up` of 0.0 already says
    # "zero ranging width". Only the missing-entry case is invisible, because it
    # publishes the same 0.0 while meaning something entirely different. A zero
    # that means two things is not a measurement -- the same lesson as #937's
    # missing-vs-zero forecast and #1176/#1188's conflated reasons.
    #
    # What it settles on the reference household, measured 2026-09-27: export
    # headroom reached 19.069 kW while import headroom never left 0.0, with
    # `forced_import_cost` 0.5393 against `forced_export_cost` -0.0087. With
    # `grid_import_headroom_unranged` False, that 0.0 is a real answer -- import
    # pinned at a bound, which a nonzero reduced cost is exactly what looks like
    # -- so the asymmetry is correct rather than merely plausible. `forced_
    # import_cost` alone could not have told anyone that: reduced costs exist
    # without ranging and are gated on `ranging_valid` only for a uniform
    # contract across this dataclass.
    grid_import_headroom_unranged: NDArray[np.bool_]
    grid_export_headroom_unranged: NDArray[np.bool_]
    forced_import_cost: NDArray[np.float64]
    forced_export_cost: NDArray[np.float64]
    flex_available_up_kw: NDArray[np.float64]
    flex_available_down_kw: NDArray[np.float64]
    load_headroom_up_kwh: NDArray[np.float64]
    load_headroom_down_kwh: NDArray[np.float64]


@dataclass(frozen=True)
class BatterySignals:
    """One battery participant's own available-headroom signals (nimbus
    issue #491) -- name-matched against the same participant's own
    `BatteryPlan` entry (mirrors that class's own `name`-keyed
    precedent). Two figures per direction, deliberately both published
    side by side rather than picking one:

    `available_up_kw`/`available_down_kw` (PHYSICAL): `max_charge_kw -
    charge[t] + discharge[t]` and the discharge-side mirror -- how much
    this battery's own hardware envelope alone could still move,
    ignoring economics entirely. This is `nem-flex-telemetry`'s own
    existing `assets[].available_up_kw`/`down_kw` convention (#489's
    own research doc) -- always computable, never `None`, needs no
    ranging at all.

    `available_up_ranging_kw`/`available_down_ranging_kw` (PLAN-
    CONSISTENT): from `LPResult.bound_headroom()` on this battery's own
    `battery_charge_{name}_{t}`/`battery_discharge_{name}_{t}`
    variable -- how much more this specific direction the LP would
    actually accept at the SAME marginal price before the optimal
    basis changes. Always `<=` the physical figure (ranging headroom on
    one variable can never exceed that variable's own remaining
    physical bound, since HiGHS caps `col_bound_up` at the variable's
    own ub) -- equal only when nothing about the plan's own economics
    is the binding factor (clamped to it, #1985: HiGHS's own figure for
    a variable at its bound is not). `None` (the whole array) whenever ranging
    wasn't valid for that solve, same convention as `GridSignals`.
    """

    name: str
    available_up_kw: NDArray[np.float64]
    available_down_kw: NDArray[np.float64]
    available_up_ranging_kw: NDArray[np.float64] | None
    available_down_ranging_kw: NDArray[np.float64] | None


@dataclass(frozen=True)
class LoadSignals:
    """One sheddable or adequacy load's own per-period intent-band
    signal (nimbus issue #492, Signals 3/7 of #489 -- the second of
    that issue's two remaining pieces, alongside its own already-
    shipped switchboard headroom on `GridSignals.load_headroom_up_kwh`/
    `_down_kwh`). For every real period, whether the plan is genuinely
    INDIFFERENT to how much this specific load draws right now
    (`"UNLIMIT"`) or has a real economic reason to cap it at a specific
    figure (`"SET"`).

    Issue #492's own spec cites HAEO's `core/model/intent.py::
    compute_intent()` (HAEO issue #433) as prior art; that file does
    not exist in HAEO's current repo (checked directly via `gh api`
    before writing this, same "verify against the real source" standard
    #696 held itself to) -- this is a direct implementation of #492's
    own written spec, not a literal port of code that could be
    independently checked. Verified directly against #492's own two
    worked examples once building this surfaced a real subtlety the
    spec itself didn't anticipate -- see `_load_signal()`'s own
    docstring in `network.py` for the full finding: `LPResult.bound_
    headroom()`'s own ranging answers "how far could this variable's
    BOUND move before the optimal basis's qualitative STRUCTURE
    changes", not "how far could the value move while the objective
    stays flat" -- those coincide only when the variable is genuinely
    tied (reduced cost == 0). So classification here is driven by
    reduced cost first (the textbook basic/bound-pinned distinction),
    with the ranging band only used to size `UNLIMIT`'s own band; a
    `SET` load reports its own actual committed value as both band
    edges (an honest "limit", not a wider structural range that would
    mislead a reader).

    `intent[t]`: `"UNLIMIT"` when this period's own reduced cost is ~0
    (a genuinely free/basic variable -- indifferent to where in its
    range it sits) or the period's own ceiling is itself ~0 and the
    plan would genuinely take MORE of this load if it could (a
    negative reduced cost against a ~0 upper bound) -- either way,
    nothing meaningful to cap. `"SET"` otherwise.

    `band_min_kw[t]`/`band_max_kw[t]`: on `UNLIMIT`, the real
    structural ranging range (`x[t] -/+ headroom.down/.up` via
    `LPResult.bound_headroom()`, clamped to `[0, ub[t]]`) -- a genuine,
    meaningful "how far this could move" figure for a load the plan
    doesn't care about. On `SET`, both edges collapse to the load's
    own actual committed value -- its honest limit.

    `reduced_cost_per_kwh[t]`: `reduced_costs[var] / hours[t]` -- what
    one more kWh of this load, right now, would cost the plan. ~0 for
    a genuinely free variable (the `UNLIMIT` case); nonzero when
    pinned at a bound by a real cost preference (`SET`) -- same #662
    hours-scaling convention every other per-period $/kWh figure on
    this module already uses.

    `degenerate[t]`: True when `bound_headroom()` itself reported a
    zero-width tie on either side for this period (see `Headroom`'s
    own docstring) -- a real "no headroom right now" answer, not an
    artifact of one solve's own arbitrary tie-break. Independent of
    `intent` -- a `SET` load is typically also degenerate (pinned at a
    bound), but this field reports the ranging's own honest signal
    regardless of which branch produced the band above.

    The whole object is `None` on `Plan.load_signals` (the list itself,
    not a per-entry field) whenever ranging wasn't valid for that
    solve, same convention every other ranging-derived signal on this
    class already uses.
    """

    name: str
    band_min_kw: NDArray[np.float64]
    band_max_kw: NDArray[np.float64]
    reduced_cost_per_kwh: NDArray[np.float64]
    intent: list[str]
    degenerate: NDArray[np.bool_]


@dataclass(frozen=True)
class BatteryPlan:
    """One battery participant's own real result (nimbus issue #467) --
    mirrors AdequacyLoadPlan's own shape/precedent above. Plan's own
    top-level battery_charge_kw/battery_discharge_kw/battery_soc_kwh
    fields stay the SUMMED AGGREGATE across every entry here (zero
    change for any existing reader -- solver_writer.py, dashboard cards,
    quality_report.py/epr.py scoring); this is the per-participant
    breakdown, and what cross-solve stability (proximal/rate-limit,
    matched by `name` against a PREVIOUS Plan's own `batteries` list)
    reads from.
    """

    name: str
    charge_kw: NDArray[np.float64]
    discharge_kw: NDArray[np.float64]
    soc_kwh: NDArray[np.float64]


@dataclass(frozen=True)
class ThermalLoadPlan:
    """One thermal load's own real result (nimbus issue #774) -- mirrors
    BatteryPlan's own shape above (a per-period STATE trajectory plus its
    own driving decision variable), the closer template than
    AdequacyLoadPlan's own single power_kw array, since a thermal load has
    a genuine state variable (temperature) the way a battery has SoC and
    an adequacy load does not.

    `temperature_c` is the LP's own real solved trajectory -- for a
    `kind=thermal` load this is what load_run_state.py publishes as
    `plan_temperature_forecast` (replacing a separately-recomputed display
    projection, since re-deriving the same physics model a second time
    could only ever diverge from what the LP actually solved with).
    """

    name: str
    power_kw: NDArray[np.float64]
    temperature_c: NDArray[np.float64]
    subentry_id: str | None = None
    # nimbus issue #940: the two rates the LP was actually built with,
    # echoed straight off the ThermalLoadConfig rather than re-derived.
    #
    # A household could not previously see which rates drove a real
    # dispatch decision: `sensor.nimbus_<load>_commanded_state` published
    # the LEARNED values, which are `None` on every `kind=thermal` load
    # (#873), while the LP was scheduling on the 8.0/0.5 module defaults.
    # Two confident thermal calculations went wrong on #873 in one
    # afternoon for want of exactly this number.
    #
    # Echoed, deliberately, NOT recomputed at the publish site. The
    # three-way precedence (override / persisted-learned / module
    # default) lives in build_controllable_loads(); re-deriving it for
    # display is how solver_writer.py and apply_commanded_state_guard()
    # ended up with a duplicated period-index resolution that #582 then
    # had to fix twice. Same argument this class's own `temperature_c`
    # docstring above already makes one field over.
    heating_rate_c_per_kwh: float | None = None
    idle_decay_c_per_hour: float | None = None
    # Which of the three sources each rate came from -- they resolve
    # INDEPENDENTLY, so an override on heating with a fallback decay is a
    # legitimate combination and has to be reportable as one.
    # `None` means the caller did not record an origin, which is distinct
    # from "fallback": it is how every pre-#940 construction reads.
    heating_rate_origin: str | None = None
    idle_decay_origin: str | None = None


@dataclass(frozen=True)
class Plan:
    """The solver's full output for one solve. Every array is indexed by
    period, same length as the PeriodGrid it was built from. `status` is
    always checked by the caller before trusting anything else here --
    see LPResult's own docstring for why infeasible/unbounded are real,
    expected outcomes this dataclass has to represent honestly, not paper
    over with zeros.
    """

    status: str
    periods: PeriodGrid
    battery_charge_kw: NDArray[np.float64]
    battery_discharge_kw: NDArray[np.float64]
    battery_soc_kwh: NDArray[np.float64]
    # nimbus issue #390: the TOTAL real draw (the within-cap portion plus
    # whatever grid_import_excess_kw below had to cover) -- a caller reading
    # this field alone still sees the real, physically-accurate import
    # number even without knowing the excess mechanism exists at all.
    grid_import_kw: NDArray[np.float64]
    grid_export_kw: NDArray[np.float64]
    # How much of grid_export_kw[t] earned the two-tier export bonus (see
    # elements.py's own GridConfig.export_bonus_price docstring) --
    # always <= grid_export_kw[t] at every period, zero-filled whenever
    # the mechanism isn't active (the common case). Exposed as its own
    # field (not just folded into total_cost) specifically so a real
    # dashboard can show WHERE the real premium-rate volume actually
    # landed, not just the final dispatch numbers.
    export_bonus_kw: NDArray[np.float64]
    solar_used_kw: NDArray[np.float64]
    solar_curtailed_kw: NDArray[np.float64]
    sheddable_loads: list[SheddableLoadPlan]
    adequacy_loads: list[AdequacyLoadPlan]
    total_cost: float | None
    # nimbus issue #781: the real dollar total of every battery's own soft
    # min/max-SoC violation penalty (soft_soc_penalty_per_kwh * summed
    # underfill_kwh + overfill_kwh, across every battery and period) that
    # already contributes to total_cost above -- computed directly from
    # the same solved underfill/overfill variables and the same rate
    # actually used to cost them (see build_plan()'s own "soft_soc_
    # penalty_per_kwh" docstring section), so this can never drift from
    # the LP's own real number. Exists because this penalty is
    # deliberately LARGE ("dominant by construction" -- a bare $/kWh on
    # the state violation, not scaled by hours[t], see its own set_cost()
    # call site's comment) and, before this field existed, had NO
    # explicit line item anywhere: solver_writer.py's own cost_breakdown()
    # could only ever see it as part of its RESIDUAL `terminal_value_
    # credit` figure, misrepresenting a real "your battery sat below its
    # configured floor" penalty as if it were salvage/terminal value
    # earned. 0.0 whenever no battery is genuinely violating its own
    # soft floor/ceiling this cycle (the common case).
    soc_penalty_cost: float
    iterations: int
    # Shadow prices / binding-constraint diagnostics (2026-08-18), passed
    # straight through from LPResult -- see LPResult's own docstring for
    # what each means. Empty dicts (never populated) on a non-optimal
    # Plan, same "represent honestly, don't paper over" convention as
    # every other field here -- there's no meaningful shadow price for a
    # problem that was never actually solved.
    duals: dict[str, float] = field(default_factory=dict)
    reduced_costs: dict[str, float] = field(default_factory=dict)
    # nimbus #2684: the same duals, said per constraint and per participant
    # (see shadow_prices.py). `binding_constraints_now`: every constraint of
    # period 0 that carries a price, dearest first. `battery_stored_energy_
    # value`: each battery's own value of one more stored kWh, $/kWh, per
    # period, by battery name. Both empty on a plan that was not solved.
    binding_constraints_now: list[dict[str, Any]] = field(default_factory=list)
    battery_stored_energy_value: dict[str, list[float]] = field(default_factory=dict)
    # nimbus issue #356 (Mark Purcell): only ever populated (from LPResult's
    # own raw_status) when status == "error" -- HiGHS's own status name
    # (e.g. "Time limit reached"), so a caller can log/report the real
    # solver-level cause instead of treating "not optimal" as an
    # undifferentiated blob. None for every other status, including the
    # genuine "infeasible"/"unbounded" outcomes, which already have their
    # own unambiguous meaning and don't need a raw string to explain them.
    raw_status: str | None = None
    # nimbus issue #1179: whether THIS solve's calibration fell back to the
    # minimum blend weight (1e-12) -- mirrored straight off LPResult's own
    # field of the same name, same posture as raw_status above. Diagnostic
    # only; nothing branches on it. See LPResult for why it exists: the
    # 2026-09-20 episode left 44 blend warnings and 153 solve failures
    # joinable only by timestamp-second, which is what stopped the
    # blend-collapse hypothesis being either confirmed or dismissed.
    calibration_min_weight_fallback: bool = False
    # nimbus issue #1179, second half: WHY that fallback fired, mirroring
    # LPResult's field of the same name. The distinction is the whole point --
    # "probe_not_optimal" means the model was already failing before a weight
    # was chosen, so the fallback is a SYMPTOM; "cost_not_preserved" means both
    # probes solved and no weight held the primary cost, which is the only case
    # where #1179's original "1e-12 breaks HiGHS" hypothesis is available at
    # all. Diagnostic only; nothing branches on it.
    calibration_fallback_reason: str | None = None
    # nimbus issue #1291 (Mark Purcell, IV&V #1289): the weight the
    # calibrator actually settled on, mirroring `LPResult`'s field of the
    # same name. #1179 added it to LPResult and threaded it through
    # solver/lp.py, but no Plan carried it -- so the value existed and
    # nothing downstream could read it. Its own stated purpose ("a field you
    # read rather than an alignment you infer") needed this hop to be true.
    #
    # Carried on SUCCESS as well as failure, for the same reason
    # `calibration_min_weight_fallback` is: without the healthy-cycle base
    # rate, "the failures took the fallback" is unfalsifiable. Diagnostic
    # only; nothing branches on it.
    calibration_weight_used: float | None = None
    # nimbus issue #1179: HiGHS's own `getInfo()` numbers off a failed
    # terminal solve, mirroring `LPResult.highs_info` -- see that field for
    # the full argument. Empty dict on every status but "error", so a
    # populated dict always means "this cycle failed and here is what HiGHS
    # said". Diagnostic only; nothing branches on it.
    highs_info: dict[str, float] = field(default_factory=dict)
    # nimbus issue #1179: the MPS path the failing model was written to, or
    # None. Mirrors `LPResult.failing_model_path`. Diagnostic only.
    failing_model_path: str | None = None
    # nimbus issue #390: how much of grid_import_kw above came from the
    # penalized excess-import slack, i.e. real draw the configured
    # `import_limit_kw` couldn't cover on its own. Zero at every period on
    # any normal solve -- a nonzero value here is itself the health signal:
    # the LP had to blow the configured cap for real to keep the plan
    # feasible at all, worth surfacing on a dashboard even when the plan
    # still came back optimal overall. Defaulted (unlike the arrays above)
    # so the handful of tests constructing a Plan directly don't all need
    # updating for a field that's purely diagnostic.
    grid_import_excess_kw: NDArray[np.float64] = field(
        default_factory=lambda: np.zeros(0)
    )
    # nimbus issue #238 / #1535: True when the first solve had opposing grid
    # or battery flows in one period and this plan is the re-solve with a
    # direction binary per period per participant (see `build_plan()`).
    direction_exclusivity_enforced: bool = False
    # nimbus issue #1751: what `build_plan()`'s direction check did, and how
    # many direction pairs (a period's grid, or one battery in a period) are
    # still two-way in this plan. One of:
    #   "not_checked"   the first solve was not optimal, so it was not checked
    #   "not_needed"    the first solve was already one-way
    #   "enforced"      a direction-exclusive re-solve made it one-way
    #   "declined"      a re-solve came back non-optimal, so the plan kept is
    #                   the last optimal one, which is still two-way
    #   "still_two_way" every re-solve was optimal and pairs are still two-way
    direction_exclusivity: str = "not_checked"
    direction_two_way_pairs: int = 0
    # What the rule for a change of mode in period 0 did on this solve
    # (solver_plan.period0_mode_gate). One of "off", "no_previous",
    # "same_mode" (the mode running: no change), "self_consume" (back to the
    # default) and "left_forced" (an import or export ended): both published
    # at once; "blocked" (a period-0 commitment rules staying out), "floor"
    # (staying would take the battery to its floor), "switched" (the change
    # earns the Mode Change Minimum Gain or more) and "kept" (it earns less:
    # this is the plan that stays). `period0_hysteresis_delta` is what the
    # change earns over its dwell, $ (the staying plan's cost less the
    # changing plan's).
    period0_hysteresis: str = "off"
    # The mode each period means for the site (solver_plan.site_modes:
    # self_consume / hold / export / import), set by the assembly once the
    # plan to publish is chosen. () on a Plan built without it.
    site_modes: tuple[str, ...] = ()
    period0_hysteresis_delta: float | None = None
    # nimbus #1654 step 1 (3 Dec 2026): whether period 0's Hold while
    # importing pays -- "not_holding", "pays", "self_consume" (it doesn't),
    # "floor" (the battery would reach its Min SoC or
    # reserve covering the import: hold), "no_check" (the re-solve failed).
    # A record: it changes nothing published.
    # `period0_hold_check_delta` is covering-the-import minus holding, $.
    period0_hold_check: str = "not_holding"
    period0_hold_check_delta: float | None = None
    # A participant's (an EV's) period-0 keep rule (solver_plan.
    # period0_participant_hysteresis; a tester's car, 12 Dec 2026): per
    # participant name, "kept" (its previous setting kept: stopping it saved
    # no more than the margin), "switched", or "failed" (the pinned re-solve
    # did not solve, or did not hold it). {} when the plan stops none.
    participant_hysteresis: dict = field(default_factory=dict)
    # nimbus issue #788 (Mark Purcell, real live finding: a ~$34 credit
    # leaking into terminal_value_credit that #781's own soc_penalty fix
    # didn't touch). Root cause: grid_import_excess[t]'s own LP cost is
    # `(effective_import_price[t] + import_excess_penalty_rate) * hours[t]`
    # (see this function's own "#390: grid_import_excess[t]'s own penalty
    # rate" comment), but solver_writer.py's own published `net_cost` per
    # period only ever prices the COMBINED grid_import_kw (which already
    # folds grid_import_excess_kw in, see that field's own docstring) at
    # the plain `effective_import_price[t]` rate -- the
    # `import_excess_penalty_rate` markup itself was never priced
    # anywhere else in the published breakdown, so it fell entirely into
    # the RESIDUAL terminal_value_credit, exactly the same misattribution
    # class #781 already fixed for soc_penalty. Computed directly from
    # the same `import_excess_penalty_rate` local and the same solved
    # `grid_import_excess` variables actually used to cost them (see this
    # function's own construction site below) -- can never drift from the
    # LP's own real number, same guarantee soc_penalty_cost already has.
    # 0.0 whenever the excess release valve was never needed this cycle
    # (the common case) or on a Plan built before this field existed.
    grid_import_excess_penalty_cost: float = 0.0
    # Household, 20 Oct 2026: the export floor's penalty in $ (GridConfig.
    # export_floor_price). Part of total_cost, never of grid_net; the
    # published plan cost leaves it out and publishes it on its own. 0.0 with
    # the floor off, and never charged on a committed (P2P) export.
    export_floor_penalty_cost: float = 0.0
    # What the plan's curtailment cost it, in $ (`solar_curtailment_rates`:
    # solar held back is energy lost, so it is not free). Part of total_cost;
    # the published plan cost leaves it out, like the export floor's penalty,
    # because it is a preference the plan pays and not money. The kW held back
    # per period is `solar_curtailed_kw`. 0.0 on a Plan built before this.
    solar_curtailment_cost: float = 0.0
    # Per period, why the plan holds solar back (`solar_curtailment_reasons`):
    # the grid side (export_limit, export_price, export_floor, other) and the
    # battery side (full, charging_at_limit, has_room); None where it curtails
    # nothing. Empty on a Plan built before this.
    solar_curtailment_reason: tuple[str | None, ...] = ()
    solar_curtailment_battery: tuple[str | None, ...] = ()
    # nimbus issue #1480: the dollar total of the #731 round-trip-loss
    # tie-breaker (`charge_loss_cost`/`discharge_loss_cost`, capped at
    # MIN_CHARGE_DISCHARGE_COST_SPREAD per kWh) actually carried by this
    # plan's solved charge/discharge. Anti-wash-trade FRICTION, not money:
    # the efficiency loss it stands in for is already physically in the
    # trajectory's energy flows, which is why the scorer's evaluator
    # rightly excludes it -- and why, measured on a real day, it WAS the
    # whole of `j_star_path_delta` ($1.838 of $1.8388). Computed from the
    # same per-period rates and solved variables that priced it, so it
    # cannot drift from the LP's own number. 0.0 on a Plan built before
    # this field existed.
    battery_loss_tiebreak_cost: float = 0.0
    # nimbus issue #1480: the dollar total of the #692 battery
    # charge-earliness tie-break (`battery_charge_earliness_budget_kw`) this
    # plan's solved charging carried on the PRIMARY objective -- the other
    # LP-only term measured inside `j_star_path_delta` ($0.21 of $1.84 on a
    # real day). Also a tie-break, not money. 0.0 when it sat on the
    # secondary channel (not part of total_cost) or on an older Plan.
    battery_charge_earliness_cost: float = 0.0
    # 2026-09-07, direct household ask: the risk-aversion sliders
    # (mechanism 3, this module's own docstring) had no visible way to
    # confirm they were doing anything -- "moved slider, nothing
    # happened" is genuinely ambiguous between "the mechanism is a
    # no-op right now because the underlying forecast band is ~zero-width
    # at this moment" and "the slider itself is broken", and nothing on
    # any dashboard could tell the two apart. These three expose the
    # values _risk_adjusted()/_risk_adjusted_one_sided() actually fed
    # the LP, straight from the same locals the LP itself used -- can
    # never drift from what actually ran, unlike a caller re-deriving
    # them separately. Empty (default) on any Plan built before this
    # field existed or constructed directly by a test.
    effective_solar_kw: NDArray[np.float64] = field(default_factory=lambda: np.zeros(0))
    effective_import_price: NDArray[np.float64] = field(
        default_factory=lambda: np.zeros(0)
    )
    effective_export_price: NDArray[np.float64] = field(
        default_factory=lambda: np.zeros(0)
    )
    # nimbus issue #467: per-participant breakdown -- see BatteryPlan's
    # own docstring. Empty (default) on any Plan built before this field
    # existed, constructed directly by a test, or reconstructed from a
    # persisted state file whose own schema predates this field (see
    # solver_writer.py's own load_previous_plan()) -- cross-solve
    # stability simply finds no matching name in that case and treats
    # that battery as if this were the very first solve ever, the same
    # graceful "nothing to align against" fallback _align_previous_
    # periods() already uses.
    batteries: list[BatteryPlan] = field(default_factory=list)
    # nimbus issue #774: per-thermal-load breakdown -- see ThermalLoadPlan's
    # own docstring. Empty (default) on any Plan built before this field
    # existed, constructed directly by a test, or with no thermal_loads
    # configured this solve (the common case for every household that
    # hasn't migrated a load to kind=thermal yet).
    thermal_loads: list[ThermalLoadPlan] = field(default_factory=list)
    # nimbus issue #774/#477: names of every thermal load whose own HARD
    # temperature-deadline guarantee had to be relaxed to the old soft
    # shortfall-price shape this solve, because the first, hard-constrained
    # solve came back infeasible -- see build_plan()'s own "infeasibility
    # fallback" docstring section. Empty (the common case) whenever every
    # thermal load's own hard guarantee was genuinely reachable. Populated
    # ONLY by the public build_plan() wrapper's own retry -- never set by
    # a single internal solve on its own, so this field can never disagree
    # with whether a real relaxation actually happened.
    thermal_guarantee_relaxed: list[str] = field(default_factory=list)
    # Battery name -> kWh still short of its departure target at the
    # deadline, for every battery whose target was physically unreachable
    # this solve (see the departure-deadline block in _build_plan_once()).
    # Such a target is soft for that solve so the rest of the plan still
    # solves; this says how far short the plan lands. Empty (the normal
    # case) when every departure target is reachable and therefore hard.
    departure_target_shortfall_kwh: dict[str, float] = field(default_factory=dict)
    # A committed P2P block the battery cannot deliver in full (a tester,
    # 5 Dec 2026; build_plan()'s short-block pass). `p2p_block_short_kw[t]`
    # is how far period t's export is below its committed rate, 0.0
    # everywhere else. `p2p_block_short_mode[t]` is True for every period of
    # a block being delivered that way (from its start, at its real cost):
    # the next solve reads it from `previous_plan` so a block under way
    # stays in that mode to its end. Both all-zero on a plan whose blocks
    # are met, empty on a Plan built without them.
    p2p_block_short_kw: NDArray[np.float64] = field(
        default_factory=lambda: np.zeros(0, dtype=np.float64)
    )
    p2p_block_short_mode: NDArray[np.bool_] = field(
        default_factory=lambda: np.zeros(0, dtype=np.bool_)
    )
    # nimbus issue #491: see GridSignals'/BatterySignals' own docstrings.
    # None/empty (the default) on any Plan built before these fields
    # existed, constructed directly by a test, non-optimal, or reached
    # from a solve where ranging itself wasn't valid -- same "represent
    # honestly, no fabricated data" posture as every other diagnostic
    # field on this class.
    grid_signals: GridSignals | None = None
    battery_signals: list[BatterySignals] = field(default_factory=list)
    # nimbus issue #492 (Signals 3/7 of #489): see LoadSignals' own
    # docstring. Same empty-default/honest-absence convention as
    # battery_signals above -- one entry per sheddable/adequacy load,
    # empty whenever ranging wasn't valid or no such loads exist.
    load_signals: list[LoadSignals] = field(default_factory=list)
    # nimbus issue #494 (Signals 5/7 of #489): a period-0 demand-response
    # offer ladder -- several (price, kW) steps swept via LPResult.
    # sweep_cost(), not just one (band_min, band_max) at the current
    # price. None (the default) whenever `compute_offer_curve=False`
    # (the common case -- see build_plan()'s own parameter docstring),
    # the plan is non-optimal, or the sweep otherwise wasn't run -- same
    # "represent honestly, no fabricated data" posture as grid_signals
    # above. Each list is sorted ascending by price when populated;
    # `import`'s own kW values are non-increasing in price (a real LP
    # sensitivity property -- raising a variable's own cost coefficient
    # can only keep its optimal value the same or push it down, never
    # up), `export`'s mirror that (non-decreasing, since a HIGHER export
    # price makes exporting more attractive).
    offer_curve_import: list[tuple[float, float]] | None = None
    offer_curve_export: list[tuple[float, float]] | None = None
    # nimbus issue #676: the exact price interval each offer-curve step's
    # own kW value holds for, straight from LPResult.sweep_cost_with_
    # ranging()'s own per-step HiGHS ranging -- not a bracket inferred
    # from neighbouring sample points. Same length and index order as
    # offer_curve_import/export when populated; each entry is
    # (price_lower, price_upper) in real $/kWh (already converted from
    # the LP's own raw per-period cost-coefficient units the same way
    # nimbus issue #662 established for the plain per-period dual), or
    # `None` for a step where ranging itself came back invalid. `None`
    # (the whole list, not per-entry) whenever offer_curve_import/export
    # itself is `None` -- same "represent honestly, no fabricated data"
    # posture as every other diagnostic field on this class.
    offer_curve_import_ranging: list[tuple[float, float] | None] | None = None
    offer_curve_export_ranging: list[tuple[float, float] | None] | None = None
    # How long the sweep itself took (nimbus issue #494's own "total sweep
    # time logged and under 0.5s on the reference grid" acceptance
    # criterion) -- same None-when-not-computed convention as the two
    # curve fields above.
    offer_curve_sweep_seconds: float | None = None
    # #2121: a deferred sweep (`compute_offer_curve="deferred"`) still to run;
    # `complete_offer_curve()` runs it and fills the five fields above.
    offer_curve_deferred: Callable[[], dict[str, Any]] | None = field(
        default=None, repr=False, compare=False
    )
    # nimbus #2127: when the plan is infeasible, the settings that each, on
    # their own, make a plan possible when relaxed (`solver_plan.
    # infeasible_causes()`); an empty tuple when none alone does; None when
    # not diagnosed.
    infeasible_causes: tuple[str, ...] | None = None

    @property
    def is_optimal(self) -> bool:
        return self.status == "optimal"

    @property
    def solver_failed(self) -> bool:
        """True only for status == "error" -- the solver itself gave up
        (limit hit, internal error) without ever determining whether a
        feasible dispatch exists. See `raw_status` above for HiGHS's own
        reason, and lp.py's own status docstring (nimbus issue #356) for
        why this is a genuinely different thing from "infeasible".

        Deliberately NOT `not is_optimal`. "infeasible" and "unbounded"
        are real ANSWERS about the model: HiGHS proved something about
        it, and a consumer is entitled to act on that (and to show it to
        a household). "error" is the absence of an answer, so a
        consumer that would otherwise treat an all-zero Plan as a real
        decision -- solver_writer.publish_plan() is the one that matters
        (nimbus issue #757) -- can single that case out without
        re-deriving the status taxonomy at each call site.
        """
        return self.status == "error"

    @property
    def import_cap_breach_kwh(self) -> float:
        """Total real energy this plan drew above `import_limit_kw`, summed
        across the whole horizon. 0.0 whenever grid_import_excess_kw is
        empty (a Plan built before this field existed) or all-zero (the
        normal case)."""
        if self.grid_import_excess_kw.size == 0:
            return 0.0
        return float(np.sum(self.grid_import_excess_kw * self.periods.hours))


def _align_previous_periods(
    periods: PeriodGrid, previous_plan: Plan | None
) -> dict[int, int]:
    """Map new-grid period index -> previous_plan period index: the OLD
    period whose own real [start, start+hours) interval CONTAINS the new
    period's start time (within _ALIGNMENT_TOLERANCE at either edge).
    Always returns a (possibly empty) dict, never None -- an empty dict
    is the single, uniform "nothing to align against" case, covering
    every one of: no previous_plan given, either grid lacking a real
    `start` anchor, a non-optimal previous_plan (see Plan.is_optimal --
    its arrays are meaningless zero-fills, not real previous decisions
    worth stabilizing toward), or the two horizons genuinely not
    overlapping in real time at all (e.g. the very first solve ever).
    Every downstream caller (proximal regularization, rate limiting)
    treats an empty dict identically to "this mechanism is off" -- no
    separate None-handling needed anywhere else in this file.

    nimbus issue #635 (Mark Purcell, real repro captured from two
    consecutive live plans): this used to require the new period's own
    start to match an old period's start EXACTLY (within tolerance) --
    correct whenever both grids share the same period width, but a
    mid-slot solve (triggered by a second price source updating ~1
    minute after the phase-locked cron -- see #633) builds tier-0
    1-minute periods (e.g. 17:26, 17:27, 17:28, 17:29) that don't start
    at any boundary the previous, cron-triggered plan's own 5-minute
    grid (17:25, 17:30, ...) ever used. Those periods got NO alignment
    entry at all -- proximal regularization (the mechanism that tethers
    a new solve to what the previous one committed to) was silently OFF
    for exactly them, and with the evening's near-zero economic
    difference between exporting a little or a lot, the LP was free to
    park an arbitrary vertex at the hard power limit for that one
    isolated minute, which publish_plan() then published as the live
    setpoint. Real captured evidence: four such untethered 1-minute
    periods read 25.0 kW (the fleet's own export limit) while the
    previous plan's overlapping 5-minute period had called for 17.9 kW.

    Fix: a new period aligns to whichever old period's own real time
    interval it falls inside, not just an old period starting at the
    exact same instant -- a 1-minute period at 17:26 now correctly
    tethers to the old plan's 17:25-17:30 period's own value, the same
    stabilizing pressure every boundary-aligned period already gets.
    When both grids share the same period width (the common case, no
    mid-slot solve involved), interval-containment and exact-start-match
    are the same test by construction (every period start is itself an
    interval boundary) -- this is a strict generalization, not a
    behavior change, for that case.

    nimbus issue #356 (Mark Purcell), item 4: this is still the same
    O(n+m) two-pointer merge introduced then, not a regression back to
    the original O(n*m) nested loop -- both `new_starts` and `old_starts`
    are guaranteed monotonically increasing (PeriodGrid rejects any
    non-positive period duration, and `period_starts` is a running
    cumulative sum), so the OLD index whose interval could contain a
    LATER new period can never be earlier than the old index that
    contained an earlier new period -- `old_idx` only ever advances past
    an old period once its own END has passed the new period's start.
    """
    if previous_plan is None or not previous_plan.is_optimal:
        return {}
    new_starts = periods.period_starts
    old_starts = previous_plan.periods.period_starts
    if new_starts is None or old_starts is None:
        return {}
    old_hours = previous_plan.periods.hours
    mapping: dict[int, int] = {}
    old_idx = 0
    n_old = len(old_starts)

    def _old_end(idx: int) -> datetime:
        return old_starts[idx] + timedelta(hours=float(old_hours[idx]))

    for new_idx, new_t in enumerate(new_starts):
        while old_idx < n_old - 1 and _old_end(old_idx) <= new_t + _ALIGNMENT_TOLERANCE:
            old_idx += 1
        if (
            old_starts[old_idx] - _ALIGNMENT_TOLERANCE
            <= new_t
            < _old_end(old_idx) + _ALIGNMENT_TOLERANCE
        ):
            mapping[new_idx] = old_idx
    return mapping


def _risk_adjusted(
    forecast_kw: NDArray[np.float64],
    lower_kw: NDArray[np.float64] | None,
    upper_kw: NDArray[np.float64] | None,
    risk_aversion: float,
    *,
    conservative: str,
) -> NDArray[np.float64]:
    """Blend a point forecast toward its own pessimistic confidence bound,
    proportional to both the band's real width and `risk_aversion`. See
    this module's own docstring, mechanism 3, for the full reasoning.
    `conservative` is "upper" (loads -- pessimistic means MORE demand) or
    "lower" (solar -- pessimistic means LESS supply). Returns
    `forecast_kw` completely unchanged when no band is present or
    risk_aversion is exactly 0.0 -- this is what keeps every caller that
    doesn't use this mechanism byte-identical to before it existed.
    """
    if lower_kw is None or upper_kw is None or risk_aversion <= 0.0:
        return forecast_kw
    if conservative == "upper":
        return forecast_kw + risk_aversion * np.maximum(0.0, upper_kw - forecast_kw)
    return forecast_kw - risk_aversion * np.maximum(0.0, forecast_kw - lower_kw)


# Household, 20 Oct 2026: what an exported kWh is still worth to the plan
# below the export floor ($/kWh). Small, so storing the energy wins whenever
# the battery has room; above zero, so with a full battery exporting still
# beats curtailing (which earns nothing).
EXPORT_FLOOR_RESIDUAL_VALUE = 0.001

# Solar held back is energy lost, so curtailing is not free in the plan
# (6 Dec 2026). A curtailed kWh costs this much, $/kWh: above the
# battery's own cycle costs, so the plan holds charging for the hours that
# would otherwise be curtailed, runs flexible loads there and sells a little
# earlier to make room...
SOLAR_CURTAILMENT_COST = 0.02
# ...but never as much as exporting it would cost. In a period with a negative
# export price the cost stays this far under the price's size, so the plan
# still curtails there and does not export at a loss to avoid it.
SOLAR_CURTAILMENT_UNDER_EXPORT = 0.0005


def solar_curtailment_rates(
    effective_export_price: NDArray[np.float64],
) -> NDArray[np.float64]:
    """Per-period $/kWh a curtailed kWh costs the plan: `SOLAR_CURTAILMENT_COST`,
    capped just under the size of that period's negative export price.

    Measured on a day the forecast predicts curtailment (80 kWh of solar, a
    13.5 kWh battery, a 5 kW export limit, negative prices 10:00-15:00, a pool
    free to run all day): free, the plan charged early and curtailed 27.7 kWh;
    from about 1 c it held the charging for the negative hours, sold 2.9 kWh
    early and curtailed 5.5 to 6.9 kWh less, for the same grid money; at 10 c,
    above the negative price, it exported 20.8 kWh at a loss to avoid
    curtailing. 0.2 c, under the battery's cycle costs, moved nothing.

    Never a large flat penalty. Measured with one ($20/kWh) under a binding
    export limit: the plan cycled the battery to burn the surplus in
    round-trip losses, because any loss was cheaper than the penalty."""
    price = np.asarray(effective_export_price, dtype=np.float64)
    under_export = np.maximum(-price - SOLAR_CURTAILMENT_UNDER_EXPORT, 0.0)
    return np.where(
        price < 0.0,
        np.minimum(SOLAR_CURTAILMENT_COST, under_export),
        SOLAR_CURTAILMENT_COST,
    ).astype(np.float64)


# Why a period's solar is held back, read off the solved plan (what was at its
# limit), never worked out afterwards from prices alone. The grid side: the
# export was at its limit, or exporting did not pay (a negative price, or one
# under the export floor)...
CURTAILED_EXPORT_LIMIT = "export_limit"
CURTAILED_EXPORT_PRICE = "export_price"
CURTAILED_EXPORT_FLOOR = "export_floor"
CURTAILED_OTHER = "other"
# ...and the battery side: every battery was full, or one with room was
# charging at its limit, or the plan left room unused.
CURTAILED_BATTERY_FULL = "full"
CURTAILED_BATTERY_CHARGE_LIMIT = "charging_at_limit"
CURTAILED_BATTERY_HAS_ROOM = "has_room"
# Under this, a period is not curtailing (kW).
CURTAILED_MIN_KW = 0.005


def solar_curtailment_reasons(
    *,
    curtailed_kw: NDArray[np.float64],
    export_kw: NDArray[np.float64],
    export_limit_kw: NDArray[np.float64],
    export_price: NDArray[np.float64],
    export_floor_price: float | None,
    batteries: list[tuple[NDArray[np.float64], NDArray[np.float64], float, float]],
) -> tuple[tuple[str | None, ...], tuple[str | None, ...]]:
    """Per period, why solar is held back: (the grid side, the battery side),
    each None where the plan curtails nothing.

    `batteries` is one (charge_kw, soc_kwh after the period, max_charge_kw,
    max_soc_kwh) per battery the plan may charge."""
    tol = 1e-4
    grid_side: list[str | None] = []
    battery_side: list[str | None] = []
    for t in range(len(curtailed_kw)):
        if float(curtailed_kw[t]) <= CURTAILED_MIN_KW:
            grid_side.append(None)
            battery_side.append(None)
            continue
        price = float(export_price[t])
        if float(export_kw[t]) >= float(export_limit_kw[t]) - tol:
            grid_side.append(CURTAILED_EXPORT_LIMIT)
        elif price < 0.0:
            grid_side.append(CURTAILED_EXPORT_PRICE)
        elif export_floor_price and price < float(export_floor_price):
            grid_side.append(CURTAILED_EXPORT_FLOOR)
        else:
            grid_side.append(CURTAILED_OTHER)
        with_room = [
            (charge, cap)
            for charge, soc, cap, full in batteries
            if float(soc[t]) < full - 1e-3
        ]
        if not with_room:
            battery_side.append(CURTAILED_BATTERY_FULL)
        elif any(float(charge[t]) >= cap - tol for charge, cap in with_room):
            battery_side.append(CURTAILED_BATTERY_CHARGE_LIMIT)
        else:
            battery_side.append(CURTAILED_BATTERY_HAS_ROOM)
    return tuple(grid_side), tuple(battery_side)


def solar_clip_bound(
    can_curtail: bool, solar_kw: float, export_limit_kw: float
) -> float:
    """The most solar a period may hold back (kW). A site that can curtail:
    all of it. One that can't (curtailment step 2, 10 Dec 2026): only what is
    above its export limit, which the inverter clips by itself; with no limit,
    nothing.

    The plan's other rule for such a site (`solar_clip_needs_export_t*`) is
    linear: holding back a share of this bound needs at least that share of
    the export limit going out. It is the closest a linear plan gets to "only
    while the export runs at its limit" without a yes/no variable per period.
    """
    if can_curtail:
        return float("inf")
    if not np.isfinite(export_limit_kw) or export_limit_kw <= 0.0:
        return 0.0 if not np.isfinite(export_limit_kw) else max(0.0, solar_kw)
    return max(0.0, solar_kw - export_limit_kw)


def solar_outlet_pinned(
    grid: GridConfig, n: int, spike_override_at_t0: bool
) -> NDArray[np.bool_]:
    """Periods where the plan itself fixes what leaves the site, so spare solar
    may have no way out: a committed export (a P2P block, a committed 0 too)
    pins the export and stops the home battery charging, and a price-spike
    override pins the battery's discharge in period 0. `solar_clip_bound` does
    not apply there: with it, a sunny block had no solution at all, and the
    block was dropped. The plan counts such solar as held back, at its price,
    whether or not the site can curtail (on a site that can't, the inverter
    sends it out on top of the block).
    """
    out = np.zeros(n, dtype=np.bool_)
    if grid.fixed_export_kw is not None:
        fixed = np.asarray(grid.fixed_export_kw, dtype=np.float64)[:n]
        out[: len(fixed)] = ~np.isnan(fixed)
    if spike_override_at_t0 and n:
        out[0] = True
    return out


def export_floor_penalty_rates(
    effective_export_price: NDArray[np.float64], floor: float
) -> NDArray[np.float64]:
    """Per-period $/kWh taken off an exported kWh's value by the export floor
    (GridConfig.export_floor_price): below the floor, everything above
    `EXPORT_FLOOR_RESIDUAL_VALUE`, so the kWh is worth that residual; zero at
    or above the floor, at or below the residual (a negative price is already
    a reason not to export), and everywhere with the floor off."""
    price = np.asarray(effective_export_price, dtype=np.float64)
    if floor <= 0:
        return np.zeros_like(price)
    return np.where(
        price < floor,
        np.maximum(price - EXPORT_FLOOR_RESIDUAL_VALUE, 0.0),
        0.0,
    ).astype(np.float64)


def _risk_adjusted_one_sided(
    forecast: NDArray[np.float64],
    bound: NDArray[np.float64] | None,
    risk_aversion: float,
    *,
    direction: str,
) -> NDArray[np.float64]:
    """Same blending as _risk_adjusted() above, but for a value that only
    ever has ONE meaningful pessimistic side (price -- "could be higher
    than forecast" for a buyer, "could be lower than forecast" for a
    seller), not a genuine lower+upper pair. _risk_adjusted() requires
    BOTH bounds to be non-None even though only one is ever used per
    call site; that's fine for solar/load (a real band naturally has
    both sides) but awkward here, so this is a clean, dedicated,
    single-bound version instead of forcing a dummy value into the
    unused side. `direction` is "up" (import price -- pessimistic means
    MORE expensive) or "down" (export price -- pessimistic means LESS
    revenue). Returns `forecast` completely unchanged when no bound is
    given or risk_aversion is exactly 0.0 -- same no-op guarantee as
    _risk_adjusted().
    """
    if bound is None or risk_aversion <= 0.0:
        return forecast
    if direction == "up":
        return forecast + risk_aversion * np.maximum(0.0, bound - forecast)
    return forecast - risk_aversion * np.maximum(0.0, forecast - bound)


def _raw_price_for_adjusted(
    adjusted: float,
    raw: float,
    bound: NDArray[np.float64] | None,
    risk_aversion: float,
    *,
    direction: str,
) -> float:
    """The raw period-0 price whose `_risk_adjusted_one_sided()` value is
    `adjusted` (nimbus #1990, Mark Purcell's #1993 review): the inverse of
    `raw + a * max(0, bound - raw)` ("up") or `raw - a * max(0, raw - bound)`
    ("down") at period 0. With no band, a zero aversion, or `adjusted` on
    the far side of the bound, it is `adjusted` itself. At an aversion of 1
    every raw price on the near side adjusts to the bound, so none is THE
    raw price; the plan's own `raw` is kept."""
    if bound is None or risk_aversion <= 0.0 or not len(bound):
        return adjusted
    b = float(bound[0])
    tol = 1e-12 * max(1.0, abs(b))
    if risk_aversion >= 1.0:
        at_or_inside = adjusted <= b + tol if direction == "up" else adjusted >= b - tol
        return raw if at_or_inside else adjusted
    if (direction == "up" and adjusted >= b) or (direction == "down" and adjusted <= b):
        return adjusted
    return (adjusted - risk_aversion * b) / (1.0 - risk_aversion)


def _anchor_source(new_idx: int, old_idx: int) -> int:
    """Which previous-plan period anchors new period `new_idx` (nimbus #1576).

    Every period anchors to the old period whose interval CONTAINS its start
    (`_align_previous_periods`, #635) -- the old plan's statement about that
    moment. Except period 0, which is the only period that becomes a live
    command: it anchors to the old plan's period 0, the setpoint actually
    DISPATCHED one solve ago. A solve lands ~15 s after the previous one, so
    once a minute boundary has passed, containment pointed period 0 at old
    period 1 -- in the tiered grid often a 5- or 30-minute period with a very
    different value. Measured on devhub, 2 Oct 2026 (#1417): the anchor
    targeted old[1] in 11 of 18 dispatch crossings, a median 3.19 kW and up
    to 37.72 kW away from what was dispatched, while holding the dispatched
    value was free (objective change 0.0) at the worst crossing.

    Only while the previous solve is recent (period 0 still inside old
    period 0 or 1): an older plan's period 0 is long past and no longer what
    the hardware is doing, so containment stays the rule there.
    """
    return 0 if new_idx == 0 and old_idx <= 1 else old_idx


def _add_proximal_penalty(
    p: LPProblem,
    var_names: list[str],
    family: str,
    alignment: dict[int, int],
    previous_values: NDArray[np.float64] | None,
    proximal_weight: float,
    *,
    use_secondary: bool = False,
    free_increase: bool = False,
    free_decrease: bool = False,
) -> None:
    """Add the L1-linearized deviation penalty (mechanism 1, this
    module's own docstring) for one dispatch-variable family across every
    aligned period. No-op (adds nothing) when `alignment` is empty,
    `previous_values` is None, or `proximal_weight` is exactly 0.0 -- the
    common "mechanism not in use" case costs nothing extra in the built
    LP, not even unused variables. (`alignment` is guaranteed empty by
    `_align_previous_periods` whenever `previous_values` would be None,
    so the `is None` check here is a defensive backstop, not something
    normally reached.)

    `use_secondary` (nimbus issue #696, Stage 2): when True, this
    penalty's own cost is added to the LPProblem's SECONDARY channel
    (`set_secondary_cost`) instead of directly at variable-construction
    time (`add_variable(cost=...)`, the primary channel) -- see
    `build_plan()`'s own docstring for exactly when this is set (never
    on a solve that will end up a MIP, since the primary/secondary
    solve architecture doesn't support that combination yet).
    """
    if proximal_weight <= 0.0 or not alignment or previous_values is None:
        return
    for new_idx, old_idx in alignment.items():
        prev_value = float(previous_values[_anchor_source(new_idx, old_idx)])
        # nimbus #1406: NOT scaled by hours[new_idx], deliberately, and this
        # is the one line the issue is about.
        #
        # This penalty's job -- stated in this module's own docstring -- is to
        # "tip the LP toward the one closer to the previous plan instead of an
        # arbitrary vertex of the tie" when two solutions are economically
        # TIED. A tie-break is not an energy cost. Scaling it by period
        # duration made it weakest on the shortest periods, which are
        # period[0] and [1] -- the only periods that ever become a real
        # inverter command.
        #
        # Measured on the reference household, 2026-09-28, 10:00-13:00 AEST:
        # period[0] snapped to exactly 0.000 on 18 of 400 samples and back to
        # the full -40 kW clamp, every zero coinciding to the second with a
        # HEALTHY solve (1.13-1.74 s) -- so successive solves of a
        # near-identical problem were landing on different vertices. At
        # proximal_weight 0.045 on a 1-minute period the anchor was
        # 0.045 * (1/60) * 40 = $0.030 against walking away from what the
        # hardware was already doing. Downstream: 26 inverter command writes
        # in three hours, several 15-30 s apart.
        #
        # Why the smoothness penalty keeps its own hours[t] factor and was
        # NOT changed with this: there, the gain from a jagged shape is
        # energy arbitrage (`price_spread * kW * hours`), so `hours` appears
        # on BOTH sides and cancels, leaving a threshold uniform across
        # tiers. Here the problem has barely changed between two solves
        # 17 s apart, so there is no hours-scaled gain to cancel against --
        # nothing on the other side of the ledger at all.
        #
        # Also relevant: mechanism 2's HARD cross-solve period-0 cap
        # (max_rate_kw) is the thing described above as what "actually
        # protects the real inverter", and it is deliberately off --
        # solver_writer.py declines it because a hard cap would smear the
        # genuine 5pm P2P transition. That leaves this soft anchor as the
        # only thing standing between the LP and flip-flopping the live
        # command, which is why its magnitude there matters.
        penalty_cost = proximal_weight
        # `free_increase` (house battery first, HOME_FIRST_EARLINESS_FACTOR):
        # going ABOVE the previous value costs nothing; going below it does.
        increase_cost = 0.0 if free_increase else penalty_cost
        # `free_decrease`: the same for going BELOW it (selling less).
        decrease_cost = 0.0 if free_decrease else penalty_cost
        dev_pos = p.add_variable(
            f"prox_pos_{family}_{new_idx}",
            lb=0.0,
            cost=0.0 if use_secondary else increase_cost,
        )
        dev_neg = p.add_variable(
            f"prox_neg_{family}_{new_idx}",
            lb=0.0,
            cost=0.0 if use_secondary else decrease_cost,
        )
        if use_secondary:
            p.set_secondary_cost(dev_pos, increase_cost)
            p.set_secondary_cost(dev_neg, decrease_cost)
        p.add_eq_constraint(
            {var_names[new_idx]: 1.0, dev_pos: -1.0, dev_neg: 1.0}, prev_value
        )


def _add_intraplan_smoothness_penalty(
    p: LPProblem,
    var_names: list[str],
    family: str,
    n: int,
    hours: NDArray[np.float64],
    smoothness_weight: float,
    *,
    use_secondary: bool = False,
) -> None:
    """Mechanism 4 (2026-08-20, see this module's own docstring): an
    L1-linearized penalty (identical technique to _add_proximal_penalty
    above -- two nonnegative "deviation" variables, both costed, an
    equality constraint pinning their difference to the real delta) on how
    much one dispatch-variable family changes between EACH CONSECUTIVE PAIR
    of periods WITHIN THIS SAME SOLVE.

    Deliberately NOT the same thing as mechanism 1 (proximal_weight, which
    compares against a DIFFERENT solve's plan) or mechanism 2's intra-plan
    half (max_rate_kw, a HARD cap the production writer deliberately never
    enables -- see nimbus_solver_forecast_writer.py's own comment: a hard
    cap risks smearing a genuine, large, real transition like the 5pm P2P
    boundary). This is a SOFT cost instead, sized small enough (see
    DEFAULT_SMOOTHNESS_WEIGHT_KW's own docstring) to only ever break a
    genuine tie, never override a real price/cost difference -- so a real
    multi-dollar transition still happens sharply, while a run of
    economically-IDENTICAL adjacent periods (flat price, no real reason to
    prefer one minute-by-minute shape over another) gets nudged toward the
    smooth one instead of an arbitrary jagged vertex.

    Real household finding this exists to fix: a single solve's own
    battery_kw swung -1.25 -> -33.15 -> -0.30 kW across three consecutive
    5-minute periods while the real import price was byte-identical across
    all of them -- classic LP degeneracy, not a real decision.

    No-op (adds nothing) when smoothness_weight is exactly 0.0 -- the
    default, matching every other stability mechanism in this module.

    `use_secondary` (nimbus issue #696, Stage 2): same meaning as
    `_add_proximal_penalty()`'s own parameter -- routes this penalty's
    cost to the LPProblem's secondary channel instead of primary.
    """
    if smoothness_weight <= 0.0:
        return
    for t in range(1, n):
        penalty_cost = smoothness_weight * hours[t]
        dev_pos = p.add_variable(
            f"smooth_pos_{family}_{t}",
            lb=0.0,
            cost=0.0 if use_secondary else penalty_cost,
        )
        dev_neg = p.add_variable(
            f"smooth_neg_{family}_{t}",
            lb=0.0,
            cost=0.0 if use_secondary else penalty_cost,
        )
        if use_secondary:
            p.set_secondary_cost(dev_pos, penalty_cost)
            p.set_secondary_cost(dev_neg, penalty_cost)
        p.add_eq_constraint(
            {var_names[t]: 1.0, var_names[t - 1]: -1.0, dev_pos: -1.0, dev_neg: 1.0},
            0.0,
        )


#: Above this a battery counts as charging (kW).
_CHARGING_KW = 0.05

#: A charger's starts are counted period by period this far ahead (hours).
#: A binary for every period of a two-day plan took a one-car solve from
#: 0.1 s to 6-8 s and a two-car solve to 10-40 s (measured 13 Dec 2026, 200
#: periods, three price sets); counted for the first 6 hours it is 0.35-0.6 s.
#: The switching this stops is in the next minutes, and the plan is solved
#: again long before the later hours arrive.
CHARGE_START_HORIZON_H = 6.0


# $ per kWh of awake draw that a period "on" at no charge costs, with no
# start cost set: above the deepest negative price the NEM allows (-$1/kWh),
# so being paid to stay awake is never worth it.
_AWAKE_SHORTFALL_PER_KWH = 2.0


def _add_charge_start_cost(
    p: LPProblem,
    name: str,
    charge_names: Sequence[str],
    start_cost: float,
    *,
    hours: NDArray[np.float64] | Sequence[float],
    min_kw: float = 0.0,
    charging_before: bool,
    horizon_h: float = CHARGE_START_HORIZON_H,
    awake_kw: float = 0.0,
    max_kw: float = 0.0,
) -> dict[int, dict[str, float]]:
    """Each start of this battery's charging costs `start_cost` $ (13 Dec
    2026, a tester's car charger on/off 9 times in two hours).

    For each period starting inside `horizon_h`, a binary `on[t]` bounds the
    charge by its own upper bound, and `start[t]` is at least
    `on[t] - on[t-1]`; period 0 is compared with whether it was charging in
    the previous plan, so continuing costs nothing and each new start costs.
    Past `horizon_h` no period has its own binary: any later charging at all
    costs one start, through one binary for the whole stretch, so putting
    the charge off to tomorrow is not a free way round the cost. Its rate
    is free: a cost in proportion to the highest late rate (a plain variable,
    #2828) pushed tomorrow's charge into a thin, even trickle from sun-up
    instead of full speed from spare solar (a tester, 21 Dec 2026). It is
    an approximation, one `start_cost` in total, and a charge that runs
    across the boundary pays it too; the boundary moves on with every
    solve, so neither reaches the periods that are dispatched.

    While on, the charge is at least the charger's minimum, `min_kw` (never
    more than the period's own bound: a period that can only charge slowly
    still charges). That floor is soft. A car within a few minutes of full,
    or one that must reach exactly its capacity, can need less than
    minimum x period; a hard floor made that plan infeasible. Running a
    whole period under the floor costs what a start costs, in proportion to
    the shortfall, so staying "on" at nothing is never cheaper than
    stopping, and any charge the bounds allow stays possible: the model is
    feasible exactly when it was without this cost.

    A car awake while it charges (purcell-lab nimbus-issues #42, Mark
    Purcell, 22 Dec 2026): `awake_kw` is drawn at the wall for as long as it
    charges, whatever the rate, so slow charging costs more than its kWh
    show. Inside `horizon_h` it is load in the power balance while `on[t]`,
    so the plan itself works out whether it comes from the grid, spare solar
    or the battery. Past it there are no per-period binaries, so each kWh
    charged carries `awake_kw / max_kw` kWh of load, the draw as if the car
    charged at its full rate: linear, the least the draw can cost, and it
    stops charge moved past the horizon looking cheaper. The returned
    coefficients are what the power balance adds as demand, by period.
    With only the awake draw set, the charger-minimum floor still holds,
    its shortfall costed above any negative price, so "on" with no charge
    is never chosen just to be paid for the draw.

    Adds nothing when both the start cost and the awake draw are 0, or the
    battery can never charge."""
    awake_load: dict[int, dict[str, float]] = {}
    if start_cost <= 0.0 and awake_kw <= 0.0:
        return awake_load
    bounds = [(v, p.upper_bound(v)) for v in charge_names]
    if not any(ub > 0.0 for _v, ub in bounds):
        return awake_load
    previous: str | None = None
    elapsed_h = 0.0
    late: list[tuple[str, float]] = []
    for t, (v, ub) in enumerate(bounds):
        # (the margin: summed period lengths are not exact)
        counted = t == 0 or elapsed_h < horizon_h - 1e-6
        elapsed_h += float(hours[t])
        if not counted:
            if ub > 0.0:
                late.append((v, ub))
                if awake_kw > 0.0 and max_kw > 0.0:
                    awake_load[t] = {v: awake_kw / max_kw}
            continue
        on = p.add_variable(f"charge_on_{name}_{t}", binary=True)
        if ub > 0.0:
            # on <=> charging: at most its bound when on.
            p.add_ub_constraint({v: 1.0, on: -ub}, 0.0)
            if awake_kw > 0.0:
                awake_load[t] = {on: awake_kw}
            # At least the floor when on, less a costed shortfall. (A bound
            # that is itself under a trickle has no floor to hold.)
            floor = min(max(min_kw, 2 * _CHARGING_KW), ub)
            if (start_cost > 0.0 or awake_kw > 0.0) and floor >= 2 * _CHARGING_KW:
                # A whole period under the floor costs a start, or, with
                # only the awake draw set, more than the most a negative
                # price could pay for that draw (Mark Purcell, nimbus-issues
                # #42: otherwise a full car stays "on" at nothing to be paid
                # for the extra load).
                shortfall = max(
                    start_cost, awake_kw * float(hours[t]) * _AWAKE_SHORTFALL_PER_KWH
                )
                under = p.add_variable(
                    f"charge_under_{name}_{t}",
                    lb=0.0,
                    ub=floor,
                    cost=shortfall / floor,
                )
                p.add_ub_constraint({v: -1.0, under: -1.0, on: floor}, 0.0)
        else:
            p.add_ub_constraint({on: 1.0}, 0.0)
        if start_cost <= 0.0:
            previous = on
            continue
        start = p.add_variable(f"charge_start_{name}_{t}", lb=0.0, cost=start_cost)
        if previous is None:
            # start >= on - before
            p.add_ub_constraint({on: 1.0, start: -1.0}, 1.0 if charging_before else 0.0)
        else:
            # start >= on[t] - on[t-1]
            p.add_ub_constraint({on: 1.0, previous: -1.0, start: -1.0}, 0.0)
        previous = on
    if not late or start_cost <= 0.0:
        return awake_load
    on_late = p.add_variable(f"charge_on_{name}_late", binary=True, cost=start_cost)
    for v, ub in late:
        p.add_ub_constraint({v: 1.0, on_late: -ub}, 0.0)
    return awake_load


def _add_group_direction_binary(
    p: LPProblem, name: str, forwards: Sequence[str], reverses: Sequence[str]
) -> None:
    """Every `forwards` variable or every `reverses` variable is zero, never
    some of each (nimbus issue #2031): batteries on one shared charger
    cannot charge one from another through it. One binary for the group,
    each variable's own upper bound its big-M. Adds nothing when either
    side is already fixed at 0 by its bounds."""
    if p.has_variable(name):
        return  # already constrained by the solve this copy came from
    fwd = [(v, p.upper_bound(v)) for v in forwards if p.upper_bound(v) > 0.0]
    rev = [(v, p.upper_bound(v)) for v in reverses if p.upper_bound(v) > 0.0]
    if not fwd or not rev:
        return
    y = p.add_variable(name, binary=True)
    for v, ub in fwd:
        p.add_ub_constraint({v: 1.0, y: -ub}, 0.0)
    for v, ub in rev:
        p.add_ub_constraint({v: 1.0, y: ub}, ub)


def _period_limit(
    limits: tuple[float, ...] | None,
) -> Callable[[int, float], float]:
    """A bound under a battery's own per-period ceiling (#2652): `bound`
    itself with no ceilings, or past their end."""
    if limits is None:
        return lambda t, bound: bound
    return lambda t, bound: min(bound, limits[t]) if t < len(limits) else bound


def _shared_charger_groups(
    batteries: Sequence[BatteryConfig],
) -> dict[str, list[BatteryConfig]]:
    """The shared-charger groups a direction binary can apply to: two or more
    members and a declared `shared_charger_max_kw` (#2031). A single member
    has its own `battery_dir_` binary, and a group with no ceiling has no
    cap row either."""
    groups: dict[str, list[BatteryConfig]] = {}
    for b in batteries:
        if b.shared_charger_group is not None:
            groups.setdefault(b.shared_charger_group, []).append(b)
    return {
        g: members
        for g, members in groups.items()
        if len(members) >= 2
        and any(m.shared_charger_max_kw is not None for m in members)
    }


def _add_direction_binary(p: LPProblem, name: str, forward: str, reverse: str) -> None:
    """At most one of `forward` / `reverse` is non-zero (nimbus issue #238):
    forward <= ub_f * y, reverse <= ub_r * (1 - y), y binary. Adds nothing
    when either variable is already fixed at 0 by its own upper bound."""
    if p.has_variable(name):
        # The offer curve's exact solve copies a problem whose own direction
        # rounds may already hold this binary; registering it twice raised.
        return
    ub_f, ub_r = p.upper_bound(forward), p.upper_bound(reverse)
    if ub_f <= 0.0 or ub_r <= 0.0:
        return
    y = p.add_variable(name, binary=True)
    p.add_ub_constraint({forward: 1.0, y: -ub_f}, 0.0)
    p.add_ub_constraint({reverse: 1.0, y: ub_r}, ub_r)


def _add_site_import_limit(
    p: LPProblem,
    t: int,
    charge: str,
    limit_kw: float,
    solar: str,
    demand: dict[str, float],
    shed: dict[str, float],
    fixed_kw: float,
) -> None:
    """The home battery charges at most the Site Import Limit less everything
    else the site draws, with solar left out, as the live control allows
    (`GridConfig.site_import_limit_kw`).

    Charging from spare solar is not held back: it never passes the solar less
    the other loads, so the bound is the larger of the limit and the solar.

    `demand` is every variable that draws power in the balance row, `charge`
    among them; `fixed_kw` is the forecast load. The other loads are never held
    back while the battery is idle. Where they could pass the bound on their
    own, the row is relaxed in step with the charge (no binary per period), so
    there the plan can still sit a little over what the control allows."""
    ub = p.upper_bound(charge)
    if ub <= 0.0:
        return
    room = max(limit_kw, p.upper_bound(solar)) - fixed_kw
    others = {v: c for v, c in demand.items() if v != charge}
    most = sum(c * p.upper_bound(v) for v, c in others.items())
    shed_most = sum(-c * p.upper_bound(v) for v, c in shed.items())
    # What the battery could take with every flexible load off. A row that can
    # never bind is not added: it would only slow the solve.
    if room + shed_most < ub:
        p.add_ub_constraint({charge: 1.0}, max(0.0, room + shed_most))
    if ub + most <= room or (most <= 0.0 and shed_most <= 0.0):
        return
    over = max(0.0, most - room)
    p.add_ub_constraint({charge: 1.0 + over / ub, **others, **shed}, max(room, most))


def _add_rate_limit(
    p: LPProblem,
    var_names: list[str],
    family: str,
    n: int,
    alignment: dict[int, int],
    previous_values: NDArray[np.float64] | None,
    max_rate_kw: float,
) -> None:
    """Add the hard rate-limit constraints (mechanism 2, this module's
    own docstring) for one dispatch-variable family: period 0 bounded
    against the aligned previous-plan value (if any), every later period
    bounded against its own immediate predecessor within THIS solve.
    """
    if 0 in alignment and previous_values is not None:
        prev0 = float(previous_values[alignment[0]])
        p.add_ub_constraint({var_names[0]: 1.0}, prev0 + max_rate_kw)
        p.add_ub_constraint({var_names[0]: -1.0}, -(prev0 - max_rate_kw))
    for t in range(1, n):
        p.add_ub_constraint({var_names[t]: 1.0, var_names[t - 1]: -1.0}, max_rate_kw)
        p.add_ub_constraint({var_names[t]: -1.0, var_names[t - 1]: 1.0}, max_rate_kw)


def _infeasible_plan(
    periods: PeriodGrid,
    status: str,
    iterations: int,
    raw_status: str | None = None,
    calibration_min_weight_fallback: bool = False,
    calibration_fallback_reason: str | None = None,
    calibration_weight_used: float | None = None,
    highs_info: dict[str, float] | None = None,
    failing_model_path: str | None = None,
) -> Plan:
    """A well-formed but empty Plan for a non-optimal solve -- every array
    present (zero-filled), never omitted, so a caller can always safely
    index into a Plan's arrays without a separate None-check first; the
    REAL signal to check is `status`/`is_optimal`, not array presence.
    """
    n = periods.n_periods
    # nimbus issue #356 (Mark Purcell): every field below used to alias
    # the SAME single np.zeros(n) array object -- verified live:
    # `plan.battery_charge_kw is plan.grid_import_kw` was True. Plan is
    # frozen=True (the dataclass itself is immutable), but that says
    # nothing about the arrays it holds -- any consumer doing in-place
    # arithmetic on one field of a non-optimal plan (a `+=`, or
    # `np.clip(..., out=...)`) would silently corrupt the other seven
    # fields too. A fresh zeros(n) per field removes the aliasing.
    return Plan(
        status=status,
        calibration_min_weight_fallback=calibration_min_weight_fallback,
        calibration_fallback_reason=calibration_fallback_reason,
        calibration_weight_used=calibration_weight_used,
        periods=periods,
        battery_charge_kw=np.zeros(n),
        battery_discharge_kw=np.zeros(n),
        battery_soc_kwh=np.zeros(n),
        grid_import_kw=np.zeros(n),
        grid_export_kw=np.zeros(n),
        export_bonus_kw=np.zeros(n),
        solar_used_kw=np.zeros(n),
        solar_curtailed_kw=np.zeros(n),
        p2p_block_short_kw=np.zeros(n),
        p2p_block_short_mode=np.zeros(n, dtype=np.bool_),
        sheddable_loads=[],
        adequacy_loads=[],
        total_cost=None,
        soc_penalty_cost=0.0,
        iterations=iterations,
        duals={},
        reduced_costs={},
        raw_status=raw_status,
        # nimbus issue #1179: `None` rather than `{}` in the signature (a
        # shared mutable default), and a fresh dict per call for the same
        # aliasing reason the zeros() comment above gives. Written as
        # `dict(x or {})` rather than a conditional expression on purpose --
        # a diagnostic field must not appear in ANY branch test in this
        # module, which this issue's own control test enforces by walking
        # every `if`/`while`/ternary in here.
        highs_info=dict(highs_info or {}),
        failing_model_path=failing_model_path,
        grid_import_excess_kw=np.zeros(n),
    )


# Real AEMO NEM price limits, not synthetic stress bounds -- confirmed by
# Mark Purcell directly (nimbus issue #675) after an earlier session
# wrongly assumed these were arbitrary. -1.00 = the Market Floor Price
# (-$1,000/MWh), independently confirmed current. 23.20 = the Market
# Price Cap (nimbus issue #705, resolving #675's own long-open "may
# already be a step behind the real current figure" question) --
# confirmed directly by Mark Purcell, 2026-09-10: $23.20/kWh
# ($23,200/MWh), the real current AEMC-determined MPC, correcting this
# constant's previous $20.00 placeholder value (never independently
# verified against a primary AEMO source, per #675's own text).
_OFFER_CURVE_DOMAIN_MIN: float = -1.00
_OFFER_CURVE_DOMAIN_MAX: float = 23.20

# Real live data (2026-09-10, this household) shows 2-3 genuine segments
# per side; this is a generous multiple of that, not a tuned minimum --
# see _offer_curve_ranging_walk()'s own docstring for what happens if a
# real curve ever needs more (the walk stops honestly, it doesn't guess).
_OFFER_CURVE_MAX_BREAKPOINTS: int = 8

# Relative step past a discovered breakpoint before the next solve --
# same magnitude/reasoning as `lp.py`'s own HAEO-ported LexOptions
# phase-3 epsilon (issue #696/#699, `epsilon = max(1e-6, abs(
# secondary_value) * 1e-6)`): small enough to stay below any real
# tariff's own granularity, large enough to clear float noise at the
# boundary itself.
_OFFER_CURVE_NUDGE_REL: float = 1e-6

# nimbus issue #705: minimum real price gap (in $/kWh) worth a dedicated
# extra "backstop" solve -- see _offer_curve_ranging_walk()'s own
# backstop paragraph. Below this, a gap between the walk's own last
# resolved boundary and the retail anchor's own ranging is float noise /
# a genuinely negligible sliver, not a real unresolved region -- no
# tariff this project has ever seen prices this close together
# (0.01c/kWh) as two economically distinct decision points.
_OFFER_CURVE_BACKSTOP_MIN_GAP: float = 1e-4

# nimbus issue #1990: the plateau-end check. Two values within this many kW
# are the same plateau; a moved plateau end is found to within this share
# of the price ($/kWh, relative above $1), in at most this many solves.
_OFFER_CURVE_VALUE_TOL: float = 1e-5
_OFFER_CURVE_BISECT_TOL: float = 1e-4
_OFFER_CURVE_BISECT_STEPS: int = 16
# nimbus issue #1990: warm re-solves one offer-curve point may spend making
# its plan one-way before falling back to one exact MIP.
_OFFER_CURVE_ONE_WAY_NODES: int = 32
# nimbus issue #2031 (Mark Purcell): the exact work one plan's offer curves
# may do in all, import and export together, in direction pairs: each exact
# fallback costs as many as the problem has. A 2-period site gets hundreds of
# fallbacks; a 96-period site with an EV and a shared charger (~1,000 pairs)
# gets two. Past it, a point keeps the best one-way plan its search found,
# else the sweep's own (#2010's bounded secondary computation). A count, not
# seconds, so the curve is the same on any machine.
_OFFER_CURVE_EXACT_PAIR_BUDGET: int = 2000


def _offer_curve_ranging_walk(
    result: LPResult,
    var: str,
    *,
    start: float = _OFFER_CURVE_DOMAIN_MIN,
    ascending: bool = True,
    retail: float,
    hours0: float,
    negated: bool,
    cost_map: Callable[[float], dict[str, float]] | None = None,
    point_value: Callable[[float, SweepRangingStep], tuple[float, bool]] | None = None,
) -> tuple[list[tuple[float, float]], list[tuple[float, float] | None]]:
    """Nimbus issue #678: walks this variable's own real piecewise-
    constant breakpoints directly via repeated `LPResult.sweep_cost_
    with_ranging()` calls, instead of sampling #494's original fixed
    7-point grid (`_offer_curve_price_grid()`, removed by this issue).

    Each step's own `cost_up` (ascending) or `cost_dn` (descending) --
    the EXACT price at which its plateau stops being optimal, straight
    from HiGHS's own sensitivity analysis, not a guess -- becomes the
    next step's own starting price, nudged forward/backward by
    `_OFFER_CURVE_NUDGE_REL` so the next solve lands unambiguously on
    the NEXT plateau rather than re-landing on the same point. This
    nudge answers #678's own explicitly-flagged open question ("whether
    exactly at the breakpoint price needs a small epsilon nudge") --
    yes: the boundary price itself is a genuine LP tie between the two
    adjacent plateaus (confirmed by inspecting real ranging output where
    a segment's own reported interval touches its neighbour's at exactly
    one shared price), so solving precisely AT it can return either
    optimal vertex depending on solver internals, not reliably the new
    one.

    `start`/`ascending` (nimbus issue #705): which end of the domain the
    walk explores first, and which direction it moves. Import still
    walks `ascending=True` from `_OFFER_CURVE_DOMAIN_MIN` (the real AEMO
    Market Floor Price) upward -- the default, unchanged from #678's own
    original behaviour, every existing caller of this function
    unaffected. Export instead walks `ascending=False` from
    `_OFFER_CURVE_DOMAIN_MAX` (the Market Price Cap) downward -- real
    live data confirms the two curves' own genuinely interesting
    structure sits at OPPOSITE ends of the domain: import's real
    breakpoints cluster near the floor (a household stops buying as
    price rises), export's cluster near the cap (a household sells more
    as price rises) -- see this function's own module-level docstring
    reference and #705's own issue text for the live household evidence.
    Walking export from the floor upward (#678's original, uniform
    choice) spent its entire iteration budget on the near-zero region
    every time, the ECONOMICALLY LEAST interesting part of an export
    curve, and never reached the high-price region where a household's
    real willingness to sell actually changes. Reversing direction for
    export costs nothing extra (still capped at
    `_OFFER_CURVE_MAX_BREAKPOINTS` steps) and explores the side that
    actually matters.

    The walk stops the moment any of these hold, each an honest "nothing
    more to find here," never a guess:
    - the current plateau's own ranging is unbounded in the walk's own
      direction of travel (`cost_up >= _OFFER_CURVE_DOMAIN_MAX` ascending,
      `cost_dn <= _OFFER_CURVE_DOMAIN_MIN` descending) -- it already
      provably holds through the far end of the domain, so no further
      step could add real information;
    - ranging itself came back invalid at this step (a genuine
      degenerate basis -- #678's own flagged safety concern: stop rather
      than guess how to continue);
    - the next candidate breakpoint is not strictly past the previous
      one in the walk's own direction of travel (a non-monotonic/
      degenerate ranging result, which real LP parametric-sensitivity
      theory says should never happen for a well-posed single-variable
      sweep -- treated as a hard stop, not something to paper over);
    - `_OFFER_CURVE_MAX_BREAKPOINTS` real walk steps have already run
      (the explicit iteration cap #678 asked for).

    `retail` (period 0's own effective price) is ALWAYS separately swept
    on top of the walk, regardless of where it falls relative to the
    walked breakpoints -- #494's own "curve at retail equals the main
    plan's period-0 dispatch" acceptance check needs a real solve at
    that exact price, not a value inferred from whichever segment
    contains it. A duplicate solve on the rare cycle where retail
    happens to exactly coincide with an already-walked price is
    harmless (identical cost coefficient, identical result) and not
    worth special-casing away.

    **Backstop (nimbus issue #705):** starting the walk at one end of the
    domain means its own iteration budget can be entirely consumed by
    dense structure near THAT end, leaving a real, genuinely unexplored
    gap between the walk's own last resolved boundary and the retail
    anchor -- confirmed live, 2026-09-10, on this exact household's real
    data: export's own 6.41c-9.21c band hid a real 5.48kW->11.37kW jump
    that neither that cycle's walk (spent entirely below 6.41c) nor the
    retail solve itself (at 9.22c) ever touched. After the walk and the
    retail solve both complete, if the walk resolved at least one real
    boundary (`start` itself wasn't already the whole story) AND retail's
    own ranging doesn't already reach back to meet it, exactly ONE extra
    solve is run at the midpoint of that gap -- closing the specific
    known blind spot for a bounded, worthwhile extra cost (never more
    than one solve per curve), not a general redesign of the walk's own
    adaptive discovery elsewhere, which this experiment (comparing
    against several fixed manual sweep grids on real live data) confirmed
    nothing beats. A gap narrower than `_OFFER_CURVE_BACKSTOP_MIN_GAP` is
    treated as already effectively covered -- no backstop solve wasted on
    float noise.

    Supersedes #675's own "add the real forecast's own min/max as extra
    sweep points" ask, per that issue's own text: a walk that finds
    every real breakpoint exactly needs no extra landmark points to
    guess where the interesting prices are -- it already covers the
    whole domain with genuine precision, not just wherever a sample
    happened to land. #675's separate "$20 cap may be stale" question is
    now resolved -- nimbus issue #705 confirmed and corrected the real
    Market Price Cap (see the domain constants' own comment above).
    """
    prices: list[float] = []
    values: list[float] = []
    intervals: list[tuple[float, float] | None] = []

    exact: list[bool] = []

    def step_at(price: float) -> tuple[SweepRangingStep, float, bool]:
        """The re-solved step at `price`, `var`'s value there as a real plan
        would publish it, and whether that is the LP's own point (so its
        ranging speaks for the plan)."""
        if cost_map is not None:
            # nimbus issue #1990: every cost a real plan at this price would
            # carry, not only `var`'s own.
            (step,) = result.sweep_costs_with_ranging(
                var, [cost_map(price)], with_solution=point_value is not None
            )
        else:
            cost = price * hours0 if not negated else -price * hours0
            (step,) = result.sweep_cost_with_ranging(var, [cost])
        if point_value is None:
            return step, step.value, True
        value, lp_point = point_value(price, step)
        return step, value, lp_point

    def solve_at(price: float) -> tuple[float, float] | None:
        step, value, lp_point = step_at(price)
        interval = _offer_curve_price_interval(step, hours0, negated=negated)
        prices.append(price)
        values.append(value)
        exact.append(lp_point)
        intervals.append(interval)
        return interval

    def plateau_end(price: float, bound: float, here: float) -> tuple[float, float]:
        """nimbus issue #1990: `var`'s own cost ranging says where its
        plateau ends with every OTHER cost held; with the coupled costs
        moving too it can end sooner. Probe just inside the claimed end and,
        if the value has already moved, bisect for the real breakpoint.
        Returns (last price on this plateau, first price past it)."""
        nudge = max(_OFFER_CURVE_NUDGE_REL, abs(bound) * _OFFER_CURVE_NUDGE_REL)
        past_bound = bound + nudge if bound > price else bound - nudge
        if exact[-1] and cost_map is not None:
            # Nothing but `var`'s own cost moves between here and the
            # bound, at an LP point: the ranging is the real solve's.
            a, b = cost_map(price), cost_map(bound)
            if a.keys() == b.keys() and all(
                k == var or abs(a[k] - b[k]) <= 1e-12 for k in a
            ):
                return bound, past_bound
        step = (bound - price) * 1e-6 if bound != price else 0.0
        inside = bound - step
        if abs(step_at(inside)[1] - here) <= _OFFER_CURVE_VALUE_TOL:
            return bound, past_bound
        lo, hi = price, inside
        for _ in range(_OFFER_CURVE_BISECT_STEPS):
            if abs(hi - lo) <= _OFFER_CURVE_BISECT_TOL * max(1.0, abs(lo)):
                break
            mid = (lo + hi) / 2.0
            if abs(step_at(mid)[1] - here) <= _OFFER_CURVE_VALUE_TOL:
                lo = mid
            else:
                hi = mid
        return lo, hi

    domain_limit = _OFFER_CURVE_DOMAIN_MAX if ascending else _OFFER_CURVE_DOMAIN_MIN
    price = start
    last_bound: float | None = None
    for _ in range(_OFFER_CURVE_MAX_BREAKPOINTS):
        interval = solve_at(price)
        if interval is None:
            break
        if cost_map is not None and last_bound is not None:
            # nimbus issue #1990: the far end is the walk's own last,
            # already verified boundary, not this solve's ranging.
            interval = (price, interval[1]) if ascending else (interval[0], price)
            intervals[-1] = interval
        lower, upper = interval
        bound = upper if ascending else lower
        reached_domain_limit = (
            bound >= domain_limit if ascending else bound <= domain_limit
        )
        if reached_domain_limit and cost_map is not None and price != domain_limit:
            # nimbus issue #1990: a plateau the ranging runs to the domain's
            # end is checked there too; a coupled cost can end it sooner.
            end, past = plateau_end(price, domain_limit, values[-1])
            if end != domain_limit:
                intervals[-1] = (lower, end) if ascending else (end, upper)
                last_bound = end
                price = past
                continue
        if reached_domain_limit:
            break
        if last_bound is not None:
            stalled = (
                bound <= last_bound + 1e-12
                if ascending
                else bound >= last_bound - 1e-12
            )
            if stalled:
                break
        if cost_map is not None:
            end, past = plateau_end(price, bound, values[-1])
            if end != bound:
                intervals[-1] = (lower, end) if ascending else (end, upper)
                bound = end
            last_bound = bound
            price = past
            continue
        last_bound = bound
        nudge = max(_OFFER_CURVE_NUDGE_REL, abs(bound) * _OFFER_CURVE_NUDGE_REL)
        price = bound + nudge if ascending else bound - nudge

    def solve_settled(price: float) -> tuple[float, float] | None:
        """A point off the walk (retail, the backstop): with coupled costs
        neither end of its ranging is known to hold, so each is probed
        (nimbus issue #1990), an unbounded end at the domain's own limit."""
        interval = solve_at(price)
        if interval is None or cost_map is None:
            return interval
        lower, upper = interval
        ends = []
        for bound, limit, below in (
            (lower, _OFFER_CURVE_DOMAIN_MIN, True),
            (upper, _OFFER_CURVE_DOMAIN_MAX, False),
        ):
            # Each end is probed only inside the domain, and only on its own
            # side of `price`. At a price on or past a domain limit (#2054: a
            # retail import of exactly -1.00, the floor) there is nothing to
            # probe on that side: an unbounded end is kept as it is, never
            # handed to plateau_end, whose -inf - -inf made a NaN price that
            # HiGHS then never returned from.
            probe = max(bound, limit) if below else min(bound, limit)
            if (probe >= price - 1e-12) if below else (probe <= price + 1e-12):
                ends.append(bound)
                continue
            end, _past = plateau_end(price, probe, values[-1])
            ends.append(bound if end == probe else end)
        intervals[-1] = (ends[0], ends[1])
        return intervals[-1]

    solve_settled(retail)

    # nimbus issue #705: one gap-targeted backstop solve -- see this
    # function's own docstring paragraph above for the full reasoning.
    retail_interval = intervals[-1]
    if last_bound is not None and retail_interval is not None:
        retail_lower, retail_upper = retail_interval
        gap_edge = retail_lower if ascending else retail_upper
        gap = (gap_edge - last_bound) if ascending else (last_bound - gap_edge)
        if gap > _OFFER_CURVE_BACKSTOP_MIN_GAP:
            solve_settled((last_bound + gap_edge) / 2.0)

    order = sorted(range(len(prices)), key=lambda i: prices[i])
    curve = [(prices[i], values[i]) for i in order]
    ranging = [intervals[i] for i in order]
    return curve, ranging


def _offer_curve_price_interval(
    step: SweepRangingStep, hours0: float, *, negated: bool
) -> tuple[float, float] | None:
    """Converts one `sweep_cost_with_ranging()` step's own `cost_dn`/
    `cost_up` (raw LP cost-coefficient units) into a real (price_lower,
    price_upper) $/kWh interval (nimbus issue #676) -- `None` when either
    bound came back invalid at this step.

    Two conversions, not one, mirroring exactly how the sweep's own
    `costs` were built:

    1. `÷ hours0` -- the swept cost coefficient is `price * hours[0]`
       (see the sweep call sites below), the identical period-scaling
       nimbus issue #662 already established needs undoing to recover a
       true $/kWh figure from a raw LP cost/dual value.
    2. Sign, for export only -- the export sweep negates its own cost
       coefficient (`-price * hours[0]`, since export EARNS revenue; see
       the export sweep call's own comment), so `cost = -price * hours0`
       is a DECREASING function of price. That flips which ranging bound
       is the lower vs. upper real price: `cost_dn` (the cost
       coefficient's own lower bound) corresponds to the HIGHER real
       price, and `cost_up` to the LOWER one. Getting this backwards
       would silently swap a real "cheaper below this" reading into
       "cheaper above this" -- worth being this explicit about it.
    """
    if step.cost_dn is None or step.cost_up is None:
        return None
    if negated:
        price_lower = -step.cost_up.value / hours0
        price_upper = -step.cost_dn.value / hours0
    else:
        price_lower = step.cost_dn.value / hours0
        price_upper = step.cost_up.value / hours0
    return (price_lower, price_upper)


def _build_plan_once(
    *,
    periods: PeriodGrid,
    grid: GridConfig,
    batteries: list[BatteryConfig],
    solar: SolarConfig,
    loads: list[LoadConfig] | None = None,
    sheddable_loads: list[SheddableLoadConfig] | None = None,
    adequacy_loads: list[AdequacyLoadConfig] | None = None,
    thermal_loads: list[ThermalLoadConfig] | None = None,
    shared_circuits: list[SharedCircuitConfig] | None = None,
    previous_plan: Plan | None = None,
    proximal_weight: float = DEFAULT_PROXIMAL_WEIGHT_KW,
    max_rate_kw: float | None = None,
    smoothness_weight: float = 0.0,
    risk_aversion: float = 0.0,
    import_price_risk_aversion: float = 0.0,
    export_price_risk_aversion: float = 0.0,
    soft_soc_penalty_per_kwh: float | None = None,
    compute_signals: bool = False,
    compute_offer_curve: bool | str = False,
    adequacy_earliness_budget_kw: float = DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW,
    adequacy_semi_continuous: bool = True,
    battery_charge_earliness_budget_kw: float = DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    solve_options: SolveOptions | None = None,
    thermal_hard_deadline: bool = True,
    direction_binaries: frozenset[str] = frozenset(),
    lp_solve_hook: LPSolveHook | None = None,
) -> Plan:
    """Build and solve one LP for the given horizon/inputs. Pure function --
    no I/O, no HA dependency, safe to call from anywhere including a plain
    local test script.

    `previous_plan`/`proximal_weight`/`max_rate_kw`/`risk_aversion` are
    the three cross-solve stability mechanisms -- see this module's own
    docstring for the full design. All default to "off" (a bare, single-
    solve LP, unchanged from before these existed).

    `adequacy_earliness_budget_kw` (nimbus issue #613) is ON by default,
    unlike the mechanisms above -- see DEFAULT_ADEQUACY_EARLINESS_
    BUDGET_KW's own docstring. Set to 0.0 to fully disable (every
    adequacy load reverts to today's "zero direct cost anywhere in its
    own window" behaviour).

    `battery_charge_earliness_budget_kw` (nimbus issue #692) is ON by
    default, mirroring `adequacy_earliness_budget_kw` above but applied
    to every battery's own charge variable instead of a load's -- see
    DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW's own docstring for the
    real, live evidence this fixes. Set to 0.0 to fully disable.

    `adequacy_semi_continuous` (nimbus issue #616) is also ON by
    default -- see the semi-continuous/single-block constraint block's
    own comment, right after adequacy_vars is built, for the full
    reasoning. Set to False to revert every adequacy load to a
    continuous relaxation (free to deliver any fractional power level
    anywhere in its own window) -- this turns the whole problem back
    into a pure LP (no binary variables), so it's also the fallback a
    caller with a genuine performance concern on a very large horizon
    can reach for.

    `shared_circuits` (SharedCircuitConfig, see its own docstring): caps
    the COMBINED power of two or more `adequacy_loads` sharing one real
    circuit's headroom, at every period -- e.g. two hot-water heaters
    that must never draw simultaneously. Each `member_names` entry must
    match a `name` already present in `adequacy_loads`; a mismatch raises
    ValueError immediately rather than silently doing nothing. `None`
    (the default) is a complete no-op -- every adequacy load keeps its
    own existing, independent freedom to run anywhere in its own window.

    `import_price_risk_aversion`/`export_price_risk_aversion` (2026-08-21,
    split from a single `price_risk_aversion` scalar per direct Mark
    Purcell feedback -- see number.py's own comment for the full
    reasoning: "a single shared dial forces charge/discharge hedging to
    move together even though they're economically opposite decisions").
    Both are genuinely SEPARATE dials from `risk_aversion` above (which
    only ever hedges solar/load forecast error). Direct household
    finding: "the forecasts are always wrong but they tend to be more
    expensive in the afternoons, so waiting is not a good idea." Each
    uses its own half of GridConfig.import_price_upper/export_price_
    lower (both optional, None each = complete no-op) to bias the LP's
    OWN effective cost/revenue view of the future pessimistically --
    `import_price_risk_aversion` assumes import could cost more than the
    point forecast says (biasing the LP toward charging/importing
    sooner, before it might get worse); `export_price_risk_aversion`
    assumes export could earn less than the point forecast says (biasing
    the LP toward discharging/exporting sooner, before it might get
    worse) -- independently of each other and of `risk_aversion`,
    matching the explicit household ask for "more flexibility": trusting
    a load/solar forecast, trusting the import side of a price forecast,
    and trusting the export side of a price forecast are three genuinely
    different judgment calls.

    `soft_soc_penalty_per_kwh` (nimbus issue #328, Mark Purcell): min_soc/
    max_soc are SCHEDULING PREFERENCES the LP tries to respect and
    recover toward, not PHYSICAL INVARIANTS it can assume always hold --
    a battery's own `initial_soc_kwh` may legitimately arrive below its
    own min_soc_kwh (a template-averaged SoC sensor, a cold pack, a
    fresh install starting empty, sensor drift) or, in principle, above
    max_soc_kwh. `soc[t]` itself is only ever hard-bounded to the true
    physical range `[0, capacity_kwh]`; going outside `[min_soc_kwh,
    max_soc_kwh]` costs a real penalty (this parameter, per kWh per
    hour) instead of being impossible. `None` (the default) auto-derives
    the penalty from the real $/kWh signals already in this call -- see
    DEFAULT_SOFT_SOC_PENALTY_MULTIPLIER's own comment for why it takes
    the max across import price, export price, AND any configured
    terminal_value_breakpoints rate across EVERY battery (not import
    price alone, and not just the first battery in `batteries`). A
    caller that already knows a good value (e.g. a real historical peak
    import price across a longer window than this one solve sees) can
    pass it explicitly instead.

    When every battery's own `initial_soc_kwh` starts inside its own
    `[min_soc_kwh, max_soc_kwh]` and stays there for the whole horizon,
    this mechanism is a complete no-op -- the penalty terms all evaluate
    to exactly zero and the plan is numerically identical to the version
    of this function that hard-bounded `soc[t]` directly. It only ever
    engages for a genuinely below-floor (or above-ceiling) starting/
    drifting state, in which case the LP schedules real recovery
    (charging at cheap import windows, waiting through export windows)
    using whatever real price/solar/load context this solve actually
    has, rather than either crashing (the pre-#325 behaviour) or
    silently reporting a fictional in-range starting SoC (the #325/#327
    clamp-and-pretend behaviour this mechanism replaces).

    `batteries` (nimbus issue #467, Mark Purcell's own spec, stage 1 --
    "just multi-battery build_plan() support"): a list of one or more
    independently-metered battery participants (NOT a list of physical
    packs behind one inverter -- see BatteryConfig's own docstring,
    "topology" note, for why that's still correctly a single aggregate
    entry). Each gets its own LP variable families (keyed by its own
    `name`, matching the existing `adequacy_vars`-style name-keyed
    pattern), its own independent SoC recursion/terminal-value/wash-
    trade-cap treatment, and its own entry in the output `Plan.batteries`
    list. `Plan.battery_charge_kw`/`battery_discharge_kw`/`battery_
    soc_kwh` stay the SUMMED AGGREGATE across every battery here -- every
    existing reader of those three fields needs zero changes. The
    P2P `fixed_export_kw` charge gate (see `charge`'s own construction
    below) applies to `batteries[0]` only -- an explicit, open household
    decision (Mark's own suggestion, not yet ruled on) for which battery
    is the one actually feeding the committed export window; every other
    battery in the list charges/discharges under its own plain max_
    charge_kw/max_discharge_kw bounds with no P2P-window gating.

    `compute_signals` (nimbus issue #491, Signals 2/7 of #489): opt-in
    (default `False`) -- when `True`, requests HiGHS ranging on this
    solve (`LPProblem.solve(ranging=True)`, #490) and populates `Plan.
    grid_signals`/the ranging-derived half of `Plan.battery_signals`
    from it. Deliberately NOT on by default: confirmed live via this
    project's own real-scale timing regression test that ranging's own
    cost is NOT uniformly "cheap, ~0.03s" the way a bare LP solve is at
    this project's production scale -- a 288-period battery-power-curve
    scenario (piecewise segment variables, this project's own most
    LP-structurally-complex real shape) measured ranging adding ~5s on
    top of a ~0.6s bare solve, nowhere near the "cheap post-solve pass"
    #490's own module docstring describes for a plain LP. Every existing
    caller (every test/caller predating this parameter) is completely
    unaffected either way -- `Plan.battery_signals`' own PHYSICAL fields
    (`available_up_kw`/`available_down_kw`, pure arithmetic on the
    solved dispatch, no ranging needed) are still always populated
    regardless of this flag; only the four ranging-derived fields
    (`grid_signals` as a whole, and each `BatterySignals`'s own
    `available_up_ranging_kw`/`available_down_ranging_kw`) are gated on
    it. A caller that wants the real signals (e.g. a future dashboard
    or telemetry feed, not yet built) opts in explicitly, and should
    re-measure its own real timing budget at ITS OWN real problem scale
    before doing so, rather than trust this docstring's own single
    measured data point as universal.

    `compute_offer_curve` (nimbus issue #494, Signals 5/7 of #489):
    opt-in (default `False`) -- when `True`, requests `LPProblem.solve(
    keep_basis=True)` and, on an optimal result, walks period 0's
    `grid_import`/`grid_export` cost coefficients directly along their
    own real breakpoints (`_offer_curve_ranging_walk()`, nimbus issue
    #678) via repeated `LPResult.sweep_cost_with_ranging()` calls,
    populating `Plan.offer_curve_import`/`offer_curve_export` -- a real
    (price, kW) demand-response bid ladder for period 0, not just one
    (band_min, band_max) at the CURRENT price the way `compute_signals`
    above already gives. Each walk step is a warm-started re-solve from
    period 0's own already-loaded optimal basis (milliseconds, not a
    fresh cold solve); the walk finds every real segment between the
    AEMO Market Floor Price and Market Price Cap exactly, in as many
    re-solves as the curve actually has (typically 2-4 per side on real
    data, capped at `_OFFER_CURVE_MAX_BREAKPOINTS`), rather than sampling
    a fixed grid and hoping a sample point lands near the interesting
    price -- #494's original fixed 7-point grid (`_offer_curve_price_
    grid()`) is removed, superseded by this exact-breakpoint walk. Stays
    opt-in, matching #494's own explicit cadence requirement ("not every
    5-minute solve by default") and this module's own established "extra
    solver capability is opt-in" convention. Every existing caller is
    unaffected either way.

    Nimbus issue #705: import walks from the floor upward, export from
    the cap downward (each curve's own real breakpoints cluster near
    ITS OWN economically interesting end, confirmed on live household
    data), plus one gap-targeted backstop solve per curve when the walk
    and the mandatory retail solve leave a real gap between them -- see
    `_offer_curve_ranging_walk()`'s own docstring for the full mechanism
    and the live evidence motivating both changes.

    Also populates `Plan.offer_curve_import_ranging`/`offer_curve_export_
    ranging` (nimbus issue #676) -- each walked step's own EXACT real
    $/kWh price interval, straight from HiGHS's own per-step cost
    ranging (the SAME ranging call that finds each next breakpoint in
    the first place, so this carries no additional cost beyond the walk
    itself, unlike `compute_signals`'s own separate ranging pass above).

    `solve_options` (nimbus issue #696, Stage 2): `None` (the default)
    preserves this function's own pre-#696 behavior EXACTLY -- every
    tie-break mechanism above (`proximal_weight`, `smoothness_weight`,
    `adequacy_earliness_budget_kw`, `battery_charge_earliness_budget_kw`)
    stays a hand-tuned magnitude summed directly into the one real cost
    objective, a single ordinary blended solve, byte-identical to every
    existing caller/test. Pass `lp.CalibratedOptions()` (or `LexOptions`/
    `BlendedOptions`) to opt a specific solve into the real primary/
    secondary architecture instead: all four mechanisms above move to
    the LPProblem's SECONDARY channel, at their own SAME existing
    magnitudes (their relative proportions to each other are preserved
    exactly; only the overall scale is what `CalibratedOptions` searches
    for safely, replacing manual verification with a real, per-solve
    safety search).

    nimbus issue #702 (#696's own tracked MIP follow-up, now closed):
    this architecture now DOES support a MIP (`adequacy_loads` non-empty
    AND `adequacy_semi_continuous=True`, the default -- see that
    parameter's own docstring). `LPProblem.solve(options=...)` pins the
    real binary assignment (solved against primary alone, via
    `lp.py`'s own `_pin_binaries_to_mip_optimum()`) before the
    lex/blended/calibrated machinery ever runs, so the four mechanisms
    below tie-break the CONTINUOUS variables exactly as they do on a
    pure-LP solve, without ever second-guessing which adequacy loads
    the MIP itself chose to run. See `LPProblem.solve()`'s own
    docstring for the full mechanism.

    `thermal_loads` (nimbus issue #774): loads whose "must heat every day"
    guarantee is a genuine HARD LP constraint on a real temperature state
    variable -- see `ThermalLoadConfig`'s own docstring for the full
    design and why it exists alongside (not instead of) `adequacy_loads`
    above. `None`/`[]` (the default) is a complete no-op, byte-identical
    to every scenario built before this parameter existed.

    `thermal_hard_deadline` is a PRIVATE, internal-only parameter (not
    part of this module's own public contract -- every real caller should
    go through the module-level `build_plan()` wrapper below, never call
    this function directly): `True` (the default) enforces every thermal
    load's own deadline as the genuine hard constraint `ThermalLoadConfig`
    describes; `False` relaxes it to the same soft `shortfall_price` shape
    `AdequacyLoadConfig` already uses. Only ever set to `False` by
    `build_plan()`'s own infeasibility-fallback retry (nimbus issue #477's
    lesson applied to #774), after a first, hard-constrained solve came
    back infeasible.
    """
    loads = loads or []
    sheddable_loads = sheddable_loads or []
    adequacy_loads = adequacy_loads or []
    thermal_loads = thermal_loads or []
    shared_circuits = shared_circuits or []
    n = periods.n_periods
    hours = periods.hours

    # nimbus issue #696/#702: determined from CONFIG alone, before any
    # variable is registered. Computed once, up front, because it must
    # be internally consistent for the WHOLE function -- the four
    # tie-break mechanisms below apply their own cost at several
    # different points, and the final p.solve() call happens only at
    # the very end; deciding this from live LPProblem.is_mip state at
    # each of those points would risk a mechanism applied to one
    # channel while a LATER binary registration (adequacy_on_*, still
    # to come) silently changes which channel the final solve actually
    # reads from. #702 removed the MIP exclusion this used to carry
    # (`lp.py` now pins the binary assignment before ever reading
    # secondary costs, so a MIP solve is exactly as safe to route
    # through the secondary channel as a pure LP one).
    _use_secondary_costs = solve_options is not None
    # House battery first (HOME_FIRST_EARLINESS_FACTOR): a tie-break, so only
    # where there is a secondary objective, and only beside a participant.
    # A participant that is away for this solve (unplugged) does not count:
    # that site plans exactly as one with no participant.
    _home_first = _use_secondary_costs and any(b.available for b in batteries[1:])

    # nimbus issue #493 (Signals 4/7 of #489): grid.import_limit_kw/
    # export_limit_kw may now be a plain scalar (every existing caller)
    # or a real per-period array (a DNSP's own dynamic operating
    # envelope) -- resolved to a real per-period array exactly once
    # here, same np.broadcast_to() convention BatteryConfig's own
    # charge_cost/discharge_cost array-or-scalar fields already use.
    # Every call site below indexes this array by t instead of reading
    # grid.import_limit_kw/export_limit_kw directly.
    import_limit_arr = np.broadcast_to(
        np.asarray(grid.import_limit_kw, dtype=np.float64), (n,)
    )
    export_limit_arr = np.broadcast_to(
        np.asarray(grid.export_limit_kw, dtype=np.float64), (n,)
    )

    # nimbus issue #467: at least one battery is required -- an empty
    # list has no real meaning for this LP (every wash-trade/power-
    # balance construction below assumes a real dispatchable participant
    # exists), and a caller passing [] almost certainly meant "battery
    # physically disabled" (max_charge_kw=max_discharge_kw=0.0 on a real
    # BatteryConfig, same as every existing test that models that case),
    # not "no battery at all".
    if not batteries:
        msg = "build_plan() requires at least one BatteryConfig in `batteries`"
        raise ValueError(msg)
    _battery_names = [b.name for b in batteries]
    if len(set(_battery_names)) != len(_battery_names):
        msg = f"`batteries` entries must have unique names, got {_battery_names}"
        raise ValueError(msg)

    for cfg in (solar, *loads, *sheddable_loads):
        arr_name = "forecast_kw"
        arr = getattr(cfg, arr_name)
        if len(arr) != n:
            label = getattr(cfg, "name", cfg.__class__.__name__)
            msg = f"{label}: forecast_kw has {len(arr)} periods, expected {n} (PeriodGrid mismatch)"
            raise ValueError(msg)
    for arr, label in (
        (grid.import_price, "grid.import_price"),
        (grid.export_price, "grid.export_price"),
    ):
        if len(arr) != n:
            msg = f"{label} has {len(arr)} periods, expected {n} (PeriodGrid mismatch)"
            raise ValueError(msg)
    for al in adequacy_loads:
        if al.deadline_period >= n:
            msg = f"Adequacy load '{al.name}': deadline_period ({al.deadline_period}) is outside this PeriodGrid (0..{n - 1})"
            raise ValueError(msg)
        # nimbus issue #612: same bounds check, per window -- elements.py
        # can't check this at construction time either (no PeriodGrid to
        # check against there, same reasoning as deadline_period above).
        if al.windows is not None:
            for i, w in enumerate(al.windows):
                if w.deadline_period >= n:
                    msg = (
                        f"Adequacy load '{al.name}': windows[{i}].deadline_period "
                        f"({w.deadline_period}) is outside this PeriodGrid (0..{n - 1})"
                    )
                    raise ValueError(msg)
    # nimbus issue #356 (Mark Purcell): elements.py's own BatteryConfig
    # validation checks terminal_value_period_indices for >= 0 and
    # duplicates, but can't check `< n` there -- it has no PeriodGrid to
    # check against at construction time (mirrors why deadline_period's
    # own bounds check, above, also lives here rather than on
    # AdequacyLoad itself). Without this, a stale index from a shorter
    # horizon (verified: [0, 99] on a 4-period grid) reaches soc[idx]
    # deep inside the terminal-value construction below as a raw,
    # unhelpful IndexError instead of a clear config error here.
    for b in batteries:
        if b.terminal_value_period_indices is not None:
            for idx in b.terminal_value_period_indices:
                if idx >= n:
                    msg = f"BatteryConfig '{b.name}'.terminal_value_period_indices: index {idx} is outside this PeriodGrid (0..{n - 1})"
                    raise ValueError(msg)

    alignment = _align_previous_periods(periods, previous_plan)

    # nimbus issue #1990: the derived penalty's rates other than the two grid
    # prices, kept so the offer curve can re-derive it at a swept price. None
    # when the caller set the penalty, which then does not move with price.
    soft_soc_other_rates: list[float] | None = None
    if soft_soc_penalty_per_kwh is None:
        # See DEFAULT_SOFT_SOC_PENALTY_MULTIPLIER's own comment for why
        # this takes the max across every real $/kWh signal in play, not
        # import price alone -- max(..., 0.01) is a genuine floor only,
        # for the degenerate all-zero-price case (e.g. a synthetic test
        # with every price at 0.0), so the penalty is never literally
        # zero and this mechanism can still do its job.
        candidate_rates = [
            float(np.max(grid.import_price)) if len(grid.import_price) else 0.0,
            float(np.max(grid.export_price)) if len(grid.export_price) else 0.0,
        ]
        for b in batteries:
            if b.terminal_value_breakpoints is not None:
                candidate_rates.append(
                    max(rate for _width, rate in b.terminal_value_breakpoints)
                )
            # The flat salvage is a terminal-value rate too. Left out, a
            # salvage above 10x every price overfills Max SoC to earn it:
            # 0.80 kWh against 0.75 at zero prices and a $0.25 salvage (found
            # by tests/v2's bounds property, #1837).
            candidate_rates.append(float(b.salvage_value))
        soft_soc_other_rates = candidate_rates[2:]
        soft_soc_penalty_per_kwh = soft_soc_penalty(
            grid.import_price, grid.export_price, soft_soc_other_rates
        )

    p = LPProblem()
    # #2552: a main plan that stalls proving its last fraction of a cent keeps
    # the plan it has (lp.MAIN_PLAN_STALL_SECONDS).
    p.stall_accept_after_seconds = MAIN_PLAN_STALL_SECONDS
    p.stall_accept_mip_gap = MAIN_PLAN_STALL_MIP_GAP

    # nimbus issue #694: whether the household's price-spike override
    # (#567) is genuinely active for THIS solve's period 0 -- computed
    # once, up front, because both the per-battery discharge/charge pin
    # below AND grid_export[0]'s own bounds (further down) need the same
    # fact. Mirrors the per-iteration `spike_active_now` the batteries
    # loop below computes for b_idx==0 exactly (only ever batteries[0],
    # only ever period 0, see BatteryConfig.spike_override_discharge_kw's
    # own docstring) -- kept as a single upfront bool rather than reached
    # for out of the loop's own per-iteration variable, since grid_export
    # construction happens in a separate loop further down and needs
    # this fact whether or not any battery iteration happens to run
    # first.
    spike_overrides_p2p_at_t0 = bool(batteries) and (
        batteries[0].available and batteries[0].spike_override_discharge_kw is not None
    )

    # HARD gate against charging during a fixed_export_kw (P2P-committed)
    # period -- 2026-08-22, real live incident: with only grid_export[t]
    # pinned (below), nothing stopped the LP from ALSO importing grid
    # power and charging the battery during the same committed-export
    # period whenever the terminal-value mechanism's implied $/kWh for a
    # higher end-of-day SoC outweighed the real cost -- confirmed live via
    # the pushed forecast's own net_cost field actually going POSITIVE
    # during the charge (0.47-0.89 $/period) vs. the -0.08 to -0.42 $/period
    # it was making right before, i.e. this was never a real economically
    # rational trade the LP correctly found, it was the terminal-value
    # incentive overriding real near-term economics because charging was
    # simply never taken off the table. lb=ub=0.0 technique already used
    # elsewhere in this file for a disabled battery/charge (see the
    # adequacy-load comment below) -- makes this mathematically impossible
    # for the LP to choose, not just costed against, matching what the
    # REAL p2p_battery_sell_5pm_midnight automation already does (always
    # VPP-Discharge, never charge, for its entire committed window).
    # nimbus issue #467: one 5-variable family PER battery, name-keyed --
    # same dict[str, list[str]] pattern as adequacy_vars below. Only
    # batteries[0] gets the P2P fixed-export charge gate (see this
    # function's own docstring, "batteries" paragraph, for the open
    # household decision this encodes); every other battery charges
    # under its own plain max_charge_kw ceiling.
    charge_vars: dict[str, list[str]] = {}
    discharge_vars: dict[str, list[str]] = {}
    soc_vars: dict[str, list[str]] = {}
    underfill_vars: dict[str, list[str]] = {}
    soc_floors: dict[str, NDArray[np.float64]] = {}
    overfill_vars: dict[str, list[str]] = {}
    for b_idx, b in enumerate(batteries):
        # nimbus issue #563 item 2 / #779: b.available=False makes both
        # directions mathematically impossible (ub=0.0), the same
        # "hard-impossible" technique the P2P fixed-window charge gate
        # below already uses -- see BatteryConfig's own `available`
        # docstring. #779 narrows this from always-whole-horizon to a
        # bounded PREFIX of periods when `unavailable_until_period_index`
        # is set (an away EV excluded only for the next ~hour, not the
        # rest of the plan) -- `None` (the default) keeps the original
        # whole-horizon gate for every period, byte-identical to before.
        if b.available:
            gated_periods: frozenset[int] = frozenset()
        elif b.unavailable_until_period_index is None:
            gated_periods = frozenset(range(n))
        else:
            gated_periods = frozenset(range(min(b.unavailable_until_period_index, n)))
        # nimbus issue #467: a genuine per-period away-window mask, UNIONed
        # onto whatever prefix/whole-horizon gate the three branches above
        # already produced (see BatteryConfig.unavailable_period_indices'
        # own docstring for the full precedence table). This is what lets
        # the ORACLE re-solve see the same multi-trip away windows the
        # scorer's reconstruction side already masks per-period -- before
        # this, the two halves genuinely disagreed about where an EV was on
        # any day with more than one trip, letting the oracle "charge" a car
        # that was demonstrably out driving.
        #
        # Clipped to this solve's own horizon: the mask is built from a
        # real calendar day's periods, but a given solve may be shorter
        # (a manual short-window solve, or the tail of a rolling horizon).
        # An out-of-range index is a normal, expected case -- the same
        # posture must_have_soc_by_period_index already takes -- not an
        # error.
        if b.unavailable_period_indices:
            gated_periods = gated_periods | frozenset(
                t for t in b.unavailable_period_indices if 0 <= t < n
            )
        # nimbus issue #567: a real-time "sell into a price spike, right
        # now" household decision -- only ever period 0, only ever
        # batteries[0] (see BatteryConfig.spike_override_discharge_kw's
        # own docstring for the full mechanism/scoping). Pins BOTH
        # variables at t==0 to make the override mathematically
        # impossible to deviate from, the same hard-pin technique the
        # P2P fixed-export charge gate immediately below already uses --
        # not merely costed against.
        spike_override_kw = b.spike_override_discharge_kw
        spike_active_now = b_idx == 0 and b.available and spike_override_kw is not None
        # #2652: a vehicle's own per-period ceilings (None: no change).
        charge_limit = _period_limit(b.charge_limit_kw_by_period)
        discharge_limit = _period_limit(b.discharge_limit_kw_by_period)
        # mypy issue #384-adjacent: spike_active_now already guarantees
        # spike_override_kw is not None wherever it's actually read below,
        # but mypy can't follow that through a separately-stored bool --
        # a real float pinned once here (only meaningful when spike_
        # active_now is True) sidesteps the false-positive Optional
        # narrowing error without an unchecked `# type: ignore`.
        spike_override_value = (
            spike_override_kw if spike_override_kw is not None else 0.0
        )
        # Period 0's floor is at most what the same-period wash-trade guard
        # lets this battery draw: initial SoC above min_soc_kwh (see the
        # "Same-period wash-trade prevention" rows below). A hard floor above
        # that cap made the whole plan infeasible, so an armed spike with the
        # battery within one period of its minimum published no plan at all
        # (found by tests/v2's spike property, #1837). It discharges what it
        # can instead; at the floor, nothing.
        spike_floor_value = spike_override_value
        if n > 0 and float(hours[0]) > 0:
            spike_floor_value = min(
                spike_override_value,
                max(0.0, b.initial_soc_kwh - b.min_soc_kwh)
                * b.discharge_efficiency
                / float(hours[0]),
            )
        charge_vars[b.name] = [
            p.add_variable(
                f"battery_charge_{b.name}_{t}",
                lb=0.0,
                ub=0.0
                if t in gated_periods or (spike_active_now and t == 0)
                else charge_limit(
                    t,
                    p2p_export.charging_ub_during_fixed_window(t, grid, b.max_charge_kw)
                    if b_idx == 0
                    else b.max_charge_kw,
                ),
            )
            for t in range(n)
        ]
        discharge_vars[b.name] = [
            p.add_variable(
                f"battery_discharge_{b.name}_{t}",
                # nimbus issue #953 (Mark Purcell, 48-hour IV&V #950):
                # `t not in gated_periods` is load-bearing here, not
                # defensive. Before it, `lb` was set from the spike-
                # override condition ALONE while `ub` checked the gate
                # first -- so a battery with both a positive
                # `spike_override_discharge_kw` and period 0 inside
                # `unavailable_period_indices` got lb > ub (a positive
                # floor against a zero ceiling), which `add_variable`
                # rejects outright:
                #
                #   ValueError: Variable 'battery_discharge_home_0'
                #   has lb=5.0 > ub=0.0
                #
                # A hard failure of the whole solve, then, rather than a
                # wrong number -- the plan does not degrade, it does not
                # arrive.
                #
                # Unreachable today only because the two mechanisms sit
                # on disjoint call sites (the spike override is set on
                # the live-forward "home" construction, the mask only on
                # the oracle re-solve's). Either being extended would
                # make it reachable, which is exactly why it is worth
                # closing now rather than after.
                #
                # The gate deliberately WINS over the override: a
                # battery that is away cannot discharge, whatever the
                # price is doing. That makes "the car is out and prices
                # spiked" a well-defined no-discharge period rather than
                # an error, and it is what #467 already says the mask
                # does -- "composes as a UNION with the existing gates".
                #
                # Note `charge_vars` above is NOT a template for this:
                # charge has no `lb` override at all, because a spike
                # override raises a *minimum discharge* and never a
                # minimum charge. The two constructions are legitimately
                # different in shape; only one of them had been taught
                # about the mask.
                lb=(
                    discharge_limit(t, spike_floor_value)
                    if spike_active_now and t == 0 and t not in gated_periods
                    else 0.0
                ),
                ub=0.0
                if t in gated_periods
                else discharge_limit(
                    t,
                    spike_override_value
                    if spike_active_now and t == 0
                    else b.max_discharge_kw,
                ),
            )
            for t in range(n)
        ]
        # #2652: a vehicle's per-plug discharge budgets: what is left of this
        # plug-in across the periods before a replug may be assumed, then one
        # plug-in's worth per assumed replug.
        for budget_index, (budget_periods, budget_kwh) in enumerate(
            b.discharge_budgets or ()
        ):
            budget_terms = {
                discharge_vars[b.name][t]: float(hours[t])
                for t in sorted(budget_periods)
                if 0 <= t < n
            }
            if budget_terms:
                p.add_ub_constraint(
                    budget_terms,
                    budget_kwh,
                    name=f"discharge_budget_{b.name}_{budget_index}",
                )
        # nimbus issue #1417: diagnostic period-0 pin -- see BatteryConfig.
        # period0_pin_net_kw. Equality ROWS rather than bounds, so a pin the
        # other constraints cannot meet shows up as a non-optimal status on
        # the diagnostic re-solve instead of an lb > ub ValueError.
        # Any battery (13 Dec 2026): it was batteries[0] only, so the pin the
        # cars' keep rule (#2794) set on a car was dropped, and its "pinned"
        # re-solve was the free plan again, judged "kept" at no cost.
        if (
            b.available
            and b.period0_pin_net_kw is not None
            and n > 0
            and 0 not in gated_periods
            and not spike_active_now
        ):
            pin = float(b.period0_pin_net_kw)
            # #1654 step 2: the same pin over the expected dwell (period 0
            # only, as before, unless period0_pin_periods says more). A gated
            # period ends the run: something real already fixes it.
            for t in range(min(max(int(b.period0_pin_periods), 1), n)):
                if t in gated_periods:
                    break
                suffix = "" if t == 0 else f"_t{t}"
                p.add_eq_constraint(
                    {charge_vars[b.name][t]: 1.0},
                    max(-pin, 0.0),
                    name=f"period0_pin_charge_{b.name}{suffix}",
                )
                p.add_eq_constraint(
                    {discharge_vars[b.name][t]: 1.0},
                    max(pin, 0.0),
                    name=f"period0_pin_discharge_{b.name}{suffix}",
                )
        # nimbus issue #328 (Mark Purcell): soc[t]'s only HARD bound is
        # now the true physical range [0, capacity_kwh] -- min_soc_kwh/
        # max_soc_kwh are enforced as a SOFT preference via underfill/
        # overfill below, not a bound on this variable itself. See
        # build_plan()'s own docstring ("soft_soc_penalty_per_kwh") for
        # the full design and why this replaces the pre-#328 hard bound.
        soc_vars[b.name] = [
            p.add_variable(f"battery_soc_{b.name}_{t}", lb=0.0, ub=b.capacity_kwh)
            for t in range(n)
        ]
        # underfill[t] = max(0, min_soc_kwh - soc[t]), overfill[t] =
        # max(0, soc[t] - max_soc_kwh) -- both genuinely pinned to their
        # exact max(0, ...) value (not just upper-bounded) because
        # they're COSTED below: minimizing total cost always drives a
        # costed, otherwise-unconstrained-from-above slack variable down
        # to the smallest value its own constraint permits, which is
        # exactly the true violation amount. This same "pinned by cost +
        # one-sided inequality" property is what makes it safe to reuse
        # underfill[idx] inside the terminal-value segment-fill
        # construction and the discharge wash-trade guard further below,
        # instead of just being a standalone floor penalty -- see each
        # of those sites' own comments for why a naive re-relaxation
        # there would otherwise reopen a real gaming vector (the LP
        # could otherwise "unlock" extra terminal-value credit, or extra
        # discharge headroom, by pretending SoC is lower than it really
        # is).
        soc_floors[b.name] = soc_floor_kwh(b, hours)
        underfill_vars[b.name] = [
            p.add_variable(
                f"battery_soc_underfill_{b.name}_{t}", lb=0.0, ub=b.min_soc_kwh
            )
            for t in range(n)
        ]
        overfill_vars[b.name] = [
            p.add_variable(
                f"battery_soc_overfill_{b.name}_{t}",
                lb=0.0,
                ub=b.capacity_kwh - b.max_soc_kwh,
            )
            for t in range(n)
        ]
        for t in range(n):
            # soc[t] + underfill[t] >= min_soc_kwh (the recovery floor before it)
            p.add_ub_constraint(
                {soc_vars[b.name][t]: -1.0, underfill_vars[b.name][t]: -1.0},
                -float(soc_floors[b.name][t]),
                name=shadow_prices.soc_min_row(b.name, t),
            )
            # soc[t] - overfill[t] <= max_soc_kwh
            p.add_ub_constraint(
                {soc_vars[b.name][t]: 1.0, overfill_vars[b.name][t]: -1.0},
                b.max_soc_kwh,
                name=shadow_prices.soc_max_row(b.name, t),
            )
            # nimbus issue #338: the penalty is a bare $/kWh on the
            # STATE violation, deliberately NOT scaled by hours[t] -- see
            # this constant's own original comment (git history) for the
            # full "production 5-minute grid" dominance reasoning, which
            # applies identically per-battery here.
            p.set_cost(underfill_vars[b.name][t], soft_soc_penalty_per_kwh)
            p.set_cost(overfill_vars[b.name][t], soft_soc_penalty_per_kwh)
        _add_soft_reserve(p, b, soc_vars[b.name], n)
        _add_reserve_hourly_cost(p, b, soc_vars[b.name], hours)
        _add_overnight_need(p, b, soc_vars[b.name], n)
        _add_charge_by(p, b, soc_vars[b.name], n)
    # A P2P-pinned period's export is NET export: no ordinary grid import
    # alongside it (see p2p_export.grid_import_ub's docstring).
    grid_import = [
        p.add_variable(
            f"grid_import_{t}",
            lb=0.0,
            ub=p2p_export.grid_import_ub(
                t,
                grid,
                float(import_limit_arr[t]),
                override_p2p=(t == 0 and spike_overrides_p2p_at_t0),
            ),
        )
        for t in range(n)
    ]
    # nimbus issue #390 (Mark Purcell): grid_import[t]'s hard ub above has no
    # slack -- a load the forecaster extrapolated above `import_limit_kw +
    # max_discharge_kw + solar_kw` for longer than the battery's own energy
    # can cover makes the WHOLE horizon infeasible, discarding every other,
    # perfectly feasible period along with it. Confirmed live: a 40-minute
    # EV-charging transient extrapolated flat overnight by the recursive
    # load forecaster (a separate, real forecaster bug, tracked and fixed
    # independently) needed ~90 kWh of battery support the pack didn't have
    # -- 46 minutes with no usable plan at all, including every solve cycle
    # for the next few genuinely-feasible hours.
    #
    # `grid_import_excess[t]` is a real, unbounded release valve: energy the
    # LP can draw above the configured cap, at a real cost (its own price
    # below, set once `effective_import_price` exists) plus a heavy penalty
    # -- so a genuine, unavoidable spike costs a lot and shows up as a real
    # number (`Plan.import_cap_breach_kwh`) rather than discarding the whole
    # plan. The LP will only ever reach for this when `grid_import[t]` is
    # already pinned at its own ub AND the battery/solar combination can't
    # cover the rest -- during any normal period it stays at 0 for free,
    # since using it always costs strictly more than staying within the
    # configured cap.
    grid_import_excess = [
        p.add_variable(f"grid_import_excess_{t}", lb=0.0) for t in range(n)
    ]
    # fixed_export_kw (see elements.py's own GridConfig docstring for the
    # full "P2P needs a constant, pre-committed rate, not a price-chased
    # one" finding) -- a period with a real (non-NaN) fixed value gets
    # BOTH lb and ub of its own grid_export[t] variable pinned to exactly
    # that number at construction time, forcing the LP to treat that
    # period's export rate as a given rather than a free decision. Every
    # other period (fixed_export_kw is None, or that period's own entry
    # is NaN) keeps the normal [0, export_limit_kw] bounds, byte-
    # identical to before this field existed.
    #
    # nimbus issue #694: period 0 is the one exception -- when the
    # household's price-spike override is genuinely active this solve
    # (spike_overrides_p2p_at_t0, computed once above), a real P2P
    # commitment's own pin turns into a FLOOR (lb=committed rate,
    # ub=export_limit_kw) rather than an exact value, for period 0 only.
    # P2P still "remains" -- the committed rate is still a guaranteed
    # minimum, per the household's own explicit instruction -- but export
    # can now rise above it to carry whatever battery_discharge_home_0
    # (hard-pinned to the configured spike rate just above) produces
    # beyond what the P2P commitment alone was already moving.
    grid_export = []
    # nimbus #1761: a positive block pin is a floor the LP may fall short of
    # at a price, never a hard lower bound. The wash-trade row below forbids
    # grid import from funding export, and charging is gated inside the block,
    # so a battery too empty to deliver the whole block made the model
    # infeasible and the published plan 0 kW everywhere (reference household,
    # 14 Oct 2026). `block_short[t]` is costed below at more than any other
    # way out, so a block the battery can fund is still delivered exactly.
    block_short: dict[int, str] = {}
    for t in range(n):
        export_lb, export_ub = p2p_export.grid_export_bounds(
            t,
            grid,
            float(export_limit_arr[t]),
            override_p2p=(t == 0 and spike_overrides_p2p_at_t0),
        )
        floor = max(0.0, export_lb)
        grid_export.append(
            p.add_variable(
                f"grid_export_{t}", lb=0.0 if floor else export_lb, ub=export_ub
            )
        )
        if floor:
            block_short[t] = p.add_variable(f"p2p_block_short_{t}", lb=0.0, ub=floor)
            # -grid_export[t] - block_short[t] <= -floor
            p.add_ub_constraint(
                {grid_export[t]: -1.0, block_short[t]: -1.0},
                -floor,
                name=f"p2p_block_floor_t{t}",
            )

    # Two-tier export bonus (see elements.py's own GridConfig docstring,
    # "export_bonus_price / export_bonus_volume_kwh") -- export_bonus[t]
    # is bounded by grid_export[t] itself just below (added as a real
    # constraint, not a variable upper bound, since grid_export[t] is
    # itself a variable not a constant); the cumulative volume cap is
    # added further below alongside the other whole-horizon constraints.
    has_export_bonus = p2p_export.has_export_bonus(grid)
    export_bonus = (
        [
            p2p_export.add_export_bonus_variable(
                p, f"export_bonus_{t}", float(export_limit_arr[t])
            )
            for t in range(n)
        ]
        if has_export_bonus
        else None
    )

    # Mechanism 3 (confidence-aware dispatch): solar's own EFFECTIVE
    # ceiling for what the LP can count on -- risk_aversion=0.0 or no
    # band present leaves this identical to solar.forecast_kw.
    effective_solar_kw = _risk_adjusted(
        solar.forecast_kw,
        solar.lower_kw,
        solar.upper_kw,
        risk_aversion,
        conservative="lower",
    )
    solar_used = [
        p.add_variable(f"solar_used_{t}", lb=0.0, ub=float(effective_solar_kw[t]))
        for t in range(n)
    ]

    # Price-risk hedging (see this function's own docstring for the full
    # "afternoons tend to run more expensive than forecast" household
    # finding, and the 2026-08-21 import/export split reasoning) -- each
    # side's own risk_aversion=0.0 or no band present leaves that side
    # identical to grid.import_price/export_price, used below in place of
    # the raw arrays wherever the LP's own cost/revenue is set.
    effective_import_price = _risk_adjusted_one_sided(
        grid.import_price,
        grid.import_price_upper,
        import_price_risk_aversion,
        direction="up",
    )
    effective_export_price = _risk_adjusted_one_sided(
        grid.export_price,
        grid.export_price_lower,
        export_price_risk_aversion,
        direction="down",
    )
    export_floor_penalty = export_floor_penalty_rates(
        effective_export_price, grid.export_floor_price
    )
    # A committed export (a P2P block's fixed rate) is not a choice the floor
    # can change: no penalty there, so it neither moves a decision nor shows
    # up as a cost (household, 20 Oct 2026). Except period 0 under a spike
    # override (#694): there the commitment is a floor, not a pin, and export
    # above it is free, so the floor stays live (Mark Purcell, #1924). On the
    # committed part it is then a constant, which changes no decision and is
    # left out of the published plan cost like the rest of the penalty.
    export_floor_exempt0 = False  # #1990: read again by the offer curve
    # nimbus #2228 (Mark Purcell, review of #2229): the battery sell margin
    # skips the same committed periods. A sale already promised at an agreed
    # price is not the forecast trade either guard-rail is there to stop.
    sell_margin_exempt = np.zeros(n, dtype=bool)
    if grid.fixed_export_kw is not None:
        committed = np.asarray(grid.fixed_export_kw, dtype=float)[:n] > 0
        if spike_overrides_p2p_at_t0 and n:
            committed[0] = False
        export_floor_exempt0 = bool(n and committed[0])
        export_floor_penalty = np.where(committed, 0.0, export_floor_penalty)
        sell_margin_exempt[: len(committed)] = committed

    # Curtailment is not free (`solar_curtailment_rates`): every kW of solar
    # the plan leaves unused is its own priced variable, with
    # `solar_used + curtailed == effective solar`. Only periods with solar
    # carry one.
    solar_curtailed_vars: dict[int, str] = {}
    curtailment_rates = solar_curtailment_rates(effective_export_price)
    pinned = solar_outlet_pinned(grid, n, spike_overrides_p2p_at_t0)
    for t in range(n):
        if float(effective_solar_kw[t]) <= 0.0:
            continue
        # Curtailment step 2: a site that can't hold solar back on Nimbus's
        # say-so (`SolarConfig.can_curtail` False) only loses what its export
        # limit clips. `solar_clip_bound` gives that upper bound and, when it
        # is above 0, a row that makes clipping need the export at its limit.
        may_hold = solar.can_curtail or bool(pinned[t])
        clip_cap = solar_clip_bound(
            may_hold, float(effective_solar_kw[t]), float(export_limit_arr[t])
        )
        held = p.add_variable(
            f"solar_curtailed_{t}",
            lb=0.0,
            ub=clip_cap,
            cost=float(curtailment_rates[t]) * float(hours[t]),
        )
        p.add_eq_constraint(
            {solar_used[t]: 1.0, held: 1.0},
            float(effective_solar_kw[t]),
            name=f"solar_curtailed_t{t}",
        )
        if not may_hold and clip_cap > 0.0:
            # held / clip_cap of the way to a full clip needs at least that
            # share of the export limit going out: a whole clip needs the
            # export at its limit, as on the inverter.
            p.add_ub_constraint(
                {held: float(export_limit_arr[t]) / clip_cap, grid_export[t]: -1.0},
                0.0,
                name=f"solar_clip_needs_export_t{t}",
            )
        solar_curtailed_vars[t] = held

    # Mechanism 3 continued: sheddable loads' own effective (pessimistic-
    # leaning) demand -- both the shed ceiling and the balance-equation
    # contribution are computed from this, so "how much of this load MUST
    # stay served" scales consistently with whatever the LP is actually
    # planning to serve. Reporting (served_kw/shed_kw below) still uses
    # the RAW forecast, matching solar_curtailed_kw's own treatment.
    shed_vars: dict[str, list[str]] = {}
    effective_shed_forecast: dict[str, NDArray[np.float64]] = {}
    # nimbus issue #492 (Signals 3/7 of #489): each load's own real
    # per-period upper bound, kept alongside shed_vars/adequacy_vars
    # (below) so LoadSignals' own intent-band classification can read
    # the SAME ub the LP itself was built against, not re-derive it.
    load_ub: dict[str, list[float]] = {}
    for sl in sheddable_loads:
        # Point forecast, as for plain loads below (household, 12 Oct 2026).
        eff = np.asarray(sl.forecast_kw, dtype=float)
        effective_shed_forecast[sl.name] = eff
        max_shed = [(1.0 - sl.min_fraction) * float(eff[t]) for t in range(n)]
        shed_vars[sl.name] = [
            p.add_variable(f"shed_{sl.name}_{t}", lb=0.0, ub=max_shed[t])
            for t in range(n)
        ]
        load_ub[sl.name] = max_shed

    # Adequacy loads (2026-08-16, direct response to real feedback -- see
    # AdequacyLoadConfig's own docstring). No forecast at all: a power
    # variable per period, forced to exactly 0 outside
    # [earliest_period, deadline_period] via a zero-width bound (same
    # lb=ub=0.0 technique already used elsewhere in this file for a
    # disabled battery/charge), free to be anything in [0, max_power_kw]
    # within the window -- the LP itself decides WHEN to run it, subject
    # only to the deadline constraint added below (real cost zero unless
    # a caller explicitly costs it via a load-specific mechanism, none
    # exists yet -- see the module's own "not yet built" notes).
    # nimbus issue #477: `allowed`, when given, replaces the plain
    # earliest_period<=t<=deadline_period window for this bound only --
    # see AdequacyLoadConfig's own docstring on why the deadline
    # constraint below still sums through deadline_period regardless.
    # nimbus issue #612: `windows`, when given, replaces BOTH the single
    # earliest/deadline pair above AND `allowed` for this bound -- a
    # period is allowed to draw power if it falls inside ANY of the
    # load's own windows (they're already validated non-overlapping and
    # in order in AdequacyLoadConfig.__post_init__), 0 otherwise.
    adequacy_vars: dict[str, list[str]] = {}
    for al in adequacy_loads:
        if al.windows is not None:
            ub_list = [
                al.max_power_kw
                if any(w.earliest_period <= t <= w.deadline_period for w in al.windows)
                else 0.0
                for t in range(n)
            ]
            adequacy_vars[al.name] = [
                p.add_variable(f"adequacy_{al.name}_{t}", lb=0.0, ub=ub_list[t])
                for t in range(n)
            ]
            load_ub[al.name] = ub_list
            continue
        ub_list = [
            al.max_power_kw
            if (
                bool(al.allowed[t])
                if al.allowed is not None
                else al.earliest_period <= t <= al.deadline_period
            )
            else 0.0
            for t in range(n)
        ]
        adequacy_vars[al.name] = [
            p.add_variable(f"adequacy_{al.name}_{t}", lb=0.0, ub=ub_list[t])
            for t in range(n)
        ]
        load_ub[al.name] = ub_list
    # nimbus issue #613 item 2: a small earliness preference on every
    # adequacy load's own power variable -- see DEFAULT_ADEQUACY_
    # EARLINESS_BUDGET_KW's own docstring for the full derivation. Cost
    # per period t is `budget_per_hour * elapsed_hours[t]` ($/kWh scaled
    # to this period's own duration, same unit convention as every other
    # per-period cost in this function, e.g. adequacy_credit_*'s own
    # `value_arr[t] * hours[t]`), where `elapsed_hours[t]` is the real
    # time from right now (period 0's own start) to period t's own
    # start -- period 0 itself always costs exactly 0 (never penalized
    # for running immediately), and the LATEST period in the whole
    # horizon costs exactly `adequacy_earliness_budget_kw` more, by
    # construction, regardless of any individual load's own earliest/
    # deadline window. Applied unconditionally to every adequacy load,
    # windowed or not -- deliberately no opt-out field (the issue's own
    # explicit ask: "No field for the household to set").
    #
    # A windowed load's own later windows (nimbus issue #612) still work
    # correctly here with this same GLOBAL, period-0-anchored elapsed_
    # hours array: each window's own deadline constraint and shortfall
    # slack are already independent per-window (see the deadline-
    # constraint block below), so within any one window this array is
    # still monotonically increasing with t, which is the only property
    # this cost term needs to correctly bias that window's own delivery
    # toward its own earliest feasible periods -- the fact that a later
    # window's periods carry a bigger absolute elapsed_hours value than
    # an earlier window's never matters, since the two windows never
    # compete for the same shortfall slack or deadline constraint.
    if adequacy_loads and adequacy_earliness_budget_kw > 0.0:
        horizon_hours = float(np.sum(hours))
        if horizon_hours > 0.0:
            elapsed_hours = np.concatenate(
                ([0.0], np.cumsum(hours, dtype=np.float64)[:-1])
            )
            earliness_rate = adequacy_earliness_budget_kw / horizon_hours
            for al in adequacy_loads:
                for t in range(n):
                    cost = earliness_rate * float(elapsed_hours[t]) * float(hours[t])
                    if cost != 0.0:
                        if _use_secondary_costs:
                            p.set_secondary_cost(adequacy_vars[al.name][t], cost)
                        else:
                            p.set_cost(adequacy_vars[al.name][t], cost)
    # nimbus issue #769: the per-load "do not defer unless it saves more
    # than $X" threshold (household decision 2026-09-15). Sits ALONGSIDE
    # #613's global tie-break above rather than replacing it -- that term
    # still covers non-windowed loads and is negligible at this scale.
    #
    # Where #613 normalises across the whole solve horizon and caps
    # itself below the smallest price difference this codebase treats as
    # meaningful, this normalises across THE LOAD'S OWN WINDOW and is
    # deliberately allowed to exceed that line. On a 4 kWh target a $1
    # threshold is 25 c/kWh of spread; it will override real price
    # signals, which is exactly what was asked for. See
    # AdequacyLoadConfig.min_deferral_saving_dollars' own comment for
    # why that is a decision rather than a bug.
    #
    # rate = (X / target_kwh) / window_hours, applied as
    #     rate * (elapsed[t] - elapsed[window_start]) * hours[t]
    # so delivering the whole target at the window's opening costs 0 and
    # delivering all of it at the deadline costs exactly X.
    #
    # Per WINDOW, not per horizon: a #612 multi-window load gets the
    # same "$X to defer to the end" semantics inside each of its own
    # windows, which is the only reading that keeps the field's meaning
    # stable as windows are added. Periods outside every window are
    # skipped entirely -- the load cannot draw there anyway, and
    # anchoring them to some other window's start would price a
    # lateness that has no meaning.
    if adequacy_loads:
        elapsed_hours_769 = np.concatenate(
            ([0.0], np.cumsum(hours, dtype=np.float64)[:-1])
        )
        for al in adequacy_loads:
            threshold = float(getattr(al, "min_deferral_saving_dollars", 0.0) or 0.0)
            if threshold <= 0.0 or al.target_kwh <= 0.0:
                continue
            if al.windows is not None:
                spans = [(w.earliest_period, w.deadline_period) for w in al.windows]
            else:
                spans = [(al.earliest_period, al.deadline_period)]
            for first_p, last_p in spans:
                if not 0 <= first_p <= last_p < n:
                    continue
                window_hours = float(
                    elapsed_hours_769[last_p] - elapsed_hours_769[first_p]
                )
                if window_hours <= 0.0:
                    # A single-period window has no "later" to discourage.
                    continue
                rate = (threshold / al.target_kwh) / window_hours
                for t in range(first_p, last_p + 1):
                    lateness = float(elapsed_hours_769[t] - elapsed_hours_769[first_p])
                    cost = rate * lateness * float(hours[t])
                    if cost != 0.0:
                        # Deliberately a PRIMARY cost even when secondary
                        # costs are in play: this is meant to compete with
                        # real prices, and a secondary-objective term is by
                        # construction forbidden from changing the primary
                        # optimum -- which would make the field silently
                        # inert on exactly the installs that set it.
                        p.set_cost(adequacy_vars[al.name][t], cost)
    # nimbus issue #616 (semi-continuous + single-block, prior art:
    # EMHASS's treat_deferrable_load_as_semi_cont + set_deferrable_load_
    # single_constant): every real Controllable Load in this project is
    # commanded through a single on/off (or mode) service call --
    # switch.turn_on/turn_off, water_heater.set_operation_mode -- see
    # controllable_load_subentry.py's own device_entity selector comment
    # ("switch/water_heater today, climate expected later"). There is no
    # dimmer/number-domain dispatch path at all today, so letting an
    # AdequacyLoadConfig deliver a fractional power level (Mark's own
    # real report: 0.072, 0.384, 0.65, 0.65... kW across consecutive
    # periods for a device that can only ever be fully on or fully off)
    # was never a plan the household could actually execute -- not a
    # modelling convenience being given up, a bug being fixed. Two
    # constraints together: each period's power is EXACTLY 0 or EXACTLY
    # max_power_kw (never in between), and across its own [earliest_
    # period, deadline_period] window (or, for a #612 windowed load,
    # independently within EACH window -- same per-window independence
    # reasoning as the deadline constraint below) the load turns on at
    # MOST ONCE, so a household sees one clean block instead of several
    # short bursts burning #484's own daily activation cap on plan
    # artefacts. set_deferrable_startup_penalty (the third EMHASS
    # mechanism #616 names) is deliberately NOT implemented as a
    # separate priced field: with at-most-one-start already a HARD
    # constraint, there is nothing left for a penalty to discourage --
    # it would be a constant added to the objective with zero effect on
    # the solution. On by default, no household-facing field, same
    # "no consumer parameter" posture as #613's own earliness term.
    if adequacy_loads and adequacy_semi_continuous:
        for al in adequacy_loads:
            if al.windows is not None:
                block_ranges = [
                    list(range(w.earliest_period, w.deadline_period + 1))
                    for w in al.windows
                ]
            elif al.allowed is not None:
                block_ranges = [[t for t in range(n) if al.allowed[t]]]
            else:
                block_ranges = [list(range(al.earliest_period, al.deadline_period + 1))]
            for idxs in block_ranges:
                if not idxs:
                    continue
                on_vars = [
                    p.add_variable(f"adequacy_on_{al.name}_{t}", binary=True)
                    for t in idxs
                ]
                start_vars = [
                    p.add_variable(f"adequacy_start_{al.name}_{t}", binary=True)
                    for t in idxs
                ]
                for i, t in enumerate(idxs):
                    p.add_eq_constraint(
                        {
                            adequacy_vars[al.name][t]: 1.0,
                            on_vars[i]: -al.max_power_kw,
                        },
                        0.0,
                        name=f"adequacy_semicont_{al.name}_{t}",
                    )
                    # start[t] >= on[t] - on[t-1] (on[t-1] treated as 0
                    # when t-1 isn't itself part of this same contiguous
                    # `idxs` run -- e.g. a genuinely non-contiguous
                    # `allowed` mask -- so re-entering after a real gap
                    # correctly registers as a fresh start).
                    terms: dict[str, float] = {on_vars[i]: 1.0, start_vars[i]: -1.0}
                    if i > 0 and idxs[i - 1] == t - 1:
                        terms[on_vars[i - 1]] = -1.0
                    p.add_ub_constraint(
                        terms, 0.0, name=f"adequacy_start_link_{al.name}_{t}"
                    )
                p.add_ub_constraint(
                    {sv: 1.0 for sv in start_vars},
                    1.0,
                    name=f"adequacy_single_block_{al.name}_{idxs[0]}",
                )
    # nimbus issue #477: a soft shortfall slack per adequacy load,
    # replacing the old hard deadline constraint -- see
    # AdequacyLoadConfig's own docstring for the full "why" (matches
    # #390's grid_import_excess pattern). Bounded [0, target_kwh]: the
    # LP can never claim a shortfall larger than the target itself.
    #
    # nimbus issue #612: a windowed load gets its OWN shortfall slack
    # per window instead (adequacy_window_shortfall_vars below) -- one
    # window's own slack must never let a LATER window's target be met
    # for free, which sharing a single slack across windows would allow.
    # No single-load slack is created for a windowed load at all (it
    # would be a real, unused, always-slack variable -- harmless to
    # HiGHS but pointless to add).
    adequacy_shortfall_vars: dict[str, str] = {
        al.name: p.add_variable(
            f"adequacy_shortfall_{al.name}", lb=0.0, ub=al.target_kwh
        )
        for al in adequacy_loads
        if al.windows is None
    }
    for al in adequacy_loads:
        if al.windows is None:
            p.set_cost(adequacy_shortfall_vars[al.name], al.shortfall_price)
    adequacy_window_shortfall_vars: dict[str, list[str]] = {}
    for al in adequacy_loads:
        if al.windows is not None:
            adequacy_window_shortfall_vars[al.name] = [
                p.add_variable(
                    f"adequacy_shortfall_{al.name}_w{i}", lb=0.0, ub=w.target_kwh
                )
                for i, w in enumerate(al.windows)
            ]
            for var in adequacy_window_shortfall_vars[al.name]:
                p.set_cost(var, al.shortfall_price)
        # The value credit is every load's, windowed or not. #612's change
        # (#634, v0.94.206) put a windowed-only `continue` above this, so a
        # load with no windows lost its credit and ran only for its
        # shortfall price, never for its value (#1837's cutover check, 21
        # Oct 2026).
        if al.value_per_kwh is not None:
            # nimbus issue #606 (Mark Purcell, real finding: a 0.65kW
            # heat pump with value_per_kwh configured would have run at
            # MAX POWER in every single period the switchboard's shadow
            # price sat below the credited value -- crediting raw
            # power[t] directly, with nothing capping the total credited
            # energy at the load's own target_kwh, "keeps the load on at
            # max power in every cheap period and the published plan
            # overstates energy and cost" (issue's own words). The whole
            # POINT of value_per_kwh is "run early when it's cheap, not
            # forever" -- #482's own docstring already says as much
            # ("becomes a pure price-gated load... runs exactly where
            # the switchboard's own shadow price is <= this value"), but
            # nothing in the LP actually enforced the "only up to the
            # real target" half of that promise until now.
            #
            # Fix (Mark's own proposal 1, credited to EMHASS's
            # deferrable_load_max_cost / HAEO's consumption_cost
            # semantics per #603): a new served_credit[t] variable,
            # bounded above by power[t] each period (can never credit
            # more than what's actually delivered that period) AND by
            # the load's own real target_kwh in aggregate across the
            # whole window (can never credit more, cumulatively, than
            # the load genuinely needs) -- the credit is paid on
            # served_credit, never on raw power directly. A load that
            # genuinely wants to run past its target for real ongoing
            # value should set a per-period value on a LoadConfig/
            # SheddableLoadConfig instead; an AdequacyLoadConfig's whole
            # identity is a bounded, one-time target, and this credit
            # must respect that same bound, not quietly exceed it.
            value_arr = np.broadcast_to(
                np.asarray(al.value_per_kwh, dtype=np.float64), (n,)
            )
            credit_vars = [
                p.add_variable(
                    f"adequacy_credit_{al.name}_{t}", lb=0.0, ub=al.max_power_kw
                )
                for t in range(n)
            ]
            for t in range(n):
                p.add_ub_constraint(
                    {credit_vars[t]: 1.0, adequacy_vars[al.name][t]: -1.0},
                    0.0,
                    name=f"adequacy_credit_le_power_{al.name}_{t}",
                )
                p.set_cost(credit_vars[t], -float(value_arr[t]) * hours[t])
            # nimbus issue #612: a windowed load's real cumulative target
            # across the whole horizon is the SUM of its own windows, not
            # the single legacy target_kwh field (which windows replaces
            # for bounding/deadline purposes elsewhere in this function)
            # -- capping credit at the single-window figure here would
            # under-cap a multi-day load's real earned credit.
            credit_cap = (
                sum(w.target_kwh for w in al.windows)
                if al.windows is not None
                else al.target_kwh
            )
            p.add_ub_constraint(
                {credit_vars[t]: hours[t] for t in range(n)},
                credit_cap,
                name=f"adequacy_credit_cap_{al.name}",
            )

    # ---- Per-real-calendar-day cumulative energy cap (nimbus issue
    # #482 -- see AdequacyLoadConfig's own max_kwh_per_day docstring for
    # the full "why per-day, why separate from windows" reasoning; same
    # implementation pattern as GridConfig's own export_bonus_volume_kwh
    # two-tier cap above/in p2p_export.py). Groups every period this
    # load HAS a variable for (adequacy_vars[al.name][t] is already
    # forced to 0 outside the load's own allowed/windowed periods by its
    # own upper bound, so including every t here is harmless -- those
    # terms just contribute 0) by periods.period_starts' own real
    # calendar date, one independent <= constraint per real day. Falls
    # back to ONE global constraint across the whole horizon when
    # `periods.start is None` -- no way to know where a real day
    # boundary falls without real timestamps, same honest fallback
    # convention as export_bonus_volume_kwh's own. No tie-break added
    # here (unlike export_bonus's own latest-preferred bias): a
    # price-gated load already has its own natural preference for
    # cheaper/higher-value periods via value_per_kwh's credit, and a
    # non-price-gated load with this cap set has no equivalent "prefer
    # which period" signal this cap should be inventing one for.
    for al in adequacy_loads:
        if al.max_kwh_per_day is None:
            continue
        starts = periods.period_starts
        if starts is None:
            p.add_ub_constraint(
                {adequacy_vars[al.name][t]: hours[t] for t in range(n)},
                al.max_kwh_per_day,
                name=f"adequacy_max_kwh_per_day_{al.name}_global",
            )
            continue
        by_day: dict[date, list[int]] = {}
        for t in range(n):
            by_day.setdefault(starts[t].date(), []).append(t)
        for day_date, day_indices in by_day.items():
            p.add_ub_constraint(
                {adequacy_vars[al.name][t]: hours[t] for t in day_indices},
                al.max_kwh_per_day,
                name=f"adequacy_max_kwh_per_day_{al.name}_{day_date.isoformat()}",
            )

    # ---- Shared-circuit caps (SharedCircuitConfig, see its own
    # docstring) -- a real, physical headroom limit on the COMBINED power
    # of two or more adequacy loads at every single period, independent
    # of each member's own already-enforced individual max_power_kw. A
    # member_names entry not present in adequacy_vars is a real caller
    # mistake (a shared circuit referencing a load that was never passed
    # in adequacy_loads) -- raised here, loud and immediate, rather than
    # silently skipped or treated as a zero-power member.
    for sc in shared_circuits:
        missing = [name for name in sc.member_names if name not in adequacy_vars]
        if missing:
            msg = (
                f"Shared circuit '{sc.name}' references adequacy load(s) "
                f"{missing!r} that were not found in adequacy_loads -- "
                "every member_names entry must match a configured "
                "AdequacyLoadConfig's own name"
            )
            raise ValueError(msg)
        for t in range(n):
            terms = {adequacy_vars[name][t]: 1.0 for name in sc.member_names}
            p.add_ub_constraint(
                terms,
                sc.max_combined_power_kw,
                name=f"shared_circuit_{sc.name}_t{t}",
            )

    # ---- Cost terms ----
    # Each battery's own charge_cost/discharge_cost may be a plain scalar
    # (applied identically to every period) or a real per-period array
    # (2026-08-16, see BatteryConfig's own docstring) -- np.broadcast_to
    # normalizes both cases to a real length-n array up front, so the
    # loop below never needs to know which form the caller passed. A
    # caller-supplied array whose own length doesn't match n raises here
    # (a clear numpy broadcast error), not silently later.
    charge_cost_arrs: dict[str, NDArray[np.float64]] = {
        b.name: np.broadcast_to(np.asarray(b.charge_cost, dtype=np.float64), (n,))
        for b in batteries
    }
    discharge_cost_arrs: dict[str, NDArray[np.float64]] = {
        b.name: np.broadcast_to(np.asarray(b.discharge_cost, dtype=np.float64), (n,))
        for b in batteries
    }
    # Real economic cycle-wear cost (Track B2, elements.py's own
    # degradation_cost_per_kwh -- see that field's own docstring for the
    # full "why a separate additive term, not folded into charge_cost/
    # discharge_cost" reasoning). set_cost() is additive (see lp.py's
    # own docstring), so this simply layers on top of whatever TOU-
    # driven charge_cost/discharge_cost already priced -- 0.0 (the
    # default) is a genuine no-op, adds nothing to either cost.
    # nimbus issue #390: grid_import_excess[t]'s own penalty rate -- 10x the
    # single highest import price anywhere in this horizon, with a $5/kWh
    # floor for the degenerate case of an all-zero/near-zero price array (a
    # synthetic test grid, or a genuine data gap) where 10x a near-zero
    # price would be too cheap to actually deter reaching for this before
    # exhausting every real, cheaper option first.
    import_excess_penalty_rate, block_short_penalty_rate = excess_and_short_rates(
        effective_import_price, effective_export_price, grid.export_bonus_price
    )
    for t, short in block_short.items():
        p.set_cost(short, block_short_penalty_rate * hours[t])
    # nimbus #2228: the battery sell margin. sold[t] >= grid_export[t] -
    # solar_used[t] is the export the solar in that period can't account
    # for, so it came from a battery; at a positive cost the LP holds sold[t]
    # at exactly that. Off (no variables) at 0.
    # And sold[t] >= grid_export[t] - the solar the house leaves over: a battery
    # that covers the house so that more solar can be sold is selling too.
    # Without this a battery emptied itself through the house on any sunny
    # afternoon, at prices the margin was set to refuse. Covering the house
    # when no more than the spare solar goes out is still not charged.
    if grid.battery_sell_margin > 0 and batteries:
        spare_solar = np.array(effective_solar_kw, dtype=np.float64)
        for load in loads:
            spare_solar = spare_solar - load.forecast_kw
        spare_solar = np.maximum(spare_solar, 0.0)
        for t in range(n):
            if sell_margin_exempt[t]:
                continue  # a committed block (see sell_margin_exempt above)
            sold = p.add_variable(f"battery_sold_{t}", lb=0.0)
            p.add_ub_constraint(
                {grid_export[t]: 1.0, solar_used[t]: -1.0, sold: -1.0},
                0.0,
                name=f"battery_sold_{t}",
            )
            p.add_ub_constraint(
                {grid_export[t]: 1.0, sold: -1.0},
                float(spare_solar[t]),
                name=f"battery_sold_past_spare_solar_{t}",
            )
            p.set_cost(sold, grid.battery_sell_margin * hours[t])
    # nimbus issue #1480: per-battery (charge, discharge) loss tie-break
    # rates, recorded where they are priced so the solved total can be
    # reported without re-deriving the formula.
    loss_rates: dict[str, tuple[NDArray[np.float64], NDArray[np.float64]]] = {}
    for t in range(n):
        p.set_cost(grid_import[t], effective_import_price[t] * hours[t])
        # Real energy at the real import price, PLUS the deterrent penalty
        # -- this is still genuinely-consumed grid energy, not a free
        # accounting fiction, so it keeps paying the real per-kWh rate on
        # top of what makes the LP avoid it whenever any cheaper option
        # (battery, a smaller shed, waiting) exists instead.
        p.set_cost(
            grid_import_excess[t],
            (effective_import_price[t] + import_excess_penalty_rate) * hours[t],
        )
        p.set_cost(
            grid_export[t],
            -(effective_export_price[t] - export_floor_penalty[t]) * hours[t],
        )
        for b in batteries:
            # nimbus issue #732 (Mark Purcell, greenlit fix for #731's own
            # real cross-battery wash-trade incident: an EV discharging
            # 16.1 kW to charge the home battery for one period, then
            # reverting, with a real ~5% round-trip loss and no
            # offsetting benefit). The originally-proposed mechanism (a
            # cost attributable to a SPECIFIC pair of batteries trading
            # with each other) isn't representable in this LP without a
            # full flow-network redesign (one aggregate switchboard
            # balance, not per-pair energy edges -- attributing which
            # battery's discharge fed which battery's charge is
            # genuinely unattributable at that level). The LP-compatible
            # equivalent: price each battery's OWN real round-trip
            # efficiency loss, at that period's own real grid import
            # price, on every charge/discharge kWh.
            #
            # A first version priced this UNCAPPED (the full real-price
            # value) and caused a genuine regression, caught by this
            # project's own full test suite before shipping: it also
            # penalizes charging from FREE/curtailed solar as if that
            # energy displaced a real import-price-valued alternative,
            # which it doesn't -- import_price is only the right
            # valuation when grid import is genuinely the marginal
            # source, and that's a property of the SOLVE'S OWN OUTPUT
            # (the power-balance shadow price), not something knowable
            # before the solve runs. Confirmed live: broke
            # the check that one battery may charge while another
            # discharges (now tests/v2/solver/test_solver_contracts.py::
            # test_one_battery_may_charge_while_another_discharges; a
            # battery absorbing free midday solar surplus while another,
            # unrelated battery legitimately discharged the same period
            # -- a real, physically legitimate reallocation, not a wash
            # trade) by making the surplus-absorption itself look
            # artificially expensive.
            #
            # Same lesson #692 already learned for
            # battery_charge_earliness_budget_kw (see that constant's
            # own comment): a tie-break-shaped cost that scales with a
            # potentially-large real quantity can regress real capacity/
            # decision behavior once large enough. Fixed the same way:
            # capped at a small constant matching this project's own
            # established tie-break magnitude
            # (MIN_CHARGE_DISCHARGE_COST_SPREAD, $0.01/kWh) rather than
            # the uncapped real price -- still genuinely price-AWARE
            # (scales with real price and real efficiency loss whenever
            # that product is small, exactly matching #731's own real
            # incident numbers, ~0.3-0.6 c/kWh of throughput), never
            # large enough to override a real, sizable profit margin
            # like the legitimate cross-battery reallocation case above.
            charge_loss_cost = min(
                effective_import_price[t] * (1.0 - b.charge_efficiency),
                MIN_CHARGE_DISCHARGE_COST_SPREAD,
            )
            discharge_loss_cost = min(
                effective_import_price[t] * (1.0 / b.discharge_efficiency - 1.0),
                MIN_CHARGE_DISCHARGE_COST_SPREAD,
            )
            loss_rates.setdefault(b.name, (np.zeros(n), np.zeros(n)))
            loss_rates[b.name][0][t] = charge_loss_cost
            loss_rates[b.name][1][t] = discharge_loss_cost
            p.set_cost(
                charge_vars[b.name][t],
                (
                    charge_cost_arrs[b.name][t]
                    + b.degradation_cost_per_kwh
                    + charge_loss_cost
                )
                * hours[t],
            )
            p.set_cost(
                discharge_vars[b.name][t],
                (
                    discharge_cost_arrs[b.name][t]
                    + b.degradation_cost_per_kwh
                    + discharge_loss_cost
                )
                * hours[t],
            )
        for sl in sheddable_loads:
            p.set_cost(shed_vars[sl.name][t], sl.shed_cost * hours[t])
    # nimbus issue #692: a small earliness preference on every battery's
    # own charge variable -- same technique, same tiny fixed total-
    # budget-across-the-horizon derivation as adequacy_earliness_
    # budget_kw's own block below (see DEFAULT_BATTERY_CHARGE_EARLINESS_
    # BUDGET_KW's own docstring for the real, live evidence this fixes).
    # set_cost() is additive, so this simply layers a tiny extra cost on
    # top of whatever charge_cost/degradation_cost_per_kwh already
    # priced above -- period 0 is never penalized, the LATEST period in
    # the whole horizon costs exactly battery_charge_earliness_budget_kw
    # more, by construction, regardless of horizon length.
    # nimbus issue #1480: per-battery primary-objective earliness cost per
    # period (already multiplied by hours[t]), for battery_charge_earliness_cost.
    earliness_costs: dict[str, NDArray[np.float64]] = {}
    if batteries and battery_charge_earliness_budget_kw > 0.0:
        horizon_hours = float(np.sum(hours))
        if horizon_hours > 0.0:
            elapsed_hours = np.concatenate(
                ([0.0], np.cumsum(hours, dtype=np.float64)[:-1])
            )
            battery_earliness_rate = battery_charge_earliness_budget_kw / horizon_hours
            for b in batteries:
                # house battery first (HOME_FIRST_EARLINESS_FACTOR): the home
                # battery earlier, a participant's kWh dearer than any of its
                home_first = 1.0
                participant_kwh = 0.0
                if _home_first and b is batteries[0]:
                    home_first = HOME_FIRST_EARLINESS_FACTOR
                elif _home_first:
                    participant_kwh = (
                        battery_charge_earliness_budget_kw * HOME_FIRST_EARLINESS_FACTOR
                    )
                for t in range(n):
                    cost = (
                        battery_earliness_rate * home_first * float(elapsed_hours[t])
                        + participant_kwh
                    ) * float(hours[t])
                    if cost != 0.0:
                        if _use_secondary_costs:
                            p.set_secondary_cost(charge_vars[b.name][t], cost)
                        else:
                            p.set_cost(charge_vars[b.name][t], cost)
                            # nimbus issue #1480: only PRIMARY-channel
                            # costs are part of total_cost.
                            earliness_costs.setdefault(b.name, np.zeros(n))[t] = cost
                    if participant_kwh:
                        # ... and out of it: of two batteries that could
                        # carry the house, the home battery does, and does
                        # so first (a participant's kWh out is dearer the
                        # sooner it is taken: twice at the start of the
                        # plan, falling to once at its end)
                        p.set_secondary_cost(
                            discharge_vars[b.name][t],
                            participant_kwh
                            * (2.0 - float(elapsed_hours[t]) / horizon_hours)
                            * float(hours[t]),
                        )
    # Two-tier export bonus (see elements.py's own GridConfig docstring):
    # export_bonus[t] earns an EXTRA revenue credit on top of whatever
    # grid_export[t] already earns at the base rate above -- set_cost()
    # ADDS to an existing coefficient (see its own docstring, same
    # pattern already used for salvage_value/headroom_value below), but
    # export_bonus[t] is its own separate variable here, not sharing
    # grid_export[t]'s coefficient, so this is a plain new cost, not an
    # accumulation.
    if has_export_bonus:
        # mypy issue #384: export_bonus is list[str] | None, set together
        # with has_export_bonus at declaration -- mypy can't connect the
        # two, so this asserts what's already structurally guaranteed.
        assert export_bonus is not None
        for t in range(n):
            p2p_export.set_export_bonus_cost(p, export_bonus[t], t, grid, hours)
    # nimbus issue #467: terminal value (piecewise curve OR flat salvage/
    # headroom) is computed PER BATTERY -- each has its own independent
    # terminal_value_breakpoints/salvage_value/headroom_value on its own
    # BatteryConfig, exactly the fields this loop already reads.
    for b in batteries:
        if b.terminal_value_breakpoints is not None:
            # Piecewise-linear concave terminal value (2026-08-18, Mark
            # Purcell's audit item #7 -- see BatteryConfig's own docstring
            # for the full "hard corner" problem this replaces, and its own
            # terminal_value_breakpoints docstring for why non-increasing
            # rates make this construction behave concavely with no explicit
            # ordering constraint needed). One small variable per breakpoint
            # per applied period index (negligible LP cost regardless of
            # horizon length), each summing to exactly soc[idx] - min_soc_kwh
            # -- every kWh above the floor priced exactly once, each at its
            # own segment's rate.
            #
            # Applied at every index in terminal_value_period_indices
            # (2026-08-22, real household finding -- see that field's own
            # docstring in elements.py) instead of hardcoded to just n-1:
            # None (the default) preserves the exact original single-final-
            # period behaviour, byte-identical to every scenario built before
            # this extension existed.
            period_indices = (
                b.terminal_value_period_indices
                if b.terminal_value_period_indices is not None
                else [n - 1]
            )
            # Real bug found live (Mark Purcell, nimbus #144, 2026-08-24):
            # applying the SAME full-strength curve at EVERY checkpoint
            # (2026-08-22's own fix, above) let the SAME physical stored
            # energy earn a full terminal-value credit at EVERY midnight it
            # survived through, not once. Confirmed empirically (a controlled
            # scenario, horizon and prices held fixed, only the checkpoint
            # COUNT varied): SoC held at a point hours before ANY checkpoint
            # jumped from the real floor to full capacity the moment a
            # SECOND checkpoint was added later in the same horizon, purely
            # from that downstream credit -- and the LP's own reported
            # total_cost got monotonically "better" as more checkpoints were
            # added, the tell-tale sign of the same energy being credited
            # more than once. On a real 4-day horizon (4 real midnights + the
            # true final period = 5 checkpoints) this manifested as the
            # battery refusing to discharge at a genuinely profitable price
            # for hours, holding a ~4x-inflated effective marginal value.
            #
            # Fix: only the TRUE final period (n-1) -- the one, real "the
            # LP's own visibility ends here" moment -- gets the FULL,
            # unscaled curve. Every other (intermediate day-boundary)
            # checkpoint gets the curve scaled down by 1/(number of
            # intermediate checkpoints), so the cumulative "carry into
            # tomorrow" incentive a single unit of energy could ever collect
            # by surviving through ALL of them stays bounded to roughly one
            # terminal-value-equivalent in total, not one PER checkpoint.
            # With exactly one intermediate checkpoint (the shape this
            # project's own existing test suite already validates,
            # tests/v2/solver/test_plan_features.py's checkpoint tests) the
            # scale factor is
            # exactly 1.0 -- this fix changes nothing for that case, it only
            # engages once there are 2+ intermediate checkpoints, which is
            # precisely where the compounding becomes severe.
            n_intermediate = sum(1 for idx in period_indices if idx != n - 1)
            for idx in period_indices:
                scale = (
                    1.0 if idx == n - 1 or n_intermediate == 0 else 1.0 / n_intermediate
                )
                seg_vars = [
                    p.add_variable(f"terminal_seg_{b.name}_{idx}_{i}", lb=0.0, ub=width)
                    for i, (width, _rate) in enumerate(b.terminal_value_breakpoints)
                ]
                # nimbus issue #328: with soc[idx] now allowed below
                # min_soc_kwh (see the soc/underfill/overfill construction
                # above), the original `sum(seg_vars) = soc[idx] -
                # min_soc_kwh` equality would go negative whenever soc[idx]
                # is genuinely below the floor -- infeasible outright, since
                # every seg_var has lb=0. Folding in underfill[idx] (already
                # pinned to exactly max(0, min_soc_kwh - soc[idx]) by its own
                # cost, see the comment where it's defined) fixes this
                # WITHOUT reopening a gaming vector: when soc[idx] >=
                # min_soc_kwh, underfill[idx] is driven to exactly 0 by its
                # own penalty (nothing to gain by leaving it nonzero), so
                # this reduces to the original equation unchanged. When
                # soc[idx] < min_soc_kwh, underfill[idx] is pinned to exactly
                # (min_soc_kwh - soc[idx]) the same way, making the RHS
                # exactly 0 -- seg_vars are forced to sum to zero, i.e. ZERO
                # terminal-value credit claimed for energy that doesn't
                # genuinely exist above the floor. The LP cannot profitably
                # inflate underfill[idx] to "unlock" more seg_var room,
                # because underfill's own per-kWh penalty
                # (soft_soc_penalty_per_kwh, dominant by construction -- see
                # DEFAULT_SOFT_SOC_PENALTY_MULTIPLIER) always costs strictly
                # more than any terminal_value_breakpoints rate could credit
                # back.
                #
                # nimbus issue #1987: the same on the ceiling side. A battery
                # still above max_soc_kwh at idx (a live reading over it, and
                # no way to discharge back under in time) asked the segments
                # to hold more than they span, and the whole solve was
                # infeasible. overfill[idx], pinned to max(0, soc - max_soc)
                # by the same dominant penalty, takes the excess off; raising
                # it further only shrinks the credit and adds penalty.
                # A capped checkpoint (terminal_value_period_caps_kwh) credits at
                # most `cap` kWh above the floor; the rest goes to an uncredited
                # slack that earns nothing. The segments still fill highest rate
                # first, so the kWh the cap keeps are the most valuable ones.
                cap = (
                    (b.terminal_value_period_caps_kwh or {}).get(idx)
                    if idx != n - 1
                    else None
                )
                uncredited = (
                    {p.add_variable(f"terminal_uncredited_{b.name}_{idx}", lb=0.0): 1.0}
                    if cap is not None
                    else {}
                )
                p.add_eq_constraint(
                    {
                        **{seg: 1.0 for seg in seg_vars},
                        **uncredited,
                        soc_vars[b.name][idx]: -1.0,
                        underfill_vars[b.name][idx]: -1.0,
                        overfill_vars[b.name][idx]: 1.0,
                    },
                    -float(soc_floors[b.name][idx]),
                    name=f"terminal_value_segments_fill_{b.name}_{idx}",
                )
                if cap is not None:
                    p.add_ub_constraint(
                        {seg: 1.0 for seg in seg_vars},
                        cap,
                        name=f"terminal_value_cap_{b.name}_{idx}",
                    )
                for seg, (_width, rate) in zip(
                    seg_vars, b.terminal_value_breakpoints, strict=True
                ):
                    p.set_cost(seg, -rate * scale)
        else:
            # Salvage value: a one-time credit on the FINAL period's soc -- without
            # this, a finite-horizon LP has no reason to ever hold charge past the
            # last period it can see, and will always drain to its own min_soc on
            # the final tick (see the architecture sketch's own §6 "Salvage value,
            # in plain terms" explainer).
            p.set_cost(soc_vars[b.name][n - 1], -b.salvage_value)
            # Headroom value (2026-08-16, direct response to real feedback -- see
            # BatteryConfig's own docstring for the full "option value of energy
            # AND of headroom" reasoning): -headroom_value * (max_soc - soc[n-1])
            # expands to a CONSTANT (-headroom_value*max_soc, doesn't affect the
            # optimal solution -- LP optimization is invariant to a constant
            # objective offset) plus +headroom_value*soc[n-1]. set_cost() already
            # ADDS to soc[n-1]'s existing coefficient (see its own docstring), so
            # this second call is the correct, minimal way to combine both terms
            # -- net terminal coefficient becomes -(salvage_value - headroom_value).
            # headroom_value=0.0 (the default) adds exactly zero, byte-identical
            # to every scenario built before this field existed.
            p.set_cost(soc_vars[b.name][n - 1], b.headroom_value)

    # ---- Stability mechanisms 1 & 2 (see module docstring) ----
    prev_grid_import = (
        previous_plan.grid_import_kw if previous_plan is not None else None
    )
    prev_grid_export = (
        previous_plan.grid_export_kw if previous_plan is not None else None
    )
    for var_names, family, prev_values in (
        (grid_import, "grid_import", prev_grid_import),
        (grid_export, "grid_export", prev_grid_export),
    ):
        # House battery first: beside a participant, selling LESS than the
        # previous plan said is free, in every period. Held to that plan, a
        # car plugged in under spare solar took 0.2 to 1.9 kW while 1.4 kW
        # went on being sold for the next 90 minutes (measured).
        _add_proximal_penalty(
            p,
            var_names,
            family,
            alignment,
            prev_values,
            proximal_weight,
            use_secondary=_use_secondary_costs,
            free_decrease=_home_first and var_names is grid_export,
        )
        if max_rate_kw is not None:
            _add_rate_limit(
                p, var_names, family, n, alignment, prev_values, max_rate_kw
            )
        _add_intraplan_smoothness_penalty(
            p,
            var_names,
            family,
            n,
            hours,
            smoothness_weight,
            use_secondary=_use_secondary_costs,
        )

    # nimbus issue #467: per-participant cross-solve stability, matched
    # by NAME against the previous solve's own Plan.batteries -- the
    # "real net-new plumbing" Mark's spec calls out. A battery whose
    # name doesn't appear in previous_plan.batteries (a genuinely new
    # participant, or a previous_plan reconstructed from a persisted
    # state file that predates this field -- see Plan.batteries's own
    # docstring) simply gets no continuity this solve, same graceful
    # fallback _align_previous_periods() already uses for "nothing to
    # align against". Unlike grid_import/grid_export above (one real
    # grid connection, family names stay flat), each battery's own
    # family is keyed "charge_{name}"/"discharge_{name}" so battery A's
    # own continuity can never read against battery B's previous values.
    prev_batteries_by_name: dict[str, BatteryPlan] = (
        {bp.name: bp for bp in previous_plan.batteries}
        if previous_plan is not None
        else {}
    )
    # A car's draw while it is awake to charge (nimbus-issues #42): demand
    # in the power balance, by period, from _add_charge_start_cost.
    awake_load: dict[int, dict[str, float]] = {}
    for b in batteries:
        prev_bp = prev_batteries_by_name.get(b.name)
        prev_charge_b = prev_bp.charge_kw if prev_bp is not None else None
        prev_discharge_b = prev_bp.discharge_kw if prev_bp is not None else None
        for t, extra in _add_charge_start_cost(
            p,
            b.name,
            charge_vars[b.name],
            b.charge_start_cost,
            hours=hours,
            min_kw=b.charge_min_kw,
            awake_kw=b.charge_awake_kw,
            max_kw=b.max_charge_kw,
            charging_before=bool(
                prev_charge_b is not None
                and len(prev_charge_b) > 0
                and float(prev_charge_b[0]) > _CHARGING_KW
            ),
        ).items():
            awake_load.setdefault(t, {}).update(extra)
        for var_names, family, prev_values in (
            (charge_vars[b.name], f"charge_{b.name}", prev_charge_b),
            (discharge_vars[b.name], f"discharge_{b.name}", prev_discharge_b),
        ):
            # House battery first: the home battery is tied to its previous
            # plan for period 0 only (the one dispatched), and there doing
            # MORE than that plan said is free. Tied for the whole horizon,
            # a morning with more sun than the previous plan expected left
            # it on that plan's slow ramp while the car took the rest
            # (measured from 05:30: 1.34 kWh into it against 2.60 on main).
            home_first_b = _home_first and b is batteries[0]
            _add_proximal_penalty(
                p,
                var_names,
                family,
                {0: alignment[0]} if home_first_b and 0 in alignment else alignment,
                prev_values,
                proximal_weight,
                use_secondary=_use_secondary_costs,
                free_increase=home_first_b,
            )
            if max_rate_kw is not None:
                _add_rate_limit(
                    p, var_names, family, n, alignment, prev_values, max_rate_kw
                )
            _add_intraplan_smoothness_penalty(
                p,
                var_names,
                family,
                n,
                hours,
                smoothness_weight,
                use_secondary=_use_secondary_costs,
            )

    # nimbus issue #478 (carry-over continuity, real risk flagged during
    # #616's own verification): #616's semi-continuous/single-block
    # constraint makes an adequacy load's own plan choice a hard,
    # discrete jump between periods rather than a smooth continuous
    # reallocation -- without an anchor to the previous solve's own
    # committed placement, a late price-forecast swing could relocate a
    # half-delivered block instead of continuing it (verified directly:
    # network.py had no continuity mechanism for adequacy_vars at all,
    # only grid_import/export and battery charge/discharge above). Same
    # proximal-penalty mechanism, matched by NAME against the previous
    # solve's own Plan.adequacy_loads -- same graceful "no prior plan /
    # new load -> no continuity this solve" fallback every other family
    # above already gets. This is a SOFT nudge (same materiality-bounded
    # weight as everything else _add_proximal_penalty backs), not a hard
    # forcing of the previous on/off state -- #478's own fuller carry-
    # over spec (on_periods_elapsed/off_periods_elapsed forcing a
    # currently-running block to continue even against a real, if small,
    # economic preference elsewhere) remains open, this only fixes the
    # "arbitrary relocation between economically-tied placements" half.
    prev_adequacy_by_name: dict[str, AdequacyLoadPlan] = (
        {alp.name: alp for alp in previous_plan.adequacy_loads}
        if previous_plan is not None
        else {}
    )
    for al in adequacy_loads:
        prev_alp = prev_adequacy_by_name.get(al.name)
        prev_power = prev_alp.power_kw if prev_alp is not None else None
        _add_proximal_penalty(
            p,
            adequacy_vars[al.name],
            f"adequacy_{al.name}",
            alignment,
            prev_power,
            proximal_weight,
            use_secondary=_use_secondary_costs,
        )
        # nimbus issue #725 (Mark Purcell, live finding): adequacy loads
        # got mechanism 1 (proximal_weight, cross-solve continuity)
        # above but never mechanism 4 (smoothness_weight, WITHIN-solve
        # smoothness) -- confirmed directly, this loop had no
        # _add_intraplan_smoothness_penalty() call at all, unlike the
        # grid_import/grid_export and battery charge/discharge loops
        # above. Same real degeneracy signature Mark found for a
        # deferrable HWS load's own published plan: 0.65/0/0.40/0.40/
        # 0/0.29 kW across consecutive 5-minute periods with nothing in
        # the real economic signal justifying the jaggedness -- the
        # anti-chatter hold window (apply_commanded_state_guard(), a
        # SEPARATE mechanism downstream in solver_writer.py) was doing
        # double duty as a de-facto smoother of the LP's own raw output,
        # which is not what it exists for. A no-op for a load configured
        # with the default `adequacy_semi_continuous=True` (every period
        # is already hard 0-or-max, nothing continuous left to smooth --
        # though this can still help break a tie between two otherwise-
        # equally-optimal BLOCK placements toward the less jagged one);
        # this is Mark's own load, which uses the continuous relaxation
        # (`adequacy_semi_continuous=False`), where the jaggedness is
        # real and this directly fixes it, same proven mechanism as the
        # battery/grid families above -- see
        # _add_intraplan_smoothness_penalty()'s own docstring for the
        # full "why this is safe against real transitions" reasoning.
        _add_intraplan_smoothness_penalty(
            p,
            adequacy_vars[al.name],
            f"adequacy_{al.name}",
            n,
            hours,
            smoothness_weight,
            use_secondary=_use_secondary_costs,
        )

    # ---- Thermal loads (nimbus issue #774) -- see ThermalLoadConfig's own
    # docstring for the full design. Two real decision variables per
    # period per load: `power_kw[t]` (how hard it heats) and
    # `temperature_c[t]` (the real state, mirroring BatteryConfig's own
    # soc_vars). Deliberately NOT gated to [earliest_period, deadline_
    # period] the way adequacy_vars is -- heating must stay possible at
    # ANY hour so a genuine mid-day comfort-floor reheat (tier 3 of Mark's
    # own objective hierarchy) is never structurally blocked.
    thermal_power_vars: dict[str, list[str]] = {}
    thermal_temp_vars: dict[str, list[str]] = {}
    thermal_shortfall_vars: dict[str, str] = {}
    thermal_comfort_underfill_vars: dict[str, list[str]] = {}
    for tl in thermal_loads:
        thermal_power_vars[tl.name] = [
            p.add_variable(f"thermal_power_{tl.name}_{t}", lb=0.0, ub=tl.max_power_kw)
            for t in range(n)
        ]
        thermal_temp_vars[tl.name] = [
            p.add_variable(
                f"thermal_temp_{tl.name}_{t}", lb=0.0, ub=tl.max_temperature_c
            )
            for t in range(n)
        ]
        # ---- Temperature recursion -- mirrors BatteryConfig's own SoC
        # recursion exactly (see build_plan()'s own "SoC dynamics" comment
        # just below), linear in temperature/power instead of SoC/charge:
        # T[t] = T[t-1] + heating_rate_c_per_kwh * power[t] * hours[t] -
        # idle_decay_c_per_hour * hours[t]. `initial_temperature_c` stands
        # in for T[-1] at t=0 (a known constant, moved to the RHS), the
        # same reasoning `initial_soc_kwh` already gets -- a currently-
        # below-floor tank can never make the LP itself infeasible at t=0.
        # nimbus issue #481: the per-period decay series.
        #
        # Flat `idle_decay_c_per_hour * hours[t]` unless this load carries the
        # ambient pair, in which case Newton's law replaces it:
        #
        #     decay[t] = loss_coeff_per_h * hours[t] * (T_ref[t] - ambient[t])
        #
        # `T_ref` is a COAST trajectory -- decaying from `initial_temperature_c`
        # toward ambient with no heating at all. Linearising the gap around a
        # constant reference is what keeps this an LP: the natural form multiplies
        # `T[t-1]` by `p[t]` once #897's idle-fraction scaling is applied, and two
        # decision variables multiplied is not linear. With `T_ref` constant per
        # period, `decay[t]` drops into exactly the slot the flat scalar occupied
        # and every downstream coefficient below is unchanged in form.
        #
        # Clamped at >= 0 on purpose. A load sitting BELOW ambient would give a
        # negative gap, i.e. a heat GAIN, and this model has no term for that --
        # `heating_rate_c_per_kwh` is validated > 0, so the element cannot
        # represent cooling at all yet (#481's HVAC case, deliberately a separate
        # change). Letting the gap go negative here would quietly credit a
        # heating load with free warmth from a hot day.
        #
        # The approximation's error has a known direction, stated rather than
        # buried: a heated tank sits hotter than the coast line, so the real gap
        # is larger and this UNDER-estimates decay, under-planning heating
        # slightly. Conservative toward spending less, and strictly better than a
        # flat rate that cannot see the weather at all.
        # Bound to locals rather than tested through a separate flag, so the
        # None-narrowing is visible to a reader and to mypy alike.
        loss_coeff = tl.loss_coeff_per_h
        ambient_raw = list(tl.ambient_c or ())
        decay_series: list[float]
        if loss_coeff is not None and ambient_raw:
            # Hold the last known value rather than dropping to the flat model
            # mid-horizon -- the same sample-and-hold every other per-period
            # series in this solver uses when a source runs short. Reverting
            # instead would make the decay discontinuous for a reason that has
            # nothing to do with the physics.
            ambient = ambient_raw + [ambient_raw[-1]] * max(0, n - len(ambient_raw))
            decay_series = []
            t_ref = float(tl.initial_temperature_c)
            for t in range(n):
                step = loss_coeff * hours[t] * (t_ref - float(ambient[t]))
                decay_series.append(max(0.0, step))
                t_ref -= step
        else:
            # Either no ambient model configured at all, or a weather source
            # that resolved to zero periods (an unavailable sensor is a real
            # runtime state) -- both degrade to the pre-#481 flat rate.
            decay_series = [tl.idle_decay_c_per_hour * hours[t] for t in range(n)]

        for t in range(n):
            decay = decay_series[t]
            # nimbus issue #897, household decision 2026-09-15: the learned
            # heating rate is a NET rate, so the loss it already contains
            # must not be subtracted a second time while heating.
            #
            # learn_thermal_rates() fits `rate = gain / kwh` from a MEASURED
            # idle-before -> settled-idle-after change. Whatever the tank
            # lost to ambient during that run is inside that number already;
            # it has to be, because a thermometer cannot separate the two.
            # This recursion previously subtracted `decay` in every period,
            # heating ones included, which only balances for a GROSS rate --
            # so feeding it the fitter's net rate counts the loss twice.
            #
            # "Do not decay while heating" is a condition on a DECISION
            # variable, so it is not directly expressible in an LP, and
            # adding an on/off binary per period is not affordable here --
            # #773 shows this model's root relaxation is already the
            # expensive part, and a thermal load spans the whole horizon.
            #
            # Scaling the decay by the period's IDLE FRACTION is linear,
            # needs no binary, and is physically truer than either extreme:
            #
            #   T[t] = T[t-1] + rate*p[t]*h - decay*(1 - p[t]/Pmax)
            #
            # Full power for the period -> no decay (the net rate already
            # carries it). Idle -> full decay. Half duty -> half, because
            # the tank genuinely does sit losing heat for the other half.
            # Rearranged, that is a single extra term on p[t]'s own
            # coefficient, with the RHS unchanged.
            #
            # Guarded against a zero/absent max_power_kw, which would make
            # the duty fraction undefined; that degrades to the previous
            # always-decay behaviour rather than dividing by zero.
            duty_decay_coef = decay / tl.max_power_kw if tl.max_power_kw > 1e-9 else 0.0
            gain_coef = -(tl.heating_rate_c_per_kwh * hours[t] + duty_decay_coef)
            if t == 0:
                p.add_eq_constraint(
                    {
                        thermal_temp_vars[tl.name][0]: 1.0,
                        thermal_power_vars[tl.name][0]: gain_coef,
                    },
                    tl.initial_temperature_c - decay,
                )
            else:
                p.add_eq_constraint(
                    {
                        thermal_temp_vars[tl.name][t]: 1.0,
                        thermal_power_vars[tl.name][t]: gain_coef,
                        thermal_temp_vars[tl.name][t - 1]: -1.0,
                    },
                    -decay,
                )
        # ---- The guarantee itself -- temp[deadline_period] >=
        # target_temperature_c. HARD by default (thermal_hard_deadline,
        # a PRIVATE param only build_plan()'s own retry ever flips) --
        # exactly BatteryConfig's own must_have_soc_by_period_index/
        # must_have_soc_kwh mechanism, applied to temperature. Silently
        # skipped (not raised) when this solve's own horizon doesn't reach
        # deadline_period yet, same "a short manual solve window is a
        # normal case, not a misconfiguration" reasoning that mechanism
        # already documents.
        if tl.deadline_period < n:
            if thermal_hard_deadline:
                p.add_ub_constraint(
                    {thermal_temp_vars[tl.name][tl.deadline_period]: -1.0},
                    -tl.target_temperature_c,
                    name=f"thermal_deadline_hard_{tl.name}",
                )
            else:
                # nimbus issue #477's lesson, applied to #774: a hard
                # deadline that turns out genuinely unreachable must never
                # make the WHOLE plan infeasible over one load. Relaxed
                # to the same soft-shortfall SHAPE AdequacyLoadConfig
                # already uses, priced in the SAME $/kWh terms via this
                # load's own heating_rate_c_per_kwh (degrees-per-kWh), so
                # a real 1-degree shortfall costs exactly what
                # DEFAULT_ADEQUACY_SHORTFALL_PRICE/heating_rate_c_per_kwh
                # kWh of equivalent heating would have cost -- not an
                # arbitrary new unit invented for this one fallback path.
                thermal_shortfall_vars[tl.name] = p.add_variable(
                    f"thermal_shortfall_{tl.name}",
                    lb=0.0,
                    ub=tl.target_temperature_c,
                )
                p.add_ub_constraint(
                    {
                        thermal_temp_vars[tl.name][tl.deadline_period]: -1.0,
                        thermal_shortfall_vars[tl.name]: -1.0,
                    },
                    -tl.target_temperature_c,
                    name=f"thermal_deadline_soft_{tl.name}",
                )
                p.set_cost(
                    thermal_shortfall_vars[tl.name],
                    DEFAULT_ADEQUACY_SHORTFALL_PRICE / tl.heating_rate_c_per_kwh,
                )
        # ---- Soft comfort floor (tier 3 of Mark's own objective
        # hierarchy: "reheat if it gets too cold", subordinate to the hard
        # guarantee above) -- mirrors BatteryConfig's own soft min-SoC
        # underfill mechanism (nimbus issue #328) exactly, applied at
        # EVERY period, not just the deadline. `None` (the default) is a
        # complete no-op.
        if tl.comfort_floor_c is not None:
            thermal_comfort_underfill_vars[tl.name] = [
                p.add_variable(
                    f"thermal_comfort_underfill_{tl.name}_{t}",
                    lb=0.0,
                    ub=tl.comfort_floor_c,
                )
                for t in range(n)
            ]
            for t in range(n):
                # temp[t] + underfill[t] >= comfort_floor_c
                p.add_ub_constraint(
                    {
                        thermal_temp_vars[tl.name][t]: -1.0,
                        thermal_comfort_underfill_vars[tl.name][t]: -1.0,
                    },
                    -tl.comfort_floor_c,
                )
                p.set_cost(
                    thermal_comfort_underfill_vars[tl.name][t], tl.comfort_floor_cost
                )
    # ---- Earliness tie-break for thermal loads -- reuses the SAME
    # DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW magnitude/derivation as #613's
    # own adequacy tie-break (see that constant's own docstring), applied
    # only across each load's own [earliest_period, deadline_period]
    # window rather than the whole horizon -- a real tie between two
    # equally-cheap periods breaks toward the earlier one, never large
    # enough to be mistaken for a genuine price difference. Deliberately
    # no separate household-facing field, same "no consumer parameter"
    # posture #613 itself established.
    if thermal_loads and adequacy_earliness_budget_kw > 0.0:
        horizon_hours_thermal = float(np.sum(hours))
        if horizon_hours_thermal > 0.0:
            elapsed_hours_thermal = np.concatenate(
                ([0.0], np.cumsum(hours, dtype=np.float64)[:-1])
            )
            thermal_earliness_rate = (
                adequacy_earliness_budget_kw / horizon_hours_thermal
            )
            for tl in thermal_loads:
                window_end = min(tl.deadline_period, n - 1)
                for t in range(min(tl.earliest_period, n), window_end + 1):
                    cost = (
                        thermal_earliness_rate
                        * float(elapsed_hours_thermal[t])
                        * float(hours[t])
                    )
                    if cost != 0.0:
                        if _use_secondary_costs:
                            p.set_secondary_cost(thermal_power_vars[tl.name][t], cost)
                        else:
                            p.set_cost(thermal_power_vars[tl.name][t], cost)

    # ---- SoC dynamics -- each battery's own independent recursion ----
    departure_reach: dict[str, float] = {}
    trip_gaps: dict[str, dict[int, str]] = {}
    # Variable -> its cost in soft-SoC penalties.
    trip_penalties: dict[str, float] = {}
    for b in batteries:
        due = b.must_have_soc_by_period_index
        hard_target: tuple[int, float] | None = None
        if due is not None and b.must_have_soc_kwh is not None and due < n:
            departure_reach[b.name] = _departure_reachable_soc_kwh(
                p, b, charge_vars[b.name], hours, due, batteries
            )
            if (
                b.must_have_soc_kwh
                <= departure_reach[b.name] + _DEPARTURE_REACH_TOLERANCE_KWH
            ):
                hard_target = (due, b.must_have_soc_kwh)
        trip_gaps[b.name], weights = _trip_energy_not_there(
            p, b, discharge_vars[b.name], soc_vars[b.name], hard_target
        )
        for var, weight in weights.items():
            p.set_cost(var, soft_soc_penalty_per_kwh * weight)
        trip_penalties.update(weights)
    for b in batteries:
        for t in range(n):
            prev = b.initial_soc_kwh if t == 0 else None
            terms = {
                soc_vars[b.name][t]: 1.0,
                charge_vars[b.name][t]: -b.charge_efficiency * hours[t],
                discharge_vars[b.name][t]: hours[t] / b.discharge_efficiency,
            }
            # Named (nimbus #2684) so each battery's own value of stored
            # energy can be read from this row's dual.
            row = shadow_prices.soc_balance_row(b.name, t)
            # #2914: what a trip drives out of the battery in this period, less
            # what of it was not there to take (`_trip_energy_not_there`).
            driven = _trip_energy_kwh(b, t)
            if t in trip_gaps[b.name]:
                terms[trip_gaps[b.name][t]] = -1.0
            if prev is None:
                terms[soc_vars[b.name][t - 1]] = -1.0
                p.add_eq_constraint(terms, 0.0 - driven, name=row)
            else:
                p.add_eq_constraint(terms, prev - driven, name=row)

    departure_shortfall_vars: dict[str, list[str]] = {}
    # ---- Departure-deadline hard floor (nimbus issue #563 item 2) ----
    # soc[idx] >= must_have_soc_kwh, expressed as -soc[idx] <= -target
    # (LPProblem only has <=, same negation technique the adequacy
    # deadline constraint further below uses). HARD, not soft, on
    # purpose -- a real EV genuinely needs a real SoC by a real
    # departure time, not a priced preference the LP can trade away.
    # No-op when either field is None (BatteryConfig.__post_init__
    # already guarantees both-or-neither) OR when this solve's own
    # horizon doesn't reach that period index yet -- a household's
    # departure hour simply being beyond a short manual solve window is
    # a normal, expected case, not a misconfiguration; silently skipping
    # here (not raising) is deliberate, matching this file's own
    # terminal_value_period_indices validation, which only rejects an
    # index beyond the horizon at build_plan()'s own top-level guard,
    # never here mid-construction.
    for b in batteries:
        # Both-None-or-both-set is a real BatteryConfig.__post_init__
        # invariant, but this explicit check (rather than trusting that
        # invariant silently) is what lets mypy narrow must_have_soc_kwh
        # from `float | None` to `float` below -- the type checker has
        # no way to see across dataclass construction into this
        # unrelated function.
        if b.must_have_soc_by_period_index is None or b.must_have_soc_kwh is None:
            continue
        if b.must_have_soc_by_period_index >= n:
            continue
        deadline_idx = b.must_have_soc_by_period_index
        reachable_kwh = departure_reach[b.name]
        if b.must_have_soc_kwh <= reachable_kwh + _DEPARTURE_REACH_TOLERANCE_KWH:
            # Reachable: the hard floor, byte-identical to before.
            p.add_ub_constraint(
                {soc_vars[b.name][deadline_idx]: -1.0},
                -b.must_have_soc_kwh,
                name=f"battery_departure_deadline_{b.name}",
            )
            continue
        # Unreachable even charging flat out in every period this battery
        # can charge before the deadline. A hard row here makes the WHOLE
        # plan infeasible -- every battery, every load, every period --
        # which is what a test install's car at 5% with an 80%-by-08:00
        # target did every morning from 04:40 (logged as #773's
        # `phase1_primary` Infeasible, then the plain fallback infeasible
        # too). Soft instead: soc[idx] + short >= target, short priced at
        # the dominant soft-SoC rate, so the LP charges as much as it
        # physically can before the deadline and still plans everything
        # else. The shortfall is published, not hidden.
        short = p.add_variable(f"battery_departure_shortfall_{b.name}", lb=0.0)
        p.add_ub_constraint(
            {soc_vars[b.name][deadline_idx]: -1.0, short: -1.0},
            -b.must_have_soc_kwh,
            name=f"battery_departure_deadline_soft_{b.name}",
        )
        p.set_cost(short, soft_soc_penalty_per_kwh)
        departure_shortfall_vars[b.name] = [short]
        starts = periods.period_starts
        _warn_departure_target_unreachable(
            b.name,
            b.must_have_soc_kwh,
            reachable_kwh,
            deadline_idx,
            starts[deadline_idx] if starts and deadline_idx < len(starts) else None,
        )

    # ---- Charge targets of the trips after the first (#2914) ----
    later_shortfall_vars: dict[str, list[str]] = {}
    for b in batteries:
        for k, (idx, target) in enumerate(b.later_departure_targets or ()):
            if idx >= n:
                continue
            short = p.add_variable(f"battery_departure_shortfall_{b.name}_{k}", lb=0.0)
            p.add_ub_constraint(
                {soc_vars[b.name][idx]: -1.0, short: -1.0},
                -target,
                name=f"battery_later_departure_{b.name}_{k}",
            )
            p.set_cost(short, soft_soc_penalty_per_kwh)
            later_shortfall_vars.setdefault(b.name, []).append(short)

    # ---- Shared-charger group cap (nimbus issue #563 item 3) ----
    # Two or more participants sharing the SAME non-None
    # shared_charger_group name draw from one real physical charger --
    # sum(charge[t]+discharge[t]) across the group <= that group's own
    # ceiling, per period. Deliberately SEPARATE from the per-battery
    # wash-trade cap just above (#245/#467, kept strictly per-
    # participant -- two independent batteries legitimately charging/
    # discharging at the same time is real, not a wash trade); this is
    # an ADDITIONAL constraint on top, only for participants that
    # explicitly opt into sharing one real resource. An ungrouped
    # battery (shared_charger_group=None, the default) never appears in
    # any group here -- zero effect, byte-identical to every scenario
    # before this mechanism existed.
    _charger_groups: dict[str, list[BatteryConfig]] = {}
    for b in batteries:
        if b.shared_charger_group is not None:
            _charger_groups.setdefault(b.shared_charger_group, []).append(b)
    for group_name, members in _charger_groups.items():
        # Conservative reading when a household's config disagrees with
        # itself across two subentries describing the one real charger
        # (see BatteryConfig.shared_charger_max_kw's own docstring) --
        # the MINIMUM non-None value declared. A group where NO member
        # declared a ceiling has nothing to constrain against and is
        # silently skipped, not an error -- the shared_charger_group
        # name alone with no kW figure is an honest partial config, the
        # same "skip, don't crash" posture solver_writer.py's own
        # build_extra_batteries() already uses for a missing field.
        declared = [
            m.shared_charger_max_kw
            for m in members
            if m.shared_charger_max_kw is not None
        ]
        if not declared:
            continue
        ceiling = min(declared)
        for t in range(n):
            terms = {}
            for m in members:
                # #2652: on another charger in this period.
                if t in (m.off_shared_charger_period_indices or ()):
                    continue
                terms[charge_vars[m.name][t]] = (
                    terms.get(charge_vars[m.name][t], 0.0) + 1.0
                )
                terms[discharge_vars[m.name][t]] = (
                    terms.get(discharge_vars[m.name][t], 0.0) + 1.0
                )
            if terms:
                p.add_ub_constraint(
                    terms, ceiling, name=f"shared_charger_{group_name}_t{t}"
                )
            # #2031 (Mark Purcell): one charger is one conversion path, so
            # its members all charge or all discharge in a period, never one
            # into another to burn energy in losses. Added only where the
            # direction rounds name it, like every other direction binary.
            if len(members) >= 2 and f"charger_dir_{group_name}_{t}" in (
                direction_binaries
            ):
                _add_group_direction_binary(
                    p,
                    f"charger_dir_{group_name}_{t}",
                    [charge_vars[m.name][t] for m in members],
                    [discharge_vars[m.name][t] for m in members],
                )

    # ---- Power balance at the switchboard, every period ----
    # Mechanism 3 continued: plain loads' own effective (pessimistic-
    # leaning) demand -- see the shed-load treatment above, same reasoning.
    # Household, 12 Oct 2026: `risk_aversion` is the dashboard's "Solar
    # forecast risk" -- "keeping energy in case solar falls short". It used
    # to lean every load toward its upper band too, and a house-load band of
    # 1.1 -> 10.3 kW at 0.25 had the plan budget ~2 kW of house load all
    # evening that never came (battery planned to 7% against a real ~19%),
    # and push midday charging past the import limit (grid_import_excess).
    # Loads now use their point forecast; solar keeps its lean.
    plain_load_total = np.zeros(n)
    for load in loads:
        plain_load_total += load.forecast_kw

    for t in range(n):
        terms = {
            solar_used[t]: 1.0,
            grid_import[t]: 1.0,
            grid_import_excess[t]: 1.0,
            grid_export[t]: -1.0,
        }
        # nimbus issue #467: sum every battery's own discharge (+1.0
        # supply term)/charge (-1.0 demand term) into the SAME balance
        # row -- same mechanical pattern already used just below for
        # folding in sheddable/adequacy loads, generalized from the
        # single flat discharge[t]/charge[t] terms this row used to
        # carry directly.
        for b in batteries:
            terms[discharge_vars[b.name][t]] = (
                terms.get(discharge_vars[b.name][t], 0.0) + 1.0
            )
            terms[charge_vars[b.name][t]] = terms.get(charge_vars[b.name][t], 0.0) - 1.0
        # A car awake while charging draws at the wall too (nimbus-issues #42).
        for var, coef in awake_load.get(t, {}).items():
            terms[var] = terms.get(var, 0.0) - coef
        rhs = plain_load_total[t]
        for sl in sheddable_loads:
            # served = forecast - shed, moved to the LHS as -shed (a
            # positive coefficient on the shed variable subtracts from
            # what the balance equation demands be supplied)
            terms[shed_vars[sl.name][t]] = 1.0
            rhs += float(effective_shed_forecast[sl.name][t])
        for al in adequacy_loads:
            # An adequacy load's own scheduled power is real demand at
            # the switchboard -- a NEGATIVE LHS coefficient (unlike
            # solar_used/discharge/grid_import, which are +1 SUPPLY
            # terms), the same sign convention as charge/grid_export
            # (things that consume rather than provide net supply).
            # Real bug caught by this file's own dedicated test: using
            # +1.0 here made the balance equation get EASIER to satisfy
            # as adequacy_power increased, which is backwards -- it
            # forced discharge+grid_import+adequacy_power to sum to
            # exactly the (here, zero) base demand, making any real
            # target infeasible outright.
            terms[adequacy_vars[al.name][t]] = -1.0
        # nimbus issue #774: a thermal load's own power draw is real
        # demand at the switchboard, same sign convention as adequacy_vars
        # just above (a negative LHS coefficient -- consumes rather than
        # supplies).
        for tl in thermal_loads:
            terms[thermal_power_vars[tl.name][t]] = -1.0
        # Named (2026-08-18) so its dual value -- the real-time shadow
        # price of energy at this period, exactly what a live spot/P2P
        # rate is supposed to approximate -- is directly readable rather
        # than an anonymous row index. The single most economically
        # meaningful dual in this whole model.
        p.add_eq_constraint(terms, rhs, name=f"power_balance_t{t}")
        if grid.site_import_limit_kw > 0:
            _add_site_import_limit(
                p,
                t,
                charge_vars[batteries[0].name][t],
                grid.site_import_limit_kw,
                solar_used[t],
                {
                    v: -c
                    for v, c in terms.items()
                    if c < 0 and v not in (grid_export[t], solar_used[t])
                },
                {shed_vars[sl.name][t]: -1.0 for sl in sheddable_loads},
                rhs,
            )

    # ---- Same-period wash-trade prevention (see module docstring,
    # "SAME-PERIOD WASH-TRADE PREVENTION" -- two structural constraints,
    # both required, closing the two independent pathways found via real
    # household data) ----
    for t in range(n):
        # (1) Direct grid pathway: export can only be funded by real
        # solar surplus or genuine battery discharge -- from ANY
        # battery, nimbus issue #467 sums across the whole `batteries`
        # list here, since a real household meter only sees the SYSTEM's
        # combined discharge, not which participant it came from -- never
        # a same-period grid_import[t]: grid_export[t] - solar_used[t] -
        # sum(discharge) <= 0.
        p.add_ub_constraint(
            {
                grid_export[t]: 1.0,
                solar_used[t]: -1.0,
                **{discharge_vars[b.name][t]: -1.0 for b in batteries},
            },
            0.0,
        )
        for b in batteries:
            # (2) Battery-routed pathway (PER BATTERY, nimbus issue #467
            # -- each battery can only draw on ITS OWN previously-
            # existing SoC, never another battery's): discharge[t] can
            # only draw on SoC that genuinely existed BEFORE this
            # period's own charging, never energy added within the same
            # period -- discharge[t]*hours[t]/discharge_efficiency <=
            # soc[t-1] - min_soc_kwh (b.initial_soc_kwh stands in for
            # soc[-1] at t=0, a known constant, so it moves straight to
            # the RHS rather than needing a variable term).
            #
            # nimbus issue #328: as originally written, this constraint
            # implicitly forced soc[t-1] >= min_soc_kwh for ALL t -- even at
            # discharge[t]=0 (its own lb), satisfying the inequality still
            # required soc[t-1]-min_soc_kwh >= 0, silently reintroducing a
            # hard floor the soc[]/underfill[]/overfill[] relaxation above
            # was specifically built to remove. Fixed the same way as the
            # terminal-value segment-fill equality above: fold in
            # underfill[t-1] (pinned to exactly max(0, min_soc_kwh -
            # soc[t-1]) by its own cost). When soc[t-1] >= min_soc_kwh this
            # is unchanged (underfill[t-1] pinned to 0). When soc[t-1] is
            # genuinely below the floor, the RHS collapses to exactly 0,
            # forcing discharge[t]=0 -- the LP correctly cannot discharge
            # energy that doesn't exist above the floor, and must recover
            # (via charging or waiting) before it can discharge again, which
            # is exactly the intended "schedule recovery, don't pretend"
            # behaviour. At t=0 there is no underfill[-1] variable --
            # b.initial_soc_kwh is a known constant, so the equivalent
            # max(0, ...) is computed directly in Python rather than via an
            # LP variable, with the identical effect.
            draw_coeff = hours[t] / b.discharge_efficiency
            if t == 0:
                p.add_ub_constraint(
                    {discharge_vars[b.name][t]: draw_coeff},
                    max(0.0, b.initial_soc_kwh - b.min_soc_kwh),
                )
            else:
                p.add_ub_constraint(
                    {
                        discharge_vars[b.name][t]: draw_coeff,
                        soc_vars[b.name][t - 1]: -1.0,
                        underfill_vars[b.name][t - 1]: -1.0,
                    },
                    -float(soc_floors[b.name][t - 1]),
                )
            # (3) Combined-direction cap (nimbus issue #245, kept PER
            # PARTICIPANT under #467 -- two independent battery systems
            # legitimately charging and discharging simultaneously in
            # the same period is real, not a wash trade; pooling this
            # cap across batteries would incorrectly forbid that). The
            # physical battery has one DC current direction at any
            # instant -- it cannot charge and discharge simultaneously,
            # so charge[t] and discharge[t] (independent LP variables
            # with no link between them otherwise) left an unconstrained
            # degeneracy budget wide open. A bad upstream price signal
            # (nimbus issue #236) let the LP inflate both freely in the
            # same period -- e.g. charge=17.98 + discharge=16.91 kW,
            # netting to the real -1.06 kW charge the LP had actually
            # decided on, with the rest pure wash-trade noise nothing
            # pinned down. This single linear constraint kills that
            # budget without a MILP reformulation: charge[t] +
            # discharge[t] <= max(max_charge_kw, max_discharge_kw). On
            # any normal row only one side is ever nonzero, so the cap
            # sits above both individual ub's already in force and
            # changes nothing; it only binds on a wash-trade row,
            # forcing the LP back to its real net. (A true `charge[t]*
            # discharge[t] == 0` complementarity needs a binary per
            # period -- MILP, tracked separately as issue #238 -- but
            # the objective already has no incentive for simultaneous
            # nonzero once #242 landed, so this linear cap is sufficient
            # in practice.)
            p.add_ub_constraint(
                {charge_vars[b.name][t]: 1.0, discharge_vars[b.name][t]: 1.0},
                max(b.max_charge_kw, b.max_discharge_kw),
                # Named (nimbus #2684): at full power this row can carry
                # the price of the battery's own power limit.
                name=shadow_prices.power_cap_row(b.name, t),
            )
            # (3b) True direction exclusivity (nimbus issue #238, #1535):
            # the linear cap above bounds the combined magnitude but a
            # profitable spread (export price above import price) still
            # buys charge and discharge in the same period -- #1535's
            # reduced case had 23 of 24 such periods. One binary per
            # battery per period: charge <= cub * y, discharge <= dub *
            # (1 - y). Per participant, never pooled: one battery charging
            # while another discharges is real. Each side's own per-period
            # upper bound is the big-M, and a period where either side is
            # already 0 (gated, spike-pinned, P2P charge gate) needs none.
            if f"battery_dir_{b.name}_{t}" in direction_binaries:
                _add_direction_binary(
                    p,
                    f"battery_dir_{b.name}_{t}",
                    charge_vars[b.name][t],
                    discharge_vars[b.name][t],
                )
        # (4) Two-tier export bonus (see elements.py's own GridConfig
        # docstring): export_bonus[t] can never exceed that SAME period's
        # real total export[t] -- can't claim bonus volume for export
        # that never actually happened -- export_bonus[t] - grid_export[t]
        # <= 0.
        if has_export_bonus:
            assert export_bonus is not None  # mypy issue #384, see above
            p2p_export.add_export_bonus_le_export_constraint(
                p, export_bonus[t], grid_export[t]
            )
        # (5) Combined grid-direction cap (nimbus issue #266): constraints
        # (1)+(2) above close the SAME-PERIOD WASH-TRADE pathway (import
        # funding export via a fresh charge-then-discharge round trip
        # within one period) but do NOT close a real, different gap --
        # grid_import[t] funding charge[t] while an entirely separate,
        # already-existing SoC (accumulated in an EARLIER period, so (2)
        # never blocks it) simultaneously discharges to fund grid_export[t]
        # in that SAME period. Neither leg is a wash trade at the LP-
        # accounting level (the imported energy and the exported energy
        # are genuinely different electrons, logically speaking), but a
        # real household's single grid connection can only carry current
        # in one direction at any instant -- confirmed live (Mark
        # Purcell): a real capture showed grid_import_kw=13.133 and
        # grid_export_kw=30.0 simultaneously in the identical period,
        # reproduced again (import=6.897/export=30.0, a smaller but still
        # real violation) by replaying the exact same real solar/load/
        # price inputs through this file's own (1)-(4) constraints alone
        # -- i.e. this gap is NOT closed by (1)-(4), confirmed empirically
        # before writing this fix, not assumed.
        #
        # Same technique as (3)'s own battery-side cap, same honest
        # caveat: bounds the combined magnitude, does not fully eliminate
        # every possible simultaneous-nonzero case (a true `grid_import[t]
        # * grid_export[t] == 0` complementarity needs a binary per
        # period -- MILP, tracked separately as issue #238) --
        # grid_import[t] + grid_export[t] <= max(import_limit_kw,
        # export_limit_kw). On any normal row only one side is ever
        # meaningfully nonzero, so the cap sits above both individual
        # ub's already in force and changes nothing there; it only binds
        # on a row exploiting this gap, forcing the LP back toward a
        # single real net direction.
        p.add_ub_constraint(
            {grid_import[t]: 1.0, grid_export[t]: 1.0},
            max(float(import_limit_arr[t]), float(export_limit_arr[t])),
        )
        # (5b) True grid direction exclusivity (nimbus issue #238, #1535):
        # one connection carries current one way, so ordinary import and
        # export never share a period. #390's penalised grid_import_excess
        # stays OUTSIDE this on purpose: it is the last-resort valve that
        # keeps a plan when the battery can deliver a pinned P2P block but
        # not the house as well (#1610), reported as a breach rather than
        # as fictitious net delivery. A P2P-pinned period already has
        # import ub 0 and needs no binary.
        if f"grid_dir_{t}" in direction_binaries:
            _add_direction_binary(p, f"grid_dir_{t}", grid_import[t], grid_export[t])

    # ---- SoC-dependent power curves (see BatteryConfig's own
    # charge_power_curve/discharge_power_curve docstring for the full
    # "real CC->CV charge taper near full, BMS-precision caution near
    # empty" reasoning). None (the default, either field) adds nothing
    # here -- charge[t]/discharge[t] stay bounded only by the flat
    # ub=max_charge_kw/max_discharge_kw already set at their own
    # construction above, byte-identical to every scenario built before
    # these fields existed.
    #
    # When provided: standard LP technique for a concave piecewise-
    # linear UPPER BOUND -- the true achievable power at any soc equals
    # the MINIMUM, over every curve segment, of that segment's own line
    # (intercept + slope*soc) extended in both directions. Expressed as
    # one <= constraint PER SEGMENT PER PERIOD on the already-existing
    # charge[t]/discharge[t] and soc[t-1] variables -- no new LP
    # variables at all (unlike terminal_value_breakpoints), so real LP
    # growth here is purely additional constraint rows, nothing more.
    # soc[t-1] is each battery's own initial_soc_kwh (a known constant) at t==0,
    # same convention as the wash-trade-prevention constraint (2) just
    # above -- moves straight to the RHS rather than needing a variable
    # term.
    for b in batteries:
        for var_list, curve in (
            (charge_vars[b.name], b.charge_power_curve),
            (discharge_vars[b.name], b.discharge_power_curve),
        ):
            if curve is None:
                continue
            socs = [s for s, _pw in curve]
            powers = [pw for _s, pw in curve]
            for seg_i in range(len(curve) - 1):
                slope = (powers[seg_i + 1] - powers[seg_i]) / (
                    socs[seg_i + 1] - socs[seg_i]
                )
                intercept = powers[seg_i] - slope * socs[seg_i]
                for t in range(n):
                    if t == 0:
                        p.add_ub_constraint(
                            {var_list[t]: 1.0},
                            intercept + slope * b.initial_soc_kwh,
                        )
                    else:
                        p.add_ub_constraint(
                            {var_list[t]: 1.0, soc_vars[b.name][t - 1]: -slope},
                            intercept,
                        )

    # ---- Adequacy deadline constraints -- one inequality per adequacy
    # load, NOT per period: cumulative energy delivered through the
    # deadline, PLUS the shortfall slack (nimbus issue #477), must reach
    # target_kwh. LPProblem only has <=, so this is expressed as
    # -sum(power*hours) - shortfall <= -target_kwh. The sum always runs
    # 0..deadline_period (not earliest_period..deadline_period) -- when
    # `allowed` is given, periods outside it already have their own
    # variable bounded to 0 above, so including them here is harmless
    # and correct; using 0 as the start avoids this constraint silently
    # disagreeing with a real `allowed` mask that doesn't line up with
    # earliest_period. A genuinely expensive-to-fully-serve target no
    # longer makes the whole plan infeasible -- it costs shortfall_price
    # per kWh short instead, a real priced tradeoff visible in the
    # output rather than a solver-wide failure.
    for al in adequacy_loads:
        if al.windows is not None:
            # nimbus issue #612: one constraint PER WINDOW, each summed
            # ONLY over that window's own [earliest_period, deadline_period]
            # range -- not from 0 like the single-window case just below.
            # Windows are chronologically disjoint (validated in
            # AdequacyLoadConfig.__post_init__), so summing a later
            # window from 0 would double-count an earlier window's own
            # already-delivered energy toward a target it was never
            # meant to satisfy -- the whole point of #612 is that EACH
            # day owes its own fresh target, not one target amortized
            # across the full horizon.
            for i, w in enumerate(al.windows):
                window_range = range(w.earliest_period, w.deadline_period + 1)
                terms = {adequacy_vars[al.name][t]: -hours[t] for t in window_range}
                terms[adequacy_window_shortfall_vars[al.name][i]] = -1.0
                p.add_ub_constraint(
                    terms, -w.target_kwh, name=f"adequacy_deadline_{al.name}_w{i}"
                )
            continue
        window = range(al.deadline_period + 1)
        terms = {adequacy_vars[al.name][t]: -hours[t] for t in window}
        terms[adequacy_shortfall_vars[al.name]] = -1.0
        # Named (2026-08-18) -- its dual is the marginal cost of this
        # specific deadline, e.g. "how much cheaper would the plan be if
        # this load had one more hour to finish."
        p.add_ub_constraint(terms, -al.target_kwh, name=f"adequacy_deadline_{al.name}")

    # ---- Minimum total export commitment (see module docstring,
    # "MINIMUM TOTAL EXPORT COMMITMENT") -- sum(export*hours) >=
    # min_export_kwh, expressed as <= by negating both sides (same
    # technique as the adequacy deadline constraint just above). No-op
    # when grid.min_export_kwh is None (the default).
    if grid.min_export_kwh is not None:
        terms = {grid_export[t]: -hours[t] for t in range(n)}
        # Named (2026-08-18) -- its dual is the marginal cost of this
        # commitment floor, e.g. "how much cheaper would tonight's plan be
        # without this minimum-export requirement."
        p.add_ub_constraint(terms, -grid.min_export_kwh, name="min_export_commitment")

    # ---- Two-tier export bonus cumulative cap (see elements.py's own
    # GridConfig docstring) -- sum(export_bonus[t]*hours[t]) <=
    # export_bonus_volume_kwh, applied SEPARATELY PER REAL CALENDAR DAY,
    # not once across the whole horizon. No-op when grid.export_bonus_*
    # is None (the default).
    #
    # Real bug found and fixed the same day this feature was built
    # (2026-08-17): a single global cap across a multi-day horizon lets
    # the LP greedily front-load the ENTIRE bonus allocation into the
    # very first real P2P window it sees, then behave as if it's
    # permanently exhausted its P2P eligibility for every later night --
    # confirmed live: night 1 correctly sold cleanly all evening, but
    # nights 2-4 progressively collapsed, night 4 showing ZERO export the
    # entire window. Real P2P settlement resets every single night, not
    # once per multi-day horizon -- the cap needs to mean "up to N kWh
    # PER DAY", not "up to N kWh, ever, across however many days this
    # solve happens to look at."
    #
    # Grouped by `periods.period_starts`' own real calendar date. Falls
    # back to ONE global constraint (the previous behaviour) when the
    # grid has no calendar anchor (`periods.start is None`) -- there's no
    # way to know where a real day boundary falls without real
    # timestamps, so a single conservative cap is the only honest option
    # in that case, not a silent behaviour change.
    if has_export_bonus:
        assert export_bonus is not None  # mypy issue #384, see above
        # Per-real-calendar-day cumulative cap + latest-preferred
        # tie-breaker -- extracted to p2p_export.py (nimbus issue #355),
        # see that module's own add_export_bonus_cumulative_caps()
        # docstring for the full "why per-day not global" and "why
        # latest not earliest" reasoning (both real, live household
        # findings, not design choices made in the abstract).
        p2p_export.add_export_bonus_cumulative_caps(
            p,
            {t: export_bonus[t] for t in range(n)},
            periods,
            grid,
            use_secondary=_use_secondary_costs,
        )

    # nimbus issue #491: ranging is opt-in via `compute_signals` (see
    # build_plan()'s own docstring for why this isn't unconditional --
    # a real measured timing regression on this project's own most
    # LP-structurally-complex real scenario).
    #
    # nimbus issue #696/#702: `_use_secondary_costs` (computed once, up
    # front, from config alone -- see its own comment above) is the
    # single source of truth for whether this solve actually engages the
    # caller's requested `solve_options` -- False only when the caller
    # passed `solve_options=None` in the first place. `LPProblem.solve()`
    # itself now handles the MIP case (see its own docstring, #702) via
    # pin-and-relax, so there is no MIP-specific fallback left here.
    solve_kwargs: dict[str, Any] = {
        "ranging": compute_signals,
        "keep_basis": bool(compute_offer_curve),
        "options": solve_options if _use_secondary_costs else None,
    }
    # nimbus issue #1797: `lp_solve_hook` is how the two-stage stochastic
    # solve (solver/stochastic_dispatch.py) replaces this one solve with the
    # joint, scenario-replicated problem. None (every other caller) is the
    # ordinary solve, unchanged.
    result: LPResult = (
        p.solve(**solve_kwargs)
        if lp_solve_hook is None
        else lp_solve_hook(
            p,
            solve_kwargs,
            thermal_hard_deadline=thermal_hard_deadline,
            direction_binaries=direction_binaries,
        )
    )
    if result.status != "optimal":
        return _infeasible_plan(
            periods,
            result.status,
            result.iterations,
            raw_status=result.raw_status,
            # nimbus issue #1179: the whole point -- a FAILING cycle now
            # carries whether it took the minimum-weight fallback, so the
            # failure warning can say so itself instead of leaving it to be
            # inferred from a separate warning that happens to share a
            # second.
            calibration_min_weight_fallback=result.calibration_min_weight_fallback,
            calibration_fallback_reason=result.calibration_fallback_reason,
            calibration_weight_used=result.calibration_weight_used,
            # nimbus issue #1179: HiGHS's own numbers and the captured model
            # reach the one warning line that reports the failure, so the
            # next episode is read rather than inferred.
            highs_info=result.highs_info,
            failing_model_path=result.failing_model_path,
        )

    def _get(names: list[str]) -> NDArray[np.float64]:
        return p.values_of(result, names)

    plan_sheddable = [
        SheddableLoadPlan(
            name=sl.name,
            # mypy issue #384: numpy's own stubs widen a float64 array
            # arithmetic result to floating[Any] -- a real stub-precision
            # gap, not a real bug (see this project's own CLAUDE.md GBRT-
            # vs-k-NN finding for the general pattern); explicit dtype
            # keeps the real, narrower float64 contract Plan/
            # SheddableLoadPlan both declare.
            served_kw=(sl.forecast_kw - _get(shed_vars[sl.name])).astype(np.float64),
            shed_kw=_get(shed_vars[sl.name]),
            subentry_id=sl.subentry_id,
        )
        for sl in sheddable_loads
    ]
    plan_adequacy = []
    for al in adequacy_loads:
        power_arr = _get(adequacy_vars[al.name])
        if al.windows is not None:
            # nimbus issue #612: no single "the deadline" any more --
            # delivered_by_deadline_kwh becomes the real total delivered
            # across the WHOLE horizon (every window combined). That
            # field genuinely has zero downstream consumers today
            # (checked directly, solver_writer.py never reads it), so
            # the aggregate-total shape is still safe for it.
            delivered_by_deadline_kwh = float(np.sum(power_arr * hours))
            # nimbus issue #739 (Mark Purcell, live finding, real
            # household): shortfall_kwh is NOT the same situation --
            # solver_writer.py DOES read it directly, as the household-
            # facing "will miss target by X kWh" status text
            # (plan_shortfall_kwh). Summing every window's own slack
            # across the WHOLE multi-day horizon silently folds in every
            # FUTURE day's own not-yet-open window too -- a future day's
            # target genuinely hasn't been delivered yet (its own window
            # hasn't started), which is expected and not a real
            # shortfall, but it looks identical to one once summed into
            # a single number. Confirmed live: a load whose TODAY
            # schedule fully covers its target (0.000 real implied
            # shortfall) still reported "will miss target by 2.38 kWh" --
            # a magnitude consistent with one or more future days' own
            # untouched targets leaking into the aggregate. Only the
            # NEAREST window (`windows[0]`, the same real-time-relevant
            # window #712/#713's own floor-crossing fix and the legacy
            # earliest/deadline-period fields already treat as "the one
            # that matters for single-value reporting") reflects what a
            # household actually needs to know right now.
            shortfall_kwh = p.value_of(
                result, adequacy_window_shortfall_vars[al.name][0]
            )
        else:
            delivered_by_deadline_kwh = float(
                np.sum(
                    power_arr[0 : al.deadline_period + 1]
                    * hours[0 : al.deadline_period + 1]
                )
            )
            shortfall_kwh = p.value_of(result, adequacy_shortfall_vars[al.name])
        # nimbus issue #483 (sub-issue 7 of #476, "shadow costing per
        # device"): lambda(t) read straight from the same power_
        # balance_t{t} dual #613's own per-period shadow_price exposes,
        # with the identical #662 hours-scaling correction (the raw dual
        # comes out in "$ per kW of RHS," not $/kWh, until divided by
        # this period's own duration) -- computed unconditionally, every
        # adequacy load has a real marginal cost regardless of whether
        # value_per_kwh is configured.
        lambda_arr = np.array(
            [result.duals.get(f"power_balance_t{t}", 0.0) / hours[t] for t in range(n)]
        )
        marginal_cost = float(np.sum(lambda_arr * power_arr * hours))
        # nimbus issue #482: "what did the miner earn over what its
        # energy was worth" -- None (not 0.0) when this load has no
        # value_per_kwh configured at all, same "never fabricate a
        # number that isn't real" posture as AdequacyLoadPlan's own
        # docstring.
        profit_horizon: float | None = None
        if al.value_per_kwh is not None:
            value_arr = np.broadcast_to(
                np.asarray(al.value_per_kwh, dtype=np.float64), (n,)
            )
            profit_horizon = float(np.sum((value_arr - lambda_arr) * power_arr * hours))
        plan_adequacy.append(
            AdequacyLoadPlan(
                name=al.name,
                power_kw=power_arr,
                delivered_by_deadline_kwh=delivered_by_deadline_kwh,
                shortfall_kwh=shortfall_kwh,
                subentry_id=al.subentry_id,
                profit_horizon=profit_horizon,
                marginal_cost=marginal_cost,
            )
        )

    # nimbus issue #774: one ThermalLoadPlan per thermal load -- the
    # real, LP-solved power/temperature trajectory, mirroring BatteryPlan's
    # own per-participant construction just below.
    plan_thermal = [
        ThermalLoadPlan(
            name=tl.name,
            power_kw=_get(thermal_power_vars[tl.name]),
            temperature_c=_get(thermal_temp_vars[tl.name]),
            subentry_id=tl.subentry_id,
            # nimbus issue #940: straight off the config the LP was built
            # with, so what is published cannot disagree with what was
            # solved. Nothing in the LP reads these back.
            heating_rate_c_per_kwh=tl.heating_rate_c_per_kwh,
            idle_decay_c_per_hour=tl.idle_decay_c_per_hour,
            heating_rate_origin=tl.heating_rate_origin,
            idle_decay_origin=tl.idle_decay_origin,
        )
        for tl in thermal_loads
    ]

    # nimbus issue #467: per-battery arrays first, then the summed
    # aggregate from those SAME arrays -- guarantees battery_charge_kw/
    # battery_discharge_kw/battery_soc_kwh (every existing reader's own
    # field) is byte-identical to "sum of Plan.batteries", never a
    # separately-computed figure that could silently drift from it.
    plan_batteries = [
        BatteryPlan(
            name=b.name,
            charge_kw=_get(charge_vars[b.name]),
            discharge_kw=_get(discharge_vars[b.name]),
            soc_kwh=_get(soc_vars[b.name]),
        )
        for b in batteries
    ]
    battery_charge_kw_total = sum(
        (bp.charge_kw for bp in plan_batteries), np.zeros(n)
    ).astype(np.float64)
    battery_discharge_kw_total = sum(
        (bp.discharge_kw for bp in plan_batteries), np.zeros(n)
    ).astype(np.float64)
    battery_soc_kwh_total = sum(
        (bp.soc_kwh for bp in plan_batteries), np.zeros(n)
    ).astype(np.float64)

    # nimbus issue #781: the real dollar total of every battery's own
    # soft min/max-SoC violation penalty, computed directly from the
    # SAME solved underfill_vars/overfill_vars and the SAME
    # soft_soc_penalty_per_kwh rate already used to cost them above (see
    # that variable's own "set_cost" call sites) -- see Plan.soc_penalty_
    # cost's own docstring for why this needs to be its own explicit
    # number rather than silently folded into a residual.
    # An unreachable departure target's shortfall is a SoC-state penalty
    # priced at the same rate, so it is counted here too -- otherwise it
    # would fall into cost_breakdown()'s terminal_value_credit residual,
    # the #781 misattribution.
    departure_target_shortfall_kwh = {
        name: float(sum(p.value_of(result, var) for var in short_vars))
        for name, short_vars in departure_shortfall_vars.items()
    }
    # A later trip's target is always soft, so it is named only when short.
    for name, short_vars in later_shortfall_vars.items():
        kwh = float(sum(p.value_of(result, var) for var in short_vars))
        if kwh > 1e-6:
            departure_target_shortfall_kwh[name] = (
                departure_target_shortfall_kwh.get(name, 0.0) + kwh
            )
    soc_penalty_cost = soft_soc_penalty_per_kwh * float(
        sum(
            float(np.sum(_get(underfill_vars[b.name])))
            + float(np.sum(_get(overfill_vars[b.name])))
            for b in batteries
        )
        + sum(departure_target_shortfall_kwh.values())
    )
    # #2914: what holds a long trip at the car's minimum. Not money, and not a
    # limit broken either: such a car charges on the way. Left out of the total.
    trip_penalty = soft_soc_penalty_per_kwh * float(
        sum(
            weight * float(p.value_of(result, var))
            for var, weight in trip_penalties.items()
        )
    )

    # nimbus issue #491 (Signals 2/7 of #489): grid-operator + per-battery
    # headroom/forced-cost signals, straight off result's own ranging
    # (see LPResult.bound_headroom()'s own docstring) and reduced costs.
    # None (not 0/fabricated) whenever ranging itself wasn't valid for
    # this solve -- same honest-diagnostic posture as duals/reduced_costs
    # already use elsewhere on this class.
    def _headroom_up(var: str) -> float:
        h = result.bound_headroom(var)
        return h.up if h is not None else 0.0

    def _headroom_is_unranged(var: str) -> bool:
        """nimbus issue #496: did ranging actually answer for this variable?

        `_headroom_up()` returns 0.0 both when ranging says "zero width" and
        when there is no entry at all. Only the second case is invisible in the
        published number -- see the `grid_import_headroom_unranged` field's own
        comment for why `Headroom.degenerate` is the wrong flag here, and why
        the clamped case needs no flag.
        """
        return result.bound_headroom(var) is None

    def _rhs_headroom(row: str) -> tuple[float, float]:
        h = result.rhs_headroom(row)
        return (h.up, h.down) if h is not None else (0.0, 0.0)

    if result.ranging_valid:
        grid_import_headroom_kw = np.array(
            [_headroom_up(f"grid_import_{t}") for t in range(n)]
        )
        grid_export_headroom_kw = np.array(
            [_headroom_up(f"grid_export_{t}") for t in range(n)]
        )
        # nimbus issue #496: keyed off the same variable names the headroom
        # figures themselves come from, so a flag and the figure it qualifies
        # cannot drift apart.
        grid_import_headroom_unranged = np.array(
            [_headroom_is_unranged(f"grid_import_{t}") for t in range(n)],
            dtype=bool,
        )
        grid_export_headroom_unranged = np.array(
            [_headroom_is_unranged(f"grid_export_{t}") for t in range(n)],
            dtype=bool,
        )
        forced_import_cost = np.array(
            [
                result.reduced_costs.get(f"grid_import_{t}", 0.0) / hours[t]
                for t in range(n)
            ]
        )
        forced_export_cost = np.array(
            [
                result.reduced_costs.get(f"grid_export_{t}", 0.0) / hours[t]
                for t in range(n)
            ]
        )
        # nimbus issue #492 (Signals 3/7 of #489): switchboard headroom
        # -- how much MORE/LESS total load this period could genuinely
        # absorb before its own real-time price λ(t) would change,
        # straight from the power_balance_t{t} row's own RHS ranging
        # (see GridSignals' own docstring for a real, hand-verified
        # example).
        _load_headroom = [_rhs_headroom(f"power_balance_t{t}") for t in range(n)]
        load_headroom_up_kwh = np.array([up for up, _dn in _load_headroom])
        load_headroom_down_kwh = np.array([dn for _up, dn in _load_headroom])
        grid_signals: GridSignals | None = GridSignals(
            grid_import_headroom_kw=grid_import_headroom_kw,
            grid_import_headroom_kwh=(grid_import_headroom_kw * hours).astype(
                np.float64
            ),
            grid_export_headroom_kw=grid_export_headroom_kw,
            grid_export_headroom_kwh=(grid_export_headroom_kw * hours).astype(
                np.float64
            ),
            grid_import_headroom_unranged=grid_import_headroom_unranged,
            grid_export_headroom_unranged=grid_export_headroom_unranged,
            forced_import_cost=forced_import_cost,
            forced_export_cost=forced_export_cost,
            # nimbus issue #493 (not yet built): "min'd with the
            # envelope" is real, honestly-scoped follow-up work -- there
            # is no envelope to min against yet, so these two are simply
            # the plan-consistent headroom on its own for now.
            flex_available_up_kw=grid_import_headroom_kw,
            flex_available_down_kw=grid_export_headroom_kw,
            load_headroom_up_kwh=load_headroom_up_kwh,
            load_headroom_down_kwh=load_headroom_down_kwh,
        )
    else:
        grid_signals = None

    def _battery_signals(i: int, b: BatteryConfig) -> BatterySignals:
        up = (
            b.max_charge_kw
            - plan_batteries[i].charge_kw
            + plan_batteries[i].discharge_kw
        ).astype(np.float64)
        down = (
            b.max_discharge_kw
            - plan_batteries[i].discharge_kw
            + plan_batteries[i].charge_kw
        ).astype(np.float64)
        up_ranging = down_ranging = None
        if result.ranging_valid:
            # nimbus issue #1985: for a variable resting AT its upper bound,
            # HiGHS's bound ranging says where that bound could move before
            # the basis changes, which can lie above the bound itself -- a
            # battery charging flat out read 0.32 kW of "plan-consistent"
            # room it physically did not have. Clamped to the physical
            # figure, which is what this field promises.
            up_ranging = np.minimum(
                [_headroom_up(f"battery_charge_{b.name}_{t}") for t in range(n)], up
            )
            down_ranging = np.minimum(
                [_headroom_up(f"battery_discharge_{b.name}_{t}") for t in range(n)],
                down,
            )
        return BatterySignals(
            name=b.name,
            available_up_kw=up,
            available_down_kw=down,
            available_up_ranging_kw=up_ranging,
            available_down_ranging_kw=down_ranging,
        )

    plan_battery_signals = [_battery_signals(i, b) for i, b in enumerate(batteries)]

    # nimbus issue #492 (Signals 3/7 of #489): per-load intent bands --
    # see LoadSignals' own docstring for the full classification rule.
    # Guarded on ranging_valid the same way grid_signals is (the whole
    # LIST is empty rather than per-field None, since every field here
    # fundamentally needs ranging, unlike BatterySignals' own physical/
    # ranging split).
    _INTENT_TOL = 1e-6

    def _load_signal(
        name: str,
        var_names: list[str],
        var_ub: list[float],
        *,
        mirror_against: NDArray[np.float64] | None = None,
    ) -> LoadSignals:
        """`mirror_against`, when given (a sheddable load's own risk-
        adjusted forecast), reframes the registered `shed_{name}_{t}`
        variable's own ranging into the household-facing SERVED/draw
        quantity instead (`served = mirror_against - shed`) -- verified
        directly against both of #492's own worked examples, which
        neither match classifying the raw shed variable itself: a
        cheap-window case where shedding costs nothing extra reports
        `UNLIMIT, band_max ~= forecast` (the DEVICE may draw anywhere up
        to its own forecast, not "shedding may range up to max_shed"),
        and a peak-price case where shedding is cheaper than serving
        reports `SET 0` for the device's own draw (shed pinned at its
        max, so served is pinned at 0) with a POSITIVE reduced cost on
        the served side (serving one more kWh there would cost the
        plan money) -- the raw shed variable's own reduced cost is
        negative in that same scenario, the opposite sign. `None`
        (adequacy loads): the registered variable already IS the
        device's own draw, no transform needed.

        Classifies from the REDUCED COST first, not the ranging band's
        own numeric width -- a real, hand-verified finding while
        building this (see a minimal two-variable LP: x in [0,3] cost
        -1, y >= 0 cost 2, x+y==5 -- x pins at its own ub=3, genuinely
        NOT a tie, yet `bound_headroom("x")` still reports a full
        `down=3.0, up=2.0` range). `col_bound_up`/`col_bound_dn`
        ranging answers "how far could this variable's own BOUND move
        before the optimal BASIS's qualitative structure changes" --
        NOT "how far could the CURRENT VALUE move while the objective
        stays flat". Those two questions coincide only when the
        variable is genuinely tied (reduced cost == 0, truly basic);
        for a variable pinned at a bound by a real cost preference, the
        structural range can be wide even though there is zero real
        economic flex. So: reduced cost decides UNLIMIT vs SET (the
        textbook meaning of a zero vs nonzero reduced cost -- basic vs
        bound-pinned); the structural ranging range is only used to
        size the band when UNLIMIT (a real, meaningful "how far this
        could move" figure for a genuinely free variable). SET reports
        the variable's own actual committed value as both band edges --
        its honest "limit", not a wider structural range that would
        mislead a household reading `SET 0` into `band_max: 3`."""
        x = _get(var_names)
        band_min = np.zeros(n, dtype=np.float64)
        band_max = np.zeros(n, dtype=np.float64)
        rc_kwh = np.zeros(n, dtype=np.float64)
        degenerate = np.zeros(n, dtype=np.bool_)
        intent: list[str] = []
        for t in range(n):
            h = result.bound_headroom(var_names[t])
            raw_val = float(x[t])
            raw_ub = float(var_ub[t])
            if h is not None:
                raw_lo = max(0.0, raw_val - h.down)
                raw_hi = min(raw_ub, raw_val + h.up)
                is_degenerate = h.degenerate
            else:
                raw_lo = raw_val
                raw_hi = raw_val
                is_degenerate = True
            raw_rc = result.reduced_costs.get(var_names[t], 0.0) / hours[t]
            if mirror_against is not None:
                ceiling = float(mirror_against[t])
                val = ceiling - raw_val
                lo, hi = ceiling - raw_hi, ceiling - raw_lo
                ub = ceiling
                rc = -raw_rc
            else:
                val = raw_val
                lo, hi = raw_lo, raw_hi
                ub = raw_ub
                rc = raw_rc
            rc_kwh[t] = rc
            # nimbus issue #1981: a period whose own ceiling is ~0 (outside an
            # adequacy window, or a sheddable forecast of 0) has no headroom
            # either way, and its band below is clamped to zero width. The
            # unclamped ranging can still report room there, depending on the
            # basis HiGHS lands on (a sheddable load beside it was enough), so
            # the flag follows the band, not the ranging.
            degenerate[t] = is_degenerate or ub < _INTENT_TOL
            if ub < _INTENT_TOL:
                # This period's own ceiling is itself ~0 -- nothing real
                # to cap. UNLIMIT when the plan would genuinely take
                # MORE if it could (a negative reduced cost means
                # relaxing that bound would improve the objective);
                # otherwise the honest limit really is 0 (both band
                # edges collapse to val, which is itself ~0 here).
                is_unlimit = rc < -_INTENT_TOL
            else:
                is_unlimit = abs(rc) <= _INTENT_TOL
            if is_unlimit:
                band_min[t] = lo
                band_max[t] = hi
                intent.append("UNLIMIT")
            else:
                band_min[t] = val
                band_max[t] = val
                intent.append("SET")
        return LoadSignals(
            name=name,
            band_min_kw=band_min,
            band_max_kw=band_max,
            reduced_cost_per_kwh=rc_kwh,
            intent=intent,
            degenerate=degenerate,
        )

    plan_load_signals: list[LoadSignals] = []
    if result.ranging_valid:
        plan_load_signals = [
            _load_signal(
                sl.name,
                shed_vars[sl.name],
                load_ub[sl.name],
                mirror_against=effective_shed_forecast[sl.name],
            )
            for sl in sheddable_loads
        ] + [
            _load_signal(al.name, adequacy_vars[al.name], load_ub[al.name])
            for al in adequacy_loads
        ]

    # nimbus issue #494 (Signals 5/7 of #489): the period-0 offer-curve
    # price sweep, opt-in via compute_offer_curve -- see build_plan()'s
    # own docstring for the full mechanism/reasoning. `keep_basis=
    # compute_offer_curve` above (the p.solve() call) is what makes
    # result.sweep_cost() available at all here; still guarded on
    # `compute_offer_curve` explicitly (not just "does the LPResult
    # happen to have a live basis") so this block reads as a plain,
    # self-contained opt-in the same way the ranging block above does.
    def _offer_curves() -> dict[str, Any]:
        """The period-0 offer curve, the five `Plan` fields it fills. Run
        here, or later by `complete_offer_curve()` when deferred (#2121)."""
        _offer_curve_start = time.monotonic()
        hours0 = float(hours[0])
        # nimbus issue #733 (Mark Purcell, live finding, real household
        # install, both EV participants): sweep_cost_with_ranging()
        # warm-starts from `result`'s own already-solved HiGHS basis and
        # only ever changes ONE variable's cost coefficient
        # (`h.changeColCost`) before re-solving. When `result` came from
        # a CalibratedOptions (or Blended/Lex) solve, every OTHER
        # variable in that basis still carries its own `primary +
        # calibrated_weight * secondary` blended cost -- calibrated
        # specifically against the REAL, near-baseline price this cycle
        # actually solved at. Sweeping one variable's cost out to an
        # extreme domain edge (the Market Floor/Cap, nowhere near the
        # real price the calibration was computed for) makes that one
        # variable's incentive dominate the objective in a way the
        # calibration weight was never chosen to handle, while every
        # other variable's stale secondary weighting still resists
        # moving away from its own calibrated position -- confirmed live
        # and reproduced in a minimal synthetic scenario (offer curve
        # reports ~0 kW import at -$1/kWh; a genuine fresh re-solve at
        # that identical price correctly wants the full charge/import
        # envelope). A real, fresh CalibratedOptions re-solve at each
        # swept price (Mark's own tested-correct fix) would need a full
        # lex+calibration search per breakpoint -- `_calibrate_blend_
        # weight()`'s own up-to-40-step binary search, times up to
        # `_OFFER_CURVE_MAX_BREAKPOINTS` steps per curve -- a real,
        # unmeasured cost risk against this project's own "total sweep
        # time under 0.5s" bar (#494) at production scale.
        #
        # This solves it structurally instead: the offer curve's own
        # question -- "what would the LP economically choose at this
        # hypothetical price" -- doesn't need the secondary/calibration
        # machinery at all. That machinery exists purely to break ties
        # among otherwise-equally-PRIMARY-optimal solutions for the REAL
        # dispatch decision; it was never meant to reflect genuine
        # economic value, which is exactly what a demand-response offer
        # curve is supposed to communicate. So the walk (and the
        # always-swept retail point) run against a SEPARATE, plain
        # (`options=None`, secondary never read -- byte-identical to
        # this module's own pre-#696 default) solve of the exact same
        # problem `p`, instead of `result`. Only built when the real
        # dispatch solve actually engaged secondary costs in the first
        # place (`_use_secondary_costs`) -- a plain-mode `result` is
        # already the correct, zero-extra-cost base for every other
        # install, exactly as before this fix.
        _offer_curve_base_result = (
            p.solve(keep_basis=True) if _use_secondary_costs else result
        )
        if _offer_curve_base_result.status != "optimal":
            # Honest fail-open: an already-optimal `result` proves the
            # real problem IS feasible, so a plain re-solve of the exact
            # same `p` failing here would be a genuine anomaly, not an
            # expected outcome -- fall back to `result` itself (the
            # pre-#733 behaviour) rather than let a real edge case here
            # take down the whole plan.
            _LOGGER.warning(
                "Nimbus offer curve: plain-mode base re-solve for the "
                "#733 fix did not reach optimal (status=%s) despite the "
                "real calibrated solve succeeding -- falling back to the "
                "calibrated basis for this cycle's curve (pre-#733 "
                "behaviour, may reproduce that issue's own symptom this "
                "cycle only)",
                _offer_curve_base_result.status,
            )
            _offer_curve_base_result = result

        # nimbus issue #678: walks each curve's own real breakpoints
        # directly instead of sampling #494's original fixed 7-point
        # grid (_offer_curve_price_grid(), removed by this issue) -- see
        # _offer_curve_ranging_walk()'s own docstring for the full
        # mechanism, including its answers to #678's own open questions
        # (the epsilon nudge past a boundary, the iteration safety cap)
        # and #705's own two additions (walking each side from whichever
        # end its real structure clusters near, plus the gap-targeted
        # backstop solve).
        # nimbus issue #1990: a real plan at another period-0 price is a
        # different LP, not this one with one cost moved. These are every
        # cost it would carry at that price, built from the same rules as
        # above: the import and export costs, the #390 valve (its markup is
        # 10x the plan's highest import price), the P2P shortfall rate, each
        # battery's #732 loss tie-break, and the soft-SoC penalty when it
        # was derived from prices. Swept together, each curve point is what
        # a solve at that price plans.
        def export_pen0(price: float) -> float:
            if export_floor_exempt0:
                return 0.0
            return float(
                export_floor_penalty_rates(np.array([price]), grid.export_floor_price)[
                    0
                ]
            )

        def _costs_at(
            imp: NDArray[np.float64], exp: NDArray[np.float64]
        ) -> dict[str, float]:
            excess_rate, short_rate = excess_and_short_rates(
                imp, exp, grid.export_bonus_price
            )
            costs = {
                grid_import[0]: float(imp[0]) * hours0,
                grid_export[0]: -(float(exp[0]) - export_pen0(float(exp[0]))) * hours0,
            }
            for t in range(n):
                costs[grid_import_excess[t]] = (float(imp[t]) + excess_rate) * float(
                    hours[t]
                )
            if 0 in solar_curtailed_vars:
                costs[solar_curtailed_vars[0]] = (
                    float(solar_curtailment_rates(exp[:1])[0]) * hours0
                )
            for t, short in block_short.items():
                costs[short] = short_rate * float(hours[t])
            for b in batteries:
                if b.name not in loss_rates:
                    continue
                old_c, old_d = loss_rates[b.name][0][0], loss_rates[b.name][1][0]
                new_c = min(
                    float(imp[0]) * (1.0 - b.charge_efficiency),
                    MIN_CHARGE_DISCHARGE_COST_SPREAD,
                )
                new_d = min(
                    float(imp[0]) * (1.0 / b.discharge_efficiency - 1.0),
                    MIN_CHARGE_DISCHARGE_COST_SPREAD,
                )
                c0, d0 = charge_vars[b.name][0], discharge_vars[b.name][0]
                costs[c0] = p._cost.get(c0, 0.0) + (new_c - old_c) * hours0
                costs[d0] = p._cost.get(d0, 0.0) + (new_d - old_d) * hours0
            if soft_soc_other_rates is not None:
                # The derived penalty reads the RAW grid prices, not the
                # risk-adjusted ones the LP costs carry (Mark Purcell, #1993):
                # period 0's raw price is the one whose adjusted price is the
                # swept one.
                raw_imp = np.array(grid.import_price, dtype=np.float64)
                raw_exp = np.array(grid.export_price, dtype=np.float64)
                if len(raw_imp):
                    raw_imp[0] = _raw_price_for_adjusted(
                        float(imp[0]),
                        float(raw_imp[0]),
                        grid.import_price_upper,
                        import_price_risk_aversion,
                        direction="up",
                    )
                if len(raw_exp):
                    raw_exp[0] = _raw_price_for_adjusted(
                        float(exp[0]),
                        float(raw_exp[0]),
                        grid.export_price_lower,
                        export_price_risk_aversion,
                        direction="down",
                    )
                penalty = soft_soc_penalty(raw_imp, raw_exp, soft_soc_other_rates)
                for b in batteries:
                    for var in (*underfill_vars[b.name], *overfill_vars[b.name]):
                        costs[var] = penalty
                for shorts in (departure_shortfall_vars, later_shortfall_vars):
                    for var in (v for vs in shorts.values() for v in vs):
                        costs[var] = penalty
                for var, weight in trip_penalties.items():
                    costs[var] = penalty * weight
            return costs

        base_imp = np.asarray(effective_import_price, dtype=np.float64)
        base_exp = np.asarray(effective_export_price, dtype=np.float64)

        def _import_costs(price: float) -> dict[str, float]:
            imp = base_imp.copy()
            imp[0] = price
            return _costs_at(imp, base_exp)

        def _export_costs(price: float) -> dict[str, float]:
            exp = base_exp.copy()
            exp[0] = price
            return _costs_at(base_imp, exp)

        # nimbus issue #1990: a swept point that imports and exports (or
        # charges and discharges) in one period is not a plan `build_plan`
        # publishes: it re-solves with one-way binaries (#238), first where
        # the plan was two-way, then everywhere if that moved the spread.
        # Either way it lands on the cheapest plan with every pair one-way,
        # and so does this point: a binary on one pair is exactly the
        # cheaper of holding either side at 0 (`_add_direction_binary`), so
        # a small branch-and-bound over warm re-solves on the sweep's own
        # solver, not a MIP. Past its node cap, one exact MIP on a copy.
        base_result = _offer_curve_base_result
        index = base_result._var_index
        # Each pair: its binary's name, the forward and reverse variables
        # (several for a shared charger's members, #2031), and the excess
        # import that does not count as ordinary import.
        pairs = (
            [
                (
                    f"grid_dir_{t}",
                    (grid_import[t],),
                    (grid_export[t],),
                    grid_import_excess[t],
                )
                for t in range(n)
            ]
            + [
                (
                    f"battery_dir_{b.name}_{t}",
                    (charge_vars[b.name][t],),
                    (discharge_vars[b.name][t],),
                    None,
                )
                for b in batteries
                for t in range(n)
            ]
            + [
                (
                    f"charger_dir_{g}_{t}",
                    tuple(charge_vars[m.name][t] for m in members),
                    tuple(discharge_vars[m.name][t] for m in members),
                    None,
                )
                for g, members in _shared_charger_groups(batteries).items()
                for t in range(n)
            ]
        )

        def _two_way(xs: NDArray[np.float64], held: frozenset[str]):
            for pair in pairs:
                name, fwd, rev, excess = pair
                if name in held:
                    continue
                a = sum(float(xs[index[v]]) for v in fwd)
                b_ = sum(float(xs[index[v]]) for v in rev)
                if excess is not None:
                    a -= float(xs[index[excess]])
                if min(a, b_) > _OPPOSING_TOLERANCE_KW:
                    return pair
            return None

        exact_left = [_OFFER_CURVE_EXACT_PAIR_BUDGET // max(1, len(pairs))]

        def _exact_mip(
            cost: dict[str, float], var: str, xs: NDArray[np.float64]
        ) -> float | None:
            """`build_plan`'s own rounds on a copy (Mark Purcell, #1993): a
            binary first only where the point is two-way, then on every pair
            if that leaves one two-way. On a tie the two can settle on
            different answers, so this follows the same order."""
            targeted = []
            held: set[str] = set()
            while (pair := _two_way(xs, frozenset(held))) is not None:
                targeted.append(pair)
                held.add(pair[0])
            for rounds in (targeted, pairs):
                q = copy.deepcopy(p)
                q._cost.update(cost)
                for name, fwd, rev, _excess in rounds:
                    _add_group_direction_binary(q, name, fwd, rev)
                exact = q.solve()
                if exact.status != "optimal":
                    return None
                solved = np.array(
                    [q.value_of(exact, v) for v in base_result._var_names]
                )
                if _two_way(solved, frozenset()) is None:
                    return q.value_of(exact, var)
            return q.value_of(exact, var)

        # #2054: the plan's own direction rounds may already hold binaries in
        # `p`, and the base solve fixes them at the retail price's answer. A
        # one-way point at another price is then optimal only within that
        # fixed direction pattern (found on a paid-to-import shared charger:
        # 3 kW now at -0.54 where a fresh solve waits to be paid -1.00), so
        # it is checked by the exact MIP, which frees them, within the same
        # budget as every other exact solve.
        plan_held_binaries = p.is_mip

        def _point_value(var: str, costs: Callable[[float], dict[str, float]]):
            def value(price: float, step: SweepRangingStep) -> tuple[float, bool]:
                x = step.x
                if x is None:
                    return step.value, True
                first = _two_way(x, frozenset())
                if first is None:
                    if not plan_held_binaries or exact_left[0] <= 0:
                        return step.value, True
                    exact_left[0] -= 1
                    exact = _exact_mip(costs(price), var, x)
                    if exact is None or abs(exact - step.value) <= (
                        _OFFER_CURVE_VALUE_TOL
                    ):
                        return step.value, True
                    return exact, False
                return one_way(price, step, x, first), False

            def one_way(
                price: float, step: SweepRangingStep, x: NDArray[np.float64], first
            ) -> float:
                cost = costs(price)
                # The two-way point bounds every one-way plan from below:
                # a leaf that matches it is optimal, and the search stops.
                floor = step.objective
                best: list[float] = []  # [objective, value] of the best leaf
                nodes = 0
                # The sweep already solved the root: start at its two branches.
                name, fwd, rev, _excess = first
                stack: list[tuple[tuple[str, ...], frozenset[str]]] = [
                    (tuple(rev), frozenset({name})),
                    (tuple(fwd), frozenset({name})),
                ]
                while stack:
                    zero, held = stack.pop()
                    nodes += 1
                    if nodes > _OFFER_CURVE_ONE_WAY_NODES:
                        if exact_left[0] <= 0:
                            break  # the budget is spent: the best leaf, if any
                        exact_left[0] -= 1
                        exact = _exact_mip(cost, var, x)
                        return step.value if exact is None else exact
                    solved = base_result.resolve_variant(cost, zero)
                    if solved is None:
                        continue
                    objective, xs = solved
                    if best and objective >= best[0] - 1e-9:
                        continue
                    pair = _two_way(xs, held)
                    if pair is None:
                        best[:] = [objective, float(xs[index[var]])]
                        if floor is not None and objective <= floor + 1e-9 * max(
                            1.0, abs(floor)
                        ):
                            break
                        continue
                    name, fwd, rev, _excess = pair
                    stack.append(((*zero, *rev), held | {name}))
                    stack.append(((*zero, *fwd), held | {name}))
                # None feasible: `build_plan` keeps the two-way plan too.
                return best[1] if best else step.value

            return value

        offer_curve_import: list[tuple[float, float]] | None
        offer_curve_import_ranging: list[tuple[float, float] | None] | None
        offer_curve_import, offer_curve_import_ranging = _offer_curve_ranging_walk(
            _offer_curve_base_result,
            grid_import[0],
            # start/ascending default to the floor, walking up -- import's
            # real breakpoints cluster near the floor (nimbus issue #705).
            retail=float(effective_import_price[0]),
            hours0=hours0,
            negated=False,
            cost_map=_import_costs,
            point_value=_point_value(grid_import[0], _import_costs),
        )
        # Export earns revenue -- p.set_cost(grid_export[t], -price*hours[t])
        # above (the same construction this walk must mirror exactly for
        # the at-retail consistency check to hold), so negated=True here
        # matches that same sign flip; _offer_curve_ranging_walk() folds
        # the negation into what it swaps and _offer_curve_price_interval()
        # undoes it again on the way back out.
        offer_curve_export: list[tuple[float, float]] | None
        offer_curve_export_ranging: list[tuple[float, float] | None] | None
        offer_curve_export, offer_curve_export_ranging = _offer_curve_ranging_walk(
            _offer_curve_base_result,
            grid_export[0],
            # nimbus issue #705: export's real breakpoints cluster near
            # the CAP, not the floor -- walk from _OFFER_CURVE_DOMAIN_MAX
            # downward instead of #678's original uniform floor-upward
            # start, confirmed against real live household data (see this
            # walk's own docstring for the full before/after evidence).
            start=_OFFER_CURVE_DOMAIN_MAX,
            ascending=False,
            retail=float(effective_export_price[0]),
            hours0=hours0,
            negated=True,
            cost_map=_export_costs,
            point_value=_point_value(grid_export[0], _export_costs),
        )
        offer_curve_sweep_seconds: float | None = time.monotonic() - _offer_curve_start
        _LOGGER.debug(
            "Nimbus network.py: offer curve sweep took %.4fs (%d import + %d export steps)",
            offer_curve_sweep_seconds,
            len(offer_curve_import),
            len(offer_curve_export),
        )
        return {
            "offer_curve_import": offer_curve_import,
            "offer_curve_export": offer_curve_export,
            "offer_curve_import_ranging": offer_curve_import_ranging,
            "offer_curve_export_ranging": offer_curve_export_ranging,
            "offer_curve_sweep_seconds": offer_curve_sweep_seconds,
        }

    # #2121 (Mark Purcell: "the dispatch decision has never needed to wait
    # on it"): "deferred" returns the plan without its curve and with
    # `offer_curve_deferred`, which `complete_offer_curve()` runs once the
    # plan is published. Nothing read below is reassigned after this point,
    # so the later run sweeps exactly what this one would.
    offer_curve: dict[str, Any] = dict.fromkeys(_OFFER_CURVE_FIELDS)
    offer_curve_deferred = None
    if compute_offer_curve == "deferred":
        offer_curve_deferred = _offer_curves
    elif compute_offer_curve:
        offer_curve = _offer_curves()

    solar_used_arr = _get(solar_used)
    grid_import_excess_arr = _get(grid_import_excess)
    # nimbus issue #788: the real dollar total of the excess-import
    # penalty MARKUP only (not the underlying energy's own real price,
    # which is already counted via grid_net -- see this field's own
    # docstring on Plan for the full reasoning). Same
    # `import_excess_penalty_rate` local the per-period loop above
    # actually used to cost grid_import_excess[t].
    grid_import_excess_penalty_cost = import_excess_penalty_rate * float(
        np.sum(grid_import_excess_arr * hours)
    )
    # Household, 20 Oct 2026: the export floor's penalty, apart from grid_net
    # (which prices export at the real effective price) -- see GridConfig.
    export_floor_penalty_cost = float(
        np.sum(export_floor_penalty * _get(grid_export) * hours)
    )
    solar_curtailment_cost = float(
        sum(
            float(curtailment_rates[t]) * p.value_of(result, var) * float(hours[t])
            for t, var in solar_curtailed_vars.items()
        )
    )
    battery_charge_earliness_cost = float(
        sum(
            np.sum(_get(charge_vars[name]) * costs)
            for name, costs in earliness_costs.items()
        )
    )
    battery_loss_tiebreak_cost = float(
        sum(
            np.sum(_get(charge_vars[name]) * rates[0] * hours)
            + np.sum(_get(discharge_vars[name]) * rates[1] * hours)
            for name, rates in loss_rates.items()
        )
    )
    # mypy issue #384: export_bonus is list[str] | None -- restructured
    # out of the return statement's own inline ternary (which doesn't
    # narrow) into an explicit if/else on a local, same fix pattern as
    # the earlier has_export_bonus blocks above.
    if has_export_bonus:
        assert export_bonus is not None
        export_bonus_arr = _get(export_bonus)
    else:
        export_bonus_arr = np.zeros(n)
    p2p_block_short_arr = np.zeros(n, dtype=np.float64)
    for t, short in block_short.items():
        p2p_block_short_arr[t] = max(0.0, p.value_of(result, short))
    solar_held_back = np.zeros(n, dtype=np.float64)
    for t, var in solar_curtailed_vars.items():
        solar_held_back[t] = max(0.0, p.value_of(result, var))
    by_name = {bp.name: bp for bp in plan_batteries}
    curtailment_reason, curtailment_battery = solar_curtailment_reasons(
        curtailed_kw=solar_held_back,
        export_kw=_get(grid_export),
        export_limit_kw=export_limit_arr,
        export_price=np.asarray(effective_export_price, dtype=np.float64),
        export_floor_price=grid.export_floor_price,
        batteries=[
            (
                by_name[b.name].charge_kw,
                by_name[b.name].soc_kwh,
                float(b.max_charge_kw),
                float(b.max_soc_kwh),
            )
            for b in batteries
            if b.available and b.max_charge_kw > 0.0 and b.name in by_name
        ],
    )
    return Plan(
        status="optimal",
        # nimbus issue #1179: carried on success as well as failure, so the
        # fallback's base rate among HEALTHY cycles is measurable. Without
        # that, "the failures took the fallback" is unfalsifiable -- if
        # every cycle takes it, it explains nothing.
        calibration_min_weight_fallback=result.calibration_min_weight_fallback,
        calibration_fallback_reason=result.calibration_fallback_reason,
        calibration_weight_used=result.calibration_weight_used,
        periods=periods,
        battery_charge_kw=battery_charge_kw_total,
        battery_discharge_kw=battery_discharge_kw_total,
        battery_soc_kwh=battery_soc_kwh_total,
        # Total real draw -- see this field's own docstring on Plan.
        # astype(float64): same numpy-stub dtype-widening note as
        # SheddableLoadPlan.served_kw above.
        grid_import_kw=(_get(grid_import) + grid_import_excess_arr).astype(np.float64),
        grid_export_kw=_get(grid_export),
        export_bonus_kw=export_bonus_arr,
        solar_used_kw=solar_used_arr,
        solar_curtailed_kw=(solar.forecast_kw - solar_used_arr).astype(np.float64),
        p2p_block_short_kw=p2p_block_short_arr,
        p2p_block_short_mode=np.zeros(n, dtype=np.bool_),
        sheddable_loads=plan_sheddable,
        adequacy_loads=plan_adequacy,
        thermal_loads=plan_thermal,
        total_cost=(
            None
            if result.objective is None
            # The price of a short block only makes the plan deliver what it
            # can. It is not money: left in, a block bigger than the inverter
            # carries showed as dollars "left at end" on the Solver tab.
            else float(result.objective)
            - block_short_penalty_rate * float(np.sum(p2p_block_short_arr * hours))
            - trip_penalty
        ),
        soc_penalty_cost=soc_penalty_cost,
        iterations=result.iterations,
        duals=result.duals,
        reduced_costs=result.reduced_costs,
        **shadow_prices.for_plan(
            p,
            result,
            hours,
            [b.name for b in batteries],
            charger_groups=list(_charger_groups),
            p2p_pinned=bool(
                n > 0
                and grid.fixed_export_kw is not None
                and not np.isnan(grid.fixed_export_kw[0])
                # #694: a price spike turns period 0's pin into a floor.
                and not spike_overrides_p2p_at_t0
            ),
        ),
        grid_import_excess_kw=grid_import_excess_arr,
        grid_import_excess_penalty_cost=grid_import_excess_penalty_cost,
        export_floor_penalty_cost=export_floor_penalty_cost,
        solar_curtailment_cost=solar_curtailment_cost,
        solar_curtailment_reason=curtailment_reason,
        solar_curtailment_battery=curtailment_battery,
        battery_loss_tiebreak_cost=battery_loss_tiebreak_cost,
        battery_charge_earliness_cost=battery_charge_earliness_cost,
        effective_solar_kw=np.asarray(effective_solar_kw, dtype=np.float64),
        effective_import_price=np.asarray(effective_import_price, dtype=np.float64),
        effective_export_price=np.asarray(effective_export_price, dtype=np.float64),
        batteries=plan_batteries,
        grid_signals=grid_signals,
        battery_signals=plan_battery_signals,
        load_signals=plan_load_signals,
        **offer_curve,
        offer_curve_deferred=offer_curve_deferred,
        departure_target_shortfall_kwh=departure_target_shortfall_kwh,
    )


def _build_plan_thermal_fallback(
    *,
    periods: PeriodGrid,
    grid: GridConfig,
    batteries: list[BatteryConfig],
    solar: SolarConfig,
    loads: list[LoadConfig] | None = None,
    sheddable_loads: list[SheddableLoadConfig] | None = None,
    adequacy_loads: list[AdequacyLoadConfig] | None = None,
    thermal_loads: list[ThermalLoadConfig] | None = None,
    shared_circuits: list[SharedCircuitConfig] | None = None,
    previous_plan: Plan | None = None,
    proximal_weight: float = DEFAULT_PROXIMAL_WEIGHT_KW,
    max_rate_kw: float | None = None,
    smoothness_weight: float = 0.0,
    risk_aversion: float = 0.0,
    import_price_risk_aversion: float = 0.0,
    export_price_risk_aversion: float = 0.0,
    soft_soc_penalty_per_kwh: float | None = None,
    compute_signals: bool = False,
    compute_offer_curve: bool | str = False,
    adequacy_earliness_budget_kw: float = DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW,
    adequacy_semi_continuous: bool = True,
    battery_charge_earliness_budget_kw: float = DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    solve_options: SolveOptions | None = None,
    direction_binaries: frozenset[str] = frozenset(),
    lp_solve_hook: LPSolveHook | None = None,
) -> Plan:
    """Build and solve one LP for the given horizon/inputs -- the real
    public entry point every caller should use (see `_build_plan_once()`'s
    own docstring for the full parameter reference; this wrapper's own
    signature is identical minus the private `thermal_hard_deadline` flag).

    nimbus issue #774/#477: the only behaviour this wrapper adds on top of
    `_build_plan_once()` is the thermal-load infeasibility-fallback retry.
    A first solve always enforces every thermal load's own hard temperature
    deadline (see `ThermalLoadConfig`'s own docstring). If -- and only if --
    that first solve comes back non-optimal AND `thermal_loads` is
    non-empty, this retries ONCE with every thermal load's own hard
    deadline relaxed to the same soft `shortfall_price` shape
    `AdequacyLoadConfig` already uses (`thermal_hard_deadline=False`),
    logs a WARNING naming which loads were relaxed, and returns that
    retried plan with `Plan.thermal_guarantee_relaxed` populated -- so a
    genuinely unreachable target now costs real money and shows up
    honestly in the output, exactly like #477's own fix for adequacy
    loads, instead of silently taking down the WHOLE multi-day plan over
    one thermal load's own miscalibration.

    Every existing caller (no `thermal_loads`, or a solve that's already
    optimal on the first try -- the overwhelming common case) is
    completely unaffected: this wrapper is then a transparent passthrough
    to `_build_plan_once()`, with `Plan.thermal_guarantee_relaxed` left at
    its own empty-list default.
    """
    plan = _build_plan_once(
        periods=periods,
        grid=grid,
        batteries=batteries,
        solar=solar,
        loads=loads,
        sheddable_loads=sheddable_loads,
        adequacy_loads=adequacy_loads,
        thermal_loads=thermal_loads,
        shared_circuits=shared_circuits,
        previous_plan=previous_plan,
        proximal_weight=proximal_weight,
        max_rate_kw=max_rate_kw,
        smoothness_weight=smoothness_weight,
        risk_aversion=risk_aversion,
        import_price_risk_aversion=import_price_risk_aversion,
        export_price_risk_aversion=export_price_risk_aversion,
        soft_soc_penalty_per_kwh=soft_soc_penalty_per_kwh,
        compute_signals=compute_signals,
        compute_offer_curve=compute_offer_curve,
        adequacy_earliness_budget_kw=adequacy_earliness_budget_kw,
        adequacy_semi_continuous=adequacy_semi_continuous,
        battery_charge_earliness_budget_kw=battery_charge_earliness_budget_kw,
        solve_options=solve_options,
        thermal_hard_deadline=True,
        direction_binaries=direction_binaries,
        lp_solve_hook=lp_solve_hook,
    )
    if plan.status == "optimal" or not thermal_loads:
        return plan
    # nimbus #1797: on the stochastic joint solve (an lp_solve_hook) a
    # solver error -- the joint time limit, mostly -- is not evidence the
    # thermal deadline is infeasible, and a second joint solve would spend the
    # same budget again. Return it; the caller falls back to the
    # deterministic plan.
    if lp_solve_hook is not None and plan.status != "infeasible":
        return plan

    relaxed_names = [tl.name for tl in thermal_loads]
    # The joint solve's own retries are its caller's to report (#1797).
    (_LOGGER.debug if lp_solve_hook is not None else _LOGGER.warning)(
        "Nimbus network.py: hard-constrained thermal LP came back %s with "
        "thermal_loads %s configured -- retrying once with each load's own "
        "hard temperature deadline relaxed to a soft shortfall price "
        "(nimbus issue #774/#477)",
        plan.status,
        relaxed_names,
    )
    fallback_plan = _build_plan_once(
        periods=periods,
        grid=grid,
        batteries=batteries,
        solar=solar,
        loads=loads,
        sheddable_loads=sheddable_loads,
        adequacy_loads=adequacy_loads,
        thermal_loads=thermal_loads,
        shared_circuits=shared_circuits,
        previous_plan=previous_plan,
        proximal_weight=proximal_weight,
        max_rate_kw=max_rate_kw,
        smoothness_weight=smoothness_weight,
        risk_aversion=risk_aversion,
        import_price_risk_aversion=import_price_risk_aversion,
        export_price_risk_aversion=export_price_risk_aversion,
        soft_soc_penalty_per_kwh=soft_soc_penalty_per_kwh,
        compute_signals=compute_signals,
        compute_offer_curve=compute_offer_curve,
        adequacy_earliness_budget_kw=adequacy_earliness_budget_kw,
        adequacy_semi_continuous=adequacy_semi_continuous,
        battery_charge_earliness_budget_kw=battery_charge_earliness_budget_kw,
        solve_options=solve_options,
        thermal_hard_deadline=False,
        direction_binaries=direction_binaries,
        lp_solve_hook=lp_solve_hook,
    )
    if fallback_plan.status != "optimal":
        # Genuinely infeasible for reasons unrelated to the thermal
        # guarantee (relaxing it removed one possible cause) -- return the
        # honest non-optimal result rather than pretending the retry
        # itself fixed anything.
        return fallback_plan
    return replace(fallback_plan, thermal_guarantee_relaxed=relaxed_names)


def _add_soft_reserve(p, b, soc_vars: list[str], n: int) -> None:
    """nimbus issue #1654: the battery's bottom `reserve_kwh` sells only above
    `reserve_release_price`.

    held[t] in [0, reserve_kwh] and held[t] <= soc[t]: energy counted as
    reserve. drawn[t] >= held[t-1] - held[t] (held[-1] = min(initial SoC,
    reserve)), costed at the release price per kWh. Refilling is free, so the
    LP never raises `held` only to pay to lower it again; it lowers `held`
    only when SoC would otherwise go below it, which is exactly selling into
    the reserve. Off (no variables at all) unless both settings are positive.

    With `reserve_period_indices` set, the reserve exists only in those
    periods: elsewhere held[t] is 0 and no drawn row is written, so leaving
    the window releases the held energy at no cost (it can then be sold at any
    price). None = every period, the original all-day reserve.

    Entering a window LATER in the horizon counts as held[t-1] = the full
    reserve, so every kWh the window opens without -- or loses inside it -- is
    drawn at the release price (household, 20 Oct 2026). Until then entry
    was free: nothing made `held` start at the SoC, so the LP started it at 0,
    drew nothing, and the reserve did nothing in any window that had not begun
    when the plan was solved. The reference household's 10:00 plan sold its
    battery from 17 % to 2 % at 03:00 at 27.5c against a 30c release price,
    and drained it to 2 % inside the next night's window as well; a plan solved
    inside the window held it. A window open at period 0 keeps held[-1] =
    min(initial SoC, reserve): a battery already below the reserve is not
    charged for energy it never had.
    """
    reserve = min(float(b.reserve_kwh), float(b.capacity_kwh))
    price = float(b.reserve_release_price)
    if reserve <= 0.0 or price <= 0.0:
        return
    window = b.reserve_period_indices
    active = [window is None or t in window for t in range(n)]
    if not any(active):
        return
    held = [
        p.add_variable(
            f"battery_reserve_held_{b.name}_{t}",
            lb=0.0,
            ub=reserve if active[t] else 0.0,
        )
        for t in range(n)
    ]
    drawn = [
        p.add_variable(f"battery_reserve_drawn_{b.name}_{t}", lb=0.0) for t in range(n)
    ]
    initial = min(max(float(b.initial_soc_kwh), 0.0), reserve)
    for t in range(n):
        # held[t] - soc[t] <= 0. Named so the reserve's own shadow price can
        # be published apart from the energy price (#1654, option C).
        p.add_ub_constraint(
            {held[t]: 1.0, soc_vars[t]: -1.0},
            0.0,
            name=f"battery_reserve_floor_{b.name}_{t}",
        )
        if not active[t]:
            continue  # outside the window: no reserve, nothing to draw
        # held[t-1] - held[t] - drawn[t] <= 0
        draw_name = f"battery_reserve_draw_{b.name}_{t}"
        if t == 0:
            p.add_ub_constraint(
                {held[0]: -1.0, drawn[0]: -1.0}, -initial, name=draw_name
            )
        elif not active[t - 1]:
            # A window opening later: it starts from the full reserve.
            p.add_ub_constraint(
                {held[t]: -1.0, drawn[t]: -1.0}, -reserve, name=draw_name
            )
        else:
            p.add_ub_constraint(
                {held[t - 1]: 1.0, held[t]: -1.0, drawn[t]: -1.0}, 0.0, name=draw_name
            )
        p.set_cost(drawn[t], price)


def _add_reserve_hourly_cost(p, b, soc_vars: list[str], hours: Any) -> None:
    """What each kWh under the reserve costs for each hour it stays there
    (Mark Purcell, 27 Dec 2026).

    The release price above is paid once per kWh, so a battery that sold into
    its reserve for a spike had no reason to hurry back, and one that starts
    under the reserve had none to refill. short[t] >= reserve - soc[t], costed
    at `reserve_hourly_cost` times the period's hours: a short dip is cheap, a
    long one isn't. It counts the battery's real level in every period of the
    reserve's window, also under `min_soc_kwh`, which stays the hard limit.
    Off (no variables at all) unless the reserve and the cost are positive."""
    reserve = min(float(b.reserve_kwh), float(b.max_soc_kwh))
    rate = float(b.reserve_hourly_cost)
    if reserve <= 0.0 or rate <= 0.0:
        return
    window = b.reserve_period_indices
    for t, soc in enumerate(soc_vars):
        if window is not None and t not in window:
            continue
        short = p.add_variable(
            f"battery_reserve_short_{b.name}_{t}", lb=0.0, ub=reserve
        )
        p.add_ub_constraint({soc: -1.0, short: -1.0}, -reserve)
        p.set_cost(short, rate * float(hours[t]))


def _add_overnight_need(p, b, soc_vars: list[str], n: int) -> None:
    """nimbus issue #2651: selling below the overnight need costs a premium.

    below[t] >= need_target_kwh[t] - soc[t] is how far the battery sits under
    the need curve at the end of period t, and deeper[t] >= below[t] -
    below[t-1] is how much further under it went in that period, costed at
    `need_premium` per kWh. So a kWh sold below the curve pays the premium
    once, on top of what buying it back costs; a battery that stays the same
    distance under a falling curve (it is covering the house) pays nothing,
    and neither does one climbing back.

    A period with no target (0) has below[t] fixed at 0 and no rows, so each
    night is priced on its own. A night that starts later in the horizon is
    measured at its first period from the curve itself, so the plan arrives
    at nightfall holding the need. A night already running at period 0 is
    measured from where the battery is now: its present deficit,
    max(0, target[0] - initial SoC), is a fact this solve cannot change, so
    only a deficit that grows from there pays. Without that, every solve
    landing mid-night priced the whole gap afresh and bought from the grid
    into it (Mark Purcell, #2667). Nothing is carried between solves.

    `below` cannot be overstated to dodge the cost: it starts at 0 and every
    rise is paid for. Off (no variables at all) unless the premium and at
    least one target are positive.
    """
    targets = b.need_target_kwh
    premium = float(b.need_premium)
    if targets is None or premium <= 0.0:
        return
    target = [
        min(max(float(targets[t]), 0.0), float(b.capacity_kwh))
        if t < len(targets)
        else 0.0
        for t in range(n)
    ]
    if not any(v > 0.0 for v in target):
        return
    previous: str | None = None
    for t in range(n):
        if target[t] <= 0.0:
            previous = None
            continue
        below = p.add_variable(f"battery_need_below_{b.name}_{t}", lb=0.0, ub=target[t])
        deeper = p.add_variable(f"battery_need_deeper_{b.name}_{t}", lb=0.0)
        # target[t] - soc[t] - below[t] <= 0
        p.add_ub_constraint(
            {soc_vars[t]: -1.0, below: -1.0},
            -target[t],
            name=f"battery_need_floor_{b.name}_{t}",
        )
        # below[t] - below[t-1] - deeper[t] <= 0; at period 0 below[t-1] is the
        # deficit the battery already has
        terms = {below: 1.0, deeper: -1.0}
        baseline = 0.0
        if previous is not None:
            terms[previous] = -1.0
        elif t == 0:
            baseline = max(target[0] - float(b.initial_soc_kwh), 0.0)
        p.add_ub_constraint(terms, baseline, name=f"battery_need_draw_{b.name}_{t}")
        p.set_cost(deeper, premium)
        previous = below


# Household, 14 Oct 2026: $/kWh for each kWh the battery is short of its
# "charge by" target. Above any ordinary buy price or P2P bonus (tens of
# cents), so the plan charges in time rather than waiting for a slot it
# forecasts a cent or two cheaper; below a real price spike (the market cap
# is ~$17/kWh), so a spike can still be sold into. Not scaled by hours: it
# prices the state, like the soft SoC bounds (#338).
CHARGE_BY_SHORTFALL_PENALTY_PER_KWH = 2.0


# A departure target within this many kWh of the most the battery can reach
# keeps the hard floor. Float slack only: the reach sum below and HiGHS's own
# row activity are computed independently, and a target sitting exactly on the
# reachable maximum is still feasible to the solver's 1e-7 tolerance.
_DEPARTURE_REACH_TOLERANCE_KWH = 1e-6

# (battery, departure) pairs already warned about as unreachable, so the
# WARNING is logged once per departure and not on every solve (the #601
# discipline extra_batteries.py's SoC warning uses).
_DEPARTURE_UNREACHABLE_WARNED: set[tuple[str, str]] = set()


def _departure_reachable_soc_kwh(
    p: LPProblem,
    b: BatteryConfig,
    charge_vars: list[str],
    hours: NDArray[np.float64],
    deadline_idx: int,
    batteries: list[BatteryConfig],
) -> float:
    """The most energy battery `b` can hold at the END of period
    `deadline_idx`: its initial SoC plus every period's charge ceiling at full
    power, never discharging, capped at capacity.

    Each period's ceiling is the charge variable's own registered upper bound,
    so away/gated periods (ub 0), the P2P fixed-export gate and the spike pin
    are all already in it. A shared-charger group's ceiling (the minimum any
    member declares, as the group row uses) is applied too. Discharge is taken
    as zero, its lower bound for every participant.

    An upper bound, never an underestimate: constraints this leaves out (a
    group's members charging at once, a power curve, a site limit) can only
    lower the true reach. So a target above this figure is certainly
    unreachable, and a target at or below it keeps the hard row exactly as
    before."""
    shared_cap: float | None = None
    if b.shared_charger_group is not None:
        declared = [
            m.shared_charger_max_kw
            for m in batteries
            if m.shared_charger_group == b.shared_charger_group
            and m.shared_charger_max_kw is not None
        ]
        if declared:
            shared_cap = float(min(declared))
    soc = float(b.initial_soc_kwh)
    for t in range(deadline_idx + 1):
        ceiling = float(p.upper_bound(charge_vars[t]))
        if shared_cap is not None and t not in (
            b.off_shared_charger_period_indices or ()
        ):
            ceiling = min(ceiling, shared_cap)
        soc = min(
            soc + b.charge_efficiency * float(hours[t]) * max(ceiling, 0.0),
            float(b.capacity_kwh),
        )
        # #2914: a trip already under way, or one before this deadline.
        # It stops at the minimum (`_trip_energy_not_there`).
        soc = max(soc - _trip_energy_kwh(b, t), min(soc, float(b.min_soc_kwh)))
    return soc


def _trip_energy_kwh(b: BatteryConfig, t: int) -> float:
    """What a trip drives out of battery `b` in period `t`, kWh (#2914)."""
    driven = b.trip_energy_kwh_by_period
    return driven[t] if driven is not None and t < len(driven) else 0.0


def _trip_energy_not_there(
    p: LPProblem,
    b: BatteryConfig,
    discharge_vars: list[str],
    soc_vars: list[str],
    hard_target: tuple[int, float] | None,
) -> tuple[dict[int, str], dict[str, float]]:
    """Period -> variable: the part of a trip's energy the battery does not
    hold above its minimum (#2914); and each variable's cost in soft-SoC
    penalties. A car that leaves at 20 % on a 300 km trip charges on the way,
    so its planned level stops at the minimum, or stays where it is if already
    under it. Without this the level would have to go under 0 and the whole
    plan, home battery and all, would be infeasible.

    Leaving a kWh out costs more than it could save later, so none is left out
    to help a later trip, and the car drives on what it has first. The kWh it
    spares can help every later charge target, but it is driven only once, so
    it replaces one later gap and not one in each later trip period. Being
    under the minimum in a trip's period costs more again, so what is needed
    is left out.

    Only where it can be needed. `held` is what the battery is certain to hold:
    its level now, not below its minimum once it can discharge, and at least
    its first departure target where that is a hard row. A trip that leaves
    `held` at or above the minimum gets no variable, so the usual plan carries
    none."""
    gaps: dict[int, str] = {}
    weights: dict[str, float] = {}
    if not b.trip_energy_kwh_by_period:
        return gaps, weights
    n = len(soc_vars)
    minimum = float(b.min_soc_kwh)
    short: list[int] = []
    held = float(b.initial_soc_kwh)
    for t in range(n):
        if float(p.upper_bound(discharge_vars[t])) > 0.0:
            held = min(held, minimum)
        driven = _trip_energy_kwh(b, t)
        if driven > 0.0 and driven > held - minimum + 1e-9:
            short.append(t)
        held = max(held - driven, min(held, minimum))
        if hard_target is not None and t == hard_target[0]:
            held = max(held, hard_target[1])
    step = len(b.later_departure_targets or ()) + 2.0
    for later, t in enumerate(reversed(short), start=1):
        gaps[t] = p.add_variable(
            f"battery_trip_not_there_{b.name}_{t}", lb=0.0, ub=_trip_energy_kwh(b, t)
        )
        weights[gaps[t]] = step * later
        under = p.add_variable(f"battery_trip_under_{b.name}_{t}", lb=0.0)
        weights[under] = step * later + 1.0
        p.add_ub_constraint(
            {soc_vars[t]: -1.0, under: -1.0},
            -minimum,
            name=f"battery_trip_minimum_{b.name}_{t}",
        )
    return gaps, weights


def _warn_departure_target_unreachable(
    name: str,
    target_kwh: float,
    reachable_kwh: float,
    deadline_idx: int,
    deadline_start: datetime | None,
) -> None:
    """WARNING once per (battery, departure) -- the deadline period's own
    start time identifies the departure, so the many solves of one cycle
    (live, oracle, stochastic scenarios) and every later cycle before that
    departure log at DEBUG, and the next morning's departure warns afresh."""
    key = (name, deadline_start.isoformat() if deadline_start else str(deadline_idx))
    log = _LOGGER.debug
    if key not in _DEPARTURE_UNREACHABLE_WARNED:
        _DEPARTURE_UNREACHABLE_WARNED.add(key)
        log = _LOGGER.warning
    log(
        "Nimbus: battery '%s' cannot reach its departure target of %.2f kWh "
        "by period %d -- at most %.2f kWh even charging at full power in "
        "every period it can charge. Planning the most it can reach rather "
        "than failing the whole plan; the shortfall is published as "
        "departure_target_shortfall_kwh.",
        name,
        target_kwh,
        deadline_idx,
        reachable_kwh,
    )


def _add_charge_by(p, b, soc_vars: list[str], n: int) -> None:
    """Household, 14 Oct 2026: soc[t] + short[t] >= charge_by_kwh at each
    deadline period t (soc[t] is the SoC at the END of period t), with
    short[t] >= 0 costed at CHARGE_BY_SHORTFALL_PENALTY_PER_KWH. The target is
    capped at the battery's max SoC. Off (no variables) unless both the target
    and at least one deadline period are set."""
    target = min(float(b.charge_by_kwh), float(b.max_soc_kwh))
    window = b.charge_by_period_indices
    if target <= 0.0 or not window:
        return
    for t in sorted(i for i in window if 0 <= i < n):
        short = p.add_variable(f"battery_charge_by_short_{b.name}_{t}", lb=0.0)
        # -soc[t] - short[t] <= -target
        p.add_ub_constraint({soc_vars[t]: -1.0, short: -1.0}, -target)
        p.set_cost(short, CHARGE_BY_SHORTFALL_PENALTY_PER_KWH)


def _build_plan_exclusive(
    *,
    periods: PeriodGrid,
    grid: GridConfig,
    batteries: list[BatteryConfig],
    solar: SolarConfig,
    loads: list[LoadConfig] | None = None,
    sheddable_loads: list[SheddableLoadConfig] | None = None,
    adequacy_loads: list[AdequacyLoadConfig] | None = None,
    thermal_loads: list[ThermalLoadConfig] | None = None,
    shared_circuits: list[SharedCircuitConfig] | None = None,
    previous_plan: Plan | None = None,
    proximal_weight: float = DEFAULT_PROXIMAL_WEIGHT_KW,
    max_rate_kw: float | None = None,
    smoothness_weight: float = 0.0,
    risk_aversion: float = 0.0,
    import_price_risk_aversion: float = 0.0,
    export_price_risk_aversion: float = 0.0,
    soft_soc_penalty_per_kwh: float | None = None,
    compute_signals: bool = False,
    compute_offer_curve: bool | str = False,
    adequacy_earliness_budget_kw: float = DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW,
    adequacy_semi_continuous: bool = True,
    battery_charge_earliness_budget_kw: float = DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    solve_options: SolveOptions | None = None,
    lp_solve_hook: LPSolveHook | None = None,
) -> Plan:
    """Solve the plan with one-way grid and battery flows.

    nimbus issue #238 / #1535: a single grid connection carries current one
    way, and a battery has one current direction. The LP's linear caps bound
    opposing flows but do not forbid them, so a profitable spread (export
    price above import price) could still plan import with export, or charge
    with discharge, in the same period.

    This solves exactly as before. Only when that plan has an opposing pair
    -- ordinary grid import with export (#390's penalised emergency import is
    not counted), or one battery charging and discharging -- does it
    re-solve with a direction binary on exactly those periods and
    participants; if that still leaves a period two-way, or most of the plan
    was two-way, once more with a binary on every period. It returns that
    plan with `direction_exclusivity_enforced` set, and records the outcome
    in `direction_exclusivity` / `direction_two_way_pairs` on every path
    (nimbus issue #1751), so a re-solve that is declined, or one that still
    leaves pairs two-way, is visible on the plan and not only in the log.
    A plan that
    is already one-way is returned unchanged, byte for byte: the binaries
    change which of several equally good answers a MIP solver settles on,
    so they are not applied where they are not needed. See
    `_build_plan_thermal_fallback()` for the thermal-deadline retry this
    wraps.

    `lp_solve_hook` (nimbus issue #1797) replaces each underlying solve with
    the caller's own -- the two-stage stochastic dispatch
    (`solver/stochastic_dispatch.py`) uses it to solve the joint scenario
    problem. None, the default and every other caller, is the ordinary solve.
    """
    kwargs: dict[str, Any] = {
        "periods": periods,
        "grid": grid,
        "batteries": batteries,
        "solar": solar,
        "loads": loads,
        "sheddable_loads": sheddable_loads,
        "adequacy_loads": adequacy_loads,
        "thermal_loads": thermal_loads,
        "shared_circuits": shared_circuits,
        "previous_plan": previous_plan,
        "proximal_weight": proximal_weight,
        "max_rate_kw": max_rate_kw,
        "smoothness_weight": smoothness_weight,
        "risk_aversion": risk_aversion,
        "import_price_risk_aversion": import_price_risk_aversion,
        "export_price_risk_aversion": export_price_risk_aversion,
        "soft_soc_penalty_per_kwh": soft_soc_penalty_per_kwh,
        "compute_signals": compute_signals,
        "compute_offer_curve": compute_offer_curve,
        "adequacy_earliness_budget_kw": adequacy_earliness_budget_kw,
        "adequacy_semi_continuous": adequacy_semi_continuous,
        "battery_charge_earliness_budget_kw": battery_charge_earliness_budget_kw,
        "solve_options": solve_options,
        "lp_solve_hook": lp_solve_hook,
    }
    plan = _build_plan_thermal_fallback(**kwargs)
    if plan.status != "optimal":
        return plan
    opposing = _opposing_flow_binaries(plan, batteries)
    if not opposing:
        return replace(plan, direction_exclusivity="not_needed")
    n_periods = len(plan.grid_export_kw)
    # Targeted first: binaries only where the plan was two-way. If that
    # leaves any period two-way (fixing one period can move the spread into
    # its neighbour), or most of the plan was two-way to begin with, one
    # solve with a binary on every period that can carry both directions,
    # which always comes back one-way. Measured on a 206-period plan:
    # export above import in ~30% of periods (home + EV) is clean after one
    # targeted round in 0.8 s; export above import throughout needs the
    # full round (8 s one battery, 26 s home + EV), which targeted rounds
    # alone did not finish.
    rounds: list[frozenset[str] | None] = (
        [None] if len(opposing) > n_periods // 3 else [opposing, None]
    )
    # The joint solve's own re-solves are its caller's to report (#1797).
    _warn = _LOGGER.debug if lp_solve_hook is not None else _LOGGER.warning
    for binaries in rounds:
        _LOGGER.log(
            logging.DEBUG if lp_solve_hook is not None else logging.INFO,
            "Nimbus network.py: %d direction pair(s) two-way -- re-solving "
            "with direction exclusivity on %s (nimbus issue #238)",
            len(opposing),
            "those periods" if binaries is not None else "every period",
        )
        strict = _build_plan_thermal_fallback(
            **kwargs,
            direction_binaries=binaries if binaries is not None else _ALL_DIRECTIONS,
        )
        if strict.status != "optimal":
            _warn(
                "Nimbus network.py: direction-exclusive re-solve came back %s; "
                "keeping the previous plan, %d direction pair(s) still "
                "two-way (nimbus issues #238, #1751)",
                strict.status,
                len(opposing),
            )
            return replace(
                plan,
                direction_exclusivity="declined",
                direction_two_way_pairs=len(opposing),
            )
        plan = replace(strict, direction_exclusivity_enforced=True)
        opposing = _opposing_flow_binaries(plan, batteries)
        if not opposing:
            return replace(plan, direction_exclusivity="enforced")
    _warn(
        "Nimbus network.py: %d direction pair(s) still two-way after every "
        "direction-exclusive re-solve (nimbus issue #1751)",
        len(opposing),
    )
    return replace(
        plan,
        direction_exclusivity="still_two_way",
        direction_two_way_pairs=len(opposing),
    )


#: A block counts as short when the first solve leaves more than this much
#: of it undelivered. Below it is solver tolerance, not a shortfall.
P2P_SHORT_BLOCK_MIN_KWH: float = 0.05


def _committed_runs(fixed: NDArray[np.float64]) -> list[tuple[int, int]]:
    """Each P2P block as `[start, end)` period indices: a run of consecutive
    periods with a positive committed rate."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for t, rate in enumerate(fixed):
        inside = bool(np.isfinite(rate) and rate > 0.0)
        if inside and start is None:
            start = t
        elif not inside and start is not None:
            runs.append((start, t))
            start = None
    if start is not None:
        runs.append((start, len(fixed)))
    return runs


def _block_under_way_is_short(periods: PeriodGrid, previous_plan: Plan | None) -> bool:
    """Whether the previous plan was already delivering the block that
    period 0 is in as a short block. Once short, a block stays short to its
    end: the hour that passes (or a rate that drops) shrinks what is still
    asked, and the first solve would then run the battery down to deliver
    the rest after all."""
    if previous_plan is None or not len(previous_plan.p2p_block_short_mode):
        return False
    old = _align_previous_periods(periods, previous_plan).get(0)
    flags = previous_plan.p2p_block_short_mode
    return old is not None and old < len(flags) and bool(flags[old])


def _minimum_applies_once_back(plan: Plan, kwargs: dict[str, Any]) -> Plan:
    """A battery that starts under its minimum has a day to get back to it. Once
    the plan is back, the minimum applies again: without this it filled up by
    noon and planned to sell itself down under the minimum in the evening, energy
    the next solve would not let it use (Mark Purcell, 27 Dec 2026).

    Whether the plan is back is known only once it is solved, so a plan that
    goes under again is solved a second time, with the minimum from the period
    it was first reached. `kwargs` carries that on to the solves after this one.
    A second solve that isn't optimal returns the first plan."""
    if plan.status != "optimal":
        return plan
    ends = np.cumsum(np.asarray(kwargs["periods"].hours, dtype=np.float64))
    by_name = {b.name: b for b in plan.batteries}
    batteries, again = [], False
    for b in kwargs["batteries"]:
        if b.initial_soc_kwh < b.min_soc_kwh and b.name in by_name:
            soc = np.asarray(by_name[b.name].soc_kwh, dtype=np.float64)
            back = np.flatnonzero(soc >= b.min_soc_kwh - 1e-6)
            if back.size and soc[back[0] :].min() < b.min_soc_kwh - 1e-6:
                first = int(back[0])
                b = replace(b, recovery_hours=float(ends[first - 1]) if first else 0.0)
                again = True
        batteries.append(b)
    if not again:
        return plan
    second = _build_plan_exclusive(**{**kwargs, "batteries": batteries})
    if second.status != "optimal":
        return plan
    kwargs["batteries"] = batteries
    return second


def _deliver_short_blocks_first(plan: Plan, kwargs: dict[str, Any]) -> Plan:
    """A P2P block the battery cannot deliver in full is delivered from its
    start, at its real cost, and the plan says how far short it is.

    The first solve prices every short kWh above anything else in the plan
    (#1761), the same in every period. That delivers a block the battery
    can fund exactly, which is kept. For one it cannot fund it had three
    effects (a tester, 5 Dec 2026, whose rate is rewritten every 5 minutes:
    4.8 kW became 11.5 kW, read as 11.5 kW to the block's end):

    - the shortfall went to the cheapest periods, so the export stopped and
      started through the block (11.5, 0, 9.4, 11.5, 11.5, 0 ...);
    - the house's use was bought from the grid for the rest of the horizon,
      dearer than the block sold for, to push every battery kWh into it;
    - the battery ended at its minimum, through the soft reserve.

    For each block the first solve leaves short (or that was already being
    delivered this way, `_block_under_way_is_short`), two more solves:

    1. **What it is worth delivering.** The block's periods are solved with
       export free between 0 and the rate and no shortfall price
       (`GridConfig.fixed_export_optional`): a short kWh loses its sale and
       nothing else, so the reserve and the house's own use hold.
    2. **Delivered first.** That energy is laid out from the block's start
       at the full rate until it is used up, then nothing, and pinned. The
       present rate is the one that is known; what is asked later may
       change, and a block that stops once is not one that stops and starts.

    Never applies to a scored band (`fixed_export_max_kw`, #956) or to a
    grid already carrying `fixed_export_optional`. Any solve here that does
    not come back optimal returns the first plan unchanged.
    """
    grid: GridConfig = kwargs["grid"]
    if (
        plan.status != "optimal"
        or grid.fixed_export_kw is None
        or grid.fixed_export_max_kw is not None
        or grid.fixed_export_optional is not None
    ):
        return plan
    periods: PeriodGrid = kwargs["periods"]
    n = len(plan.grid_export_kw)
    hours = np.asarray(periods.hours, dtype=np.float64)[:n]
    fixed = np.asarray(grid.fixed_export_kw, dtype=np.float64)[:n]
    under_way = _block_under_way_is_short(periods, kwargs["previous_plan"])
    # The most that can leave the site in each period: the batteries at full
    # power and the solar, less the house.
    carry = np.full(n, sum(float(bt.max_discharge_kw) for bt in kwargs["batteries"]))
    carry += np.asarray(kwargs["solar"].forecast_kw, dtype=np.float64)[:n]
    for load in kwargs["loads"] or []:
        carry -= np.asarray(load.forecast_kw, dtype=np.float64)[:n]
    carry = np.maximum(carry, 0.0)
    floor_kwh = sum(float(bt.min_soc_kwh) for bt in kwargs["batteries"])

    def lacks_energy(a: int, b: int) -> bool:
        """Short because the battery runs out, which is what this pass is for. A
        block the inverter can't carry over the house is short too, with energy
        to spare: that one is delivered as far as it goes, never weighed
        against its sale price and dropped (26 Dec 2026)."""
        beyond = np.maximum(fixed[a:b] - carry[a:b], 0.0)
        short = np.maximum(plan.p2p_block_short_kw[a:b] - beyond, 0.0)
        short_kwh = float(np.sum(short * hours[a:b]))
        left_kwh = float(plan.battery_soc_kwh[b - 1]) - floor_kwh
        return short_kwh > P2P_SHORT_BLOCK_MIN_KWH and left_kwh < short_kwh

    short_runs = [
        (a, b)
        for a, b in _committed_runs(fixed)
        # A period-0 price-spike override (#694) exports above the pin: that
        # block is the override's this solve.
        if not (a == 0 and plan.grid_export_kw[0] > fixed[0] + 1e-6)
        and ((a == 0 and under_way) or lacks_energy(a, b))
    ]
    if not short_runs:
        return plan
    optional = np.zeros(len(grid.export_price), dtype=np.bool_)
    for a, b in short_runs:
        optional[a:b] = True
    # dict[str, Any] spelled out: mypy 2.5 infers the literal's value type as
    # a union and rejects the ** unpacking against each parameter.
    worth_kwargs: dict[str, Any] = {
        **kwargs,
        "grid": replace(grid, fixed_export_optional=optional),
        # What it is worth, not what the last plan did: the pull toward
        # the previous plan costs more per kW than five minutes of sale
        # earns, and would hand back the last plan's delivery.
        "previous_plan": None,
        "compute_signals": False,
        "compute_offer_curve": False,
    }
    worth = _build_plan_exclusive(**worth_kwargs)
    if worth.status != "optimal":
        return plan
    front = np.asarray(grid.fixed_export_kw, dtype=np.float64).copy()
    for a, b in short_runs:
        left = float(np.sum(worth.grid_export_kw[a:b] * hours[a:b]))
        for t in range(a, b):
            # Laid out faster than it can leave, the rest was lost instead of
            # following in the next period.
            rate = min(
                float(fixed[t]), float(carry[t]), max(left, 0.0) / float(hours[t])
            )
            front[t] = rate if rate > 1e-6 else 0.0
            left -= front[t] * float(hours[t])
    final = _build_plan_exclusive(
        **{**kwargs, "grid": replace(grid, fixed_export_kw=front)}
    )
    if final.status != "optimal":
        return plan
    short = np.zeros(n, dtype=np.float64)
    mode = np.zeros(n, dtype=np.bool_)
    for a, b in short_runs:
        short[a:b] = np.maximum(fixed[a:b] - final.grid_export_kw[a:b], 0.0)
        mode[a:b] = True
    _LOGGER.info(
        "Nimbus network.py: %d P2P block(s) the battery cannot deliver in "
        "full -- delivered from the start, %.2f kWh short in all",
        len(short_runs),
        float(np.sum(short * hours)),
    )
    return replace(final, p2p_block_short_kw=short, p2p_block_short_mode=mode)


def build_plan(
    *,
    periods: PeriodGrid,
    grid: GridConfig,
    batteries: list[BatteryConfig],
    solar: SolarConfig,
    loads: list[LoadConfig] | None = None,
    sheddable_loads: list[SheddableLoadConfig] | None = None,
    adequacy_loads: list[AdequacyLoadConfig] | None = None,
    thermal_loads: list[ThermalLoadConfig] | None = None,
    shared_circuits: list[SharedCircuitConfig] | None = None,
    previous_plan: Plan | None = None,
    proximal_weight: float = DEFAULT_PROXIMAL_WEIGHT_KW,
    max_rate_kw: float | None = None,
    smoothness_weight: float = 0.0,
    risk_aversion: float = 0.0,
    import_price_risk_aversion: float = 0.0,
    export_price_risk_aversion: float = 0.0,
    soft_soc_penalty_per_kwh: float | None = None,
    compute_signals: bool = False,
    compute_offer_curve: bool | str = False,
    adequacy_earliness_budget_kw: float = DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW,
    adequacy_semi_continuous: bool = True,
    battery_charge_earliness_budget_kw: float = DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    solve_options: SolveOptions | None = None,
    lp_solve_hook: LPSolveHook | None = None,
) -> Plan:
    """Build and solve the plan -- the public entry point every caller uses.

    `_build_plan_exclusive()` (one-way grid and battery flows, the thermal
    retry) does the solve; this adds the one thing that needs its answer
    first: a P2P block the battery cannot deliver in full
    (`_deliver_short_blocks_first`). Same arguments, same Plan.
    """
    kwargs: dict[str, Any] = {
        "periods": periods,
        "grid": grid,
        "batteries": batteries,
        "solar": solar,
        "loads": loads,
        "sheddable_loads": sheddable_loads,
        "adequacy_loads": adequacy_loads,
        "thermal_loads": thermal_loads,
        "shared_circuits": shared_circuits,
        "previous_plan": previous_plan,
        "proximal_weight": proximal_weight,
        "max_rate_kw": max_rate_kw,
        "smoothness_weight": smoothness_weight,
        "risk_aversion": risk_aversion,
        "import_price_risk_aversion": import_price_risk_aversion,
        "export_price_risk_aversion": export_price_risk_aversion,
        "soft_soc_penalty_per_kwh": soft_soc_penalty_per_kwh,
        "compute_signals": compute_signals,
        "compute_offer_curve": compute_offer_curve,
        "adequacy_earliness_budget_kw": adequacy_earliness_budget_kw,
        "adequacy_semi_continuous": adequacy_semi_continuous,
        "battery_charge_earliness_budget_kw": battery_charge_earliness_budget_kw,
        "solve_options": solve_options,
        "lp_solve_hook": lp_solve_hook,
    }
    plan = _minimum_applies_once_back(_build_plan_exclusive(**kwargs), kwargs)
    return _deliver_short_blocks_first(plan, kwargs)


class _AllDirections(frozenset):
    """Contains every direction-binary name (nimbus issue #238)."""

    def __contains__(self, item: object) -> bool:
        return True


_ALL_DIRECTIONS: frozenset[str] = _AllDirections()
_OPPOSING_TOLERANCE_KW = 1e-6


def _opposing_flow_binaries(
    plan: Plan, batteries: Sequence[BatteryConfig] = ()
) -> frozenset[str]:
    """The direction-binary names for every period where ordinary grid import
    AND export, one battery's charge AND discharge, or a shared charger's
    members' charge AND discharge (#2031), are both above a solver tolerance.
    #390's penalised emergency import is not ordinary import and is not
    counted."""
    names: set[str] = set()
    excess = plan.grid_import_excess_kw
    ordinary = plan.grid_import_kw - excess if excess.size else plan.grid_import_kw
    for t in np.flatnonzero(
        np.minimum(ordinary, plan.grid_export_kw) > _OPPOSING_TOLERANCE_KW
    ):
        names.add(f"grid_dir_{t}")
    for b in plan.batteries:
        for t in np.flatnonzero(
            np.minimum(b.charge_kw, b.discharge_kw) > _OPPOSING_TOLERANCE_KW
        ):
            names.add(f"battery_dir_{b.name}_{t}")
    by_name = {b.name: b for b in plan.batteries}
    for group, members in _shared_charger_groups(batteries).items():
        plans = [by_name[m.name] for m in members if m.name in by_name]
        if len(plans) < 2:
            continue
        charge = np.sum([bp.charge_kw for bp in plans], axis=0)
        discharge = np.sum([bp.discharge_kw for bp in plans], axis=0)
        for t in np.flatnonzero(np.minimum(charge, discharge) > _OPPOSING_TOLERANCE_KW):
            names.add(f"charger_dir_{group}_{t}")
    return frozenset(names)
