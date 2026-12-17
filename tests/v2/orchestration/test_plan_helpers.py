"""solver_plan's period-0 stability, spike and stochastic-refusal helpers (#1837).

Each helper is driven through every outcome it can publish, on real plans
from ``build_plan`` (a battery that discharges into a dear period, then the
same site re-solved so it charges instead), with the pinned alternative
derived from the real plan. Covers the checks that lived in #1417, #1577,
#1654, #694, #1797's refusal rules and the 11-12 Oct 2026 spike-night
households cases.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
import solver_plan
import solver_publish as publish
from solver import pin_blockers
from solver.elements import (
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver.network import build_plan

START = datetime(2026, 9, 20, 6, 0, tzinfo=UTC)  # 16:00 Brisbane


def _plan(import_price0: float, *, export_price=0.05, start=START):
    n = 4
    prices = np.full(n, 0.30)
    prices[0] = import_price0
    return build_plan(
        periods=PeriodGrid(np.full(n, 0.5), start=start),
        grid=GridConfig(
            import_price=prices,
            export_price=np.full(n, export_price),
            import_limit_kw=20.0,
            export_limit_kw=20.0,
        ),
        batteries=[
            BatteryConfig(
                name="home",
                capacity_kwh=10.0,
                initial_soc_kwh=5.0,
                min_soc_kwh=1.0,
                max_soc_kwh=9.5,
                max_charge_kw=4.0,
                max_discharge_kw=4.0,
                charge_efficiency=0.95,
                discharge_efficiency=0.95,
                charge_cost=0.006,
                discharge_cost=0.006,
                salvage_value=0.25,
            )
        ],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, 2.0))],
    )


@pytest.fixture(scope="module")
def discharging():
    plan = _plan(0.90)
    assert solver_plan._deadband_class(solver_plan._period0_net_kw(plan)) == 1
    return plan


@pytest.fixture(scope="module")
def charging():
    plan = _plan(0.01)
    assert solver_plan._deadband_class(solver_plan._period0_net_kw(plan)) == -1
    return plan


def _pinned(plan, *, cost_delta=0.0, status="optimal"):
    return dataclasses.replace(
        plan, status=status, total_cost=float(plan.total_cost) + cost_delta
    )


# --- period0_direction_hysteresis (#1654) ----------------------------------


def test_hysteresis_off_and_without_a_previous_plan(charging, discharging):
    assert (
        solver_plan.period0_direction_hysteresis(
            charging, discharging, lambda kw: None, 0.0
        ).period0_hysteresis
        == "off"
    )
    assert (
        solver_plan.period0_direction_hysteresis(
            charging, None, lambda kw: None, 0.05
        ).period0_hysteresis
        == "no_previous"
    )
    failed = dataclasses.replace(charging, status="infeasible")
    assert (
        solver_plan.period0_direction_hysteresis(
            failed, discharging, lambda kw: None, 0.05
        ).period0_hysteresis
        == "no_previous"
    )


@pytest.mark.parametrize(
    ("cost_delta", "status", "want"),
    [
        (0.01, "optimal", "kept"),
        (0.0499, "optimal", "kept"),
        (0.0501, "optimal", "switched"),
        (0.01, "infeasible", "switched"),
    ],
)
def test_hysteresis_keeps_the_previous_direction_only_within_the_margin(
    charging, discharging, cost_delta, status, want
):
    seen = []

    def resolve(kw):
        seen.append(kw)
        return _pinned(
            discharging,
            cost_delta=float(charging.total_cost)
            - float(discharging.total_cost)
            + cost_delta,
            status=status,
        )

    out = solver_plan.period0_direction_hysteresis(charging, discharging, resolve, 0.05)
    assert out.period0_hysteresis == want
    # The pin is the previous plan's own period-0 kW.
    assert seen == [pytest.approx(solver_plan._period0_net_kw(discharging))]
    if want == "kept":
        assert solver_plan._period0_net_kw(out) == pytest.approx(
            solver_plan._period0_net_kw(discharging)
        )
        assert out.period0_hysteresis_delta == pytest.approx(cost_delta, abs=1e-4)
    elif status == "optimal":
        assert solver_plan._period0_net_kw(out) == pytest.approx(
            solver_plan._period0_net_kw(charging)
        )


def test_hysteresis_survives_a_failing_re_solve(
    charging, discharging, pin_logger_on, monkeypatch
):
    # test_hysteresis_survives_a_failing_re_solve
    # test_a_participant_keeps_its_previous_setting_within_the_margin (a tester's EV,
    # 12 Dec 2026: the plan switched the car between 11 kW and idle every couple of
    # minutes). Small stand-in plans; the alignment maps new period 0 to old period 0.
    @dataclasses.dataclass
    class _P:
        status: str
        total_cost: float
        ev_kw: float
        period0_hysteresis: str = "same_mode"
        period0_hysteresis_delta: float | None = None
        period0_hold_check: str = "not_holding"
        period0_hold_check_delta: float | None = None
        period0_hold_check_would_cap: bool | None = None
        participant_hysteresis: dict = dataclasses.field(default_factory=dict)
        periods: object = dataclasses.field(
            default_factory=lambda: SimpleNamespace(hours=[1 / 60] * 30)
        )

        @property
        def batteries(self):
            n = 30
            return [
                SimpleNamespace(
                    name="ev",
                    charge_kw=np.full(n, max(0.0, -self.ev_kw)),
                    discharge_kw=np.full(n, max(0.0, self.ev_kw)),
                )
            ]

    monkeypatch.setattr(
        solver_plan.network, "_align_previous_periods", lambda periods, prev: {0: 0}
    )
    ev = SimpleNamespace(name="ev", period0_pin_net_kw=None)
    prev = _P("optimal", 10.0, -11.0)  # charging at 11 kW
    new = _P("optimal", 10.0, 0.0, period0_hysteresis="kept")  # stops it
    pins = []

    def pinned_at(cost):
        def resolve(name, kw, periods):
            pins.append((name, kw, periods))
            return _P("optimal", cost, kw)

        return resolve

    out = solver_plan.period0_participant_hysteresis(
        new, prev, [ev], pinned_at(10.004), 0.01
    )
    assert out.participant_hysteresis == {"ev": "kept"} and out.ev_kw == -11.0
    assert pins == [("ev", -11.0, 15)]  # 15 one-minute periods: a quarter hour
    assert out.period0_hysteresis == "kept"  # the home battery's verdict carried over
    out = solver_plan.period0_participant_hysteresis(
        new, prev, [ev], pinned_at(10.05), 0.01
    )
    assert out.participant_hysteresis == {"ev": "switched"} and out.ev_kw == 0.0
    out = solver_plan.period0_participant_hysteresis(
        new,
        prev,
        [ev],
        lambda *a: _P("infeasible", 0.0, -11.0),
        0.01,
    )
    assert out.participant_hysteresis == {"ev": "failed"} and out.ev_kw == 0.0
    # Same state, margin 0 or a pinned participant: nothing is re-solved.
    pins.clear()
    same = _P("optimal", 9.0, -10.5)
    assert (
        solver_plan.period0_participant_hysteresis(
            same, prev, [ev], pinned_at(9.0), 0.01
        )
        is same
    )
    assert (
        solver_plan.period0_participant_hysteresis(
            new, prev, [ev], pinned_at(10.0), 0.0
        )
        is new
    )
    # Only a stop of CHARGING is put off (13 and 14 Dec 2026): a start never
    # waits, a reversal (charging to discharging) is not a switch to save,
    # and the end of a discharge is not put off (a second battery was kept
    # discharging for hours in the home battery's place).
    for was, now_kw in ((0.0, -11.0), (-11.0, 3.0), (3.0, -11.0), (3.0, 0.0)):
        starts = _P("optimal", 10.0, now_kw)
        assert (
            solver_plan.period0_participant_hysteresis(
                starts, _P("optimal", 10.0, was), [ev], pinned_at(10.0), 0.01
            )
            is starts
        )
    assert pins == []
    # A pinned plan that does not hold the participant is not "kept".
    out = solver_plan.period0_participant_hysteresis(
        new, prev, [ev], lambda *a: _P("optimal", 10.0, 0.0), 0.01
    )
    assert out.participant_hysteresis == {"ev": "failed"} and out.ev_kw == 0.0
    # A stop is put off for at most PARTICIPANT_KEEP_CAP_S in a row (the live
    # solve's clock): then it goes through, and a later run starts afresh.
    monkeypatch.setattr(solver_plan, "_PARTICIPANT_KEPT_SINCE", {})
    cap = solver_plan.PARTICIPANT_KEEP_CAP_S
    assert cap == 1800.0

    def _at(now_s, new_plan=new):
        return solver_plan.period0_participant_hysteresis(
            new_plan, prev, [ev], pinned_at(10.004), 0.01, now_s=now_s
        )

    assert _at(100.0).participant_hysteresis == {"ev": "kept"}
    assert _at(100.0 + cap - 1).participant_hysteresis == {"ev": "kept"}
    capped = _at(100.0 + cap)
    assert capped.participant_hysteresis == {"ev": "cap"} and capped.ev_kw == 0.0
    assert _at(100.0 + cap + 60).participant_hysteresis == {"ev": "kept"}
    # a solve in which the plan charges it of its own accord ends the run
    assert _at(100.0 + cap + 120, same) is same
    assert _at(100.0 + 2 * cap + 100).participant_hysteresis == {"ev": "kept"}
    # and so does one in which stopping is worth more than the margin
    out = solver_plan.period0_participant_hysteresis(
        new, prev, [ev], pinned_at(10.05), 0.01, now_s=100.0 + 3 * cap
    )
    assert out.participant_hysteresis == {"ev": "switched"}
    assert _at(100.0 + 4 * cap).participant_hysteresis == {"ev": "kept"}
    pins.clear()
    pinned_ev = SimpleNamespace(name="ev", period0_pin_net_kw=-5.0)
    assert (
        solver_plan.period0_participant_hysteresis(
            new, prev, [pinned_ev], pinned_at(10.0), 0.01
        )
        is new
    )
    assert pins == []

    def boom(kw):
        raise RuntimeError("re-solve failed")

    out = solver_plan.period0_direction_hysteresis(charging, discharging, boom, 0.05)
    assert out.period0_hysteresis == "switched"

    # test_a_blocker_check_that_raises_falls_through_to_the_re_solve
    def bad(kw):
        raise ValueError("cannot tell")

    out = solver_plan.period0_direction_hysteresis(
        charging,
        discharging,
        lambda kw: _pinned(
            discharging,
            cost_delta=float(charging.total_cost) - float(discharging.total_cost),
        ),
        0.05,
        pin_blocked=bad,
    )
    assert out.period0_hysteresis == "kept"

    # test_the_export_floor_refuses_a_pin_that_sells_more_below_it
    cheap = dataclasses.replace(
        charging,
        effective_export_price=np.full(len(charging.grid_export_kw), 0.02),
    )
    pinned = dataclasses.replace(
        discharging,
        grid_export_kw=np.asarray(charging.grid_export_kw, dtype=float) + 1.0,
        total_cost=float(charging.total_cost),
    )
    out = solver_plan.period0_direction_hysteresis(
        cheap, discharging, lambda kw: pinned, 0.05, export_floor=0.10
    )
    assert out.period0_hysteresis == "export_floor"
    # With the floor off, or the price above it, the same pin is kept.
    assert (
        solver_plan.period0_direction_hysteresis(
            cheap, discharging, lambda kw: pinned, 0.05, export_floor=0.0
        ).period0_hysteresis
        == "kept"
    )
    assert (
        solver_plan.period0_direction_hysteresis(
            cheap, discharging, lambda kw: pinned, 0.05, export_floor=0.01
        ).period0_hysteresis
        == "kept"
    )

    # test_a_pinned_charge_bought_from_the_grid_is_not_kept
    # nimbus #2066, 26 Oct 07:23: cloud took solar from 1.15 to 0.06 kW and
    # the kept solar charge became a charge from the grid at 15.1 c, for a
    # $0.0002 saving in mode changes.
    pinned = dataclasses.replace(
        charging,
        grid_import_kw=np.asarray(discharging.grid_import_kw, dtype=float) + 1.0,
        total_cost=float(discharging.total_cost),
    )
    out = solver_plan.period0_direction_hysteresis(
        discharging, charging, lambda kw: pinned, 0.05
    )
    assert out.period0_hysteresis == "grid_charge"
    assert solver_plan._period0_net_kw(out) == pytest.approx(
        solver_plan._period0_net_kw(discharging)
    )

    # test_a_pinned_charge_the_surplus_carries_is_kept
    # Midday on a sunny day: the previous charge, planned on an earlier solar
    # reading, imports 1 kW kept whole (refused, `grid_charge`), and released
    # the free plan goes idle with the surplus sold below the export floor,
    # whose own exemption flips it back on the next solve. The charge cut by
    # that 1 kW imports nothing extra, so it is kept, and the battery stays
    # on charge.
    prev_kw = solver_plan._period0_net_kw(charging)
    charge = np.asarray(charging.battery_charge_kw, dtype=float).copy()
    charge[0] -= 1.0
    cut = dataclasses.replace(
        charging,
        battery_charge_kw=charge,
        grid_import_kw=np.asarray(discharging.grid_import_kw, dtype=float),
        total_cost=float(discharging.total_cost) + 0.001,
    )
    seen = []

    def resolve(kw):
        seen.append(kw)
        return pinned if kw == pytest.approx(prev_kw) else cut

    out = solver_plan.period0_direction_hysteresis(discharging, charging, resolve, 0.05)
    assert out.period0_hysteresis == "kept_from_surplus"
    assert seen == [pytest.approx(prev_kw), pytest.approx(prev_kw + 1.0)]
    assert solver_plan._period0_net_kw(out) == pytest.approx(prev_kw + 1.0)
    assert out.period0_hysteresis_delta == pytest.approx(0.001, abs=1e-4)
    # Not when the cut charge costs more than the margin, and not when the
    # surplus carries no charge at all (#2066's cloud: the pin is released).
    expensive = dataclasses.replace(
        cut, total_cost=float(discharging.total_cost) + 0.06
    )
    assert (
        solver_plan.period0_direction_hysteresis(
            discharging,
            charging,
            lambda kw: pinned if kw == pytest.approx(prev_kw) else expensive,
            0.05,
        ).period0_hysteresis
        == "grid_charge"
    )
    all_grid = dataclasses.replace(
        charging,
        grid_import_kw=np.asarray(discharging.grid_import_kw, dtype=float) - prev_kw,
        total_cost=float(discharging.total_cost),
    )
    seen = []

    def resolve_all_grid(kw):
        seen.append(kw)
        return all_grid

    assert (
        solver_plan.period0_direction_hysteresis(
            discharging, charging, resolve_all_grid, 0.05
        ).period0_hysteresis
        == "grid_charge"
    )
    assert seen == [pytest.approx(prev_kw)]

    # test_the_keep_rule_compares_modes_not_kw
    # Mark Purcell, 6 Dec 2026: "A self-consumption plan followed by another
    # self-consumption plan is no switch at all, whichever way solar moves."
    # That morning (07:27-07:41): house 3.63 kW, live solar 3.79 kW, the
    # previous plan (made on a 0.35 kW solar forecast) discharging 2.285 kW
    # to cover the house. On kW the two plans differed in direction, the
    # previous discharge was pinned, cost $0.0006 more, and was kept.
    n = len(charging.battery_charge_kw)
    first = np.zeros(n)
    first[0] = 1.0
    covering_the_house = dataclasses.replace(
        discharging,
        battery_discharge_kw=2.285 * first,
        battery_charge_kw=np.zeros(n),
        grid_import_kw=np.zeros(n),
        grid_export_kw=np.zeros(n),
    )
    charging_from_solar = dataclasses.replace(
        charging,
        battery_charge_kw=0.16 * first,
        battery_discharge_kw=np.zeros(n),
        grid_import_kw=np.zeros(n),
        grid_export_kw=np.zeros(n),
    )
    assert solver_plan._plan_mode(covering_the_house) == "self_consume"
    assert solver_plan._plan_mode(charging_from_solar) == "self_consume"
    seen = []

    def resolve_cheap(kw, *periods):
        seen.append(kw)
        return dataclasses.replace(
            covering_the_house,
            total_cost=float(charging_from_solar.total_cost) + 0.0006,
        )

    out = solver_plan.period0_direction_hysteresis(
        charging_from_solar, covering_the_house, resolve_cheap, 0.01
    )
    assert out.period0_hysteresis == "same_mode"
    assert solver_plan._period0_net_kw(out) == pytest.approx(-0.16)
    assert seen == []  # no switch, so nothing is pinned or re-solved
    # A battery that really sells to the grid is another mode: going from it
    # to self-consume is a switch, and the keep rule judges it as before.
    selling = dataclasses.replace(
        covering_the_house,
        battery_discharge_kw=4.0 * first,
        grid_export_kw=2.0 * first,
    )
    assert solver_plan._plan_mode(selling) == "export"
    out = solver_plan.period0_direction_hysteresis(
        charging_from_solar, selling, resolve_cheap, 0.01
    )
    assert out.period0_hysteresis == "kept"
    assert seen == [pytest.approx(4.0)]
    # A grid charge is `import`.
    assert solver_plan._plan_mode(charging) == "import"
    # With the home battery's own limits, a full battery left idle while its
    # surplus solar is exported is self-consumption, not a hold; with room it
    # is a hold. And the plan carries every period's mode.
    home = BatteryConfig(
        name="home",
        capacity_kwh=10.0,
        initial_soc_kwh=9.5,
        min_soc_kwh=1.0,
        max_soc_kwh=9.5,
        max_charge_kw=4.0,
        max_discharge_kw=4.0,
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        charge_cost=0.006,
        discharge_cost=0.006,
        salvage_value=0.25,
    )
    exporting_solar = dataclasses.replace(
        charging,
        battery_charge_kw=np.zeros(n),
        battery_discharge_kw=np.zeros(n),
        grid_import_kw=np.zeros(n),
        grid_export_kw=3.0 * first,
    )
    assert solver_plan._plan_mode(exporting_solar, 0, home) == "self_consume"
    with_room = dataclasses.replace(home, initial_soc_kwh=5.0)
    assert solver_plan._plan_mode(exporting_solar, 0, with_room) == "hold"
    modes = solver_plan.site_modes(exporting_solar, home)
    assert len(modes) == n and modes[0] == "self_consume"

    # test_the_crossing_instrument_measures_a_feasible_pin
    pinned = _pinned(discharging, cost_delta=0.25)
    rec = solver_plan.period0_crossing_delta(
        charging,
        discharging,
        lambda kw: pinned,
        inputs={"import_price": 0.0123456, "solar_kw": None},
        pin_participant="home",
    )
    assert rec["new_period0_kw"] == pytest.approx(
        solver_plan._period0_net_kw(charging), abs=1e-3
    )
    assert rec["prev_period0_kw"] == pytest.approx(
        solver_plan._period0_net_kw(discharging), abs=1e-3
    )
    assert rec["anchor_prev_index"] == 0
    assert rec["pinned_status"] == "optimal"
    assert rec["delta_objective"] == pytest.approx(
        float(pinned.total_cost) - float(charging.total_cost), abs=1e-4
    )
    assert rec["pinned_blockers"] is None
    assert rec["pinned_participant"] == "home"
    assert rec["inputs"] == {"import_price": 0.0123, "solar_kw": None}

    # test_an_infeasible_pin_names_what_blocked_it
    infeasible = _pinned(discharging, status="infeasible")
    rec = solver_plan.period0_crossing_delta(
        charging,
        discharging,
        lambda kw: infeasible,
        explain_infeasible=lambda kw: ["export pinned"],
    )
    assert rec["pinned_blockers"] == ["export pinned"]
    assert rec["delta_objective"] is None
    rec = solver_plan.period0_crossing_delta(
        charging, discharging, lambda kw: infeasible, explain_infeasible=lambda kw: []
    )
    assert rec["pinned_blockers"] == [pin_blockers.UNEXPLAINED]

    def bad(kw):
        raise ValueError("no")

    rec = solver_plan.period0_crossing_delta(
        charging, discharging, lambda kw: infeasible, explain_infeasible=bad
    )
    assert rec["pinned_blockers"] is None

    # test_no_crossing_no_previous_or_a_failing_re_solve_measures_nothing
    assert (
        solver_plan.period0_crossing_delta(charging, charging, lambda kw: charging)
        is None
    )
    assert (
        solver_plan.period0_crossing_delta(charging, None, lambda kw: charging) is None
    )

    def boom(kw):
        raise RuntimeError("x")

    assert solver_plan.period0_crossing_delta(charging, discharging, boom) is None

    # test_a_reserve_window_is_the_local_hours_inside_it
    # test_a_reserve_window_is_the_local_hours_inside_it
    times = _grid(24, 0)  # local 00:00 .. 23:00
    assert solver_plan.reserve_window_indices(times, 2.0, 2.0) is None
    assert solver_plan.reserve_window_indices(times, 0.0, 6.0) == frozenset(range(6))
    # Wrapping midnight: 22:00 to 03:00.
    assert solver_plan.reserve_window_indices(times, 22.0, 3.0) == frozenset(
        {22, 23, 0, 1, 2}
    )

    # test_a_spike_widens_a_block_period_to_its_export_limit
    fixed = [float("nan"), 10.0, 10.0, 0.0]
    ceiling = solver_plan.spike_export_ceiling(
        SPIKE_CFG, fixed, [0.3, 5.0, 0.4, 5.0], [15.0] * 4
    )
    assert (
        np.isnan(ceiling[0])
        and ceiling[1] == 15.0
        and np.isnan(ceiling[2])
        and np.isnan(ceiling[3])
    )
    # A limit at or below the pin is no widening at all.
    assert (
        solver_plan.spike_export_ceiling(
            SPIKE_CFG, fixed, [0.3, 5.0, 0.4, 5.0], [10.0] * 4
        )
        is None
    )
    # Unarmed, no threshold, or no block: None.
    assert (
        solver_plan.spike_export_ceiling(
            {**SPIKE_CFG, "solver_price_spike_override_armed": False},
            fixed,
            [5.0] * 4,
            [15.0] * 4,
        )
        is None
    )
    assert (
        solver_plan.spike_export_ceiling(
            {**SPIKE_CFG, "solver_price_spike_threshold": 0.0},
            fixed,
            [5.0] * 4,
            [15.0] * 4,
        )
        is None
    )
    assert (
        solver_plan.spike_export_ceiling(SPIKE_CFG, None, [5.0] * 4, [15.0] * 4) is None
    )

    # test_a_spike_night_lowers_its_block_to_the_matched_volume
    # Two hours of a 10 kW block = 20 kWh committed; 9 kWh matched.
    times = [
        datetime(2026, 9, 20, 7, 0, tzinfo=UTC) + timedelta(minutes=30 * i)
        for i in range(4)
    ]  # 17:00-18:30 local
    fixed = [10.0, 10.0, 10.0, 10.0]
    out = solver_plan.spike_night_block_floor(
        SPIKE_CFG, fixed, [0.3, 0.3, 5.0, 0.3], times, 9.0
    )
    share = (1 + solver_plan.SPIKE_NIGHT_P2P_MARGIN) * 9.0 / 20.0
    assert out == pytest.approx([10.0 * share] * 4)
    # No spike in the block's periods: unchanged.
    assert (
        solver_plan.spike_night_block_floor(SPIKE_CFG, fixed, [0.3] * 4, times, 9.0)
        == fixed
    )
    # Matched covers the commitment: unchanged.
    assert (
        solver_plan.spike_night_block_floor(SPIKE_CFG, fixed, [5.0] * 4, times, 30.0)
        == fixed
    )
    # Unarmed / no matched volume / no threshold: the input itself.
    assert (
        solver_plan.spike_night_block_floor(
            {**SPIKE_CFG, "solver_price_spike_override_armed": False},
            fixed,
            [5.0] * 4,
            times,
            9.0,
        )
        is fixed
    )
    assert (
        solver_plan.spike_night_block_floor(SPIKE_CFG, fixed, [5.0] * 4, times, 0.0)
        is fixed
    )
    assert (
        solver_plan.spike_night_block_floor(SPIKE_CFG, None, [5.0] * 4, times, 9.0)
        is None
    )

    # test_the_stochastic_plan_is_refused_for_each_named_reason
    for over, drive, want in [
        ({}, True, None),
        ({"status": "no_band"}, False, "no_solar_band"),
        ({"status": "error"}, False, "stochastic_error"),
        ({"plan": None}, False, "stochastic_optimal"),
        ({"expected_cost": None}, False, "scenario_cost_not_finite"),
        ({"scenario_costs": {"p10": float("inf")}}, False, "scenario_cost_not_finite"),
        ({"nonanticipativity_max_gap": None}, False, "nonanticipativity_violated"),
        ({"nonanticipativity_max_gap": 1.0}, False, "nonanticipativity_violated"),
        ({"thermal_guarantee_relaxed": True}, False, "thermal_guarantee_relaxed"),
        ({"direction_exclusivity": "declined"}, False, "direction_declined"),
        ({"direction_exclusivity": "still_two_way"}, False, "direction_still_two_way"),
        ({"solar_band": "raw"}, True, "solar_band_not_calibrated"),
        ({"solar_band": "raw"}, False, None),
    ]:
        assert solver_plan._refusal_reason(_result(**over), DET, drive=drive) == want

    # test_a_relaxation_the_deterministic_plan_shares_is_not_a_refusal
    det = SimpleNamespace(
        thermal_guarantee_relaxed=True, direction_exclusivity="declined"
    )
    assert (
        solver_plan._refusal_reason(
            _result(thermal_guarantee_relaxed=True, direction_exclusivity="declined"),
            det,
            drive=True,
        )
        is None
    )

    # test_a_bound_is_named_by_which_bound_the_variable_sits_at
    for export_kw, pin, label in [
        (5.0, None, "Grid export limit"),  # exactly at the ceiling
        (0.0, None, "Grid export at zero (not economical right now)"),
        (3.0, 3.0, "Grid export pinned at 3.00 kW by P2P export commitment"),
        (
            3.0,
            None,
            "Grid export at 3.00 kW (unexpected -- neither its 0 nor 5.00 kW bound)",
        ),
    ]:
        plan = _bound_plan(export_kw)
        assert publish.compute_binding_constraint_label(
            plan, 5.0, 10.0, 4.0, 4.0, 0.5, fixed_export_kw_now=pin
        ) == (label, 1.0)
        assert publish.compute_binding_constraint_label(
            _bound_plan(export_kw, 0.0), 5.0, 10.0, 4.0, 4.0, 0.5
        ) == ("Nothing currently binding", None)

    # test_a_previous_plan_that_cannot_be_aligned_has_no_anchor
    with monkeypatch.context() as mp:

        def misaligned(periods, previous):
            raise ValueError("no period starts")

        mp.setattr(solver_plan.network, "_align_previous_periods", misaligned)
        assert solver_plan._anchor_target_kw(charging, charging) == (None, None)

    # test_2_dec_0807_a_switch_is_judged_over_how_long_it_lasts (#1654 step 2,
    # Mark Purcell, 3 Dec 2026). Reconstructed from what production recorded,
    # not replayed: the plans' inputs are not kept. 2 Dec 2026, 08:07: the
    # plan wanted to discharge, the previous one was idle, and the margin kept
    # idle for $0.0019 -- one minute's worth -- while the house imported ~2.2
    # kW until 08:15. Here: the recorded 7.2 c import, 5.15 kW load and 3.2 kW
    # of cloudy sun, a 122.2 kWh battery at 9.5 % (Min SoC 2 %), and the sun
    # back after half an hour to fill it, so a stored kWh is worth little.
    start = datetime(2026, 12, 1, 22, 7, tzinfo=UTC)
    hours = np.array([1 / 60] + [0.25] * 47)  # a one-minute period 0
    t_h = np.concatenate([[0.0], np.cumsum(hours)[:-1]])
    sun = np.where(
        t_h < 0.5, 3.2, np.clip(45 * np.sin(np.pi * (t_h + 2.1) / 13.5), 0, None)
    )
    sell = np.zeros(len(hours))
    sell[(t_h >= 8.9) & (t_h < 12)] = 0.40  # the evening block

    def morning(pin=None, periods=1):
        return build_plan(
            periods=PeriodGrid(hours, start=start),
            grid=GridConfig(
                import_price=np.full(len(hours), 0.072),
                export_price=sell,
                import_limit_kw=40.0,
                export_limit_kw=20.0,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=122.2,
                    initial_soc_kwh=0.095 * 122.2,
                    min_soc_kwh=0.02 * 122.2,
                    max_soc_kwh=122.2,
                    max_charge_kw=40.0,
                    max_discharge_kw=40.0,
                    charge_efficiency=0.926,
                    discharge_efficiency=0.926,
                    charge_cost=0.0,
                    discharge_cost=0.01,
                    salvage_value=0.05,
                    period0_pin_net_kw=pin,
                    **({"period0_pin_periods": periods} if periods > 1 else {}),
                )
            ],
            solar=SolarConfig(forecast_kw=sun),
            loads=[LoadConfig(name="house", forecast_kw=np.full(len(hours), 5.15))],
        )

    free, idle = morning(), morning(pin=0.0)
    assert solver_plan._deadband_class(solver_plan._period0_net_kw(free)) == 1
    # one minute of idle is worth under the 1 c margin, as on 2 Dec ...
    assert float(idle.total_cost) - float(free.total_cost) < 0.01
    out = solver_plan.period0_direction_hysteresis(
        free, idle, lambda kw, periods=1: morning(pin=kw, periods=periods), 0.01
    )
    # ... but idle for as long as the discharge would last (period 0 and the
    # next 15 minutes) is not: the plan switches to discharge.
    assert out.period0_hysteresis == "switched", out.period0_hysteresis
    assert out.period0_hysteresis_delta > 0.01

    # test_hold_only_when_it_pays (#1654 step 1): the same morning held idle
    # (as published at 08:07) is a Hold while importing. Re-solved with the
    # battery covering that import for the dwell, the plan costs less (the sun
    # refills it, and the import costs 7.2 c): the Hold does not pay, so
    # Self-Consume is published.
    def check(plan, *, soc=0.095 * 122.2, floor=0.02 * 122.2):
        return solver_plan.period0_hold_check(
            plan,
            lambda kw, periods=1: morning(pin=kw, periods=periods),
            initial_soc_kwh=soc,
            floor_kwh=floor,
            discharge_efficiency=0.926,
            max_discharge_kw=40.0,
        )

    held = check(morning(pin=0.0, periods=solver_plan._dwell_periods(free)))
    assert held.period0_hold_check == "self_consume", held.period0_hold_check
    assert held.period0_hold_check_delta < -solver_plan.HOLD_CHECK_TOLERANCE
    # The floor is hard: a battery that would reach its Min SoC or reserve
    # covering the import within the dwell holds, whatever the price.
    assert check(idle, soc=0.02 * 122.2 + 0.3).period0_hold_check == "floor"
    # Not a Hold while importing (the free plan discharges): nothing to check.
    assert check(free).period0_hold_check == "not_holding"
    # Energy worth more later than the import now: the Hold pays. The same
    # morning with no sun coming back and a dear evening, held idle at 7.2 c.
    sun[:] = 0.0
    dear_evening = morning(pin=0.0)
    assert check(dear_evening).period0_hold_check == "pays"

    # test_18_oct_chatter_the_backstop_holds (#1654, 18 Oct 05:25-06:56: 26
    # mode commands in 91 minutes). The free plan flips every solve and each
    # switch is now judged over its dwell, so each clears the margin: the
    # backstop lets at most PERIOD0_SWITCHES_PER_HOUR through in any hour.
    monkeypatch.setattr(solver_plan, "_PERIOD0_SWITCHES", [])

    def flip(free_plan, published):
        return solver_plan.period0_direction_hysteresis(
            free_plan,
            published,
            lambda kw: _pinned(
                published,
                cost_delta=float(free_plan.total_cost)
                - float(published.total_cost)
                + 0.02,
            ),
            0.01,
            now_s=minute * 60.0,
        )

    # discharging and idle, as on 18 Oct at the reserve floor (a plan that
    # charges from the grid takes its own rule, `grid_charge`, outside the cap)
    # idle with the grid carrying the house: a Hold, against the battery
    # carrying it (Self-Consume). The switch is between modes.
    idle_plan = dataclasses.replace(
        discharging,
        battery_discharge_kw=np.zeros(len(discharging.battery_discharge_kw)),
        battery_charge_kw=np.zeros(len(discharging.battery_charge_kw)),
        grid_import_kw=np.asarray(discharging.grid_import_kw, dtype=float)
        + np.asarray(discharging.battery_discharge_kw, dtype=float),
    )
    assert solver_plan._plan_mode(idle_plan) == "hold"
    assert solver_plan._plan_mode(discharging) == "self_consume"
    published, switched_at = discharging, []
    for minute in range(91):
        out = flip(idle_plan if minute % 2 == 0 else discharging, published)
        if out.period0_hysteresis == "switched":
            switched_at.append(minute)
        assert out.period0_hysteresis in (
            "switched",
            "kept_switch_cap",
            "same_mode",
        )
        published = out
    assert switched_at, "the plan never switched at all"
    for m in switched_at:
        in_hour = [x for x in switched_at if m <= x < m + 60]
        assert len(in_hour) <= solver_plan.PERIOD0_SWITCHES_PER_HOUR, switched_at
    # Without the live solve's clock (a test, a diagnostic) there is no cap.
    assert (
        solver_plan.period0_direction_hysteresis(
            charging,
            discharging,
            lambda kw: _pinned(
                discharging,
                cost_delta=float(charging.total_cost)
                - float(discharging.total_cost)
                + 0.02,
            ),
            0.01,
        ).period0_hysteresis
        == "switched"
    )

    # test_a_hold_check_flip_is_a_switch (Mark Purcell's review, 5 Dec 2026):
    # a Hold check whose delta moves around HOLD_CHECK_TOLERANCE for an hour
    # would flip Hold and Self-Consume every minute. Each flip is a mode
    # change at the inverter, so it counts against the same 6-an-hour cap.
    monkeypatch.setattr(solver_plan, "_PERIOD0_SWITCHES", [])
    monkeypatch.setattr(solver_plan, "_PERIOD0_HOLD_LAST", {"mode": None})
    sun[:] = np.where(
        t_h < 0.5, 3.2, np.clip(45 * np.sin(np.pi * (t_h + 2.1) / 13.5), 0, None)
    )
    assert _period0_holds_and_imports(idle)
    modes = []
    for minute in range(60):
        wobble = -0.002 if minute % 2 else 0.0005  # either side of the tolerance
        out = solver_plan.period0_hold_check(
            idle,
            lambda kw, periods=1, d=wobble: dataclasses.replace(
                idle, total_cost=float(idle.total_cost) + d
            ),
            initial_soc_kwh=0.095 * 122.2,
            floor_kwh=0.02 * 122.2,
            discharge_efficiency=0.926,
            max_discharge_kw=40.0,
            now_s=minute * 60.0,
            acts=True,
        )
        modes.append(solver_plan._hold_mode(out.period0_hold_check))
    changes = sum(modes[i] != modes[i + 1] for i in range(len(modes) - 1))
    assert 0 < changes <= solver_plan.PERIOD0_SWITCHES_PER_HOUR, modes

    # test_record_only_flips_leave_the_live_budget_alone (Mark Purcell's
    # review, 5 Dec 2026, 19:09): while the check only records, its flips never
    # reach the inverter, so an hour of verdicts hovering around the tolerance
    # must not use up the 6-an-hour budget a real direction switch needs (the
    # 2 Dec morning). The uncapped verdict is published; a flip acting would
    # have had refused is marked would_cap.
    monkeypatch.setattr(solver_plan, "_PERIOD0_SWITCHES", [])
    monkeypatch.setattr(solver_plan, "_PERIOD0_HOLD_SHADOW_SWITCHES", [])
    monkeypatch.setattr(solver_plan, "_PERIOD0_HOLD_LAST", {"mode": None})
    monkeypatch.setattr(solver_plan, "_PERIOD0_HOLD_DAILY", {})
    verdicts, would_cap = [], 0
    for minute in range(60):
        wobble = -0.002 if minute % 2 else 0.0005
        out = solver_plan.period0_hold_check(
            idle,
            lambda kw, periods=1, d=wobble: dataclasses.replace(
                idle, total_cost=float(idle.total_cost) + d
            ),
            initial_soc_kwh=0.095 * 122.2,
            floor_kwh=0.02 * 122.2,
            discharge_efficiency=0.926,
            max_discharge_kw=40.0,
            now_s=minute * 60.0,
            acts=False,
            day="2026-12-02" if minute < 30 else "2026-12-03",
        )
        verdicts.append(out.period0_hold_check)
        would_cap += bool(getattr(out, "period0_hold_check_would_cap", None))
    assert set(verdicts) == {"pays", "self_consume"}, set(verdicts)  # uncapped
    assert would_cap > 0, "acting would have hit the cap"
    assert solver_plan._PERIOD0_SWITCHES == [], solver_plan._PERIOD0_SWITCHES
    # test_hold_check_daily_counts (Mark Purcell's review, 6 Dec 2026): the
    # same hour, tallied per local day, so the record-only week is judged on
    # numbers. Every solve is counted once, under its own day, with would_cap
    # beside the verdicts; only the last PERIOD0_HOLD_DAILY_DAYS days are kept.
    daily = solver_plan.hold_check_daily_counts()
    assert sorted(daily) == ["2026-12-02", "2026-12-03"], daily
    assert [daily[d]["solves"] for d in sorted(daily)] == [30, 30], daily
    assert (
        sum(c.get("pays", 0) + c.get("self_consume", 0) for c in daily.values()) == 60
    )
    assert sum(c.get("would_cap", 0) for c in daily.values()) == would_cap
    for d in range(1, 13):
        solver_plan._tally_hold_check(f"2027-01-{d:02d}", idle)
    assert sorted(solver_plan.hold_check_daily_counts()) == [
        f"2027-01-{d:02d}" for d in range(13 - solver_plan.PERIOD0_HOLD_DAILY_DAYS, 13)
    ]
    switched = solver_plan.period0_direction_hysteresis(
        charging,
        discharging,
        lambda kw: _pinned(
            discharging,
            cost_delta=float(charging.total_cost)
            - float(discharging.total_cost)
            + 0.02,
        ),
        0.01,
        now_s=60 * 60.0,
    )
    assert switched.period0_hysteresis == "switched", switched.period0_hysteresis
    # A plan the direction backstop kept is never turned into Self-Consume.
    capped = dataclasses.replace(idle, period0_hysteresis="kept_switch_cap")
    assert (
        solver_plan.period0_hold_check(
            capped,
            lambda kw, periods=1: dataclasses.replace(
                idle, total_cost=float(idle.total_cost) - 0.05
            ),
            initial_soc_kwh=0.095 * 122.2,
            floor_kwh=0.02 * 122.2,
            discharge_efficiency=0.926,
            max_discharge_kw=40.0,
        ).period0_hold_check
        == "hold_kept_switch_cap"
    )

    # test_16_oct_night_the_hold_pays (Mark Purcell's review, 5 Dec 2026): the
    # night the Hold was made for. 16 Oct 2026, 00:00: the battery idle, the
    # house importing ~1.4 kW at 17 c, a short cloudy day that will not fill
    # the battery, and a 40 c evening block. A stored kWh is worth more at
    # 17:00 than the import costs now, so the Hold pays and stands.
    n_start = datetime(2026, 10, 15, 14, 0, tzinfo=UTC)  # 00:00 AEST
    n_hours = np.array([1 / 60] + [0.25] * 95)
    n_t = np.concatenate([[0.0], np.cumsum(n_hours)[:-1]])
    n_sun = np.clip(3.0 * np.sin(np.pi * (n_t - 7.0) / 10.0), 0, None)
    n_sun[(n_t < 7.0) | (n_t > 17.0)] = 0.0
    n_buy = np.where(n_t < 7.0, 0.17, 0.12)
    n_sell = np.where((n_t >= 17.0) & (n_t < 20.0), 0.40, 0.06)

    def night(pin=None, periods=1):
        return build_plan(
            periods=PeriodGrid(n_hours, start=n_start),
            grid=GridConfig(
                import_price=n_buy,
                export_price=n_sell,
                import_limit_kw=40.0,
                export_limit_kw=20.0,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=122.2,
                    initial_soc_kwh=0.30 * 122.2,
                    min_soc_kwh=0.02 * 122.2,
                    max_soc_kwh=122.2,
                    max_charge_kw=40.0,
                    max_discharge_kw=40.0,
                    charge_efficiency=0.926,
                    discharge_efficiency=0.926,
                    charge_cost=0.0,
                    discharge_cost=0.01,
                    salvage_value=0.05,
                    period0_pin_net_kw=pin,
                    **({"period0_pin_periods": periods} if periods > 1 else {}),
                )
            ],
            solar=SolarConfig(forecast_kw=n_sun),
            loads=[LoadConfig(name="house", forecast_kw=np.full(len(n_hours), 1.4))],
        )

    held_night = night(pin=0.0)
    assert _period0_holds_and_imports(held_night)
    verdict = solver_plan.period0_hold_check(
        held_night,
        lambda kw, periods=1: night(pin=kw, periods=periods),
        initial_soc_kwh=0.30 * 122.2,
        floor_kwh=0.02 * 122.2,
        discharge_efficiency=0.926,
        max_discharge_kw=40.0,
    )
    assert verdict.period0_hold_check == "pays", (
        verdict.period0_hold_check,
        verdict.period0_hold_check_delta,
    )
    # Record-only for now (the review's suggestion): the verdict is published,
    # `dispatch_hold` is left as the plan set it until this is switched on.
    assert solver_plan.solver_shared.HOLD_CHECK_ACTS is False

    # test_owner_hold_min_saving (nimbus-issues #29; household, 18 Dec 2026):
    # the owner sets what a Hold must save per kWh it keeps. The night of 17
    # to 18 Dec: idle while the house imports at a one-minute 19.8 c, 21.5 c
    # after it, and a battery that runs out before morning. That Hold saves
    # about 1.7 c/kWh: it stands with the setting at 0 (the check only
    # records, as before) and self-consumes at 5 c/kWh, which also makes the
    # check act. The same battery before a 45 c morning saves far more than
    # 5 c/kWh, so that Hold stands.
    def short_night(now_c, later_c, pin=None, periods=1):
        buy = np.where(n_t < 1 / 60, now_c, later_c)
        return build_plan(
            periods=PeriodGrid(n_hours, start=n_start),
            grid=GridConfig(
                import_price=buy,
                export_price=np.full(len(n_hours), 0.06),
                import_limit_kw=40.0,
                export_limit_kw=20.0,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=122.2,
                    initial_soc_kwh=0.30 * 122.2,
                    min_soc_kwh=0.02 * 122.2,
                    max_soc_kwh=122.2,
                    max_charge_kw=40.0,
                    max_discharge_kw=40.0,
                    charge_efficiency=0.926,
                    discharge_efficiency=0.926,
                    charge_cost=0.0,
                    discharge_cost=0.01,
                    salvage_value=0.05,
                    period0_pin_net_kw=pin,
                    **({"period0_pin_periods": periods} if periods > 1 else {}),
                )
            ],
            solar=SolarConfig(forecast_kw=np.zeros(len(n_hours))),
            loads=[LoadConfig(name="house", forecast_kw=np.full(len(n_hours), 2.0))],
        )

    def owner(now_c, later_c, min_saving):
        held = short_night(now_c, later_c, pin=0.0)
        assert _period0_holds_and_imports(held)
        return solver_plan.period0_hold_check(
            held,
            lambda kw, periods=1: short_night(now_c, later_c, pin=kw, periods=periods),
            initial_soc_kwh=0.30 * 122.2,
            floor_kwh=0.02 * 122.2,
            discharge_efficiency=0.926,
            max_discharge_kw=40.0,
            min_saving_per_kwh=min_saving,
        )

    assert owner(0.198, 0.215, 0.0).period0_hold_check == "pays"
    dust = owner(0.198, 0.215, 0.05)
    assert dust.period0_hold_check == "self_consume", dust.period0_hold_check_delta
    dear = owner(0.17, 0.45, 0.05)
    assert dear.period0_hold_check == "pays", dear.period0_hold_check_delta
    assert not solver_plan.solver_shared.hold_check_acts(0.0)
    assert solver_plan.solver_shared.hold_check_acts(0.05)

    # test_a_short_block_is_published: a tester, 5 Dec 2026. The plan sensor
    # says how many kWh the first short block is short and from when, and
    # each short row carries its own kW; nothing on a plan whose blocks are met.
    from solver_publish import p2p_block_short

    def _rows(n):
        return [{"time": f"2026-12-05T21:{5 * i:02d}:00+10:00"} for i in range(n)]

    met = SimpleNamespace(
        p2p_block_short_kw=np.zeros(4),
        p2p_block_short_mode=np.zeros(4, dtype=bool),
        periods=SimpleNamespace(hours=np.full(4, 5 / 60)),
    )
    rows = _rows(4)
    assert p2p_block_short(met, rows) == {
        "p2p_block_short_kwh": 0.0,
        "p2p_block_short_from": None,
    }
    assert all("p2p_block_short_kw" not in r for r in rows)
    assert p2p_block_short(SimpleNamespace(), _rows(2))["p2p_block_short_kwh"] == 0.0
    # Two blocks short: the first is the one reported (12 kW, then 6 of 12 kW
    # for 5 minutes each, then nothing).
    two = SimpleNamespace(
        p2p_block_short_kw=np.array([0.0, 6.0, 12.0, 0.0, 12.0, 12.0]),
        p2p_block_short_mode=np.array([True, True, True, False, True, True]),
        periods=SimpleNamespace(hours=np.full(6, 5 / 60)),
    )
    rows = _rows(6)
    said = p2p_block_short(two, rows)
    assert said["p2p_block_short_kwh"] == pytest.approx(1.5)
    assert said["p2p_block_short_from"] == rows[1]["time"]
    assert [r.get("p2p_block_short_kw") for r in rows] == [
        None,
        6.0,
        12.0,
        None,
        12.0,
        12.0,
    ]


def _period0_holds_and_imports(plan) -> bool:
    """Period 0 holds the battery idle while the grid imports."""
    net = solver_plan._period0_net_kw(plan)
    imp = float(plan.grid_import_kw[0]) - float(plan.grid_export_kw[0])
    return (
        solver_plan._deadband_class(net) == 0 and imp > solver_plan.DISPATCH_DEADBAND_KW
    )


# --- period0_crossing_delta (#1417, #1577) ---------------------------------


@pytest.fixture
def pin_logger_on():
    logger = solver_plan.PERIOD0_PIN_LOGGER
    old = logger.level
    logger.setLevel(logging.DEBUG)
    yield
    logger.setLevel(old)


# --- reserve_window_indices (#1654) ----------------------------------------


def _grid(n, start_local_hour):
    start = datetime(
        2026,
        9,
        20,
        int(start_local_hour) - 10
        if start_local_hour >= 10
        else int(start_local_hour) + 14,
        0,
        tzinfo=UTC,
    )
    if start_local_hour < 10:
        start -= timedelta(days=1)
    return [start + timedelta(hours=i) for i in range(n)]


# --- spike_export_ceiling / spike_night_block_floor (#694, 11-12 Oct) ------


SPIKE_CFG = {
    "solver_price_spike_override_armed": True,
    "solver_price_spike_threshold": 1.0,
    "solver_p2p_block_1_rate_kw": 10.0,
    "solver_p2p_block_1_start_hour": 17.0,
    "solver_p2p_block_1_end_hour": 19.0,
}


# --- _refusal_reason (#1797) ------------------------------------------------


def _result(**over):
    base = {
        "status": "optimal",
        "plan": object(),
        "scenario_costs": {"p10": 1.0, "p50": 1.0, "p90": 1.0},
        "expected_cost": 1.0,
        "nonanticipativity_max_gap": 0.0,
        "thermal_guarantee_relaxed": False,
        "direction_exclusivity": "not_needed",
        "solar_band": "calibrated",
    }
    base.update(over)
    return SimpleNamespace(**base)


DET = SimpleNamespace(
    thermal_guarantee_relaxed=False, direction_exclusivity="not_needed"
)


# --- what is binding now, and each battery's own forecast ------------------------------------


def _bound_plan(export_kw, reduced_cost=0.5):
    zeros = np.zeros(2)
    return SimpleNamespace(
        reduced_costs={"grid_export_0": reduced_cost},
        grid_export_kw=np.array([export_kw, 0.0]),
        grid_import_kw=zeros,
        battery_charge_kw=zeros,
        battery_discharge_kw=zeros,
    )
