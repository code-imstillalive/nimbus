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
import itertools
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
import solver_plan
import solver_publish as publish
from solver import lp, pin_blockers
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


# --- the published mode's minimum time (nimbus-issues 19) -------------------
#
# The pinned keep rule (#1654 option A) is gone, with its exceptions: no
# re-solve keeps a previous kW. Period 0's published mode changes only after
# it has held, at most PERIOD0_SWITCHES_PER_HOUR times an hour, and a forced
# mode is never held past the plan.

SC, HOLD, EXPORT, IMPORT = "self_consume", "hold", "export", "import"


def _hold(planned, previous, *, held=0.0, changes=(), now=10_000.0, **over):
    """One call of the rule: `previous` published `held` seconds ago and
    refreshed a minute ago."""
    kwargs = {
        "previous_mode": previous,
        "previous_since": None if previous is None else now - held,
        "previous_at": None if previous is None else now - 60.0,
        "changes": changes,
        "now_s": now,
        "min_minutes": 5.0,
        "change_kw": 0.5,
        "large_kw": 4.0,
        **over,
    }
    return solver_plan.solver_shared.period0_mode_hold(planned, **kwargs)


def test_the_published_mode_holds_a_minimum_time(monkeypatch, tmp_path):
    shared = solver_plan.solver_shared
    now = 10_000.0
    # Nothing published yet, or not recently enough to know what the inverter
    # is doing (a restart, an outage): the plan's mode, and no change counted.
    assert _hold(HOLD, None) == (HOLD, "no_previous", now, ())
    stale = _hold(HOLD, SC, previous_at=now - shared.PERIOD0_MODE_MAX_AGE_S - 1.0)
    assert stale[:2] == (HOLD, "no_previous")
    # The same mode is no change, and keeps its start.
    assert _hold(SC, SC, held=120.0) == (SC, "same_mode", now - 120.0, ())
    # A passive mode holds until it has been published for the minimum time...
    assert _hold(HOLD, SC, held=299.0) == (SC, "held_min_time", now - 299.0, ())
    assert _hold(SC, HOLD, held=60.0)[:2] == (HOLD, "held_min_time")
    assert _hold(IMPORT, SC, held=60.0)[:2] == (SC, "held_min_time")
    # ...then it changes, and the change is counted.
    assert _hold(HOLD, SC, held=300.0) == (HOLD, "switched", now, (now,))
    # A large change is not delayed (a sale or a charge worth real energy).
    assert _hold(EXPORT, SC, held=60.0, change_kw=4.0)[:2] == (EXPORT, "large_change")
    assert _hold(SC, HOLD, held=60.0, change_kw=6.5)[:2] == (SC, "large_change")
    # A forced mode the plan no longer asks for is left at once, however
    # short it has run and whatever the hour's count: nothing keeps a forced
    # discharge or charge the plan does not want (the 6 Dec 2026 morning).
    full_hour = tuple(now - 60.0 * k for k in range(1, 7))
    for forced in (EXPORT, IMPORT):
        for passive in (SC, HOLD):
            assert _hold(passive, forced, held=30.0)[:2] == (passive, "left_forced")
            assert _hold(passive, forced, held=30.0, changes=full_hour)[:2] == (
                passive,
                "left_forced",
            )
    # Straight from one forced mode to the other: allowed once the first has
    # held, or when large; otherwise it goes to self-consume.
    assert _hold(IMPORT, EXPORT, held=30.0)[:2] == (SC, "reversal_to_self_consume")
    assert _hold(IMPORT, EXPORT, held=300.0)[:2] == (IMPORT, "switched")
    assert _hold(IMPORT, EXPORT, held=30.0, change_kw=5.0)[:2] == (
        IMPORT,
        "large_change",
    )
    # The hourly cap: with six changes in the last hour a passive mode stays,
    # even for a large change and however long it has held.
    assert _hold(HOLD, SC, held=900.0, changes=full_hour)[:2] == (SC, "held_switch_cap")
    assert _hold(EXPORT, SC, held=900.0, change_kw=40.0, changes=full_hour)[:2] == (
        SC,
        "held_switch_cap",
    )
    # Entering a forced mode keeps one change back for leaving it.
    five = full_hour[:5]
    assert _hold(EXPORT, SC, held=900.0, changes=five)[:2] == (SC, "held_switch_cap")
    assert _hold(HOLD, SC, held=900.0, changes=five)[:2] == (HOLD, "switched")
    assert _hold(IMPORT, EXPORT, held=900.0, changes=five)[:2] == (
        SC,
        "reversal_to_self_consume",
    )
    # Changes older than an hour are forgotten.
    old = tuple(now - 3600.0 - 60.0 * k for k in range(6))
    assert _hold(HOLD, SC, held=900.0, changes=old) == (HOLD, "switched", now, (now,))
    # A P2P commitment or a price spike is never delayed, cap or not.
    for reason in ("commitment", "spike"):
        assert _hold(EXPORT, SC, held=10.0, changes=full_hour, exempt=reason)[:2] == (
            EXPORT,
            reason,
        )
    # 0 minutes = off: every change goes through.
    assert _hold(HOLD, SC, held=1.0, changes=full_hour, min_minutes=0.0)[:2] == (
        HOLD,
        "off",
    )
    # How far the battery moves by changing: from self-consume, the grid flow
    # the plan wants; from any other mode, the battery power it wants.
    assert shared.period0_change_kw(SC, 3.0, -7.0) == 7.0
    assert shared.period0_change_kw(HOLD, -3.0, 7.0) == 3.0
    assert shared.period0_change_kw(None, 2.0, 0.0) == 2.0

    # At publication (publish.hold_period0_mode): the first row's mode is the
    # one to send, the plan sensor says what was held and what the plan meant,
    # and the state goes into the saved plan so a restart keeps the minimum
    # time and the hour's count.
    sw = publish._solver_writer()
    state = tmp_path / "plan.json"
    monkeypatch.setattr(sw, "PLAN_STATE_PATH", str(state))
    monkeypatch.setattr(shared, "PERIOD0_SWITCHES", [])
    state.write_text('{"status": "optimal"}', encoding="utf-8")

    def saved():
        return json.loads(state.read_text(encoding="utf-8"))

    def row(mode, battery=0.0, imp=0.0, exp=0.0):
        return {
            "dispatch_mode": mode,
            "battery_kw": battery,
            "grid_import_kw": imp,
            "grid_export_kw": exp,
        }

    def published(mode, previous, at, **row_kw):
        r = row(mode, **row_kw)
        attrs = publish.hold_period0_mode(
            r, previous, now_s=at, min_minutes=5.0, large_kw=4.0, exempt=None
        )
        return (
            r["dispatch_mode"],
            attrs,
            SimpleNamespace(
                **{
                    k: (tuple(v) if isinstance(v, list) else v)
                    for k, v in saved().items()
                    if k.startswith("period0_mode")
                }
            ),
        )

    t0 = 1_800_000_000.0
    mode, attrs, prev = published(SC, None, t0)
    assert (mode, attrs["period0_mode_hold"]) == (SC, "no_previous")
    assert prev.period0_mode == SC and prev.period0_mode_since == t0
    # Two minutes on the plan wants a Hold (the house on the grid, 1.5 kW):
    # self-consume is still published, and the row's own kW are untouched.
    mode, attrs, prev = published(HOLD, prev, t0 + 120.0, imp=1.5)
    assert (mode, attrs["period0_mode_hold"]) == (SC, "held_min_time")
    assert attrs["period0_planned_mode"] == HOLD
    assert prev.period0_mode_since == t0 and prev.period0_mode_at == t0 + 120.0
    assert shared.PERIOD0_SWITCHES == []
    # After five minutes it changes; the change is in the saved state and on
    # the Hold check's own clock.
    mode, attrs, prev = published(HOLD, prev, t0 + 300.0, imp=1.5)
    assert (mode, attrs["period0_mode_hold"]) == (HOLD, "switched")
    assert prev.period0_mode_changes == (t0 + 300.0,)
    assert len(shared.PERIOD0_SWITCHES) == 1
    assert attrs["period0_mode_since"].startswith("20")
    # The saved plan carries it back in (a restart reads the same file).
    state.write_text(
        json.dumps(
            {
                **saved(),
                "period_hours": [0.5, 0.5],
                "period_start": "2027-01-15T08:00:00+00:00",
                "battery_charge_kw": [0.0, 0.0],
                "battery_discharge_kw": [0.0, 0.0],
                "grid_import_kw": [1.5, 1.5],
                "grid_export_kw": [0.0, 0.0],
            }
        ),
        encoding="utf-8",
    )
    restored = sw.load_previous_plan()
    assert restored.period0_mode == HOLD
    assert restored.period0_mode_since == t0 + 300.0
    assert restored.period0_mode_changes == (t0 + 300.0,)
    # A row with no mode (a plan from before modes) holds nothing; a state
    # file that cannot be written never stops the plan being published.
    assert publish.hold_period0_mode(
        {}, prev, now_s=t0, min_minutes=5.0, large_kw=4.0, exempt=None
    ) == {
        "period0_mode_hold": "off",
        "period0_planned_mode": None,
        "period0_mode_since": None,
    }
    monkeypatch.setattr(sw, "PLAN_STATE_PATH", str(tmp_path / "missing" / "plan.json"))
    assert published(SC, None, t0)[0] == SC


def _ramp_minute(home, hours, start, minute, live, sell, soc, previous, state):
    """One solve of the replayed morning, the way an install solves (the
    calibrated objective), and the rule applied to its period 0: the mode
    published, why, the new state, the plan, and whether the last plan's next
    minute discharged while this period 0 charges."""
    shared = solver_plan.solver_shared
    n = len(hours)
    solar = np.full(n, 0.35)  # the forecast for the minutes ahead
    solar[0] = live  # period 0 takes the live reading
    battery = dataclasses.replace(home, initial_soc_kwh=soc)
    plan = build_plan(
        periods=PeriodGrid(hours, start=start + timedelta(minutes=minute)),
        grid=GridConfig(
            import_price=np.full(n, 0.30),
            export_price=sell,
            import_limit_kw=20.0,
            export_limit_kw=20.0,
        ),
        batteries=[battery],
        solar=SolarConfig(forecast_kw=solar),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, 3.6))],
        previous_plan=previous,
        solve_options=lp.CalibratedOptions(),
    )
    assert plan.status == "optimal"
    net = solver_plan._period0_net_kw(plan)
    grid_net = float(plan.grid_import_kw[0]) - float(plan.grid_export_kw[0])
    now_s = 1_800_000_000.0 + 60.0 * minute
    mode, verdict, since, changes = shared.period0_mode_hold(
        solver_plan._plan_mode(plan, 0, battery),
        previous_mode=state[0],
        previous_since=state[1],
        previous_at=state[2],
        changes=state[3],
        now_s=now_s,
        min_minutes=5.0,
        change_kw=shared.period0_change_kw(state[0], net, grid_net),
        large_kw=shared.PERIOD0_LARGE_CHANGE_SHARE * float(home.max_discharge_kw),
    )
    flipped = (
        previous is not None
        and solver_plan._period0_net_kw(previous, 1) > 0.05
        and net < -0.05
    )
    return mode, verdict, (mode, since, now_s, changes), plan, flipped


def test_a_morning_ramp_and_a_chattering_plan_replayed(monkeypatch):
    shared = solver_plan.solver_shared

    # test_6_dec_morning_no_forced_discharge_while_solar_is_above_the_house
    # The reference morning's shape, on synthetic numbers through the real
    # solver, a solve a minute for 40 minutes: the live sun ramps from 3.3 to
    # 8.9 kW over a 3.6 kW house while the forecast for the minutes ahead sits
    # at 0.35 kW, so each plan's next minute covers the house from a battery
    # near empty, and each new period 0 (on the live reading) charges from the
    # surplus. On kW that was a change of direction every solve, and the
    # pinned keep rule kept the discharge. Nothing keeps it now: every period
    # 0 is self-consumption, no forced command is ever published while the
    # sun is above the house, and the mode never changes.
    hours = np.array([1 / 60] * 15 + [0.25] * 23)
    n = len(hours)
    home = BatteryConfig(
        name="home",
        capacity_kwh=20.0,
        initial_soc_kwh=1.0,
        min_soc_kwh=0.4,
        max_soc_kwh=20.0,
        max_charge_kw=10.0,
        max_discharge_kw=10.0,
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        charge_cost=0.005,
        discharge_cost=0.005,
        salvage_value=0.10,
    )
    start = datetime(2026, 12, 5, 21, 20, tzinfo=UTC)  # 07:20 local
    # The second run opens with a one-minute price worth selling into (10 kW
    # sold before the sun is up), so the mode published before the ramp is a
    # forced export: it is left the minute the plan stops asking for it.
    for sale_first in (False, True):
        previous, soc = None, 6.0 if sale_first else 1.0
        state = (None, None, None, ())
        sent, verdicts, flips = [], [], 0
        for minute in range(40):
            live = 3.3 + (8.9 - 3.3) * minute / 39
            sell = np.zeros(n)
            if sale_first and minute == 0:
                live, sell[0] = 0.35, 1.0
            sent_mode, verdict, state, previous, flipped = _ramp_minute(
                home, hours, start, minute, live, sell, soc, previous, state
            )
            sent.append(sent_mode)
            verdicts.append(verdict)
            flips += flipped
            # at the inverter: the sale at its planned 10 kW, then
            # self-consumption (the surplus goes into the battery)
            if sent_mode == EXPORT:
                soc -= 10.0 / 0.95 / 60
            else:
                soc = min(20.0, soc + (live - 3.6) * 0.95 / 60)
        # The trigger is there: most minutes, the last plan's next minute
        # discharged and the new period 0 charges.
        assert flips >= 30, flips
        if sale_first:
            assert sent[0] == EXPORT and verdicts[1] == "left_forced", verdicts[:3]
            assert set(sent[1:]) == {SC}, sent
            assert len(state[3]) == 1  # the one change, out of the sale
        else:
            assert set(sent) == {SC}, sent
            assert set(verdicts) == {"no_previous", "same_mode"}, verdicts
            assert state[3] == ()  # not one change of mode in the 40 minutes
    # test_18_oct_chatter_the_published_mode_holds (#1654, 18 Oct 05:25-06:56:
    # 26 mode commands in 91 minutes). A plan that flips between a Hold and
    # self-consumption every solve, as it did at the reserve floor, for 91
    # minutes: each published mode stands at least five minutes and no hour
    # has more than six changes. A second run flips among all four modes at
    # random (small changes, nothing exempt), with the same two properties and
    # one more: a forced mode is published only in a minute the plan asks for
    # exactly that mode.
    rng = np.random.RandomState(1654)

    def replay(planned_by_minute):
        state = (None, None, None, ())
        out, changed_at = [], []
        for minute, planned in enumerate(planned_by_minute):
            now_s = 1_800_000_000.0 + 60.0 * minute
            mode, _verdict, since, changes = shared.period0_mode_hold(
                planned,
                previous_mode=state[0],
                previous_since=state[1],
                previous_at=state[2],
                changes=state[3],
                now_s=now_s,
                min_minutes=5.0,
                change_kw=0.5,
                large_kw=4.0,
            )
            if state[0] is not None and mode != state[0]:
                changed_at.append(minute)
            state = (mode, since, now_s, changes)
            out.append(mode)
        return out, changed_at

    flips = [HOLD if m % 2 == 0 else SC for m in range(91)]
    out, changed_at = replay(flips)
    assert changed_at, "the mode never changed at all"
    assert len(changed_at) <= 91 // 5
    assert all(b - a >= 5 for a, b in itertools.pairwise(changed_at))
    for m in changed_at:
        assert len([x for x in changed_at if m <= x < m + 60]) <= (
            shared.PERIOD0_SWITCHES_PER_HOUR
        ), changed_at
    for _ in range(20):
        wanted = [(SC, HOLD, EXPORT, IMPORT)[k] for k in rng.randint(0, 4, 240)]
        out, changed_at = replay(wanted)
        for m in changed_at:
            assert len([x for x in changed_at if m <= x < m + 60]) <= (
                shared.PERIOD0_SWITCHES_PER_HOUR
            ), changed_at
        for minute, (mode, planned) in enumerate(zip(out, wanted, strict=True)):
            if mode in (EXPORT, IMPORT):
                assert mode == planned, (minute, mode, planned)


def test_period0_modes_instruments_and_spike_helpers(
    charging, discharging, pin_logger_on, monkeypatch
):
    # test_a_plan_is_read_as_modes_not_kw
    # Mark Purcell, 6 Dec 2026: "A self-consumption plan followed by another
    # self-consumption plan is no switch at all, whichever way solar moves."
    # That morning (07:27-07:41): house 3.63 kW, live solar 3.79 kW, the
    # previous plan (made on a 0.35 kW solar forecast) discharging 2.285 kW
    # to cover the house. On kW the two plans differed in direction; as
    # modes they are the same one.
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
    # A battery that really sells to the grid is another mode.
    selling = dataclasses.replace(
        covering_the_house,
        battery_discharge_kw=4.0 * first,
        grid_export_kw=2.0 * first,
    )
    assert solver_plan._plan_mode(selling) == "export"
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

    # test_2_dec_0807_a_hold_is_judged_over_how_long_it_lasts (#1654 step 2,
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
