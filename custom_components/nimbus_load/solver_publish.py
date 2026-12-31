"""Publishing for the Solver cycle -- stage 3 of nimbus issue #735.

#735 proposes splitting `solver_writer.py`'s ~1,650-line `main()` into a
real module structure, with `solver_inputs/` for input gathering and
`solver_publish.py` for the publishes. This module is the start of the
latter, created for a reason the issue itself records: the load-input
block that stage 2 wants to extract has an `ha_post_state()` call sitting
*inside* it, so moving that block wholesale would put a publish inside an
inputs module and contradict the very split being built.

Hoisting the publish out first is therefore a prerequisite for stage 2,
not a detour -- and it is stage 3 work that has to happen anyway.

**Why this function takes fifteen explicit parameters rather than a
context object.** They were computed by walking the call's own AST rather
than read off the screen, because every blocker found on #735 so far
(#860, #861, and stage 2's own three traps) was invisible from reading
the code being moved. The list is exactly what the call reads, no more:
passing a bag would hide which of them this publish actually depends on,
which is the one thing this exercise exists to make explicit.

One of them is worth naming. `summed_18_now_kw` is deliberately **absent**
-- the `state` published here is `load_kw[0]` *after* the live cross-check
anchor overwrites it, while `summed_18_now_kw` is a snapshot taken before.
Publishing the snapshot as `state` while `forecast[0].value` used the
overwritten array is nimbus issue **#100**, a real bug found on a real
install. Anything that "simplifies" this signature by reintroducing that
variable reintroduces the bug with it.

See `solver_inputs/__init__.py` for why the `solver_writer` import below
is deferred and by-module; the reasoning is identical and load-bearing.
"""

from __future__ import annotations

# nimbus #1304 (spec 005): needed by publish_plan and its helpers below.
# Stdlib and third-party, never patched, so a direct import is correct --
# the same reasoning the datetime import above states.
import json
import math
import time

# nimbus issue #495: needed by publish_flex_telemetry_record() below, which
# moved here from solver_writer.py. Stdlib only, never patched, so a direct
# import is correct here -- unlike the solver_writer helpers, which go
# through the deferred `sw` accessor for the reason this module's own
# docstring and solver_inputs/__init__.py both set out.
from datetime import UTC, datetime
from typing import Any, cast

import numpy as np
from numpy.typing import ArrayLike, NDArray

# DOWNWARD imports into the solver/ package, which is the lowest layer in
# the nimbus-layers contract -- legal at module scope, no seam needed.
try:
    from .solver import lp, network, shadow_prices
    from .solver.regret import evaluate_realized_cost
except ImportError:  # pragma: no cover - standalone/cron path
    from solver import lp, network, shadow_prices  # type: ignore[no-redef]
    from solver.regret import evaluate_realized_cost  # type: ignore[no-redef]
# nimbus issue #1784: the solar running-low gate's evidence, published in
# solve_diagnostics. A downward import into the solver_inputs layer.
try:
    from .solver_inputs import battery_soc, curtailment, solar_running_low
except ImportError:  # pragma: no cover - standalone/cron path
    from solver_inputs import (  # type: ignore[no-redef]
        battery_soc,
        curtailment,
        solar_running_low,
    )


def _solver_writer():
    """The `solver_writer` module, imported late and by MODULE (never by
    name) -- see `solver_inputs/__init__.py` for the full reasoning on
    both counts, and #861 for the concrete failure that made it
    load-bearing: relocating a function also relocates who its internal
    callers resolve, escaping every `patch.object(solver_writer, ...)` in
    the suite and turning a mocked call into a live HTTP request.

    Dual-mode try/except is the same shape every other project-internal
    import in `solver_writer` already uses: this code is loaded both as
    part of the real package and as a bare top-level module by the test
    harness (tests/_solver_path.py) and the standalone/cron deployment.
    """
    try:
        from . import solver_writer
    except ImportError:  # pragma: no cover - standalone/cron path
        import solver_writer
    return solver_writer


def publish_household_load_total_forecast(
    *,
    cfg,
    grid_times,
    n_periods,
    now,
    load_kw,
    load_lower_kw,
    load_upper_kw,
    live_load_kw,
    whole_house_now_kw,
    load_forecast_entities,
    load_forecast_error,
    load_forecast_warnings,
    load_forecast_source_used,
    load_forecast_coverage_hours,
    failed_load_entities,
):
    """Publish `sensor.nimbus_household_load_total_forecast`.

    Moved verbatim out of `main()` -- the body below is the identical
    call, with only the two module-level names (`ha_post_state`,
    `_cfg_num`) rebound onto the deferred module handle. No value is
    recomputed, no ordering is changed, and in particular the
    `round(load_kw[0], 3)` state read is preserved exactly as it was
    (see this module's docstring for why that specific read matters).
    """
    sw = _solver_writer()

    # nimbus issue #937 -- see the three load_forecast_plus_*_kw keys
    # below for why these exist. Rounded to 3 dp to match every other
    # kW figure this publish emits, including forecast[i].value itself.
    def _lead(hours: float) -> float | None:
        v = sw.nowcast_skill.forecast_value_at_lead_hours(
            grid_times, load_kw, now, hours
        )
        return round(v, 3) if v is not None else None

    lead_1h = _lead(1.0)
    lead_6h = _lead(6.0)
    lead_24h = _lead(24.0)

    sw.ha_post_state(
        "sensor.nimbus_household_load_total_forecast",
        # Real bug found via a real-install health check (nimbus repo
        # #100, Mark Purcell): this sensor's own `state` was using
        # summed_18_now_kw -- a snapshot taken BEFORE the live cross-
        # check anchor above (2607-2614) can overwrite load_kw[0] --
        # while `forecast[0].value` below uses load_kw[0] AFTER that
        # same overwrite. Whenever a household configures the whole-
        # house cross-check sensor, this sensor's own headline `state`
        # and its own `forecast[0].value` would silently disagree --
        # two numbers a reasonable reader assumes are the same thing.
        # `sensor.nimbus_solver_config`'s own load_summed_18_now_kw
        # diagnostic (below) is DELIBERATELY left reading the pre-
        # anchor summed_18_now_kw -- its whole documented purpose is
        # comparing two genuinely independent forecasts, not a
        # forecast against an already-live-corrected value (see that
        # field's own comment). This fix is scoped to just this one
        # sensor's own internal state/forecast consistency.
        round(load_kw[0], 3),
        {
            "unit_of_measurement": "kW",
            "device_class": "power",
            "state_class": "measurement",
            "friendly_name": "Nimbus Household Load Total (Summed)",
            "forecast": [
                {
                    "time": grid_times[i].isoformat(),
                    "value": round(load_kw[i], 3),
                    "lower": round(load_lower_kw[i], 3),
                    "upper": round(load_upper_kw[i], 3),
                }
                for i in range(n_periods)
            ],
            "source_entities": load_forecast_entities,
            "load_forecast_source_used": load_forecast_source_used,
            # This push sensor gets source_sensor and signal_role too (nimbus
            # #187). Its role is "other", as every Load's is: it's a load
            # aggregate. source_sensor is the single load sensor when that path
            # is active, else None, and source_entities above lists the summed
            # circuits.
            "signal_role": "other",
            "source_sensor": cfg["solver_load_forecast_sensor"]
            if not load_forecast_entities
            else None,
            # NEW (2026-08-25, issue #112: "solver horizon 96.3h exceeds
            # subentry forecast horizon 48h") -- the REAL forecast
            # coverage this run's load_kw is backed by, in hours ahead
            # of `now`. None if it couldn't be determined. Compare
            # against horizon_hours (sensor.nimbus_solver_battery_
            # forecast, and the print() line below): whenever this is
            # smaller, every period beyond it is resample_forecast()'s
            # own flat-hold padding, not a real forecast -- see
            # compute_forecast_coverage_hours()'s own docstring.
            "load_forecast_coverage_hours": round(load_forecast_coverage_hours, 1)
            if load_forecast_coverage_hours is not None
            else None,
            "failed_load_entities": failed_load_entities,
            # NEW (2026-08-24, issue #105): entity_id -> the exact real
            # reason each failed_load_entities member was excluded --
            # was previously invisible on the multi-circuit summing
            # path (a bare "unavailable" in the log, nothing on this
            # sensor at all). See sum_load_forecasts()'s own docstring
            # for the full "why this exists" story.
            "load_forecast_warnings": load_forecast_warnings,
            "whole_house_cross_check_now_kw": round(whole_house_now_kw, 3)
            if whole_house_now_kw is not None
            else None,
            # nimbus issue #429: the genuine live meter reading, distinct
            # from whole_house_cross_check_now_kw above (that field is
            # the meter's own FORECAST model, not a live reading -- see
            # this block's own comment further up). None when
            # unconfigured or the read failed, same honest-absence
            # convention as every other optional diagnostic here.
            "whole_house_live_now_kw": round(live_load_kw, 3)
            if live_load_kw is not None
            else None,
            "inverter_self_consumption_kw": sw._cfg_num(
                cfg, "solver_inverter_self_consumption_kw", 0.0
            ),
            # None on success -- the exact human-readable reason on
            # failure, real proposal #2 from nimbus repo issue #66.
            "load_forecast_source_error": load_forecast_error,
            # nimbus issue #937: three scalars that make forecast error
            # as a FUNCTION OF LEAD TIME measurable from ordinary
            # recorder history. The full `forecast` array is
            # unrecorded (#625/#890's 16 KB cap), so today no historical
            # forecast exists at any lead time and #937 has only two
            # points on the curve: one-step-ahead, where the forecaster
            # beats persistence by ~50% on MAE, and day-ahead, where its
            # dispatch value was negative on 11 of 14 real days. The
            # shape between them separates "the model is wrong" from
            # "the recursive multi-step path degrades".
            #
            # Read them back by comparing the value recorded at time T
            # against the REAL load at T + the lead time. Same "recover
            # it from history" approach the household chose for #919 --
            # no new storage, and three floats are nothing against the
            # attribute budget. None beyond the published horizon rather
            # than clamped to the last period.
            "load_forecast_plus_1h_kw": lead_1h,
            "load_forecast_plus_6h_kw": lead_6h,
            "load_forecast_plus_24h_kw": lead_24h,
            "generated_at": now.isoformat(),
        },
    )


# nimbus issue #495 (Signals 6/7 of #489), moved here rather than added to
# solver_writer.py. The size ratchet correctly objected: this is a 64-line
# function and landing it in the god-module would have pushed the over-60
# count 61 -> 62, which is exactly what that gate exists to stop. Splitting
# it to get under the line would have been gaming the metric -- the body is
# ~40 lines and the count is inflated by a nine-parameter keyword-only
# signature and an eleven-line docstring, both of which earn their space.
#
# This module is where a publish belongs (#735 stage 3, #1304), so the fix
# is placement, not surgery. Moved verbatim: every name that resolved in
# solver_writer's namespace is reached as `sw.<name>`, and stripping those
# prefixes back off reproduces the original bytes exactly.
#
# It stays re-exported from solver_writer, so existing call sites and any
# `patch.object(solver_writer, "publish_flex_telemetry_record", ...)` keep
# resolving the identical object.
try:
    from . import flex_telemetry
except ImportError:  # pragma: no cover - standalone/cron path
    import flex_telemetry  # type: ignore[no-redef]
try:
    from . import solver_shared
except ImportError:  # pragma: no cover - standalone/cron path
    import solver_shared  # type: ignore[no-redef]


# nimbus issue #489: the last record actually posted, re-posted unchanged while
# ranging is deferred to the next 5-minute interval (see solver_plan.
# FLEX_RANGING_INTERVAL_SECONDS). It is the same record -- same
# `interval_start_utc`, which is also the sensor state -- so a consumer that
# keys on the interval sees nothing new, and the push sensor does not go
# `unavailable` in the ~300 s between two ranging solves.
_LAST_FLEX_TELEMETRY_POST: dict = {}

# nimbus #1634 step 2: the reason last published for "no record". The state
# is written only when the reason CHANGES, so a long "ranging off" stretch
# costs one recorder row, not one per solve.
_LAST_FLEX_TELEMETRY_NO_RECORD: dict = {}
_LAST_FLEX_CLAMP_WARNED: dict = {}

FLEX_TELEMETRY_NO_RECORD_STATE = "no_record"


def _post_no_record_reason(sw, build, interval: str | None = None) -> None:
    """Publish WHY there is no record, so a consumer can tell "ranging off",
    "no history" and "region not resolved" apart without DEBUG logging.
    `record` is absent from these attributes on purpose: its absence is how
    a consumer already recognises "nothing to push".

    Once per reason and 5-minute interval (nimbus #2133), as a record would
    be: posted once per reason only, the sensor went stale 5 minutes later
    and read `unavailable` for as long as the reason lasted, hiding it."""
    code = getattr(build, "reason_code", None) or "unknown"
    if (
        _LAST_FLEX_TELEMETRY_NO_RECORD.get("reason_code") == code
        and _LAST_FLEX_TELEMETRY_NO_RECORD.get("interval") == interval
    ):
        return
    last = _LAST_FLEX_TELEMETRY_POST.get("state")
    delivered = sw.ha_post_state(
        sw.FLEX_TELEMETRY_ENTITY_ID,
        FLEX_TELEMETRY_NO_RECORD_STATE,
        {
            "friendly_name": "Nimbus Flex Telemetry",
            "reason_code": code,
            "reason": build.reason,
            "last_record_interval": last,
            "generated_at": datetime.now(UTC).astimezone(sw.LOCAL_TZ).isoformat(),
        },
    )
    # nimbus #1634: a post dropped while the entity is mid-setup must not
    # count as published, or every later cycle skips on the same reason
    # and the sensor stays `unknown` until the next restart.
    if delivered is False:
        return
    _LAST_FLEX_TELEMETRY_NO_RECORD.clear()
    _LAST_FLEX_TELEMETRY_NO_RECORD["reason_code"] = code
    _LAST_FLEX_TELEMETRY_NO_RECORD["interval"] = interval


def publish_flex_telemetry_record(
    cfg: dict,
    plan,
    now: datetime,
    *,
    batteries,
    import_price: float,
    export_price: float,
    import_limit_kw: float,
    export_limit_kw: float,
    period_hours: float,
    hold_last: bool = False,
    house_load_kw: float | None = None,
) -> None:
    """Pushes `sensor.nimbus_flex_telemetry` (#495) -- a no-op, reason
    logged at DEBUG, when no valid record can be built.

    The record is nested under ONE `record` attribute rather than spread.
    The schema declares `additionalProperties: false`, so a spread record
    plus the housekeeping attributes HA and this repo both add
    (`friendly_name`, `nimbus_version`, `generated_at`) would not validate
    as read -- a consumer would have to know which keys to strip, and get
    it right again whenever either side adds one. Nested, the thing to POST
    is `attributes.record`, whole. A deliberate, stated departure from
    #495's own "attributes = the full record" wording."""
    sw = _solver_writer()
    # nimbus #1634 step 3: one record per completed 5-minute interval. The
    # solver runs about once a minute; the interval this cycle would build
    # is already published, so there is nothing new to read or post.
    interval = flex_telemetry.format_interval_start(
        flex_telemetry.last_complete_interval_start(now)
    )
    if _LAST_FLEX_TELEMETRY_POST.get("state") == interval:
        return
    try:
        build = sw.build_flex_telemetry_record(
            cfg,
            plan,
            now,
            batteries=batteries,
            import_price=import_price,
            export_price=export_price,
            import_limit_kw=import_limit_kw,
            export_limit_kw=export_limit_kw,
            period_hours=period_hours,
            house_load_kw=house_load_kw,
        )
    except Exception as e:  # noqa: BLE001 - never take the solve down
        solver_shared._LOGGER.warning(
            "Nimbus flex telemetry: record build failed: %s", e
        )
        return
    if build.record is None:
        if hold_last and _LAST_FLEX_TELEMETRY_POST:
            # Ranging deferred, not off -- see _LAST_FLEX_TELEMETRY_POST.
            sw.ha_post_state(
                sw.FLEX_TELEMETRY_ENTITY_ID,
                _LAST_FLEX_TELEMETRY_POST["state"],
                dict(_LAST_FLEX_TELEMETRY_POST["attributes"]),
            )
            return
        solver_shared._LOGGER.debug(
            "Nimbus flex telemetry: no record this cycle -- %s", build.reason
        )
        _post_no_record_reason(sw, build, interval)
        return
    # A clamp usually lasts many intervals (the solar shadow price at dawn,
    # for one). WARNING when the set of clamped fields changes, debug while
    # it stays the same; the record's own `clamped_fields` still names them
    # every interval.
    clamped = tuple(build.clamped_fields)
    if clamped:
        (
            solver_shared._LOGGER.warning
            if _LAST_FLEX_CLAMP_WARNED.get("fields") != clamped
            else solver_shared._LOGGER.debug
        )(
            "Nimbus flex telemetry: field(s) clamped into the schema's own "
            "[%s, %s] $/kWh range: %s (raw inputs: %s)",
            flex_telemetry.PRICE_MIN,
            flex_telemetry.PRICE_MAX,
            ", ".join(clamped),
            # nimbus #2180: the figures before `/hours` and the clamp.
            dict(sw.FLEX_SHADOW_RAW),
        )
    _LAST_FLEX_CLAMP_WARNED["fields"] = clamped
    attributes = {
        "friendly_name": "Nimbus Flex Telemetry",
        "record": build.record,
        # No attribute here shares a NAME with a record field, on
        # purpose: a duplicate would have two places to disagree, and
        # the whole reason the record is nested is that the attribute
        # dict and the record are different objects with different
        # contracts. `schema_version` lives in the record alone.
        "clamped_fields": list(build.clamped_fields),
        # nimbus #1634: `grid_meter` or `plan`, see
        # solver_writer._flex_telemetry_measured.
        "net_import_source": getattr(build, "net_import_source", None),
        "generated_at": datetime.now(UTC).astimezone(sw.LOCAL_TZ).isoformat(),
    }
    state = build.record["interval_start_utc"]
    sw.ha_post_state(sw.FLEX_TELEMETRY_ENTITY_ID, state, attributes)
    _LAST_FLEX_TELEMETRY_POST.clear()
    _LAST_FLEX_TELEMETRY_POST.update(state=state, attributes=dict(attributes))
    _LAST_FLEX_TELEMETRY_NO_RECORD.clear()


# --------------------------------------------------------------------
# nimbus issue #1304 (spec 005, Phase 5 of #1298): publish_plan and its
# thirteen helpers, moved here verbatim from solver_writer.py.
#
# Two qualifications only, both required by spec 005 step 1:
#   _LOGGER.*       -> solver_shared._LOGGER.*  (this module's own
#                      convention, already used by
#                      publish_flex_telemetry_record above)
#   PLAN_STATE_PATH -> sw.PLAN_STATE_PATH
#
# PLAN_STATE_PATH deliberately does NOT move: its primary reader
# load_previous_plan() stays in solver_writer.py (Phase 4's target, not
# this one), and tests/v2/orchestration/test_writer_inputs.py patches it as
# solver_writer.PLAN_STATE_PATH against BOTH functions. A plain
# `from .solver_writer import PLAN_STATE_PATH` binds once at import time
# and would silently break that patch -- nimbus #861's exact failure
# mode. Reaching it through the deferred accessor keeps it working.
# --------------------------------------------------------------------
ENTITY_ID = "sensor.nimbus_solver_battery_forecast"

_PIN_MATCH_TOLERANCE_KW = 0.01

# nimbus #1360: cycles since this process started, carried forward on every
# healthy cycle's `solve_diagnostics`. A failed cycle publishes nothing and
# its warning lives only in a log that is lost at the next restart, and since
# the one-minute cadence a missing history row no longer means a missing
# solve (HA records only changes). The next healthy row after an episode
# therefore shows how many cycles failed in between, whatever the cadence.
# Counts only cycles that reach publish_plan(): an exception earlier in the
# cycle is logged by solver_runtime as "solve cycle failed" and not counted.
# On the standalone path each run is a new process, so both read 1/0 there.
_CYCLE_COUNTS = {"solves_attempted": 0, "solver_failures": 0}
# nimbus #1360 (15 Oct): which failure, and when. The reference household's
# 11-12 Oct episode (41 of 427 cycles failed, 20:45-07:26 AEST, v0.94.448) is
# readable afterwards only as a count: its warnings went with the next
# restart's log. The last failure's HiGHS status and time ride on every later
# healthy row, so the next episode says what it was.
_LAST_FAILURE: dict[str, str | None] = {"raw_status": None, "at": None}

# Consecutive cycles without an optimal plan, for the "Nimbus cannot make a
# plan" Repair (setup_health.KIND_PLAN_FAILING; household, 22 Oct 2026).
# Before, a solver that kept failing showed only in the log and a counter.
# Reset by the next optimal plan.
_FAILED_STREAK: dict[str, object] = {
    "count": 0,
    "since": None,
    "status": None,
    "raw_status": None,
    "causes": None,
}


def failed_streak() -> dict[str, object]:
    """Consecutive non-optimal cycles: count, since (ISO, local), the last
    status ("infeasible", "error", ...) and HiGHS's own reason."""
    return dict(_FAILED_STREAK)


def _note_plan_outcome(plan, now) -> None:
    if plan.status == "optimal":
        _FAILED_STREAK.update(
            count=0, since=None, status=None, raw_status=None, causes=None
        )
        return
    count = int(cast(int | None, _FAILED_STREAK["count"]) or 0) + 1
    _FAILED_STREAK.update(
        count=count,
        since=_FAILED_STREAK["since"] or now.isoformat(),
        status=plan.status,
        raw_status=plan.raw_status,
        # nimbus #2127: the settings named by solver_plan's diagnosis.
        causes=getattr(plan, "infeasible_causes", None),
    )


_LOAD_FORECAST_SOURCE_KEYS = (
    "load_forecast_source_policy",
    "load_forecast_source_selected",
    "load_forecast_persistence_weight",
    "load_forecast_source_reason",
    "load_forecast_source_days_scored",
    "load_forecast_source_days_persistence_won",
    "load_forecast_source_mean_value_add_dollars",
)


def _reserve_shadow_now(plan) -> dict[str, object]:
    """nimbus #1654, option C. Period 0's soft-reserve rows' duals, apart
    from the energy price: `reserve_binding_now` is True when either row
    binds, and `reserve_shadow_price_now` ($/kWh of stored energy, summed
    over batteries) is what one more kWh above the reserve is worth to the
    plan. Both are False / 0.0 with no reserve set."""
    duals = getattr(plan, "duals", None) or {}
    values = [
        float(v)
        for k, v in duals.items()
        if k.startswith(("battery_reserve_floor_", "battery_reserve_draw_"))
        and k.endswith("_0")
    ]
    floor = sum(
        float(v)
        for k, v in duals.items()
        if k.startswith("battery_reserve_floor_") and k.endswith("_0")
    )
    return {
        "reserve_binding_now": any(abs(v) > 1e-9 for v in values),
        "reserve_shadow_price_now": round(abs(floor), 4),
    }


def shadow_price_breakdown(plan) -> tuple[dict[str, object], dict[str, object]]:
    """nimbus #2684: the plan's shadow prices per constraint and per
    battery, as `(live, diagnostics)` for solver_shared.set_publish_extras.

    `live` is the entity attribute `binding_constraints_now`: period 0's
    binding constraints, dearest first, cut to a fixed number of rows so the
    attribute has a ceiling (shadow_prices.published). `diagnostics` is the
    same list uncut and `battery_stored_energy_value`, each battery's value
    of one more stored kWh for every period: about 1 KB a battery on a
    199-period plan, so it never rides on a recorded attribute. All empty on
    a plan that was not solved."""
    rows = list(getattr(plan, "binding_constraints_now", None) or [])
    stored = dict(getattr(plan, "battery_stored_energy_value", None) or {})
    return (
        {"binding_constraints_now": shadow_prices.published(rows)},
        {"binding_constraints_now": rows, "battery_stored_energy_value": stored},
    )


def _risk_aversion_effect_now(
    plan: network.Plan,
    solar_kw: list[float],
    import_price: list[float],
    export_price: list[float],
) -> dict[str, float | None]:
    """Real, live proof the three risk-aversion sliders (Load/Solar,
    Import Price, Export Price -- number.py's own _DESCRIPTIONS) are
    actually reaching the LP, not a UI-only control. 2026-09-07, direct
    household finding: "moved slider, nothing happened" is genuinely
    ambiguous between "the slider/write path is broken" and "the
    mechanism is a correct no-op right now because the underlying
    forecast band has ~zero width this period" -- nothing on any
    dashboard could tell those apart, so the household had no way to
    confirm the mechanism was even wired up correctly.

    Reads plan.effective_solar_kw/effective_import_price/
    effective_export_price (network.py's own _risk_adjusted()/
    _risk_adjusted_one_sided() output, exposed on Plan specifically for
    this) against the raw forecast/price arrays this SAME solve was fed
    -- period 0 only, "right now" being the only period a household
    looking at a live dashboard actually cares about. A nonzero
    raw-vs-effective gap is direct, physical proof the slider is having
    an effect this cycle; a zero gap at a nonzero slider value is
    equally real proof the band is currently zero-width, not that
    anything is broken.

    Returns every value None (not 0.0 -- a real gap of zero and "no
    data to compare" must stay distinguishable) whenever plan wasn't
    optimal or is a bare Plan() built without these fields (every
    existing test that constructs Plan directly, pre-2026-09-07).
    """
    if not plan.is_optimal or plan.effective_solar_kw.size == 0:
        return {
            "solar_risk_effect_now_kw": None,
            "import_price_risk_effect_now": None,
            "export_price_risk_effect_now": None,
        }
    return {
        "solar_risk_effect_now_kw": round(
            float(solar_kw[0]) - float(plan.effective_solar_kw[0]), 3
        ),
        "import_price_risk_effect_now": round(
            float(plan.effective_import_price[0]) - float(import_price[0]), 4
        ),
        "export_price_risk_effect_now": round(
            float(export_price[0]) - float(plan.effective_export_price[0]), 4
        ),
    }


def resolve_fixed_export_charge_clamp(
    fixed_export_kw: NDArray[np.float64] | None,
    *,
    gated_charge_kw: NDArray[np.float64],
    aggregate_charge_kw: NDArray[np.float64],
    discharge_kw: NDArray[np.float64],
    grid_import_kw: NDArray[np.float64],
) -> tuple[
    NDArray[np.float64], NDArray[np.float64], NDArray[np.float64], NDArray[np.bool_]
]:
    """The P2P fixed-export charge backstop, as a pure function.

    Returns `(net_battery, charge_kw, grid_import_kw, violation_mask)`.

    Extracted 2026-09-15 for nimbus issue #923 -- same precedent as
    compute_binding_constraint_label() above, and for the same reason:
    this code had no test of its own, and it does not merely warn. It
    rewrites three published quantities, so a wrong premise here
    silently publishes wrong numbers rather than failing loudly.

    **`gated_charge_kw` must be the charge array of the battery the
    LP gate was actually applied to, not the fleet total.** network.py
    bounds charging during a commitment with

        charging_ub_during_fixed_window(t, grid, b.max_charge_kw)
        if b_idx == 0 else b.max_charge_kw

    -- a hard `ub=0` for battery 0 only. Every battery participant
    (#467: a second inverter, an EV) keeps its ordinary ceiling and may
    legitimately charge inside a committed window; `grid_export` is
    pinned there, so such a charge draws from solar or import rather
    than from committed export.

    `Plan.battery_charge_kw` is the documented SUMMED AGGREGATE across
    all of them. Comparing that aggregate against a per-battery bound is
    what #923 was: on a multi-battery install a participant's legal
    charge read as an impossible solve, and the clamp then erased it
    from the published plan and understated grid import by the same
    amount, every period of every committed window. The check was right
    when written (2026-08-22, one battery, aggregate == battery 0);
    #467 changed what the aggregate means and this was not revisited.

    Only the gated battery's own charge is removed. A participant's
    charge in the same period is real and survives into every published
    figure.
    """
    net_battery: NDArray[np.float64] = (discharge_kw - aggregate_charge_kw).astype(
        np.float64
    )
    no_violation: NDArray[np.bool_] = np.zeros(net_battery.shape, dtype=np.bool_)
    if fixed_export_kw is None:
        return net_battery, aggregate_charge_kw, grid_import_kw, no_violation

    violation = (~np.isnan(fixed_export_kw)) & (gated_charge_kw > 0.05)
    if not violation.any():
        return net_battery, aggregate_charge_kw, grid_import_kw, no_violation

    kept_charge_kw = np.maximum(0.0, aggregate_charge_kw - gated_charge_kw)
    return (
        np.where(violation, discharge_kw - kept_charge_kw, net_battery),
        np.where(violation, kept_charge_kw, aggregate_charge_kw),
        np.where(
            violation,
            np.maximum(0.0, grid_import_kw - gated_charge_kw),
            grid_import_kw,
        ),
        violation,
    )


def compute_binding_constraint_label(
    plan: network.Plan,
    export_limit_kw: float,
    import_limit_kw: float,
    max_charge_kw: float,
    max_discharge_kw: float,
    period_0_hours: float,
    fixed_export_kw_now: float | None = None,
) -> tuple[str, float | None]:
    """ "What's binding RIGHT NOW (period 0)" -- Mark Purcell's audit item
    #3 (2026-08-18), deliberately a SMALL summary rather than the raw
    plan.duals/reduced_costs dicts (those can hold thousands of entries
    at real 365-period production scale, real risk of blowing past HA's
    16384-byte recorder attribute limit -- a repeatedly-hit constraint
    elsewhere in this project's own history).

    Extracted as its own standalone, directly-testable function
    (2026-08-24) -- same precedent as resolve_max_discharge_kw() above --
    specifically because of the real bug this exact refactor was built
    to fix and now has real unit-test coverage for, not just source-
    inspection:

    2026-08-24 fix (Mark Purcell, nimbus #125/#133, real repro): a
    nonzero reduced cost on e.g. battery_discharge_0 used to be labelled
    "Battery max discharge power" UNCONDITIONALLY -- but a real, nonzero
    LP reduced cost fires whenever a variable is pinned at EITHER of its
    own bounds, not only its upper/capacity bound (a core LP optimality
    property: a non-basic variable's reduced cost is only ever nonzero
    when it's sitting exactly at a bound -- lower OR upper). Mark's own
    plan showed the battery CHARGING at period 0 (not discharging at
    all) while this label still reported "Battery max discharge power"
    -- the true story was battery_discharge_0 pinned at its LOWER bound
    (0, a genuine "not economical to discharge right now" decision), not
    the 24kW ceiling his own config actually set (confirmed separately,
    by direct source read, that max_discharge_kw is applied UNSCALED as
    the LP variable's own upper bound -- `ub=battery.max_discharge_kw`
    at network.py's battery_discharge_{t} construction, no efficiency/
    SoC derating on the bound itself -- ruling out both of Mark's own
    suggested "second override path" hypotheses: a second hardcoded
    entity slug, confirmed absent via a repo-wide grep for "logger_";
    and SoC/efficiency scaling of the bound, confirmed absent by reading
    network.py's own variable construction directly).

    Genuinely ambiguous from the OLD label alone which of these two,
    very different real stories was true. Now disambiguated by checking
    the variable's own real SOLVED value (plan.battery_discharge_kw[0],
    etc.) against its two real bounds: only the genuine "pinned at the
    real ceiling" case keeps the original 4 label strings (byte-
    identical, no compatibility break for anyone already reading this
    field for THAT case); the "pinned at zero" case gets its own new,
    distinct, honest label instead of silently reusing the ceiling
    wording it was never actually describing.

    Returns (label, shadow_price_per_kwh) -- shadow_price is None only
    when nothing is currently binding (label == "Nothing currently
    binding"), matching this function's one and only caller's own
    existing external contract (the pushed sensor attribute shape).

    nimbus issue #662 (Mark Purcell): `period_0_hours` -- these 4
    variables' own LP objective coefficients are all scaled by period 0's
    own duration (`p.set_cost(grid_import[0], effective_import_price[0]
    * hours[0])`, same construction #662 itself diagnosed for the
    power_balance_t0 ROW dual), so each one's own raw reduced cost comes
    out in "$ per kW of bound," carrying the identical implicit
    `x hours[0]` factor -- dividing by it recovers the true $/kWh
    marginal value, the EXACT SAME correction `forced_import_cost`
    already applies (`reduced_costs[...] / hours[t]`, network.py). Found
    via the same #662 audit, same file, same mechanism -- not previously
    reported, but the identical bug class Mark's own issue names.
    """
    # The LP names each battery's variables `battery_charge_<name>_<t>`
    # (network.py); the primary (home) battery is `plan.batteries[0]`, and its
    # own arrays are compared with its own limits. A plan with no per-battery
    # list (a bare test stand-in) keeps the old unnamed keys.
    _primary = (getattr(plan, "batteries", None) or [None])[0]
    if _primary is not None:
        _charge_key = f"battery_charge_{_primary.name}_0"
        _discharge_key = f"battery_discharge_{_primary.name}_0"
        _charge_kw, _discharge_kw = _primary.charge_kw, _primary.discharge_kw
    else:
        _charge_key, _discharge_key = "battery_charge_0", "battery_discharge_0"
        _charge_kw, _discharge_kw = plan.battery_charge_kw, plan.battery_discharge_kw
    _BINDING_FAMILIES = {
        # key: (exact original ceiling label, short name for the "at
        # zero" case, real solved-value array, real configured limit)
        "grid_export_0": (
            "Grid export limit",
            "Grid export",
            plan.grid_export_kw,
            export_limit_kw,
        ),
        "grid_import_0": (
            "Grid import limit",
            "Grid import",
            plan.grid_import_kw,
            import_limit_kw,
        ),
        _charge_key: (
            "Battery max charge power",
            "Battery charge",
            _charge_kw,
            max_charge_kw,
        ),
        _discharge_key: (
            "Battery max discharge power",
            "Battery discharge",
            _discharge_kw,
            max_discharge_kw,
        ),
    }
    binding_now = None
    binding_now_value_per_kwh = None
    for var_key, (
        ceiling_label,
        short_name,
        values,
        limit_kw,
    ) in _BINDING_FAMILIES.items():
        val = plan.reduced_costs.get(var_key, 0.0)
        if abs(val) > 1e-6 and (
            binding_now_value_per_kwh is None
            or abs(val) > abs(binding_now_value_per_kwh)
        ):
            solved_value = float(values[0])
            if limit_kw > 1e-9 and solved_value >= limit_kw - 1e-6:
                # Genuinely at the real ceiling -- exact original wording,
                # byte-identical, no compatibility break for anyone
                # already reading this field for this specific case.
                binding_now = ceiling_label
            elif (
                var_key == "grid_export_0"
                and fixed_export_kw_now is not None
                and not math.isnan(fixed_export_kw_now)
                and abs(solved_value - float(fixed_export_kw_now))
                <= _PIN_MATCH_TOLERANCE_KW
            ):
                # nimbus issue #921: a THIRD bound this variable really
                # has, and the only one not in _BINDING_FAMILIES above.
                # p2p_export.grid_export_bounds() pins grid_export[t] to
                # lb == ub == the committed rate for every period under a
                # real P2P export commitment -- so the variable is at a
                # bound (nonzero reduced cost, exactly as LP optimality
                # says) at a value that is neither 0 nor export_limit_kw.
                # Before this branch existed that landed in the "shouldn't
                # happen" case below and told a correctly-configured P2P
                # household its solver was confused, every period of every
                # evening block -- the hours where the most money moves
                # and where someone is most likely to be reading this
                # field to understand the plan.
                #
                # The tolerance is the whole point of this second pass.
                # v0.94.324 shipped this branch testing `abs(solved -
                # pin) <= 1e-6` and, on the very install it was written
                # for, it never fired: the attribute still published
                # "12.00 kW (unexpected ...)" with a 12.0 kW commitment
                # genuinely in force that period. A small synthetic LP
                # returns a pinned variable at exactly its bound (checked
                # directly: delta 0.000e+00), which is what made 1e-6
                # look safe -- and that does not generalise to one
                # variable out of a ~12,000-column two-phase MIP.
                #
                # Still two-sided, deliberately. A value well BELOW the
                # commitment is as impossible as one well above it, since
                # grid_export_bounds() returns (pin, pin); and #694's
                # price-spike override, which relaxes the bounds to (pin,
                # export_limit_kw) at t=0, is exactly a case where export
                # rises above the commitment and must NOT be reported as
                # pinned. Both are real states worth surfacing, so the
                # test is "within a real tolerance of the pin", not "at
                # or below it".
                #
                # Reports the COMMITMENT, not the solved value: the
                # commitment is the exact configured number the household
                # recognises, and the solved value is the same quantity
                # plus whatever the solver's own residual is.
                binding_now = (
                    f"{short_name} pinned at {float(fixed_export_kw_now):.2f} kW "
                    "by P2P export commitment"
                )
            elif solved_value <= 1e-6:
                # Pinned at zero -- a real "not worth it right now"
                # economic decision, NOT a capacity constraint. Distinct
                # from the ceiling case on purpose (see docstring above).
                #
                # nimbus issue #951 (Mark Purcell, 48-hour IV&V #950):
                # this branch used to sit ABOVE the P2P-pin branch, which
                # left a residual of the exact bug class #921 was filed to
                # fix. `fetch_p2p_fixed_export_kw()` deliberately pins
                # export to 0.0 for `solver_post_window_self_consume_hours`
                # after midnight on any block configured with end_hour=24,
                # matching the real automation's own self-consume window --
                # so 0.0 is a genuine, reachable COMMITMENT, not an absence
                # of one. Evaluated first, it intercepted that case and
                # told a correctly-configured P2P household its solver saw
                # no economic reason to export, during hours when export
                # was in fact deterministically forbidden.
                #
                # Safe to demote below the pin branch, and this is the part
                # worth not re-deriving: a period with NO commitment never
                # reaches here carrying 0.0. `fetch_p2p_fixed_export_kw()`
                # returns None when no block is configured at all, and
                # defaults an unmatched period to float("nan") -- both of
                # which the pin branch's own guards reject. 0.0 appears
                # only for the real post-midnight pin, so hoisting the pin
                # check cannot relabel a genuine "not economical" period.
                binding_now = f"{short_name} at zero (not economical right now)"
            else:
                # Shouldn't happen for a variable with a genuinely
                # nonzero reduced cost (LP optimality: only ever nonzero
                # exactly at a bound) -- represented honestly rather
                # than assumed, matching this module's own "never paper
                # over an unexpected state" convention.
                #
                # The LP-optimality reasoning above is sound; what makes
                # this branch reachable is the unstated assumption that
                # 0 and limit_kw are a variable's ONLY bounds. #921 found
                # one that isn't (the P2P export pin, handled directly
                # above). Anything still landing here is a bound nothing
                # in this function models -- which is worth saying loudly
                # rather than smoothing over, so keep this branch.
                #
                # It now names this period's own P2P commitment when there
                # is one. v0.94.324's branch above failed silently on the
                # exact install it was written for, and the message it
                # fell through to gave no way to tell "no commitment this
                # period" from "a commitment the comparison rejected".
                # Carrying the number makes the next misfire diagnosable
                # from the published attribute alone.
                # Only on grid export -- the commitment bounds that one
                # variable, and naming it beside a battery's own binding
                # constraint would be a non-sequitur.
                _pin_note = (
                    f", P2P commitment {float(fixed_export_kw_now):.2f} kW"
                    if var_key == "grid_export_0"
                    and fixed_export_kw_now is not None
                    and not math.isnan(fixed_export_kw_now)
                    else ""
                )
                binding_now = (
                    f"{short_name} at {solved_value:.2f} kW "
                    f"(unexpected -- neither its 0 nor {limit_kw:.2f} kW bound"
                    f"{_pin_note})"
                )
            binding_now_value_per_kwh = round(val / period_0_hours, 4)
    if binding_now is None:
        binding_now = "Nothing currently binding"
    return binding_now, binding_now_value_per_kwh


def compute_cost_breakdown_by_day(
    *,
    days: list[str],
    net_costs: list[float],
    battery_charge_kw: NDArray[np.float64],
    battery_discharge_kw: NDArray[np.float64],
    period_hours: NDArray[np.float64],
    charge_cost: float,
    degradation_cost_per_kwh: float,
    discharge_cost_arr: NDArray[np.float64],
    breakdown: dict[str, float],
) -> dict[str, dict[str, float]]:
    """`breakdown` (compute_cost_breakdown()'s whole-plan total) split by
    local day (nimbus #1704, household 11 Oct 2026: "every plan-ahead figure
    must be split per day").

    `days[i]` is period i's local date. Grid net, charge and discharge fees
    and battery wear are summed per period, by the same formulas as the
    whole-plan figures. The terms that have no per-period value -- the
    terminal-value credit, the SoC and import-excess penalties -- belong to
    the plan's last day, where the plan ends. So the days add up to the
    whole-plan figure exactly; a test pins it.
    """
    out: dict[str, dict[str, float]] = {}
    for i, day in enumerate(days):
        h = float(period_hours[i])
        ch = float(battery_charge_kw[i]) * h
        dis = float(battery_discharge_kw[i]) * h
        row = out.setdefault(
            day,
            {
                "grid_net": 0.0,
                "charge_fee": 0.0,
                "discharge_fee": 0.0,
                "degradation": 0.0,
                "end_of_plan": 0.0,
            },
        )
        row["grid_net"] += float(net_costs[i])
        row["charge_fee"] += charge_cost * ch
        row["discharge_fee"] += float(discharge_cost_arr[i]) * dis
        row["degradation"] += degradation_cost_per_kwh * (ch + dis)
    if out:
        last = out[days[-1]]
        last["end_of_plan"] = (
            float(breakdown.get("terminal_value_credit", 0.0))
            + float(breakdown.get("soc_penalty", 0.0))
            + float(breakdown.get("grid_import_excess_penalty", 0.0))
        )
    for row in out.values():
        row["plan_cost"] = sum(row.values())
        for key in row:
            row[key] = round(row[key], 4)
    return out


def compute_cost_breakdown(
    net_costs: list[float],
    total_cost: float | None,
    degradation_cost_per_kwh: float,
    total_throughput_kwh: float,
    charge_cost: float,
    total_charge_kwh: float,
    discharge_cost_arr: NDArray[np.float64],
    battery_discharge_kw: NDArray[np.float64],
    period_hours: NDArray[np.float64],
    soc_penalty_cost: float = 0.0,
    grid_import_excess_penalty_cost: float = 0.0,
) -> dict[str, float]:
    """Named cost-component breakdown for the solver diagnostics dump
    (2026-08-25, nimbus issue #149 -- Mark Purcell's own executable
    reconciliation tests, run against both the v0.80 and v0.81.0 dumps:
    `total_cost` could not be reconstructed from anything else in the
    dump, off by exactly degradation+charge_fee+discharge_fee minus the
    #144 terminal-value credit).

    Extracted as its own standalone, directly-testable function (2026-08-25)
    -- same precedent as compute_binding_constraint_label() above.

    `grid_net` sums the caller's own already-computed per-period net_cost
    values (grid-only cash flow -- see that field's own comment at its
    construction site) rather than re-deriving effective/risk-adjusted
    prices a second time here -- guarantees this figure matches what the
    LP actually saw on the grid side, not an approximation of it.

    `degradation`/`charge_fee`/`discharge_fee` mirror network.py's own LP
    cost coefficients exactly: degradation_cost_per_kwh is applied
    additively to BOTH the charge and discharge legs (see build_plan's own
    "(charge_cost_arr[t] + battery.degradation_cost_per_kwh)" comment), so
    its total here is degradation_cost_per_kwh * total_throughput_kwh;
    discharge_fee sums discharge_cost_arr[t] per period rather than
    multiplying by a flat scalar, since a real household's own LocalVolts
    schedule (battery_discharge_cost_rate) makes it hour-varying, not a
    constant -- charge_cost IS a flat scalar in every branch that builds
    it, so charge_fee is the cheaper flat multiplication.

    `soc_penalty` (nimbus issue #781) is Plan.soc_penalty_cost passed
    straight through -- the real dollar total of every battery's own soft
    min/max-SoC violation penalty, computed directly from the same solved
    underfill/overfill variables and rate network.py's own build_plan()
    already used to cost them. Broken out as its OWN explicit term
    (not left inside the residual below) because it is deliberately
    LARGE ("dominant by construction," a bare $/kWh on the state
    violation applied every period, not scaled by hours[t]) and, before
    this field existed, had no explicit line item anywhere: a household's
    own real 3-battery solve showed a $1678 `terminal_value_credit` that
    was actually almost entirely this penalty (real batteries genuinely
    sitting below their configured floor), misrepresented as if it were
    salvage/terminal value earned rather than a "your battery is below
    its safety floor" warning sign.

    `grid_import_excess_penalty` (nimbus issue #788) is Plan.
    grid_import_excess_penalty_cost passed straight through -- the real
    dollar markup of network.py's own `import_excess_penalty_rate` on
    whatever grid_import_excess volume this cycle's release valve
    (nimbus issue #390) actually used. Broken out as its OWN explicit
    term for the identical reason soc_penalty was (#781): `grid_net`
    above only ever prices the COMBINED grid_import_kw (which already
    folds grid_import_excess_kw in) at the plain effective_import_price
    rate -- the penalty markup itself had no explicit line item anywhere
    before this field existed, so it fell entirely into the residual
    below, misrepresenting a real "the LP had to blow the configured
    import cap to stay feasible" warning sign as if it were terminal
    value/salvage credit. 0.0 (a genuine no-op) whenever the release
    valve was never needed this cycle, the common case.

    `terminal_value_credit` is deliberately the RESIDUAL (total_cost minus
    the six terms above, `soc_penalty` and `grid_import_excess_penalty`
    now included), not a re-implementation of
    terminal_value_breakpoints_for()'s own piecewise segment math in a
    second place -- residual-by-construction means this always reconciles
    exactly (Mark's own test #2: grid_net + degradation + charge_fee +
    discharge_fee + soc_penalty + grid_import_excess_penalty +
    terminal_value_credit == total_cost), and its value already IS what
    an operator wants to see (the real terminal-value/salvage credit's
    total economic effect, whatever combination of checkpoints produced
    it), without a second implementation that could silently drift from
    the LP's own real one over time.
    """
    grid_net_cost = sum(net_costs)
    degradation_cost = degradation_cost_per_kwh * total_throughput_kwh
    charge_fee_cost = charge_cost * total_charge_kwh
    discharge_fee_cost = sum(
        float(discharge_cost_arr[i])
        * float(battery_discharge_kw[i])
        * float(period_hours[i])
        for i in range(len(battery_discharge_kw))
    )
    terminal_value_credit = (total_cost or 0.0) - (
        grid_net_cost
        + degradation_cost
        + charge_fee_cost
        + discharge_fee_cost
        + soc_penalty_cost
        + grid_import_excess_penalty_cost
    )
    return {
        "grid_net": round(grid_net_cost, 4),
        "degradation": round(degradation_cost, 4),
        "charge_fee": round(charge_fee_cost, 4),
        "discharge_fee": round(discharge_fee_cost, 4),
        "soc_penalty": round(soc_penalty_cost, 4),
        "grid_import_excess_penalty": round(grid_import_excess_penalty_cost, 4),
        "terminal_value_credit": round(terminal_value_credit, 4),
    }


def periods_within_hours(period_hours: NDArray[np.float64], hours: float) -> int:
    """nimbus issue #630: the number of leading periods (from "now")
    whose cumulative duration is at most `hours` -- e.g. how many of a
    tiered grid's own periods fall inside the next 24 real hours, used
    to slice compute_cost_band()'s own inputs down to a shorter-horizon
    band. Always at least 1, so a grid whose very first period alone
    already exceeds `hours` (a coarse, late-horizon-only grid, or a
    pathological single-period plan) still gets a real, non-empty
    slice rather than an empty array."""
    cum = np.cumsum(period_hours)
    return max(1, int(np.searchsorted(cum, hours, side="right")))


def compute_cost_band(
    *,
    period_hours: NDArray[np.float64],
    load_lower_kw: NDArray[np.float64],
    load_upper_kw: NDArray[np.float64],
    solar_kw: NDArray[np.float64],
    import_price: NDArray[np.float64],
    export_price: NDArray[np.float64],
    charge_committed_kw: NDArray[np.float64],
    discharge_committed_kw: NDArray[np.float64],
    charge_cost: float,
    discharge_cost_arr: NDArray[np.float64],
    final_soc_kwh: float,
    salvage_value: float,
    import_limit_kw: float,
    export_limit_kw: float,
    bonus_credit: float = 0.0,
) -> dict[str, float] | None:
    """Cost-band diagnostic (2026-08-25, nimbus issue #147: "the load
    forecast's own uncertainty band is up to 8x the total cost being
    optimised, and the LP never sees it") -- re-costs the COMMITTED
    dispatch (this solve's own real charge/discharge decisions, held
    fixed) against the load forecast's own stated lower/upper
    confidence bounds instead of its point value, via
    evaluate_realized_cost() (regret.py) -- the same "hold dispatch
    fixed, recompute the real balance" technique compute_quality_
    report()'s own J_ach already uses, just swapping which load series
    it's evaluated against. Needs no LP change -- the LP already ran;
    this is read-only post-hoc analysis on its output.

    Deliberately prices export at the plain base export_price only, no
    P2P bonus term -- the SAME residual-only convention compute_
    quality_report()'s own J_ref/J_ach split already uses (see that
    module's docstring for why): evaluate_realized_cost() has no
    concept of GridConfig's own two-tier bonus mechanic, and a bonus-
    aware band would need real settled bonus $, not something
    available for a still-open future plan. This makes the returned
    band a real, honest LOWER BOUND on the true swing, not the full
    picture -- callers should surface that caveat alongside the field,
    not treat it as the complete answer.

    nimbus #1704 (household, 11 Oct 2026): that left the band on a
    different basis from the plan cost it is drawn around. On the reference
    household's P2P plan the band read -35.42 .. -26.09 while the plan cost
    was -82.26 -- about $47 of P2P bonus missing -- so the dashboard drew
    the plan line below its own best case. `bonus_credit` is the plan's own
    P2P bonus over the band's window (bonus price x committed bonus kW x
    hours). The dispatch is held fixed, so that credit is the same at either
    load bound and is subtracted from both: the band and the plan cost are
    then on one basis. The bounds are also returned in order, since with a
    negative import price more load can cost less.

    Returns {"lower", "upper", "width"} (all $, "width" = upper -
    lower), or None if the re-costing itself fails for any reason --
    this is a read-only diagnostic and must never break the real solve
    it's reporting on.
    """
    try:
        lower_cost = evaluate_realized_cost(
            hours=period_hours,
            load_real_kw=np.asarray(load_lower_kw),
            solar_real_kw=np.asarray(solar_kw),
            import_price_real=np.asarray(import_price),
            export_price_real=np.asarray(export_price),
            charge_committed_kw=charge_committed_kw,
            discharge_committed_kw=discharge_committed_kw,
            charge_cost=charge_cost,
            discharge_cost=discharge_cost_arr,
            final_soc_kwh=final_soc_kwh,
            salvage_value=salvage_value,
            grid_import_limit_kw=import_limit_kw,
            grid_export_limit_kw=export_limit_kw,
        ).total_cost
        upper_cost = evaluate_realized_cost(
            hours=period_hours,
            load_real_kw=np.asarray(load_upper_kw),
            solar_real_kw=np.asarray(solar_kw),
            import_price_real=np.asarray(import_price),
            export_price_real=np.asarray(export_price),
            charge_committed_kw=charge_committed_kw,
            discharge_committed_kw=discharge_committed_kw,
            charge_cost=charge_cost,
            discharge_cost=discharge_cost_arr,
            final_soc_kwh=final_soc_kwh,
            salvage_value=salvage_value,
            grid_import_limit_kw=import_limit_kw,
            grid_export_limit_kw=export_limit_kw,
        ).total_cost
    except Exception:  # noqa: BLE001 -- exc_info logged below; ruff's logger-objects can't trace _LOGGER through this file's dual-mode try/except import (nimbus issue #1301)
        # nimbus issue #363 (Mark Purcell, codebase review): swallow stays
        # (this is a read-only, best-effort diagnostic re-costing, never
        # worth breaking the real solve over), but now with a breadcrumb.
        solver_shared._LOGGER.debug(
            "Nimbus Solver: compute_cost_band failed", exc_info=True
        )
        return None
    lower_cost, upper_cost = sorted(
        (lower_cost - bonus_credit, upper_cost - bonus_credit)
    )
    return {
        "lower": round(lower_cost, 4),
        "upper": round(upper_cost, 4),
        "width": round(upper_cost - lower_cost, 4),
    }


def save_plan_state(
    plan: network.Plan, period_hours_arr: list[float], period_start: datetime
) -> None:
    """Persist this solve's own dispatch arrays for the NEXT run's
    load_previous_plan() to pick up. Best-effort -- a failure here
    should never take down an otherwise-successful solve."""
    sw = _solver_writer()
    try:
        with open(sw.PLAN_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "status": plan.status,
                    "period_start": period_start.isoformat(),
                    "period_hours": list(period_hours_arr),
                    "battery_charge_kw": plan.battery_charge_kw.tolist(),
                    "battery_discharge_kw": plan.battery_discharge_kw.tolist(),
                    "grid_import_kw": plan.grid_import_kw.tolist(),
                    "grid_export_kw": plan.grid_export_kw.tolist(),
                    # nimbus issue #467: this writer only ever solves one
                    # real battery ("home", see battery_cfg's own
                    # comment above) -- persisting its own name alongside
                    # the (already single-battery) aggregate arrays above
                    # is enough for load_previous_plan() to reconstruct a
                    # real Plan.batteries entry that keeps per-participant
                    # cross-solve stability (network.py's own #467
                    # plumbing) working across a restart, not just the
                    # pre-#467 aggregate-only continuity.
                    "battery_name": plan.batteries[0].name
                    if plan.batteries
                    else "home",
                    # Every battery's own plan by name, cars included (13 Dec
                    # 2026). The arrays above are the SUM over all of them
                    # (Plan.battery_charge_kw), so with a car the next solve
                    # read home + car as the home battery's previous plan and
                    # never knew the car at all: the cars' keep rule
                    # (solver_plan.period0_participant_hysteresis, #2794) had
                    # nothing to compare with.
                    "batteries": [
                        {
                            "name": b.name,
                            "charge_kw": [float(x) for x in b.charge_kw],
                            "discharge_kw": [float(x) for x in b.discharge_kw],
                        }
                        for b in plan.batteries
                    ],
                },
                f,
            )
    except OSError as e:
        solver_shared._LOGGER.warning(
            "Nimbus Solver: could not save plan state (%s) -- next run will "
            "solve without stability continuity",
            e,
        )


# nimbus #1654 (Mark Purcell, 16 Oct 2026): "IF grid is 0W, then
# self-consume is correct. If battery is 0W, but grid <> 0 W then
# self-consume is incorrect and should be hold or preserve command."
# Both thresholds match the reference household's dispatch deadband (0.05 kW),
# so plan noise around zero reads as neither.
DISPATCH_HOLD_BATTERY_KW = 0.05
DISPATCH_HOLD_GRID_KW = 0.05


def _dispatch_hold(
    battery_kw: float, grid_import_kw: float, grid_export_kw: float
) -> bool:
    """True when the plan leaves the battery idle while the grid still
    imports or exports: the plan chose the grid over the battery, so the
    battery must be held, not left to self-consume. On 16 Oct the reference
    household's plan held 18.8 % from 01:00 to 04:00 and imported the house
    load; Self-Consume served it from the battery instead (10.7 % at dawn)."""
    if abs(battery_kw) > DISPATCH_HOLD_BATTERY_KW:
        return False
    return abs(grid_import_kw - grid_export_kw) > DISPATCH_HOLD_GRID_KW


# nimbus #2066: the solar-charge flag's own thresholds, separate from the
# hold ones above so retuning either leaves the other alone (Mark Purcell's
# review of #2067). Same 0.05 kW deadband today.
DISPATCH_SOLAR_CHARGE_BATTERY_KW = 0.05
DISPATCH_SOLAR_CHARGE_GRID_KW = 0.05
# A tester, 26 Nov 2026: a 16.5-17.8 kW charge with ~1 kW of grid in it (6 %)
# forced a full-rate charge for four minutes. Up to this share of the charge
# from the grid, the charge is still treated as solar (self-consume).
DISPATCH_SOLAR_CHARGE_GRID_SHARE = 0.10


def _dispatch_solar_charge(
    battery_kw: float, grid_to_battery_kw: float, grid_export_kw: float
) -> bool:
    """True when the plan charges the battery from solar alone and sells
    nothing: a dispatcher should self-consume, which charges from whatever
    surplus there really is, rather than force a charge at the plan's kW,
    which takes its power from the grid when the sun falls short of the
    forecast (nimbus #2066, reference household 26 Oct 2026: 07:02-07:12, a
    forced 0.8-0.9 kW charge with 0.2-0.4 kW of sun, all of it imported at
    16.8 c). When the plan also exports, the forced charge stays: self-
    consume would put that export into the battery instead."""
    if battery_kw >= -DISPATCH_SOLAR_CHARGE_BATTERY_KW:
        return False
    if grid_to_battery_kw > max(
        DISPATCH_SOLAR_CHARGE_BATTERY_KW, DISPATCH_SOLAR_CHARGE_GRID_SHARE * -battery_kw
    ):
        return False
    return grid_export_kw <= DISPATCH_SOLAR_CHARGE_GRID_KW


# A tester, 26 Nov 2026, 15:15: battery full, the plan selling spare solar with a
# small battery discharge; a forced Discharge in sell-power mode made the battery
# fill the gap when the sun fell short. Up to this share of the export from the
# battery, the export is treated as solar (self-consume).
DISPATCH_SOLAR_EXPORT_BATTERY_SHARE = 0.10
DISPATCH_SOLAR_EXPORT_MIN_KW = 0.5
# The discharge deadband for the export rule (Mark Purcell, #2633: its own name,
# though the same 0.05 kW as the charge side).
DISPATCH_SOLAR_EXPORT_BATTERY_KW = 0.05


def _dispatch_solar_export(battery_kw: float, grid_export_kw: float) -> bool:
    """True when the plan sells mostly solar while the home battery discharges
    only a little (at most DISPATCH_SOLAR_EXPORT_BATTERY_SHARE of the export):
    a dispatcher should self-consume, which exports the solar that is really
    there, rather than force a discharge to a planned export target. A real
    battery sale (a P2P block) is not a solar export."""
    if battery_kw <= DISPATCH_SOLAR_EXPORT_BATTERY_KW:
        return False
    if grid_export_kw <= DISPATCH_SOLAR_EXPORT_MIN_KW:
        return False
    return battery_kw <= DISPATCH_SOLAR_EXPORT_BATTERY_SHARE * grid_export_kw


def home_battery_net_kw(
    net_battery: NDArray[np.float64], plan: Any
) -> NDArray[np.float64]:
    """The home battery's own planned power per period (+ discharge,
    - charge): the fleet figure less every battery participant's (#2573).

    `net_battery` is the fleet aggregate after the #923 clamp, which only
    ever touches `plan.batteries[0]` (the home battery); each participant's
    charge and discharge survive it unchanged, so subtracting them leaves
    exactly the home battery. A site with no participant gets the fleet
    figure back unchanged.
    """
    net = np.asarray(net_battery, dtype=np.float64)
    batteries = list(getattr(plan, "batteries", None) or [])
    if len(batteries) <= 1:
        return net
    participants = np.zeros_like(net)
    for b in batteries[1:]:
        participants += np.asarray(b.discharge_kw, dtype=np.float64)[: len(net)]
        participants -= np.asarray(b.charge_kw, dtype=np.float64)[: len(net)]
    return net - participants


def dispatch_flags(
    *,
    home_kw: float,
    grid_import_kw: float,
    grid_export_kw: float,
    grid_to_battery_kw: float,
) -> tuple[bool, bool]:
    """`(dispatch_hold, dispatch_solar_charge)` for one period, from the HOME
    battery's own power (#2573): they tell the house inverter what to do,
    and a car charging from the grid while the home battery is idle is a
    hold for it, not a charge.

    `grid_to_battery_kw` is still the fleet's: the flow decomposition does
    not split it per battery. Grid energy into any battery keeps a solar
    charge off, which is the conservative side (a forced charge, as before
    #2573)."""
    return (
        _dispatch_hold(home_kw, grid_import_kw, grid_export_kw),
        _dispatch_solar_charge(home_kw, grid_to_battery_kw, grid_export_kw),
    )


# nimbus #2138 (household, 28 Oct 2026, option 2): with solar near the house
# load, period 0 alternated each minute between a solar-only charge (Self-
# Consume) and idle with the grid supplying the house (Hold), and a dispatcher
# switched inverter modes with it -- about ten times from 10:50 to 11:03 on
# the reference household. A solar charge now stands through a brief, small
# shortfall: for SOLAR_CHARGE_GRACE_S after the last one, idle with the grid
# importing up to SOLAR_CHARGE_GRACE_KW is published as solar charge, not
# hold. A longer or larger shortfall is held as before, and going from hold
# to solar charge stays immediate, so spare solar is never left unused.
SOLAR_CHARGE_GRACE_S = 300.0
SOLAR_CHARGE_GRACE_KW = 2.0
_LAST_SOLAR_CHARGE: dict[str, datetime | None] = {"at": None}


def _steady_solar_charge(row: dict, now: datetime) -> None:
    """Period 0's `dispatch_hold` / `dispatch_solar_charge`, steadied in place
    (see SOLAR_CHARGE_GRACE_S)."""
    if row.get("dispatch_solar_charge"):
        _LAST_SOLAR_CHARGE["at"] = now
        return
    at = _LAST_SOLAR_CHARGE["at"]
    if not row.get("dispatch_hold") or at is None:
        return
    shortfall = float(row.get("grid_import_kw") or 0.0) - float(
        row.get("grid_export_kw") or 0.0
    )
    if (
        0.0 < shortfall <= SOLAR_CHARGE_GRACE_KW
        and (now - at).total_seconds() < SOLAR_CHARGE_GRACE_S
    ):
        row["dispatch_hold"] = False
        row["dispatch_solar_charge"] = True


# Household, 20 Oct 2026: a kW below which a planned flow counts as none, for
# absorb_surplus below (the dispatch deadband's own order of magnitude).
ABSORB_SURPLUS_TOL_KW = 0.05


# Mark Purcell's audit of the golden rules (Forgejo nimbus-issues #22, rule 12,
# 6 Dec 2026): every plan row says why, in a code automations and diagnostics
# can read. Until now the reasons were built only in the dispatch card's
# JavaScript, and only for period 0. Codes, most specific first:
ROW_REASONS = (
    "p2p_block",  # exporting inside a committed P2P block
    "sell_now",  # the plan sells from the battery: now pays more than later
    "charge_to_sell_later",  # grid charge, a later sale pays more than it costs
    "charge_for_later_need",  # grid charge no later sale pays for: a later need
    "curtailing",  # solar held back (the export price or a limit)
    "solar_charge",  # spare solar into the battery, nothing bought
    "solar_export",  # spare solar sold, the battery not discharging
    "battery_covers_house",  # the battery serves the house, nothing exported
    "hold",  # the battery is kept for later while the grid covers the house
    "grid_covers_house",  # the battery idle, the grid covers the house
    "idle",  # nothing moves
)
_ROW_REASON_KW = solver_shared.DISPATCH_MODE_DEADBAND_KW


def _sell_value(row: dict[str, Any]) -> float:
    return float(row.get("export_price") or 0.0) + float(row.get("bonus_price") or 0.0)


def price_before_fees(
    forecast: list[dict[str, Any]], import_price: list[float], fees: list[float]
) -> None:
    """Names each row's buy price before fees where neither
    `import_price_raw` nor a consolidated price is that already.

    The rest of the difference is not a fee: past the first price source's
    rows a second source sets the price, and the trust easing, the
    false-spike guard and the learned correction move it. The tables showed
    all of it as Fees, on a home with none (Mark Purcell, 29 Dec 2026)."""
    for row, price, fee in zip(forecast, import_price, fees, strict=False):
        said = row.get("import_price_raw")
        if row.get("import_price_source") == "consolidated":
            moved = row.get("consolidated_import_price")
            said = said if moved is None else moved
        before = round(float(price) - fee, 4)
        if said is None or abs(before - said) > 0.00015:
            row["import_price_before_fees"] = before


def plan_row_reasons(
    forecast: list[dict[str, Any]],
    fixed_export_kw: Any = None,
    site_import_limit_kw: float = 0.0,
) -> list[str]:
    """Write a `reason` code (one of ROW_REASONS) onto every plan row, and
    return them. `fixed_export_kw` is the grid's per-period P2P block pin
    (NaN or None where there is none). Reads only what the row publishes, so
    a code never disagrees with the numbers beside it."""
    n = len(forecast)
    # The best sale after each row, for "a later sale pays for it".
    best_after = [float("-inf")] * n
    best = float("-inf")
    for i in range(n - 1, -1, -1):
        best_after[i] = best
        best = max(best, _sell_value(forecast[i]))
    db = _ROW_REASON_KW
    out: list[str] = []
    for i, row in enumerate(forecast):
        mode = row.get("dispatch_mode")
        battery = float(row.get("battery_kw") or 0.0)
        imp = float(row.get("grid_import_kw") or 0.0)
        exp = float(row.get("grid_export_kw") or 0.0)
        pin = None
        if fixed_export_kw is not None and i < len(fixed_export_kw):
            v = fixed_export_kw[i]
            pin = None if v is None or math.isnan(float(v)) else float(v)
        if mode == solver_shared.DISPATCH_MODE_EXPORT:
            reason = "p2p_block" if pin is not None and pin > db else "sell_now"
        elif mode == solver_shared.DISPATCH_MODE_IMPORT:
            pays_later = best_after[i] > float(row.get("import_price") or 0.0)
            reason = "charge_to_sell_later" if pays_later else "charge_for_later_need"
            # Import plus the solar used is all the site draws: at the Site
            # Import Limit, that is what holds the charge.
            used = float(row.get("solar_kw") or 0.0) - float(
                row.get("flow_pv_risk_margin_kw") or 0.0
            )
            if 0.0 < site_import_limit_kw <= imp + used + 0.05:
                row["held_by_site_import_limit_kw"] = site_import_limit_kw
        elif mode == solver_shared.DISPATCH_MODE_HOLD:
            reason = "hold"
        elif float(row.get("flow_pv_to_curtailment_kw") or 0.0) > db:
            reason = "curtailing"
        elif battery < -db and imp <= db:
            reason = "solar_charge"
        elif exp > db and battery <= db:
            reason = "solar_export"
        elif battery > db:
            reason = "battery_covers_house"
        elif imp > db:
            reason = "grid_covers_house"
        else:
            reason = "idle"
        row["reason"] = reason
        out.append(reason)
    return out


def reason_text(forecast: list[dict[str, Any]], i: int = 0) -> str:
    """Row `i`'s `reason` in plain words, with its own numbers (the period-0
    sentence the dispatch card built in JavaScript, now from the code)."""
    if not 0 <= i < len(forecast):
        return ""
    row = forecast[i]
    reason = row.get("reason")
    bat = abs(float(row.get("battery_kw") or 0.0))
    imp = float(row.get("grid_import_kw") or 0.0)
    exp = float(row.get("grid_export_kw") or 0.0)
    ip = float(row.get("import_price") or 0.0) * 100
    sell = _sell_value(row) * 100
    later = [_sell_value(r) for r in forecast[i + 1 :]]
    best = max(later) * 100 if later else None
    texts = {
        "p2p_block": f"P2P block: exporting {exp:.1f} kW at {sell:.1f}c/kWh.",
        "sell_now": f"Selling: the battery discharges {bat:.1f} kW and {exp:.1f} kW "
        f"is exported at {sell:.1f}c/kWh, worth more now than later.",
        "charge_to_sell_later": f"Charging from the grid at {ip:.1f}c/kWh "
        f"({imp:.1f} kW) to sell later for up to {best or 0.0:.1f}c/kWh.",
        "charge_for_later_need": f"Charging from the grid at {ip:.1f}c/kWh "
        f"({imp:.1f} kW) for a later need: no later sale pays for it.",
        "curtailing": "Holding solar back: "
        f"{float(row.get('flow_pv_to_curtailment_kw') or 0.0):.1f} kW not produced.",
        "solar_charge": f"Charging {bat:.1f} kW from spare solar; nothing bought.",
        "solar_export": f"Selling {exp:.1f} kW of spare solar at {sell:.1f}c/kWh; "
        "the battery is not discharging.",
        "battery_covers_house": f"The battery covers the house ({bat:.1f} kW).",
        "hold": f"Keeping the battery for later; the grid covers the house "
        f"({imp:.1f} kW at {ip:.1f}c/kWh).",
        "grid_covers_house": f"The grid covers the house ({imp:.1f} kW at "
        f"{ip:.1f}c/kWh); the battery is idle.",
        "idle": "Nothing moves: the battery is idle and the grid is quiet.",
    }
    held = row.get("held_by_site_import_limit_kw")
    return texts.get(str(reason), "") + (
        f" Held to {bat:.1f} kW: the Site Import Limit ({held:g} kW) less the "
        "house, with solar not counted."
        if held
        else ""
    )


def absorb_surplus(
    *,
    battery_kw: float,
    grid_to_battery_kw: float,
    solar_kw: float,
    load_kw: float,
    export_price: float | None,
    export_floor: float,
    committed_export_kw: float,
    price_spike: bool,
) -> tuple[bool, str]:
    """Whether a dispatcher should let the inverter soak up ALL spare solar
    this period (self-consume) rather than charge at the plan's exact kW or
    hold the battery still, and why (household, 20 Oct 2026).

    A dispatcher that commands the plan's kW charges at exactly that power;
    solar beyond what the plan counted on (it plans on the risk-adjusted,
    lower forecast) has nowhere to go but the grid. On the reference household
    at 09:47 the plan said charge 0.8 kW and 3.5 kW of spare solar was
    exported. True only when every one of these holds for period 0:

    - the export floor is set and this period's export price is below it, so
      selling the spare solar is what the household asked not to do;
    - there is spare solar (the plan's own period-0 solar above the load);
    - the plan is not discharging, and not charging from the grid (a solar
      charge or a hold: self-consume cannot charge from the grid);
    - no P2P block is committed and no price spike is active.

    Never raises: anything missing reads as False with its reason."""
    tol = ABSORB_SURPLUS_TOL_KW
    if export_floor <= 0:
        return False, "floor_off"
    if price_spike:
        return False, "price_spike"
    if committed_export_kw > tol:
        return False, "p2p_block"
    if battery_kw > tol:
        return False, "discharging"
    if grid_to_battery_kw > tol:
        return False, "grid_charging"
    if solar_kw <= load_kw + tol:
        return False, "no_spare_solar"
    if export_price is None or export_price >= export_floor:
        return False, "export_above_floor"
    return True, "spare_solar_below_floor"


def _dispatch_source_breakdown(
    battery_kw: float,
    solar_kw_i: float,
    load_kw_i: float,
    *,
    grid_export_kw_i: float | None = None,
) -> tuple[str, str, float, str, float]:
    """Real per-period source/destination breakdown for the plan table
    (2026-08-28, direct ask: "the plan table should also say where it
    is coming from -- such as solar, grid, battery... not just
    charging... it should say direction, and then from/to what
    source"). The LP itself has no per-source flow variables to read
    back (BatteryConfig is a single aggregate on a single copper-plate
    bus -- see its own docstring), so this is an honest MERIT-ORDER
    decomposition of the same flow balance the LP already solved, not a
    dual/shadow-price attribution: solar serves load first, any surplus
    charges the battery, anything still short comes from grid import;
    symmetrically on a discharge period, the battery serves load before
    any of it is attributed to export. Matches how a household actually
    reasons about "why is it charging/discharging right now."

    nimbus issue #629 (Mark Purcell): on a discharge period, "Grid" %
    used to be a pure residual (discharge minus whatever served load),
    same bug as _flow_decomposition()'s own pre-#629 battery_to_grid --
    implying a real export/grid-fed-charge that never happened whenever
    a genuine AC-bus loss (or, on a multi-battery fleet, energy this
    function has no visibility into moving to another participant)
    left a residual. `grid_export_kw_i`, when given, caps "Grid" on a
    discharge period at the LP's own real grid_export_kw for THIS
    period -- the same honest-cap technique as the seven-flow fix.
    Optional and defaults to None (the exact pre-#629 uncapped
    behavior) so every existing caller/test not yet passing a real
    figure is completely unaffected; the real production caller
    (this file's own per-period forecast loop) always passes it.
    b_pct can legitimately read below what full residual attribution
    would have shown once capped -- a and b no longer have to sum to
    100% the moment a real, honestly-unattributable residual exists,
    which is the entire point: summing to 100% by construction was
    exactly what made the old uncapped version misleading.

    Returns (direction, source_a_label, source_a_pct, source_b_label,
    source_b_pct). direction is "charge"/"discharge"/"idle".
    """
    _CHARGE_EPS = 1e-3
    if battery_kw <= -_CHARGE_EPS:
        charge_kw = -battery_kw
        solar_surplus = max(0.0, solar_kw_i - load_kw_i)
        from_solar = min(solar_surplus, charge_kw)
        from_grid = charge_kw - from_solar
        return (
            "charge",
            "Solar",
            round(from_solar / charge_kw * 100, 1),
            "Grid",
            round(from_grid / charge_kw * 100, 1),
        )
    if battery_kw >= _CHARGE_EPS:
        discharge_kw = battery_kw
        remaining_load = max(0.0, load_kw_i - solar_kw_i)
        to_load = min(discharge_kw, remaining_load)
        to_grid_residual = discharge_kw - to_load
        to_grid = (
            to_grid_residual
            if grid_export_kw_i is None
            else min(to_grid_residual, max(0.0, grid_export_kw_i))
        )
        return (
            "discharge",
            "Load",
            round(to_load / discharge_kw * 100, 1),
            "Grid",
            round(to_grid / discharge_kw * 100, 1),
        )
    return ("idle", "Load", 0.0, "Grid", 0.0)


def _flow_decomposition(
    solar_kw_i: float,
    load_kw_i: float,
    charge_kw_i: float,
    discharge_kw_i: float,
    *,
    grid_export_kw_i: float,
) -> dict[str, float]:
    """Real per-period seven-flow merit-order decomposition (nimbus issue
    #264, Mark Purcell) -- extends _dispatch_source_breakdown()'s 2-way
    split (against the battery only) to all four real bus terminals
    (Solar/Battery/Grid/Load), so every kW of the period's balance
    belongs to exactly one of the seven physical flows: PV->Load,
    PV->Battery, PV->Grid, Battery->Load, Battery->Grid, Grid->Load,
    Grid->Battery -- plus an eighth bucket, battery_to_losses (nimbus
    issue #629, see below).

    Same merit-order convention as _dispatch_source_breakdown() (solar
    serves load first, then battery charge, then export; battery
    discharge serves load before being attributed to export; grid tops
    up whatever's left) -- this is an honest decomposition of the same
    flow balance the LP already solved, not a dual/shadow-price
    attribution (the LP has no per-source flow variables to read back).

    Deliberately takes charge_kw_i/discharge_kw_i as TWO SEPARATE
    pre-netted arguments, not the issue's own originally-sketched single
    net_battery_kw -- net_battery already collapses simultaneous
    charge+discharge into one signed scalar BEFORE this function would
    ever see it, which would silently defeat the one real diagnostic
    value the issue's own References section claims for this
    decomposition ("Battery->Grid inside a same-period wash trade will
    show a nonzero magnitude, which is a useful diagnostic in itself" --
    #245/#238). With the two pre-net arrays instead (already computed
    separately in main() as corrected_battery_charge_kw /
    corrected_battery_discharge_kw, for battery_kw_after_efficiency),
    a genuine same-period wash-trade period keeps both nonzero here too,
    so it actually shows up as a real, visible flow rather than being
    silently netted away first.

    nimbus issue #629 (Mark Purcell, real 3-battery-fleet report):
    battery_to_grid used to be a pure residual (discharge_kw_i minus
    whatever served load), with nowhere else for it to go -- every
    discharge period showed a nonzero Battery->Grid slice even when
    grid_export_kw was genuinely 0.0 the entire time, and
    dispatch_source_a_pct implied a real export that never happened.
    `grid_export_kw_i` -- the LP's own real, already-published
    grid_export_kw for this period -- now caps how much of that residual
    can honestly be called Battery->Grid; anything left over is a real,
    separately-labeled battery_to_losses bucket instead of a phantom
    export. This is deliberately NOT a claim about WHERE that leftover
    physically went (this project's own ac_bus_losses_kwh figure is one
    real candidate; energy genuinely absorbed by another battery
    participant behind the shared bus, invisible to this 4-terminal
    Solar/Battery/Grid/Load model, is another -- see #629's own
    discussion) -- only an honest "not really export" label, which is
    the entire ask of the issue regardless of the exact physical
    destination.

    nimbus issue #641 (Mark Purcell, live verification of #629's own
    fix): the identical bug, one level up -- pv_to_grid was STILL a pure
    residual (whatever solar wasn't used for load/charge), so a period
    where the LP curtails real solar surplus (grid_export_kw genuinely
    0.0 while PV clearly has more to give than load+battery absorb --
    real captured evidence: 0.33-1.5 kW of untouched PV surplus with
    export at 0.0 across 6 of the first 60 periods on a 3-battery
    fleet's own forecast) still showed a nonzero PV->Grid. Fixed the
    same shape as #629, one step later: battery_to_grid is computed
    FIRST exactly as #629 already does (still against the RAW,
    pre-cap pv_to_grid -- unchanged, since Mark's own verification
    confirmed the battery side already holds correctly), and pv_to_grid
    is THEN capped at whatever of grid_export_kw_i battery_to_grid
    didn't already claim -- so the two together can never exceed the
    real export, regardless of which one merit-order would naively
    credit first. The honest remainder becomes pv_to_curtailment: real
    generation genuinely not stored, not exported, and not consumed --
    a physically real category of its own (curtailment), not a loss in
    the #629 sense (nothing was generated and then wasted in transit;
    it was simply never drawn from the panels' own real headroom).

    Invariants (asserted in tests/v2/orchestration/test_flow_accounting.py
    over generated periods and named cases):
      pv_to_load + pv_to_battery + pv_to_grid + pv_to_curtailment == solar_kw_i
      pv_to_load + battery_to_load + grid_to_load == load_kw_i
      pv_to_battery + grid_to_battery == charge_kw_i
      battery_to_load + battery_to_grid + battery_to_losses == discharge_kw_i
    These hold by construction, always, regardless of input. Two further
    invariants (grid_to_load + grid_to_battery == grid_import_kw,
    pv_to_grid + battery_to_grid == grid_export_kw) are NOT pure
    algebraic identities of this function alone the way the four above
    are -- grid_to_load/grid_to_battery still depend on the real LP's
    own grid_import_kw satisfying the same merit-order assumption this
    function encodes on the charge side (empirical, verified against
    real captured fixtures in the regression suite, not asserted here);
    pv_to_grid + battery_to_grid == grid_export_kw, however, now holds
    BY CONSTRUCTION on the export side too (both are capped against
    grid_export_kw_i, #629 for the battery's own share and #641 for
    PV's), which is the whole point of both issues' own fix.
    """
    pv_to_load = min(solar_kw_i, load_kw_i)
    solar_after_load = solar_kw_i - pv_to_load
    pv_to_battery = min(solar_after_load, charge_kw_i)
    solar_after_battery = solar_after_load - pv_to_battery
    pv_to_grid_residual = solar_after_battery

    load_after_solar = load_kw_i - pv_to_load
    battery_to_load = min(discharge_kw_i, load_after_solar)
    battery_residual = discharge_kw_i - battery_to_load
    # nimbus issue #629: bound the grid-bound share of the battery's own
    # residual output by what the LP itself actually exported this
    # period, net of PV's own already-computed (still-uncapped) share of
    # it -- the remainder is a real, honestly-labeled loss, not a
    # phantom export. Deliberately uses pv_to_grid_residual (not the
    # #641 capped value below) -- Mark's own live verification confirmed
    # this half already holds correctly, unchanged by #641.
    battery_to_grid = min(
        battery_residual, max(0.0, grid_export_kw_i - pv_to_grid_residual)
    )
    battery_to_losses = battery_residual - battery_to_grid

    # nimbus issue #641: PV's own share of the real export is whatever
    # battery_to_grid (just computed) didn't already claim -- together
    # the two can never exceed grid_export_kw_i. The honest remainder is
    # curtailment: real generation genuinely not stored, exported, or
    # consumed this period.
    pv_to_grid = min(pv_to_grid_residual, max(0.0, grid_export_kw_i - battery_to_grid))
    pv_to_curtailment = pv_to_grid_residual - pv_to_grid

    load_after_battery = load_after_solar - battery_to_load
    grid_to_load = load_after_battery
    grid_to_battery = charge_kw_i - pv_to_battery

    return {
        "pv_to_load": pv_to_load,
        "pv_to_battery": pv_to_battery,
        "pv_to_grid": pv_to_grid,
        "battery_to_load": battery_to_load,
        "battery_to_grid": battery_to_grid,
        "grid_to_load": grid_to_load,
        "grid_to_battery": grid_to_battery,
        "battery_to_losses": battery_to_losses,
        "pv_to_curtailment": pv_to_curtailment,
    }


def _flow_decomposition_counted(
    solar_kw: ArrayLike,
    effective_solar_kw: ArrayLike,
    load_kw: ArrayLike,
    charge_kw: ArrayLike,
    discharge_kw: ArrayLike,
    grid_export_kw: ArrayLike,
    held_back_kw: ArrayLike = (),
) -> list[dict[str, float]]:
    """_flow_decomposition() per period, on the solar the plan counted on.

    Household, 12 Oct 2026: with "Solar forecast risk" above 0 the LP plans
    on `effective_solar_kw` (the forecast leaned toward its lower band), and
    the flows used to be split from the raw forecast, so the held-back solar
    surfaced as pv_to_curtailment (7.4 kWh "curtailed" on the reference
    household's 13 Oct plan that the plan never curtailed). The flows are
    now split from min(forecast, effective) and the difference is its own
    `pv_risk_margin`, so pv_to_* + pv_risk_margin == the forecast. With no
    effective array (or risk 0) the margin is 0 and nothing changes.

    `held_back_kw` is the solar the plan really leaves unused. The split knows
    the house, the home battery and the grid only, so solar feeding a flexible
    load or a car was left over and shown as held back. What is left over
    above `held_back_kw` is `pv_to_flexible`. Without the array it stays 0.
    """
    solar = np.asarray(solar_kw, dtype=float)
    load = np.asarray(load_kw, dtype=float)
    charge = np.asarray(charge_kw, dtype=float)
    discharge = np.asarray(discharge_kw, dtype=float)
    export = np.asarray(grid_export_kw, dtype=float)
    n = solar.size
    effective = np.asarray(effective_solar_kw, dtype=float)
    if effective.size != n:
        effective = solar
    held = np.asarray(held_back_kw, dtype=float)
    out: list[dict[str, float]] = []
    for i in range(n):
        counted = min(float(solar[i]), max(0.0, float(effective[i])))
        decomp = _flow_decomposition(
            counted,
            float(load[i]),
            float(charge[i]),
            float(discharge[i]),
            grid_export_kw_i=float(export[i]),
        )
        decomp["pv_risk_margin"] = float(solar[i]) - counted
        left_over = decomp["pv_to_curtailment"]
        if held.size == n:
            decomp["pv_to_curtailment"] = min(left_over, float(held[i]))
        decomp["pv_to_flexible"] = left_over - decomp["pv_to_curtailment"]
        out.append(decomp)
    return out


def _compute_flow_economics(
    flows: list[dict[str, float]],
    import_price: np.ndarray,
    export_price: np.ndarray,
    period_hours: np.ndarray,
    round_trip_efficiency: float,
    initial_soc_kwh: float,
) -> list[dict[str, float]]:
    """Per-period shadow prices on each of the seven flows from
    _flow_decomposition(), plus the PV / Battery / Combined / Interaction
    savings model (nimbus issue #264, Mark Purcell).

    Shadow price table (all $/kWh, from the issue):
      PV -> Load      = import_price                    (retail avoided)
      PV -> Battery   = import_price - rt_loss_cost      (deferred credit)
      PV -> Grid      = export_price                     (settlement)
      Battery -> Load = import_price - rt_loss_cost      (retail avoided, less loss already paid)
      Battery -> Grid = export_price - rt_loss_cost - charge_price_at_source  (arbitrage margin)
      Grid -> Load    = -import_price                    (pure cost)
      Grid -> Battery = -import_price                     (cost, deferred against a later discharge)
    where rt_loss_cost = import_price * (1 - round_trip_efficiency).

    charge_price_at_source -- the $/kWh cost basis attributed to energy
    LEAVING the battery on a discharge period -- is deliberately NOT a
    same-period lookup. A battery's SoC persists across periods (it is
    charged in one period and very often discharged many periods later);
    same-period charge+discharge is itself the anomalous wash-trade
    condition #245 targets, not the normal case the pricing table needs
    to be right for. This tracks a real weighted-average cost of goods
    (WACOG) basis for whatever energy currently sits in the battery,
    updated every period: PV-sourced charge blends in at $0/kWh,
    grid-sourced charge blends in at that period's own import_price, and
    every period's discharge draws the existing average down without
    changing it -- exactly like an inventory cost basis, which moves on
    a purchase, never on a sale.

    Tracks PRE-efficiency kWh throughout (the same convention
    _flow_decomposition()'s own charge_kw/discharge_kw already use) --
    round-trip loss is charged exactly once, via rt_loss_cost in the
    price table above; folding efficiency into the cost basis too would
    double-count the same loss twice.

    initial_soc_kwh's own real cost basis is genuinely unknowable (it
    was charged at some real historical price before this forecast
    horizon began) -- seeded at this horizon's own opening import_price,
    the same "replacement cost" convention already used elsewhere in
    this file for salvage/terminal value.

    Combined savings and the interaction term are built from this same
    flow decomposition's own reconstructed load_kw / grid_import_kw /
    grid_export_kw (invariants 2/5/6 on _flow_decomposition()'s own
    docstring) rather than a second, independently-passed copy of the
    real LP arrays -- so PV + Battery + Interaction == Combined holds
    exactly, by construction, every period, rather than only
    approximately whenever the two sources happen to agree.
    """
    n = len(flows)
    results: list[dict[str, float]] = []

    running_energy_kwh = max(float(initial_soc_kwh), 1e-9)
    running_cost_basis = float(import_price[0]) if n else 0.0

    for i in range(n):
        f = flows[i]
        hrs = float(period_hours[i])
        ip = float(import_price[i])
        ep = float(export_price[i])
        loss = ip * (1.0 - round_trip_efficiency)

        charge_kwh_pv = f["pv_to_battery"] * hrs
        charge_kwh_grid = f["grid_to_battery"] * hrs
        charge_kwh = charge_kwh_pv + charge_kwh_grid
        # nimbus issue #629: battery_to_losses is real energy that left
        # the battery's own SoC (discharge_kw_i, by construction, equals
        # battery_to_load + battery_to_grid + battery_to_losses) even
        # though it never reached load or grid -- must count toward the
        # SoC/WACOG drawdown below or running_energy_kwh silently drifts
        # from the real battery state on every period this bucket is
        # nonzero. `.get(..., 0.0)` keeps this function tolerant of an
        # older-shaped flow dict (e.g. a caller/test predating #629).
        discharge_kwh = (
            f["battery_to_load"]
            + f["battery_to_grid"]
            + f.get("battery_to_losses", 0.0)
        ) * hrs

        if charge_kwh > 1e-9:
            charge_price_this_period = (
                charge_kwh_pv * 0.0 + charge_kwh_grid * ip
            ) / charge_kwh
            new_energy = running_energy_kwh + charge_kwh
            running_cost_basis = (
                running_cost_basis * running_energy_kwh
                + charge_price_this_period * charge_kwh
            ) / new_energy
            running_energy_kwh = new_energy

        charge_price_at_source = running_cost_basis

        if discharge_kwh > 1e-9:
            running_energy_kwh = max(0.0, running_energy_kwh - discharge_kwh)

        price_pv_to_load = ip
        price_pv_to_battery = ip - loss
        price_pv_to_grid = ep
        price_battery_to_load = ip - loss
        price_battery_to_grid = ep - loss - charge_price_at_source
        price_grid_to_load = -ip
        price_grid_to_battery = -ip

        pv_savings = (
            f["pv_to_load"] * price_pv_to_load
            + f["pv_to_grid"] * price_pv_to_grid
            + f["pv_to_battery"] * price_pv_to_battery
        ) * hrs
        battery_savings = (
            f["battery_to_load"] * price_battery_to_load
            + f["battery_to_grid"] * price_battery_to_grid
            - f["grid_to_battery"] * loss
        ) * hrs

        load_kw_recon = f["pv_to_load"] + f["battery_to_load"] + f["grid_to_load"]
        grid_import_recon = f["grid_to_load"] + f["grid_to_battery"]
        grid_export_recon = f["pv_to_grid"] + f["battery_to_grid"]
        combined_savings = (
            load_kw_recon * ip - (grid_import_recon * ip - grid_export_recon * ep)
        ) * hrs
        interaction_savings = combined_savings - pv_savings - battery_savings

        results.append(
            {
                "flow_price_pv_to_load": round(price_pv_to_load, 4),
                "flow_price_pv_to_battery": round(price_pv_to_battery, 4),
                "flow_price_pv_to_grid": round(price_pv_to_grid, 4),
                "flow_price_battery_to_load": round(price_battery_to_load, 4),
                "flow_price_battery_to_grid": round(price_battery_to_grid, 4),
                "flow_price_grid_to_load": round(price_grid_to_load, 4),
                "flow_price_grid_to_battery": round(price_grid_to_battery, 4),
                "flow_battery_cost_basis": round(charge_price_at_source, 4),
                "savings_pv": round(pv_savings, 4),
                "savings_battery": round(battery_savings, 4),
                "savings_combined": round(combined_savings, 4),
                "savings_interaction": round(interaction_savings, 4),
            }
        )

    return results


def build_per_battery_forecast(
    plan, grid_times, n_periods: int, battery_capacity_by_name: dict[str, float]
) -> list[dict]:
    """nimbus issue #563 item 5: Plan.batteries[] (network.py's own
    BatteryPlan, #467 stage 1) already carries each real battery
    participant's own charge/discharge/SoC series -- this is exposure,
    not new solver work, the same posture #613's own item 1
    (shadow_price) already established for this file. Same per-period
    {"time": ...} shape as the aggregate "forecast" array
    publish_plan() itself already builds, one entry per participant, so
    a dashboard/quality-report reader can show the home pack and each
    EV/second battery separately instead of only the fleet-summed
    battery_kw/soc_pct every "forecast" row already has.

    `soc_pct` is derived from THIS participant's own real capacity
    (`battery_capacity_by_name[bp.name]`), never the fleet total --
    dividing by the wrong capacity is exactly the real #569 bug already
    fixed once for the aggregate soc_pct field, not something to
    reintroduce here. 0.0 (not a crash or a fabricated 100%) for a
    participant genuinely missing from `battery_capacity_by_name` or
    configured with a non-positive capacity.

    Deliberately NOT the "one flattened sub-device per battery" half of
    #563 item 5's own ask -- that's a real, separate new-entity-
    lifecycle piece, left open.
    """
    return [
        {
            "name": bp.name,
            "forecast": [
                {
                    "time": grid_times[i].isoformat(),
                    "charge_kw": round(float(bp.charge_kw[i]), 3),
                    "discharge_kw": round(float(bp.discharge_kw[i]), 3),
                    "soc_kwh": round(float(bp.soc_kwh[i]), 3),
                    "soc_pct": round(
                        float(bp.soc_kwh[i] / battery_capacity_by_name[bp.name] * 100),
                        2,
                    )
                    if battery_capacity_by_name.get(bp.name, 0.0) > 0
                    else 0.0,
                }
                for i in range(n_periods)
            ],
        }
        for bp in plan.batteries
    ]


def _load_forecast_source_attributes(decision) -> dict:
    """Flatten a `ForecastSourceDecision` into published scalars.

    `None` in, all seven keys present and `None` -- which is the standalone/cron
    path and any caller predating this parameter, not an error. The alternative
    (omit the keys) is the appear-and-vanish shape #589 exists about, and it
    would also make "this install cannot tell me" indistinguishable from "this
    install chose ml".
    """
    if decision is None:
        return dict.fromkeys(_LOAD_FORECAST_SOURCE_KEYS)
    mean = decision.mean_value_add_dollars
    return {
        "load_forecast_source_policy": decision.policy,
        "load_forecast_source_selected": decision.source,
        # Rounded to 4 dp for the same reason every dollar figure on the quality
        # report is: a blend weight of 0.7857142857142857 is noise in a payload
        # measured against the recorder's 16 KB cap.
        "load_forecast_persistence_weight": round(decision.persistence_weight, 4),
        "load_forecast_source_reason": decision.reason,
        "load_forecast_source_days_scored": decision.days_scored,
        "load_forecast_source_days_persistence_won": decision.days_persistence_won,
        "load_forecast_source_mean_value_add_dollars": (
            None if mean is None else round(mean, 4)
        ),
    }


def _consolidated_at(result, side: str, i: int) -> float | None:
    """nimbus #1786: one period's consolidated price, rounded like the row's
    other prices; None when consolidation did not run or had no source."""
    if not result:
        return None
    values = result.get(f"consolidated_{side}_price") or []
    v = values[i] if i < len(values) else None
    return None if v is None else round(float(v), 4)


def _solar_quantile_at(result, key: str, i: int) -> float | None:
    """nimbus issue #1807: one period of the calibrated solar p10/p90, or
    None when no band was built this solve."""
    values = (result or {}).get(key)
    if not values or i >= len(values):
        return None
    return round(float(values[i]), 3)


def _effective_at(values, i: int, digits: int) -> float | None:
    """nimbus #1797: one period of what the LP was actually fed after the
    risk-aversion dials (`Plan.effective_*`), or None on a plan without it."""
    if values is None or i >= len(values):
        return None
    return round(float(values[i]), digits)


def _price_consolidation_attribute(result) -> dict | None:
    """nimbus #1786: the published summary, without the per-period series
    (those are on each row)."""
    if not result:
        return None
    return {k: v for k, v in result.items() if not k.startswith("consolidated_")}


def _p2p_at(series, i):
    """Period i of a published P2P series, rounded, or None without one."""
    if series is None or i >= len(series) or series[i] is None:
        return None
    return round(float(series[i]), 4)


def p2p_block_short(plan: Any, forecast: list[dict[str, Any]]) -> dict[str, Any]:
    """The first P2P block the plan cannot deliver in full (network.py's
    short-block pass): how many kWh short it is, and from when. Each row that
    is short also gets `p2p_block_short_kw`. Zero and None when every block
    is met, so a card or an automation can tell the user (a tester, 5 Dec
    2026, who worked a short block out from the mode bar)."""
    out: dict[str, Any] = {"p2p_block_short_kwh": 0.0, "p2p_block_short_from": None}
    short = getattr(plan, "p2p_block_short_kw", None)
    mode = getattr(plan, "p2p_block_short_mode", None)
    if short is None or mode is None or not len(short) or not len(mode):
        return out
    hours = plan.periods.hours
    first: int | None = None
    for i, row in enumerate(forecast[: len(short)]):
        if short[i] > 0.005:
            row["p2p_block_short_kw"] = round(float(short[i]), 3)
            if first is None:
                first = i
    if first is None:
        return out
    end = first
    while end < len(mode) and mode[end]:
        end += 1
    out["p2p_block_short_kwh"] = round(
        float(np.sum(np.asarray(short[first:end]) * np.asarray(hours[first:end]))), 2
    )
    out["p2p_block_short_from"] = forecast[first].get("time")
    return out


def publish_plan(
    *,
    cfg,
    now,
    p2p_rate=None,
    p2p_share=None,
    plan,
    previous_plan,
    solve_started,
    period_hours_arr,
    grid_times,
    n_periods,
    capacity_kwh,
    # nimbus issue #569: the real fleet total across every battery
    # participant (home + any battery_participant subentries) -- see
    # main()'s own comment where this is computed for why this had to
    # become its own parameter rather than overloading capacity_kwh
    # (which stays the home battery's own capacity for existing callers
    # that legitimately still need just that).
    fleet_capacity_kwh,
    # nimbus issue #563 item 5: real per-participant capacity, keyed by
    # BatteryConfig.name -- Plan.batteries[] itself carries kW/SoC but
    # not capacity (network.py stays grid-agnostic about the config
    # that produced a Plan), needed here to derive each participant's
    # own soc_pct rather than only the fleet-summed one every existing
    # "forecast" row already publishes. See main()'s own call site.
    battery_capacity_by_name,
    charge_discharge_efficiency,
    grid,
    import_limit_kw,
    export_limit_kw,
    # nimbus issue #493 (Signals 4/7 of #489, item 1): the plain
    # configured static limit, kept SEPARATE from import_limit_kw/
    # export_limit_kw above (which are now the real per-period envelope-
    # resolved arrays GridConfig itself uses for dispatch) -- compute_
    # cost_band()'s own read-only #630 diagnostic takes a single flat
    # limit for its whole window by design, out of this issue's own
    # scope to change.
    static_import_limit_kw,
    static_export_limit_kw,
    max_charge_kw,
    max_discharge_kw,
    charge_cost,
    discharge_cost_arr,
    salvage_value,
    risk_aversion,
    import_price_risk_aversion,
    export_price_risk_aversion,
    import_price,
    export_price,
    spot_import_source,
    spot_export_source,
    # nimbus issue #631: per-period "primary"/"secondary"/"fallback"
    # label, straight from blend_price_with_secondary_sources()'s own
    # real decision -- see that function's own docstring.
    import_price_source,
    export_price_source,
    export_bonus_price,
    load_kw,
    solar_kw,
    load_lower_kw,
    load_upper_kw,
    initial_soc_kwh,
    match_fraction,
    summed_18_now_kw,
    whole_house_now_kw,
    live_load_kw,
    load_forecast_coverage_hours,
    load_forecast_error,
    load_forecast_source_used,
    load_forecast_warnings,
    failed_load_entities,
    n_clamped,
    solar_delivery,
    p2p_recent_volume_kwh,
    price_spike_active,
    # nimbus issue #937 item 4: the ForecastSourceDecision this cycle acted on.
    # Last, with a default, so every existing caller (and the standalone/cron
    # copy, and this function's own tests) keeps working unchanged. A None
    # decision still publishes all seven keys as None rather than omitting them --
    # a consumer must never see a key appear and vanish between cycles (#589).
    load_forecast_source_decision=None,
    # nimbus #1753: where each side's provider forecast ends (ISO start of
    # its last covered period), from main()'s price coverage masks.
    import_price_provider_until=None,
    export_price_provider_until=None,
    # nimbus #1793: the price source's refresh stamp, age and whether the
    # plan fell back to AEMO; None when the source publishes no stamp.
    price_source_freshness=None,
    # nimbus #1786: apply_price_consolidation()'s result, or None.
    price_consolidation=None,
    # nimbus #2190: rrp_crosscheck_report()'s result, or None.
    rrp_crosscheck=None,
    # nimbus #1797: solver_plan.run_stochastic_dispatch()'s summary, or None.
    stochastic=None,
    # nimbus #1797: solver_plan.stochastic_paths_for()'s result, or None.
    stochastic_paths=None,
    # nimbus #1807: solar_quantiles.update_and_build()'s result, or None.
    solar_quantiles=None,
) -> None:
    """Extracted from main() (nimbus issue #363 step 2, Mark Purcell's
    own approved staged-extraction plan -- "please go ahead with step 2,
    publish_plan() extraction, per your own outermost-first ordering").
    Pure move, zero behavior change -- guarded by the #363 step-1
    golden-output test (tests/test_main_golden_output_guardrail.py),
    which asserts byte-identical published output for a real solve.

    Takes the already-solved `plan` (network.build_plan()'s own return
    value) plus every real input the LP itself was fed, computes every
    derived/diagnostic value (cost breakdown, cost band, binding
    constraint, per-period flow decomposition, etc.), and publishes
    both sensor.nimbus_household_load_total_forecast and this
    project's own flagship sensor.nimbus_solver_battery_forecast.
    """
    sw = _solver_writer()
    solve_seconds = time.monotonic() - solve_started
    _CYCLE_COUNTS["solves_attempted"] += 1
    _note_plan_outcome(plan, now)
    if plan.status == "optimal":
        save_plan_state(plan, period_hours_arr, grid_times[0])
    elif plan.solver_failed:
        _CYCLE_COUNTS["solver_failures"] += 1
        _LAST_FAILURE["raw_status"] = plan.raw_status
        _LAST_FAILURE["at"] = now.isoformat()
        # A solve with status "error" is not published (nimbus #757): HiGHS
        # gave up without determining anything (#356), and _infeasible_plan()
        # is all zeros, which on a dashboard looks like a real plan to do
        # nothing. Ten investigations of #757 chased failed solves
        # overwriting good ones. The push sensor goes unavailable after
        # _STALE_AFTER_SECONDS instead, and a single failure keeps the last
        # good plan. "infeasible" is still published: it is a real answer
        # the household needs, and #773's fallback depends on it.
        # The warning below carries what diagnosing a run of these failures
        # needs, because nothing is published: the elapsed time (#773), the
        # calibration fallback and why it fired, probe_not_optimal or
        # cost_not_preserved (#1179), and the weight it settled on (#1291).
        # The same fields are published on healthy solves for the base rate.
        weight_note = (
            f"weight={plan.calibration_weight_used:.3g}"
            if plan.calibration_weight_used is not None
            else "weight=unrecorded"
        )
        if plan.calibration_min_weight_fallback:
            reason = plan.calibration_fallback_reason or "unrecorded"
            calibration_note = (
                f"FELL BACK to the minimum weight 1e-12, reason={reason}, {weight_note}"
            )
            if plan.calibration_fallback_reason == "probe_not_optimal":
                calibration_note += (
                    " (so the model was ALREADY failing before a weight was "
                    "chosen -- this fallback is a symptom of this failure, not "
                    "its cause)"
                )
            elif plan.calibration_fallback_reason == "cost_not_preserved":
                calibration_note += (
                    " (both probes solved, so the collapsed weight is a real "
                    "calibration verdict and is a candidate CAUSE here)"
                )
        else:
            # The success branch says the number too. "found a usable weight"
            # without saying WHICH weight reopens the same inference gap one
            # sentence later, and the healthy-cycle distribution is what
            # makes the failing-cycle value interpretable at all.
            calibration_note = (
                f"found a usable weight (no minimum-weight fallback), {weight_note}"
            )
        # nimbus #1179: HiGHS's own numbers on this line. Simplex iterations
        # tell degeneracy or cycling (many) from a model rejected before the
        # simplex loop (about none), and the elapsed time prints at full
        # precision because how small it is matters.
        solver_shared._LOGGER.warning(
            "Nimbus: solve did not complete after %.3fs -- HiGHS solver "
            "failure (%s), not a genuinely infeasible model; keeping the "
            "previous published plan rather than overwriting it with an "
            "empty one (nimbus issue #757). This cycle's blend calibration "
            "%s. HiGHS: simplex_iterations=%s %s. Failing model: %s "
            "(nimbus issue #1179)",
            solve_seconds,
            plan.raw_status or "unknown reason",
            calibration_note,
            plan.iterations,
            lp.format_highs_info(plan.highs_info),
            plan.failing_model_path or "not captured",
        )
        if plan.failing_model_path is not None:
            # Separate line, and only when there is genuinely a file: the
            # perishability note is long, it is useless on the 152 later
            # occurrences that share one capture, and #773 already learned
            # (see `_dump_location_note()`'s own docstring) that announcing a
            # dump without saying it is temporary loses the artefact.
            solver_shared._LOGGER.warning(
                "Nimbus #1179: the failing model is at %s -- the real "
                "instance, which no synthetic reproduction of this failure "
                "has matched. Attach it to nimbus issue #1179. %s",
                plan.failing_model_path,
                lp.dump_location_note(),
            )
        return

    # Fixed daily charges, reported beside total_cost and prorated to this
    # horizon's span (the sum of period_hours_arr). Not in the LP: a flat
    # cost can't change an optimal decision. From the setting
    # number.nimbus_solver_fixed_daily_charge (nimbus #348).
    horizon_days = sum(period_hours_arr) / 24.0
    # Household, 9 Oct 2026: the fallback is 0 ("not set"), matching
    # DEFAULT_SOLVER_FIXED_DAILY_CHARGE, not one household's retailer charge.
    fixed_daily_charge = sw._cfg_num(cfg, "solver_fixed_daily_charge", 0.0)
    # Household, 20 Oct 2026: the export floor's penalty is a preference the
    # LP pays, not money. The published plan cost, its breakdown and
    # everything drawn from them leave it out, so they stay on the basis of
    # the cost band (re-costed at real prices) and comparable with before the
    # floor was set; the penalty is published on its own
    # (`export_floor_penalty`). With the floor off it is 0 and nothing moves.
    export_floor_penalty = float(getattr(plan, "export_floor_penalty_cost", 0.0) or 0.0)
    # 6 Dec 2026: what curtailment costs the plan is the same
    # kind of thing, a preference and not money, and is left out the same way
    # (published on its own as `curtailment_cost`).
    curtailment_preference = float(getattr(plan, "solar_curtailment_cost", 0.0) or 0.0)
    plan_cost = (
        None
        if plan.total_cost is None
        else plan.total_cost - export_floor_penalty - curtailment_preference
    )
    total_cost_with_fixed_costs = (plan_cost or 0.0) + horizon_days * fixed_daily_charge

    # Real battery throughput/cycling exposure (2026-08-21, direct Mark
    # Purcell finding, relayed via the household: "degradation isn't in
    # the objective, so 1.0 will look free when it isn't" -- risk_aversion/
    # price_risk_aversion both tend to bias toward MORE defensive
    # charge/discharge activity, and the LP's own $ total_cost has no way
    # to reflect the real wear that causes, since BatteryConfig has no
    # genuine degradation cost term (charge_cost/discharge_cost are small,
    # flat $/kWh throughput costs, not a cycle-depth-aware wear model).
    # Reported honestly alongside the dollar figures rather than hidden --
    # a household turning either risk dial up should be able to SEE the
    # real cycling cost of that choice, not just the (incomplete) $ total.
    hours_arr_np = np.array(period_hours_arr)
    total_charge_kwh = float(np.sum(plan.battery_charge_kw * hours_arr_np))
    total_discharge_kwh = float(np.sum(plan.battery_discharge_kw * hours_arr_np))
    total_throughput_kwh = total_charge_kwh + total_discharge_kwh
    # A "full cycle" = one full charge + one full discharge = 2x capacity
    # of throughput -- the standard, real-world battery-degradation unit
    # (manufacturer cycle-life ratings are quoted in full-equivalent-
    # cycles, not raw kWh moved), so this is directly comparable to a
    # real spec sheet, not an invented metric.
    # nimbus issue #569: fleet_capacity_kwh (sum across every battery
    # participant), not capacity_kwh (the home battery alone) -- a 60 kWh
    # car and a 40 kWh pack do not share a cycle-life spec, and this is
    # the whole-fleet throughput being related to the whole fleet's own
    # capacity, same reasoning as soc_pct below.
    equivalent_full_cycles = (
        total_throughput_kwh / (2.0 * fleet_capacity_kwh)
        if fleet_capacity_kwh > 0
        else 0.0
    )

    # Pre-collapse per-direction arrays for battery_kw_after_efficiency
    # below (2026-08-27, nimbus issue #229) -- kept separate from net_battery
    # rather than reconstructed from its sign, because a period can have LP
    # degeneracy noise on BOTH plan.battery_charge_kw[i] and
    # plan.battery_discharge_kw[i] simultaneously; collapsing to net first
    # and branching on its sign silently drops whichever direction's real
    # efficiency loss the sign discarded. Applying each direction's own
    # efficiency BEFORE summing (same approach Mark Purcell verified in
    # PR #231 against the sibling nimbus_solver_app writer -- 0.013%
    # residual vs 3.65% reconstructing from the post-collapse net value)
    # is what actually closes tightly against Δ(soc_pct·capacity).
    corrected_battery_discharge_kw = plan.battery_discharge_kw

    # Permanent backstop clamp on the planned battery charge (2026-08-22):
    # this module stays imported for the life of the process, and once ran a
    # stale, unfixed bound after a fix landed until HA restarted.
    # nimbus issue #923: `plan.batteries[0]` is the battery the LP gate was
    # applied to; the fleet aggregate is not. See the function's docstring.
    (
        net_battery,
        corrected_battery_charge_kw,
        corrected_grid_import,
        _violation_mask,
    ) = resolve_fixed_export_charge_clamp(
        grid.fixed_export_kw,
        gated_charge_kw=(
            plan.batteries[0].charge_kw if plan.batteries else plan.battery_charge_kw
        ),
        aggregate_charge_kw=plan.battery_charge_kw,
        discharge_kw=plan.battery_discharge_kw,
        grid_import_kw=plan.grid_import_kw,
    )
    if _violation_mask.any():
        solver_shared._LOGGER.warning(
            "Nimbus Solver: solver returned %d period(s) with "
            "battery_charge_kw>0 on the home battery during a committed "
            "fixed_export_kw period -- mathematically should be impossible, "
            "applying defensive clamp before push. (Participant batteries "
            "are not gated here and are not counted, see nimbus issue #923.)",
            int(np.sum(_violation_mask)),
        )
    # nimbus #2573: the house inverter's own share of the plan.
    home_net = home_battery_net_kw(net_battery, plan)

    # Physical, post-efficiency energy rate at the battery terminals
    # (2026-08-27, nimbus issue #229, Mark Purcell) -- battery_kw above is
    # the LP's own pre-efficiency decision variable, which can't be
    # reconciled against soc_pct without knowing the applied efficiency
    # curve. Built from the (possibly defensively-corrected, see above)
    # per-direction arrays rather than net_battery's sign -- see that
    # variable's own comment for why.
    battery_kw_after_efficiency = (
        corrected_battery_discharge_kw / charge_discharge_efficiency
        - corrected_battery_charge_kw * charge_discharge_efficiency
    )

    # Real per-period source/destination breakdown (2026-08-28) -- see
    # _dispatch_source_breakdown()'s own module-level docstring for the
    # full rationale.
    dispatch_breakdown = [
        _dispatch_source_breakdown(
            net_battery[i],
            solar_kw[i],
            load_kw[i],
            grid_export_kw_i=float(plan.grid_export_kw[i]),
        )
        for i in range(n_periods)
    ]

    # Per-period seven-flow decomposition, shadow prices and the PV / battery
    # / combined savings model (nimbus #264): see _flow_decomposition() and
    # _compute_flow_economics(). Additive: nothing already published
    # changes. Household, 12 Oct 2026: the flows are split from the solar
    # the plan counted on (`effective_solar_kw`, after the forecast-risk
    # lean), and the difference is its own `pv_risk_margin` rather than
    # appearing as curtailment that never happened.
    flow_decomp = _flow_decomposition_counted(
        solar_kw,
        plan.effective_solar_kw,
        load_kw,
        corrected_battery_charge_kw,
        corrected_battery_discharge_kw,
        plan.grid_export_kw,
        curtailment.held_back_kw(plan),
    )
    # Household, 20 Oct 2026: see absorb_surplus().
    _fixed0 = (
        float(np.asarray(grid.fixed_export_kw, dtype=float)[0])
        if getattr(grid, "fixed_export_kw", None) is not None
        and len(grid.fixed_export_kw)
        else 0.0
    )
    absorb_now = absorb_surplus(
        battery_kw=float(home_net[0]) if len(home_net) else 0.0,
        grid_to_battery_kw=float(flow_decomp[0]["grid_to_battery"])
        if flow_decomp
        else 0.0,
        solar_kw=float(solar_kw[0]) if len(solar_kw) else 0.0,
        load_kw=float(load_kw[0]) if len(load_kw) else 0.0,
        export_price=_effective_at(plan.effective_export_price, 0, 6),
        export_floor=max(0.0, sw._cfg_num(cfg, "solver_export_floor_price", 0.0)),
        committed_export_kw=_fixed0,
        price_spike=bool(price_spike_active),
    )
    flow_econ = _compute_flow_economics(
        flow_decomp,
        import_price,
        export_price,
        period_hours_arr,
        round_trip_efficiency=charge_discharge_efficiency**2,
        initial_soc_kwh=initial_soc_kwh,
    )

    # Per-period inputs beside the plan (prices, load, solar, net cost), so a
    # forecast table shows what the LP solved against. net_cost is the grid
    # cash flow only: import cost minus export and P2P bonus revenue, no
    # battery wear (2026-08-17).
    _site_modes = tuple(getattr(plan, "site_modes", ()) or ())
    forecast = [
        {
            "time": grid_times[i].isoformat(),
            "battery_kw": round(float(net_battery[i]), 3),
            # See battery_kw_after_efficiency's own definition above (nimbus
            # issue #229) for why this is built from the per-direction
            # arrays rather than net_battery[i] directly.
            "battery_kw_after_efficiency": round(
                float(battery_kw_after_efficiency[i]), 3
            ),
            # nimbus issue #569: fleet_capacity_kwh, not capacity_kwh --
            # plan.battery_soc_kwh[i] is the summed aggregate across every
            # battery participant (per #467 stage 1), so the denominator
            # has to be the fleet total too, or this reads well over 100%
            # the moment a second battery participant is configured.
            "soc_pct": round(
                float(plan.battery_soc_kwh[i] / fleet_capacity_kwh * 100), 2
            )
            if fleet_capacity_kwh > 0
            else 0.0,
            # import side uses corrected_grid_import (see the defensive
            # clamp above) -- keeps this consistent with battery_kw
            # rather than silently reflecting the RAW, uncorrected import
            # on any period the clamp touched.
            "grid_import_kw": round(float(corrected_grid_import[i]), 3),
            "grid_export_kw": round(float(plan.grid_export_kw[i]), 3),
            # How much of grid_export_kw[i] earned the real, undiluted
            # P2P premium (vs the base/spot rate) -- exposed directly so
            # a real dashboard can show WHERE the real committed volume
            # landed, not just infer it (see nimbus's own network.py
            # Plan.export_bonus_kw docstring).
            "export_bonus_kw": round(float(plan.export_bonus_kw[i]), 3),
            # nimbus issue #493 (Signals 4/7 of #489, item 1): the real
            # per-period bound the plan was actually solved against this
            # period -- the static configured limit at every period on
            # any install with no envelope entity configured (byte-
            # identical to before this issue), or the live/forecast-
            # resolved DNSP envelope value otherwise. See
            # resolve_envelope_limit_kw()'s own docstring.
            "envelope_import_limit_kw": round(float(import_limit_kw[i]), 3),
            "envelope_export_limit_kw": round(float(export_limit_kw[i]), 3),
            # nimbus issue #613 (Mark Purcell, item 1 of 3 -- explicitly
            # scoped to just this exposure piece, NOT the earliness-
            # timing behavior change items 2/3 describe, which need
            # their own separate design/verification pass): the whole-
            # system marginal cost of a kWh in THIS period, per the LP's
            # own power_balance_t{i} dual -- "already extracts duals...
            # this is exposure, not new solver work." Same 0.0 default-
            # on-missing convention energy_shadow_price_now (period 0's
            # own copy of this same number, kept for backward
            # compatibility) already uses.
            #
            # nimbus issue #662 (Mark Purcell): power_balance_t{i} is
            # built with every term at a plain +-1.0 coefficient (kW),
            # while the objective's own price terms are scaled by
            # period_hours_arr[i] (a $/kWh price x hours -> a real $
            # cost) -- so the row's own raw dual comes out in "$ per kW
            # of RHS," already carrying an implicit x hours[i] relative
            # to the true $/kWh marginal price. Dividing by period_
            # hours_arr[i] recovers it -- the EXACT SAME correction
            # forced_import_cost already applies to reduced_costs a few
            # hundred lines below (`reduced_costs[...] / hours[t]`),
            # just never extended to this sibling field. Confirmed live
            # against real numbers: 0.0186 (raw, pre-fix) / (5/60) =
            # 0.223, against a real contemporaneous import price of
            # 0.2134 -- a genuine marginal-price reading, not the
            # ~11.5x-too-small raw value.
            "shadow_price": round(
                plan.duals.get(f"power_balance_t{i}", 0.0) / period_hours_arr[i], 4
            ),
            "import_price": round(import_price[i], 4),
            # The price before network fees and certificates (household,
            # 2026-08-22: show the retailer's price and the fees beside it,
            # not one combined number); import_price stays the full landed
            # cost the LP uses. Taken from the configured source before any
            # blending (nimbus #216), so it stays a true "before any
            # transformation" value when secondaries are configured.
            "import_price_raw": round(spot_import_source[i], 4),
            # nimbus issue #631 (Mark Purcell, live finding: a single
            # 71.3 kWh charge block committed 20 hours ahead purely on a
            # secondary source's own price, with nothing published that
            # distinguished "known from the retailer's own near-term
            # forecast" from "extrapolated from a weekly tariff table" --
            # import_price and import_price_raw were byte-identical in
            # every row regardless of which source actually won that
            # period). "primary"/"secondary"/"fallback", one label per
            # period, straight from blend_price_with_secondary_sources()'s
            # own real per-period decision -- see that function's own
            # docstring. "primary" on every row of a single-source
            # install (the overwhelming majority today).
            "import_price_source": import_price_source[i],
            "export_price": round(export_price[i], 4),
            # Same true pre-blend pass-through as import_price_raw above,
            # for the export side -- new field (2026-08-27, nimbus repo
            # issue #216, Mark Purcell's refined ask #1: "Publish
            # export_price_raw (same shape as the existing
            # import_price_raw attribute)").
            "export_price_raw": round(spot_export_source[i], 4),
            # Same #631 per-period source label as import_price_source
            # above, for the export side.
            "export_price_source": export_price_source[i],
            # nimbus #1786: the consolidated forecast for this period, $/kWh,
            # pre-fee like *_price_raw. Published in shadow and live alike.
            "consolidated_import_price": _consolidated_at(
                price_consolidation, "import", i
            ),
            "consolidated_export_price": _consolidated_at(
                price_consolidation, "export", i
            ),
            "bonus_price": round(export_bonus_price[i], 4),
            # The household, 14 Nov 2026: the matched P2P rate itself ($/kWh,
            # 0 where nothing is matched) and the forecast share of export
            # matched (0-1); unlike bonus_price, shown also when P2P pays less
            # than spot. None without matched data.
            "p2p_rate": _p2p_at(p2p_rate, i),
            "p2p_share": _p2p_at(p2p_share, i),
            "load_kw": round(load_kw[i], 3),
            "solar_kw": round(solar_kw[i], 3),
            # nimbus #1807: calibrated quantiles (None when not built).
            "solar_p10_kw": _solar_quantile_at(solar_quantiles, "p10", i),
            "solar_p90_kw": _solar_quantile_at(solar_quantiles, "p90", i),
            # nimbus #1797: the solar and prices the LP counted on after the
            # risk-aversion dials, so a replay can rebuild the plan that ran.
            "solar_effective_kw": _effective_at(plan.effective_solar_kw, i, 3),
            "import_price_effective": _effective_at(plan.effective_import_price, i, 4),
            "export_price_effective": _effective_at(plan.effective_export_price, i, 4),
            "dispatch_direction": dispatch_breakdown[i][0],
            # nimbus #1654 (Mark Purcell, 16 Oct): the battery idle while the
            # grid still flows means "hold": a dispatcher should preserve the
            # battery, not self-consume (which would serve that load from it).
            # nimbus #2066: a charge the plan takes from solar alone, for a
            # dispatcher to self-consume rather than force (see
            # _dispatch_solar_charge()). Both from the home battery's own
            # power (#2573, see dispatch_flags()).
            **dict(
                zip(
                    ("dispatch_hold", "dispatch_solar_charge"),
                    dispatch_flags(
                        home_kw=float(home_net[i]),
                        grid_import_kw=float(corrected_grid_import[i]),
                        grid_export_kw=float(plan.grid_export_kw[i]),
                        grid_to_battery_kw=float(flow_decomp[i]["grid_to_battery"])
                        if flow_decomp
                        else 0.0,
                    ),
                    strict=True,
                )
            ),
            # A tester, 26 Nov 2026: selling mostly solar with a small discharge
            # (see _dispatch_solar_export()).
            "dispatch_solar_export": _dispatch_solar_export(
                float(home_net[i]), float(plan.grid_export_kw[i])
            ),
            # Mark Purcell, 6 Dec 2026: the mode this period means for the
            # site (self_consume, the default; hold; export; import), as the
            # plan carries it (solver_plan.site_modes); see
            # solver_shared.dispatch_mode(). The row's battery_kw, solar_kw,
            # load_kw and grid_import_kw / grid_export_kw beside it are what
            # make the flow up.
            "dispatch_mode": _site_modes[i]
            if i < len(_site_modes)
            else solver_shared.dispatch_mode(
                battery_kw=float(home_net[i]),
                grid_net_kw=float(corrected_grid_import[i])
                - float(plan.grid_export_kw[i]),
            ),
            "dispatch_source_a_label": dispatch_breakdown[i][1],
            "dispatch_source_a_pct": dispatch_breakdown[i][2],
            "dispatch_source_b_label": dispatch_breakdown[i][3],
            "dispatch_source_b_pct": dispatch_breakdown[i][4],
            # Seven-flow decomposition + shadow prices + savings (nimbus
            # issue #264) -- see flow_decomp/flow_econ's own construction
            # above for the full rationale.
            "flow_pv_to_load_kw": round(flow_decomp[i]["pv_to_load"], 3),
            "flow_pv_to_battery_kw": round(flow_decomp[i]["pv_to_battery"], 3),
            "flow_pv_to_grid_kw": round(flow_decomp[i]["pv_to_grid"], 3),
            "flow_battery_to_load_kw": round(flow_decomp[i]["battery_to_load"], 3),
            "flow_battery_to_grid_kw": round(flow_decomp[i]["battery_to_grid"], 3),
            "flow_grid_to_load_kw": round(flow_decomp[i]["grid_to_load"], 3),
            "flow_grid_to_battery_kw": round(flow_decomp[i]["grid_to_battery"], 3),
            # nimbus issue #629 (Mark Purcell): the honest remainder of
            # the battery's own residual discharge once flow_battery_to_
            # grid_kw is capped at what the LP actually exported this
            # period -- never a phantom export again. See
            # _flow_decomposition()'s own docstring for what this
            # genuinely represents (and doesn't claim to represent).
            "flow_battery_to_losses_kw": round(flow_decomp[i]["battery_to_losses"], 3),
            # nimbus issue #641 (Mark Purcell, live verification of
            # #629): the identical bug one level up -- real PV surplus
            # the plan neither stores, exports, nor consumes this
            # period (the LP is curtailing, or the solar forecast
            # exceeds what the plan absorbs). See _flow_decomposition()'s
            # own docstring for the full reasoning.
            "flow_pv_to_curtailment_kw": round(flow_decomp[i]["pv_to_curtailment"], 3),
            # Solar feeding flexible loads and cars: used, not held back.
            "flow_pv_to_flexible_kw": round(flow_decomp[i]["pv_to_flexible"], 3),
            # Solar the plan did not count on because of "Solar forecast
            # risk" -- not curtailed, not lost; see the flow_decomp comment.
            "flow_pv_risk_margin_kw": round(flow_decomp[i]["pv_risk_margin"], 3),
            **flow_econ[i],
            # Real per-period duration (2026-08-17, found while fixing a
            # real bug this same session: the daily-summary dashboard
            # card was hardcoding a flat 0.25h multiplier for every
            # period's own kWh contribution -- correct for the first 24h
            # (TIER1_PERIOD_HOURS=0.25) but WRONG for anything beyond it
            # (TIER2_PERIOD_HOURS=1.0), silently under-counting a coarse-
            # tier period's real kWh by 4x. "Today" is entirely inside
            # the fine tier so was unaffected, but "Tomorrow" spans BOTH
            # tiers -- exposing this field lets any consumer compute real
            # kWh sums correctly regardless of which tier a period falls
            # in, instead of assuming a fixed width.
            "hours": round(period_hours_arr[i], 4),
            "net_cost": round(
                import_price[i] * float(corrected_grid_import[i]) * period_hours_arr[i]
                - export_price[i] * float(plan.grid_export_kw[i]) * period_hours_arr[i]
                - export_bonus_price[i]
                * float(plan.export_bonus_kw[i])
                * period_hours_arr[i],
                4,
            ),
        }
        for i in range(n_periods)
    ]
    if forecast:
        _steady_solar_charge(forecast[0], now)
        # Period 0's mode follows the adjustment above: a brief shortfall
        # under a solar charge is self-consume.
        if forecast[0].get(
            "dispatch_mode"
        ) == solver_shared.DISPATCH_MODE_HOLD and not forecast[0].get("dispatch_hold"):
            forecast[0]["dispatch_mode"] = solver_shared.DISPATCH_MODE_SELF_CONSUME
    flat_fee = sw._cfg_num(cfg, "solver_flat_fee_rate", 0.0)
    price_before_fees(
        forecast,
        import_price,
        [
            sw.import_fee_rate(cfg, sw._local(t).hour) + flat_fee
            for t in grid_times[:n_periods]
        ],
    )
    p2p_short = p2p_block_short(plan, forecast)
    # Mark Purcell's audit, rule 12: every row says why (plan_row_reasons()),
    # after the period-0 adjustments above so period 0's code matches its mode.
    plan_row_reasons(
        forecast,
        getattr(grid, "fixed_export_kw", None),
        float(getattr(grid, "site_import_limit_kw", 0.0) or 0.0),
    )
    # Planned curtailment: each curtailed row's reason, the plan's totals and
    # the day-by-day record against the measured signal (curtailment.py).
    try:
        curtailment_fields = curtailment.publish_fields(
            sw, cfg, plan, forecast, grid_times, period_hours_arr, now
        )
    except Exception:  # noqa: BLE001 - a record never stops the plan being published
        solver_shared._LOGGER.debug("curtailment not published", exc_info=True)
        curtailment_fields = curtailment.unknown_fields()

    # Named cost-component breakdown (2026-08-25, nimbus issue #149) --
    # see compute_cost_breakdown()'s own docstring for the full reasoning.
    cost_breakdown = compute_cost_breakdown(
        net_costs=[period["net_cost"] for period in forecast],
        total_cost=plan_cost,
        degradation_cost_per_kwh=sw._cfg_num(
            cfg, "solver_degradation_cost_per_kwh", 0.0
        ),
        total_throughput_kwh=total_throughput_kwh,
        charge_cost=charge_cost,
        total_charge_kwh=total_charge_kwh,
        discharge_cost_arr=discharge_cost_arr,
        battery_discharge_kw=plan.battery_discharge_kw,
        period_hours=period_hours_arr,
        soc_penalty_cost=plan.soc_penalty_cost,
        grid_import_excess_penalty_cost=plan.grid_import_excess_penalty_cost,
    )

    cost_breakdown_by_day = compute_cost_breakdown_by_day(
        days=[str(period["time"])[:10] for period in forecast],
        net_costs=[period["net_cost"] for period in forecast],
        battery_charge_kw=plan.battery_charge_kw,
        battery_discharge_kw=plan.battery_discharge_kw,
        period_hours=np.asarray(period_hours_arr, dtype=float),
        charge_cost=charge_cost,
        degradation_cost_per_kwh=sw._cfg_num(
            cfg, "solver_degradation_cost_per_kwh", 0.0
        ),
        discharge_cost_arr=discharge_cost_arr,
        breakdown=cost_breakdown,
    )

    # Cost-band diagnostic (2026-08-25, nimbus issue #147) -- see
    # compute_cost_band()'s own docstring for the full reasoning.
    # nimbus #1704: the plan's own P2P bonus per period, so the band sits on
    # the plan cost's basis.
    _n_band = len(period_hours_arr)
    _bonus_credit = (
        np.asarray(export_bonus_price, dtype=float)[:_n_band]
        * np.asarray(plan.export_bonus_kw, dtype=float)[:_n_band]
        * np.asarray(period_hours_arr, dtype=float)
    )
    cost_band = compute_cost_band(
        period_hours=period_hours_arr,
        load_lower_kw=np.array(load_lower_kw),
        load_upper_kw=np.array(load_upper_kw),
        solar_kw=np.array(solar_kw),
        import_price=np.array(import_price),
        export_price=np.array(export_price),
        charge_committed_kw=plan.battery_charge_kw,
        discharge_committed_kw=plan.battery_discharge_kw,
        charge_cost=charge_cost,
        discharge_cost_arr=discharge_cost_arr,
        final_soc_kwh=float(plan.battery_soc_kwh[-1]),
        salvage_value=salvage_value,
        # nimbus issue #493: this read-only #630 diagnostic takes a
        # single flat limit for its whole window by design -- see
        # main()'s own comment where static_import_limit_kw/
        # static_export_limit_kw are captured, kept deliberately
        # separate from the real per-period envelope-resolved arrays
        # GridConfig itself now uses for the actual dispatch decision.
        import_limit_kw=static_import_limit_kw,
        export_limit_kw=static_export_limit_kw,
        bonus_credit=float(_bonus_credit.sum()),
    )
    # nimbus issue #630 (Mark Purcell: "a band 75 times wider than the
    # day's bill tells a household nothing" -- the full 96h band is real
    # (its own width is earned from the load forecast's own confidence
    # interval widening the further out a period sits), but a household
    # reading it next to "the next 24 hours cost $4.67" has no way to
    # tell that the $349 width is mostly coming from periods 2-4 days
    # out. Same compute_cost_band(), same inputs, just sliced to
    # whichever periods fall inside the first 24 real hours -- an
    # honest, cheap re-use of the exact same re-costing machinery, not a
    # new band formula. final_soc_kwh is the plan's own SoC AT the 24h
    # mark (not the 96h terminal SoC) so the salvage-value term prices
    # what the battery is actually worth at THIS band's own horizon end.
    n_24h = periods_within_hours(period_hours_arr, 24.0)
    cost_band_24h = compute_cost_band(
        period_hours=period_hours_arr[:n_24h],
        load_lower_kw=np.array(load_lower_kw)[:n_24h],
        load_upper_kw=np.array(load_upper_kw)[:n_24h],
        solar_kw=np.array(solar_kw)[:n_24h],
        import_price=np.array(import_price)[:n_24h],
        export_price=np.array(export_price)[:n_24h],
        charge_committed_kw=plan.battery_charge_kw[:n_24h],
        discharge_committed_kw=plan.battery_discharge_kw[:n_24h],
        charge_cost=charge_cost,
        discharge_cost_arr=discharge_cost_arr[:n_24h],
        final_soc_kwh=float(plan.battery_soc_kwh[n_24h - 1]),
        salvage_value=salvage_value,
        import_limit_kw=static_import_limit_kw,
        export_limit_kw=static_export_limit_kw,
        bonus_credit=float(_bonus_credit[:n_24h].sum()),
    )
    # nimbus issue #630's second ask ("say on the sensor whether any
    # risk-aversion term is active"): a plain, honest boolean -- true
    # only when at least one of the three configured weights is genuinely
    # nonzero, so a reader doesn't have to cross-reference three separate
    # published numbers to answer "is anything actually being hedged
    # against right now."
    risk_aversion_active = bool(
        risk_aversion > 0.0
        or import_price_risk_aversion > 0.0
        or export_price_risk_aversion > 0.0
    )

    # Binding-constraint diagnostics (2026-08-18, Mark Purcell's audit
    # item #3; relabelled 2026-08-24, see compute_binding_constraint_
    # label()'s own docstring near resolve_max_discharge_kw for the
    # full "pinned at zero vs pinned at the real ceiling" story).
    # nimbus issue #493: export_limit_kw/import_limit_kw are now the real
    # per-period envelope-resolved arrays -- period 0's own value is the
    # correct "what's binding RIGHT NOW" bound to compare against
    # (matches this function's own existing period_hours_arr[0] usage
    # right below).
    # nimbus issue #921: period 0's own P2P commitment, when there is
    # one, so the label can name the pin instead of reporting its own
    # bound table's blind spot as an unexpected solver state.
    _fixed_export_now = (
        float(grid.fixed_export_kw[0])
        if grid.fixed_export_kw is not None and len(grid.fixed_export_kw) > 0
        else None
    )
    binding_now, binding_now_value_per_kwh = compute_binding_constraint_label(
        plan,
        export_limit_kw[0],
        import_limit_kw[0],
        max_charge_kw,
        max_discharge_kw,
        period_hours_arr[0],
        _fixed_export_now,
    )
    # Earliest export_bonus_cap_<date> entry (ISO date strings sort
    # correctly as plain strings) is always tonight's/the current cap --
    # None when the two-tier export bonus mechanism isn't active at all.
    _p2p_cap_keys = sorted(
        k
        for k in plan.duals
        if k.startswith("export_bonus_cap_") and k != "export_bonus_cap_global"
    )
    p2p_volume_cap_shadow_price = (
        round(plan.duals[_p2p_cap_keys[0]], 4) if _p2p_cap_keys else None
    )

    _diag_757_battery_forecast = build_per_battery_forecast(
        plan, grid_times, n_periods, battery_capacity_by_name
    )
    solver_shared._LOGGER.debug(
        "Nimbus #757 diag: about to ha_post_state(%s) with batteries=%s (plan id=%x)",
        ENTITY_ID,
        [b["name"] for b in _diag_757_battery_forecast],
        id(plan),
    )
    # nimbus #2684: beside the payload, not in it (see set_publish_extras).
    _live, _diagnostics = shadow_price_breakdown(plan)
    solver_shared.set_publish_extras(ENTITY_ID, live=_live, diagnostics=_diagnostics)
    sw.ha_post_state(
        ENTITY_ID,
        round(float(net_battery[0]), 3),
        {
            "unit_of_measurement": "kW",
            "device_class": "power",
            "state_class": "measurement",
            "friendly_name": "Nimbus Solver Battery Forecast",
            # This plan sensor gets source_sensor and signal_role too (nimbus
            # #189). Its role is "battery", and its source_sensor is the live
            # SoC the LP solves forward from.
            "signal_role": "battery",
            "source_sensor": cfg["solver_battery_soc_sensor"],
            "forecast": forecast,
            # nimbus issue #563 item 5 -- see build_per_battery_
            # forecast()'s own docstring for the full reasoning.
            # nimbus issue #757 diag: reusing the exact same list computed
            # and logged just above, instead of a second, separate call --
            # guarantees the diagnostic log and the real published value
            # are provably the same object, not two independent
            # computations that could theoretically diverge.
            "batteries": _diag_757_battery_forecast,
            "status": plan.status,
            # nimbus #1751: whether the plan is one-way (#238 / #1535), and
            # how many direction pairs are still two-way when it is not.
            "direction_exclusivity": getattr(
                plan, "direction_exclusivity", "not_checked"
            ),
            "direction_two_way_pairs": getattr(plan, "direction_two_way_pairs", 0),
            # What the rule for a change of mode in period 0 did
            # (solver_plan.period0_mode_gate) and what the change earns, $.
            "period0_hysteresis": getattr(plan, "period0_hysteresis", "off"),
            "period0_hysteresis_delta": getattr(plan, "period0_hysteresis_delta", None),
            # nimbus #1654 step 1, a record: whether period 0's Hold pays
            # (solver_plan.period0_hold_check) and by how much, $.
            "period0_hold_check": getattr(plan, "period0_hold_check", "not_holding"),
            "period0_hold_check_delta": getattr(plan, "period0_hold_check_delta", None),
            # nimbus #2573: the home battery's own planned power now (+
            # discharge, - charge). The state stays the fleet total; a
            # dispatcher driving the house inverter follows this one. On a
            # site with no battery participant it equals the state.
            "home_battery_kw": round(float(home_net[0]), 3) if len(home_net) else 0.0,
            # nimbus #1753: the last period each side's price comes from the
            # provider's own forecast; later periods are Nimbus's estimate.
            "import_price_provider_until": import_price_provider_until,
            "export_price_provider_until": export_price_provider_until,
            # nimbus #1793: always present (None when the source publishes
            # no refresh stamp), so the key never appears and vanishes.
            "price_source_freshness": price_source_freshness,
            # nimbus #1786: mode, sources, method, spread and running error.
            "price_consolidation": _price_consolidation_attribute(price_consolidation),
            # nimbus #2190: every source's RRP compared per interval; a
            # report only. Always present (None with under two sources).
            "rrp_crosscheck": rrp_crosscheck,
            # nimbus #1797: the two-stage stochastic solve -- in shadow it
            # changes nothing else on this sensor; with
            # switch.nimbus_solver_stochastic_dispatch on and the solve
            # optimal, this plan IS its p50 trajectory. Always present (None
            # until a first stochastic solve), so the keys never vanish.
            "stochastic": stochastic,
            "stochastic_period0_battery_kw": (stochastic or {}).get(
                "stage1_battery_kw"
            ),
            # nimbus #1797: each solar scenario's battery % ahead, aligned
            # with `forecast`'s rows (the Solver tab's envelope chart).
            # Unrecorded, like `forecast`: a projection, not history.
            "stochastic_paths": stochastic_paths,
            # nimbus #1807: method, and per lead bucket the samples, the
            # ratio quantiles and their leave-one-day-out coverage. Always
            # present, so the key never appears and vanishes.
            "solar_quantile_calibration": (solar_quantiles or {}).get("calibration"),
            # Household, 14 Oct 2026: "charge by" -- the target, the next
            # deadline the plan reaches, and how far short it lands there.
            **solver_shared.charge_by_summary(
                cfg, forecast, _diag_757_battery_forecast
            ),
            # Household, 14 Oct 2026: the charge this plan intends before the
            # next P2P block, so a plan that keeps deferring shows on the
            # Solver tab's chart (period 0 alone drew 0 all morning).
            **solver_shared.charge_before_block_summary(
                grid.fixed_export_kw,
                corrected_battery_charge_kw,
                [row.get("hours") for row in forecast],
                [row.get("time") for row in forecast],
                fleet_capacity_kwh,
                charge_discharge_efficiency,
            ),
            # nimbus issue #756-golden-CI-flake: rounded to match every
            # sibling KPI's own precision (total_cost_with_fixed_costs,
            # cost_breakdown, cost_band all round to 4dp) -- HiGHS's LP
            # solve is not bit-for-bit deterministic run to run (observed
            # directly: two CI runs of the identical frozen-time fixture
            # differed at ~1e-13, e.g. 26.987417226270225 vs
            # 26.98741722627023), which previously leaked straight through
            # this one unrounded field into the golden-output guardrail
            # test and any real dashboard/history consumer. Internal
            # residual math (compute_cost_breakdown()'s own
            # terminal_value_credit) still uses the raw, unrounded
            # plan.total_cost above -- only the published value changes.
            "total_cost": round(plan_cost, 4) if plan_cost is not None else None,
            # Household, 20 Oct 2026: the export floor's penalty, left out of
            # total_cost and cost_breakdown (see plan_cost above).
            "export_floor_penalty": round(export_floor_penalty, 4),
            # Household, 20 Oct 2026: let the inverter soak up all spare solar
            # this period (see absorb_surplus()).
            "absorb_surplus": absorb_now[0],
            "absorb_surplus_reason": absorb_now[1],
            # A P2P block the battery cannot deliver in full (p2p_block_short()).
            **p2p_short,
            # Why period 0 does what it does: the code (see ROW_REASONS) and
            # the same in words; every forecast row carries its own `reason`.
            "reason_now_code": forecast[0].get("reason") if forecast else None,
            "reason_now": reason_text(forecast, 0),
            # What the plan holds back now and why, what it expects to hold
            # back today and tomorrow, and the record (curtailment.py).
            **curtailment_fields,
            "total_cost_with_fixed_costs": round(total_cost_with_fixed_costs, 4),
            "cost_breakdown": cost_breakdown,
            # nimbus #1704: the same, per local day.
            "cost_breakdown_by_day": cost_breakdown_by_day,
            "cost_band": cost_band,
            # nimbus issue #630: the same band, real-costed against only
            # the periods inside the next 24 real hours -- see this
            # sensor's own construction above for why the 96h band alone
            # is uninformative next to a household's own "what will
            # today cost" question. None whenever the 96h band's own
            # re-costing failed (same honest-diagnostic contract as
            # cost_band itself).
            "cost_band_24h": cost_band_24h,
            "p2p_match_fraction": round(match_fraction, 4),
            "risk_aversion": risk_aversion,
            "import_price_risk_aversion": import_price_risk_aversion,
            "export_price_risk_aversion": export_price_risk_aversion,
            # nimbus issue #630's second ask: whether any of the three
            # risk-aversion weights immediately above is actually
            # nonzero right now -- so a reader can tell "these numbers
            # are shown but inactive" from "these numbers are shaping
            # the plan" without doing that comparison themselves.
            "risk_aversion_active": risk_aversion_active,
            # Nimbus issue #205 (Mark Purcell, 2026-08-26): asked for an
            # entity exposing the terminal-value stack so overnight
            # reserve size can be regressed against price data without
            # pulling the full diagnostic each session. salvage_value is
            # the configured $/kWh rate terminal_value_breakpoints_for()
            # derives its curve from (see solver/elements.py's own
            # BatteryConfig docstring); degradation_cost_per_kwh is the
            # other half of the marginal-discharge economics driving the
            # same reserve decision. Both are the flat, currently-active
            # per-solve values, not a historical series.
            "salvage_value": salvage_value,
            "degradation_cost_per_kwh": sw._cfg_num(
                cfg, "solver_degradation_cost_per_kwh", 0.0
            ),
            "total_charge_kwh": round(total_charge_kwh, 2),
            "total_discharge_kwh": round(total_discharge_kwh, 2),
            "total_throughput_kwh": round(total_throughput_kwh, 2),
            "equivalent_full_cycles": round(equivalent_full_cycles, 3),
            # Nimbus issue #168 (Mark Purcell, 2026-08-25): "a user reading
            # solver_efficiency_percent = 95 would reasonably interpret it
            # as one-way... and get the arithmetic wrong." These four
            # fields pin down the exact convention this entity's own
            # forecast[].battery_kw and totals above already use, verified
            # against real live data (residual < 0.5 kWh over 100+ kWh
            # throughput on Mark's own atomic snapshot):
            # battery_kw is AC-side (grid-side of the inverter), and
            # solver_efficiency_percent is a ROUND-TRIP figure applied as
            # sqrt(round_trip) to each direction independently -- see
            # charge_discharge_efficiency's own comment above.
            "battery_kw_side": "AC",
            # Nimbus issue #197 (Mark Purcell, 2026-08-26): battery_kw's own
            # sign wasn't documented anywhere, and its convention here is
            # the opposite of what a reader would naturally assume --
            # net_battery = discharge_kw - charge_kw above, so POSITIVE
            # means discharging and NEGATIVE means charging. Mark had to
            # reverse-derive this from his own SoC data before he could
            # trust an external analysis built on this field.
            "battery_kw_sign_convention": "positive_discharge_negative_charge",
            "efficiency_convention": "round_trip_symmetric_sqrt",
            # nimbus #237: the blend algorithm, published. Primary-preferring
            # (#239): the primary is used unblended wherever it has real
            # coverage, and a secondary only fills periods it doesn't cover.
            # An unweighted mean once inverted import and export and planned
            # simultaneous import and export. See
            # blend_price_with_secondary_sources().
            "price_blend_algorithm": "primary_preferring_fallback_to_secondary_mean",
            "charge_efficiency": round(charge_discharge_efficiency, 4),
            "discharge_efficiency": round(charge_discharge_efficiency, 4),
            # $ value of the AC-bus losses these efficiencies imply over
            # this horizon's own total_charge_kwh/total_discharge_kwh --
            # matches Mark's own Kirchhoff reconciliation formula
            # (tc*(1-eff) + td*(1/eff-1)), the expected gap between
            # AC-side source/sink sums once real inverter losses are
            # accounted for.
            "ac_bus_losses_kwh": round(
                total_charge_kwh * (1 - charge_discharge_efficiency)
                + total_discharge_kwh * (1 / charge_discharge_efficiency - 1),
                3,
            ),
            "p2p_recent_avg_volume_kwh": round(p2p_recent_volume_kwh, 2),
            # nimbus issue #567: real-time visibility for the dashboard's
            # own "$$$" spike indicator -- True whenever a spike is
            # DETECTED (price threshold or alert entity), independent of
            # whether the household has armed the discharge override.
            "price_spike_active": price_spike_active,
            # Nimbus issue #128 (Mark Purcell): rolling actual-vs-forecast
            # solar ratio, catches implicit inverter AC-side clipping
            # #114's own curtailment switch can't see. None when
            # solver_solar_power_sensor isn't configured, or when no
            # prediction has resolved yet -- both honest no-ops, never
            # a fabricated 1.0.
            "solar_delivery_ratio": (solar_delivery or {}).get("solar_delivery_ratio"),
            "solar_delivery_sample_count": (solar_delivery or {}).get(
                "solar_delivery_sample_count", 0
            ),
            "solar_delivery_underperforming": (solar_delivery or {}).get(
                "solar_delivery_underperforming", False
            ),
            # nimbus issue #1259: the index-0-vs-index-1 solar
            # disagreement measurement, as ONE nested dict and only when
            # it actually ran. Absent rather than None when the switch is
            # off (the default), deliberately: an always-present null
            # would widen the attribute surface of this entity, and every
            # golden-master snapshot with it, for a measurement no
            # install has asked for yet. See update_solar_nowcast_
            # disagreement()'s own docstring for what each field means
            # and why the mechanism #1259 originally proposed was
            # rejected instead of built.
            **(
                {"solar_nowcast_check": (solar_delivery or {})["solar_nowcast_check"]}
                if (solar_delivery or {}).get("solar_nowcast_check") is not None
                else {}
            ),
            "load_summed_18_now_kw": round(summed_18_now_kw, 3),
            "load_whole_house_cross_check_now_kw": round(whole_house_now_kw, 3)
            if whole_house_now_kw is not None
            else None,
            # nimbus issue #429 (Mark Purcell): the two fields above are
            # DELIBERATELY forecast-vs-forecast (sum of 18 circuit models
            # vs the whole-house meter's own separate forecast model) --
            # genuinely useful for catching a missing/misconfigured
            # circuit, but neither is a live meter reading despite what
            # "cross_check" suggests (confirmed live: Mark's own report
            # read load_whole_house_cross_check_now_kw as "the real
            # whole-house meter", a real, understandable misreading given
            # the name). This is the genuine live reading, so a real
            # forecast-vs-reality check is finally possible; additive
            # only, doesn't change either existing field's own value.
            "load_whole_house_live_now_kw": round(live_load_kw, 3)
            if live_load_kw is not None
            else None,
            "failed_load_entities": failed_load_entities,
            # NEW (2026-08-24, issue #105) -- same dual-publication
            # convention as failed_load_entities/load_forecast_source_
            # error immediately below: present here AND on sensor.
            # nimbus_household_load_total_forecast.
            "load_forecast_warnings": load_forecast_warnings,
            # None on success -- real fix for nimbus repo issue #66
            # ("no attribute on sensor.nimbus_solver_battery_forecast
            # telling the operator the sensor shape they wired in was
            # rejected"). Present here (this entity) AND on sensor.
            # nimbus_household_load_total_forecast above -- the issue
            # named both.
            "load_forecast_source_error": load_forecast_error,
            # NEW (2026-08-25, nimbus issues #148/#116) -- present here AND
            # on sensor.nimbus_household_load_total_forecast above, same
            # dual-publication convention as the two fields immediately
            # above. See this field's own construction site (near
            # solver_load_forecast_entities, above) for the full reasoning.
            "load_forecast_source_used": load_forecast_source_used,
            # nimbus issue #937 item 4: WHICH forecast the LP consumed, as
            # distinct from which sensors it was read from just above.
            #
            # Seven keys rather than one nested dict, because these are scalars a
            # dashboard template and an apexcharts series can read directly, and
            # because `sensor_flattened.py`'s own rule (see its comment on
            # `load_forecast_source_used`) is that a flattened child needs a
            # scalar. Always present, always all seven -- #589.
            #
            # `load_forecast_persistence_weight` is the one that says whether
            # anything actually changed: 0.0 means the LP consumed the ML
            # forecast unaltered, which is every install that has not moved
            # `select.nimbus_solver_load_forecast_source_policy` off `off`.
            **_load_forecast_source_attributes(load_forecast_source_decision),
            # NEW (2026-08-25, issue #112) -- present here AND on sensor.
            # nimbus_household_load_total_forecast above (see that
            # field's own comment for the full reasoning). Directly
            # comparable to horizon_hours below: a smaller coverage
            # means part of this plan's own load input is
            # resample_forecast()'s flat-hold padding, not real.
            "load_forecast_coverage_hours": round(load_forecast_coverage_hours, 1)
            if load_forecast_coverage_hours is not None
            else None,
            "n_clamped_periods": n_clamped,
            "n_periods": n_periods,
            "horizon_hours": round(horizon_days * 24, 1),
            "solve_seconds": round(solve_seconds, 2),
            # nimbus #652: the problem's size beside the solve time, so a
            # slower solve can be told apart from a bigger problem (more
            # batteries, more loads). Taken from the plan build_plan() just
            # solved. Controllable loads are counted per kind, thermal
            # included (#773: the total once omitted thermal loads and
            # misled an investigation); n_controllable_loads stays the sum.
            "solve_diagnostics": {
                "n_batteries": len(plan.batteries),
                "n_periods": n_periods,
                "n_controllable_loads": len(plan.sheddable_loads)
                + len(plan.adequacy_loads)
                + len(plan.thermal_loads),
                "n_sheddable_loads": len(plan.sheddable_loads),
                "n_adequacy_loads": len(plan.adequacy_loads),
                "n_thermal_loads": len(plan.thermal_loads),
                # nimbus issue #1386: which thermal loads had their HARD
                # "must reach target by the deadline" guarantee relaxed this
                # cycle, because the hard-constrained solve came back
                # infeasible and network.py retried with a soft shortfall
                # price instead.
                #
                # network.py already logs a WARNING naming them, so this is
                # not about visibility in the moment -- it is about the
                # moment being gone. Production's own error log is truncated
                # at every container restart (measured on #1360: read at
                # 18:18 AEST it began at 16:09, 2 h 8 min of history), so a
                # log line cannot answer "how often has this been
                # happening". The recorder keeps this attribute, so it can.
                #
                # That matters because the natural cause of REPEATED
                # relaxation is configuration rather than weather --
                # thermal_max_power_kw too low for the window, a window too
                # narrow for the tank, or a learned heating_rate_c_per_kwh
                # that has drifted low. Each makes the constraint
                # permanently unsatisfiable, and each is absorbed silently by
                # the retry on every cycle: the household sees "hot water is
                # sometimes not hot" with nothing to look at. A rate visible
                # in history is what turns that into a diagnosable pattern.
                #
                # #774's argument for making the guarantee a HARD constraint
                # was that a bound cannot be traded away by a tie-break or an
                # objective-weight bug. That argument covers the bound and
                # says nothing about the retry -- which is the one event that
                # turns the guarantee soft for a cycle.
                #
                # A list rather than a count, because WHICH load matters on a
                # multi-load install and a count cannot say. Empty list =
                # nothing relaxed, which is the normal case and is
                # distinguishable from the field being absent on an older
                # release.
                "thermal_guarantee_relaxed": list(
                    getattr(plan, "thermal_guarantee_relaxed", []) or []
                ),
                # A battery whose departure target could not be reached
                # even charging flat out, and how many kWh short the plan
                # lands at the deadline. Empty = every target reachable.
                "departure_target_shortfall_kwh": {
                    name: round(float(kwh), 3)
                    for name, kwh in (
                        getattr(plan, "departure_target_shortfall_kwh", {}) or {}
                    ).items()
                },
                # nimbus issue #485 acceptance criterion 3: "Diagnostics
                # show household_mode alongside the plan" -- so a plan can
                # be read knowing which mode produced it. Resolved live
                # from select.nimbus_household_mode via the solver-config
                # bridge; None on an install whose select entity has not
                # come up yet, which is honest rather than defaulting to
                # "home" and implying a mode was actually in force.
                "household_mode": cfg.get("household_mode"),
                # nimbus issue #1013. The dial derates capacity now, so
                # the number the solver actually planned against is no
                # longer the number on the dashboard -- and a household
                # that cannot see the difference cannot tell the fix
                # landed. Both are published, not just the result: a lone
                # "119.76" is indistinguishable from someone having
                # retyped the nameplate.
                "battery_soh_percent": sw._cfg_num(
                    cfg, "solver_battery_soh_percent", 100.0
                ),
                "battery_nameplate_capacity_kwh": round(
                    sw._cfg_num(cfg, "solver_battery_capacity_kwh", 0.0), 3
                ),
                "battery_effective_capacity_kwh": round(
                    sw.resolve_effective_capacity_kwh(cfg), 3
                ),
                # nimbus #1179: the blend-calibration outcome on HEALTHY
                # cycles too, so a failure's fallback can be compared with a
                # base rate (#1229, #1291). Published rather than logged:
                # the error log is truncated at every restart, and this
                # sensor's history is what a #1179 investigation counts.
                # Four scalars; no entity added.
                "calibration_min_weight_fallback": plan.calibration_min_weight_fallback,
                "calibration_fallback_reason": plan.calibration_fallback_reason,
                "calibration_weight_used": plan.calibration_weight_used,
                # nimbus issue #1179: the HEALTHY cycle's own simplex
                # iteration count, under the SAME key name the failure
                # warning prints (`simplex_iterations=...`), so the two are
                # read side by side without a translation step.
                #
                # This is what makes a failing cycle's count mean anything.
                # Measured while building this: a small synthetic LP solves
                # optimally at simplex_iteration_count == 0, because presolve
                # finishes it -- so "0 iterations" is not self-evidently a
                # rejection. It is only a rejection relative to what this
                # install's own healthy cycles cost -- and that baseline is
                # INSTALL-SPECIFIC, which the first version of this comment
                # got wrong: #773's 12k-214k was devhub's 1,312-binary
                # lexicographic model. Measured on the reference household's
                # production install (nimbus #1360, 3,629 healthy cycles on
                # v0.94.429): median 0, max 94 -- so there a failing cycle
                # reading ~0 is indistinguishable from a healthy one on this
                # field. Read it against this install's own recorded history,
                # never against a number written here.
                "simplex_iterations": plan.iterations,
                # nimbus #1360: see _CYCLE_COUNTS. Monotonic per process, so
                # a jump in solver_failures between two healthy rows is the
                # episode, readable from recorder history after a restart.
                "solves_attempted": _CYCLE_COUNTS["solves_attempted"],
                "solver_failures": _CYCLE_COUNTS["solver_failures"],
                "last_failure_raw_status": _LAST_FAILURE["raw_status"],
                "last_failure_at": _LAST_FAILURE["at"],
                # nimbus #1360: an Unknown that #1723's retry rescued is not
                # a failure, so without these a mitigated episode leaves no
                # record once the log is gone.
                "unknown_retries": lp.UNKNOWN_RETRIES["attempted"],
                "unknown_retries_recovered": lp.UNKNOWN_RETRIES["recovered"],
                # nimbus issue #1784: the solar running-low gate, judged by
                # build_solar_arrays() this cycle. One fixed-shape dict of
                # scalars (active, reason, reference source, the 30-minute
                # actual average, p50 now and 30 minutes earlier, the
                # reference, the ratio, since when, periods lowered and how
                # many members took each path), so it cannot grow. `reason`
                # says why it was or was not judged ("judged", "off",
                # "no_solar_power_sensor", "no_reference", "below_minimum",
                # "no_history", "recorder_behind", "error").
                "solar_running_low": solar_running_low.published_result(),
            },
            "generated_at": now.isoformat(),
            "binding_constraint_now": binding_now,
            "binding_constraint_shadow_price": binding_now_value_per_kwh,
            # nimbus issue #662: same period_hours_arr[0] correction as
            # the per-period "shadow_price" field above -- see that
            # field's own comment for the full mechanism/verification.
            "energy_shadow_price_now": round(
                plan.duals.get("power_balance_t0", 0.0) / period_hours_arr[0], 4
            ),
            "p2p_volume_cap_shadow_price": p2p_volume_cap_shadow_price,
            # nimbus #1654, option C: the soft reserve's own value now. At the
            # reserve floor the energy price above is the reserve talking
            # (18 Oct 05:26-05:31: $9.29 and $45.66/kWh), not a market price.
            **_reserve_shadow_now(plan),
            # nimbus issue #2651: the overnight need this plan was built on
            # (one dict of scalars). Not published while the setting is off.
            **battery_soc.published_overnight_need(),
            # nimbus issue #493 (Signals 4/7 of #489, item 1): period 0's
            # own copy of the per-period envelope_import_limit_kw/
            # envelope_export_limit_kw fields above -- same "period 0
            # copy for backward-compatible one-glance reading" convention
            # energy_shadow_price_now already establishes.
            "envelope_import_limit_kw": round(float(import_limit_kw[0]), 3),
            "envelope_export_limit_kw": round(float(export_limit_kw[0]), 3),
            **_risk_aversion_effect_now(plan, solar_kw, import_price, export_price),
        },
    )
    cross_check_str = (
        f"{whole_house_now_kw:.2f}kW"
        if whole_house_now_kw is not None
        else "unavailable"
    )
    coverage_str = (
        f"{load_forecast_coverage_hours:.1f}h"
        if load_forecast_coverage_hours is not None
        else "unknown"
    )
    # Issue #389 (Mark Purcell, live install, v0.94.125): _infeasible_plan()
    # returns total_cost=None, and this status line crashed every cycle for
    # 41 minutes formatting it with .2f (TypeError: unsupported format
    # string passed to NoneType.__format__) -- the plan itself had already
    # been correctly pushed with status="infeasible" by this point, so the
    # ONLY thing failing was this trailing log line, but it took down the
    # rest of main() (quality report / counterfactual / efficiency backtest
    # sensor updates) with it every single cycle. total_cost_with_fixed_costs
    # is already None-safe (built via `plan.total_cost or 0.0` above), it's
    # plan.total_cost itself on this line that wasn't guarded.
    total_cost_str = f"{plan.total_cost:.2f}" if plan.total_cost is not None else "n/a"
    print(
        f"[{now.isoformat()}] pushed {ENTITY_ID}: status={plan.status} "
        f"n_periods={n_periods} horizon={horizon_days * 24:.1f}h "
        f"load_forecast_coverage={coverage_str} solve_time={solve_seconds:.2f}s "
        f"total_cost={total_cost_str} total_cost_with_fixed={total_cost_with_fixed_costs:.2f} "
        f"p2p_match_fraction={match_fraction:.3f} net_battery_now={net_battery[0]:.2f}kW "
        f"summed_18_loads_now={summed_18_now_kw:.2f}kW whole_house_cross_check={cross_check_str} "
        f"previous_plan_found={previous_plan is not None} "
        f"binding_now={binding_now!r} energy_shadow_price_now={plan.duals.get('power_balance_t0', 0.0) / period_hours_arr[0]:.4f} "
        f"p2p_volume_cap_shadow_price={p2p_volume_cap_shadow_price}"
    )


# --- moved from solver_writer.py (#2289 item 6, step 6): the offer curve and flex signals ---


#: nimbus #2132: a sweep slower than this, s, is refreshed only every
#: OFFER_CURVE_SLOW_REFRESH_S rather than every cycle. Half a solver tick.
OFFER_CURVE_SLOW_SECONDS = 30.0


#: Under sensor.nimbus_offer_curve's 300 s staleness, with room for a sweep.
OFFER_CURVE_SLOW_REFRESH_S = 180.0


_LAST_OFFER_CURVE: dict[str, float | None] = {"at": None, "seconds": None}


def sweep_offer_curve(plan, now: float):
    """nimbus #2132: `plan` with its deferred offer curve swept (#2121), or
    left unswept this cycle when the last sweep took longer than
    OFFER_CURVE_SLOW_SECONDS and the published curve is younger than
    OFFER_CURVE_SLOW_REFRESH_S -- publish_offer_curve() then leaves the last
    curve in place. Swept every cycle (`now` is time.monotonic()), a slow
    sweep -- 58 to 67 s on a two-battery shared-charger site with six
    adequacy loads -- ran beside Home Assistant taking in the plan just
    published, and stretched the cycle to about 90 s, so every other solver
    tick was skipped. The curve informs offers; dispatch never reads it."""
    if plan.offer_curve_deferred is None:
        return plan
    at, seconds = _LAST_OFFER_CURVE["at"], _LAST_OFFER_CURVE["seconds"]
    if (
        at is not None
        and seconds is not None
        and seconds > OFFER_CURVE_SLOW_SECONDS
        and now - at < OFFER_CURVE_SLOW_REFRESH_S
    ):
        return plan
    try:
        swept = network.complete_offer_curve(plan)
    except ValueError as err:
        # 29 Oct 2026, the reference household: one re-solve in the sweep
        # ended 'Unknown' and the error failed the whole cycle, after the
        # plan was published. The curve is left as last published instead.
        solver_shared._LOGGER.warning(
            "Nimbus offer curve: not swept this cycle (%s)", err
        )
        return plan
    _LAST_OFFER_CURVE.update(at=now, seconds=swept.offer_curve_sweep_seconds)
    return swept


def publish_offer_curve(plan) -> None:
    """nimbus issue #494 (Signals 5/7 of #489): pushes sensor.nimbus_
    offer_curve when build_plan() actually computed one this cycle
    (switch.nimbus_solver_offer_curve_enabled on) -- no-op otherwise,
    same "None means not computed this cycle" convention Plan.grid_
    signals already uses for #491. Called from main() right after
    publish_plan() -- deliberately a small standalone push rather than
    threaded through publish_plan()'s own already-long parameter list,
    since this needs nothing beyond the plan itself.

    State is period 0's own real grid_import_kw -- a live, dashboard-
    visible instance of #494's own "curve at the current retail price
    equals the main plan's period-0 import" consistency check, not a
    separately-derived figure that could silently drift from it.

    `import_curve`/`export_curve` (nimbus issue #706, superseding #677's
    own dict shape): a list of self-contained band objects --
    `{"price_lower", "price_upper", "kw"}`, one per real breakpoint --
    not a `{price: kW}` dict with a SEPARATE parallel `_ranging` dict
    correlated only by a rounded 4dp price-string key. That key-based
    design is what let two distinct real sweep points that happened to
    round to the identical displayed price silently collide -- one
    kept, the other genuinely dropped, no warning strong enough to make
    that anything but real, live data loss (confirmed on this
    household's own real data, six collisions in one solve cycle, one
    of them ~0.8 kW apart -- not float noise). A list of bands has
    nothing to collide on: every real breakpoint keeps its own real
    (price range, kW) pair, always, with no dedup logic needed
    anywhere. Still price-sorted ascending (network.py's own walk
    output order, unchanged). `price_lower`/`price_upper` are `None`
    only for a band whose own ranging interval came back invalid at
    that step (see `LPResult.sweep_cost_with_ranging()`'s own
    docstring); `kw` is always the real solved value regardless.

    `price_limits` (nimbus issue #705): the real AEMO NEM domain the walk
    itself is bounded by (`network._OFFER_CURVE_DOMAIN_MIN`/`_MAX`), as
    a genuine JSON object rather than only ever living as a Python
    constant a dashboard/consumer has no way to read -- so a household
    (or a future correction, if AEMC's own multi-year MPC escalation
    moves the real cap again) can see exactly what domain this cycle's
    curve was walked against without reading this module's own source.
    """
    if plan.offer_curve_import is None or plan.offer_curve_export is None:
        return
    import_curve = _build_offer_curve_bands(
        plan.offer_curve_import, plan.offer_curve_import_ranging
    )
    export_curve = _build_offer_curve_bands(
        plan.offer_curve_export, plan.offer_curve_export_ranging
    )
    _solver_writer().ha_post_state(
        "sensor.nimbus_offer_curve",
        round(float(plan.grid_import_kw[0]), 3),
        {
            "unit_of_measurement": "kW",
            "friendly_name": "Nimbus Offer Curve",
            "import_curve": import_curve,
            "export_curve": export_curve,
            "price_limits": {
                "market_floor_price": network._OFFER_CURVE_DOMAIN_MIN,
                "market_price_cap": network._OFFER_CURVE_DOMAIN_MAX,
                # nimbus issue #1293: found by the codebase-wide grep that
                # #1253's "zero hardcoded currency strings" claim should have
                # run, and fixed the OPPOSITE way to every other site.
                #
                # These two numbers are AEMO's own Market Floor Price and
                # Market Price Cap -- Australian market constants, not this
                # household's money. Resolving them against
                # `hass.config.currency` would relabel a genuinely-AUD figure
                # as EUR on a European install, which is a false statement
                # about the value rather than a localisation. So it is pinned
                # to an explicit ISO code instead: honest, unambiguous, and
                # deliberately NOT household-dependent. The bare symbol it
                # replaced was ambiguous across a dozen currencies, which is
                # the same objection #1253 raised everywhere else.
                "unit": "AUD/kWh",
                "source": "AEMO Market Floor Price / Market Price Cap "
                "(nimbus issue #705, confirmed by Mark Purcell)",
            },
            "sweep_seconds": round(plan.offer_curve_sweep_seconds, 4)
            if plan.offer_curve_sweep_seconds is not None
            else None,
            "generated_at": datetime.now(UTC)
            .astimezone(solver_shared.LOCAL_TZ)
            .isoformat(),
        },
    )


def _build_offer_curve_bands(
    curve: list[tuple[float, float]],
    ranging: list[tuple[float, float] | None] | None,
) -> list[dict[str, float | None]]:
    """nimbus issue #706: one self-contained band object per real
    breakpoint -- see `publish_offer_curve()`'s own docstring for why
    this replaced #677's two-dicts-keyed-by-rounded-price shape.

    Adjacent EXACT duplicates (same price_lower/price_upper/kw, all
    already rounded for display) are collapsed to one row -- unlike the
    #677 collision this replaced, this loses no information: two
    already-identical-after-rounding rows are indistinguishable to any
    consumer by construction, so keeping both is pure noise, not a
    second real breakpoint. This differs from the walk's own internal
    near-duplicate raw solves (see network.py's own docstring on why a
    retail solve landing on an already-walked price is harmless) only
    in WHERE the comparison happens -- here, after rounding, on the
    values a consumer actually sees.
    """
    bands: list[dict[str, float | None]] = []
    for i, (_price, kw) in enumerate(curve):
        interval = ranging[i] if ranging is not None else None
        if interval is None:
            price_lower: float | None = None
            price_upper: float | None = None
        else:
            price_lower, price_upper = interval
            price_lower = round(price_lower, 4)
            price_upper = round(price_upper, 4)
        band: dict[str, float | None] = {
            "price_lower": price_lower,
            "price_upper": price_upper,
            "kw": round(kw, 3),
        }
        if bands and bands[-1] == band:
            continue
        # nimbus issue #730 (Mark Purcell, live finding): several
        # independent solves (a walk step, the always-separate retail
        # solve, sometimes the #705 backstop) can land in the SAME tied
        # optimal basis under a degenerate LP -- each one's own ranging
        # is real and independently correct ("how far THIS solve's own
        # basis extends"), but sorted-by-price adjacency alone doesn't
        # catch that a narrower neighbour's range is now fully swallowed
        # by a wider one, both reporting the same value. Confirmed live:
        # this exact shape self-healed on a re-fetch 22s later, so it's
        # a real, intermittent artifact of the walk, not a persistent
        # state. Generalizes the exact-duplicate collapse above to a
        # nested/subset one: same kw, one band's range entirely inside
        # the other's -- keep the wider band, drop the redundant one.
        # Never invents a boundary value neither solve actually reported
        # (unlike clipping against a neighbour would); a None bound (a
        # genuinely missing/invalid ranging interval, never a real
        # infinite one -- see this function's own docstring) is never
        # treated as unbounded here, so containment stays unknowable
        # rather than guessed whenever either side is None.
        if bands and bands[-1]["kw"] == band["kw"]:
            prev = bands[-1]
            if _offer_curve_band_range_contains(
                prev["price_lower"],
                prev["price_upper"],
                band["price_lower"],
                band["price_upper"],
            ):
                continue
            if _offer_curve_band_range_contains(
                band["price_lower"],
                band["price_upper"],
                prev["price_lower"],
                prev["price_upper"],
            ):
                bands[-1] = band
                continue
        bands.append(band)
    return bands


# nimbus issue #489: the last payload publish_flex_signals() actually posted,
# re-posted verbatim on a cycle where ranging was deferred to the next 5-minute
# interval (see solver_plan.FLEX_RANGING_INTERVAL_SECONDS). Without it the push
# sensor would go `unavailable` after _STALE_AFTER_SECONDS (300 s) between two
# ranging solves that are ~300 s apart. The payload keeps its own
# `generated_at`, so a held value never claims to be newer than it is.
_LAST_FLEX_SIGNALS_POST: dict = {}


def publish_flex_signals(plan, *, hold_last: bool = False) -> None:
    """nimbus issue #496 (Signals 7/7 of #489): pushes sensor.nimbus_
    flex_signals when build_plan() actually computed ranging this cycle
    (switch.nimbus_solver_flex_signals_enabled on) -- no-op otherwise,
    same "None means not computed this cycle" convention publish_offer_
    curve() already uses for #494. Called from main() right after
    publish_offer_curve().

    Period-0 only, deliberately -- this is a live "what can the grid
    operator/aggregator/household call on RIGHT NOW" surface (#491's own
    framing), not the full per-period forecast array every other array-
    shaped Plan field already publishes on sensor.nimbus_solver_battery_
    forecast. `Plan.grid_signals`' own array fields are one-per-period;
    every value below is that array's own `[0]` entry.

    Per-battery (`Plan.battery_signals`) and per-load (`Plan.load_
    signals`) entries are published as plain JSON lists on this one
    sensor's own attributes, not as their own dynamically-generated
    per-battery/per-load entities -- the battery/load COUNT varies per
    install and can change at any time (a subentry added/removed), and
    generating/tearing-down real HA entities to match that live is a
    genuinely different, riskier class of change (new entity-registry
    lifecycle work) than this issue's own scope asked for. A household
    with the common 1-battery, few-load shape sees a small, well-under-
    16KB attribute list either way.
    """
    if plan.grid_signals is None:
        # nimbus issue #489: ranging deferred to the next 5-minute interval --
        # keep the last real payload alive. NOT when the switch is off
        # (`hold_last` is False then), so switching it off still lets the
        # sensors go stale exactly as before.
        if hold_last and _LAST_FLEX_SIGNALS_POST:
            _solver_writer().ha_post_state(
                "sensor.nimbus_flex_signals",
                _LAST_FLEX_SIGNALS_POST["state"],
                dict(_LAST_FLEX_SIGNALS_POST["attributes"]),
            )
        return
    gs = plan.grid_signals
    battery_signals = [
        {
            "name": b.name,
            "available_up_kw": round(float(b.available_up_kw[0]), 3),
            "available_down_kw": round(float(b.available_down_kw[0]), 3),
            "available_up_ranging_kw": (
                round(float(b.available_up_ranging_kw[0]), 3)
                if b.available_up_ranging_kw is not None
                else None
            ),
            "available_down_ranging_kw": (
                round(float(b.available_down_ranging_kw[0]), 3)
                if b.available_down_ranging_kw is not None
                else None
            ),
        }
        for b in plan.battery_signals
    ]
    load_signals = [
        {
            "name": ls.name,
            "intent": ls.intent[0],
            "band_min_kw": round(float(ls.band_min_kw[0]), 3),
            "band_max_kw": round(float(ls.band_max_kw[0]), 3),
            "reduced_cost_per_kwh": round(float(ls.reduced_cost_per_kwh[0]), 4),
            "degenerate": bool(ls.degenerate[0]),
        }
        for ls in plan.load_signals
    ]
    state = round(float(gs.flex_available_up_kw[0]), 3)
    attributes = {
        "unit_of_measurement": "kW",
        "friendly_name": "Nimbus Flex Signals",
        "grid_import_headroom_kw": round(float(gs.grid_import_headroom_kw[0]), 3),
        "grid_import_headroom_kwh": round(float(gs.grid_import_headroom_kwh[0]), 3),
        "grid_export_headroom_kw": round(float(gs.grid_export_headroom_kw[0]), 3),
        "grid_export_headroom_kwh": round(float(gs.grid_export_headroom_kwh[0]), 3),
        # nimbus issue #496: whether each headroom figure above is a real
        # band or a zero-width tie. Without these a published 0.0 conflates
        # "genuinely no headroom" with "the ranging could not say", and the
        # two mean opposite things to anyone acting on the number.
        #
        # Measured on the reference household 2026-09-27: export headroom
        # reached 19.069 kW while import never left 0.0. That asymmetry is
        # consistent with import being pinned at a bound -- i.e. a CORRECT
        # 0.0 -- but nothing published could distinguish that from a
        # non-answer, which is what these two settle.
        #
        # `flex_available_up_kw`/`_down_kw` below are aliases of the two
        # headroom arrays (#493 unbuilt), so their degeneracy is these same
        # flags rather than separate ones -- deliberately not duplicated
        # under a second name that could drift.
        "grid_import_headroom_unranged": bool(gs.grid_import_headroom_unranged[0]),
        "grid_export_headroom_unranged": bool(gs.grid_export_headroom_unranged[0]),
        "forced_import_cost": round(float(gs.forced_import_cost[0]), 4),
        "forced_export_cost": round(float(gs.forced_export_cost[0]), 4),
        "flex_available_up_kw": round(float(gs.flex_available_up_kw[0]), 3),
        "flex_available_down_kw": round(float(gs.flex_available_down_kw[0]), 3),
        "load_headroom_up_kwh": round(float(gs.load_headroom_up_kwh[0]), 3),
        "load_headroom_down_kwh": round(float(gs.load_headroom_down_kwh[0]), 3),
        "battery_signals": battery_signals,
        "load_signals": load_signals,
        "generated_at": datetime.now(UTC)
        .astimezone(solver_shared.LOCAL_TZ)
        .isoformat(),
    }
    _solver_writer().ha_post_state("sensor.nimbus_flex_signals", state, attributes)
    # nimbus issue #489: remembered so a deferred-ranging cycle can hold it.
    _LAST_FLEX_SIGNALS_POST.clear()
    _LAST_FLEX_SIGNALS_POST.update(state=state, attributes=dict(attributes))


def _offer_curve_band_range_contains(
    outer_lower: float | None,
    outer_upper: float | None,
    inner_lower: float | None,
    inner_upper: float | None,
) -> bool:
    """True when [inner_lower, inner_upper] sits entirely inside
    [outer_lower, outer_upper] -- nimbus issue #730's own nested-range
    check. A `None` bound is a genuinely missing/invalid ranging
    interval (never a real unbounded one; those already arrive as
    `float('-inf')`/`float('inf')`, which compare correctly on their
    own), so containment is never claimed when either range has one --
    unknown must never be treated as "fits inside."""
    if (
        outer_lower is None
        or outer_upper is None
        or inner_lower is None
        or inner_upper is None
    ):
        return False
    return inner_lower >= outer_lower and inner_upper <= outer_upper
