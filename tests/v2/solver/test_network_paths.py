"""Layer 1 of the rebuilt suite (#1837): `network.py` paths the 21 Oct fair
score found only the old tests checking (seed 1837, old 22/30, new 20/30).

Each states what the LP is for, with its own oracle: a plan imports up to
its own limit, a thermal load with no weather forecast is the flat model,
the spike override lifts a committed export only in period 0, and the
earliness tie-breaks (adequacy and thermal) cost nothing at the plan's
first instant.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st
from solver import lp as _solver_lp
from solver import network, shadow_prices
from solver.elements import (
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
from solver.network import BatteryPlan, Plan, build_plan
from test_plan_invariants import SETTINGS, _num


def _idle_battery(**over):
    """A battery that can't help: unavailable, so the grid carries the load."""
    return BatteryConfig(
        **{
            "name": "b",
            "capacity_kwh": 10.0,
            "initial_soc_kwh": 5.0,
            "min_soc_kwh": 1.0,
            "max_soc_kwh": 9.0,
            "max_charge_kw": 3.0,
            "max_discharge_kw": 3.0,
            "charge_efficiency": 0.95,
            "discharge_efficiency": 0.95,
            "charge_cost": 0.006,
            "discharge_cost": 0.006,
            "salvage_value": 0.0,
            "available": False,
            **over,
        }
    )


def _adequacy_tie_plan(
    n,
    *,
    price=None,
    allowed=None,
    windows=None,
    budget=None,
    target=1.0,
    power=1.0,
    earliest=0,
    deadline=None,
):
    kwargs = {} if budget is None else {"adequacy_earliness_budget_kw": budget}
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.full(n, 0.20) if price is None else price,
            export_price=np.zeros(n),
            import_limit_kw=20.0,
            export_limit_kw=20.0,
        ),
        batteries=[_idle_battery()],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[],
        adequacy_loads=[
            AdequacyLoadConfig(
                name="hws",
                max_power_kw=power,
                target_kwh=target,
                earliest_period=earliest,
                deadline_period=n - 1 if deadline is None else deadline,
                allowed=allowed,
                windows=windows,
                shortfall_price=50.0,
            )
        ],
        **kwargs,
    )


@pytest.mark.parametrize("n", [24, 96])
def test_the_earliness_spread_is_bounded_by_its_budget(n):
    """#613: forcing the same kWh into the last period instead of the first
    costs at most the budget per kWh over any horizon (so it can never pass
    for a real price difference), is clearly active (over half the budget
    at the horizon's far end), and is nothing with the budget at zero."""
    budget = network.DEFAULT_ADEQUACY_EARLINESS_BUDGET_KW

    def forced(t, b=None):
        allowed = np.zeros(n, dtype=bool)
        allowed[t] = True
        return _adequacy_tie_plan(n, allowed=allowed, budget=b).total_cost

    spread = forced(n - 1) - forced(0)
    assert 0.5 * budget < spread <= budget + 1e-9
    assert forced(n - 1, 0.0) == pytest.approx(forced(0, 0.0), abs=1e-9)


def _circuit_plan(n, members, cap, *, prices=None, circuits="cap"):
    """Adequacy loads `members` = [(name, power, target)], each free in
    every period, optionally on one shared circuit of `cap` kW."""
    shared = (
        [
            SharedCircuitConfig(
                name="hws_circuit",
                member_names=tuple(m[0] for m in members),
                max_combined_power_kw=cap,
            )
        ]
        if circuits == "cap"
        else circuits
    )
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.linspace(0.01, 1.0, n) if prices is None else prices,
            export_price=np.zeros(n),
            import_limit_kw=40.0,
            export_limit_kw=20.0,
        ),
        batteries=[_idle_battery()],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[],
        adequacy_loads=[
            AdequacyLoadConfig(
                name=name,
                max_power_kw=power,
                target_kwh=target,
                earliest_period=0,
                deadline_period=n - 1,
                shortfall_price=50.0,
            )
            for name, power, target in members
        ],
        shared_circuits=shared,
    )


@SETTINGS
@given(
    st.integers(min_value=1, max_value=4),
    st.lists(_num(1.0, 4.0), min_size=2, max_size=3),
    _num(0.3, 1.0),
)
def test_a_shared_circuit_never_carries_more_than_its_cap(n, powers, share):
    """A shared circuit (two HWS heaters that must never draw at once): the
    members' combined power never exceeds the cap in any period, though the
    price would have them all run in the cheapest one. Each member wants one
    full-power period; where the cap leaves room to sequence them every
    target is met, and otherwise the plan stays optimal (#477) with the
    shortfall exactly what the cap cannot fit."""
    members = [(f"hws{i}", p, p) for i, p in enumerate(powers)]
    cap = max(powers) * (1.0 + share)
    plan = _circuit_plan(n, members, cap)
    assert plan.status == "optimal"
    power = np.array([al.power_kw for al in plan.adequacy_loads])
    assert (power.sum(axis=0) <= cap + 1e-6).all()
    need = sum(powers)
    delivered = sum(al.delivered_by_deadline_kwh for al in plan.adequacy_loads)
    short = sum(al.shortfall_kwh for al in plan.adequacy_loads)
    assert delivered + short == pytest.approx(need, abs=1e-4)
    # Without the cap, the cheap first period takes them all at once.
    if need > cap + 1e-6:
        free = _circuit_plan(n, members, cap, circuits=None)
        assert sum(al.power_kw[0] for al in free.adequacy_loads) > cap + 1e-6
    if n * cap >= need + 1e-9 and all(p <= cap for p in powers):
        # Room to sequence: a simple greedy fit across n periods suffices
        # when every member is one period's full power.
        bins, fits = [cap] * n, True
        for p in sorted(powers, reverse=True):
            spot = next((i for i, b in enumerate(bins) if b >= p - 1e-9), None)
            if spot is None:
                fits = False
                break
            bins[spot] -= p
        if fits:
            assert short == pytest.approx(0.0, abs=1e-4)


def test_a_circuit_naming_an_unknown_load_is_refused_by_name():
    # test_a_circuit_naming_an_unknown_load_is_refused_by_name: A circuit member that is not a configured adequacy load is a caller
    _solver_lp._lex_calibration_failed_until = 0.0
    circuit = [
        SharedCircuitConfig(
            name="c", member_names=("hws_l1", "hws_l3"), max_combined_power_kw=3.7
        )
    ]
    with pytest.raises(ValueError, match="hws_l3"):
        _circuit_plan(2, [("hws_l1", 3.7, 1.0)], 3.7, circuits=circuit)
    prices = np.array([0.05, 0.30])
    a = _circuit_plan(2, [("hws_l1", 3.7, 2.0)], 3.7, prices=prices, circuits=None)
    b = _circuit_plan(2, [("hws_l1", 3.7, 2.0)], 3.7, prices=prices, circuits=[])
    np.testing.assert_array_equal(
        a.adequacy_loads[0].power_kw, b.adequacy_loads[0].power_kw
    )
    assert a.total_cost == b.total_cost

    # test_a_spike_override_keeps_the_floor_on_the_free_part: Mark Purcell, #1924: at period 0 under a spike override the P2P
    _solver_lp._lex_calibration_failed_until = 0.0
    fixed = np.full(_FLOOR_N, np.nan)
    fixed[0] = 2.0
    fixed[6:9] = 2.0
    exp = np.array([0.10] + [0.09] * 3 + [0.06] * 2 + [0.10] * 3 + [0.30] * 3)
    plan = build_plan(
        periods=PeriodGrid(_FLOOR_H),
        grid=GridConfig(
            import_price=np.array([0.16] * 4 + [0.084] * 2 + [0.40] * 6),
            export_price=exp,
            import_limit_kw=60.0,
            export_limit_kw=40.0,
            fixed_export_kw=fixed,
            export_floor_price=0.15,
        ),
        batteries=[_floor_battery(15.0, spike_override_discharge_kw=10.0)],
        solar=SolarConfig(forecast_kw=np.zeros(_FLOOR_N)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(_FLOOR_N, 3.0))],
    )
    assert plan.status == "optimal"
    assert float(plan.grid_export_kw[0]) > 2.0 + 1e-6
    rates = network.export_floor_penalty_rates(plan.effective_export_price, 0.15)
    expected = float(rates[0] * plan.grid_export_kw[0] * _FLOOR_H[0])
    assert expected > 0
    assert plan.export_floor_penalty_cost == pytest.approx(expected, rel=1e-6)

    # test_the_sell_margin_prices_battery_exports_not_covering_the_house
    # (#2228, household 3 Nov 2026: a 5c discharge cost, set to stop selling
    # against a low forecast (#1749), also kept the battery off the house
    # all night at 18-20c). The margin prices only export the solar can't
    # account for.
    _solver_lp._lex_calibration_failed_until = 0.0

    def _battery(**kw):
        return BatteryConfig(
            **{
                "name": "home",
                "capacity_kwh": 50.0,
                "min_soc_kwh": 1.0,
                "max_soc_kwh": 50.0,
                "max_charge_kw": 20.0,
                "max_discharge_kw": 20.0,
                "charge_efficiency": 0.9263,
                "discharge_efficiency": 0.9263,
                "charge_cost": 0.005,
                "discharge_cost": 0.01,
                "salvage_value": 0.0,
                **kw,
            }
        )

    def _margin_plan(imp, exp, dc, margin, soc, pv=None):
        n = len(imp)
        return build_plan(
            periods=PeriodGrid(np.ones(n)),
            grid=GridConfig(
                import_price=np.array(imp),
                export_price=np.array(exp),
                import_limit_kw=40.0,
                export_limit_kw=40.0,
                battery_sell_margin=margin,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=50.0,
                    initial_soc_kwh=soc,
                    min_soc_kwh=1.0,
                    max_soc_kwh=50.0,
                    max_charge_kw=20.0,
                    max_discharge_kw=20.0,
                    charge_efficiency=0.9263,
                    discharge_efficiency=0.9263,
                    charge_cost=0.005,
                    discharge_cost=dc,
                    salvage_value=0.12,
                )
            ],
            solar=SolarConfig(forecast_kw=np.zeros(n) if pv is None else np.array(pv)),
            loads=[LoadConfig(name="house", forecast_kw=np.ones(n))],
        )

    # test_a_block_the_inverter_cannot_carry_is_short_by_what_it_cannot (26 Dec
    # 2026): 21 kW out of a 20 kW inverter with 1 kW of house was planned as
    # delivered in full, the house imported beside the export.
    big = build_plan(
        periods=PeriodGrid(np.full(4, 0.5)),
        grid=GridConfig(
            import_price=np.full(4, 0.30),
            export_price=np.full(4, 0.40),
            import_limit_kw=40.0,
            export_limit_kw=40.0,
            fixed_export_kw=np.array([21.0, 21.0, np.nan, np.nan]),
        ),
        batteries=[_battery(initial_soc_kwh=50.0)],
        solar=SolarConfig(forecast_kw=np.zeros(4)),
        loads=[LoadConfig(name="house", forecast_kw=np.ones(4))],
    )
    assert big.grid_export_kw[:2] == pytest.approx([19.0, 19.0], abs=1e-4)
    assert big.p2p_block_short_kw[:2] == pytest.approx([2.0, 2.0], abs=1e-4)
    assert big.grid_import_excess_kw.sum() == pytest.approx(0.0, abs=1e-6)

    # Short by a little for that reason and nearly full: still delivered as far
    # as it goes, at a sale price too low to be worth a block for itself.
    nearly = build_plan(
        periods=PeriodGrid(np.full(4, 0.5)),
        grid=GridConfig(
            import_price=np.full(4, 0.30),
            export_price=np.full(4, 0.02),
            import_limit_kw=40.0,
            export_limit_kw=40.0,
            fixed_export_kw=np.array([19.5, 19.5, np.nan, np.nan]),
        ),
        batteries=[_battery(initial_soc_kwh=50.0, salvage_value=0.12)],
        solar=SolarConfig(forecast_kw=np.zeros(4)),
        loads=[LoadConfig(name="house", forecast_kw=np.ones(4))],
    )
    assert nearly.grid_export_kw[:2] == pytest.approx([19.0, 19.0], abs=1e-4)
    # What it is short costs the plan nothing in money (it showed as value left
    # at the end): bought, sold and what is still in the battery add up.
    money = 0.5 * float(np.sum(0.30 * nearly.grid_import_kw))
    money -= 0.5 * float(np.sum(0.02 * nearly.grid_export_kw))
    money -= 0.12 * float(nearly.battery_soc_kwh[-1])
    assert nearly.p2p_block_short_kw.sum() > 0.9
    assert nearly.total_cost == pytest.approx(money, abs=0.6)
    for prices in ([0.3], [20.0], [0.01], [-1.0]):
        for sale in ([0.1], [25.0]):
            excess, short = network.excess_and_short_rates(prices, sale, [0.2])
            assert excess - sale[0] - 0.2 > short > abs(prices[0]) + sale[0] + 0.2

    # test_a_battery_under_its_minimum_waits_for_a_cheap_hour (#328's own words;
    # 26 Dec 2026): 0.1 kWh under it at the evening peak was bought at once.
    evening = [0.60] * 6 + [0.15] * 6 + [0.30] * 6
    under = build_plan(
        periods=PeriodGrid(np.ones(18)),
        grid=GridConfig(
            import_price=np.array(evening),
            export_price=np.full(18, 0.05),
            import_limit_kw=40.0,
            export_limit_kw=40.0,
        ),
        batteries=[_battery(initial_soc_kwh=0.9)],
        solar=SolarConfig(forecast_kw=np.zeros(18)),
        loads=[LoadConfig(name="house", forecast_kw=np.ones(18))],
    )
    assert under.battery_charge_kw[:6].sum() == pytest.approx(0.0, abs=1e-6)
    assert under.battery_discharge_kw[:6].sum() == pytest.approx(0.0, abs=1e-6)
    assert under.battery_charge_kw[6:12].sum() > 1.0  # then it fills up cheaply
    assert under.battery_soc_kwh.min() == pytest.approx(0.9, abs=1e-6)
    # A forecast spike brings the charge forward (Mark Purcell, 27 Dec 2026): 35c
    # now, $2.30 in four hours, 15c after it.
    spike = network.build_plan(
        periods=PeriodGrid(np.ones(12)),
        grid=GridConfig(
            import_price=np.array([0.35] * 4 + [2.30] + [0.15] * 7),
            export_price=np.array([0.30] * 4 + [2.00] + [0.05] * 7),
            import_limit_kw=40.0,
            export_limit_kw=40.0,
        ),
        batteries=[_battery(initial_soc_kwh=0.5)],
        solar=SolarConfig(forecast_kw=np.zeros(12)),
        loads=[LoadConfig(name="house", forecast_kw=np.ones(12))],
    )
    assert spike.battery_charge_kw[:4].sum() > 1.0
    assert spike.battery_discharge_kw[4] > 1.0
    assert spike.battery_soc_kwh[4:].min() >= 1.0 - 1e-6  # the minimum again
    floor = network.soc_floor_kwh(_battery(initial_soc_kwh=0.9), np.ones(30))
    assert list(floor[[0, 23, 24, 29]]) == [0.9, 0.9, 1.0, 1.0]
    floor = network.soc_floor_kwh(_battery(initial_soc_kwh=5.0), np.ones(30))
    assert set(floor) == {1.0}

    # Covering the house so that more solar can be sold is selling (26 Dec
    # 2026): 25c less a 20c margin is under what the energy is worth later.
    sunny = [[0.40] * 4, [0.25] * 4, 0.01, 0.20, 50.0, [5.0] * 4]
    plan = _margin_plan(*sunny)
    assert plan.battery_discharge_kw.sum() == pytest.approx(0.0, abs=1e-6)
    assert plan.grid_export_kw == pytest.approx([4.0] * 4, abs=1e-6)  # the spare
    sunny[3] = 0.0
    assert _margin_plan(*sunny).battery_discharge_kw.sum() > 1.0

    night = ([0.18, 0.18, 0.115, 0.115], [0.11, 0.11, 0.06, 0.06])
    held = _margin_plan(*night, dc=0.05, margin=0.0, soc=20.0)
    assert float(held.batteries[0].discharge_kw[0]) == pytest.approx(0.0, abs=1e-6)
    covered = _margin_plan(*night, dc=0.01, margin=0.04, soc=20.0)
    assert float(covered.batteries[0].discharge_kw[0]) > 0.9
    # The #1749 trade: sell now at 10c, buy back at 5c. Sold at 0.01 with no
    # margin, not sold with the margin.
    trade = ([0.12, 0.05, 0.05], [0.10, 0.02, 0.02])
    assert (
        float(_margin_plan(*trade, dc=0.01, margin=0.0, soc=49.0).grid_export_kw[0])
        > 1.0
    )
    assert float(
        _margin_plan(*trade, dc=0.01, margin=0.04, soc=49.0).grid_export_kw[0]
    ) == pytest.approx(0.0, abs=1e-6)
    # Solar export is never charged: same plan and cost either way.
    sunny = ([0.2, 0.2], [0.1, 0.1])
    a = _margin_plan(*sunny, dc=0.01, margin=0.0, soc=50.0, pv=[5.0, 5.0])
    b = _margin_plan(*sunny, dc=0.01, margin=0.04, soc=50.0, pv=[5.0, 5.0])
    np.testing.assert_allclose(a.grid_export_kw, b.grid_export_kw, atol=1e-6)
    assert a.total_cost == pytest.approx(b.total_cost, abs=1e-6)
    # A committed P2P block is exempt (Mark Purcell, #2229), the same
    # periods export_floor_price exempts: same plan and cost either way.
    pinned = np.array([5.0, np.nan, np.nan])

    def _pinned(margin):
        return build_plan(
            periods=PeriodGrid(np.ones(3)),
            grid=GridConfig(
                import_price=np.array(trade[0]),
                export_price=np.array(trade[1]),
                import_limit_kw=40.0,
                export_limit_kw=40.0,
                fixed_export_kw=pinned,
                battery_sell_margin=margin,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=50.0,
                    initial_soc_kwh=30.0,
                    min_soc_kwh=1.0,
                    max_soc_kwh=50.0,
                    max_charge_kw=20.0,
                    max_discharge_kw=20.0,
                    charge_efficiency=0.9263,
                    discharge_efficiency=0.9263,
                    charge_cost=0.005,
                    discharge_cost=0.01,
                    salvage_value=0.12,
                )
            ],
            solar=SolarConfig(forecast_kw=np.zeros(3)),
            loads=[LoadConfig(name="house", forecast_kw=np.ones(3))],
        )

    free, margined = _pinned(0.0), _pinned(0.04)
    assert float(margined.grid_export_kw[0]) == pytest.approx(5.0, abs=1e-6)
    assert free.total_cost == pytest.approx(margined.total_cost, abs=1e-6)
    # #2684: inside the block the grid's binding constraints are the P2P
    # commitment's own, named as P2P and never as the export limit; the
    # battery discharging into it lists no idle charge side.
    p2p = {
        r["constraint"] for r in free.binding_constraints_now if r["resource"] == "p2p"
    }
    assert {
        "Grid export pinned by P2P export commitment",
        "Grid import held at zero by P2P export commitment",
    } <= p2p
    assert not [r for r in free.binding_constraints_now if r["resource"] == "grid"]
    assert not [
        r
        for r in free.binding_constraints_now
        if r["participant"] == "home" and r["constraint"].startswith("Charge")
    ]
    assert len(free.battery_stored_energy_value["home"]) == 3

    # test_a_block_the_battery_cannot_fund_is_delivered_first_at_its_real_cost:
    # a tester, 5 Dec 2026. A block rate rewritten every 5 minutes went from
    # 4.8 to 11.5 kW; each solve read that as 11.5 kW to the block's end, more
    # than the battery held. Every short kWh cost the same (#1761's price, set
    # above anything else), so the plan skipped the cheapest five-minutes
    # (export 11.5, 0, 9.4, 11.5, 11.5, 0 ...), bought the house's use from the
    # grid all night and ran the battery to its minimum to feed the block.
    # Now a block that cannot be met in full is delivered from its start
    # (the present rate is the one that is known), the sale is all a short
    # kWh loses, and the plan says how far short it is. A block the battery
    # can fund is delivered exactly, as before.
    hb, hn = np.full(36, 5 / 60), np.full(12, 0.5)
    sb_hours = np.concatenate([hb, hn])
    sell_block = np.round(0.14 + 0.05 * np.sin(np.linspace(0.0, 5.0, 36)), 4)
    sell_block[[1, 2, 5, 6]] = [0.085, 0.09, 0.08, 0.095]
    sb_sell = np.concatenate([sell_block, np.full(12, 0.10)])
    sb_t0 = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)

    def _short_block(soc, rate, *, reserve=0.0, previous=None, skip=0):
        pin = np.concatenate([np.full(36, rate), np.full(12, np.nan)])[skip:]
        hours = sb_hours[skip:]
        night = list(range(len(hours) - 12, len(hours)))
        return build_plan(
            periods=PeriodGrid(
                hours, start=sb_t0 + timedelta(hours=float(sb_hours[:skip].sum()))
            ),
            grid=GridConfig(
                import_price=sb_sell[skip:] + 0.09,
                export_price=sb_sell[skip:],
                import_limit_kw=30.0,
                export_limit_kw=25.0,
                fixed_export_kw=pin,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=120.0,
                    initial_soc_kwh=soc,
                    min_soc_kwh=6.0,
                    max_soc_kwh=118.8,
                    max_charge_kw=36.0,
                    max_discharge_kw=30.0,
                    charge_efficiency=0.9695,
                    discharge_efficiency=0.9695,
                    charge_cost=0.01,
                    discharge_cost=0.01,
                    salvage_value=0.0,
                    reserve_kwh=reserve,
                    reserve_release_price=0.30 if reserve else 0.0,
                    reserve_period_indices=night if reserve else None,
                )
            ],
            solar=SolarConfig(forecast_kw=np.zeros(len(hours))),
            loads=[LoadConfig(name="house", forecast_kw=np.full(len(hours), 0.45))],
            previous_plan=previous,
            # No pull toward the previous plan's kW: this is about the block.
            proximal_weight=0.0,
        )

    def _kwh(arr, hours=sb_hours):
        return float(np.sum(np.asarray(arr) * hours[: len(arr)]))

    # A block the battery can fund is delivered exactly, at any cost (#1761):
    # with room to spare, and when it takes the night's house use to do it.
    roomy, tight = _short_block(60.0, 11.5), _short_block(33.5, 8.0)
    for full, rate in ((roomy, 11.5), (tight, 8.0)):
        assert full.status == "optimal"
        np.testing.assert_allclose(full.grid_export_kw[:36], rate, atol=1e-6)
        assert not np.any(full.p2p_block_short_kw > 1e-6)
        assert not np.any(full.p2p_block_short_mode)
    assert _kwh(roomy.grid_import_kw) == pytest.approx(0.0, abs=1e-6)
    assert _kwh(tight.grid_import_kw) == pytest.approx(1.39, abs=0.02)

    # One it cannot fund (34.5 kWh asked, 26.7 kWh above the minimum).
    short = _short_block(33.5, 11.5)
    assert short.status == "optimal"
    exp = np.asarray(short.grid_export_kw[:36])
    # Delivered first: the present rate in full, and once it stops it never
    # resumes (full rate, at most one partial period, then nothing).
    assert exp[0] == pytest.approx(11.5, abs=1e-6)
    assert np.all(np.diff(exp) <= 1e-6)
    assert int(np.sum((exp > 1e-6) & (exp < 11.5 - 1e-6))) <= 1
    # At its real cost: the house is not bought from the grid to feed the
    # block (it was, all night: 4.05 kWh), and it still delivers what it can
    # spare.
    assert _kwh(short.grid_import_kw) == pytest.approx(0.0, abs=1e-3)
    delivered = _kwh(exp)
    assert 15.0 < delivered < 26.7
    # Said out loud: how far short, and where.
    assert _kwh(short.p2p_block_short_kw) == pytest.approx(34.5 - delivered, abs=1e-3)
    np.testing.assert_allclose(short.p2p_block_short_kw[:36], 11.5 - exp, atol=1e-6)
    assert np.all(short.p2p_block_short_mode[:36])
    assert not np.any(short.p2p_block_short_mode[36:])

    # The soft reserve holds against a block that cannot be met (it did not).
    held = _short_block(33.5, 11.5, reserve=9.0)
    assert float(held.battery_soc_kwh[-1]) >= 9.0 - 1e-3
    assert _kwh(held.grid_export_kw[:36]) < delivered

    # Once short, a block stays short to its end: a rate that drops (or the
    # hour that passes) must not make the plan pay anything to deliver the
    # rest after all. Here the next solve asks 8 kW, which the battery could
    # fund by buying the night's house use; with the short plan before it,
    # nothing is bought and the block is still delivered from its start.
    after = float(held.battery_soc_kwh[0])
    fresh = _short_block(after, 8.0, reserve=9.0, skip=1)
    np.testing.assert_allclose(fresh.grid_export_kw[:35], 8.0, atol=1e-6)
    assert _kwh(fresh.grid_import_kw, sb_hours[1:]) > 1.0
    latched = _short_block(after, 8.0, reserve=9.0, skip=1, previous=held)
    assert _kwh(latched.grid_import_kw, sb_hours[1:]) == pytest.approx(0.0, abs=1e-3)
    assert float(latched.battery_soc_kwh[-1]) >= 9.0 - 1e-3
    assert np.all(latched.p2p_block_short_mode[:35])
    lat = np.asarray(latched.grid_export_kw[:35])
    assert lat[0] == pytest.approx(8.0, abs=1e-6)
    assert np.all(np.diff(lat) <= 1e-6)
    assert _kwh(lat, sb_hours[1:]) < _kwh(fresh.grid_export_kw[:35], sb_hours[1:])

    # test_curtailment_costs_the_plan_and_it_acts_early_where_that_pays
    # (Mark Purcell, 6 Dec 2026: solar held back is energy lost, so the plan
    # should spend effort avoiding it where that is cheaper). A curtailed kWh
    # costs 2 c, capped just under the size of a negative export price.
    _solver_lp._lex_calibration_failed_until = 0.0
    rates = network.solar_curtailment_rates(np.array([0.06, 0.0, -0.005, -0.03, -0.08]))
    np.testing.assert_allclose(rates, [0.02, 0.02, 0.0045, 0.02, 0.02], atol=1e-12)
    # Never as much as exporting would cost: at any negative price the plan
    # still curtails and does not export at a loss to avoid it.
    assert np.all(rates[2:] < np.array([0.005, 0.03, 0.08]))

    cd_hrs = np.arange(24) + 6  # hourly from 06:00
    cd_solar = np.clip(10.5 * np.sin((cd_hrs - 6) / 12 * np.pi), 0, None)
    cd_solar[cd_hrs >= 18] = 0
    cd_load = np.where((cd_hrs >= 17) & (cd_hrs < 23), 3.0, 1.0).astype(float)
    cd_imp = np.where((cd_hrs >= 17) & (cd_hrs < 21), 0.45, 0.30)

    def _curtail_day(exp, export_limit, pool=False, can_curtail=True):
        return build_plan(
            periods=PeriodGrid(np.ones(24)),
            grid=GridConfig(
                import_price=cd_imp,
                export_price=exp,
                import_limit_kw=20.0,
                export_limit_kw=export_limit,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=13.5,
                    initial_soc_kwh=4.0,
                    min_soc_kwh=1.0,
                    max_soc_kwh=13.5,
                    max_charge_kw=5.0,
                    max_discharge_kw=5.0,
                    charge_efficiency=0.95,
                    discharge_efficiency=0.95,
                    charge_cost=0.005,
                    discharge_cost=0.005,
                    salvage_value=0.10,
                )
            ],
            solar=SolarConfig(forecast_kw=cd_solar, can_curtail=can_curtail),
            loads=[LoadConfig(name="house", forecast_kw=cd_load)],
            adequacy_loads=[
                AdequacyLoadConfig(
                    name="pool",
                    max_power_kw=2.0,
                    target_kwh=8.0,
                    earliest_period=0,
                    deadline_period=11,
                    shortfall_price=50.0,
                )
            ]
            if pool
            else None,
        )

    def _cd_kwh(kw):
        return float(np.sum(kw))  # hourly periods

    def _grid_money(plan, exp):
        return float(np.sum(cd_imp * plan.grid_import_kw - exp * plan.grid_export_kw))

    # A day the forecast predicts curtailment: 80 kWh of solar, a 13.5 kWh
    # battery at 30 %, export worth 3 c early, 1 c at 09:00, negative from
    # 10:00 to 15:00 (-3 c, -8 c at 12:00-14:00). Free, the plan sold 1 kWh
    # before 10:00, put 9.7 kWh (11.1 with no export limit) into the battery
    # in the negative hours and curtailed 35.7 kWh (32.9).
    predicted = np.full(24, 0.06)
    predicted[(cd_hrs >= 6) & (cd_hrs < 9)] = 0.03
    predicted[(cd_hrs >= 9) & (cd_hrs < 10)] = 0.01
    predicted[(cd_hrs >= 10) & (cd_hrs < 15)] = -0.03
    predicted[(cd_hrs >= 12) & (cd_hrs < 14)] = -0.08
    predicted[(cd_hrs >= 15) & (cd_hrs < 17)] = 0.02
    predicted[(cd_hrs >= 17) & (cd_hrs < 21)] = 0.12
    negative = predicted < 0
    for limit, free_curtailed, free_money in (
        (5.0, 35.71, 2.708),
        (20.0, 32.86, 2.665),
    ):
        day = _curtail_day(predicted, limit)
        assert day.status == "optimal"
        # It sells early for pennies to make room...
        assert _cd_kwh(day.battery_discharge_kw[cd_hrs < 10]) == pytest.approx(
            2.85, abs=0.02
        )
        # ...keeps the battery's charging for the hours that would otherwise
        # be curtailed...
        assert _cd_kwh(day.battery_charge_kw[negative]) > 11.5
        # ...and curtails less, for no more grid money.
        assert _cd_kwh(day.solar_curtailed_kw) < free_curtailed - 2.0
        assert _grid_money(day, predicted) <= free_money + 1e-3
        # It never exports at a loss to avoid curtailing.
        assert _cd_kwh(day.grid_export_kw[negative]) == pytest.approx(0.0, abs=1e-6)
        # What the curtailment cost the plan, on its own: 2 c a kWh here.
        assert day.solar_curtailment_cost == pytest.approx(
            0.02 * _cd_kwh(day.solar_curtailed_kw), rel=1e-6
        )
    # No control is plugged in anywhere yet, so every site plans like this
    # one: what the 5 kW export limit forces is still shown as curtailment
    # (never as export above the limit), after the early actions.
    limited = _curtail_day(predicted, 5.0)
    assert np.all(limited.grid_export_kw <= 5.0 + 1e-6)
    at_limit = (limited.grid_export_kw >= 5.0 - 1e-6) & (predicted > 0)
    assert _cd_kwh(limited.solar_curtailed_kw[at_limit]) == pytest.approx(
        1.42, abs=0.02
    )
    # With why, read off the plan: 10:00-11:00 the price is negative and the
    # battery is charging flat out; 12:00-14:00 it is full; at 15:00 the price
    # is positive again and the export limit is what holds the rest back.
    assert limited.solar_curtailment_reason[:10] == (
        (None,) * 4 + ("export_price",) * 5 + ("export_limit",)
    )
    assert limited.solar_curtailment_battery[:10] == (
        (None,) * 4 + ("charging_at_limit",) * 2 + ("full",) * 4
    )
    assert not any(limited.solar_curtailment_reason[10:])

    # A flexible load whose cheap default is to run early: a pool (8 kWh,
    # 2 kW, any time 06:00-18:00) on a day export is worth nothing until
    # 11:00 and negative from 11:00 to 15:00. Free, it ran 08:00-12:00 and
    # the plan curtailed 38.1 kWh; priced, it runs in the hours that would be
    # curtailed and the morning's solar is exported instead.
    flexible = np.full(24, 0.0)
    flexible[(cd_hrs >= 11) & (cd_hrs < 15)] = -0.05
    flexible[(cd_hrs >= 17) & (cd_hrs < 21)] = 0.12
    moved = _curtail_day(flexible, 20.0, pool=True)
    assert moved.status == "optimal"
    pool_kw = moved.adequacy_loads[0].power_kw
    assert _cd_kwh(pool_kw[flexible < 0]) == pytest.approx(8.0, abs=1e-3)
    assert _cd_kwh(moved.solar_curtailed_kw) < 38.13 - 20.0
    assert _grid_money(moved, flexible) <= 3.122 + 1e-3

    # test_a_site_without_curtailment_control_only_loses_what_its_limit_clips
    # (curtailment step 2, household 10 Dec 2026): with nothing at the site
    # to act on the plan's curtailment, the plan may not count on holding
    # solar back. Under a 20 kW limit (above the 10.5 kW solar peak) nothing
    # is held back, so the negative hours export what the battery can't take.
    free_site = _curtail_day(predicted, 20.0, can_curtail=False)
    assert free_site.status == "optimal"
    assert _cd_kwh(free_site.solar_curtailed_kw) == pytest.approx(0.0, abs=1e-6)
    assert _cd_kwh(free_site.grid_export_kw[negative]) > 5.0
    # Under a 5 kW limit, only the solar above the limit, and only with the
    # export at (its share of) the limit, as the inverter clips it.
    clipped = _curtail_day(predicted, 5.0, can_curtail=False)
    assert clipped.status == "optimal"
    cap = np.maximum(cd_solar - 5.0, 0.0)
    assert np.all(clipped.solar_curtailed_kw <= cap + 1e-6)
    held = clipped.solar_curtailed_kw > 1e-4
    assert np.all(
        clipped.grid_export_kw[held]
        >= 5.0 * clipped.solar_curtailed_kw[held] / cap[held] - 1e-6
    )
    # The site that can curtail holds back more than one that can't.
    assert _cd_kwh(clipped.solar_curtailed_kw) < _cd_kwh(limited.solar_curtailed_kw)
    assert network.solar_clip_bound(True, 9.0, 5.0) == float("inf")
    assert network.solar_clip_bound(False, 9.0, 5.0) == pytest.approx(4.0)
    assert network.solar_clip_bound(False, 3.0, 5.0) == 0.0
    assert network.solar_clip_bound(False, 3.0, float("inf")) == 0.0

    # test_a_sunny_block_is_delivered_without_curtailment_control (30 Dec
    # 2026): a block fixes the export and stops the battery charging, so the
    # solar above it had nowhere to go, the plan had no solution and the block
    # was dropped. The same for a committed 0 and for a price-spike override
    # that fills the export limit from the battery.
    def _sunny_block(can_curtail, rate, spike=None):
        fixed = np.array([np.nan, rate, rate, np.nan])
        if spike is not None:
            fixed = np.array([rate, rate, np.nan, np.nan])
        _solver_lp._lex_calibration_failed_until = 0.0
        plan = build_plan(
            periods=PeriodGrid(np.ones(4)),
            grid=GridConfig(
                import_price=np.full(4, 0.30),
                export_price=np.full(4, 0.10),
                import_limit_kw=20.0,
                export_limit_kw=10.0,
                fixed_export_kw=fixed,
            ),
            batteries=[
                BatteryConfig(
                    name="home",
                    capacity_kwh=40.0,
                    initial_soc_kwh=30.0,
                    min_soc_kwh=2.0,
                    max_soc_kwh=40.0,
                    max_charge_kw=10.0,
                    max_discharge_kw=10.0,
                    charge_efficiency=0.95,
                    discharge_efficiency=0.95,
                    charge_cost=0.005,
                    discharge_cost=0.01,
                    salvage_value=0.05,
                    spike_override_discharge_kw=spike,
                )
            ],
            solar=SolarConfig(forecast_kw=np.full(4, 8.0), can_curtail=can_curtail),
            loads=[LoadConfig(name="house", forecast_kw=np.ones(4))],
        )
        # not a fallback solve either: the first pass had its optimum
        assert _solver_lp._lex_calibration_failed_until == 0.0
        assert plan.status == "optimal"
        return plan

    for rate in (5.0, 0.0):
        off, on = _sunny_block(False, rate), _sunny_block(True, rate)
        for block_plan in (off, on):
            assert block_plan.grid_export_kw[1:3] == pytest.approx([rate, rate])
            assert block_plan.solar_curtailed_kw[1:3] == pytest.approx([7.0 - rate] * 2)
        # outside the block the switch-off rule still holds: nothing held back
        assert off.solar_curtailed_kw[[0, 3]] == pytest.approx([0.0, 0.0], abs=1e-6)
    spiked = _sunny_block(False, 5.0, spike=10.0)
    assert spiked.grid_export_kw[0] == pytest.approx(10.0)
    assert spiked.solar_curtailed_kw[0] == pytest.approx(7.0)


def _tank_plan(n=24, **coupling):
    th = {
        "name": "hws",
        "max_power_kw": 3.0,
        "initial_temperature_c": 40.0,
        "target_temperature_c": 60.0,
        "earliest_period": 0,
        "deadline_period": n - 1,
        "heating_rate_c_per_kwh": 8.0,
        "idle_decay_c_per_hour": 0.3,
        **coupling,
    }
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.full(n, 0.30),
            export_price=np.full(n, 0.05),
            import_limit_kw=20.0,
            export_limit_kw=20.0,
        ),
        batteries=[_idle_battery()],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[LoadConfig(name="load", forecast_kw=np.ones(n))],
        thermal_loads=[ThermalLoadConfig(**th)],
    )


def _tank_kwh(plan) -> float:
    return float(plan.thermal_loads[0].power_kw.sum())


# --- #492: per-load intent bands -----------------------------------------------


def _signal_plan(import_price, *, sheddable=None, adequacy=None, signals=True):
    n = len(import_price)
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.asarray(import_price, dtype=float),
            export_price=np.zeros(n),
            import_limit_kw=20.0,
            export_limit_kw=20.0,
        ),
        batteries=[_idle_battery()],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[],
        sheddable_loads=sheddable,
        adequacy_loads=adequacy,
        adequacy_semi_continuous=False,
        compute_signals=signals,
    )


# --- the export floor ("don't sell below", household 20 Oct 2026) ---------------

_FLOOR_N = 12
_FLOOR_H = np.full(_FLOOR_N, 0.5)


def _floor_battery(soc, capacity=15.0, **over):
    return BatteryConfig(
        **{
            "name": "home",
            "capacity_kwh": capacity,
            "initial_soc_kwh": soc,
            "min_soc_kwh": 2.0,
            "max_soc_kwh": capacity,
            "max_charge_kw": 36.0,
            "max_discharge_kw": 36.0,
            "charge_efficiency": 0.97,
            "discharge_efficiency": 0.97,
            "charge_cost": 0.0,
            "discharge_cost": 0.01,
            "salvage_value": 0.0,
            **over,
        }
    )


def _floor_plan(floor, *, soc, surplus, morning_export, fixed=None, capacity=15.0, **b):
    """The 20 Oct morning: four sunny half-hours with `surplus` kW spare,
    two of cheaper grid with no sun, then an evening at 40c."""
    n = _FLOOR_N
    exp = np.array([morning_export] * 4 + [0.06] * 2 + [0.30] * 6)
    imp = np.array([0.16] * 4 + [0.084] * 2 + [0.40] * 6)
    return build_plan(
        periods=PeriodGrid(_FLOOR_H),
        grid=GridConfig(
            import_price=imp,
            export_price=exp,
            import_limit_kw=60.0,
            export_limit_kw=40.0,
            fixed_export_kw=fixed,
            export_floor_price=floor,
        ),
        batteries=[_floor_battery(soc, capacity, **b)],
        solar=SolarConfig(forecast_kw=np.array([3.0 + surplus] * 4 + [0.0] * 8)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, 3.0))],
    )


# --- #467: the per-period away mask ----------------------------------------------

_SWING_N = 10


def _swing_plan(*batteries, n=_SWING_N, load=1.0):
    """Dirt cheap for the first half, dear for the second: every reason to
    charge early and discharge late, so a period at exactly 0 is gated, not
    merely unattractive."""
    half = n // 2
    price = np.array([0.05] * half + [0.60] * (n - half))
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=price,
            export_price=price - 0.02,
            import_limit_kw=200.0,
            export_limit_kw=200.0,
        ),
        batteries=list(batteries),
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, load))],
    )


def _car(name="ev", **over):
    return BatteryConfig(
        **{
            "name": name,
            "capacity_kwh": 40.0,
            "initial_soc_kwh": 20.0,
            "min_soc_kwh": 4.0,
            "max_soc_kwh": 40.0,
            "max_charge_kw": 10.0,
            "max_discharge_kw": 10.0,
            "charge_efficiency": 0.95,
            "discharge_efficiency": 0.95,
            "charge_cost": 0.005,
            "discharge_cost": 0.01,
            "salvage_value": 0.10,
            **over,
        }
    )


def _moves(b, periods):
    return sum(float(b.charge_kw[t]) + float(b.discharge_kw[t]) for t in periods)


# --- #491: the grid operator's headroom signals --------------------------------


def _operator_plan(n, solar, load, import_cap, export_cap, signals=True):
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.full(n, 0.30),
            export_price=np.full(n, 0.10),
            import_limit_kw=import_cap,
            export_limit_kw=export_cap,
        ),
        batteries=[_idle_battery()],
        solar=SolarConfig(forecast_kw=np.full(n, solar)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, load))],
        compute_signals=signals,
    )


# --- #567: the price spike override pins period 0, the first battery only --------


def _spike_battery(name="home", **over):
    return BatteryConfig(
        **{
            "name": name,
            "capacity_kwh": 40.0,
            "initial_soc_kwh": 30.0,
            "min_soc_kwh": 2.0,
            "max_soc_kwh": 40.0,
            "max_charge_kw": 10.0,
            "max_discharge_kw": 10.0,
            "charge_efficiency": 0.95,
            "discharge_efficiency": 0.95,
            "charge_cost": 0.01,
            "discharge_cost": 0.01,
            "salvage_value": 0.0,
            **over,
        }
    )


def _spike_plan(batteries, price, n=4, fixed=None):
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.full(n, price),
            export_price=np.full(n, price / 10.0),
            import_limit_kw=50.0,
            export_limit_kw=50.0,
            fixed_export_kw=fixed,
        ),
        batteries=batteries,
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, 2.0))],
    )


# --- #1654: the soft battery reserve ----------------------------------------------


def _reserve_plan(start, reserve, release, export, window, n=8, imp=5.0, load=0.0):
    battery = BatteryConfig(
        name="home",
        capacity_kwh=100.0,
        initial_soc_kwh=start,
        min_soc_kwh=2.0,
        max_soc_kwh=100.0,
        max_charge_kw=36.0,
        max_discharge_kw=36.0,
        charge_efficiency=0.97,
        discharge_efficiency=0.97,
        charge_cost=0.0,
        discharge_cost=0.01,
        salvage_value=0.0,
        reserve_kwh=reserve,
        reserve_release_price=release,
        reserve_period_indices=window,
    )
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.full(n, imp),
            export_price=np.asarray(export, dtype=float) * np.ones(n),
            import_limit_kw=60.0,
            export_limit_kw=40.0,
        ),
        batteries=[battery],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, load))],
    )


# --- price risk aversion (household 21 Aug 2026; split by Mark Purcell) ----------


def _risk_plan(imp, exp, *, upper=None, lower=None, a=0.0, b=0.0):
    n = len(imp)
    return build_plan(
        periods=PeriodGrid(np.ones(n)),
        grid=GridConfig(
            import_price=np.asarray(imp, dtype=float),
            export_price=np.asarray(exp, dtype=float),
            import_limit_kw=44.0,
            export_limit_kw=44.0,
            import_price_upper=upper,
            export_price_lower=lower,
        ),
        batteries=[
            BatteryConfig(
                name="battery",
                capacity_kwh=40.0,
                initial_soc_kwh=20.0,
                min_soc_kwh=2.0,
                max_soc_kwh=40.0,
                max_charge_kw=10.0,
                max_discharge_kw=10.0,
                charge_efficiency=0.975,
                discharge_efficiency=0.975,
                charge_cost=0.005,
                discharge_cost=0.01,
                salvage_value=0.15,
            )
        ],
        solar=SolarConfig(forecast_kw=np.zeros(n)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, 1.0))],
        import_price_risk_aversion=a,
        export_price_risk_aversion=b,
    )


# --- #774: the thermal deadline is hard, relaxed only when it cannot be met --------


@SETTINGS
@given(
    st.integers(1, 6),
    st.sampled_from([0.5, 1.0]),
    _num(0.5, 4.0),
    _num(0.0, 1.0),
    _num(-5.0, 30.0),
)
def test_a_thermal_deadline_is_hard_and_relaxed_only_when_out_of_reach(
    deadline, width, power, decay, margin
):
    """#774: the hot-water guarantee broke five times as a bundle of soft
    costs (#726, #741, #733, #769, #770/#782), so it is a hard row now. At
    full power the #897 idle scaling removes decay, so the most the tank can
    reach by its deadline is exactly initial + rate x power x hours. A
    target within that is met (the single solve is feasible and the plan
    never relaxes); one beyond it makes the single solve infeasible, and
    `build_plan` relaxes that load by name and still plans."""
    n = deadline + 2
    reach = 20.0 + 2.0 * power * width * (deadline + 1)
    target = reach - margin
    if abs(margin) < 1e-3:
        return
    kw = {
        "periods": PeriodGrid(np.full(n, width)),
        "grid": GridConfig(
            import_price=np.full(n, 0.30),
            export_price=np.full(n, 0.05),
            import_limit_kw=power + 5.0,
            export_limit_kw=5.0,
        ),
        "batteries": [_idle_battery()],
        "solar": SolarConfig(forecast_kw=np.zeros(n)),
        "loads": [LoadConfig(name="load", forecast_kw=np.ones(n))],
        "thermal_loads": [
            ThermalLoadConfig(
                name="hws",
                max_power_kw=power,
                initial_temperature_c=20.0,
                target_temperature_c=target,
                earliest_period=0,
                deadline_period=deadline,
                heating_rate_c_per_kwh=2.0,
                idle_decay_c_per_hour=decay,
            )
        ],
    }
    once = network._build_plan_once(**kw)
    plan = build_plan(**kw)
    assert plan.status == "optimal"
    if margin > 0:
        assert once.status == "optimal"
        assert plan.thermal_guarantee_relaxed == []
        assert plan.thermal_loads[0].temperature_c[deadline] >= target - 1e-5
    else:
        assert once.status == "infeasible"
        assert plan.thermal_guarantee_relaxed == ["hws"]


# --- #467 stage 1: several batteries, each its own -------------------------------


def _pack(name, eff, **over):
    return BatteryConfig(
        **{
            "name": name,
            "capacity_kwh": 40.0,
            "initial_soc_kwh": 20.0,
            "min_soc_kwh": 2.0,
            "max_soc_kwh": 40.0,
            "max_charge_kw": 10.0,
            "max_discharge_kw": 10.0,
            "charge_efficiency": eff,
            "discharge_efficiency": eff,
            "charge_cost": 0.01,
            "discharge_cost": 0.01,
            "salvage_value": 0.10,
            **over,
        }
    )


@SETTINGS
@given(_num(0.0, 10.0), _num(10.0, 30.0), _num(0.5, 3.0))
def test_the_rate_limit_holds_each_battery_to_its_own_previous_value(
    home_prev, ev_prev, rate
):
    """#467 stage 1, mechanism 2 (the cross-solve rate limit): each battery's
    period-0 discharge stays within the rate of ITS OWN previous value,
    matched by name. The previous plan lists them in the other order, so
    matching by position, or by the old aggregate, lands a battery in the
    other's band, which its own limits cannot always reach."""
    start = datetime(2026, 9, 8, 17, 0, tzinfo=UTC)
    periods = PeriodGrid(np.ones(1), start=start)
    total = home_prev + ev_prev
    previous = Plan(
        status="optimal",
        periods=periods,
        battery_charge_kw=np.zeros(1),
        battery_discharge_kw=np.array([total]),
        battery_soc_kwh=np.zeros(1),
        grid_import_kw=np.zeros(1),
        grid_export_kw=np.array([max(0.0, total - 1.0)]),
        export_bonus_kw=np.zeros(1),
        solar_used_kw=np.zeros(1),
        solar_curtailed_kw=np.zeros(1),
        sheddable_loads=[],
        adequacy_loads=[],
        total_cost=None,
        soc_penalty_cost=0.0,
        iterations=0,
        batteries=[
            BatteryPlan(
                name="ev",
                charge_kw=np.zeros(1),
                discharge_kw=np.array([ev_prev]),
                soc_kwh=np.array([80.0]),
            ),
            BatteryPlan(
                name="home",
                charge_kw=np.zeros(1),
                discharge_kw=np.array([home_prev]),
                soc_kwh=np.array([10.0]),
            ),
        ],
    )
    plan = build_plan(
        periods=periods,
        grid=GridConfig(
            import_price=np.full(1, 0.30),
            export_price=np.full(1, 0.05),
            import_limit_kw=200.0,
            export_limit_kw=200.0,
        ),
        batteries=[
            _pack(
                "home", 0.95, capacity_kwh=20.0, initial_soc_kwh=15.0, max_soc_kwh=20.0
            ),
            _pack(
                "ev",
                0.95,
                capacity_kwh=100.0,
                initial_soc_kwh=80.0,
                max_soc_kwh=100.0,
                max_discharge_kw=30.0,
            ),
        ],
        solar=SolarConfig(forecast_kw=np.zeros(1)),
        loads=[LoadConfig(name="house", forecast_kw=np.ones(1))],
        previous_plan=previous,
        proximal_weight=0.0,
        max_rate_kw=rate,
    )
    assert plan.status == "optimal"
    by = {b.name: float(b.discharge_kw[0]) for b in plan.batteries}
    assert abs(by["home"] - home_prev) <= rate + 1e-6
    assert abs(by["ev"] - ev_prev) <= rate + 1e-6


def test_a_plan_needs_named_batteries_each_once():
    # test_a_plan_needs_named_batteries_each_once: #467 stage 1: at least one battery, and each name once (the name is
    _solver_lp._lex_calibration_failed_until = 0.0
    for names, says in [([], "at least one"), (["home", "home"], "unique names")]:
        with pytest.raises(ValueError, match=says):
            build_plan(
                periods=PeriodGrid(np.ones(2)),
                grid=GridConfig(
                    import_price=np.full(2, 0.3),
                    export_price=np.full(2, 0.05),
                    import_limit_kw=10.0,
                    export_limit_kw=10.0,
                ),
                batteries=[_pack(n, 0.95) for n in names],
                solar=SolarConfig(forecast_kw=np.zeros(2)),
            )

    # test_a_departure_past_the_plan_changes_nothing: #563 item 3: a departure deadline beyond this solve's horizon is not
    _solver_lp._lex_calibration_failed_until = 0.0
    base = _swing_plan(_car())
    later = _swing_plan(
        _car(must_have_soc_by_period_index=_SWING_N + 5, must_have_soc_kwh=39.0)
    )
    np.testing.assert_allclose(
        later.batteries[0].soc_kwh, base.batteries[0].soc_kwh, atol=1e-6
    )
    assert later.total_cost == pytest.approx(base.total_cost, abs=1e-6)

    # test_only_a_shared_charger_with_a_ceiling_gets_the_binary: Independent batteries may still charge and discharge at once; that is
    _solver_lp._lex_calibration_failed_until = 0.0
    for groups in [
        ({}, {}),  # two independent batteries
        ({"shared_charger_group": "g", "shared_charger_max_kw": 7.0}, {}),  # one member
        ({"shared_charger_group": "g"}, {"shared_charger_group": "g"}),  # no ceiling
    ]:
        batteries = [_small("a", **groups[0]), _small("c", **groups[1])]
        assert network._shared_charger_groups(batteries) == {}
        plan = _paid_to_import(*batteries)
        assert not any(
            n.startswith("charger_dir_")
            for n in network._opposing_flow_binaries(plan, batteries)
        )

    # test_a_shut_period_is_degenerate_whatever_else_is_in_the_solve: #1981 (#492's flag): an adequacy period outside its window has a
    _solver_lp._lex_calibration_failed_until = 0.0
    for neighbour in [False, True]:
        for price in [(0.2, 0.2, 0.2), (0.5, 0.25, 0.4)]:
            _solver_lp._lex_calibration_failed_until = 0.0
            n = len(price)
            plan = build_plan(
                periods=PeriodGrid(np.ones(n)),
                grid=GridConfig(
                    import_price=np.asarray(price),
                    export_price=np.zeros(n),
                    import_limit_kw=20.0,
                    export_limit_kw=20.0,
                ),
                batteries=[_idle_battery()],
                solar=SolarConfig(forecast_kw=np.zeros(n)),
                loads=[],
                sheddable_loads=[
                    SheddableLoadConfig(
                        name="pool", forecast_kw=np.ones(n), shed_cost=0.3
                    )
                ]
                if neighbour
                else None,
                adequacy_loads=[
                    AdequacyLoadConfig(
                        name="hws",
                        max_power_kw=3.0,
                        target_kwh=1.0,
                        deadline_period=0,
                        earliest_period=0,
                        shortfall_price=5.0,
                    )
                ],
                adequacy_semi_continuous=False,
                compute_signals=True,
            )
            assert plan.status == "optimal"
            sig = plan.load_signals[-1]
            assert sig.name == "hws"
            for t in range(1, n):
                assert sig.degenerate[t], t
                assert sig.band_min_kw[t] == sig.band_max_kw[t] == pytest.approx(0.0)


# --- #563 items 2-3, #779: availability, the away prefix, the shared charger ------


def _paid_to_import(*batteries, import_price=-1.0, export_price=-2.0):
    """#2031's reproduction: three hours, paid to import, nothing to serve."""
    return build_plan(
        periods=PeriodGrid(np.ones(3)),
        grid=GridConfig(
            import_price=np.full(3, import_price),
            export_price=np.full(3, export_price),
            import_limit_kw=28.0,
            export_limit_kw=10.0,
        ),
        batteries=list(batteries),
        solar=SolarConfig(forecast_kw=np.zeros(3)),
        loads=[LoadConfig(name="house", forecast_kw=np.zeros(3))],
    )


def _small(name, **kw):
    return BatteryConfig(
        name=name,
        capacity_kwh=5.0,
        initial_soc_kwh=0.0,
        min_soc_kwh=0.0,
        max_soc_kwh=4.375,
        max_charge_kw=7.0,
        max_discharge_kw=7.0,
        charge_efficiency=0.875,
        discharge_efficiency=0.875,
        charge_cost=0.005,
        discharge_cost=0.005,
        salvage_value=0.0,
        **kw,
    )


def test_a_first_solve_through_one_charger_both_ways_is_flagged():
    """#2031: the first solve, before any direction round, discharges one
    member into the other; the rounds start from that being named."""
    group = {"shared_charger_group": "g", "shared_charger_max_kw": 7.0}
    batteries = [_small("a", **group), _small("c", **group)]
    first = network._build_plan_thermal_fallback(
        periods=PeriodGrid(np.ones(3)),
        grid=GridConfig(
            import_price=np.full(3, -1.0),
            export_price=np.full(3, -2.0),
            import_limit_kw=28.0,
            export_limit_kw=10.0,
        ),
        batteries=batteries,
        solar=SolarConfig(forecast_kw=np.zeros(3)),
        loads=[LoadConfig(name="house", forecast_kw=np.zeros(3))],
    )
    charging = sum(b.charge_kw for b in first.batteries)
    discharging = sum(b.discharge_kw for b in first.batteries)
    opposed = np.flatnonzero(np.minimum(charging, discharging) > 1e-6)
    assert opposed.size
    flagged = network._opposing_flow_binaries(first, batteries)
    assert {f"charger_dir_g_{t}" for t in opposed} <= flagged
    assert not any(
        n.startswith("charger_dir_") for n in network._opposing_flow_binaries(first)
    )


def test_one_charger_never_charges_one_member_from_another():
    """#2031 (Mark Purcell): a shared charger is one conversion path. Paid to
    import, the plan once discharged one member into the other through it to
    burn energy in losses, and used 6.5 of its 7 kW in period 0. Now its
    members all charge or all discharge, and period 0 fills the charger."""
    group = {"shared_charger_group": "g", "shared_charger_max_kw": 7.0}
    plan = _paid_to_import(_small("a", **group), _small("c", **group))
    assert plan.status == "optimal"
    assert plan.direction_exclusivity == "enforced"
    charging = sum(b.charge_kw for b in plan.batteries)
    discharging = sum(b.discharge_kw for b in plan.batteries)
    assert (np.minimum(charging, discharging) <= 1e-6).all()
    assert float(charging[0]) == pytest.approx(7.0, abs=1e-6)
    # #2684: the full charger is named as its own binding constraint, and
    # each member has its own value of stored energy for every period. Paid
    # to import, more stored energy is worth less than nothing to both.
    rows = plan.binding_constraints_now
    (charger,) = [r for r in rows if r["resource"] == "charger"]
    assert (charger["constraint"], charger["participant"]) == (
        "Shared charger limit",
        "g",
    )
    assert charger["shadow_price"] > 0
    stored = plan.battery_stored_energy_value
    assert list(stored) == ["a", "c"] and all(len(v) == 3 for v in stored.values())
    for name in ("a", "c"):
        (own,) = [
            r["shadow_price"]
            for r in rows
            if r["participant"] == name and r["constraint"] == "Stored energy value"
        ]
        assert own == stored[name][0] < 0
    # A fault in this readout never costs the plan: both come back empty.
    assert shadow_prices.for_plan(None, None, [1.0], ["a"]) == {
        "binding_constraints_now": [],
        "battery_stored_energy_value": {},
    }

    # --- #2652: a vehicle's per-period limits ---------------------------------
    # test_a_member_on_another_charger_is_left_out_of_the_shared_limit: two
    # cars share a 10 kW charger and period 0 is by far the cheapest, so both
    # want all of it. "c" is on a 3 kW charge-only charger in period 0 and
    # back on the shared one after it: period 0 carries 10 + 3, and the
    # later periods share the 10 again.
    shared = {"shared_charger_group": "dc", "shared_charger_max_kw": 10.0}
    price = np.array([0.01] + [0.30] * 4 + [0.60] * 5)

    def _two_cars(**c_fields):
        return build_plan(
            periods=PeriodGrid(np.ones(10)),
            grid=GridConfig(
                import_price=price,
                export_price=price - 0.02,
                import_limit_kw=200.0,
                export_limit_kw=200.0,
            ),
            batteries=[_car("a", **shared), _car("c", **shared, **c_fields)],
            solar=SolarConfig(forecast_kw=np.zeros(10)),
            loads=[LoadConfig(name="house", forecast_kw=np.ones(10))],
        )

    both_on = _two_cars()
    assert float(sum(b.charge_kw[0] for b in both_on.batteries)) == pytest.approx(
        10.0, abs=1e-6
    )
    plan = _two_cars(
        charge_limit_kw_by_period=(3.0,),
        discharge_limit_kw_by_period=(0.0,),
        off_shared_charger_period_indices=[0],
    )
    assert plan.status == "optimal"
    by_name = {b.name: b for b in plan.batteries}
    assert float(by_name["a"].charge_kw[0]) == pytest.approx(10.0, abs=1e-6)
    assert float(by_name["c"].charge_kw[0]) == pytest.approx(3.0, abs=1e-6)
    together = sum(b.charge_kw + b.discharge_kw for b in plan.batteries)
    assert (together[1:] <= 10.0 + 1e-6).all()

    # test_each_direction_keeps_its_own_limit_by_period: cheap then dear, so
    # an unlimited car charges flat out early and discharges flat out late.
    # Limits shorter than the horizon leave the later periods alone.
    free = _swing_plan(_car())
    held = _swing_plan(
        _car(
            charge_limit_kw_by_period=(0.0, 4.0),
            discharge_limit_kw_by_period=(10.0,) * 5 + (0.0, 2.5),
        )
    )
    assert held.status == "optimal"
    (b,) = held.batteries
    assert float(b.charge_kw[0]) == pytest.approx(0.0, abs=1e-9)
    assert float(b.charge_kw[1]) <= 4.0 + 1e-6
    assert float(b.discharge_kw[5]) == pytest.approx(0.0, abs=1e-9)
    assert float(b.discharge_kw[6]) <= 2.5 + 1e-6
    assert float(free.batteries[0].discharge_kw[5:7].sum()) > 2.5 + 1e-6
    assert float(b.discharge_kw[7:].max()) == pytest.approx(10.0, abs=1e-6)

    # test_a_per_plug_budget_is_shared_by_its_periods: 6 kWh across the three
    # dear periods it names, where the free car delivers far more; the
    # periods after them are not held. Each row is named for its battery.
    budget = _swing_plan(_car(discharge_budgets=[([5, 6, 7, 99], 6.0), ([8], 3.0)]))
    assert budget.status == "optimal"
    (b,) = budget.batteries
    assert float(free.batteries[0].discharge_kw[5:8].sum()) > 6.0 + 1e-6
    assert float(b.discharge_kw[5:8].sum()) == pytest.approx(6.0, abs=1e-6)
    assert float(b.discharge_kw[8]) == pytest.approx(3.0, abs=1e-6)
    assert float(b.discharge_kw[9]) == pytest.approx(10.0, abs=1e-6)
    assert {"discharge_budget_ev_0", "discharge_budget_ev_1"} <= set(budget.duals)
    # #2684: the dearest of them is listed as that car's own binding
    # constraint, at that row's dual; a car with no budget lists none. A
    # period limit of 0 reads as not available, never as a limit reached.
    (listed,) = [
        r
        for r in budget.binding_constraints_now
        if r["constraint"] == "Discharge budget"
    ]
    assert (listed["resource"], listed["participant"]) == ("battery", "ev")
    assert listed["shadow_price"] > 0
    assert listed["shadow_price"] == pytest.approx(
        max(abs(budget.duals[f"discharge_budget_ev_{i}"]) for i in (0, 1)), abs=1e-4
    )
    assert "Discharge budget" not in {
        r["constraint"] for r in free.binding_constraints_now
    }
    assert not {"Max charge power", "Charge at zero (not economical right now)"} & {
        r["constraint"] for r in held.binding_constraints_now
    }

    # test_a_bonus_window_with_no_replug_plans_one_plug_in_at_most (Mark
    # Purcell, #2652: the plan once counted on far more in the bonus than one
    # plug-in can give). 16:00, a dear 17:00-20:00 window, a 10 kW car with a
    # 4.8 kWh per-plug budget, built by the model itself. With no replug
    # assumed the whole plan discharges what is left of this plug-in and no
    # more; an hour later with it spent and no replug, nothing; and with a
    # replug assumed every hour, each hour of the window still holds one
    # plug-in at most.
    from datetime import timedelta

    from solver_inputs import ev_availability as ev

    starts = [
        datetime(2026, 9, 8, 16, tzinfo=UTC) + timedelta(hours=h) for h in range(6)
    ]
    bonus = np.array([0.10, 0.60, 0.60, 0.60, 0.10, 0.10])

    def _bonus_plan(used_kwh=None, replug_hours=None, budget_kwh=4.8):
        scheduled = ev.schedule(
            ev.Settings(10.0, 10.0, replug_hours=replug_hours),
            ev.Reading(
                on_charger=True,
                session_budget_kwh=budget_kwh,
                session_discharged_kwh=used_kwh,
            ),
            starts,
        )
        car = _car(
            charge_limit_kw_by_period=scheduled.charge_kw,
            discharge_limit_kw_by_period=scheduled.discharge_kw,
            discharge_budgets=scheduled.budgets or None,
        )
        plan = build_plan(
            periods=PeriodGrid(np.ones(6)),
            grid=GridConfig(
                import_price=bonus,
                export_price=bonus - 0.02,
                import_limit_kw=200.0,
                export_limit_kw=200.0,
            ),
            batteries=[car],
            solar=SolarConfig(forecast_kw=np.zeros(6)),
            loads=[LoadConfig(name="house", forecast_kw=np.ones(6))],
        )
        assert plan.status == "optimal"
        return plan.batteries[0].discharge_kw

    unlimited = _bonus_plan(budget_kwh=None)
    assert float(unlimited[1:4].sum()) > 3 * 4.8
    assert float(_bonus_plan(used_kwh=0.0).sum()) == pytest.approx(4.8, abs=1e-6)
    assert float(_bonus_plan(used_kwh=1.8).sum()) == pytest.approx(3.0, abs=1e-6)
    assert float(_bonus_plan(used_kwh=4.8).sum()) == pytest.approx(0.0, abs=1e-9)
    hourly = _bonus_plan(used_kwh=1.8, replug_hours=1.0)
    assert float(hourly[0]) <= 3.0 + 1e-6
    assert (hourly[1:4] <= 4.8 + 1e-6).all()
    assert float(hourly[1:4].sum()) == pytest.approx(3 * 4.8, abs=1e-6)
    spent = _bonus_plan(used_kwh=4.8, replug_hours=1.0)
    assert float(spent[0]) == pytest.approx(0.0, abs=1e-9)
    assert (spent[1:4] <= 4.8 + 1e-6).all()
