"""nimbus issue #479 (sub-issue 3/10 of the controllable-loads spec, #476):
per-load run-state -- currently_on/on_since/off_since/delivered_today_kwh/
carry_kwh/day_key -- the shared foundation #484 (monitoring's chatter-guard,
which needs persisted commanded_state/commanded_since to hysteresis-guard
relay calls across 5-minute re-solves) and #480 (early completion) both need
before they can be built correctly, plus #479's own daily quota carry/
rollover math ("pool pump 4h/day; missed hours roll into tomorrow").

Scope, honestly: this module is the state store and the pure rollover math
(tested against #479's own synthetic 3-day acceptance scenario), wired to
update from each Controllable Load's own (optional) real power sensor every
solve tick -- for EVERY configured kind, not just quota, since #484's
chatter-guard needs currently_on/on_since/off_since regardless of kind. It
does NOT add a new selectable "quota" wizard kind (#486 already reserved the
name in the data model without exposing it -- see docs/controllable-loads.md
-- and that stays true here); until a load can actually be configured as
quota-kind, effective_target_kwh()/remaining_kwh() have nothing real to
attach to yet, but are ready, tested, and waiting for #479's own wizard
follow-up.

Pure functions only below the two dataclasses -- no HA imports at module
level, so this resolves the same whether imported as part of the real
package (native mode) or as a bare top-level module (this project's own
test harness, and the standalone/cron deployment's own import shape,
even though LoadRunStateStore itself is never exercised there -- there is
no ConfigSubentries concept in standalone mode, same reasoning as
solver_writer.py's own build_controllable_loads()).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

# A load reading below this is "off" for on_since/off_since transition
# purposes -- real sensors rarely settle at an exact 0.0 (standby draw,
# CT-clamp noise), so a hard >0 threshold would flap constantly.
DEFAULT_ON_THRESHOLD_KW = 0.05

# Caps how large a single sample's elapsed-time*power energy credit can be,
# so a restart or a long sensor-unavailable gap (last_sample_at from hours
# ago) doesn't spuriously credit delivered_today_kwh with power*(a huge
# gap) that never actually happened. A normal solve tick is ~5 min; 1h is a
# generous margin for a missed tick or two, not an invitation to guess.
MAX_SAMPLE_GAP_HOURS = 1.0

# nimbus issue #484's own default hysteresis: "at least min_on_periods
# (sub-issue 2, #478 -- not yet built) or a default hysteresis of 2
# periods". Always used today since #478's own per-load override doesn't
# exist yet.
DEFAULT_MIN_HYSTERESIS_PERIODS = 2


@dataclass(frozen=True)
class LoadRunState:
    """One Controllable Load's own persisted run-state. Every field
    defaults to a genuine "never sampled yet" value -- LoadRunStateStore.
    async_read() returns exactly this for a load it has no entry for."""

    currently_on: bool = False
    on_since: float | None = None  # epoch seconds
    off_since: float | None = None  # epoch seconds
    delivered_today_kwh: float = 0.0
    carry_kwh: float = 0.0
    day_key: str = ""  # "" = never sampled; see apply_power_sample's own
    # day-key-change check, which treats "" as "no real yesterday to roll
    # from" rather than crediting a fake day-zero rollover.
    last_sample_at: float | None = None  # epoch seconds
    # nimbus issue #484: the PUBLISHED (guarded) commanded state -- this
    # is the load-relay-chatter guard's own persisted output, genuinely
    # separate from currently_on/on_since/off_since above (which track
    # what the load's REAL power sensor measured, not what the Solver
    # last told it to do). See decide_commanded_state()'s own docstring
    # for the hysteresis this exists to hold across 5-minute re-solves.
    commanded_state: bool = False
    commanded_since: float | None = None  # epoch seconds
    # nimbus issue #484: the in-progress CHALLENGE to commanded_state --
    # a raw_new_state that currently disagrees with commanded_state, and
    # the epoch it FIRST started disagreeing (consecutively -- reset the
    # moment the raw value stops matching this specific challenger). See
    # decide_commanded_state()'s own docstring for the full debounce
    # this pair implements.
    pending_state: bool | None = None
    pending_since: float | None = None  # epoch seconds
    # The output-layer gap #484's own docstring flagged ("no consumer
    # yet"): how many times TODAY dispatch_commanded_state() has actually
    # issued a real ON command for this load -- a genuinely new concept,
    # distinct from commanded_since (which tracks WHEN the current
    # published value took effect, not how many times it's flipped on).
    #
    # nimbus issue #770 (Mark Purcell, real incident: commanded_state
    # stuck False for 18 straight hours, activations_today carrying
    # yesterday's "5" straight into a new day_key): this field's own
    # increment happens at DISPATCH time (record_activation(), only when
    # a real service call is actually issued), but apply_power_sample()
    # -- called on every solve tick, far more often than an activation
    # ever happens -- is what actually rolls day_key over first in
    # practice. Once apply_power_sample() has already updated state.
    # day_key to today, record_activation()'s own "day_key changed"
    # branch never fires again for the rest of that day, so its reset
    # never runs. Fixed by resetting activations_today in
    # apply_power_sample()'s own rollover branch too, alongside
    # delivered_today_kwh/carry_kwh/cost_today -- whichever function
    # notices the day change FIRST now resets every per-day counter
    # together, not just the ones it directly owns.
    #
    # nimbus issue #782 (Mark Purcell, real follow-up the SAME day #770's
    # fix deployed): that fix is correct going FORWARD, but does nothing
    # for a state that was already corrupted by the OLD code before the
    # fix landed -- day_key had already been advanced to "today" (by the
    # pre-fix apply_power_sample()) without ever resetting
    # activations_today, so v0.94.258's own new `day_key != state.day_key`
    # check reads false (no NEW rollover has happened from its own point
    # of view) and never fires. The real household's HWS stayed capped
    # for the rest of that day, only self-healing at the NEXT real
    # midnight. See activations_today_day_key below for the real,
    # self-healing fix.
    activations_today: int = 0
    # nimbus issue #782: tracks the day_key value as of the last time
    # activations_today was ACTUALLY reset -- deliberately a SEPARATE
    # field from day_key itself, so a state where day_key was advanced
    # without a corresponding activations_today reset (exactly #782's own
    # real incident) is still detectable and self-heals on the very next
    # apply_power_sample()/record_activation() call, not just at the next
    # real midnight. Every currently-persisted state (from before this
    # field existed) defaults to "" on load (see from_dict below), which
    # can never equal a real day_key -- so every household already stuck
    # in #782's own bug self-heals the moment it upgrades and runs one
    # more solve cycle, with no separate migration step needed.
    # activation_allowed()/record_activation()/apply_power_sample() all
    # compare against THIS field for the activations_today reset
    # decision now, never the general day_key.
    activations_today_day_key: str = ""
    # nimbus issue #875, household decision 2026-09-15: Nimbus now
    # RE-SENDS a command when the device visibly is not following it,
    # and a re-send must NOT count against activations_today. That
    # distinction -- re-affirming a command already given, versus a new
    # activation -- did not exist in the code before, and its absence is
    # why the only safe behaviour was to never repeat oneself at all.
    #
    # Deliberately counted separately, with its OWN day_key field for
    # exactly the #782 reason activations_today_day_key exists: a state
    # whose general day_key advanced without a corresponding reset here
    # stays detectable and self-heals on the next cycle. Every state
    # persisted before this field existed loads as "" (see from_dict),
    # which can never equal a real day_key, so the first roll is correct
    # on every existing install with no migration.
    reaffirms_today: int = 0
    reaffirms_today_day_key: str = ""
    # Epoch seconds of the last re-send, so the next one waits a full
    # interval rather than firing every solve cycle -- #484's relay-
    # chatter guard is the whole reason dispatch is edge-triggered, and
    # re-affirmation must not reintroduce what it prevents.
    last_reaffirm_at: float | None = None
    # True when the last dispatch attempt for this load RAISED. Distinct
    # from a device that merely diverged: here Nimbus knows, at that
    # moment, that its own command never went out, so the retry needs no
    # divergence threshold and no caution -- there is no relay to chatter
    # because nothing was sent. Before this existed the failed attempt
    # was still persisted as commanded, and edge-triggering then meant it
    # was never retried at all: one transient failure silently cost a
    # load its whole window.
    last_dispatch_failed: bool = False
    # 26 Dec 2026: ON is wanted but has not gone out yet: the daily activation
    # cap held it back, or the send failed. It is still an activation when it
    # does go out, so it is checked against the cap and counted then, never
    # sent as a reminder (a reminder is not counted, #875).
    activation_pending: bool = False
    # nimbus issue #581 (Mark Purcell, real use the day after #578/#579
    # shipped): the LP already computes each load's own full per-period
    # plan every solve (AdequacyLoadPlan.power_kw / SheddableLoadPlan.
    # served_kw in solver/network.py) -- apply_commanded_state_guard() in
    # solver_writer.py used to read only period 0 of it, to decide the
    # current on/off state, and discard the rest every cycle. These seven
    # fields are that discarded series, persisted so NimbusControllable
    # LoadStateSensor can publish it. All default None -- a load kind this
    # doesn't apply to (plan_nominal_kw for a deferrable load, the four
    # plan_target_kwh/plan_shortfall_kwh/plan_earliest_period/plan_
    # deadline_period fields for a sheddable one), or a load not currently
    # in the plan at all this cycle (done, skipped, misconfigured), simply
    # never has these fields touched -- the sensor reads whatever was last
    # persisted, same "stale is fine, this bookkeeping is best-effort"
    # posture as commanded_state's own read path. `plan_forecast` is the
    # per-period series itself (power_kw for deferrable, served_kw for
    # sheddable) in the same {"time", "value"} shape every other Nimbus
    # forecast sensor already publishes (see build_time_value_series()
    # below); `plan_delivered_kwh_forecast` is the same shape but the
    # CUMULATIVE energy delivered through each period (deferrable only --
    # a sheddable load has no cumulative deadline target to track against).
    plan_forecast: list[dict[str, Any]] | None = None
    plan_delivered_kwh_forecast: list[dict[str, Any]] | None = None
    plan_target_kwh: float | None = None
    plan_shortfall_kwh: float | None = None
    # nimbus issue #483 (sub-issue 7 of #476, "shadow costing per
    # device"): AdequacyLoadPlan.marginal_cost/profit_horizon (solver/
    # network.py), same "persist what the LP already computed every
    # cycle, discarded until now" pattern as every other plan_* field
    # here. marginal_cost is always a real number for a deferrable
    # load (never None); profit_horizon stays None whenever the load
    # has no value_per_kwh configured (see AdequacyLoadPlan's own
    # docstring for why that one specifically can be meaningless).
    plan_marginal_cost: float | None = None
    plan_profit_horizon: float | None = None
    # nimbus issue #483, item 2: the device's own pro-rata share of the
    # plan's real grid-to-load flow cost, a pure post-processing
    # attribution over solver_writer.py's own flow decomposition --
    # deliberately NOT an AdequacyLoadPlan field the way marginal_cost/
    # profit_horizon above are (see solver_writer.py's own compute_
    # tariff_attributed_cost() docstring for why this one specifically
    # lives outside network.py). None whenever the caller didn't
    # attribute a cost for this load this cycle (no configured
    # adequacy loads, or the whole-house load was ~0 every period).
    plan_tariff_attributed_cost: float | None = None
    plan_earliest_period: int | None = None
    plan_deadline_period: int | None = None
    plan_nominal_kw: float | None = None
    # nimbus issue #591 (Mark Purcell, part of #589 -- "how much will it
    # cost?" has a direct answer in the plan and no entity to carry it).
    # `plan_cost_forecast` is the per-period PLANNED cost series (power_kw
    # * period_hours * that period's own blended import_price, the same
    # price the solve itself read) in the same {"time", "value"} shape as
    # plan_forecast -- published every cycle alongside it, same posture.
    # `cost_today` is the ACTUAL cost accumulator: apply_power_sample()
    # folds in power_kw * dt_hours * the live import price at sample time,
    # the load-level version of the household's own hand-written
    # `hot_water_marginal_cost_daily` template (#534 inventory), now
    # computed by Nimbus from what it actually commanded. Resets to 0.0
    # on the same local-midnight day_key rollover as delivered_today_kwh
    # (see apply_power_sample()'s own day-rollover block).
    plan_cost_forecast: list[dict[str, Any]] | None = None
    cost_today: float = 0.0
    # nimbus issue #613 (Mark Purcell, item 1 of 3 -- exposure only, NOT
    # the earliness-timing behavior change items 2/3 describe): the
    # LP's own power_balance_t{i} dual (lambda(t), the whole-system
    # marginal cost of a kWh) for each period this load's plan_forecast
    # covers, same {"time", "value"} shape and same per-cycle-refresh
    # posture as plan_cost_forecast above -- "so a household (and this
    # IV&V) can see why a load landed where it did."
    plan_shadow_price_forecast: list[dict[str, Any]] | None = None
    # nimbus issue #613 (item 3 of 3 -- "Show the reason": a household
    # can now see WHY a deferrable load landed where it did, in plain
    # language, on the load's own device page. Computed by compute_
    # load_status_reason() below from this same cycle's plan_forecast/
    # plan_shadow_price_forecast, refreshed every solve cycle like its
    # #581/#591/#613-item-1 siblings above. None for a sheddable load
    # (no deadline/earliness semantics to explain) or a deferrable load
    # this cycle's solve didn't cover.
    plan_status_reason: str | None = None
    # nimbus issue #592 (Mark Purcell, part of #589 -- "will the tank be
    # at 60 by lunchtime?"): the two rates thermal_forecast.py's own
    # learn_thermal_rates() derives from recorder history, persisted so
    # they only need relearning once per calendar day (a real recorder
    # DB query, unlike the rest of a solve cycle) rather than every
    # solve -- see thermal_rates_learned_day_key. temperature_forecast
    # is the resulting projection (thermal_forecast.py's own
    # project_temperature_forecast()), refreshed every cycle from the
    # load's own already-current plan_forecast and live temperature,
    # same "cheap to redo, no reason to throttle it separately" posture
    # as every other per-cycle forecast field above. All None/""/0 for
    # a load with no done_entity configured (no temperature to model),
    # or one not (yet) of a kind this applies to.
    thermal_heating_rate_c_per_kwh: float | None = None
    thermal_idle_decay_c_per_hour: float | None = None
    # nimbus issue #481: the ambient-scaled loss coefficient
    # thermal_forecast.py's own learn_thermal_rates() derives alongside
    # the two flat rates above, whenever a real outdoor-temperature
    # history was available to learn from -- None whenever it wasn't
    # (no weather sensor configured, or no real idle segment cleared the
    # learner's own denominator guard), in which case the flat
    # thermal_idle_decay_c_per_hour above is what gets used, unchanged.
    # Persisted alongside its siblings for the same reason: relearning
    # needs a real recorder query, throttled to once per calendar day via
    # thermal_rates_learned_day_key, same as the two fields above.
    thermal_loss_coeff_per_h: float | None = None
    thermal_rates_learned_day_key: str = ""
    temperature_forecast: list[dict[str, Any]] | None = None
    # nimbus issue #610 (Mark Purcell, real finding on the #534 SG Ready
    # bridge: current_temperature reads ~10-11 degC LOW while the
    # compressor is actively running -- a device-side reporting
    # artifact, confirmed by every idle reading before/after a run
    # agreeing with itself while every in-run reading is depressed).
    # The last real, trustworthy idle reading -- updated only when the
    # load is confirmed idle AND settled (see solver_writer.py's own
    # wiring for the settling-window logic) -- used as the temperature
    # projection's own starting point whenever the load is currently on
    # or has stopped too recently to trust a fresh live reading. None
    # for a load that has never yet had a trustworthy idle sample.
    last_idle_temperature: float | None = None
    # "learned" once at least one real idle-to-idle heating-rate sample
    # and one real idle-decay sample were found in recorder history;
    # "fallback" whenever either rate fell back to thermal_forecast.py's
    # own #592-cited defaults. "" for a load that has never yet run the
    # thermal-rate learner at all. nimbus issue #610: "the published
    # attributes do not say which [a learned rate from a default]."
    thermal_rates_source: str = ""
    # nimbus issue #940: the rates the LP was ACTUALLY built with, and
    # where each came from. Deliberately separate from the four fields
    # above, which answer a different question.
    #
    # "What was learned" and "what was used" are not the same, and on
    # every kind=thermal load today they are not even close: the learned
    # fields are None and thermal_rates_source is "" (#873 -- the learner
    # never runs for this kind), while the LP schedules real hot water on
    # thermal_forecast's 8.0 C/kWh and 0.5 C/h module defaults. A
    # household reading only the learned fields sees nothing at all for
    # numbers that genuinely drove dispatch.
    #
    # Echoed off ThermalLoadPlan, which echoes the ThermalLoadConfig the
    # LP was built with -- never re-derived here. `None` for a load whose
    # plan carries no thermal entry (every kind=deferrable load, and any
    # solve that produced no plan), which is honestly "no LP thermal
    # rates applied", not a default.
    thermal_effective_heating_rate_c_per_kwh: float | None = None
    thermal_effective_idle_decay_c_per_hour: float | None = None
    # "override" | "learned" | "fallback", resolved INDEPENDENTLY per
    # rate -- an explicit heating-rate override alongside a fallback idle
    # decay is a real, legitimate configuration.
    thermal_heating_rate_origin: str | None = None
    thermal_idle_decay_origin: str | None = None
    # nimbus issue #712/#713 (Mark Purcell, real live finding: two
    # consecutive nights of uncontrolled compressor cut-in, both times
    # the tank crossing its own hardware floor well before the next
    # scheduled ON period -- the LP's own kWh-target/deadline framing
    # has no representation of a physical thermal floor at all). The
    # first period (if any) temperature_forecast above is projected to
    # fall at or below the load's own hardware floor (thermal_forecast.
    # find_floor_crossing()), refreshed every cycle alongside temperature_
    # forecast itself. None/None whenever no crossing is projected (the
    # common, healthy case) or the load has no floor to check against.
    floor_crossing_forecast_time: str | None = None
    floor_crossing_forecast_temperature: float | None = None
    # nimbus issue #774: for a kind=thermal load, the LP's own real,
    # SOLVED temperature trajectory (network.py's ThermalLoadPlan.
    # temperature_c) -- unlike temperature_forecast above (a kind=
    # deferrable load's display-only re-projection from the chosen power
    # schedule using the SAME physics model the LP already solved with),
    # this is the LP's own numbers directly, so it can never diverge from
    # what was actually solved. None for a kind=deferrable/sheddable load,
    # or a kind=thermal load with no plan published yet this cycle.
    plan_temperature_forecast: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "currently_on": self.currently_on,
            "on_since": self.on_since,
            "off_since": self.off_since,
            "delivered_today_kwh": self.delivered_today_kwh,
            "carry_kwh": self.carry_kwh,
            "day_key": self.day_key,
            "last_sample_at": self.last_sample_at,
            "commanded_state": self.commanded_state,
            "commanded_since": self.commanded_since,
            "pending_state": self.pending_state,
            "pending_since": self.pending_since,
            "activations_today": self.activations_today,
            "activations_today_day_key": self.activations_today_day_key,
            "reaffirms_today": self.reaffirms_today,
            "reaffirms_today_day_key": self.reaffirms_today_day_key,
            "last_reaffirm_at": self.last_reaffirm_at,
            "last_dispatch_failed": self.last_dispatch_failed,
            "activation_pending": self.activation_pending,
            "plan_forecast": self.plan_forecast,
            "plan_delivered_kwh_forecast": self.plan_delivered_kwh_forecast,
            "plan_target_kwh": self.plan_target_kwh,
            "plan_shortfall_kwh": self.plan_shortfall_kwh,
            "plan_marginal_cost": self.plan_marginal_cost,
            "plan_profit_horizon": self.plan_profit_horizon,
            "plan_tariff_attributed_cost": self.plan_tariff_attributed_cost,
            "plan_earliest_period": self.plan_earliest_period,
            "plan_deadline_period": self.plan_deadline_period,
            "plan_nominal_kw": self.plan_nominal_kw,
            "plan_cost_forecast": self.plan_cost_forecast,
            "plan_shadow_price_forecast": self.plan_shadow_price_forecast,
            "plan_status_reason": self.plan_status_reason,
            "cost_today": self.cost_today,
            "thermal_heating_rate_c_per_kwh": self.thermal_heating_rate_c_per_kwh,
            "thermal_idle_decay_c_per_hour": self.thermal_idle_decay_c_per_hour,
            "thermal_loss_coeff_per_h": self.thermal_loss_coeff_per_h,
            "thermal_rates_learned_day_key": self.thermal_rates_learned_day_key,
            "temperature_forecast": self.temperature_forecast,
            "last_idle_temperature": self.last_idle_temperature,
            "thermal_rates_source": self.thermal_rates_source,
            "thermal_effective_heating_rate_c_per_kwh": (
                self.thermal_effective_heating_rate_c_per_kwh
            ),
            "thermal_effective_idle_decay_c_per_hour": (
                self.thermal_effective_idle_decay_c_per_hour
            ),
            "thermal_heating_rate_origin": self.thermal_heating_rate_origin,
            "thermal_idle_decay_origin": self.thermal_idle_decay_origin,
            "floor_crossing_forecast_time": self.floor_crossing_forecast_time,
            "floor_crossing_forecast_temperature": (
                self.floor_crossing_forecast_temperature
            ),
            "plan_temperature_forecast": self.plan_temperature_forecast,
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> LoadRunState:
        return LoadRunState(
            currently_on=bool(data.get("currently_on", False)),
            on_since=data.get("on_since"),
            off_since=data.get("off_since"),
            delivered_today_kwh=float(data.get("delivered_today_kwh", 0.0)),
            carry_kwh=float(data.get("carry_kwh", 0.0)),
            day_key=str(data.get("day_key", "")),
            last_sample_at=data.get("last_sample_at"),
            commanded_state=bool(data.get("commanded_state", False)),
            commanded_since=data.get("commanded_since"),
            pending_state=data.get("pending_state"),
            pending_since=data.get("pending_since"),
            activations_today=int(data.get("activations_today", 0)),
            activations_today_day_key=str(data.get("activations_today_day_key", "")),
            reaffirms_today=int(data.get("reaffirms_today", 0)),
            reaffirms_today_day_key=str(data.get("reaffirms_today_day_key", "")),
            last_reaffirm_at=data.get("last_reaffirm_at"),
            last_dispatch_failed=bool(data.get("last_dispatch_failed", False)),
            activation_pending=bool(data.get("activation_pending", False)),
            plan_forecast=data.get("plan_forecast"),
            plan_delivered_kwh_forecast=data.get("plan_delivered_kwh_forecast"),
            plan_target_kwh=data.get("plan_target_kwh"),
            plan_shortfall_kwh=data.get("plan_shortfall_kwh"),
            plan_marginal_cost=data.get("plan_marginal_cost"),
            plan_profit_horizon=data.get("plan_profit_horizon"),
            plan_tariff_attributed_cost=data.get("plan_tariff_attributed_cost"),
            plan_earliest_period=data.get("plan_earliest_period"),
            plan_deadline_period=data.get("plan_deadline_period"),
            plan_nominal_kw=data.get("plan_nominal_kw"),
            plan_cost_forecast=data.get("plan_cost_forecast"),
            plan_shadow_price_forecast=data.get("plan_shadow_price_forecast"),
            plan_status_reason=data.get("plan_status_reason"),
            cost_today=float(data.get("cost_today", 0.0)),
            thermal_heating_rate_c_per_kwh=data.get("thermal_heating_rate_c_per_kwh"),
            thermal_idle_decay_c_per_hour=data.get("thermal_idle_decay_c_per_hour"),
            thermal_loss_coeff_per_h=data.get("thermal_loss_coeff_per_h"),
            thermal_rates_learned_day_key=str(
                data.get("thermal_rates_learned_day_key", "")
            ),
            temperature_forecast=data.get("temperature_forecast"),
            last_idle_temperature=data.get("last_idle_temperature"),
            thermal_rates_source=str(data.get("thermal_rates_source", "")),
            thermal_effective_heating_rate_c_per_kwh=data.get(
                "thermal_effective_heating_rate_c_per_kwh"
            ),
            thermal_effective_idle_decay_c_per_hour=data.get(
                "thermal_effective_idle_decay_c_per_hour"
            ),
            thermal_heating_rate_origin=data.get("thermal_heating_rate_origin"),
            thermal_idle_decay_origin=data.get("thermal_idle_decay_origin"),
            floor_crossing_forecast_time=data.get("floor_crossing_forecast_time"),
            floor_crossing_forecast_temperature=data.get(
                "floor_crossing_forecast_temperature"
            ),
            plan_temperature_forecast=data.get("plan_temperature_forecast"),
        )


def build_time_value_series(
    grid_times: list[datetime], values: Any, *, round_ndigits: int = 3
) -> list[dict[str, Any]]:
    """nimbus issue #581: the standard {"time": ..., "value": ...} shape
    every other Nimbus forecast sensor already publishes (see coordinator.
    py's own per-signal forecast construction) -- one shared builder so a
    Controllable Load's own plan series is byte-shape-identical to every
    other forecast a household or dashboard already knows how to read,
    not a bespoke shape invented for this one sensor. `values` is any
    real-valued sequence the same length as `grid_times` (a numpy array
    or a plain list -- `float()` handles both)."""
    return [
        {"time": t.isoformat(), "value": round(float(v), round_ndigits)}
        for t, v in zip(grid_times, values)
    ]


def compute_load_status_reason(
    *,
    power_kw: Sequence[float],
    shadow_price: Sequence[float],
    grid_times: Sequence[datetime],
    earliest_period: int,
    deadline_period: int,
    on_threshold_kw: float = DEFAULT_ON_THRESHOLD_KW,
) -> str | None:
    """nimbus issue #613 (item 3 of 3): the plain-language "why" behind a
    deferrable load's own current placement, built from this same
    solve's plan_forecast (power_kw) and plan_shadow_price_forecast
    (shadow_price, the LP's own power_balance_t{t} dual lambda(t)) --
    the same two series already published per-period, just read back
    together here.

    Three real cases:
    - Running right now (power_kw[0] above the on-threshold): "running
      now, marginal cost X c/kWh" -- X is lambda(0) itself, the real
      whole-system marginal cost this instant.
    - Deferred to a later period within [earliest_period, deadline_
      period]: "deferred to HH:MM, saves Y c/kWh" when that period's own
      lambda is genuinely lower than lambda(0) (Y = the real difference,
      never fabricated), or "deferred to HH:MM, marginal cost Z c/kWh"
      when it isn't (e.g. the earliness term itself placed it there, or
      a real constraint elsewhere in the plan did) -- never claims a
      saving that isn't real.
    - Not scheduled to run in this window at all this cycle (every
      period in range stayed at/below the on-threshold, e.g. an earlier
      window already met the target) -- "not scheduled to run this
      window".

    Returns None only when there's nothing to compute from (an empty
    series this cycle) -- same "never fabricate, fail open" posture as
    every other optional field on LoadRunState.
    """
    n = min(len(power_kw), len(shadow_price), len(grid_times))
    if n == 0:
        return None
    if float(power_kw[0]) > on_threshold_kw:
        return f"running now, marginal cost {float(shadow_price[0]) * 100:.2f} c/kWh"
    lo = max(0, earliest_period, 1)
    hi = min(deadline_period, n - 1)
    for t in range(lo, hi + 1):
        if float(power_kw[t]) > on_threshold_kw:
            local_time = grid_times[t].strftime("%H:%M")
            savings = float(shadow_price[0]) - float(shadow_price[t])
            if savings > 1e-9:
                return f"deferred to {local_time}, saves {savings * 100:.2f} c/kWh"
            return (
                f"deferred to {local_time}, marginal cost "
                f"{float(shadow_price[t]) * 100:.2f} c/kWh"
            )
    return "not scheduled to run this window"


def compute_rollover(
    *,
    quota_kwh_per_day: float,
    carry_prev_kwh: float,
    delivered_yesterday_kwh: float,
    carry_cap_kwh: float,
) -> float:
    """#479's own rollover formula, run once at each local-midnight
    day_key change: carry = min(max(0, quota + carry_prev - delivered),
    carry_cap). A day that fell short of quota rolls the shortfall forward
    as extra carry (up to the cap); a day that met or exceeded quota drains
    previously-owed carry instead of adding more, and never goes negative
    (a day that overshoots quota is not a debt against tomorrow)."""
    raw = quota_kwh_per_day + carry_prev_kwh - delivered_yesterday_kwh
    return min(max(0.0, raw), carry_cap_kwh)


def effective_target_kwh(
    *,
    quota_kwh_per_day: float,
    carry_kwh: float,
    max_per_day_kwh: float | None,
) -> float:
    """Today's real target the LP should see: quota plus whatever carried
    in, capped by max_per_day_kwh if the household set one (a day with
    max_per_day reached carries the remainder again rather than dropping
    it -- #479's own acceptance criteria -- since the cap only limits
    TODAY's target, never the carry_kwh value itself)."""
    target = quota_kwh_per_day + carry_kwh
    if max_per_day_kwh is not None:
        target = min(target, max_per_day_kwh)
    return target


def remaining_kwh(*, target_kwh: float, delivered_today_kwh: float) -> float:
    """The EMHASS "remaining hours" idea, computed by Nimbus instead of
    asked of the user -- what's left to deliver today, never negative."""
    return max(0.0, target_kwh - delivered_today_kwh)


def apply_power_sample(
    state: LoadRunState,
    *,
    now: datetime,
    day_key: str,
    power_kw: float,
    on_threshold_kw: float = DEFAULT_ON_THRESHOLD_KW,
    quota_kwh_per_day: float | None = None,
    carry_cap_kwh: float = 0.0,
    import_price_now: float | None = None,
) -> LoadRunState:
    """One solve-tick update. Rolls the day over first if `day_key` has
    changed since the last sample -- applying compute_rollover() only when
    quota_kwh_per_day is given (None for a non-quota-kind load, which still
    gets its own delivered_today_kwh/on-off tracking reset daily for #484's
    benefit, but never accrues carry, since #486 has no quota kind to
    configure one against yet) and only when state.day_key is non-empty
    (a load's very first-ever sample has no real "yesterday" to roll from)
    -- then folds in this sample's on/off transition and energy delta.

    nimbus issue #591: `import_price_now` is the live blended import price
    at THIS sample's own instant (the same figure the solve itself reads,
    solver_import_price_sensor) -- when given, this sample's own energy
    delta is also priced and folded into `cost_today`, the actual-cost
    counterpart to `delivered_today_kwh`, reset on the same rollover.
    `None` (a caller with no live price on hand, or every existing test/
    caller predating #591) is a genuine no-op: cost_today simply never
    accrues for that sample, exactly like an unconfigured optional field
    elsewhere in this project -- never a fabricated $0.00 claim.

    nimbus issue #770 (Mark Purcell, real incident: commanded_state stuck
    False for 18 straight hours): also resets activations_today here, not
    just in record_activation()'s own rollover branch. This function runs
    on every solve tick (far more often than a real activation happens),
    so in practice IT is what first notices a day_key change and updates
    state.day_key -- once that's happened, record_activation()'s own
    `state.day_key == day_key` check always reads true for the rest of
    the day, and its reset never runs. The real household saw
    activations_today carry the previous day's "5" (already at its own
    max_activations_per_day cap) straight into a new day_key, silently
    blocking every real dispatch attempt from the moment the clock rolled
    over. Whichever function notices the day change FIRST must now reset
    every per-day counter together, not just the ones it directly owns.

    nimbus issue #782 (real follow-up, same day #770's own fix deployed):
    that fix alone only prevents this going FORWARD -- a state where
    day_key had already been advanced to today by the OLD, pre-fix code
    (without ever resetting activations_today) reads `day_key ==
    state.day_key` here too, so this block's own reset never fires for
    the rest of that day either. Fixed by gating activations_today's own
    reset on the SEPARATE activations_today_day_key field instead of the
    general day_key check above -- see that field's own docstring for
    why this is genuinely self-healing (not just forward-safe) for any
    state already stuck from before this fix existed."""
    now_ts = now.timestamp()
    if day_key != state.day_key:
        carry = (
            compute_rollover(
                quota_kwh_per_day=quota_kwh_per_day,
                carry_prev_kwh=state.carry_kwh,
                delivered_yesterday_kwh=state.delivered_today_kwh,
                carry_cap_kwh=carry_cap_kwh,
            )
            if quota_kwh_per_day is not None and state.day_key
            else 0.0
        )
        state = replace(
            state,
            delivered_today_kwh=0.0,
            carry_kwh=carry,
            day_key=day_key,
            cost_today=0.0,
        )
    if state.activations_today_day_key != day_key:
        state = replace(state, activations_today=0, activations_today_day_key=day_key)

    is_on = power_kw > on_threshold_kw
    on_since = state.on_since
    off_since = state.off_since
    if is_on and not state.currently_on:
        on_since = now_ts
    elif not is_on and state.currently_on:
        off_since = now_ts

    delivered = state.delivered_today_kwh
    cost_today = state.cost_today
    if state.last_sample_at is not None:
        dt_hours = (now_ts - state.last_sample_at) / 3600.0
        if 0.0 < dt_hours <= MAX_SAMPLE_GAP_HOURS:
            delivered += power_kw * dt_hours
            if import_price_now is not None:
                cost_today += power_kw * dt_hours * import_price_now

    return replace(
        state,
        currently_on=is_on,
        on_since=on_since,
        off_since=off_since,
        delivered_today_kwh=delivered,
        cost_today=cost_today,
        last_sample_at=now_ts,
    )


def decide_commanded_state(
    state: LoadRunState,
    *,
    raw_new_state: bool,
    now: datetime,
    min_hysteresis_seconds: float,
) -> LoadRunState:
    """nimbus issue #484 (Mark's own cited HAEO incident: "a plan
    re-solved every few seconds drove 131 spurious relay states in a
    night"): the relay-chatter guard. `raw_new_state` is what THIS
    solve's own plan says a load should be running right now (its own
    period-0 scheduled power, above/below some on/off threshold) --
    genuinely free to flip every re-solve. What this function returns is
    the PUBLISHED `commanded_state`, which only adopts a disagreeing
    raw_new_state once it has held CONSECUTIVELY for at least
    `min_hysteresis_seconds` -- a debounce, not a rate limit: a raw value
    that flips back to agreeing with the current commanded_state even
    once resets the challenge entirely (this is what makes an
    indifferent load's period-0 decision flipping every single re-solve
    produce zero real published changes, not one every
    min_hysteresis_seconds -- see this module's own tests for the exact
    #484 acceptance scenario, "ten consecutive solves that flip an
    indifferent load's decision produce <= 1 commanded-state change").

    The very first-ever decision (commanded_since is None, i.e. this
    load has never been guarded before) always adopts raw_new_state
    immediately -- there is no prior commitment to protect yet, so an
    artificial startup delay would only be arbitrary, not a real guard
    against anything.

    Returns a full new LoadRunState (only commanded_state/commanded_since/
    pending_state/pending_since change; every other field is carried
    through unmodified) rather than a bare tuple, so a caller can pass
    its result straight to LoadRunStateStore.async_write() the same way
    apply_power_sample()'s own result already does."""
    now_ts = now.timestamp()

    if state.commanded_since is None:
        return replace(
            state,
            commanded_state=raw_new_state,
            commanded_since=now_ts,
            pending_state=None,
            pending_since=None,
        )

    if raw_new_state == state.commanded_state:
        # Not challenging the currently published value -- any
        # in-progress challenge for the OTHER value is now stale.
        if state.pending_state is not None:
            return replace(state, pending_state=None, pending_since=None)
        return state

    if state.pending_state != raw_new_state:
        # A new challenge (first time this specific value has disagreed
        # with commanded_state since the last time they last agreed) --
        # start its own clock, don't touch commanded_state yet.
        return replace(state, pending_state=raw_new_state, pending_since=now_ts)

    # The SAME challenger persisting since pending_since -- has it held
    # consecutively long enough to actually adopt?
    assert state.pending_since is not None  # pending_state matched above
    if now_ts - state.pending_since >= min_hysteresis_seconds:
        return replace(
            state,
            commanded_state=raw_new_state,
            commanded_since=now_ts,
            pending_state=None,
            pending_since=None,
        )
    return state


def command_divergence_seconds(
    state: LoadRunState,
    now_ts: float,
) -> float | None:
    """How long this load's real measured on/off has disagreed with what
    Nimbus commanded, in seconds -- or None when the two agree.

    nimbus issue #875 (Mark Purcell, real household): his HWS sat at 5 W
    standby for 14+ hours while `commanded_state` stayed `true` the whole
    time and nothing ever noticed. Dispatch is edge-triggered by design
    (#484's relay-chatter guard -- see apply_commanded_state_guard()'s own
    gate, which fires only when commanded_state genuinely CHANGES), so a
    device that diverges after the command lands is never corrected and,
    until this, never even reported.

    Both halves of that comparison were already persisted here -- what we
    commanded, and what the power sensor actually measured -- they were
    simply never compared. This is deliberately a PURE function over
    existing state: no new persisted field, no Store schema change, and
    nothing on the dispatch path changes. It only makes a divergence
    that was already visible in the data actually legible.

    The divergence began at the LATER of the two transitions, which is
    the subtle part. Using `commanded_since` alone would over-report a
    device that was already off before the command arrived; using
    `on_since`/`off_since` alone would over-report one that has been off
    for hours while Nimbus also wanted it off. Validated against #875's
    own real timeline before being written: commanded_since 07:20,
    off_since 01:41, observed at 16:25 -> max() gives 07:20 and a
    duration of 9.1 h, matching the "9+ hours straight" in that report.

    Returns None rather than 0.0 when the two agree, so "no divergence"
    and "divergence just started" stay distinguishable -- a consumer
    charting this wants a gap, not a zero line. Also returns None when
    the relevant timestamp has never been set (a load that has not yet
    been commanded or sampled), since "unknown" is not "in agreement".
    """
    if state.commanded_state == state.currently_on:
        return None

    commanded_at = state.commanded_since
    # The device's own last transition INTO its current real state.
    measured_at = state.on_since if state.currently_on else state.off_since
    if commanded_at is None or measured_at is None:
        return None

    began = max(commanded_at, measured_at)
    return max(0.0, now_ts - began)


def activation_allowed(
    state: LoadRunState,
    *,
    max_activations_per_day: int | None,
    day_key: str,
) -> bool:
    """nimbus issue #534 item 3: the daily activation cap ("a cap of 3
    performance activations per 24h", the bridge's own real device-side
    constraint, made configurable per load rather than hard-coded).
    `max_activations_per_day=None` is the default/no-op -- every load with
    no cap configured is always allowed, matching every other optional
    field's convention in this project.

    Reads state.activations_today directly against `day_key` rather than
    calling record_activation() itself, so a caller can check BEFORE
    deciding whether to actually dispatch (dispatch_commanded_state()'s
    own real use) without side effects from the check alone. If
    state.activations_today_day_key doesn't match day_key yet (the state
    hasn't rolled over for today), today's real count is 0 --
    record_activation() below is what actually performs that roll, this
    function only reads.

    nimbus issue #782: compares against activations_today_day_key, NOT
    the general day_key -- see that field's own docstring for why this
    distinction is exactly what makes this self-healing for a state
    already stuck under #770's own real incident, not just safe going
    forward."""
    if max_activations_per_day is None:
        return True
    today_count = (
        state.activations_today if state.activations_today_day_key == day_key else 0
    )
    return today_count < max_activations_per_day


def record_activation(state: LoadRunState, *, day_key: str) -> LoadRunState:
    """Called by dispatch_commanded_state() exactly once per real ON
    command actually issued (never for a command that activation_allowed()
    blocked, and never for an OFF command -- the cap is specifically on
    "performance activations", per #534's own wording). Rolls
    activations_today to 0 first if `day_key` is a new day relative to
    state.day_key.

    nimbus issue #770: this used to be described as "the field's only
    writer" -- no longer true, and that assumption was the real bug.
    apply_power_sample() (called every solve tick for any load with a
    configured power_sensor, far more often than an activation happens)
    now resets activations_today too, in its own rollover branch --
    otherwise it updates state.day_key to today first, and this
    function's own `state.day_key == day_key` check then reads true for
    the rest of the day, silently skipping the reset here. The check/
    reset below stays, as the real fallback for a controllable load with
    NO power_sensor configured (apply_power_sample() is never called for
    one, per _sample_load_run_state()'s own "if power_sensor:" gate) --
    for that case, this remains the only place the roll happens. Unlike
    apply_power_sample(), this intentionally does NOT touch
    delivered_today_kwh/carry_kwh/currently_on -- those roll over on
    their own schedule from real power samples, this is a separate,
    dispatch-time count.

    nimbus issue #782: the reset check/write below now compares/updates
    activations_today_day_key, NOT the general day_key field -- for a
    no-power-sensor load this function is still the ONLY place day_key
    itself changes, so both fields move together here, but gating the
    ACTIVATIONS reset on its own tracked field (rather than the general
    day_key) is what makes this self-healing for a state already stuck
    under #770's own real incident shape, exactly like apply_power_
    sample()'s own equivalent fix -- see activations_today_day_key's own
    docstring."""
    base = (
        state
        if state.activations_today_day_key == day_key
        else replace(
            state,
            activations_today=0,
            day_key=day_key,
            activations_today_day_key=day_key,
        )
    )
    return replace(base, activations_today=base.activations_today + 1)


# nimbus issue #875, household decision 2026-09-15. Defaults for the
# re-affirmation path; both are overridable per load, for the same "each
# load has its own urgency" reason #769 settled.
#
# 15 minutes, not every solve cycle: a heat pump takes minutes to show
# any power draw at all, so a shorter interval would have Nimbus
# shouting at a device that is simply still waking up -- and re-sending
# every cycle is precisely the relay chatter #484's edge-triggering
# exists to prevent. Against a window with hours of slack, 15 minutes
# costs nothing, while the behaviour it replaces cost a real household
# 14 hours of a tank it believed was heating.
DEFAULT_REAFFIRM_AFTER_SECONDS = 15.0 * 60.0
# A backstop, not a tuning knob. If something else is genuinely winning
# control of the device -- the reference household's own SG-Ready bridge
# writes to the same water heater -- then Nimbus re-sending forever is an
# endless silent argument. Giving up after 20 makes it a bounded, legible
# pattern in the log instead. At the default interval that is 5 hours of
# trying, comfortably longer than any single heating window, so it can
# never quit partway through a legitimate run.
DEFAULT_MAX_REAFFIRMS_PER_DAY = 20


def reaffirm_allowed(
    state: LoadRunState,
    *,
    now_ts: float,
    reaffirm_after_seconds: float | None = None,
    max_reaffirms_per_day: int | None = DEFAULT_MAX_REAFFIRMS_PER_DAY,
    day_key: str,
) -> bool:
    """Whether to RE-SEND a command the device is not following.

    nimbus issue #875. Dispatch is edge-triggered -- apply_commanded_
    state_guard() only acts when commanded_state genuinely CHANGES -- so
    once a command lands and the device later stops following it, nothing
    ever repeats the instruction. That is how a real HWS sat at 5 W
    standby for 14+ hours while the dashboard said it was on.

    The household's decision is that Nimbus should repeat itself, and
    that **a re-send must never count against the activations/day cap**
    (#534). A reminder is not a new activation: counting it would burn a
    scarce, physically-meaningful device-side budget on a command already
    given, and the cap would then block the very retry that was needed.
    record_reaffirm() below is therefore a completely separate counter,
    and it deliberately never touches activations_today.

    Two distinct triggers, and the difference matters:

    - **The device diverged.** Wait for the divergence to hold for
      `reaffirm_after_seconds`, and space re-sends by the same interval.
      Nimbus does not know whether re-sending will help -- something else
      may be asserting control -- so it is deliberately unhurried.
    - **The dispatch itself failed** (`last_dispatch_failed`). No wait at
      all. Nimbus knows its own command never went out, so there is no
      relay to chatter and nothing to be cautious about. This is the case
      that used to be invisible: the failed attempt was still persisted
      as commanded, and edge-triggering meant it was never retried.

    The daily cap applies to BOTH, as a backstop against an endless
    argument with whatever else is writing to the device.

    Pure function over existing state, like command_divergence_seconds()
    above -- no I/O, no clock of its own.
    """
    # None means the caller had nothing configured for this load, so the
    # default applies. Kept here rather than resolved by the caller so the
    # default lives beside the behaviour it governs.
    if reaffirm_after_seconds is None:
        reaffirm_after_seconds = DEFAULT_REAFFIRM_AFTER_SECONDS

    # 0 (or negative) disables re-sending for this load entirely --
    # the escape hatch for a device that genuinely must never be
    # commanded twice, restoring exactly the pre-#875 edge-triggered-only
    # behaviour. Checked FIRST, and before the failed-dispatch branch, so
    # 'never re-send this load' means never. Note this cannot be folded
    # into the threshold comparison below: `divergence >= 0` is always
    # true, so a 0 interval would re-send every single solve cycle --
    # the precise opposite of what a household setting 0 intends.
    if reaffirm_after_seconds <= 0:
        return False

    used_today = (
        state.reaffirms_today if state.reaffirms_today_day_key == day_key else 0
    )
    if max_reaffirms_per_day is not None and used_today >= max_reaffirms_per_day:
        return False

    # Nothing was sent -- retry on the next cycle, no threshold.
    if state.last_dispatch_failed:
        return True

    divergence = command_divergence_seconds(state, now_ts)
    if divergence is None or divergence < reaffirm_after_seconds:
        return False

    # Space re-sends by the same interval, so a device that stays
    # diverged is reminded periodically rather than every solve cycle.
    return (
        state.last_reaffirm_at is None
        or (now_ts - state.last_reaffirm_at) >= reaffirm_after_seconds
    )


def record_reaffirm(
    state: LoadRunState, *, now_ts: float, day_key: str
) -> LoadRunState:
    """Count one re-send, and stamp when it happened.

    nimbus issue #875. **This must never touch activations_today.** That
    is not an implementation detail, it is the household's decision: a
    re-send is a reminder of a command already given, not a new
    activation, so #534's device-side cap keeps governing genuine new
    activations only. A test asserts it directly.

    Rolls the counter on a new day using its OWN day-key field, never the
    general one -- the same self-healing shape #782 established for
    activations_today, and for the same reason: a state whose general
    day_key advanced without a reset here stays detectable and corrects
    itself on the next cycle rather than at the next real midnight.
    """
    base = (
        state
        if state.reaffirms_today_day_key == day_key
        else replace(state, reaffirms_today=0, reaffirms_today_day_key=day_key)
    )
    return replace(
        base,
        reaffirms_today=base.reaffirms_today + 1,
        last_reaffirm_at=now_ts,
    )


_SHORTFALL_EPSILON_KWH = 0.01
_TARGET_REACHED_EPSILON_KWH = 0.01
_SHED_EPSILON_KWH = 0.01

# Mirrors const.py's CONTROLLABLE_LOAD_KIND_DEFERRABLE/_SHEDDABLE string
# values without importing const.py -- this module stays free of any
# project-internal import, not just HA ones, so it keeps resolving
# identically under the standalone/cron deployment's own bare-module
# import shape (see this file's own top docstring).
_LOAD_KIND_DEFERRABLE = "deferrable"
_LOAD_KIND_SHEDDABLE = "sheddable"
_LOAD_KIND_THERMAL = "thermal"


@dataclass(frozen=True)
class ScheduleView:
    """nimbus issue #590 (Mark Purcell, real household ask: "I don't know
    if it is scheduled, what time and for how long. how much will it
    cost, what are the forecasts... "): the seven device-page answers
    derived from one load's own already-persisted LoadRunState, computed
    fresh on every read rather than persisted themselves -- unlike
    plan_forecast/plan_target_kwh/etc (#581), which genuinely need to
    survive a restart because they're written once per solve cycle and
    read many times between solves, this view is cheap pure arithmetic
    over fields already in memory, so recomputing it per sensor poll is
    simpler and can't drift from whatever the state store currently
    holds."""

    next_start: datetime | None
    next_end: datetime | None
    planned_duration_h: float | None
    planned_energy_kwh: float | None
    planned_cost: float | None
    delivered_today_kwh: float
    cost_today: float
    target_today_kwh: float | None
    # nimbus issue #615 (Mark Purcell, real household ask: "will it get
    # there today" -- planned_energy_kwh above is only the NEXT block,
    # so read next to target_today_kwh/delivered_today_kwh it answers a
    # different question ("it will only do 0.27 of 2.0") than the one
    # the household is actually asking. Sum, over EVERY remaining
    # scheduled period still today (not just the next contiguous run),
    # of power_kw x hours -- so delivered_today_kwh + planned_today_kwh
    # vs target_today_kwh reads directly as "will it get there."
    planned_today_kwh: float | None
    status: str
    # nimbus issue #591 (third ask, Mark Purcell's own design direction
    # after the first two -- planned_cost/cost_today, v0.94.193 -- shipped):
    # what today's delivered_today_kwh would have cost at the plan's own
    # forecast mean import price, minus what it actually cost (cost_today)
    # -- positive means the deferral saved money, negative means it cost
    # more than "average". Mark's own reasoning for using the FORECAST mean
    # (not a retrospective realized mean): it's knowable at any point in the
    # day and stays consistent with every other plan-relative number this
    # project already publishes (plan_shadow_price_forecast, etc.), rather
    # than introducing a second, retrospective notion of "the day's price"
    # that would make this number jump around for reasons unrelated to the
    # load's own behaviour. None (not 0.0) whenever the caller couldn't
    # supply today_mean_import_price this cycle -- an honest "unknown",
    # same convention as planned_cost.
    cost_avoided_today: float | None


def _find_current_or_next_run(
    forecast: list[dict[str, Any]], *, now: datetime, on_threshold_kw: float
) -> tuple[int, int] | None:
    """Scans `plan_forecast` (already time-ordered, one entry per solved
    period -- see build_time_value_series() above) for the first
    contiguous run of periods above `on_threshold_kw` that is either
    already in progress (its own period start <= now, and either it's
    the last published period or the next one hasn't started yet) or
    still upcoming (period start > now). Returns the run's own
    (start_idx, end_idx) inclusive, or None if nothing in the published
    horizon ever exceeds the threshold (a load that's fully idle for the
    whole forecast -- done, capped, or genuinely has nothing scheduled)."""
    n = len(forecast)
    if n == 0:
        return None
    times = [datetime.fromisoformat(e["time"]) for e in forecast]
    values = [float(e["value"]) for e in forecast]
    start_idx = None
    for i in range(n):
        if values[i] <= on_threshold_kw:
            continue
        period_start = times[i]
        period_end = times[i + 1] if i + 1 < n else None
        active_now = period_start <= now and (period_end is None or now < period_end)
        if active_now or period_start > now:
            start_idx = i
            break
    if start_idx is None:
        return None
    end_idx = start_idx
    while end_idx + 1 < n and values[end_idx + 1] > on_threshold_kw:
        end_idx += 1
    return start_idx, end_idx


def _period_duration_hours(times: list[datetime], i: int) -> float:
    """This tiered grid's own periods aren't a uniform length -- the real
    duration of period i is the gap to period i+1. The very last
    published period has no "next" to measure against; falls back to the
    PRECEDING gap (or 30 minutes if there's only one period total) as the
    best available estimate rather than treating it as zero-length, which
    would silently truncate a run's own final period out of its planned
    duration/energy."""
    if i + 1 < len(times):
        return (times[i + 1] - times[i]).total_seconds() / 3600.0
    if i > 0:
        return (times[i] - times[i - 1]).total_seconds() / 3600.0
    return 0.5


def derive_schedule_view(
    state: LoadRunState,
    *,
    load_kind: str,
    now: datetime,
    on_threshold_kw: float = DEFAULT_ON_THRESHOLD_KW,
    max_activations_per_day: int | None = None,
    tank_current_temperature: float | None = None,
    done_condition_met: bool | None = None,
    today_mean_import_price: float | None = None,
) -> ScheduleView:
    """nimbus issue #590: the seven-entity device-page view, computed
    entirely from what #479/#484/#581 already persist -- no new solver
    plumbing needed. `load_kind` selects which of the deferrable-only
    (plan_target_kwh/plan_shortfall_kwh) vs sheddable-only (plan_nominal_kw)
    fields are meaningful; the other kind's fields are simply None on the
    state already (#581's own convention), so this function never has to
    special-case "field wasn't populated this cycle" beyond that.

    `today_mean_import_price` (nimbus issue #591, third ask): also the
    caller's own job to compute -- the mean of `sensor.nimbus_solver_
    battery_forecast`'s own published `import_price` series across
    today's own periods (Mark Purcell's own specified source), following
    the same "this function never touches hass.states itself" boundary
    `tank_current_temperature`/`done_condition_met` below already
    establish. None (the default) whenever that series isn't available
    yet this cycle -- cost_avoided_today then comes back None too, never
    a fabricated number.

    `tank_current_temperature` is deliberately the CALLER's job to have
    already read (via the exact same _evaluate_done_condition()-style
    current_temperature attribute read solver_writer.py uses for #534's
    own done condition, see that function's own docstring) -- this
    function never touches hass.states itself, keeping it HA-import-free
    like the rest of this module.

    `done_condition_met` (nimbus issue #639, Mark Purcell live
    verification): likewise the caller's own job (via
    done_condition.is_tank_done(), the same "never touch hass.states
    here" reasoning) -- whether the load's own configured done_when
    condition is genuinely true right now, as opposed to merely having
    reached its energy target for the day. Mark's real report: a load
    released on its kWh target showed `"done (tank 52 °C)"` directly
    beside a device-page "done at 60 °C" line, with 52 below 60 -- the
    tank was never actually done, only the target was. None (the
    default, and what every pre-#639 caller still passes) is treated the
    same as False below: without a genuine done_when reading to check
    against, the energy-target-met case can never honestly claim the
    tank itself is done.
    """
    forecast = state.plan_forecast or []
    run = _find_current_or_next_run(forecast, now=now, on_threshold_kw=on_threshold_kw)

    next_start: datetime | None = None
    next_end: datetime | None = None
    planned_duration_h: float | None = None
    planned_energy_kwh: float | None = None
    planned_cost: float | None = None

    if run is not None:
        start_idx, end_idx = run
        times = [datetime.fromisoformat(e["time"]) for e in forecast]
        values = [float(e["value"]) for e in forecast]
        next_start = times[start_idx]
        next_end = times[end_idx + 1] if end_idx + 1 < len(times) else None
        planned_duration_h = sum(
            _period_duration_hours(times, i) for i in range(start_idx, end_idx + 1)
        )
        if load_kind == _LOAD_KIND_DEFERRABLE and state.plan_delivered_kwh_forecast:
            delivered_series = [
                float(e["value"]) for e in state.plan_delivered_kwh_forecast
            ]
            if end_idx < len(delivered_series):
                before = delivered_series[start_idx - 1] if start_idx > 0 else 0.0
                planned_energy_kwh = round(delivered_series[end_idx] - before, 3)
        if planned_energy_kwh is None:
            # Sheddable (no cumulative deadline series to lean on), or a
            # deferrable load whose delivered-kwh series wasn't published
            # this cycle (stale/partial state) -- fall back to integrating
            # the plan's own power values directly over the run.
            planned_energy_kwh = round(
                sum(
                    values[i] * _period_duration_hours(times, i)
                    for i in range(start_idx, end_idx + 1)
                ),
                3,
            )
        # nimbus issue #591: plan_cost_forecast is a per-period series
        # (power_kw * period_hours * that period's own blended
        # import_price -- see solver_writer.py's own construction),
        # aligned one-to-one with plan_forecast, so simply summing it
        # over the same [start_idx, end_idx] run window answers "how
        # much will THIS run cost" without any further price lookup
        # here. None (not 0.0) whenever the series wasn't published this
        # cycle -- an unpriced run is an honest "unknown", never a
        # fabricated free run.
        if state.plan_cost_forecast and end_idx < len(state.plan_cost_forecast):
            cost_series = [float(e["value"]) for e in state.plan_cost_forecast]
            planned_cost = round(sum(cost_series[start_idx : end_idx + 1]), 3)

    # nimbus issue #615: every remaining period still today (not just
    # the next contiguous run above -- a load can have more than one
    # separate scheduled block in the same day), summed the same
    # power_kw x real-period-duration way planned_energy_kwh's own
    # fallback path already does. None (not 0.0) only when there's no
    # published plan at all this cycle -- an honest "not computed", same
    # convention as planned_cost above.
    planned_today_kwh: float | None = None
    if forecast:
        times_all = [datetime.fromisoformat(e["time"]) for e in forecast]
        values_all = [float(e["value"]) for e in forecast]
        today = now.date()
        planned_today_kwh = round(
            sum(
                values_all[i] * _period_duration_hours(times_all, i)
                for i in range(len(forecast))
                if times_all[i] >= now and times_all[i].date() == today
            ),
            3,
        )

    target_today_kwh = (
        state.plan_target_kwh if load_kind == _LOAD_KIND_DEFERRABLE else None
    )

    day_key = now.strftime("%Y-%m-%d")
    # nimbus issue #782: compares against activations_today_day_key, not
    # the general day_key -- see that field's own docstring.
    activations_today = (
        state.activations_today if state.activations_today_day_key == day_key else 0
    )

    status: str
    if state.commanded_state:
        status = "running"
    elif (
        load_kind == _LOAD_KIND_DEFERRABLE
        and state.plan_shortfall_kwh is not None
        and state.plan_shortfall_kwh > _SHORTFALL_EPSILON_KWH
    ):
        status = f"will miss target by {state.plan_shortfall_kwh:.2f} kWh"
    elif (
        max_activations_per_day is not None
        and activations_today >= max_activations_per_day
    ):
        status = f"capped ({activations_today}/{max_activations_per_day})"
    elif (
        target_today_kwh is not None
        and target_today_kwh > 0.0
        and state.delivered_today_kwh >= target_today_kwh - _TARGET_REACHED_EPSILON_KWH
    ):
        # nimbus issue #639: "done (tank X °C)" is only honest when the
        # tank's own done_when condition genuinely fired
        # (done_condition_met is True) -- this whole branch is otherwise
        # reached purely because today's kWh target was met, which can
        # happen well before (or well after) the tank itself reaches its
        # configured done_when threshold. Scoped to exactly the tank-
        # reading case Mark's report showed a real contradiction in; a
        # load with no tank reading at all (no done_entity, or a
        # non-water_heater/climate one) has no "done at X °C" line to
        # contradict, so its wording is unchanged.
        if tank_current_temperature is None:
            status = "done"
        elif done_condition_met:
            status = f"done (tank {tank_current_temperature:.0f} °C)"
        else:
            status = (
                f"target met ({state.delivered_today_kwh:.1f} of "
                f"{target_today_kwh:.1f} kWh, tank "
                f"{tank_current_temperature:.0f} °C)"
            )
    elif load_kind == _LOAD_KIND_THERMAL and state.plan_temperature_forecast:
        # nimbus issue #816 (Mark Purcell, real live finding): this used
        # to read state.plan_temperature_forecast[-1] -- the temperature
        # at the very END of the whole published multi-day horizon, not
        # at the load's own configured deadline. v1's thermal LP has no
        # comfort floor or next-day deadline constraint once the first
        # deadline is met (see solver.elements.ThermalLoadConfig's own
        # docstring), so temperature decays freely for every period past
        # it -- confirmed live: a tank hard-constrained to 45°C and
        # actually sitting at 63°C at its real deadline still reported
        # "tank projected 8°C", read from a point 3+ days later that the
        # hard constraint never protected. The deadline's own period
        # index is the honest point to report -- clamped to the
        # published series' own length, since a plan whose horizon is
        # shorter than the configured deadline (e.g. right after a hub
        # restart) still needs an answer.
        deadline_idx = state.plan_deadline_period
        if deadline_idx is None or deadline_idx >= len(state.plan_temperature_forecast):
            deadline_idx = len(state.plan_temperature_forecast) - 1
        final_entry = state.plan_temperature_forecast[deadline_idx]
        final_temp = float(final_entry["value"])
        final_time = datetime.fromisoformat(str(final_entry["time"]))
        status = f"on track: tank projected {final_temp:.0f} °C by {final_time:%H:%M}"
    elif load_kind == _LOAD_KIND_SHEDDABLE and forecast and state.plan_nominal_kw:
        times_all = [datetime.fromisoformat(e["time"]) for e in forecast]
        values_all = [float(e["value"]) for e in forecast]
        shed_kwh = sum(
            max(0.0, state.plan_nominal_kw - values_all[i])
            * _period_duration_hours(times_all, i)
            for i in range(len(forecast))
            if times_all[i] <= now
        )
        if shed_kwh > _SHED_EPSILON_KWH:
            status = f"shed {shed_kwh:.2f} kWh today"
        elif run is not None:
            status = (
                f"scheduled {next_start:%H:%M}–{next_end:%H:%M}"
                if next_end
                else f"scheduled from {next_start:%H:%M}"
            )
        else:
            status = "outside window"
    elif run is not None:
        status = (
            f"scheduled {next_start:%H:%M}–{next_end:%H:%M}"
            if next_end is not None
            else f"scheduled from {next_start:%H:%M}"
        )
    else:
        status = "outside window"

    # nimbus issue #591 (third ask): cost_avoided_today = (today_mean_
    # import_price - actual_avg_price_paid) * delivered_today_kwh, algebraically
    # simplified to today_mean_import_price * delivered_today_kwh - cost_today
    # -- identical result, but sidesteps a delivered_today_kwh==0 division
    # entirely (both terms are honestly 0.0 in that case, same as cost_today
    # itself already is).
    cost_avoided_today: float | None = None
    if today_mean_import_price is not None:
        cost_avoided_today = round(
            today_mean_import_price * state.delivered_today_kwh - state.cost_today, 3
        )

    return ScheduleView(
        next_start=next_start,
        next_end=next_end,
        planned_duration_h=(
            round(planned_duration_h, 3) if planned_duration_h is not None else None
        ),
        planned_energy_kwh=planned_energy_kwh,
        planned_cost=planned_cost,
        delivered_today_kwh=state.delivered_today_kwh,
        cost_today=round(state.cost_today, 3),
        target_today_kwh=target_today_kwh,
        planned_today_kwh=planned_today_kwh,
        status=status,
        cost_avoided_today=cost_avoided_today,
    )


@dataclass
class LoadRunStateStore:
    """One Store per hub -- every configured Controllable Load's own
    run-state lives in the SAME small JSON file (keyed by subentry_id),
    same reasoning as number.py's own _SharedNumberStore: independent
    per-load Store instances editing the same file would race a
    read-modify-write against each other if two loads are sampled back
    to back. `store` is a real homeassistant.helpers.storage.Store
    instance, passed in by the caller (native mode only -- see this
    module's own top docstring) rather than constructed here, so this
    file never has to import homeassistant.* at module level."""

    store: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def async_read(self, load_key: str) -> LoadRunState:
        try:
            data = await self.store.async_load()
        except Exception:  # noqa: BLE001 -- a corrupt/unreadable store file
            # must never block a solve cycle; this is a durability
            # BACKSTOP (same posture as _SharedNumberStore's own reads),
            # not a required dependency -- a fresh LoadRunState is a
            # perfectly safe "never sampled" starting point.
            return LoadRunState()
        if not data or load_key not in data:
            return LoadRunState()
        try:
            return LoadRunState.from_dict(data[load_key])
        except (TypeError, ValueError, AttributeError):
            # nimbus issue #828: found live writing NimbusLoadRunStateCoordinator's
            # own equivalent parse loop -- a genuinely malformed entry (e.g. a
            # bare string instead of a dict) raises AttributeError inside
            # from_dict()'s own data.get(...) calls, not TypeError/ValueError.
            # Same durability-backstop posture as the async_load() failure
            # above: a fresh LoadRunState is a safe "never sampled" fallback.
            return LoadRunState()

    async def async_write(self, load_key: str, state: LoadRunState) -> None:
        async with self.lock:
            try:
                data = await self.store.async_load() or {}
            except Exception:  # noqa: BLE001 -- same reasoning as async_read
                data = {}
            data[load_key] = state.to_dict()
            await self.store.async_save(data)
