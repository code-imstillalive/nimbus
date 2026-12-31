"""Element configuration types for the Nimbus Solver's LP network.

Deliberately narrower than HAEO's own arbitrary-graph element model (see
this project's own architecture sketch, "01a Sheddable loads" and
"05 Deliberately out of scope for v1") -- this models this ONE household's
real topology: one grid connection, one aggregate battery (this
household's 2 real inverters/4 towers are NOT modeled separately in v1,
matching the sketch's own stated simplification), one solar input, and
N loads (a subset of which may be SheddableLoad instead of plain Load).

Every element here is a pure dataclass -- no LP variables, no solver
references. network.py is the only place that turns these configs into
actual LPProblem variables/constraints. This separation exists so a
config can be constructed, validated, and inspected (e.g. in a test)
without ever touching the solver -- the same "config vs. execution"
split this project's own coordinator.py/ml/model.py split already
proved out for the Forecaster.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from numpy.typing import NDArray

# Structural floor on charge/discharge cost (§3 of the architecture
# sketch: "Refusing the wash-trade bug structurally"). HAEO's own
# real, documented degeneracy: a 100%-efficient, zero-friction battery
# makes simultaneous charge and discharge cost-neutral, so a linear
# solver will genuinely find and exploit that loop. HAEO's own fix was a
# manually-tuned, reactive cost spread -- real, but re-breakable by
# anyone who sets either cost back to zero later. This floor makes that
# configuration impossible to express at all, not just inadvisable.
MIN_CHARGE_DISCHARGE_COST_SPREAD: float = 0.01  # $/kWh

# Same reasoning, same mechanism, applied to grid import/export -- a
# genuinely free simultaneous import+export is the identical degeneracy
# one hop over. Real meters can't do this in practice, but the LP has no
# way to know that without either an economic cost separation (this) or
# a binary mutual-exclusion constraint (deliberately not used -- see the
# sketch's own §7 "Two concrete improvements" discussion of why MILP is
# a real tradeoff, not an obvious win, for a network that re-solves this
# often).
MIN_GRID_COST_SPREAD: float = 0.001  # $/kWh


class DegenerateConfigError(ValueError):
    """Raised when a config would reintroduce the wash-trade degeneracy --
    deliberately a distinct exception type from a plain ValueError, so a
    caller (or a test) can specifically assert "this exact class of
    mistake is structurally impossible" rather than just "some ValueError
    was raised for some reason."
    """


@dataclass(frozen=True)
class PeriodGrid:
    """The time axis every element's per-period arrays are indexed against.
    `hours` gives each period's own duration in hours (variable-width
    periods are supported -- e.g. a coarser Daily Plan horizon vs. a
    fine-grained Rolling Refinement window, per the architecture sketch's
    own §2 layering), matching HAEO's own real Network class convention
    (`periods` in hours, confirmed directly from its source).

    `start`: real wall-clock time of this grid's own first period, or
    `None` if this grid has no real calendar anchor at all (e.g. a plain
    synthetic/relative-time test). This is what lets `build_plan()`
    genuinely align a NEW solve's periods against a PREVIOUS solve's
    periods by real elapsed time -- required for cross-solve continuity
    (plan stability / rate limiting, see network.py's own docstring) to
    mean anything at all. A rolling re-solve's new grid does NOT start at
    the same wall-clock instant as the previous solve's grid (time has
    genuinely moved on between solves) -- matching by array INDEX alone
    would silently compare the wrong periods to each other the moment the
    two grids' start times diverge, which is every single re-solve after
    the first. `start=None` is a deliberate, honest "no alignment
    possible" state, not an error -- every existing caller (every test
    predating this field) constructs a PeriodGrid with no calendar
    context at all, and continues to work unchanged; cross-solve
    continuity mechanisms simply have nothing to align against and are
    skipped, exactly as if no previous_plan had been passed at all.
    """

    hours: NDArray[np.float64]
    start: datetime | None = None

    @property
    def n_periods(self) -> int:
        return len(self.hours)

    @property
    def period_starts(self) -> list[datetime] | None:
        """Real wall-clock start time of every period, or None if this
        grid has no calendar anchor (`start is None`). Computed by
        cumulative addition of each period's own duration -- NOT assumed
        uniform, since `hours` explicitly supports variable-width periods.

        nimbus issue #368: accumulated in UTC, not by naive wall-clock
        `+timedelta` on `self.start` directly. Adding a `timedelta` to a
        ZoneInfo-aware datetime only ever touches the naive field values
        and reattaches the same tzinfo -- it does NOT re-resolve the UTC
        offset for the result, so across a real DST transition this
        either skips a real hour of elapsed time (spring-forward) or
        produces duplicate/out-of-order instants for the repeated hour
        (fall-back). Both silently corrupt every downstream consumer
        keyed off period_starts -- network.py's own per-calendar-day P2P
        bonus cap groups by `period_starts[t].date()`, and
        quality_report.py's hourly buckets key off the same real
        instants. Accumulating in UTC first and converting back to
        `self.start`'s own local tzinfo only for the returned values
        keeps every existing caller's contract (a list of local,
        ZoneInfo-aware datetimes) unchanged while making the underlying
        instants correct. No-op for a UTC or DST-free zone (Brisbane,
        this project's own reference household, never observes DST) --
        confirmed live against Australia/Sydney for both transition
        directions.
        """
        if self.start is None:
            return None
        tzinfo = self.start.tzinfo
        starts: list[datetime] = []
        t_utc = self.start.astimezone(UTC)
        for h in self.hours:
            starts.append(t_utc.astimezone(tzinfo))
            t_utc = t_utc + timedelta(hours=float(h))
        return starts

    def __post_init__(self) -> None:
        if self.n_periods == 0:
            msg = "PeriodGrid must have at least one period"
            raise ValueError(msg)
        if np.any(self.hours <= 0):
            msg = "Every period duration must be strictly positive"
            raise ValueError(msg)


@dataclass(frozen=True)
class GridConfig:
    """The single grid connection point.

    import_price/export_price: $/kWh per period, already the final
    blended price (§5 of the architecture sketch -- Amber/LocalVolts/P2P
    blending happens BEFORE this config is built, this class only ever
    sees the final number).
    """

    import_price: NDArray[np.float64]
    export_price: NDArray[np.float64]
    # nimbus issue #493 (Signals 4/7 of #489): array-or-scalar, same
    # convention charge_cost/discharge_cost already use -- a DNSP's own
    # dynamic operating envelope (CSIP-AUS/DOE, SA Power Networks/Energex
    # flexible exports) changes through the day and needs a real per-
    # period bound, not one flat number for the whole horizon. A plain
    # float (every existing caller, every test predating this) is
    # completely unchanged -- network.py resolves either shape to a real
    # per-period array once, at the top of build_plan(), so nothing
    # downstream needs to know which shape a given caller passed.
    import_limit_kw: float | Sequence[float] | NDArray[np.float64]
    export_limit_kw: float | Sequence[float] | NDArray[np.float64]
    # min_export_kwh (2026-08-17, direct response to real regret/EPR
    # analysis needing it -- see network.py's own docstring, "MINIMUM
    # TOTAL EXPORT COMMITMENT"): a real household running a P2P-style
    # export program (a FIXED, pre-committed volume, matched against
    # historical pattern rather than reactive per-interval pricing --
    # NOT a plain price-taking market) needs a way to force a
    # counterfactual dispatch (a perfect-foresight oracle, in
    # particular) to ALSO physically deliver that same real committed
    # volume, not just collect the credit for it. None (default) is a
    # complete no-op -- every existing caller, every test predating this
    # field, is byte-identical to before it existed.
    min_export_kwh: float | None = None
    # export_bonus_price / export_bonus_volume_kwh (2026-08-17, direct
    # response to a real, confirmed household finding: real P2P revenue
    # is NOT correctly modeled as a flat per-kWh price discount, e.g.
    # `match_fraction * p2p_rate + (1-match_fraction) * spot_rate`
    # applied UNIFORMLY to every exported kWh -- that dilutes the price
    # every single kWh appears to earn, which systematically undervalues
    # continuing to discharge late in a real P2P window (the household's
    # own direct, live report: "if the solver was good it would have
    # kept selling rather than landing prematurely"). The real mechanism
    # is closer to a FIXED ABSOLUTE nightly volume (documented
    # extensively in the reference household's own notes --
    # LocalVolts matches against the household's known historical
    # pattern, not a per-kWh lottery): roughly the first N kWh of real
    # export each night get close to the REAL, undiluted achieved rate;
    # anything beyond that reverts to the much lower real spot rate.
    #
    # export_bonus_price[t]: the real INCREMENTAL premium (P2P rate minus
    # base/spot export_price[t]) available at period t, if any -- 0
    # outside a real P2P-style window. export_bonus_volume_kwh: the real
    # kWh eligible for that premium, PER REAL CALENDAR DAY (see
    # network.py's own docstring for a real bug this exact distinction
    # fixed -- a single WHOLE-HORIZON cap lets a multi-day solve greedily
    # front-load its entire bonus allocation into the very first night it
    # sees, then behave as if permanently exhausted for every later
    # night, which is NOT how real nightly-resetting P2P settlement
    # works). Both None (the default) is a complete no-op -- every
    # existing caller, every test predating this pair, is byte-identical
    # to before they existed.
    #
    # Mechanically (see network.py's own docstring for the LP detail):
    # grid_export[t] itself is completely unchanged (still the single,
    # real total export variable used everywhere -- balance equation,
    # wash-trade guards, stability mechanisms, reporting). A SEPARATE
    # export_bonus[t] variable, bounded by grid_export[t] (can't claim
    # bonus volume exceeding that period's real total export) and by one
    # cumulative constraint PER REAL CALENDAR DAY (sum(export_bonus[t]*
    # hours[t]) <= export_bonus_volume_kwh, for that day's own periods),
    # earns an EXTRA revenue credit of export_bonus_price[t] on top of
    # whatever grid_export[t] already earns at the base export_price[t]
    # rate. Since claiming bonus volume is strictly free money whenever
    # export_bonus_price[t] > 0, a revenue-maximizing LP always claims as
    # much of EACH day's own capped bonus allocation as it can, choosing
    # WHICH real periods WITHIN that day to claim it in based on real
    # economics (not a crude, arbitrary per-period split) -- exactly
    # reproducing "the first ~N kWh of real export EACH NIGHT get close
    # to the true achieved rate, everything beyond that reverts to
    # base/spot, resetting fresh the next real day."
    export_bonus_price: NDArray[np.float64] | None = None
    export_bonus_volume_kwh: float | None = None
    # fixed_export_kw (2026-08-20, direct household finding, live chart
    # evidence: the Solver's own proposed dispatch was swinging between
    # near-40kW and near-zero chasing whichever 5-min period showed the
    # highest real per-interval P2P rate, while the REAL, live automation
    # -- and the real household's own explanation of how P2P actually
    # works -- holds one flat, pre-committed rate for the WHOLE window.
    # export_bonus_price/export_bonus_volume_kwh above (still real,
    # unchanged) correctly capture WHAT gets a bonus credit and HOW MUCH
    # total volume is eligible -- but say nothing about the real
    # constraint this finding is about: P2P is not a plain price-taking
    # market where each period can be independently re-decided based on
    # that period's own momentary rate. It's closer to a matching
    # arrangement where the CONSISTENCY of delivery is itself part of
    # what earns the rate at all -- chasing the momentary best price
    # doesn't execute a smarter version of the deal, per this project's
    # own direct household explanation, it breaks the deal.
    #
    # A real, per-period array, NaN (via np.nan) meaning "no fixed value
    # this period, decide normally" -- non-NaN entries FORCE grid_export
    # [t] to exactly that value (both lb and ub of the LP variable
    # itself, at construction time in network.py -- not an extra
    # constraint, no larger LP). solar_used[t]/discharge[t]/charge[t]
    # etc. are all still genuinely free variables even in a fixed-export
    # period -- the LP still correctly reasons about WHERE that forced
    # export is funded from (battery vs. direct solar) and, critically,
    # about SoC continuity leading INTO the fixed period (e.g. daytime
    # charging needs to be planned so there's enough charge to sustain
    # it) -- only the export RATE itself stops being a free decision.
    #
    # None (the default) is a complete no-op -- every existing caller,
    # every test predating this field, is byte-identical to before it
    # existed. Deliberately household-agnostic at this layer: nothing
    # here assumes a specific number, a specific window, or that a P2P
    # scheme even exists -- the caller decides all of that (see
    # nimbus_solver_forecast_writer.py's own real, portably-gated use of
    # this field for exactly how one real household's own live
    # configuration maps onto it).
    fixed_export_kw: NDArray[np.float64] | None = None

    # fixed_export_max_kw (nimbus issue #956, 2026-09-16) -- turns the
    # exact pin above into a per-period BAND: `fixed_export_kw` becomes
    # the floor and this the ceiling, for any period where BOTH are
    # non-NaN. None (the default), or NaN in a given period, leaves that
    # period's pin exactly as it has always been (lb == ub), so every
    # caller and test predating this field is byte-identical.
    #
    # Why a band exists at all: the retrospective scorer
    # (solver/quality_report.py) re-solves a day that has already
    # happened, and a real day does not deliver its commitment to the
    # watt. A household committed to 12.0 kW delivered 12.39-12.77 kW,
    # which put the achieved trajectory OUTSIDE the oracle's feasible set
    # and let achieved price out cheaper than perfect foresight -- EPR
    # 103.66%, regret -$0.7307. The band is exactly as wide as that day's
    # own over-delivery, which keeps the 2026-08-20 finding this pin
    # exists for fully intact: the oracle still cannot chase a fictional
    # market up to export_limit_kw, only as far as the day itself
    # demonstrably went. It widens UPWARD only -- an under-delivered
    # commitment keeps its full regret, see the scorer's own
    # _widen_export_pin_to_achieved() for why that asymmetry is
    # deliberate.
    #
    # The LIVE forward-planning path never sets this -- a commitment
    # about the future has no achieved deviation to widen by, and
    # consistency of delivery is part of what earns the rate.
    fixed_export_max_kw: NDArray[np.float64] | None = None

    # fixed_export_optional (a tester's short block, 5 Dec 2026) -- True
    # where a committed period may fall short at no extra cost: export
    # there is free between 0 and the committed rate and the house may
    # import, instead of the exact pin whose shortfall is priced above
    # everything else (network.py, #1761). Set only by build_plan()'s own
    # short-block pass, to learn what a block the battery cannot fund is
    # worth delivering; None (every caller's input) changes nothing.
    fixed_export_optional: NDArray[np.bool_] | None = None

    # Price-risk hedging (2026-08-21, direct household finding: "the
    # forecasts are always wrong but they tend to be more expensive in
    # the afternoons, so waiting is not a good idea"). Mechanism 3
    # (risk_aversion, see network.py's own docstring) already hedges
    # solar/load forecast error -- this extends the SAME concept to
    # PRICE forecast error, which nothing previously covered at all
    # (import_price/export_price were always treated as trusted point
    # forecasts). Deliberately SEPARATE risk_aversion values from
    # solar/load's own (network.py's import_price_risk_aversion/
    # export_price_risk_aversion parameters -- themselves split from an
    # original single price_risk_aversion scalar, per direct Mark
    # Purcell feedback that a shared dial forces charge/discharge
    # hedging to move together even though they're economically opposite
    # decisions) -- "more flexibility the better" was the explicit
    # household ask, and trusting a load/solar forecast vs. trusting the
    # import side vs. the export side of a price forecast are three
    # genuinely independent judgment calls, not one dial.
    #
    # import_price_upper: a real, pessimistic CEILING estimate for
    # import price per period -- when import_price_risk_aversion > 0,
    # the LP's effective import cost gets nudged UP toward this ceiling
    # (proportional to both the risk_aversion value and the gap between
    # the point forecast and this ceiling), biasing AWAY from delaying a
    # charge on the assumption a currently-cheap-looking forecast stays
    # cheap. export_price_lower is the mirror image for discharge/export
    # decisions (direct household ask: "i would do the same for
    # discharge if possible") -- nudges the effective export price DOWN
    # toward a pessimistic floor, so the LP doesn't over-trust an
    # optimistic-looking future export price either.
    #
    # None (the default, either field independently) is a complete
    # no-op -- every existing caller, every test predating this field,
    # is byte-identical to before it existed. Deliberately household-
    # agnostic here too: nothing assumes where these bounds come from --
    # nimbus_solver_forecast_writer.py builds them from real historical
    # price data for this one household's own real account; a different
    # install could compute them differently or simply never set them.
    import_price_upper: NDArray[np.float64] | None = None
    export_price_lower: NDArray[np.float64] | None = None
    # Household, 20 Oct 2026 ("it should not be authoritarian overrides...
    # but should stop it from selling cheap"): below this export price
    # ($/kWh), an exported kWh is worth next to nothing to the plan
    # (`EXPORT_FLOOR_RESIDUAL_VALUE`), so energy that could go into the
    # battery is stored rather than sold. Not a hard rule: a full battery
    # still exports (curtailing would earn nothing at all), and at or above
    # the floor the plan decides on price as before. The difference is
    # costed as its own penalty (Plan.export_floor_penalty_cost), so
    # grid_net stays the real cash flow. 0.0 (the default) = off,
    # byte-identical to before.
    export_floor_price: float = 0.0
    # nimbus #2228: $/kWh on battery energy exported, i.e. on export above
    # the solar used in the same period (`grid_export - solar_used`, floored
    # at 0). Covering the house is not charged, unlike the battery's
    # discharge_cost, which prices every discharged kWh. 0.0 = off,
    # byte-identical to before.
    battery_sell_margin: float = 0.0
    # The Site Import Limit (0 = off). The live control never lets the battery
    # charge past this limit less the house, and leaves solar out, because a
    # cloud can take most of it within a minute (site_limit.allowance_kw). The
    # plan keeps the home battery's grid charge to the same figure, so the plan,
    # its cost and the charge that really happens agree. Spare solar into the
    # battery is not held back.
    site_import_limit_kw: float = 0.0

    def __post_init__(self) -> None:
        # nimbus issue #493: both may now be a per-period array -- check
        # every element rather than assuming a scalar comparison works.
        if np.any(np.asarray(self.import_limit_kw) < 0) or np.any(
            np.asarray(self.export_limit_kw) < 0
        ):
            msg = "Grid import/export limits must be >= 0"
            raise ValueError(msg)
        if not self.export_floor_price >= 0:
            msg = "export_floor_price must be >= 0 (0 = off)"
            raise ValueError(msg)
        if not self.site_import_limit_kw >= 0:
            msg = "site_import_limit_kw must be >= 0 (0 = off)"
            raise ValueError(msg)
        if not self.battery_sell_margin >= 0:
            msg = "battery_sell_margin must be >= 0 (0 = off)"
            raise ValueError(msg)
        if not np.isscalar(self.import_limit_kw) and len(
            np.asarray(self.import_limit_kw)
        ) != len(self.import_price):
            msg = "import_limit_kw, when given as an array, must have the same length as import_price"
            raise ValueError(msg)
        if not np.isscalar(self.export_limit_kw) and len(
            np.asarray(self.export_limit_kw)
        ) != len(self.export_price):
            msg = "export_limit_kw, when given as an array, must have the same length as export_price"
            raise ValueError(msg)
        if self.min_export_kwh is not None and self.min_export_kwh < 0:
            msg = "min_export_kwh must be >= 0 when given"
            raise ValueError(msg)
        if (self.export_bonus_price is None) != (self.export_bonus_volume_kwh is None):
            msg = "export_bonus_price and export_bonus_volume_kwh must be given together, or not at all"
            raise ValueError(msg)
        if (
            self.export_bonus_volume_kwh is not None
            and self.export_bonus_volume_kwh < 0
        ):
            msg = "export_bonus_volume_kwh must be >= 0 when given"
            raise ValueError(msg)
        if self.export_bonus_price is not None and len(self.export_bonus_price) != len(
            self.export_price
        ):
            msg = "export_bonus_price must have the same length as export_price"
            raise ValueError(msg)
        if self.fixed_export_kw is not None:
            if len(self.fixed_export_kw) != len(self.export_price):
                msg = "fixed_export_kw must have the same length as export_price"
                raise ValueError(msg)
            finite_mask = ~np.isnan(self.fixed_export_kw)
            finite = self.fixed_export_kw[finite_mask]
            # nimbus issue #493: export_limit_kw may now be per-period --
            # broadcast to compare each fixed_export_kw entry against
            # THAT SAME period's own real limit, not one shared scalar.
            export_limit_arr = np.broadcast_to(
                np.asarray(self.export_limit_kw, dtype=np.float64),
                (len(self.export_price),),
            )
            if finite.size and (
                finite.min() < 0 or np.any(finite > export_limit_arr[finite_mask])
            ):
                msg = "fixed_export_kw's non-NaN entries must be within [0, export_limit_kw]"
                raise ValueError(msg)
        if self.fixed_export_max_kw is not None:
            if self.fixed_export_kw is None:
                msg = "fixed_export_max_kw requires fixed_export_kw to be given too"
                raise ValueError(msg)
            if len(self.fixed_export_max_kw) != len(self.export_price):
                msg = "fixed_export_max_kw must have the same length as export_price"
                raise ValueError(msg)
            # Only periods that are genuinely pinned AND genuinely
            # widened need checking -- a NaN on either side means that
            # period is not a band at all.
            band = ~np.isnan(self.fixed_export_max_kw) & ~np.isnan(self.fixed_export_kw)
            ceiling = self.fixed_export_max_kw[band]
            export_limit_band = np.broadcast_to(
                np.asarray(self.export_limit_kw, dtype=np.float64),
                (len(self.export_price),),
            )[band]
            if ceiling.size and (
                np.any(ceiling < self.fixed_export_kw[band])
                or np.any(ceiling > export_limit_band)
            ):
                msg = "fixed_export_max_kw's banded entries must be within [fixed_export_kw, export_limit_kw]"
                raise ValueError(msg)
        if self.fixed_export_optional is not None:
            if self.fixed_export_kw is None:
                msg = "fixed_export_optional requires fixed_export_kw to be given too"
                raise ValueError(msg)
            if len(self.fixed_export_optional) != len(self.export_price):
                msg = "fixed_export_optional must have the same length as export_price"
                raise ValueError(msg)
        if self.import_price_upper is not None and len(self.import_price_upper) != len(
            self.import_price
        ):
            msg = "import_price_upper must have the same length as import_price"
            raise ValueError(msg)
        if self.export_price_lower is not None and len(self.export_price_lower) != len(
            self.export_price
        ):
            msg = "export_price_lower must have the same length as export_price"
            raise ValueError(msg)
        # REMOVED (2026-08-16): the price-spread config-time REJECT that
        # used to live here (import_price - export_price >= MIN_GRID_COST_
        # SPREAD everywhere, else raise DegenerateConfigError). Found to
        # be both too blunt AND not actually the right layer to fix this
        # at, via a real household's own live data: a genuine P2P sell
        # price legitimately, routinely exceeds import price during the
        # real 5pm-midnight window (that's the entire economic point of
        # selling P2P) -- this guard rejected that outright, and even a
        # per-period CLAMP workaround (tried first) neutered the real
        # price signal down near import-price levels, which is exactly
        # why an early build of this solver proposed almost no discharge
        # into a real household's own P2P window despite being fed the
        # real $0.50/kWh signal.
        #
        # The genuine risk this guard existed to prevent (the LP finding
        # a free-money "import cheap, instantly resell high, same
        # period" loop) is now closed STRUCTURALLY in network.py instead,
        # via two real physical constraints, not a price-based reject:
        #   1. grid_export[t] <= solar_used[t] + discharge[t] -- export
        #      can only be funded by real solar surplus or genuine
        #      battery discharge, NEVER directly by a same-period grid
        #      import (a real physical fact: a household meter reports
        #      one NET flow per interval, never simultaneous gross
        #      import+export).
        #   2. discharge[t] is bounded by the SoC that genuinely existed
        #      BEFORE period t (not inflated by that same period's own
        #      charge[t]) -- closes the second pathway (charge cheap,
        #      instantly discharge+export the same energy, same period),
        #      which constraint 1 alone does not block.
        # Together these make ANY same-period import-to-export round
        # trip physically infeasible, regardless of price, while leaving
        # genuine ACROSS-TIME arbitrage (charge cheap overnight in one
        # period, discharge to sell high in a LATER period) completely
        # untouched -- exactly the real, legitimate behaviour this
        # config exists to let the LP discover.
        #
        # MIN_GRID_COST_SPREAD (module-level constant, kept for the
        # battery's own analogous MIN_CHARGE_DISCHARGE_COST_SPREAD
        # reasoning) is no longer referenced here -- see network.py's
        # own docstring, "SAME-PERIOD WASH-TRADE PREVENTION", for the
        # full replacement mechanism and why it's structurally sufficient
        # on its own without also needing a price-based reject.


@dataclass(frozen=True)
class BatteryConfig:
    """The single aggregate battery (v1 simplification -- see module
    docstring). Charge/discharge modeled as two separate nonnegative
    variables in network.py, never one signed free variable, specifically
    so each can carry its own independently-enforced cost floor.

    **Mark Purcell's audit item #8, "topology" -- investigated 2026-08-18,
    concluded a NON-issue for this class, not a limitation to fix.** First
    pass wrongly assumed the LP itself needed to see individual physical
    batteries/inverters (2 real ones on the reference household's installation,
    SH25T=25kW AC + SH15T=15kW AC, each with its own towers and its own
    independently-diverging real SoC) and started scoping a BatteryConfig
    LIST plus a joint-dispatch LP mechanism to model them. **Corrected
    directly by the household's own owner, who runs real inverter/BMS
    hardware for a living**: that internal battery-to-inverter routing,
    load-sharing, and SoC-balancing across however many physical packs a
    real installation has is the OWNER'S OWN inverter/EMS firmware's job
    (Sungrow's, or any other brand's) -- not something an external
    dispatch optimizer should ever try to see inside or re-derive. What
    Nimbus genuinely needs to know is only the SYSTEM's aggregate
    envelope, exactly the fields this class already has:
      - `capacity_kwh` / `min_soc_kwh` / `max_soc_kwh` -- total usable
        capacity, whatever the real internal pack count/wiring is.
      - `max_charge_kw` / `max_discharge_kw` -- the SYSTEM's real
        grid-facing power ceiling (i.e. whatever the inverter's own AC
        rating actually permits end-to-end, not a raw battery-cell/DC
        figure) -- see the inline field comments below.
      - `charge_efficiency` / `discharge_efficiency` -- the real BLENDED
        round-trip figure covering the full path (battery chemistry loss
        AND inverter AC<->DC conversion loss combined), not the battery
        cell's own efficiency in isolation.

    **This means the single-aggregate model was already the correct
    general design** -- it doesn't need to grow a list or a joint-
    dispatch mechanism at all. The one genuinely real, still-open piece
    is a CONFIG-FLOW/UX concern, not an LP-architecture one: whenever
    Nimbus's own onboarding UI is built, it should walk each owner
    through deriving these few aggregate numbers from whatever they
    already know about their own hardware (total capacity, the
    inverter's AC-side charge/discharge rating, its AC<->DC conversion
    efficiency, the battery's own round-trip efficiency) rather than
    asking for -- or the LP ever needing -- per-pack/per-inverter detail.
    "Owner fills in a handful of system-level numbers, and off we go" is
    the real, general, hardware-agnostic answer for any future household,
    not something narrower that only fits this one installation's own
    2-inverter layout.

    **nimbus issue #467 stage 1 (2026-09-08, Mark Purcell's own spec,
    household re-scoped to "just multi-battery build_plan() support"):
    network.py's own build_plan() now DOES accept a `batteries: list[
    BatteryConfig]` -- this does NOT reopen or contradict the #8 finding
    above.** That finding is about physical packs sharing ONE inverter's
    own internal routing/load-sharing/SoC-balancing -- still correctly
    modeled as ONE aggregate BatteryConfig, still the EMS/BMS firmware's
    own job, not this LP's. A `batteries` list entry is for a genuinely
    SEPARATE, independently-metered participant instead -- a second real
    inverter, or (the concrete #467/#532 case) a Sigen DC EV charger
    acting as its own storage channel with its own SoC the household's
    own combined_battery_power sensor was already, wrongly, being summed
    into a single-battery model for (see #532). `name` (below) is what
    keys each participant across LP variables/constraints/cross-solve
    stability and in the output Plan.batteries list -- required (no
    default) so every list entry is genuinely identifiable, matching the
    same convention LoadConfig/SheddableLoadConfig/AdequacyLoadConfig
    already use.

    salvage_value / headroom_value (2026-08-16, direct response to real
    feedback -- Mark Purcell, on three of his own four reported failure
    scenarios: "Failure to price the forward option value of stored
    energy AND of storage headroom. Terminal-value problem in the
    optimisation layer... Given the horizon is already four days, the
    forward value function is the live issue."):

    `salvage_value` alone (the only terminal-value term that existed
    before this field) prices ENERGY remaining at the final period --
    it gives the LP a reason not to drain the battery for no reason, but
    gives it ZERO reason to prefer ending with UNUSED CAPACITY, i.e. it
    has no concept of the real option value in being positioned to
    absorb a future cheap/negative price that lies just past whatever
    horizon this particular solve can see. `headroom_value` is the
    symmetric term for that: $/kWh credited for `max_soc_kwh -
    soc[final]` (unused capacity) at the final period, exactly mirroring
    salvage_value's own treatment of remaining energy. Having BOTH
    terms, not just one, is what lets a solve express "end somewhere in
    the genuine middle, with real optionality in both directions" rather
    than being structurally pulled toward one extreme (fully charged, or
    fully able to charge) by construction -- real options-theory
    reasoning, not a heuristic tiebreaker.

    Both default such that omitting `headroom_value` (0.0) is byte-
    identical to every scenario built before this field existed --
    salvage_value alone, same as always.

    **Real, honest limitation, found via real household data, not
    assumed**: this term is LINEAR in soc[final], so the LP always
    drives the terminal state to a hard CORNER (max_soc or min_soc) once
    one credit exceeds the other -- confirmed live: on a real 6h window,
    headroom_value=0.05 (< salvage_value=0.10) gave final_soc=100%,
    headroom_value=0.15 (> salvage_value=0.10) flipped ALL THE WAY to
    final_soc=5%, with no smooth transition in between. This mechanism
    is real and useful (it does let a caller bias the terminal state
    toward energy-preference or headroom-preference, predictably), but
    it is NOT a genuine continuous option-value tradeoff -- a real
    concave/nonlinear terminal value function (or a piecewise-linear
    approximation with multiple breakpoints) would be needed for that,
    and is a real, larger, not-yet-built follow-up, not something this
    simple linear credit already solves.
    """

    # nimbus issue #467: identifies this participant across the
    # `batteries` list -- keys its own LP variable families
    # (battery_charge_{name}_{t} etc.), its own entry in
    # Plan.batteries, and its own cross-solve continuity (matched by
    # name against the PREVIOUS solve's Plan.batteries, not position).
    # Required, no default -- same convention as LoadConfig/
    # SheddableLoadConfig/AdequacyLoadConfig's own `name` field.
    name: str
    capacity_kwh: float
    initial_soc_kwh: float
    min_soc_kwh: float
    max_soc_kwh: float
    max_charge_kw: float  # SYSTEM-level, grid/AC-facing ceiling -- whatever the real inverter's own AC rating permits end-to-end, not a raw battery-cell/DC figure (see class docstring, "topology" note)
    max_discharge_kw: float  # SYSTEM-level, grid/AC-facing ceiling -- same as above
    charge_efficiency: float  # 0 < eff <= 1, energy INTO storage per kWh drawn -- should be the BLENDED round-trip figure (battery chemistry loss + inverter AC<->DC conversion loss combined), not the cell's own efficiency alone
    discharge_efficiency: float  # 0 < eff <= 1, energy delivered per kWh drawn from storage -- same blended-figure note as above
    # $/kWh, structural floor enforced below. Either a scalar (applied
    # identically to every period, the original behaviour) OR a real
    # per-period array (2026-08-16, direct real finding: this household's
    # OWN deployed automations vary discharge_cost by time of day --
    # 0.01 5pm-7am, 0.09 7am-5pm, confirmed live from automations.yaml --
    # a caller feeding a single flat scalar for a multi-day horizon was
    # using whatever value happened to be live AT SOLVE TIME for the
    # entire horizon, including hours where the real system uses a very
    # different value. Confirmed live this was the actual root cause of
    # a real household reporting the LP going idle overnight instead of
    # discharging to serve load -- at the WRONG flat 0.09 (the daytime
    # value), discharging looked far less obviously favourable than it
    # really is at the REAL overnight 0.01.
    charge_cost: float | NDArray[np.float64]
    discharge_cost: float | NDArray[np.float64]
    salvage_value: float  # $/kWh credited for ENERGY remaining at the final period
    headroom_value: float = 0.0  # $/kWh credited for unused CAPACITY (max_soc - soc[final]) at the final period -- see docstring above
    # Real piecewise-linear concave terminal value (2026-08-18, the
    # "not-yet-built follow-up" this class's own docstring names above
    # -- Mark Purcell's audit item #7). A list of (width_kwh, rate_per_
    # kwh) segments describing the SoC range ABOVE min_soc_kwh, each
    # with its own credit rate -- e.g. [(10.0, 0.60), (60.0, 0.30),
    # (20.0, 0.10)] values the first 10kWh of reserve above the floor at
    # $0.60/kWh, the next 60kWh at $0.30/kWh, the final 20kWh (nearest
    # max_soc) at only $0.10/kWh -- a genuine diminishing-marginal-value
    # curve, replacing the existing flat salvage_value/headroom_value
    # mechanism's single rate across the WHOLE range (see this class's
    # own docstring above for the real, confirmed "hard corner" problem
    # that single flat rate causes).
    #
    # None (the default) is fully backward compatible -- falls through
    # to the exact existing salvage_value/headroom_value flat-rate
    # behaviour, byte-identical to every scenario built before this
    # field existed. When provided, REPLACES (not adds to) salvage_
    # value/headroom_value entirely for that solve -- the two mechanisms
    # model the same real thing (terminal-state value) at different
    # levels of fidelity, using both together would double-count.
    #
    # Segment widths must sum to exactly (max_soc_kwh - min_soc_kwh) --
    # the full above-floor range, nothing left unpriced and nothing
    # double-priced. Rates must be non-increasing (segment i's rate >=
    # segment i+1's rate) -- this is what makes the LP construction
    # (network.py's own segment-fill variables, one per breakpoint,
    # summing to soc[final] - min_soc_kwh) actually behave concavely: an
    # LP minimizing cost (maximizing credit) will always fill the
    # highest-rate segment first for any given amount of energy to
    # allocate, purely from its own optimization pressure, no explicit
    # ordering constraint needed -- but ONLY if rates are genuinely
    # non-increasing; an increasing sequence would let the LP exploit it
    # by skipping straight to a later segment, which is not what a
    # concave value function means and would be a real modeling bug.
    terminal_value_breakpoints: list[tuple[float, float]] | None = None

    # Apply the SAME terminal_value_breakpoints curve at ADDITIONAL
    # period indices, not just the horizon's own final period (2026-08-22,
    # real household finding: a multi-day horizon's LP had no incentive
    # to hold ANY charge back across an intermediate day boundary, since
    # terminal value only ever protected the true final period -- it
    # would happily keep discharging past a real, committed delivery
    # window's own close every single night except the horizon's last,
    # because nothing told it "tomorrow has its own opportunity too".
    # Confirmed live: export price stayed completely flat across the
    # boundary in question, so the extra discharge wasn't chasing a real
    # price signal -- it was genuinely just "nothing says stop".
    #
    # None (the default) is fully backward compatible -- falls through to
    # applying the curve ONLY at period n-1, byte-identical to every
    # scenario built before this field existed. When provided, REPLACES
    # the implicit [n-1] default with exactly this list -- include n-1
    # explicitly if the true horizon-end value should still apply
    # alongside the intermediate checkpoints (the normal case: every day
    # boundary AND the final period all get the same real "value of
    # having charge available" credit).
    #
    # Deliberately reuses ONE curve at every index rather than a
    # per-index curve -- the real question this answers ("what's a kWh
    # of reserve worth going into the next delivery opportunity") has the
    # same answer at every day boundary for a household with one
    # recurring nightly window; a genuinely different rate per checkpoint
    # would be a different, more complex feature, not needed to fix the
    # actual problem found.
    terminal_value_period_indices: list[int] | None = None

    # The most kWh above the floor the curve may credit at a checkpoint
    # ({period index: kWh}; a checkpoint not listed, and the horizon's last
    # period, are not capped). With P2P blocks (5 Dec 2026, a reviewer's
    # note on #2748): the checkpoint where a block opens credits only what
    # that evening needs, so a small spike a few cents above the evening
    # can sell what the block would never use. None (the default) caps
    # nothing, byte-identical to before this field existed.
    terminal_value_period_caps_kwh: dict[int, float] | None = None

    # SoC-dependent max power curves (2026-08-21, direct household ask --
    # two real physical phenomena, precisely named: real lithium charge
    # current genuinely tapers as SoC approaches full (the CC->CV curve
    # -- a battery physically cannot accept the same current near the
    # top as it can mid-range), and most BMS units lose accurate SoC
    # resolution below roughly 15% -- not just a wear concern, a real
    # measurement-caution one, since the LP's own state estimate is
    # least trustworthy exactly where a precise decision matters most.
    #
    # None (the default, both fields) is fully backward compatible --
    # max_charge_kw/max_discharge_kw stay flat scalars, byte-identical
    # to every scenario built before these fields existed.
    #
    # When provided: a list of (soc_kwh, max_power_kw) POINTS (not
    # width/rate segments like terminal_value_breakpoints -- this
    # describes an actual curve, sorted by ascending soc_kwh), covering
    # the full real range: the first point's soc_kwh must equal
    # min_soc_kwh, the last must equal max_soc_kwh, no gaps.
    #
    # Unlike terminal_value_breakpoints (which prices SEGMENTS and needs
    # one new LP VARIABLE per segment), this is enforced purely via
    # extra CONSTRAINT ROWS on the already-existing charge[t]/
    # discharge[t] variables -- see network.py's own construction. No
    # new variables at all; real LP growth is exactly (number of
    # segments) extra rows per period, nothing more.
    #
    # The implied slope between each consecutive pair of points MUST be
    # non-increasing (segment i's slope >= segment i+1's slope) -- this
    # is the standard LP technique for a concave piecewise-linear UPPER
    # BOUND: the true achievable power at any soc equals the MINIMUM,
    # over every segment, of that segment's own line extended in both
    # directions. It needs zero binary/integer variables and stays a
    # pure LP -- but ONLY holds if the curve is genuinely concave
    # (non-increasing slopes); a convex (increasing-slope) curve would
    # silently produce a non-binding, WRONG bound instead of the real
    # curve, which is why this is validated, not just documented.
    #
    # Concretely: a charge curve that ramps DOWN as soc rises (full
    # rate, then a taper near max_soc) and a discharge curve that ramps
    # UP as soc rises away from the floor (a taper near min_soc, then
    # full rate) are BOTH concave shapes under this exact same
    # non-increasing-slope test -- one mechanism, two directions, no
    # direction-specific logic needed anywhere.
    charge_power_curve: list[tuple[float, float]] | None = None
    discharge_power_curve: list[tuple[float, float]] | None = None

    # Real economic cycle-wear cost (2026-08-22, Track B2 -- the plan's
    # own long-flagged "genuinely separate mechanism" companion to the
    # SoC-dependent power curves above). Confirmed absent everywhere
    # this same day: regret.py's own docstring explicitly excludes it,
    # charge_cost/discharge_cost above are TOU-driven not wear-driven,
    # and nimbus_solver_forecast_writer.py's own equivalent_full_cycles
    # is real code but REPORTING-only, computed AFTER the solve, never
    # fed back into what the LP actually optimizes against -- its own
    # comment says plainly "degradation isn't in the objective, so it
    # will look free when it isn't". This field is what closes that gap.
    #
    # $/kWh, applied per kWh of THROUGHPUT in EITHER direction (charge
    # OR discharge) -- deliberately the SAME basis as equivalent_full_
    # cycles' own total_throughput_kwh = charge_kwh + discharge_kwh
    # convention (network.py:2187 in the sibling writer script: one
    # "equivalent full cycle" = 2x capacity_kwh of total throughput), so
    # the two stay consistent with each other. To derive a real value
    # from a battery's own spec sheet: (replacement cost in $) / (2 *
    # capacity_kwh * rated cycle life in EFC) -- e.g. a $15,000 pack
    # rated for 6,000 EFC at 122.2kWh capacity gives roughly $0.0205/kWh.
    #
    # 0.0 (the default) is fully backward compatible -- byte-identical
    # to every scenario built before this field existed. Deliberately a
    # SEPARATE additive term from charge_cost/discharge_cost, not folded
    # into them -- those represent TOU/feed-in economics the household
    # can see and reason about on their own; this represents a distinct,
    # physically-motivated cost, and keeping it separate is what lets a
    # future report actually answer "how much of my battery cost is
    # degradation vs. missed arbitrage" instead of one blended number.
    #
    # Deliberately NOT coupled into the MIN_CHARGE_DISCHARGE_COST_SPREAD
    # wash-trade guard below -- that guard already requires charge_cost +
    # discharge_cost alone to clear the structural floor; a positive
    # degradation_cost_per_kwh only ever ADDS more real friction on top
    # (never subtracts), so checking the guard without it is the
    # conservative direction, not a gap.
    degradation_cost_per_kwh: float = 0.0

    # nimbus issue #563 item 2: whole-horizon availability gate
    # (2026-09-08). True (the default) is fully backward compatible --
    # charge/discharge stay bounded only by max_charge_kw/max_discharge_kw,
    # byte-identical to every scenario before this field existed. False
    # makes both directions mathematically impossible for this WHOLE
    # solve (ub=0.0 at variable construction in network.py, the same
    # "hard-impossible, not just costed against" technique already used
    # for the P2P fixed-window charge gate -- see that constraint's own
    # comment in network.py).
    #
    # Deliberately WHOLE-HORIZON, not a per-period mask: the caller
    # (solver_writer.py's build_extra_batteries()) reads a live
    # binary_sensor's CURRENT state once per solve -- there is no real
    # forecast for WHEN an away EV will return mid-horizon, so pretending
    # to predict a future arrival/departure time inside a single solve
    # would be fabricating information nobody has. Re-evaluated fresh
    # every solve cycle (the periodic 5-min cron) instead -- the plan
    # self-corrects the moment the real sensor flips, which is the
    # honest way to handle a state with no real forecast.
    available: bool = True

    # nimbus issue #779 (Mark Purcell, decided): the WHOLE-HORIZON
    # reasoning above was too conservative for the common case -- a
    # `battery_participant` EV that reads "away" right now got frozen
    # out of scheduling for the entire multi-day plan on one live
    # reading, even though every solve re-reads the sensor fresh a few
    # minutes later anyway. Confirmed live on #775: both real EV
    # participants sat completely flat (zero planned charge/discharge)
    # across the full 202-period horizon while genuinely away for only
    # part of it.
    #
    # `unavailable_until_period_index` narrows `available=False`'s own
    # gate to a BOUNDED prefix of periods instead of the whole horizon:
    # `None` (the default) is the original, fully backward-compatible
    # behavior above (every existing caller/test that sets
    # `available=False` without this field keeps getting whole-horizon
    # gating, byte-identical to before #779). When set to period index
    # `k`, only periods `[0, k)` are hard-gated (ub=0.0 both
    # directions, in network.py's own build_plan()); periods `[k, n)`
    # are scheduled completely normally, exactly as if `available` were
    # True for those periods. Mark's own explicit, confirmed decision:
    # a fixed 1-hour exclusion window (resolved to a period index by
    # the caller -- see solver_writer.py's build_extra_batteries()) is
    # the right value, not a placeholder to tune against real commute
    # patterns, and there is deliberately no wizard field for it (unlike
    # e.g. departure_hour) -- this is a mechanical bound on how far a
    # single live reading gets extrapolated, not a per-household
    # preference. Meaningless (ignored) when `available` is True --
    # there is nothing to bound in that case.
    unavailable_until_period_index: int | None = None

    # nimbus issue #467 (Mark Purcell, decided 2026-09-13: "Build an
    # internal gating gap please"): both mechanisms above can only ever
    # express availability as a PREFIX from period 0 -- `available=False`
    # gates the whole horizon, `unavailable_until_period_index=k` gates
    # `[0, k)`. Neither can say "away 09:00-15:00, home either side",
    # which is what a real trip actually looks like, and neither can
    # express two separate trips in one day at all.
    #
    # That was a real correctness gap, not just a missing feature. The
    # quality scorer's RECONSTRUCTION side already masks per-period
    # correctly (solver_writer.py's _resolve_battery_participant_history()
    # builds is_home_mask from the availability entity's own recorded
    # history and zeroes actual_charge_kw/actual_discharge_kw for every
    # away period), but the ORACLE re-solve had no equivalent gate -- so
    # on any multi-trip day the two halves of the scorer genuinely
    # disagreed about where the car was, and the oracle was free to
    # "charge" an EV that was demonstrably out driving. That inflated the
    # oracle's own achievable cost floor and therefore overstated regret.
    #
    # A per-period index set handles N trips per day for free, where a
    # from/until PAIR only handles one and needs redesigning the first
    # time a household does a school run AND a separate evening trip. It
    # also matches the shape the reconstruction side already uses, so
    # both halves of the scorer now express availability the same way.
    #
    # PRECEDENCE -- this composes with the two fields above, it does not
    # replace them. network.py takes the UNION of every gate:
    #   available=False, no prefix  -> whole horizon gated (unchanged)
    #   available=False, prefix=k   -> [0, k) gated (unchanged)
    #   available=True,  mask=M     -> exactly M gated
    #   available=False + mask=M    -> the prefix/whole-horizon gate
    #                                  UNION M
    # `None` (the default) contributes nothing, so every existing caller
    # and every test predating this field is byte-identical to before it
    # existed.
    #
    # Normalised to a frozenset in __post_init__, so callers may pass any
    # iterable of ints (a list comprehension, np.flatnonzero() output)
    # without breaking this frozen dataclass's own hashability.
    #
    # nimbus issue #953 (Mark Purcell): interacts with
    # `spike_override_discharge_kw` below, and THIS GATE WINS. A battery
    # that is away cannot discharge whatever the price is doing, so
    # network.py zeroes both discharge bounds for a gated period even
    # when a spike override is active. Neither field is validated
    # against the other on purpose -- the combination is well-defined
    # rather than an error.
    unavailable_period_indices: frozenset[int] | None = None

    # nimbus issue #1161: which periods this battery's achieved
    # reconstruction had NO trustworthy power sample for -- periods where
    # the resample held a stale reading forward rather than observing
    # anything real.
    #
    # **Deliberately not an LP gate**, unlike `unavailable_period_indices`
    # directly above, and that distinction is the entire reason this is a
    # separate field rather than a reuse of that one. "The car was away"
    # is a real physical fact the oracle must respect. "We did not record
    # it" is a statement about telemetry, not about the world -- the car
    # may well have been home and dispatching the whole time. Folding the
    # two together would tell the oracle a car had left every time its
    # sensor went quiet, which is #467's own bug pointed the other way.
    #
    # `network.py` never reads this. It exists so the quality report can
    # publish HOW MUCH of a participant's window was unobserved, the same
    # way #1098 publishes `participant_away_fraction` -- a caveat the
    # reader can see rather than a silent adjustment.
    stale_history_period_indices: frozenset[int] | None = None

    # nimbus issue #563 item 2, the departure-deadline half: pushes the
    # LP to reach must_have_soc_kwh BY must_have_soc_by_period_index, the
    # same "cumulative energy... plus target" mechanism adequacy loads
    # already use (network.py's own "Adequacy deadline constraints"
    # section) -- HARD, not soft: a real EV genuinely needs a real SoC by
    # a real time, not a priced preference. Both None (the default) is a
    # real no-op. Both must be set together -- see __post_init__.
    #
    # Except when the target is physically unreachable this solve (above
    # the most the battery can hold by the deadline charging flat out):
    # then network.py makes it soft, priced at the soft-SoC rate, so one
    # car's target cannot make the whole plan infeasible. See
    # Plan.departure_target_shortfall_kwh.
    #
    # No-op for a solve whose own horizon doesn't reach the deadline
    # period yet (network.py skips the constraint entirely when the
    # index is out of range for THIS solve, not an error -- a household
    # setting a departure hour that's simply beyond a short manual solve
    # window is a normal, expected case, not a misconfiguration).
    must_have_soc_by_period_index: int | None = None
    must_have_soc_kwh: float | None = None

    # #2914, a car's calendar trips. Both None (the default) changes nothing.
    #
    # Energy driven out of the battery in each period, kWh. It lowers the
    # level and nothing else: no price, no part in the house's balance, no
    # discharge power. A trip stops at min_soc_kwh: what it takes beyond that
    # the car charges on the way. Periods past the end drive nothing.
    trip_energy_kwh_by_period: tuple[float, ...] | None = None
    # (period, kWh) charge targets after the one above, one per later trip.
    # Always soft, at the soft-SoC rate: a second trip may be too soon after
    # the first to charge for, and two cars may want one charger. The kWh
    # short is published in Plan.departure_target_shortfall_kwh.
    later_departure_targets: tuple[tuple[int, float], ...] | None = None

    # nimbus issue #563 item 3: an optional shared-charger group. Two or
    # more participants sharing the SAME non-None shared_charger_group
    # name get an ADDITIONAL joint constraint in network.py:
    # sum(charge[t]+discharge[t]) across the group <= the group's own
    # shared_charger_max_kw for that period -- e.g. two EVs on one
    # physical DC charger cannot both draw 25kW at once, even though each
    # EV's own max_charge_kw individually allows it. This is SEPARATE
    # from and does not touch the existing PER-BATTERY wash-trade cap
    # (nimbus issue #245/#467 -- kept strictly per-participant, two
    # independent batteries legitimately charging/discharging at the
    # same time is real, not a wash trade). None (the default, both
    # fields) is a real no-op -- an ungrouped battery is completely
    # unaffected, byte-identical to every scenario before this field
    # existed. When multiple participants in the same group each set
    # shared_charger_max_kw, network.py uses the MINIMUM non-None value
    # declared -- the conservative, physically-safe reading when a
    # household's config is momentarily inconsistent across two
    # subentries describing the one real charger.
    # A car charger's start (household and a tester, 13 Dec 2026: "it's
    # been on/off 9 times"): $ the plan pays each time this battery's
    # charging starts. With solar only, the house battery and a car are
    # worth almost the same, so each re-plan tipped the car on or off; a
    # start that changes nothing at the grid now costs more than it gains.
    # Starts are counted period by period for the next
    # network.CHARGE_START_HORIZON_H hours. 0 (the default) adds nothing.
    charge_start_cost: float = 0.0
    # The least this battery charges at while it charges (kW): a car charger
    # cannot run below its minimum current (6 A, about 1.4 kW single phase).
    # Used with charge_start_cost, so "charging" is a real charge, never a
    # trickle kept on to dodge a start. Never above a period's own bound,
    # and soft: charging under it costs up to one start per period, so a
    # car a few minutes from full can still be topped up (see
    # network._add_charge_start_cost). 0: any amount above a trickle.
    charge_min_kw: float = 0.0
    # What a car draws at the wall while it is awake to charge (kW), on top
    # of the charge itself (purcell-lab nimbus-issues #42): load in the
    # power balance while charging, so a slow charge costs what it really
    # does. 0 (the default, and anything not a car) adds nothing; leave it
    # at 0 when the charging efficiency was measured from wall to battery.
    charge_awake_kw: float = 0.0
    shared_charger_group: str | None = None
    shared_charger_max_kw: float | None = None

    # nimbus issue #567: a household's own real-time "sell into a price
    # spike, deliberately, right now" decision -- only ever set for
    # batteries[0] (the same single-target convention #467's own P2P
    # fixed-export charge gate already uses), only ever for THIS solve's
    # own period 0 (the imminent dispatch decision, same "always period
    # 0" convention apply_commanded_state_guard() and the P2P block
    # mechanism both already use). None (the default) is a complete
    # no-op. When set, network.py pins battery_discharge_{name}_0 to
    # EXACTLY this kW (lb=ub, the same hard "mathematically impossible
    # to choose otherwise" technique the P2P fixed-export pin already
    # uses) and battery_charge_{name}_0 to 0 (can't simultaneously
    # charge while forced to discharge). solver_writer.py's own
    # responsibility, not this dataclass's: computing whether a spike is
    # genuinely active (price threshold or an optional alert entity) and
    # whether the household has armed the override
    # (switch.nimbus_solver_price_spike_override_armed).
    #
    # nimbus issue #694 (reversing #567's original design, household's
    # own explicit later instruction -- "i want it to win over p2p", "p2p
    # to remain and override to kick in and max the exports to whatever
    # is available... then back to p2p if spike ends"): this override
    # now WINS over an active P2P fixed-export commitment rather than
    # being exempted next to it, but P2P itself still "remains" -- its
    # own committed rate becomes a FLOOR (not dropped) on grid_export[0]
    # whenever this field is set, so the forced higher discharge here
    # can flow out as real export ABOVE the committed rate instead of
    # leaving the balance equation infeasible. See network.py's own
    # grid_export[0] bounds construction for the floor mechanism itself.
    # This field is deliberately just the LP-level discharge/charge
    # mechanism; the real-world priority decision lives where the other
    # cfg-driven decisions already do (solver_writer.py / network.py's
    # own grid_export construction).
    #
    # nimbus issue #953 (Mark Purcell): interacts with
    # `unavailable_period_indices`/`available` above, and LOSES to them.
    # This raises discharge's LOWER bound at t=0, which is why it can
    # conflict with a gate that zeroes the upper bound -- before #953,
    # setting both produced lb > ub, which `add_variable` rejects with a
    # ValueError -- the solve fails outright rather than degrading.
    # network.py
    # now suppresses the override for a gated period; see its own
    # discharge_vars construction for the full reasoning.
    spike_override_discharge_kw: float | None = None
    # nimbus issue #1417: set only by a re-solve (the period-0 pin instrument
    # and the keep rules, #1654 and #2794), never by a site's settings. Pins
    # this battery's period-0 NET power (positive = discharge,
    # negative = charge) with two equality rows, so a re-solve can price "keep
    # doing what the previous plan said" against the free solve. Honoured on
    # any battery (13 Dec 2026: it was batteries[0] only, so the pin the cars'
    # keep rule sets, solver_plan.period0_participant_hysteresis, did
    # nothing), and ignored where period 0 is gated or, for the home battery
    # (batteries[0], the only one a spike override applies to), a spike
    # override is active (both already fix period 0 for a real reason).
    # See solver_plan.period0_crossing_delta().
    period0_pin_net_kw: float | None = None
    # nimbus #1654 step 2 (Mark Purcell, 3 Dec 2026): how many periods from
    # period 0 the pin above holds. The direction margin judges keeping the
    # previous direction over as long as the new one is expected to last
    # (solver_plan._dwell_periods), not over a one-minute period 0.
    period0_pin_periods: int = 1
    # nimbus issue #1654 (9 Oct 2026 spike, #1658): a SOFT reserve. Energy
    # held in the bottom `reserve_kwh` of the battery is only sold when the
    # price beats `reserve_release_price` ($/kWh): drawing it down costs that
    # much per kWh in the LP, refilling it is free, and the reserve held at
    # period 0 is min(current SoC, reserve_kwh), so a battery already below
    # the reserve is never forced to refill. 0 / 0 = off, unchanged plans.
    reserve_kwh: float = 0.0
    reserve_release_price: float = 0.0
    # Mark Purcell, 27 Dec 2026: $/kWh for each hour under the reserve, in the
    # same periods. Counts the battery's real level, also when it starts under
    # the reserve or under min_soc_kwh. 0 = off.
    reserve_hourly_cost: float = 0.0
    # Set by build_plan() itself, for a battery that starts under min_soc_kwh:
    # the hours after which the plan is back over it and the minimum applies
    # again (network._minimum_applies_once_back). None: a day.
    recovery_hours: float | None = None
    # nimbus #1654: the periods the reserve applies in. None = every period
    # (the original all-day reserve). Outside these periods there is no
    # reserve at all, so the energy it held can be sold freely the moment
    # the window closes -- "hold 15% through the pre-dawn hours, then sell
    # it before the morning price drop".
    reserve_period_indices: frozenset[int] | None = None
    # Household, 14 Oct 2026, "charge by": at the end of each period in
    # `charge_by_period_indices` the battery should hold at least
    # `charge_by_kwh`. Soft: every kWh short costs
    # CHARGE_BY_SHORTFALL_PENALTY_PER_KWH (network.py), so a target the battery
    # cannot reach in time still solves, charging as fast as it can, instead
    # of making the plan infeasible. 0 kWh or no periods = off.
    charge_by_kwh: float = 0.0
    charge_by_period_indices: frozenset[int] | None = None
    # nimbus issue #2651 (Mark Purcell): the overnight need. `need_target_kwh[t]`
    # is the SoC the battery should still hold at the END of period t to carry
    # the house until solar next covers it (0 = no target in that period); the
    # curve itself is built by solver_inputs.battery_soc. Soft: every kWh the
    # SoC goes further below the curve than it already was costs
    # `need_premium` ($/kWh), once; following the curve down as the house
    # uses the energy, and climbing back to it, are free. None / 0 = off,
    # unchanged plans.
    need_target_kwh: tuple[float, ...] | None = None
    need_premium: float = 0.0

    # #2652: a vehicle's availability by period, from where it is plugged in
    # now (solver_inputs/ev_availability.py). All None (the default) changes
    # nothing.
    #
    # Per-period ceilings under max_charge_kw / max_discharge_kw: period t may
    # charge at most charge_limit_kw_by_period[t] (and likewise discharge).
    # A car on a slower charger carries that charger's limits until it can be
    # moved; a car that is away carries 0. Periods past the tuple's end are
    # not limited. Unlike `unavailable_period_indices`, each direction has
    # its own limit.
    charge_limit_kw_by_period: tuple[float, ...] | None = None
    discharge_limit_kw_by_period: tuple[float, ...] | None = None
    # Periods in which this battery draws through another charger than its
    # `shared_charger_group`'s, so it is left out of that group's power row.
    off_shared_charger_period_indices: frozenset[int] | None = None
    # Per-plug discharge budgets: each entry is (periods, kWh), and across
    # those periods this battery delivers at most that much (one row each).
    discharge_budgets: tuple[tuple[frozenset[int], float], ...] | None = None

    def __post_init__(self) -> None:
        for _field in ("charge_limit_kw_by_period", "discharge_limit_kw_by_period"):
            _limits = getattr(self, _field)
            if _limits is None:
                continue
            _limits = tuple(float(v) for v in _limits)
            if not all(v >= 0.0 for v in _limits):
                msg = f"{_field} must be non-negative kW figures"
                raise ValueError(msg)
            object.__setattr__(self, _field, _limits)
        if self.off_shared_charger_period_indices is not None and not isinstance(
            self.off_shared_charger_period_indices, frozenset
        ):
            object.__setattr__(
                self,
                "off_shared_charger_period_indices",
                frozenset(int(i) for i in self.off_shared_charger_period_indices),
            )
        if self.discharge_budgets is not None:
            _budgets = tuple(
                (frozenset(int(i) for i in indices), float(kwh))
                for indices, kwh in self.discharge_budgets
            )
            if not all(kwh >= 0.0 for _indices, kwh in _budgets):
                msg = "discharge_budgets must be non-negative kWh figures"
                raise ValueError(msg)
            object.__setattr__(self, "discharge_budgets", _budgets)
        # nimbus issue #467: accept any iterable of ints (a list
        # comprehension, np.flatnonzero() output, a set) but STORE a
        # frozenset -- this dataclass is frozen=True and therefore
        # hashable, which a mutable list field would silently break.
        # object.__setattr__ is the standard frozen-dataclass
        # normalisation escape hatch.
        if self.unavailable_period_indices is not None and not isinstance(
            self.unavailable_period_indices, frozenset
        ):
            object.__setattr__(
                self,
                "unavailable_period_indices",
                frozenset(int(i) for i in self.unavailable_period_indices),
            )
        if self.reserve_period_indices is not None and not isinstance(
            self.reserve_period_indices, frozenset
        ):
            object.__setattr__(
                self,
                "reserve_period_indices",
                frozenset(int(i) for i in self.reserve_period_indices),
            )
        if self.charge_by_period_indices is not None and not isinstance(
            self.charge_by_period_indices, frozenset
        ):
            object.__setattr__(
                self,
                "charge_by_period_indices",
                frozenset(int(i) for i in self.charge_by_period_indices),
            )
        if self.need_target_kwh is not None:
            object.__setattr__(
                self,
                "need_target_kwh",
                tuple(float(v) for v in self.need_target_kwh),
            )
        if not self.need_premium >= 0:
            msg = "need_premium must be >= 0 (0 = off)"
            raise ValueError(msg)
        if self.stale_history_period_indices is not None and not isinstance(
            self.stale_history_period_indices, frozenset
        ):
            object.__setattr__(
                self,
                "stale_history_period_indices",
                frozenset(int(i) for i in self.stale_history_period_indices),
            )
        if self.unavailable_period_indices is not None and any(
            i < 0 for i in self.unavailable_period_indices
        ):
            msg = f"unavailable_period_indices must be non-negative period indices, got {sorted(i for i in self.unavailable_period_indices if i < 0)}"
            raise ValueError(msg)
        # nimbus issue #328 (Mark Purcell): min_soc is a SCHEDULING
        # PREFERENCE the LP tries to respect and recover toward (see
        # network.py's own soft-floor/soft-ceiling penalty construction),
        # not a PHYSICAL INVARIANT the writer can assume always holds --
        # real households legitimately observe SoC below the configured
        # floor for structural reasons (a template-averaged SoC sensor,
        # a cold pack, a fresh install starting empty, sensor drift, a
        # controller reboot before the first fresh reading, or simply
        # lowering the reserve after SoC already dropped). Two changes
        # from the original strict version:
        # - min_soc_kwh may be exactly 0 (was strict >), a legitimate
        #   setting for a chemistry that tolerates full discharge, or an
        #   installer temporarily lowering the reserve (also unblocks the
        #   min_soc=0 workaround discussed on issue #58).
        # - initial_soc_kwh only needs to sit inside the PHYSICAL bounds
        #   [0, capacity], not the SCHEDULING bounds [min_soc, max_soc] --
        #   it's a state OBSERVATION, not a bound. The LP itself (not this
        #   validation) is responsible for scheduling a below-floor start
        #   back toward min_soc via the soft penalty.
        if not (0.0 <= self.min_soc_kwh <= self.max_soc_kwh <= self.capacity_kwh):
            msg = f"Invalid SoC bounds: 0 <= min_soc({self.min_soc_kwh}) <= max_soc({self.max_soc_kwh}) <= capacity({self.capacity_kwh}) required"
            raise ValueError(msg)
        # nimbus issue #356 (Mark Purcell): the chain above requires
        # capacity_kwh >= max_soc_kwh >= min_soc_kwh >= 0, but never
        # rejects all four being simultaneously 0 -- a genuinely
        # degenerate, physically meaningless "battery" (zero usable
        # capacity) previously sailed straight through validation and
        # only surfaced much later, deep inside network.py's own LP
        # construction, as an opaque HiGHS-level error.
        if self.capacity_kwh <= 0.0:
            msg = f"capacity_kwh ({self.capacity_kwh}) must be > 0 -- a battery with zero usable capacity is not a real, dispatchable device"
            raise ValueError(msg)
        # nimbus issue #356: neither max_charge_kw nor max_discharge_kw
        # was ever checked for a genuinely nonsensical NEGATIVE value --
        # verified live, max_charge_kw=-5 was accepted here and only
        # surfaced later as a raw `ValueError: Variable 'battery_charge_0'
        # has lb=0.0 > ub=-5` from deep inside lp.py, giving no hint the
        # real problem was this config field. Deliberately `< 0.0`, not
        # `<= 0.0` -- exactly 0.0 is a real, if extreme, legitimate
        # config: "this direction is physically disabled" (a battery
        # that can only ever charge, or only ever discharge). Several
        # tests (tests/v2/solver/test_efficiency_backtest.py among them)
        # already rely on max_charge_kw=max_discharge_kw=0.0 to construct
        # a genuinely infeasible-but-validly-shaped scenario on purpose.
        if self.max_charge_kw < 0.0:
            msg = f"max_charge_kw ({self.max_charge_kw}) cannot be negative"
            raise ValueError(msg)
        if self.max_discharge_kw < 0.0:
            msg = f"max_discharge_kw ({self.max_discharge_kw}) cannot be negative"
            raise ValueError(msg)
        if not (0.0 <= self.initial_soc_kwh <= self.capacity_kwh):
            msg = f"initial_soc_kwh ({self.initial_soc_kwh}) must be within physical bounds [0, capacity_kwh={self.capacity_kwh}]"
            raise ValueError(msg)
        # Strict < 1.0 on BOTH sides, not <= -- exactly 100% must be
        # REJECTED, not merely allowed at the boundary (real bug caught
        # by tests/v2/solver/test_battery_config_validation.py: an
        # earlier version used <= 1.0, which let exactly 100%
        # silently pass validation, directly
        # contradicting the architecture sketch's own explicit call:
        # "100% is rejected as a config value, not just discouraged").
        if not (0.0 < self.charge_efficiency < 1.0) or not (
            0.0 < self.discharge_efficiency < 1.0
        ):
            # nimbus issue #356 (Mark Purcell): this message used to say
            # "(0, 1]" -- implying exactly 1.0 (100%) is ALLOWED -- while
            # the guard immediately above enforces a strict `< 1.0` on
            # both sides, REJECTING exactly 1.0. The message contradicted
            # the rule it was defending; fixed to describe the real, open
            # interval the code actually enforces.
            msg = "Battery efficiencies must be in (0, 1) -- exactly 100% is rejected (see the architecture sketch's own §6: real efficiency is also a natural degeneracy guard, independent of the cost floor)"
            raise DegenerateConfigError(msg)
        # np.asarray + elementwise comparison handles BOTH a plain scalar
        # (0-d array, np.any() over a single value works fine) and a real
        # per-period array uniformly -- every period's own cost pair must
        # individually clear the floor, not just their average/sum.
        spread = np.asarray(self.charge_cost) + np.asarray(self.discharge_cost)
        if np.any(spread < MIN_CHARGE_DISCHARGE_COST_SPREAD):
            bad = (
                spread
                if spread.ndim == 0
                else spread[spread < MIN_CHARGE_DISCHARGE_COST_SPREAD]
            )
            msg = (
                f"Battery charge_cost + discharge_cost ({bad}) is below the "
                f"structural minimum ({MIN_CHARGE_DISCHARGE_COST_SPREAD}) -- this "
                "is the exact configuration that produced HAEO's own documented "
                "wash-trade degeneracy"
            )
            raise DegenerateConfigError(msg)
        if self.terminal_value_breakpoints is not None:
            widths = [w for w, _rate in self.terminal_value_breakpoints]
            rates = [r for _w, r in self.terminal_value_breakpoints]
            if any(w <= 0 for w in widths):
                msg = f"terminal_value_breakpoints: every segment width must be > 0 (got {widths})"
                raise ValueError(msg)
            total_width = sum(widths)
            expected_width = self.max_soc_kwh - self.min_soc_kwh
            if abs(total_width - expected_width) > 1e-6:
                msg = (
                    f"terminal_value_breakpoints: segment widths must sum to exactly "
                    f"max_soc_kwh - min_soc_kwh ({expected_width}), got {total_width} -- "
                    "every kWh above the floor must be priced exactly once, no gaps, no overlap"
                )
                raise ValueError(msg)
            if any(rates[i] < rates[i + 1] for i in range(len(rates) - 1)):
                msg = (
                    f"terminal_value_breakpoints rates must be non-increasing "
                    f"(got {rates}) -- an increasing sequence is not a concave "
                    "value function and would let the LP exploit it by skipping "
                    "straight to a later, higher-rate segment"
                )
                raise DegenerateConfigError(msg)
        if self.terminal_value_period_indices is not None:
            if self.terminal_value_breakpoints is None:
                msg = "terminal_value_period_indices was set but terminal_value_breakpoints is None -- there is no curve to apply it with, this would silently be a no-op"
                raise ValueError(msg)
            if any(idx < 0 for idx in self.terminal_value_period_indices):
                msg = f"terminal_value_period_indices must all be non-negative period indices (got {self.terminal_value_period_indices})"
                raise ValueError(msg)
            if len(set(self.terminal_value_period_indices)) != len(
                self.terminal_value_period_indices
            ):
                msg = f"terminal_value_period_indices contains duplicates (got {self.terminal_value_period_indices}) -- the same period would be double-priced"
                raise ValueError(msg)
        if self.terminal_value_period_caps_kwh:
            listed = set(self.terminal_value_period_indices or [])
            for idx, cap in self.terminal_value_period_caps_kwh.items():
                if idx not in listed:
                    msg = f"terminal_value_period_caps_kwh names period {idx}, which is not a checkpoint in terminal_value_period_indices"
                    raise ValueError(msg)
                if not cap >= 0.0:
                    msg = f"terminal_value_period_caps_kwh must be >= 0 kWh (got {cap} at period {idx})"
                    raise ValueError(msg)
        if self.charge_power_curve is not None:
            _validate_power_curve(
                "charge_power_curve",
                self.charge_power_curve,
                self.min_soc_kwh,
                self.max_soc_kwh,
            )
        if self.discharge_power_curve is not None:
            _validate_power_curve(
                "discharge_power_curve",
                self.discharge_power_curve,
                self.min_soc_kwh,
                self.max_soc_kwh,
            )
        if self.degradation_cost_per_kwh < 0:
            msg = f"degradation_cost_per_kwh must be >= 0 (got {self.degradation_cost_per_kwh}) -- a negative value would mean cycling the battery PAYS the household, which is not a real cost"
            raise ValueError(msg)
        # nimbus issue #563 item 2: must_have_soc_by_period_index and
        # must_have_soc_kwh are a pair -- one without the other is
        # ambiguous (a deadline with no target, or a target with no
        # deadline) and almost certainly a caller bug, not a real config.
        if (self.must_have_soc_by_period_index is None) != (
            self.must_have_soc_kwh is None
        ):
            msg = (
                "must_have_soc_by_period_index and must_have_soc_kwh must both be "
                "set together, or both left None"
            )
            raise ValueError(msg)
        if (
            self.must_have_soc_by_period_index is not None
            and self.must_have_soc_by_period_index < 0
        ):
            msg = f"must_have_soc_by_period_index must be >= 0 (got {self.must_have_soc_by_period_index})"
            raise ValueError(msg)
        if self.must_have_soc_kwh is not None and not (
            0.0 <= self.must_have_soc_kwh <= self.capacity_kwh
        ):
            msg = f"must_have_soc_kwh ({self.must_have_soc_kwh}) must be within physical bounds [0, capacity_kwh={self.capacity_kwh}]"
            raise ValueError(msg)
        if self.trip_energy_kwh_by_period is not None:
            _trip = tuple(float(v) for v in self.trip_energy_kwh_by_period)
            if not all(0.0 <= v < float("inf") for v in _trip):
                msg = "trip_energy_kwh_by_period must be non-negative kWh figures"
                raise ValueError(msg)
            object.__setattr__(self, "trip_energy_kwh_by_period", _trip)
        if self.later_departure_targets is not None:
            _targets = tuple(
                (int(i), float(kwh)) for i, kwh in self.later_departure_targets
            )
            if not all(i >= 0 and 0.0 <= k <= self.capacity_kwh for i, k in _targets):
                msg = (
                    "later_departure_targets must be (period >= 0, kWh within "
                    f"[0, capacity_kwh={self.capacity_kwh}])"
                )
                raise ValueError(msg)
            object.__setattr__(self, "later_departure_targets", _targets)
        if self.shared_charger_max_kw is not None and self.shared_charger_max_kw < 0.0:
            msg = f"shared_charger_max_kw ({self.shared_charger_max_kw}) cannot be negative"
            raise ValueError(msg)
        # nimbus issue #567: same physical ceiling as the plain discharge
        # bound below -- a household-configured spike-response rate above
        # the real max_discharge_kw ceiling is a config mistake worth
        # rejecting loudly here, not silently clamped or left to surface
        # as an opaque `lb=ub > max` error deep inside lp.py.
        if self.spike_override_discharge_kw is not None and not (
            0.0 <= self.spike_override_discharge_kw <= self.max_discharge_kw
        ):
            msg = (
                f"spike_override_discharge_kw ({self.spike_override_discharge_kw}) "
                f"must be within [0, max_discharge_kw={self.max_discharge_kw}]"
            )
            raise ValueError(msg)


def _validate_power_curve(
    name: str, curve: list[tuple[float, float]], min_soc_kwh: float, max_soc_kwh: float
) -> None:
    """Shared validation for BatteryConfig's own charge_power_curve/
    discharge_power_curve -- see that field's own docstring for the full
    "concave piecewise-linear upper bound, no binary variables needed"
    reasoning this validation exists to protect.
    """
    if len(curve) < 2:
        msg = f"{name}: needs at least 2 points to define a curve (got {len(curve)})"
        raise ValueError(msg)
    socs = [s for s, _p in curve]
    powers = [pw for _s, pw in curve]
    if socs != sorted(socs):
        msg = f"{name}: points must be sorted by ascending soc_kwh (got {socs})"
        raise ValueError(msg)
    if any(socs[i] == socs[i + 1] for i in range(len(socs) - 1)):
        msg = f"{name}: consecutive points cannot share the same soc_kwh (got {socs}) -- would divide by zero computing the segment's slope"
        raise ValueError(msg)
    if abs(socs[0] - min_soc_kwh) > 1e-6:
        msg = f"{name}: first point's soc_kwh ({socs[0]}) must equal min_soc_kwh ({min_soc_kwh}) -- the full real SoC range must be covered, no gap"
        raise ValueError(msg)
    if abs(socs[-1] - max_soc_kwh) > 1e-6:
        msg = f"{name}: last point's soc_kwh ({socs[-1]}) must equal max_soc_kwh ({max_soc_kwh}) -- the full real SoC range must be covered, no gap"
        raise ValueError(msg)
    if any(pw < 0 for pw in powers):
        msg = f"{name}: max_power_kw values cannot be negative (got {powers})"
        raise ValueError(msg)
    slopes = [
        (powers[i + 1] - powers[i]) / (socs[i + 1] - socs[i])
        for i in range(len(curve) - 1)
    ]
    if any(slopes[i] < slopes[i + 1] - 1e-9 for i in range(len(slopes) - 1)):
        msg = (
            f"{name}: implied slopes between consecutive points must be non-increasing "
            f"(got {slopes}) -- an increasing-slope (convex) curve cannot be enforced as a "
            "pure upper-bound LP constraint without binary variables; this would silently "
            "produce a non-binding/WRONG bound instead of the real curve, not a clean error "
            "at solve time, which is why it's rejected here instead"
        )
        raise DegenerateConfigError(msg)


def _validate_confidence_band(
    label: str,
    forecast_kw: NDArray[np.float64],
    lower_kw: NDArray[np.float64] | None,
    upper_kw: NDArray[np.float64] | None,
) -> None:
    """Shared validation for the optional lower_kw/upper_kw confidence
    band any forecast-bearing element may carry (see CONFIDENCE-AWARE
    DISPATCH in network.py's own docstring for how these get used). Both
    must be given together or not at all -- a one-sided band has no
    honest interpretation for either the load-side (pessimistic = high)
    or solar-side (pessimistic = low) risk adjustment network.py applies.
    """
    if (lower_kw is None) != (upper_kw is None):
        msg = f"{label}: lower_kw and upper_kw must both be given, or neither (got one without the other)"
        raise ValueError(msg)
    # mypy issue #384: the XOR check above already guarantees lower_kw
    # and upper_kw are both None or both set, but mypy can't carry a
    # cross-variable invariant like that forward -- checking upper_kw
    # here too (redundant at runtime, real for mypy) narrows both.
    if lower_kw is None or upper_kw is None:
        return
    n = len(forecast_kw)
    if len(lower_kw) != n or len(upper_kw) != n:
        msg = f"{label}: lower_kw/upper_kw must have {n} periods each, matching forecast_kw"
        raise ValueError(msg)
    if np.any(lower_kw > forecast_kw + 1e-9) or np.any(upper_kw < forecast_kw - 1e-9):
        msg = f"{label}: confidence band must satisfy lower_kw <= forecast_kw <= upper_kw at every period"
        raise ValueError(msg)


@dataclass(frozen=True)
class SolarConfig:
    """Real forecast, in kW per period -- from Nimbus's own already-
    validated Forecaster (Nimbus Solar power_signal), never a raw
    unvalidated source. Solar can always be curtailed DOWN from this
    forecast (a real decision the LP is free to make -- see HAEO's own
    excess-solar priority order this project already documented:
    load > battery > sheddables > curtailment > negative-price export,
    last resort), never forced to produce above it.

    lower_kw/upper_kw: optional, the Forecaster's own genuine model-
    derived confidence band for this same forecast (both None = no band
    available / not used, current behaviour, byte-identical to before
    this field existed). See network.py's CONFIDENCE-AWARE DISPATCH
    section for how `risk_aversion` turns this into an actually-used
    adjustment, not just decoration.

    p10_kw/p90_kw (nimbus issue #1807): optional CALIBRATED quantiles of the
    same forecast -- the actual should fall below p10 and above p90 about
    10% of the time each (solver_inputs/solar_quantiles.py). Separate from
    lower_kw/upper_kw on purpose: those are an envelope (min/max across
    sources plus half their spread) and keep their existing meaning for the
    risk band. Both None = not available. Nothing in the deterministic LP
    reads them; they are for scenario-based consumers (#1805).
    """

    forecast_kw: NDArray[np.float64]
    lower_kw: NDArray[np.float64] | None = None
    upper_kw: NDArray[np.float64] | None = None
    p10_kw: NDArray[np.float64] | None = None
    p90_kw: NDArray[np.float64] | None = None
    # Curtailment step 2 (household, 10 Dec 2026): can this site hold solar
    # back on Nimbus's say-so? True (the default for a direct caller, step 1's
    # behaviour) lets the plan curtail wherever it pays. False (an install
    # whose Curtailment control switch is off, the setting's default) means
    # nothing acts on a plan's curtailment, so the plan may only hold back what
    # the export limit itself clips: never more than the solar above the limit,
    # and only while the export runs at that limit.
    can_curtail: bool = True

    def __post_init__(self) -> None:
        if np.any(self.forecast_kw < 0):
            msg = "Solar forecast cannot be negative"
            raise ValueError(msg)
        _validate_confidence_band(
            "Solar", self.forecast_kw, self.lower_kw, self.upper_kw
        )
        _validate_confidence_band(
            "Solar quantile", self.forecast_kw, self.p10_kw, self.p90_kw
        )


@dataclass(frozen=True)
class LoadConfig:
    """A plain, non-sheddable load -- served in full, every period, no
    exceptions. From Nimbus's own per-load Forecaster output.

    lower_kw/upper_kw: see SolarConfig's own docstring -- same optional
    confidence-band mechanism, same default of "not used" when absent.
    """

    name: str
    forecast_kw: NDArray[np.float64]
    lower_kw: NDArray[np.float64] | None = None
    upper_kw: NDArray[np.float64] | None = None

    def __post_init__(self) -> None:
        if np.any(self.forecast_kw < 0):
            msg = f"Load '{self.name}' forecast cannot be negative"
            raise ValueError(msg)
        _validate_confidence_band(
            f"Load '{self.name}'", self.forecast_kw, self.lower_kw, self.upper_kw
        )


@dataclass(frozen=True)
class SheddableLoadConfig:
    """A load that CAN be reduced below its own forecast, at a real cost.
    Modeled from day one per the architecture sketch's own §1a, even with
    zero real instances configured -- this class existing costs nothing;
    retrofitting it into an already-built LP formulation later would not.

    shed_cost: $/kWh, the LP's own price for reducing this load below its
    forecast. Deliberately high by default (see DEFAULT_SHED_COST) so
    shedding only happens under genuine economic/physical necessity
    (e.g. avoiding a binding grid import limit), never as a routine
    substitute for battery/grid dispatch -- this is NOT the same
    mechanism as this project's own real, working fixed-slot HWS
    automations, and is not intended to replace them (see the sketch's
    own explicit correction on this point).
    min_fraction: the smallest fraction of the forecast that MUST still
    be served (0.0 = can be shed to zero, 1.0 = cannot be shed at all --
    equivalent to a plain LoadConfig at that point, but keeping it in
    this class means it can be dialed back up/down without a config
    migration).
    lower_kw/upper_kw: see SolarConfig's own docstring -- same optional
    confidence-band mechanism.
    """

    name: str
    forecast_kw: NDArray[np.float64]
    shed_cost: float
    min_fraction: float = 0.0
    lower_kw: NDArray[np.float64] | None = None
    upper_kw: NDArray[np.float64] | None = None
    # nimbus issue #484: the real ConfigSubentry id this load was built
    # from, if any (None for a load constructed directly by a test, or
    # by any future caller with no subentry to reference). `name` alone
    # is not reliably unique or stable -- solver_writer.py's own build_
    # controllable_loads() falls back to subentry_id AS `name` only when
    # no real name was configured, so the two can genuinely differ.
    # Threaded through to SheddableLoadPlan below so a post-solve caller
    # (the relay-chatter guard) can map a plan entry back to the real
    # per-load run-state store entry (load_run_state.py) it belongs to,
    # without re-deriving the name/subentry mapping a second time.
    subentry_id: str | None = None

    def __post_init__(self) -> None:
        if np.any(self.forecast_kw < 0):
            msg = f"Sheddable load '{self.name}' forecast cannot be negative"
            raise ValueError(msg)
        if not (0.0 <= self.min_fraction <= 1.0):
            msg = f"Sheddable load '{self.name}' min_fraction must be in [0, 1]"
            raise ValueError(msg)
        if self.shed_cost <= 0.0:
            msg = f"Sheddable load '{self.name}' shed_cost must be > 0 -- a zero/negative shed cost would make the LP shed this load for no real reason"
            raise ValueError(msg)
        _validate_confidence_band(
            f"Sheddable load '{self.name}'",
            self.forecast_kw,
            self.lower_kw,
            self.upper_kw,
        )


# A real, deliberately conservative default -- higher than any realistic
# real-time energy price this project has ever recorded (this project's
# own history shows real spikes well under $1/kWh even during genuine
# scarcity events), so a SheddableLoadConfig created without an explicit
# shed_cost only ever gets shed as a true last resort, never routinely.
DEFAULT_SHED_COST: float = 2.00


# nimbus issue #477 (Mark Purcell, sub-issue 1 of the #476 controllable-
# load spec): a real, documented reference point for "priced high enough
# to behave identically to the old hard constraint whenever the target
# is genuinely reachable" -- same reasoning as DEFAULT_SHED_COST just
# above (higher than any real-time energy price this project has ever
# recorded), picked higher again since missing an adequacy deadline
# (cold HWS, an EV short of range) is generally more severe than
# shedding a load. Not a default on the dataclass itself -- shortfall_
# price is deliberately required, no silent fallback -- this is a named
# constant a caller (or a test standing in for "the old hard-constraint
# behavior") can reference explicitly instead of a magic number.
DEFAULT_ADEQUACY_SHORTFALL_PRICE: float = 10.00


@dataclass(frozen=True)
class AdequacyWindow:
    """nimbus issue #612: one calendar-day occurrence of an adequacy
    load's own (earliest, deadline, target) triple -- see
    AdequacyLoadConfig.windows's own docstring for why this exists
    alongside (not instead of) that class's single-window fields."""

    earliest_period: int
    deadline_period: int
    target_kwh: float


@dataclass(frozen=True)
class AdequacyLoadConfig:
    """A load with a real DEADLINE, not a per-period demand -- direct
    response to real feedback (Mark Purcell, on his own scenario 2, hot
    water running cold / an EV short of range for a trip): "a missing
    constraint in J. If hot water adequacy and EV departure readiness
    are not in the objective, the solver is not making a mistake, it is
    correctly solving the wrong problem."

    Structurally different from both LoadConfig (served in full every
    period, zero flexibility) and SheddableLoadConfig (can be reduced
    below a FORECAST, per-period, still no deadline semantics at all --
    `min_fraction` is a per-period floor, not a cumulative-by-deadline
    target). This class has no forecast at all: at the LP LEVEL this
    config describes a load free to deliver power at ANY level in [0,
    max_power_kw] during [earliest_period, deadline_period] (or, when
    `allowed` is given, whichever periods it marks True -- see that
    field's own docstring), at zero direct PRICE cost (running it
    earlier or later than some "expected" time never changes the real
    $/kWh it's charged -- only failing to reach the real target by the
    real deadline does).

    Two real deviations from that pure description, both applied by
    network.py's own build_plan(), both on by default, neither a field
    on this class (network.py's own parameters control them):
    - nimbus issue #613: a deliberately tiny earliness preference (see
      `adequacy_earliness_budget_kw`'s own docstring) so a real tie
      between two periods breaks toward the earlier one instead of an
      arbitrary vertex -- by construction never large enough to be
      mistaken for a genuine price difference.
    - nimbus issue #616: semi-continuous + single-block (see
      `adequacy_semi_continuous`'s own docstring) -- every period's
      power is EXACTLY 0 or EXACTLY max_power_kw, never in between, and
      the load turns on at most once per window, matching the real
      on/off (or mode) dispatch mechanism every Controllable Load in
      this project is actually commanded through today. This is the
      bigger of the two deviations from the "any level" description
      above -- disable via `adequacy_semi_continuous=False` for a
      caller that genuinely wants the pure continuous relaxation (e.g.
      a future dimmer-capable dispatch domain).

    Constrained so the
    CUMULATIVE energy delivered by (and including) `deadline_period` is
    at least `target_kwh`. This is exactly the real, physical shape of
    HWS heating (must reach a target amount of stored heat by some time)
    and EV charging (must have enough range by departure) -- matches
    this project's own real, already-instrumented HWS/CTP telemetry Mark
    points to directly.

    nimbus issue #477: the deadline used to be a HARD constraint --
    genuinely unreachable made the WHOLE 96h plan infeasible, the same
    real failure mode this project already fixed once for a different
    constraint (#390, grid_import_excess). `shortfall_price` replaces
    that with a priced slack (`shortfall_kwh` on the output plan,
    documented on `AdequacyLoadPlan` itself) -- HAEO #494's "locked-in
    deficit" and EMHASS's relaxed-LP fallback both converge on the same
    fix; Nimbus does it on purpose rather than as an afterthought. A
    genuinely infeasible target now costs real money and shows up in the
    output; it no longer makes the solver refuse to plan the other 95
    hours over one unreachable deadline.
    """

    name: str
    max_power_kw: float
    target_kwh: float
    deadline_period: int  # inclusive -- cumulative delivered energy through this period must reach target_kwh
    # $/kWh, required -- see DEFAULT_ADEQUACY_SHORTFALL_PRICE's own
    # comment for a real reference value that behaves like the old hard
    # constraint whenever the target is genuinely reachable.
    shortfall_price: float
    earliest_period: int = 0  # cannot deliver any power before this period (e.g. "don't run HWS before 6am")
    # Per-period mask, e.g. "not before 06:00, never 22:00-06:00" -- a
    # richer alternative to earliest_period/deadline_period's own single
    # contiguous window. When given, OVERRIDES earliest_period/
    # deadline_period for bounding when this load may draw power at all
    # (network.py: ub = max_power_kw if allowed[t] else 0) -- the
    # cumulative deadline constraint itself still sums through
    # deadline_period regardless, since "when can it run" and "by when
    # must the target be met" are genuinely separate questions (a load
    # masked to weekday evenings only still has a real overall deadline).
    # None (the default) is a complete no-op -- every existing caller
    # keeps using the simple earliest/deadline window unchanged.
    allowed: NDArray[np.bool_] | None = None
    # Utility credited per kWh actually served ($/kWh, a flat scalar or
    # one value per period): cost -= value_per_kwh[t] * power[t] * hours[t].
    # With no target_kwh consequence beyond the credit itself, a load
    # with only value_per_kwh set (no real deadline pressure -- e.g. a
    # very late deadline_period/high target slack) becomes a pure
    # price-gated load (nimbus issue #482): it runs exactly where the
    # switchboard's own shadow price lambda(t) (network.py's power_
    # balance_t{t} dual) is <= this value -- the same mechanism HAEO's
    # own consumption_cost uses, and the documented reason (PR #425
    # commit message) they dropped a separate threshold-price
    # implementation in favor of it. With a real target_kwh, this lets
    # the LP exceed the target when energy is cheaper than the value
    # credited for using it. None (the default) is a complete no-op.
    value_per_kwh: float | NDArray[np.float64] | None = None
    # EMHASS's own deferrable_load_max_cost: skip the whole requirement
    # (shortfall left unpriced for this run) when running it would cost
    # more than this. Reserved here, NOT implemented in this sub-issue --
    # a real skip-or-not decision needs a binary variable, which is
    # explicitly out of scope for #477 (see nimbus issue #478). Stored
    # and validated (>= 0 when given) so the field exists on the config
    # surface now; network.py does not yet read it.
    max_cost_per_run: float | None = None
    # nimbus issue #484: same reasoning as SheddableLoadConfig's own
    # subentry_id field above -- threaded through to AdequacyLoadPlan so
    # a post-solve caller can map a plan entry back to its real
    # load_run_state.py store entry.
    subentry_id: str | None = None
    # nimbus issue #612 (Mark Purcell, real repro: plan_forecast is 0.0
    # for 10-13 Sep on a load whose earliest/deadline hour only ever
    # resolves to a single day somewhere in the 96h horizon -- everything
    # past that one window has zero requirement on it at all): an
    # OPTIONAL repeating-window path, for the caller who wants the SAME
    # load to owe a fresh target_kwh on each of several distinct
    # calendar-day windows within one horizon (e.g. "2 kWh every day",
    # not "2 kWh once, whenever it happens to fall").
    #
    # When given (non-None, non-empty), this REPLACES the single
    # earliest_period/deadline_period/target_kwh triple above for BOTH
    # the per-period power bound and the deadline constraint(s) below --
    # those three fields stay in place, validated and usable exactly as
    # before, purely so every existing single-window caller/test is
    # completely unaffected (this field defaults to None, a real no-op).
    # Windows are independent: each gets its own shortfall slack (bounded
    # to that window's own target_kwh, not shared across windows -- a
    # window's own slack must never let a LATER window's target be met
    # for free) and its own deadline constraint summed ONLY over that
    # window's own [earliest_period, deadline_period] range, not from
    # period 0 -- unlike the single-window path's deadline constraint
    # (see network.py's own comment on why THAT one deliberately sums
    # from 0), summing a later window from 0 here would double-count an
    # earlier window's already-delivered energy toward a target it was
    # never meant to satisfy.
    windows: tuple[AdequacyWindow, ...] | None = None
    # nimbus issue #482 (price-gated loads, e.g. a Bitcoin miner): a real
    # cumulative energy cap applied SEPARATELY PER REAL CALENDAR DAY, not
    # once across the whole horizon -- same reasoning, and the same
    # network.py-level implementation pattern, as GridConfig's own
    # export_bonus_volume_kwh (see network.py's own "TWO-TIER EXPORT
    # BONUS" docstring for the full "why per-day not global" story: a
    # single global cap on a multi-day horizon lets the LP greedily
    # exhaust the entire allowance in the very first cheap window it
    # sees, then behave as if permanently capped for every later day).
    # A pure price-gated load (value_per_kwh set, no real target_kwh
    # pressure) has nothing else bounding how much it draws once the
    # shadow price sits below its own credited value -- this is the
    # honest way to express "don't let the miner draw more than N kWh a
    # day" without inventing a fake target_kwh/deadline to fake the same
    # effect. Applies to EVERY period this load may draw power in for a
    # given real day, independent of `windows` (a genuinely separate
    # concept: windows say WHEN a deadline-driven target resets, this
    # caps how much total energy is used per day regardless of window
    # structure). None (the default) is a complete no-op. Validated
    # `> 0` when given -- a zero/negative cap would either be a
    # degenerate always-off load (better expressed by simply not
    # configuring this load at all) or nonsensical.
    max_kwh_per_day: float | None = None
    # nimbus issue #769 (Mark Purcell, real morning on the reference
    # household's hot water: an hour past the window opening, still not
    # started, for about 13 cents of total reward). Household decision
    # 2026-09-15: "do not defer this load unless it saves more than $X",
    # set PER LOAD -- their words, "each load can have its own urgency
    # then." Hot water can demand a dollar before it is willing to wait
    # while a pool pump happily chases two cents.
    #
    # Semantics, denominated in the quantity a household actually
    # reasons about: deferring this load's WHOLE target from the opening
    # of its window to its deadline costs exactly $X of modelled
    # penalty. Deliver everything at the opening -> 0. At the deadline
    # -> exactly X. Anything between -> proportional. So the LP defers
    # only when the genuine energy saving beats $X.
    #
    # **This deliberately breaks the rule the soft-cost family has held
    # since #613**, and that is the point rather than an oversight.
    # DEFAULT_PROXIMAL_WEIGHT_KW's docstring sets it out: never override
    # a genuine economic signal, only break ties among them. A $1
    # threshold on a 4 kWh load is 25 c/kWh of spread -- twenty-five
    # times the "definitely a real economic difference" line, and it
    # will absolutely override real price signals. The household asked
    # for exactly that, knowingly: they would rather pay up to a dollar
    # than watch the tank sit cold until the last safe moment. Do not
    # "fix" it back to a tie-break.
    #
    # Prior-art line this repo's own directive requires (#603), checked
    # against both sources rather than recalled: **EMHASS:
    # `def_start_penalty` -- anti-cycling, carries no early/late
    # preference and if anything biases AGAINST starting / HAEO: no
    # deferrable load element at all, its own user guide says to
    # schedule such loads externally.** Neither has a schedule-early
    # incentive, so this ORIGINATES the mechanism rather than porting
    # one, and the semantics are the household's own rather than
    # adopted.
    #
    # **The shorthand is an approximation, stated here because the
    # household was given the shorthand.** What the LP weighs is the
    # LATENESS-PROPORTIONAL share of X, not X itself -- the full X is
    # only charged when the entire target sits at the deadline. A load
    # shifted partway down its window pays proportionally less, so the
    # real flip point sits above a naive `saving > X` reading. Measured
    # when this was written (#769; now guarded by tests/v2/solver/
    # test_plan_features.py's deferral-penalty property): a $0.50 saving is
    # refused only once X passes $0.6875, not $0.50. That is correct
    # (a partial deferral should cost less than a full one) and it is
    # not what the one-line description says.
    #
    # 0.0 (the default) is a complete no-op -- every install that never
    # sets it keeps today's dispatch exactly.
    min_deferral_saving_dollars: float = 0.0

    def __post_init__(self) -> None:
        if self.max_power_kw <= 0.0:
            msg = f"Adequacy load '{self.name}' max_power_kw must be > 0"
            raise ValueError(msg)
        if self.target_kwh <= 0.0:
            msg = f"Adequacy load '{self.name}' target_kwh must be > 0"
            raise ValueError(msg)
        if self.deadline_period < self.earliest_period:
            msg = f"Adequacy load '{self.name}' deadline_period ({self.deadline_period}) must be >= earliest_period ({self.earliest_period})"
            raise ValueError(msg)
        if self.earliest_period < 0:
            msg = f"Adequacy load '{self.name}' earliest_period must be >= 0"
            raise ValueError(msg)
        if self.shortfall_price < 0.0:
            msg = f"Adequacy load '{self.name}' shortfall_price must be >= 0 -- a negative price would make the LP WANT to miss its own target"
            raise ValueError(msg)
        if self.max_cost_per_run is not None and self.max_cost_per_run < 0.0:
            msg = f"Adequacy load '{self.name}' max_cost_per_run must be >= 0"
            raise ValueError(msg)
        if self.max_kwh_per_day is not None and self.max_kwh_per_day <= 0.0:
            msg = f"Adequacy load '{self.name}' max_kwh_per_day must be > 0"
            raise ValueError(msg)
        # nimbus issue #769: negative would PAY the load to wait, which
        # is the opposite of what this field is for and is much easier
        # to typo than to intend. 0.0 stays valid -- it is the default
        # and the documented way to turn the behaviour off.
        if self.min_deferral_saving_dollars < 0.0:
            msg = (
                f"Adequacy load '{self.name}' min_deferral_saving_dollars "
                f"({self.min_deferral_saving_dollars}) must be >= 0 -- a "
                "negative value would reward deferring rather than "
                "discourage it"
            )
            raise ValueError(msg)
        if self.windows is not None:
            if len(self.windows) == 0:
                msg = f"Adequacy load '{self.name}' windows, when given, must be non-empty -- pass None instead for the single-window path"
                raise ValueError(msg)
            if self.allowed is not None:
                msg = (
                    f"Adequacy load '{self.name}' cannot set both windows and "
                    "allowed -- windows already replaces allowed's own role of "
                    "bounding which periods this load may draw power in; "
                    "combining them would leave one silently ignored"
                )
                raise ValueError(msg)
            prev_deadline = -1
            for i, w in enumerate(self.windows):
                if w.earliest_period < 0:
                    msg = f"Adequacy load '{self.name}' windows[{i}].earliest_period must be >= 0"
                    raise ValueError(msg)
                if w.target_kwh <= 0.0:
                    msg = f"Adequacy load '{self.name}' windows[{i}].target_kwh must be > 0"
                    raise ValueError(msg)
                if w.deadline_period < w.earliest_period:
                    msg = (
                        f"Adequacy load '{self.name}' windows[{i}].deadline_period "
                        f"({w.deadline_period}) must be >= earliest_period ({w.earliest_period})"
                    )
                    raise ValueError(msg)
                if w.earliest_period <= prev_deadline:
                    msg = (
                        f"Adequacy load '{self.name}' windows must be chronologically "
                        f"non-overlapping and in order -- windows[{i}].earliest_period "
                        f"({w.earliest_period}) overlaps the previous window's own "
                        f"deadline_period ({prev_deadline})"
                    )
                    raise ValueError(msg)
                prev_deadline = w.deadline_period


@dataclass(frozen=True)
class ThermalLoadConfig:
    """nimbus issue #774: a Controllable Load whose "must heat every day"
    guarantee is a genuine HARD LP constraint on a real temperature STATE
    VARIABLE, not an emergent property of several loosely-coordinated soft
    mechanisms the way AdequacyLoadConfig's own `shortfall_price` is.

    Direct response to a real, repeated failure pattern: the Hot Water Heat
    Pump's own adequacy-load configuration broke five separate times in
    ~36 hours (#726, #741, #733, #769, #770/#782), each a bug in a
    DIFFERENT one of ~12 loosely-coordinated mechanisms (earliness budget,
    smoothness weight, CalibratedOptions, semi-continuous block placement,
    the relay-chatter guard, daily-activation-cap bookkeeping, thermal-rate
    learning, shortfall reporting) that jointly decided "should the tank
    heat right now" -- none of those bugs were in the LP itself, they were
    all in mechanisms that only ever had authority over a SOFT cost term.
    The maintainer's own follow-up on #774 found EMHASS's real answer
    (`docs/thermal_model.md`): model tank temperature as a genuine LP state
    variable with a HARD bound -- a tie-break or objective-weight bug can
    never trade away a bound that isn't a cost term at all.

    Deliberately mirrors BatteryConfig's own already-proven `initial_soc_
    kwh`/`must_have_soc_by_period_index`/`must_have_soc_kwh` mechanism
    (network.py's own SoC recursion + departure-deadline hard floor),
    applied to a temperature state variable instead of SoC:
    `T[t] = T[t-1] + heating_rate_c_per_kwh * power_kw[t] * hours[t] -
    idle_decay_c_per_hour * hours[t]`, with `T[deadline_period] >=
    target_temperature_c` enforced as a genuine hard constraint (network.py
    -- unless the caller's own infeasibility-fallback retry had to relax
    it, see `Plan.thermal_guarantee_relaxed`'s own docstring).

    Deliberate simplification, stated explicitly rather than silently
    assumed: this reuses the SAME flat `idle_decay_c_per_hour` model
    `thermal_forecast.py` already learns from real recorder history (EMHASS-
    named per nimbus issue #603's own "reuse prior art naming" standing
    rule), not EMHASS's true ambient-scaled `cooling_constant * (T_in -
    T_out_forecast)`.

    **This paragraph made two claims that are no longer true, and the
    correction matters more than the original rationale did** (nimbus
    issue #897, corrected 2026-09-15):

    - It said an ambient forecast series "does not exist anywhere in this
      codebase today". It does. #481/#864 (v0.94.293) taught
      `learn_thermal_rates()` a real `loss_coeff_per_h` from outdoor-
      temperature history, and `project_temperature_forecast()` applies
      Newton's-law ambient-scaled decay whenever a weather sensor is
      configured.
    - It claimed the LP's hard guarantee and the dashboard projection
      "share the IDENTICAL physics model, by construction -- they can
      never disagree". They now disagree in two independent ways. The
      projection skips decay during a heating period; this recursion
      subtracts it every period. And the projection is ambient-scaled on
      an install with a weather sensor, while this model stays flat --
      `network.py` has no ambient term at all.

    The shape that paragraph warned against therefore arrived one day
    after it was written, with the roles swapped: an ambient-scaled
    display projection against a flat LP model. Nobody erred -- #864 is
    correctly scoped to the projection path and says so, and #800's
    rationale was true when written. The invariant broke because the two
    changes sat on different issues and nothing checked the claim.

    `tests/v2/forecasting/test_thermal_models.py` now pins both divergences to
    their closed forms rather than asserting an agreement that does not
    hold. Resolving #897 -- deciding whether the learned rate is NET (what
    the fitter measures) or GROSS (what this recursion assumes) -- is what
    would let the two models be reconciled; until then, treat any claim
    that they agree as false.

    nimbus issue #477's own lesson, applied here rather than repeated: a
    hard deadline that turns out genuinely unreachable (a miscalibrated
    `heating_rate_c_per_kwh`, an unusually cold start) must never make the
    WHOLE multi-day plan infeasible over one load. `network.py`'s
    `build_plan()` retries once, with just the failing thermal load(s)' own
    hard deadline relaxed to the same soft `shortfall_price` shape
    AdequacyLoadConfig already uses, whenever the first, hard-constrained
    solve comes back infeasible -- see `Plan.thermal_guarantee_relaxed`.

    `comfort_floor_c`/`comfort_floor_cost` (optional, tier 3 of Mark's own
    objective hierarchy -- primary: heat every day; secondary, subordinate,
    in order: early > cheap > reheat if it gets too cold): an OWNED, priced
    mid-day reheat action, deliberately mirroring BatteryConfig's own soft
    min-SoC underfill-penalty mechanism (nimbus issue #328) rather than a
    new pattern -- a real dollar cost for dipping below this floor at ANY
    period, not just at the deadline. `None` (the default) is a complete
    no-op: no reheat pressure at all, byte-identical to not having the
    field.
    """

    name: str
    max_power_kw: float
    initial_temperature_c: float
    target_temperature_c: (
        float  # the hard guarantee's own target -- see class docstring
    )
    earliest_period: int  # start of the earliness tie-break's own preference window (see network.py) -- power itself is NOT zeroed outside [earliest_period, deadline_period], unlike AdequacyLoadConfig, so a genuine mid-day comfort-floor reheat stays possible at any hour
    deadline_period: int  # inclusive -- the hard constraint's own period index
    heating_rate_c_per_kwh: float  # EMHASS-named per #603's standing rule; reuses thermal_forecast.py's own learned value
    idle_decay_c_per_hour: float  # same flat idle-decay model thermal_forecast.py already learns/uses -- see class docstring, "Deliberate simplification"
    # A loose PHYSICAL ceiling on the temperature state variable itself
    # (mirrors BatteryConfig's own capacity_kwh -- the true physical range,
    # not a scheduling target). Default is a generous, safely-below-
    # boiling figure suitable for any real tank; a caller with a genuine
    # device-specific maximum can override it. This bound is never meant
    # to bind economically -- it exists only so the LP's temperature
    # variable has SOME finite upper bound, the same reason every other
    # state variable in this module has one.
    max_temperature_c: float = 99.0
    comfort_floor_c: float | None = (
        None  # None = no soft mid-day reheat pressure -- see class docstring
    )
    comfort_floor_cost: float = (
        0.0  # $-equivalent per degree-period below comfort_floor_c
    )
    # nimbus issue #484: same reasoning as AdequacyLoadConfig's own
    # subentry_id field -- threaded through to ThermalLoadPlan so a
    # post-solve caller can map a plan entry back to its real
    # load_run_state.py store entry.
    subentry_id: str | None = None
    # nimbus issue #940: which of the three sources each rate above
    # actually came from -- `override` (an explicit config field),
    # `learned` (this subentry's own persisted LoadRunState) or
    # `fallback` (thermal_forecast's module-level default).
    #
    # Recorded at the ONE site that resolves the precedence
    # (build_controllable_loads()) and echoed onto ThermalLoadPlan from
    # there, so the published answer cannot drift from the value the LP
    # was built with. Purely descriptive: __post_init__ below does not
    # validate them and nothing in network.py's constraint or objective
    # construction reads them.
    #
    # The two resolve INDEPENDENTLY -- an explicit heating-rate override
    # alongside a fallback idle decay is a legitimate real configuration,
    # so one shared field would be unable to describe it.
    #
    # `None` (the default) means the constructing caller recorded no
    # origin, which is deliberately distinct from `"fallback"`: it is how
    # every pre-#940 construction and every direct-construction test
    # reads, and claiming "fallback" for those would assert a provenance
    # nobody established.
    heating_rate_origin: str | None = None
    idle_decay_origin: str | None = None
    # nimbus issue #481: Newton's-law ambient coupling for the LP, optional and
    # a complete no-op unless BOTH are given -- byte-identical behaviour for
    # every existing install, which matters because this model drives real
    # hot-water and pool dispatch today.
    #
    # `loss_coeff_per_h` is degrees lost per hour per degree of load-to-ambient
    # gap, the same quantity `learn_thermal_rates()` already fits from outdoor
    # history and `project_temperature_forecast()` already applies. Supplying it
    # here is what finally lets the LP -- the thing that actually decides -- see
    # the weather that the learner and the dashboard projection have modelled
    # since v0.94.293.
    #
    # `ambient_c` is the outdoor temperature per period, one value per solve
    # period, from the same `solver_weather_forecast_sensor` series the rest of
    # the solve already resamples.
    loss_coeff_per_h: float | None = None
    ambient_c: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if self.max_power_kw <= 0.0:
            msg = f"Thermal load '{self.name}' max_power_kw must be > 0"
            raise ValueError(msg)
        if self.heating_rate_c_per_kwh <= 0.0:
            msg = f"Thermal load '{self.name}' heating_rate_c_per_kwh must be > 0"
            raise ValueError(msg)
        if self.idle_decay_c_per_hour < 0.0:
            msg = f"Thermal load '{self.name}' idle_decay_c_per_hour must be >= 0"
            raise ValueError(msg)
        # nimbus issue #481: the ambient pair is all-or-nothing, the same rule
        # `must_have_soc_by_period_index`/`must_have_soc_kwh` already follow
        # (#563 item 2). One without the other is a half-configured model, and
        # silently ignoring the half that arrived is how a household ends up
        # believing the LP is weather-aware when it is not.
        if (self.loss_coeff_per_h is None) != (self.ambient_c is None):
            msg = (
                f"Thermal load '{self.name}' loss_coeff_per_h and ambient_c must "
                f"both be set or both be None"
            )
            raise ValueError(msg)
        if self.loss_coeff_per_h is not None and self.loss_coeff_per_h < 0.0:
            msg = f"Thermal load '{self.name}' loss_coeff_per_h must be >= 0"
            raise ValueError(msg)
        if self.earliest_period < 0:
            msg = f"Thermal load '{self.name}' earliest_period must be >= 0"
            raise ValueError(msg)
        if self.deadline_period < self.earliest_period:
            msg = (
                f"Thermal load '{self.name}' deadline_period "
                f"({self.deadline_period}) must be >= earliest_period "
                f"({self.earliest_period})"
            )
            raise ValueError(msg)
        if self.max_temperature_c <= 0.0:
            msg = f"Thermal load '{self.name}' max_temperature_c must be > 0"
            raise ValueError(msg)
        if self.target_temperature_c > self.max_temperature_c:
            msg = (
                f"Thermal load '{self.name}' target_temperature_c "
                f"({self.target_temperature_c}) must be <= max_temperature_c "
                f"({self.max_temperature_c})"
            )
            raise ValueError(msg)
        if self.initial_temperature_c < 0.0:
            msg = f"Thermal load '{self.name}' initial_temperature_c must be >= 0"
            raise ValueError(msg)
        if self.comfort_floor_c is not None:
            if self.comfort_floor_c > self.target_temperature_c:
                msg = (
                    f"Thermal load '{self.name}' comfort_floor_c "
                    f"({self.comfort_floor_c}) must be <= target_temperature_c "
                    f"({self.target_temperature_c}) -- it is a MID-DAY floor "
                    "subordinate to the real deadline target, never a higher bar"
                )
                raise ValueError(msg)
            if self.comfort_floor_c < 0.0:
                msg = f"Thermal load '{self.name}' comfort_floor_c must be >= 0"
                raise ValueError(msg)
        if self.comfort_floor_cost < 0.0:
            msg = f"Thermal load '{self.name}' comfort_floor_cost must be >= 0 -- a negative cost would make the LP WANT to dip below the comfort floor"
            raise ValueError(msg)


@dataclass(frozen=True)
class SharedCircuitConfig:
    """A real, physical circuit-headroom cap shared by two or more
    AdequacyLoadConfig instances -- direct response to a real household's
    own hot-water setup (two heaters, each individually rated 3.7kW, that
    must never draw simultaneously because 2x3.7kW leaves too little
    headroom for the rest of the house on that circuit).

    AdequacyLoadConfig on its own gives the LP complete per-load freedom
    to run ANY level of power ANYWHERE within its own [earliest_period,
    deadline_period] window -- correct and useful in isolation, but if
    two such loads' windows overlap, nothing stops the LP from running
    both at once (there is no cost or preference against it; running
    concurrently is neither cheaper nor more expensive to the LP than
    running sequentially, since AdequacyLoadConfig charges zero for
    timing itself). This is exactly what makes widening an adequacy
    load's window past a single load's own worst-case slot economically
    valuable in the first place (the LP can move it to whichever hours
    are genuinely cheapest) -- but that same freedom is unsafe the
    moment two loads share one real circuit's headroom, unless something
    explicitly bounds their COMBINED draw.

    member_names must reference `name`s already present in the
    `adequacy_loads` list passed to the same build_plan() call --
    referencing an unconfigured name is a real caller mistake, and
    build_plan() raises a clear ValueError for it rather than silently
    ignoring the missing member (see build_plan()'s own docstring).

    Deliberately NOT limited to adequacy loads only in principle (a
    shared circuit could in theory also involve a plain LoadConfig or
    SheddableLoadConfig), but scoped to AdequacyLoadConfig members only
    for now -- that is the real, motivating use case, and extending the
    member type is a genuinely separate, larger change (plain/sheddable
    loads don't have their own per-period decision variable the way an
    adequacy load does) that can be done later if a real need for it
    ever comes up.
    """

    name: str
    member_names: tuple[str, ...]
    max_combined_power_kw: float

    def __post_init__(self) -> None:
        if len(self.member_names) < 2:
            msg = (
                f"Shared circuit '{self.name}' must list at least 2 "
                "member_names -- a single-member 'shared' cap is just "
                "that member's own max_power_kw, already enforced by its "
                "own AdequacyLoadConfig"
            )
            raise ValueError(msg)
        if len(set(self.member_names)) != len(self.member_names):
            msg = f"Shared circuit '{self.name}' lists a duplicate member name in {self.member_names!r}"
            raise ValueError(msg)
        if self.max_combined_power_kw <= 0.0:
            msg = f"Shared circuit '{self.name}' max_combined_power_kw must be > 0"
            raise ValueError(msg)
