"""From the solver's resolved inputs to a solved plan: `assemble_and_solve_plan`
(#1303, #1380, #1417, #1577, #1797) (#1837).

Every input reaches its own role: swapping two that share a shape changes
the plan, and swapping a forecast with its own band cannot even build. The
period-0 diagnostic, on at DEBUG, names what blocks the previous plan's
first period and leaves the published plan exactly as it was.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest
import solver_plan
import solver_publish as publish
import solver_writer as sw
from solver import elements
from solver_inputs import battery_soc

AEST = timezone(timedelta(hours=10))
N = 8
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=AEST)
# Risk aversion on, so the bands enter the objective and a band swap is real.
CFG = {
    "solver_risk_aversion": 0.4,
    "solver_import_price_risk_aversion": 0.5,
    "solver_export_price_risk_aversion": 0.5,
    "solver_charge_taper_start_percent": 100,
}


class Envelope:
    initial_soc_kwh = 20.0
    min_soc_kwh = 4.0
    max_soc_kwh = 38.0
    charge_discharge_efficiency = 0.95


class LowEnvelope(Envelope):
    initial_soc_kwh = 4.5  # half a kWh above the floor


def _inputs(envelope=Envelope, **overrides):
    """A solvable day in which every same-shaped input holds distinct values."""
    kwargs = {
        "now": NOW,
        "grid_times": [NOW + timedelta(minutes=30 * i) for i in range(N)],
        "period_hours_arr": [0.5] * N,
        "n_periods": N,
        "soc_envelope": envelope(),
        "capacity_kwh": 40.0,
        "max_charge_kw": 10.0,
        "max_discharge_kw": 25.0,
        "charge_cost": 0.005,
        "discharge_cost_arr": [0.01] * N,
        "salvage_value": 0.06,
        "spike_override_kw": None,
        "import_price": [0.10, 0.60, 0.12, 0.62, 0.14, 0.64, 0.16, 0.66],
        "export_price": [0.03, 0.40, 0.04, 0.42, 0.05, 0.44, 0.06, 0.46],
        "import_price_upper": [0.30, 0.90, 0.32, 0.92, 0.34, 0.94, 0.36, 0.96],
        "export_price_lower": [0.01, 0.10, 0.01, 0.12, 0.01, 0.14, 0.01, 0.16],
        "export_bonus_price": [0.00, 0.20, 0.00, 0.22, 0.00, 0.24, 0.00, 0.26],
        "import_limit_kw": 15.0,
        "export_limit_kw": 30.0,
        "p2p_recent_volume_kwh": 0.0,
        "solar_kw": [0.0, 2.0, 5.0, 8.0, 6.0, 3.0, 1.0, 0.0],
        "solar_lower_kw": [0.0, 1.0, 3.0, 5.0, 4.0, 2.0, 0.5, 0.0],
        "solar_upper_kw": [0.0, 3.0, 7.0, 11.0, 9.0, 5.0, 2.0, 0.0],
        "load_kw": [3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0, 6.5],
        "load_lower_kw": [2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5],
        "load_upper_kw": [4.5, 5.0, 5.5, 6.0, 6.5, 7.0, 7.5, 8.0],
        "previous_plan": None,
    }
    kwargs.update(overrides)
    return kwargs


def _assemble(**kwargs):
    return solver_plan.assemble_and_solve_plan(dict(CFG), **kwargs)


def _fingerprint(assembly):
    plan = assembly.plan
    arrays = (
        plan.battery_charge_kw,
        plan.battery_discharge_kw,
        plan.grid_import_kw,
        plan.grid_export_kw,
        plan.battery_soc_kwh,
    )
    return (
        tuple(np.round(np.asarray(a, dtype=float), 6).tobytes() for a in arrays),
        round(float(plan.total_cost), 8),
        plan.status,
    )


@pytest.fixture(scope="module")
def baseline():
    return _assemble(**_inputs())


def test_a_forecast_swapped_with_its_own_band_cannot_build(
    diagnostic_on, caplog, monkeypatch, cadence, tmp_path
):
    # test_a_forecast_swapped_with_its_own_band_cannot_build
    for a, b in [
        ("load_kw", "load_lower_kw"),
        ("load_kw", "load_upper_kw"),
        ("solar_kw", "solar_lower_kw"),
        ("solar_kw", "solar_upper_kw"),
    ]:
        kwargs = _inputs()
        kwargs[a], kwargs[b] = kwargs[b], kwargs[a]
        with pytest.raises(ValueError, match="confidence band"):
            _assemble(**kwargs)

    # test_the_overnight_need_settings_reach_the_home_battery (#2651): off
    # by default; a premium builds the curve from this solve's own forecasts.
    assert _assemble(**_inputs()).all_batteries[0].need_target_kwh is None
    assert battery_soc.published_overnight_need() == {}
    need = solver_plan.assemble_and_solve_plan(
        {
            **CFG,
            "solver_battery_need_premium": 0.4,
            "solver_battery_need_contingency_percent": 5.0,
        },
        **_inputs(),
    )
    home = need.all_batteries[0]
    assert home.name == "home" and home.need_premium == 0.4
    assert len(home.need_target_kwh) == N
    assert max(home.need_target_kwh) > Envelope.min_soc_kwh
    published = battery_soc.published_overnight_need()["overnight_need"]
    assert (published["premium"], published["contingency_kwh"]) == (0.4, 2.0)
    _assemble(**_inputs())
    assert battery_soc.published_overnight_need() == {}

    # test_a_p2p_block_above_the_export_limit_is_capped (a tester, 29 Nov 2026): a
    # block of 21 kW against a 20 kW export limit failed every solve with
    # "fixed_export_kw's non-NaN entries must be within [0, export_limit_kw]", so all
    # of Nimbus went unavailable. The block is capped at the limit instead.
    over = solver_plan.assemble_and_solve_plan(
        {
            **CFG,
            "solver_p2p_block_1_rate_kw": 31.0,  # export_limit_kw is 30
            "solver_p2p_block_1_start_hour": 12.0,
            "solver_p2p_block_1_end_hour": 16.0,
        },
        **_inputs(),
    )
    assert over.plan.status == "optimal"
    assert np.nanmax(over.grid.fixed_export_kw) == 30.0

    # test_midnight_credits_only_with_p2p_blocks (a tester, 29 Nov 2026): with no P2P
    # block, stored energy is valued at the horizon's end only. A credit at every
    # midnight paid for energy merely held through it, so the plan skipped 15.6 c
    # hours before midnight to sell at 12.4 c after it.
    # test_stored_energy_is_valued_when_the_next_block_opens (a tester, 4 Dec 2026):
    # with blocks it did the same (skipped 13.2 c at 21:00, sold at 12.2 c at 01:00).
    # What the checkpoint protects (22 Aug 2026) is energy for the next block, so it
    # sits where that block opens: selling at 21:00 or at 01:00 leaves the same for
    # it, and the plan takes the better price. No midnight checkpoint at all.
    late = NOW.replace(hour=22)
    crossing = _inputs(
        now=late, grid_times=[late + timedelta(minutes=30 * i) for i in range(N)]
    )
    plain = solver_plan.assemble_and_solve_plan(dict(CFG), **crossing)
    assert plain.all_batteries[0].terminal_value_period_indices == [N - 1]
    blocked = solver_plan.assemble_and_solve_plan(
        {
            **CFG,
            "solver_p2p_block_1_rate_kw": 5.0,
            "solver_p2p_block_1_start_hour": 17.0,
            "solver_p2p_block_1_end_hour": 24.0,
        },
        **crossing,
    )
    assert blocked.all_batteries[0].terminal_value_period_indices == [N - 1]
    afternoon = NOW.replace(hour=15)
    opening = solver_plan.assemble_and_solve_plan(
        {
            **CFG,
            "solver_p2p_block_1_rate_kw": 5.0,
            "solver_p2p_block_1_start_hour": 17.0,
            "solver_p2p_block_1_end_hour": 20.0,
            "solver_p2p_block_2_rate_kw": 3.0,
            "solver_p2p_block_2_start_hour": 20.0,
            "solver_p2p_block_2_end_hour": 24.0,
        },
        **_inputs(
            now=afternoon,
            grid_times=[afternoon + timedelta(minutes=30 * i) for i in range(N)],
        ),
    )
    # 15:00..18:30: the 17:00 opening falls after period 3 (16:30-17:00); 20:00 is the
    # same evening's second block, not a new opening
    assert opening.all_batteries[0].terminal_value_period_indices == [3, N - 1]
    # a spike before the block opens (a reviewer, 5 Dec 2026): from a full battery the plan
    # sells into it everything above what the 17:00 block needs, so the opening credit does
    # not hold back energy a clear spike pays for.
    # test_the_opening_credits_only_what_the_evening_needs (the reviewer's follow-up): a
    # spike only a few cents above the evening (20 c against 15 c) sold 8.7 kWh and kept
    # 4.6 kWh the block could never use, credited at the opening. The opening now credits
    # only the evening's need (the block, and the house to its end), so it sells the same
    # 13.3 kWh as a clear spike does, and the block is still delivered in full.
    spike_now = NOW.replace(month=12, day=5, hour=15)
    n = 16

    class Full(Envelope):
        initial_soc_kwh = 38.0

    flat = {"solar": [0.0] * n, "load": [0.5] * n}
    for spike in (0.30, 0.20):
        spike_exp = [0.10] * n
        spike_exp[1] = spike_exp[2] = spike  # 15:30-16:30
        spike_exp[10:] = [0.15] * (n - 10)  # 20:00 on
        spike_plan = solver_plan.assemble_and_solve_plan(
            {
                **CFG,
                "solver_risk_aversion": 0.0,
                "solver_import_price_risk_aversion": 0.0,
                "solver_export_price_risk_aversion": 0.0,
                "solver_p2p_block_1_rate_kw": 5.0,
                "solver_p2p_block_1_start_hour": 17.0,
                "solver_p2p_block_1_end_hour": 20.0,
            },
            **_inputs(
                envelope=Full,
                now=spike_now,
                grid_times=[spike_now + timedelta(minutes=30 * i) for i in range(n)],
                period_hours_arr=[0.5] * n,
                n_periods=n,
                discharge_cost_arr=[0.01] * n,
                import_price=[0.30] * n,
                export_price=spike_exp,
                import_price_upper=[0.35] * n,
                export_price_lower=[x * 0.9 for x in spike_exp],
                export_bonus_price=[0.0] * n,
                solar_kw=flat["solar"],
                solar_lower_kw=flat["solar"],
                solar_upper_kw=flat["solar"],
                load_kw=flat["load"],
                load_lower_kw=[0.4] * n,
                load_upper_kw=[0.6] * n,
            ),
        ).plan
        sold = float(np.sum(np.asarray(spike_plan.grid_export_kw)[1:3]) * 0.5)
        assert sold == pytest.approx(13.3, abs=0.2)
        # what is left at 16:30 is the block's 15 kWh, the house to 20:00 and the floor
        assert spike_plan.battery_soc_kwh[3] == pytest.approx(22.9, abs=0.2)
        # and the block itself is delivered in full (5 kW, 17:00-20:00)
        assert float(
            np.sum(np.asarray(spike_plan.grid_export_kw)[4:10]) * 0.5
        ) == pytest.approx(15.0, abs=0.1)

    # test_the_evening_need_counts_the_house_at_its_upper_band (review, 6 Dec 2026): a
    # block is a commitment, so the cap counts the house at the load forecast's upper
    # band where there is one, never below the central forecast. 17:00-20:00 at 5 kW
    # plus the house: 0.5 kW central gives 17.82 kWh at the opening, 0.6 kW upper 18.14.
    # A block that ends the next morning (22:00-02:00) runs over midnight: tested below.
    block_cfg = {
        "solver_p2p_block_1_rate_kw": 5.0,
        "solver_p2p_block_1_start_hour": 17.0,
        "solver_p2p_block_1_end_hour": 20.0,
    }
    block_times = [spike_now + timedelta(minutes=30 * i) for i in range(n)]
    block_cps = solver_plan.terminal_value_checkpoints(block_cfg, block_times)
    central = solver_plan.block_need_caps_kwh(
        block_cfg, block_times, block_cps, [0.5] * n, [0.5] * n, 0.926
    )
    upper = solver_plan.block_need_caps_kwh(
        block_cfg, block_times, block_cps, [0.5] * n, [0.5] * n, 0.926, [0.6] * n
    )
    assert central == {3: pytest.approx(17.82, abs=0.01)}
    assert upper == {3: pytest.approx(18.14, abs=0.01)}
    assert (
        solver_plan.block_need_caps_kwh(
            block_cfg, block_times, block_cps, [0.5] * n, [0.5] * n, 0.926, [0.3] * n
        )
        == central
    )  # never below the central forecast
    past_midnight = {
        **block_cfg,
        "solver_p2p_block_2_rate_kw": 4.0,
        "solver_p2p_block_2_start_hour": 22.0,
        "solver_p2p_block_2_end_hour": 2.0,
    }
    shared = solver_plan.solver_shared
    assert shared._configured_p2p_blocks(past_midnight) == [
        (5.0, 1020, 1200),
        (4.0, 1320, 1560),
    ]
    assert shared.p2p_block_active(past_midnight, 90)
    assert not shared.p2p_block_active(past_midnight, 120)
    assert shared.p2p_block_start_minutes(past_midnight) == {1020, 1320}
    assert shared.p2p_blocks_daily_energy_kwh(past_midnight) == 31.0
    # The evening's need counts it to its own end: 15 + 16 kWh and 9 h of house.
    long_times = [spike_now + timedelta(minutes=30 * i) for i in range(40)]
    need = solver_plan.block_need_caps_kwh(
        past_midnight, long_times, [3], [0.5] * 40, [0.5] * 40, 1.0
    )
    assert need == {3: pytest.approx(35.5)}
    # 20:00 to 17:00 is a slip, not a 21-hour block.
    slip = {**past_midnight, "solver_p2p_block_2_end_hour": 21.0}
    slip["solver_p2p_block_2_start_hour"] = 23.0
    assert len(shared._configured_p2p_blocks(slip)) == 1

    # test_a_block_off_the_half_hour_carries_its_own_energy (26 Dec 2026): far
    # ahead a half hour was in the block or out of it by its first minute.
    off_half = {
        "solver_p2p_block_1_rate_kw": 6.0,
        "solver_p2p_block_1_start_hour": 17.75,
        "solver_p2p_block_1_end_hour": 20 + 10 / 60,
        "solver_p2p_block_lead_time_minutes": 1,
    }
    midnight = datetime(2026, 9, 21, tzinfo=spike_now.tzinfo)
    halves = [midnight + timedelta(minutes=30 * i) for i in range(48)]
    rates = np.nan_to_num(shared.fetch_p2p_fixed_export_kw(off_half, halves))
    assert rates.sum() * 0.5 == pytest.approx(6.0 * (20 + 10 / 60 - 17.75))
    assert rates[35] == pytest.approx(3.0) and rates[34] == 0.0  # no lead time
    # Near now the periods are commands: in the block or out, lead time counted.
    fines = [midnight + timedelta(hours=17, minutes=40 + i) for i in range(8)]
    rates = np.nan_to_num(shared.fetch_p2p_fixed_export_kw(off_half, fines))
    assert list(rates) == [0, 0, 0, 0, 6, 6, 6, 6]

    # test_the_grid_keeps_real_time_when_the_clocks_change: 96 hours are 96 hours.
    sydney = ZoneInfo("Australia/Sydney")
    for day in ((2026, 10, 2), (2027, 4, 2)):
        times, hours = shared.build_tiered_grid(datetime(*day, 20, 2, tzinfo=sydney))
        utc = [t.astimezone(UTC) for t in times]
        steps = [(b - a).total_seconds() / 3600 for a, b in pairwise(utc)]
        assert steps == pytest.approx(hours[:-1])
        assert {t.minute % 30 for t in times[-100:]} == {0}

    # test_a_previous_first_period_the_reserve_forbids_is_named_and_changes_nothing: Half a kWh above the floor, cheap import now: the solve charges. The
    caplog.clear()
    with monkeypatch.context() as mp:
        kwargs = _inputs(LowEnvelope)
        free = _assemble(**kwargs)
        net0 = float(free.plan.battery_discharge_kw[0]) - float(
            free.plan.battery_charge_kw[0]
        )
        assert net0 < -0.05
        previous = _with_period0(free.plan, 5.0)
        records = []
        real = solver_plan.period0_crossing_delta

        def spy(*a, **kw):
            records.append(real(*a, **kw))
            return records[-1]

        mp.setattr(solver_plan, "period0_crossing_delta", spy)
        with caplog.at_level(logging.DEBUG, logger=diagnostic_on.name):
            on = _assemble(**dict(kwargs, previous_plan=previous))
        record = records[-1]
        assert (record["pinned_status"], record["delta_objective"]) == (
            "infeasible",
            None,
        )
        assert [b.split(":", 1)[0] for b in record["pinned_blockers"]] == [
            "discharge_reserve"
        ]
        assert record["pinned_participant"] == "home"
        assert "blocked_by(home)=discharge_reserve:" in caplog.text
        diagnostic_on.setLevel(logging.INFO)
        off = _assemble(**dict(kwargs, previous_plan=previous))
        assert _fingerprint(on) == _fingerprint(off)

    # test_a_car_that_was_charging_keeps_charging_through_the_stored_plan
    # (13 Dec 2026; a tester's charger switched about 12 times in 2 hours).
    # Two solves of the live path, through the real store. Selling pays 2 c
    # in the first half hour, so the home battery (10 kW) and the car (7 kW)
    # both charge. Then selling pays 0.15 c/kWh more in the first half hour
    # than after: the new plan stops both, the car for 0.5 c. The home
    # battery stops (its own rule: keeping its 10 kW charge costs more than
    # the margin). The car keeps charging.
    with monkeypatch.context() as mp:
        mp.setattr(sw, "PLAN_STATE_PATH", str(tmp_path / "keep_rule_state.json"))
        # the parts above leave the solver in its cooldown (no tie-break)
        mp.setattr(solver_plan.lp, "_lex_calibration_failed_until", 0.0)
        car = elements.BatteryConfig(
            name="car",
            capacity_kwh=60.0,
            initial_soc_kwh=45.0,
            min_soc_kwh=0.0,
            max_soc_kwh=54.0,
            max_charge_kw=7.0,
            max_discharge_kw=0.0,
            charge_efficiency=0.95,
            discharge_efficiency=0.95,
            charge_cost=0.005,
            discharge_cost=0.01,
            salvage_value=0.12,
        )
        mp.setattr(
            solver_plan.extra_batteries_inputs,
            "build_extra_batteries",
            lambda periods=None: [car],
        )
        tied_to = []
        real_build = solver_plan.network.build_plan

        def _spy(**kw):
            previous = kw["previous_plan"]
            if previous is not None:
                tied_to.append(
                    [(b.name, float(b.charge_kw[0])) for b in previous.batteries]
                )
            return real_build(**kw)

        mp.setattr(solver_plan.network, "build_plan", _spy)

        def _sunny(first_export):
            export = [first_export] + [0.08] * (N - 1)
            return _inputs(
                import_price=[0.30] * N,
                import_price_upper=[0.30] * N,
                export_price=export,
                export_price_lower=export,
                export_bonus_price=[0.0] * N,
                solar_kw=[20.0] * N,
                solar_lower_kw=[20.0] * N,
                solar_upper_kw=[20.0] * N,
                load_kw=[3.0] * N,
                load_lower_kw=[3.0] * N,
                load_upper_kw=[3.0] * N,
            )

        def _charge0(plan, name):
            b = next(b for b in plan.batteries if b.name == name)
            return float(b.charge_kw[0]) - float(b.discharge_kw[0])

        cfg = {"solver_charge_taper_start_percent": 100}
        first = solver_plan.assemble_and_solve_plan(dict(cfg), **_sunny(0.02)).plan
        assert _charge0(first, "home") == pytest.approx(10.0)
        assert _charge0(first, "car") == pytest.approx(7.0)
        publish.save_plan_state(first, [0.5] * N, NOW)
        stored = sw.load_previous_plan()
        assert [b.name for b in stored.batteries] == ["home", "car"]
        second = solver_plan.assemble_and_solve_plan(
            dict(cfg), **dict(_sunny(0.0815), previous_plan=stored)
        ).plan
        assert second.status == "optimal"
        # The home battery's rule read the home battery's own 10 kW (the sum,
        # 17 kW, is more than it can charge at: that read as "blocked").
        assert second.period0_hysteresis == "switched"
        assert second.period0_hysteresis_delta > 0.01
        assert _charge0(second, "home") == pytest.approx(0.0, abs=0.05)
        assert second.participant_hysteresis == {"car": "kept"}
        assert _charge0(second, "car") == pytest.approx(7.0)
        # Every solve was tied to the home battery's own previous plan only.
        assert tied_to and all(t == [("home", pytest.approx(10.0))] for t in tied_to)

        # House battery first, through the live path (household, 13 Dec
        # 2026), and the size of its weight: 8 kW of spare solar for four
        # hours, a home battery that takes 5 kW and a car that takes 7 kW.
        # Both fill either way, so who goes first is a tie: the home battery
        # does, at its full rate. At a quarter of the weight
        # (network.HOME_FIRST_EARLINESS_FACTOR 10) the smoothness term holds
        # it at 3.7 kW.
        def _spare():
            flat = dict.fromkeys(("export_price", "export_price_lower"), [0.04] * N)
            return _inputs(
                import_price=[0.30] * N,
                import_price_upper=[0.30] * N,
                export_bonus_price=[0.0] * N,
                solar_kw=[11.0] * N,
                solar_lower_kw=[11.0] * N,
                solar_upper_kw=[11.0] * N,
                load_kw=[3.0] * N,
                load_lower_kw=[3.0] * N,
                load_upper_kw=[3.0] * N,
                max_charge_kw=5.0,
                **flat,
            )

        car = dataclasses.replace(car, initial_soc_kwh=30.0)
        spare = solver_plan.assemble_and_solve_plan(dict(cfg), **_spare()).plan
        assert _charge0(spare, "home") == pytest.approx(5.0, abs=1e-3)
        assert _charge0(spare, "car") == pytest.approx(3.0, abs=1e-3)
        # A car that is away for this solve does not count: the plan is the
        # one a site with no car gets, whatever the weight.
        car = dataclasses.replace(car, available=False)
        away = solver_plan.assemble_and_solve_plan(dict(cfg), **_spare()).plan
        mp.setattr(solver_plan.network, "HOME_FIRST_EARLINESS_FACTOR", 0.0)
        away_unweighted = solver_plan.assemble_and_solve_plan(
            dict(cfg), **_spare()
        ).plan
        assert np.array_equal(away.battery_charge_kw, away_unweighted.battery_charge_kw)
        assert np.array_equal(away.grid_export_kw, away_unweighted.grid_export_kw)
        assert away.total_cost == away_unweighted.total_cost

    # test_the_first_solve_of_each_wall_clock_interval_ranges_and_the_rest_defer
    first = _at(ON)
    assert first.plan.grid_signals is not None and not first.flex_ranging_deferred
    later = _at(ON, NOW + timedelta(seconds=17))
    assert later.plan.grid_signals is None and later.flex_ranging_deferred
    assert not _at(ON, NOW + timedelta(minutes=5)).flex_ranging_deferred
    # UTC 5-minute slots, not five minutes since the last ranging.
    sw.reset_flex_ranging_cadence()
    edge = NOW.replace(minute=4, second=50)
    _at(ON, edge)
    assert not _at(ON, edge + timedelta(seconds=20)).flex_ranging_deferred

    # test_a_deferred_cycle_holds_the_last_real_signals
    with monkeypatch.context() as mp:
        posted = _posts(mp)
        publish.publish_flex_signals(SimpleNamespace(grid_signals=None), hold_last=True)
        assert posted == []  # nothing to hold yet
        publish.publish_flex_signals(_at(ON).plan, hold_last=False)
        (real,) = posted
        assert real[0] == "sensor.nimbus_flex_signals"
        publish.publish_flex_signals(SimpleNamespace(grid_signals=None), hold_last=True)
        assert posted[-1] == real  # the same payload, its own generated_at kept
        publish.publish_flex_signals(
            SimpleNamespace(grid_signals=None), hold_last=False
        )
        assert len(posted) == 2  # switched off: nothing posted

    # test_a_deferred_cycle_holds_the_last_telemetry_record
    with monkeypatch.context() as mp:
        publish.publish_flex_telemetry_record.__globals__[
            "_LAST_FLEX_TELEMETRY_NO_RECORD"
        ].clear()
        record = {"interval_start_utc": "2026-09-28T02:00:00Z"}
        kw = {
            "batteries": [],
            "import_price": 0.1,
            "export_price": 0.05,
            "import_limit_kw": 15.0,
            "export_limit_kw": 30.0,
            "period_hours": 0.5,
        }
        posted = _posts(mp)
        mp.setattr(
            sw,
            "build_flex_telemetry_record",
            lambda *a, **k: SimpleNamespace(
                record=record, reason="", clamped_fields=()
            ),
        )
        publish.publish_flex_telemetry_record({}, None, NOW, **kw)
        first = posted[-1]
        mp.setattr(
            sw,
            "build_flex_telemetry_record",
            lambda *a, **k: SimpleNamespace(
                record=None, reason="no ranging", clamped_fields=()
            ),
        )
        publish.publish_flex_telemetry_record({}, None, NOW, hold_last=True, **kw)
        assert posted[-1] == first
        publish.publish_flex_telemetry_record({}, None, NOW, hold_last=False, **kw)
        # #1634: not held -- the reason is published, never the stale record.
        assert posted[-1][1] == "no_record"
        assert posted[-1][2]["last_record_interval"] == record["interval_start_utc"]

    # test_a_lasting_clamp_warns_once_then_again_when_it_changes
    with monkeypatch.context() as mp:
        g = publish.publish_flex_telemetry_record.__globals__
        g.get("_LAST_FLEX_CLAMP_WARNED", {}).clear()
        _posts(mp)
        fields = {"now": ("shadow_solar_forecast_price",)}
        mp.setattr(
            sw,
            "build_flex_telemetry_record",
            lambda *a, **k: SimpleNamespace(
                record={"interval_start_utc": "x"},
                reason="",
                clamped_fields=fields["now"],
            ),
        )
        warned = []
        mp.setattr(
            publish.solver_shared._LOGGER, "warning", lambda *a, **k: warned.append(a)
        )
        mp.setattr(publish.solver_shared._LOGGER, "debug", lambda *a, **k: None)
        for minute in range(0, 30, 5):
            g["_LAST_FLEX_TELEMETRY_POST"].clear()
            publish.publish_flex_telemetry_record(
                {}, None, NOW + timedelta(minutes=minute), **kw
            )
        assert len(warned) == 1
        # #2180: the clamp warning names the raw shadow-price inputs.
        assert "raw inputs" in warned[0][0]
        fields["now"] = ("shadow_solar_forecast_price", "price_export_seen")
        g["_LAST_FLEX_TELEMETRY_POST"].clear()
        publish.publish_flex_telemetry_record({}, None, NOW, **kw)
        assert len(warned) == 2
        fields["now"] = ()
        g["_LAST_FLEX_TELEMETRY_POST"].clear()
        publish.publish_flex_telemetry_record({}, None, NOW, **kw)
        fields["now"] = ("shadow_solar_forecast_price",)
        g["_LAST_FLEX_TELEMETRY_POST"].clear()
        publish.publish_flex_telemetry_record({}, None, NOW, **kw)
        assert len(warned) == 3


# --- the period-0 diagnostic (#1417, #1577) ---------------------------------------------------


@pytest.fixture
def diagnostic_on():
    logger = solver_plan.PERIOD0_PIN_LOGGER
    prior = logger.level
    logger.setLevel(logging.DEBUG)
    yield logger
    logger.setLevel(prior)


def _with_period0(plan, net_kw):
    charge = np.array(plan.battery_charge_kw, dtype=float)
    discharge = np.array(plan.battery_discharge_kw, dtype=float)
    charge[0], discharge[0] = max(-net_kw, 0.0), max(net_kw, 0.0)
    return dataclasses.replace(
        plan, battery_charge_kw=charge, battery_discharge_kw=discharge
    )


# --- flex ranging once per 5-minute interval (#489) ------------------------------------------

ON = {**CFG, "solver_flex_signals_enabled": True}
OFF = {**CFG, "solver_flex_signals_enabled": False}


def _at(cfg, now=NOW):
    return solver_plan.assemble_and_solve_plan(dict(cfg), **_inputs(now=now))


@pytest.fixture
def cadence():
    sw.reset_flex_ranging_cadence()
    yield
    sw.reset_flex_ranging_cadence()


def _posts(monkeypatch):
    posted = []
    monkeypatch.setattr(sw, "ha_post_state", lambda *a, **kw: posted.append(a))
    return posted
