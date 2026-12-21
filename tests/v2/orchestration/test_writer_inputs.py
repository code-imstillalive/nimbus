"""solver_writer's input readers, each against the golden master's fake Home
Assistant REST API (#1837).

Price forecasts (resampling, real-coverage masks, unit scaling, the
secondary-source blend and the wholesale tail), P2P matched-rate sources,
the live grid meter, envelope limits, power history, calendar trips and
power-history coverage. Every read goes through the module's own REST code;
only the far end is fake. Covers what lived in #216, #220, #239, #631, #1537,
#1550, #1570, #1643, #1694 and the P2P and envelope-limit files.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import logging
from datetime import UTC, datetime, timedelta, timezone

import numpy as np
import pytest
import solver_plan
import solver_publish
import solver_shared
import solver_writer as sw
from golden.fake_ha import FakeHA, HistoryPoint
from native_transport import use_native_fake
from solver import lp, network
from solver.elements import (
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver_inputs import p2p, price_blend, prices
from solver_inputs import prices as price_inputs
from solver_reports import quality as quality_reports

T0 = datetime(2026, 9, 20, 6, 0, tzinfo=UTC)  # 16:00 Brisbane


def _grid(n, minutes=30, start=T0):
    return [start + timedelta(minutes=minutes * i) for i in range(n)]


def _iso(t):
    return t.isoformat()


@pytest.fixture
def ha(monkeypatch):
    """A fake HA the module reaches in native mode, in process."""
    fake = FakeHA(states={})
    hass = use_native_fake(monkeypatch, sw, fake)
    yield fake
    hass.close()


# --- instantaneous readings on the plan grid -------------------------------


def test_instant_readings_edge_shapes(ha, monkeypatch):
    # test_instant_readings_edge_shapes
    assert sw.resample_instants([], "w", _grid(3)) == [0.0, 0.0, 0.0]
    one = [{"time": _iso(T0), "w": 7.0}]
    assert sw.resample_instants(one, "w", [T0]) == [7.0]

    # test_instant_readings_take_each_periods_midpoint_and_hold_at_the_ends
    # Restored (#1837 follow-up): cut 1 removed these on coverage alone; a
    # mutation of the code they check survives main's suite without them.
    grid = _grid(4)
    readings = [
        {"time": _iso(T0 + timedelta(minutes=30)), "watts": 1000.0},
        {"time": _iso(T0 + timedelta(minutes=90)), "watts": 3000.0},
        {"time": _iso(T0 + timedelta(minutes=95)), "watts": None},
    ]
    # Midpoints 06:15 (before the first: held), 06:45 (a quarter of the way),
    # 07:15 (three quarters), 07:45 (after the last: held; the last period is
    # as long as the one before it).
    assert sw.resample_instants(readings, "watts", grid) == [
        1000.0,
        1500.0,
        2500.0,
        3000.0,
    ]

    # test_instant_readings_on_the_half_hour_are_the_reading_at_each_start
    grid = _grid(3, start=T0)
    readings = [
        {"time": _iso(T0 + timedelta(minutes=15 + 30 * i)), "w": float(i)}
        for i in range(3)
    ]
    assert sw.resample_instants(readings, "w", grid) == [0.0, 1.0, 2.0]

    # test_no_usable_forecast_is_none_not_zero
    for state in [
        None,
        {"state": "1", "attributes": {}},
        {"state": "1", "attributes": {"forecast": [{"x": 1}]}},
    ]:
        if state is not None:
            ha.states["sensor.p"] = state
        assert (
            price_blend._resample_generic_price_forecast_raw("sensor.p", _grid(2))
            is None
        )
        assert (
            price_blend.resample_generic_price_forecast_with_coverage(
                "sensor.p", _grid(2)
            )
            is None
        )

    # test_a_generic_forecast_is_scaled_by_its_own_unit
    for unit, scale in [("$/kWh", 1.0), ("c/kWh", 0.01), ("$/MWh", 0.001)]:
        ha.states["sensor.p"] = _price([20.0, 40.0], unit=unit)
        values, real = price_blend.resample_generic_price_forecast_with_coverage(
            "sensor.p", _grid(2)
        )
        assert values == pytest.approx([20.0 * scale, 40.0 * scale])
        assert real == [True, True]

    # test_in_active_a_generic_price_is_read_through_the_device_contract
    # DC-006 slice 4 (#1574): the import's `import_price_forecast`, handed
    # over in `active`. Against today's reader (0.30, 0.30, 0.25, 0.40, 0.40;
    # real F T T F F) only #2119's pinned differences move: a straddling
    # period is the time-weighted mean, and the last point's own interval is
    # real. Before the first point and past the last, the nearest is held,
    # not real. Not handed one, or one without a unit, reads as today.
    ha.states["sensor.p"] = _price([0.30, 0.25, 0.40])
    binding = {
        "source": {
            "kind": "entity_attribute",
            "entity_id": "sensor.p",
            "attribute_path": "forecast",
            "adapter": {"name": "generic_price_forecast", "version": 1},
        },
        "normalization": {"quality": "forecast", "native_unit": "$/kWh"},
    }
    handed = {"site": {"currency": "AUD"}, "binding": binding}
    cfg = {"device_contract_price_forecasts": {"import_price_forecast": handed}}
    grid = [T0 + timedelta(minutes=m) for m in (-15, 15, 45, 75, 105)]
    values, real = prices._contract_price_forecast(
        cfg, "import_price_forecast", grid, T0
    )
    assert values == pytest.approx([0.30, 0.275, 0.325, 0.40, 0.40])
    assert real == [False, True, True, True, False]
    today = price_blend.resample_generic_price_forecast_with_coverage("sensor.p", grid)
    assert today == ([0.30, 0.30, 0.25, 0.40, 0.40], [False, True, True, False, False])
    assert (
        prices._contract_price_forecast({}, "import_price_forecast", grid, T0) is None
    )
    unitless = {**binding, "normalization": {"quality": "forecast"}}
    cfg["device_contract_price_forecasts"]["import_price_forecast"] = {
        **handed,
        "binding": unitless,
    }
    assert (
        prices._contract_price_forecast(cfg, "import_price_forecast", grid, T0) is None
    )

    # test_with_no_secondary_source_the_primary_passes_through_untouched
    primary = [0.1, 0.2]
    out, spread, labels = price_blend.blend_price_with_secondary_sources(
        primary, {}, ("k2", "k3"), _grid(2)
    )
    assert out is primary and spread is None and labels == ["primary", "primary"]
    # Configured but missing reads the same.
    out, spread, labels = price_blend.blend_price_with_secondary_sources(
        primary, CFG, ("k2", "k3"), _grid(2)
    )
    assert out is primary and spread is None

    # test_the_real_primary_wins_and_secondaries_only_fill_where_it_has_nothing
    grid = _grid(4)
    # second: real for periods 1-2; third: real for period 2 only.
    ha.states["sensor.second"] = _price([0.5, 0.7], start=grid[1])
    ha.states["sensor.third"] = _price([0.9], start=grid[2])
    out, spread, labels = price_blend.blend_price_with_secondary_sources(
        [0.1, 0.2, 0.3, 0.4], CFG, ("k2", "k3"), grid, [True, False, False, False]
    )
    assert labels == ["primary", "secondary", "secondary", "fallback"]
    assert out[0] == 0.1  # never averaged with a live secondary
    assert out[1] == pytest.approx(0.5)  # the one real secondary, unchanged
    assert out[2] == pytest.approx((0.7 + 0.9) / 2)  # the real secondaries' mean
    assert out[3] == pytest.approx((0.4 + 0.7 + 0.9) / 3)  # nobody real: everyone
    assert spread is not None and len(spread) == 4

    # test_a_retail_forecast_is_extended_by_wholesale_plus_its_own_learned_offset
    with monkeypatch.context() as mp:
        grid = _grid(4)
        aemo = [
            (grid[0] - timedelta(minutes=5), 0.05),
            (grid[2], 0.30),
            (grid[3] + timedelta(hours=1), 9.0),
        ]
        mp.setattr(price_blend, "fetch_aemo_forecast", lambda eid: aemo)
        mp.setattr(price_blend, "price_unit_scale_of_history", lambda eid: 0.01)
        seen = {}

        def history(eid):
            return [(grid[0], 100.0)]

        def offset(hist, regional_spot_sensor):
            seen["hist"], seen["spot"] = hist, regional_spot_sensor
            b = sw._local(grid[2])
            return {b.hour * 12 + b.minute // 5: 0.10, 0: 0.02}

        mp.setattr(price_blend, "fetch_price_history", history)
        mp.setattr(price_blend, "compute_5min_offset", offset)
        imp, exp = price_blend.extend_generic_price_tails(
            _tail_cfg(),
            grid,
            ([1.0, 1.0, 1.0, 1.0], [True, True, False, False], True),
            ([2.0, 2.0, 2.0, 2.0], [True, True, True, True], True),
        )
        # Periods 2 and 3 lie past the import forecast's last real point.
        assert imp[:2] == [1.0, 1.0]
        assert imp[2] == pytest.approx(0.30 + 0.10)  # its own time-of-day offset
        assert imp[3] == pytest.approx(0.30 + 0.06)  # no bucket: the mean offset
        assert exp == [2.0, 2.0, 2.0, 2.0]  # fully real: nothing to extend
        assert seen["hist"] == [(grid[0], 1.0)] and seen["spot"] == "sensor.spot_now"

    # test_a_grid_charge_start_on_a_provisional_price (household, 20 Dec 2026)
    # The retailer's forecast shown as the current price for an interval's
    # first seconds (LocalVolts `Fcst`, then the firm `Exp`).
    wall = datetime(2026, 12, 20, 0, 50, 10, tzinfo=UTC)
    block = wall.replace(second=0)

    def lv(quality, end=None):
        end = end or wall.replace(minute=55, second=0)
        return {
            "state": "0.05",
            "attributes": {
                "detailedForecast": [
                    {
                        "intervalEnd": end.isoformat().replace("+00:00", "Z"),
                        "intervalDuration": "5",
                        "quality": quality,
                    }
                ]
            },
        }

    firm = price_blend.current_price_firmness
    assert firm(lv("Exp"), wall) is True
    assert firm(lv("Fcst"), wall) is False
    assert firm(lv("Exp", end=block), wall) is False  # last interval's row
    assert firm({"state": "0.05", "attributes": {}}, wall) is None
    # Amber Express (purcell-lab nimbus-issues#37, Mark's recorder 21 Dec): a
    # boolean `estimate` on the state beside `start_time` / `end_time`.
    aest = timezone(timedelta(hours=10))

    def amber(estimate, start, end):
        at = {"start_time": start.isoformat(), "end_time": end.isoformat()}
        return {"state": "0.0782", "attributes": {"estimate": estimate, **at}}

    t1130 = datetime(2026, 12, 21, 11, 30, tzinfo=aest)
    t1135 = t1130 + timedelta(minutes=5)
    t1140 = t1135 + timedelta(minutes=5)
    assert firm(amber(True, t1130, t1135), t1130 + timedelta(seconds=5)) is False
    assert firm(amber(False, t1130, t1135), t1130 + timedelta(seconds=16)) is True
    # Moved to the next interval one second early, still an estimate.
    assert firm(amber(True, t1135, t1140), t1135 - timedelta(seconds=1)) is False
    # Firm, but the interval is over and no update came yet: stale.
    assert firm(amber(False, t1130, t1135), t1135 + timedelta(seconds=10)) is False
    # No `estimate`: the LocalVolts rows decide, as before.
    assert firm(lv("Fcst"), wall) is False
    with monkeypatch.context() as mp:
        mp.setitem(sw._LAST_FIRM_IMPORT, "value", None)
        cfg = {}

        def run(v, state, at=wall):
            return sw._charge_start_firm_price(cfg, state, v, block, False, wall=at)

        assert run(0.10, lv("Exp")) == 0.10  # firm: kept as the last firm price
        # The guard (default on): judged on the dearer last firm price, no wait.
        assert run(0.05, lv("Fcst")) == 0.10
        assert cfg["_charge_start_wait_firm"] is False
        assert run(0.12, lv("Fcst")) == 0.12  # a dearer forecast stands
        assert run(-0.02, lv("Fcst")) == -0.02  # below 0: never held back
        # The wait (off by default): no grid charge starts on it...
        cfg["solver_charge_start_wait_firm_enabled"] = True
        assert run(0.05, lv("Fcst")) == 0.10 and cfg["_charge_start_wait_firm"]
        # ...unless the price is below 0.
        assert run(-0.02, lv("Fcst")) == -0.02
        assert cfg["_charge_start_wait_firm"] is False
        # Guard off: the price stands; with no quality, the wait counts the
        # first 40 s of the interval.
        cfg["solver_charge_start_firm_guard_enabled"] = False
        assert run(0.05, lv("Fcst")) == 0.05 and cfg["_charge_start_wait_firm"]
        bare = {"state": "0.05", "attributes": {}}
        assert run(0.05, bare) == 0.05 and cfg["_charge_start_wait_firm"]
        assert run(0.05, bare, wall + timedelta(seconds=45)) == 0.05
        assert cfg["_charge_start_wait_firm"] is False
        # Both off, or on the AEMO fallback: nothing changes.
        cfg["solver_charge_start_wait_firm_enabled"] = False
        assert run(0.05, lv("Fcst")) == 0.05 and not cfg["_charge_start_wait_firm"]
        aemo = sw._charge_start_firm_price({}, lv("Fcst"), 0.05, block, True, wall=wall)
        assert aemo == 0.05
        # Amber with the wait on: wait while `estimate` is true, start once
        # it turns false (15-26 s in), not after a fixed 40 s.
        mp.setitem(sw._LAST_FIRM_IMPORT, "value", None)
        cfg = {"solver_charge_start_wait_firm_enabled": True}
        at5, at16 = t1130 + timedelta(seconds=5), t1130 + timedelta(seconds=16)
        state = amber(True, t1130, t1135)
        assert sw._charge_start_firm_price(cfg, state, 0.0782, t1130, False, wall=at5)
        assert cfg["_charge_start_wait_firm"] is True
        state = amber(False, t1130, t1135)
        assert sw._charge_start_firm_price(cfg, state, 0.0528, t1130, False, wall=at16)
        assert cfg["_charge_start_wait_firm"] is False
        # Mark's review (purcell-lab nimbus#43): never wait on a stuck feed.
        # Still an estimate 120 s in: no wait, the guard's price is used.
        mp.setitem(sw._LAST_FIRM_IMPORT, "value", 0.09)
        mp.setitem(sw._LAST_FIRM_IMPORT, "at", t1130)
        state = amber(True, t1130, t1135)
        at120 = t1130 + timedelta(seconds=120)
        got = sw._charge_start_firm_price(cfg, state, 0.0782, t1130, False, wall=at120)
        assert got == 0.09 and cfg["_charge_start_wait_firm"] is False
        # A firm state whose interval ended 10 minutes ago: no wait.
        old = amber(False, t1130 - timedelta(minutes=15), t1130 - timedelta(minutes=10))
        sw._charge_start_firm_price(cfg, old, 0.0528, t1130, False, wall=at5)
        assert cfg["_charge_start_wait_firm"] is False


# --- generic price forecasts --------------------------------------------------


def _price(values, *, start=T0, step=30, unit="$/kWh", key="value"):
    return {
        "state": str(values[0]),
        "attributes": {
            "unit_of_measurement": unit,
            "forecast": [
                {"time": _iso(start + timedelta(minutes=step * i)), key: v}
                for i, v in enumerate(values)
            ],
        },
    }


# --- secondary price sources ---------------------------------------------------

CFG = {"k2": "sensor.second", "k3": "sensor.third"}


# --- the wholesale tail -------------------------------------------------------


def _tail_cfg():
    return {
        "solver_regional_spot_forecast_sensor": "sensor.regional",
        "solver_regional_spot_current_price_sensor": "sensor.spot_now",
        "solver_import_price_sensor": "sensor.import",
        "solver_export_price_sensor": "sensor.export",
    }


@pytest.mark.parametrize(
    ("drop", "aemo", "offset", "has_fc"),
    [
        ("solver_regional_spot_forecast_sensor", [(T0, 1.0)], {0: 1.0}, True),
        ("solver_regional_spot_current_price_sensor", [(T0, 1.0)], {0: 1.0}, True),
        (None, [], {0: 1.0}, True),
        (None, [(T0, 1.0)], {}, True),
        (None, [(T0, 1.0)], {0: 1.0}, False),
    ],
    ids=["no_regional", "no_current", "no_wholesale", "no_offset", "no_forecast"],
)
def test_the_tail_is_left_alone_without_everything_it_needs(
    monkeypatch, drop, aemo, offset, has_fc
):
    cfg = _tail_cfg()
    cfg.pop(drop, None)
    monkeypatch.setattr(price_blend, "fetch_aemo_forecast", lambda eid: aemo)
    monkeypatch.setattr(price_blend, "price_unit_scale_of_history", lambda eid: 1.0)
    monkeypatch.setattr(price_blend, "fetch_price_history", lambda eid: [])
    monkeypatch.setattr(
        price_blend, "compute_5min_offset", lambda h, regional_spot_sensor: offset
    )
    side = ([1.0, 1.0], [True, False], has_fc)
    assert price_blend.extend_generic_price_tails(cfg, _grid(2), side, side) == (
        [1.0, 1.0],
        [1.0, 1.0],
    )


# --- P2P matched-rate sources ------------------------------------------------


def test_a_p2p_rate_unit_must_be_a_price_per_kwh(monkeypatch, ha):
    # test_a_p2p_rate_unit_must_be_a_price_per_kwh
    with monkeypatch.context() as mp:
        for unit, currency, scale in [
            ("c/kWh", None, 0.01),
            ("¢/kWh", None, 0.01),
            ("$/kWh", None, 1.0),
            ("€/kWh", None, 1.0),
            ("AUD/kWh", None, None),
            ("AUD/kWh", "AUD", 1.0),
            ("aud/kWh", "AUD", 1.0),
            ("USD/kWh", "AUD", None),
            ("kWh", None, None),
            (None, None, None),
        ]:
            with mp.context() as mp:
                hass = (
                    None
                    if currency is None
                    else type(
                        "H", (), {"config": type("C", (), {"currency": currency})()}
                    )()
                )
                mp.setattr(sw.NATIVE, "hass", hass)
                assert p2p._p2p_unit_scale(unit) == scale

    # test_rate_rows_become_intervals
    # test_rate_rows_become_intervals
    t = T0
    rows = [
        {"time": _iso(t), "end": _iso(t + timedelta(minutes=30)), "value": 20},
        {"time": _iso(t + timedelta(minutes=30)), "value": 10},  # no end
        {
            "time": _iso(t + timedelta(hours=1)),
            "end": _iso(t + timedelta(hours=1)),
            "value": 5,
        },
        {
            "time": _iso(t + timedelta(hours=2)),
            "end": _iso(t + timedelta(hours=3)),
            "value": "",
        },
        {
            "time": _iso(t + timedelta(hours=3)),
            "end": _iso(t + timedelta(hours=4)),
            "value": "nan",
        },
        {"time": "bad", "end": "bad", "value": 1},
        "not a row",
    ]
    assert p2p._p2p_rate_intervals(rows, 0.01, lv_feed=False) == [
        (t, t + timedelta(minutes=30), p2p.P2P_RATE, 0.2),
        (t + timedelta(hours=2), t + timedelta(hours=3), p2p.P2P_NO_MATCH, 0.0),
    ]
    # A matched-rate feed's rows without an end are its own 5-minute intervals.
    lv = p2p._p2p_rate_intervals(rows, 0.01, lv_feed=True)
    assert (
        t + timedelta(minutes=30),
        t + timedelta(minutes=35),
        p2p.P2P_RATE,
        0.1,
    ) in lv

    # test_volume_rows_become_matched_rates
    end = T0 + timedelta(minutes=30)
    rows = [
        {
            "intervalEnd": _iso(end),
            "intervalDuration": 30,
            "volume": 2.0,
            "proportionP2P": 0.5,
            "matchedCost": 0.25,
        },
        {"time": _iso(end), "volume": 1.0, "proportionP2P": 0.005, "matchedCost": 1.0},
        {"time": _iso(end), "volume": 1.0, "proportionP2P": 0.5},  # no cost
        {"time": _iso(end), "volume": None, "proportionP2P": 0.5},
        {"time": _iso(end), "volume": "x", "proportionP2P": 0.5, "matchedCost": 1},
        42,
    ]
    assert p2p._p2p_triple_intervals(rows) == [
        (T0, end, p2p.P2P_RATE, 0.25),
        (end - timedelta(minutes=5), end, p2p.P2P_NO_MATCH, 0.0),
    ]

    # test_a_p2p_source_that_is_absent_unknown_or_expired_is_unavailable
    for state in (
        None,
        {"state": "unavailable", "attributes": {}},
        {"state": "Unknown", "attributes": {}},
    ):
        assert (
            p2p._p2p_source_observations(state, "sensor.p2p", T0)["status"]
            == p2p.P2P_UNAVAILABLE
        )
    old = _p2p_state([])
    out = p2p._p2p_source_observations(
        old, "sensor.p2p", T0 + p2p.P2P_RATE_SOURCE_MAX_AGE + timedelta(seconds=1)
    )
    assert out["status"] == p2p.P2P_UNAVAILABLE and out["snapshot"] == T0
    fresh = p2p._p2p_source_observations(
        old, "sensor.p2p", T0 + p2p.P2P_RATE_SOURCE_MAX_AGE
    )
    assert fresh["status"] == "ok"

    # test_a_p2p_rate_source_with_a_non_price_unit_is_not_used
    state = _p2p_state(
        [{"time": _iso(T0), "end": _iso(T0 + timedelta(minutes=5)), "value": 1}],
        unit_of_measurement="kWh",
    )
    assert (
        p2p._p2p_source_observations(state, "sensor.p2p", T0)["status"]
        == p2p.P2P_UNAVAILABLE
    )

    # test_a_matched_rate_feed_reports_its_horizon_and_sorted_intervals
    later = T0 + timedelta(minutes=10)
    rows = [
        {"time": _iso(later), "value": 30},
        {"time": _iso(T0 + timedelta(minutes=5)), "value": 20},
    ]
    state = _p2p_state(
        rows,
        unit_of_measurement="c/kWh",
        source_field="matchedCost",
        interpolation_mode="previous",
        lastUpdate=_iso(T0),
    )
    out = p2p._p2p_source_observations(state, "sensor.p2p", T0)
    assert out["status"] == "ok"
    assert [i[0] for i in out["intervals"]] == [T0 + timedelta(minutes=5), later]
    assert out["horizon"] == (T0, later + timedelta(minutes=5))
    # A plain rate source has no horizon.
    plain = p2p._p2p_source_observations(
        _p2p_state(rows, unit_of_measurement="c/kWh"), "sensor.p2p", T0
    )
    assert plain["horizon"] is None and plain["intervals"] == []

    # test_a_volume_shaped_source_is_read_as_triples
    end = T0 + timedelta(minutes=5)
    state = _p2p_state(
        [{"time": _iso(end), "volume": 1.0, "proportionP2P": 1.0, "matchedCost": 0.3}]
    )
    out = p2p._p2p_source_observations(state, "sensor.p2p", None)
    assert out["intervals"] == [(T0, end, p2p.P2P_RATE, 0.3)]

    # test_the_meter_sign_is_trusted_only_once_reconciled_for_this_meter
    for rec, sign in [
        (
            {
                "status": "agrees",
                "meter_sensor": "sensor.m",
                "meter_sign": "positive_is_import",
            },
            1.0,
        ),
        (
            {
                "status": "agrees",
                "meter_sensor": "sensor.m",
                "meter_sign": "positive_is_export",
            },
            -1.0,
        ),
        ({"status": "agrees", "meter_sensor": "sensor.m", "meter_sign": "?"}, None),
        (
            {
                "status": "disagrees",
                "meter_sensor": "sensor.m",
                "meter_sign": "positive_is_import",
            },
            None,
        ),
        (
            {
                "status": "agrees",
                "meter_sensor": "sensor.other",
                "meter_sign": "positive_is_import",
            },
            None,
        ),
    ]:
        ha.states[sw.QUALITY_ENTITY_ID] = _quality(**rec)
        assert sw._grid_meter_sign("sensor.m") == sign


def _p2p_state(rows, **attrs):
    return {
        "state": "1",
        "last_updated": _iso(T0),
        "attributes": {"forecast": rows, **attrs},
    }


# --- the live grid meter ------------------------------------------------------


def _quality(**rec):
    return {"state": "ok", "attributes": {"meter_reconciliation": rec}}


def test_an_unreadable_quality_report_gives_no_meter_sign(ha):
    assert sw._grid_meter_sign("sensor.m") is None


def test_the_live_meter_reads_in_kw_with_the_reconciled_sign(ha, monkeypatch, envelope):
    # test_the_live_meter_reads_in_kw_with_the_reconciled_sign
    with monkeypatch.context() as mp:
        for cfg, state, unit, expected in [
            ({"switchboard_grid_meter_sensor": "sensor.m"}, "-1500", "W", 1.5),
            ({"grid_sensor": "sensor.m"}, "2", "kW", -2.0),
            ({"grid_sensor": "sensor.m"}, "2", "A", None),
            ({"grid_sensor": "sensor.m"}, "nan", "kW", None),
            ({"grid_sensor": "sensor.m"}, "unavailable", "kW", None),
            ({}, "2", "kW", None),
        ]:
            with mp.context() as mp:
                mp.setattr(sw, "_grid_meter_sign", lambda m: -1.0)
                ha.states["sensor.m"] = {
                    "state": state,
                    "attributes": {"unit_of_measurement": unit},
                }
                got = sw._live_grid_meter_kw(cfg)
                assert (
                    got == expected
                    if expected is None
                    else got == pytest.approx(expected)
                )

    # test_an_envelope_forecast_is_resampled_and_scaled_to_kw
    grid = _grid(3)
    envelope.states["sensor.env"] = {
        "state": "5000",
        "attributes": {
            "unit_of_measurement": "W",
            "forecast": [
                {"time": _iso(grid[0]), "value": 5000},
                {"time": _iso(grid[2]), "value": 3000},
            ],
        },
    }
    assert sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid) == pytest.approx(
        [5.0, 5.0, 3.0]
    )


# --- envelope limits ------------------------------------------------------------


@pytest.fixture
def envelope(ha, monkeypatch):
    monkeypatch.setattr(sw, "_ENVELOPE_LIMIT_WARNED", set())
    return ha


def test_a_dropped_envelope_warns_once_falls_back_and_notes_recovery(envelope, caplog):
    grid = _grid(2)
    with caplog.at_level(logging.INFO, logger=sw._LOGGER.name):
        assert sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid) == [10.0, 10.0]
        assert sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid) == [10.0, 10.0]
        envelope.states["sensor.env"] = {"state": "unavailable", "attributes": {}}
        sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid)
        envelope.states["sensor.env"] = {"state": "lots", "attributes": {}}
        assert sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid) == [10.0, 10.0]
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert len(warnings) == 2
        assert "non-numeric" in warnings[1]
        envelope.states["sensor.env"] = {"state": "6", "attributes": {}}
        assert sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid) == [6.0, 6.0]
        sw.resolve_envelope_limit_kw("sensor.env", 10.0, grid)
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len([m for m in infos if "reporting again" in m]) == 1
    assert sw._ENVELOPE_LIMIT_WARNED == set()


# --- power history ----------------------------------------------------------------


def test_power_history_coverage(cal):
    # test_power_history_coverage
    for times, expected in [
        ([], None),
        ([0], None),
        ([0, 0], None),
        (
            [0, 10, 20, 30, 100, 120],
            {"points": 6, "median_gap_s": 600.0, "max_gap_s": 4200.0},
        ),
    ]:
        pts = [(T0 + timedelta(minutes=m), 1.0) for m in times]
        out = quality_reports._power_history_coverage(pts, _grid(4), 0.5)
        if expected is None:
            assert out is None
            continue
        assert {k: out[k] for k in expected} == expected
        # The 70-minute gap from 06:30 to 07:40 is past a 30-minute period, and
        # lies wholly inside the two-hour window.
        assert out["time_in_long_gaps_pct"] == pytest.approx(70 / 120 * 100, abs=0.01)
        assert 0.0 <= out["stale_periods_pct"] <= 100.0

    # test_calendar_events_become_trips_with_a_timezone_each
    psw, ha = cal
    ha.service_responses = {
        "calendar.get_events": {
            "calendar.car": {
                "events": [
                    {
                        "start": "2026-09-21T08:00:00+10:00",
                        "end": "2026-09-21T17:00:00+10:00",
                        "summary": "Work",
                    },
                    {
                        "start": "2026-09-22",
                        "end": "2026-09-23",
                        "description": "All day",
                    },
                    {"start": "2026-09-24T08:00:00", "end": "2026-09-24T09:00:00"},
                    {"start": "nonsense", "end": "2026-09-24T09:00:00"},
                    {"summary": "no times"},  # skipped, never defaulted
                    "not an event",
                ]
            }
        }
    }
    trips = psw.fetch_calendar_trips("calendar.car", T0, T0 + timedelta(days=7))
    assert [t.summary for t in trips] == ["Work", "", ""]
    assert trips[1].description == "All day"
    assert trips[1].start == datetime(2026, 9, 22, tzinfo=sw.LOCAL_TZ)
    assert trips[2].start == datetime(2026, 9, 24, 8, tzinfo=UTC)
    (call,) = ha.service_calls
    assert call["data"] == {
        "entity_id": "calendar.car",
        "start_date_time": T0.isoformat(),
        "end_date_time": (T0 + timedelta(days=7)).isoformat(),
    }


# --- calendar trips ---------------------------------------------------------------
#
# Read through the package, as Home Assistant runs it: the reader's own
# relative import has no standalone fallback.


@pytest.fixture
def cal(monkeypatch):
    from _ha_stubs import install_ha_stubs

    install_ha_stubs()
    psw = importlib.import_module("custom_components.nimbus_load.solver_writer")
    fake = FakeHA(states={})
    hass = use_native_fake(monkeypatch, psw, fake)
    yield psw, fake
    hass.close()


@pytest.mark.parametrize(
    "response",
    [
        None,
        {"calendar.other": {}},
        {"calendar.car": []},
        {"calendar.car": {"events": "x"}},
    ],
)
def test_no_readable_events_is_no_trips(cal, response):
    psw, ha = cal
    if response is not None:
        ha.service_responses = {"calendar.get_events": response}
    assert psw.fetch_calendar_trips("calendar.car", T0, T0 + timedelta(days=1)) == []


# --- a scalar reading that is not a number ------------------------------------


# --- the stored previous plan, and the derated capacity --------------------------------------


def test_a_stored_plan_that_did_not_solve_is_no_previous_plan(
    tmp_path, monkeypatch, caplog
):
    # test_a_stored_plan_that_did_not_solve_is_no_previous_plan
    tmp_0 = tmp_path / "test_a_stored_plan_that_did_not_solve_is_no_previous_plan"
    tmp_0.mkdir()
    with monkeypatch.context() as mp:
        path = tmp_0 / "plan_state.json"
        mp.setattr(sw, "PLAN_STATE_PATH", str(path))
        assert sw.load_previous_plan() is None  # nothing stored
        path.write_text('{"status": "infeasible"}', encoding="utf-8")
        assert sw.load_previous_plan() is None
        path.write_text("not json", encoding="utf-8")
        assert sw.load_previous_plan() is None

    # test_a_cars_plan_survives_the_store_and_the_keep_rule_holds_the_car
    # (13 Dec 2026; a tester's charger switched about 12 times in 2 hours).
    # The stored plan held only the fleet's sum under the home battery's name,
    # so the next solve never knew a car was charging and the 12 Dec keep rule
    # for cars (#2794) never acted; and a period-0 pin on a car was dropped.
    # Through the real save and load, with the live solve's options.
    n = 24
    start = datetime(2026, 12, 13, 2, 0, tzinfo=UTC)
    periods = PeriodGrid(np.full(n, 5.0 / 60.0), start=start)

    def _cell(name, **over):
        return BatteryConfig(
            **{
                "name": name,
                "capacity_kwh": 13.5,
                "initial_soc_kwh": 6.0,
                "min_soc_kwh": 0.7,
                "max_soc_kwh": 13.5,
                "max_charge_kw": 5.0,
                "max_discharge_kw": 5.0,
                "charge_efficiency": 0.95,
                "discharge_efficiency": 0.95,
                "charge_cost": 0.005,
                "discharge_cost": 0.01,
                "salvage_value": 0.1,
                **over,
            }
        )

    def _car(**over):
        return _cell(
            "car",
            **{
                "capacity_kwh": 60.0,
                "initial_soc_kwh": 52.0,
                "min_soc_kwh": 0.0,
                "max_soc_kwh": 60.0,
                "max_charge_kw": 11.0,
                "max_discharge_kw": 0.0,
                "salvage_value": 0.12,
                **over,
            },
        )

    def _fleet_plan(export, batteries, previous=None, grid=periods):
        return network.build_plan(
            periods=grid,
            grid=GridConfig(
                import_price=np.full(n, 0.30),
                export_price=export,
                import_limit_kw=40.0,
                export_limit_kw=40.0,
            ),
            batteries=batteries,
            solar=SolarConfig(forecast_kw=np.full(n, 17.0)),
            loads=[LoadConfig(name="load", forecast_kw=np.full(n, 1.0))],
            previous_plan=previous,
            solve_options=lp.CalibratedOptions(),
        )

    def _kw(plan, name="car", t=0):
        b = next(b for b in plan.batteries if b.name == name)
        return float(b.charge_kw[t]) - float(b.discharge_kw[t])

    def _export(first_quarter_hour):
        prices_ = np.full(n, 0.08)
        prices_[:3] = first_quarter_hour
        return prices_

    fleet = [_cell("home"), _car()]
    tmp_1 = tmp_path / "test_a_cars_plan_survives_the_store"
    tmp_1.mkdir()
    with monkeypatch.context() as mp:
        path = tmp_1 / "plan_state.json"
        mp.setattr(sw, "PLAN_STATE_PATH", str(path))
        # Selling pays 2 c for the first quarter hour and 8 c after: both
        # charge now, at full rate.
        before = _fleet_plan(_export(0.02), fleet)
        assert _kw(before, "home") == pytest.approx(5.0)
        assert _kw(before) == pytest.approx(11.0)
        solver_publish.save_plan_state(before, list(periods.hours), start)
        stored = sw.load_previous_plan()
        # Every battery under its own name with its own plan. The home
        # battery's was the sum of both (16 kW for a 5 kW battery).
        assert [b.name for b in stored.batteries] == ["home", "car"]
        for kept_b, planned in zip(stored.batteries, before.batteries, strict=True):
            assert np.allclose(kept_b.charge_kw, planned.charge_kw)
            assert np.allclose(kept_b.discharge_kw, planned.discharge_kw)
        assert np.allclose(stored.battery_charge_kw, before.battery_charge_kw)
        assert float(stored.battery_charge_kw[0]) == pytest.approx(16.0)

        # The keep rule. Selling now pays 0.3 c/kWh more for a quarter hour:
        # stopping the car for it is worth 0.8 c. The new plan stops it; the
        # rule re-solves with the car pinned at its 11 kW and keeps that plan.
        pins = []

        def _judged(export, previous, margin=0.01, grid=periods):
            free = _fleet_plan(export, fleet, previous, grid)

            def _pinned(name, kw, pin_periods):
                pins.append((name, round(kw, 3), pin_periods))
                return _fleet_plan(
                    export,
                    solver_plan._keep_rule_batteries(fleet, name, kw, pin_periods),
                    previous,
                    grid,
                )

            return free, solver_plan.period0_participant_hysteresis(
                free, previous, fleet[1:], _pinned, margin
            )

        free, judged = _judged(_export(0.083), stored)
        assert free.status == "optimal" and abs(_kw(free)) < 0.05
        assert pins == [("car", -11.0, 3)]  # a quarter hour of 5-minute periods
        assert judged.participant_hysteresis == {"car": "kept"}
        # The pin is applied to the car (it was the home battery only, so the
        # "kept" plan was the free plan again and the car stopped all the same).
        assert [_kw(judged, t=t) for t in range(3)] == pytest.approx([11.0] * 3)
        assert 0.0 < judged.total_cost - free.total_cost <= 0.01
        # A real gain (20 c/kWh more for selling now) still stops the car.
        free, judged = _judged(_export(0.28), stored)
        assert judged.participant_hysteresis == {"car": "switched"}
        assert judged is not free and abs(_kw(judged)) < 0.05

        # A start never waits. A car that was idle while the home battery
        # charged, and a new plan that starts it for 0.6 c: the car starts.
        # Holding it idle would cost under the margin every solve, so a car
        # plugged in under spare solar would not start.
        parked = _fleet_plan(_export(0.02), [_cell("home"), _car(max_charge_kw=0.0)])
        assert _kw(parked, "home") == pytest.approx(5.0) and _kw(parked) == 0.0
        solver_publish.save_plan_state(parked, list(periods.hours), start)
        idle_before = sw.load_previous_plan()
        pins.clear()
        free, judged = _judged(_export(0.078), idle_before)
        assert _kw(free) == pytest.approx(11.0)
        assert _kw(free, "home") == pytest.approx(5.0)
        assert judged is free and pins == []
        # In a re-solve for a car, the home battery is left free (14 Dec
        # 2026). Held at what the free plan chose for it, it could not take
        # up what the kept car no longer left: a kept car bought from the
        # grid. (Before that it was held at the fleet's sum, 16 kW for a 5 kW
        # battery, and the re-solve never solved.)
        held = solver_plan._keep_rule_batteries(fleet, "car", -3.0, 3)
        assert held[0] is fleet[0]
        assert held[1].period0_pin_net_kw == -3.0
        assert held[1].period0_pin_periods == 3
        # Unless the home battery's own rule has just kept it: then it stays
        # at that plan's value for period 0.
        held = solver_plan._keep_rule_batteries(
            fleet, "car", -3.0, 3, home_kept_kw=-5.0
        )
        assert [b.period0_pin_net_kw for b in held] == pytest.approx([-5.0, -3.0])
        assert [b.period0_pin_periods for b in held] == [1, 3]
        # A home battery that already carries a pin (a commitment) keeps it.
        committed = [dataclasses.replace(fleet[0], period0_pin_net_kw=2.0), fleet[1]]
        held = solver_plan._keep_rule_batteries(
            committed, "car", 0.0, 3, home_kept_kw=-5.0
        )
        assert held[0] is committed[0]

        # The home battery's own rule (#1654) reads the home battery's own
        # power from a plan that carries several batteries. It was the sum
        # of all of them: beside a car at 11 kW, a home battery that charged
        # at 5 kW was to be held at 16 kW. A plan with one battery, or a
        # state file from before, reads as it did.
        assert solver_plan._period0_net_kw(stored) == pytest.approx(-5.0)
        assert solver_plan._period0_net_kw(before) == pytest.approx(-5.0)
        alone = _fleet_plan(_export(0.02), fleet[:1])
        assert solver_plan._period0_net_kw(alone) == pytest.approx(-5.0)
        assert float(alone.battery_charge_kw[0]) == pytest.approx(5.0)
        free = _fleet_plan(_export(0.083), fleet, stored)
        assert solver_plan._plan_mode(stored, 0, fleet[0]) == "self_consume"
        assert solver_plan._plan_mode(free, 0, fleet[0]) == "hold"
        home_pins = []

        def _home_pinned(kw, pin_periods=1):
            home_pins.append((round(kw, 3), pin_periods))
            held_home = dataclasses.replace(
                fleet[0], period0_pin_net_kw=kw, period0_pin_periods=pin_periods
            )
            return _fleet_plan(_export(0.083), [held_home, fleet[1]], stored)

        out = solver_plan.period0_mode_gate(
            free,
            solver_plan.running_mode(stored, free, fleet[0]),
            _home_pinned,
            0.01,
            home=fleet[0],
        )
        assert home_pins == [(-5.0, 3)]  # judged over the quarter hour
        assert out.period0_hysteresis == "kept"
        assert _kw(out, "home") == pytest.approx(5.0)  # still charging
        # The solve itself is tied to the home battery's own previous plan,
        # and to no participant's (their continuity is the keep rule).
        tied = solver_plan._anchor_plan(stored, fleet)
        assert [b.name for b in tied.batteries] == ["home"]
        assert np.allclose(tied.batteries[0].charge_kw, before.batteries[0].charge_kw)
        assert np.allclose(tied.grid_export_kw, stored.grid_export_kw)
        assert solver_plan._anchor_plan(None, fleet) is None

        # A car that has since been unplugged: the solve leaves its pin out,
        # so the re-solve is the free plan again. That is not "kept".
        fleet[1] = _car(available=False)
        pins.clear()
        free, judged = _judged(_export(0.02), stored)
        assert pins == [("car", -11.0, 3)] and _kw(judged) == 0.0
        assert judged.participant_hysteresis == {"car": "failed"}
        # A car that has since filled to its capacity: 11 kW for a quarter
        # hour cannot be met, so the re-solve does not solve. That is the
        # rule's own answer, not a solver failure: nothing is logged as one,
        # and the solver's 5-minute cooldown (no tie-break for the live plan)
        # does not start.
        fleet[1] = _car(initial_soc_kwh=60.0)
        pins.clear()
        mp.setattr(lp, "_lex_calibration_failed_until", 0.0)
        assert solver_plan.lp is lp
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            free, judged = _judged(_export(0.02), stored)
        assert pins == [("car", -11.0, 3)] and _kw(judged) == 0.0
        assert judged.participant_hysteresis == {"car": "failed"}
        assert lp._lex_calibration_failed_until == 0.0
        assert "#773" not in caplog.text
        fleet[1] = _car()

        # What the charger is doing now is the previous plan's period 0, the
        # one dispatched (#1576), when that plan is one period old: a plan
        # that charged the car now and stopped it at the next period, read
        # one period later, is a car that is charging.
        solver_publish.save_plan_state(before, list(periods.hours), start)
        one_period = json.loads(path.read_text(encoding="utf-8"))
        one_period["batteries"][1]["charge_kw"][1:] = [0.0] * (n - 1)
        path.write_text(json.dumps(one_period), encoding="utf-8")
        later = PeriodGrid(np.full(n, 5.0 / 60.0), start=start + timedelta(minutes=5))
        pins.clear()
        free, judged = _judged(_export(0.083), sw.load_previous_plan(), grid=later)
        assert abs(_kw(free)) < 0.05
        assert pins == [("car", -11.0, 3)]

        # A state file from before this (the sum, under the home battery's
        # name) is still read, as it was; the rule then sees no car.
        solver_publish.save_plan_state(before, list(periods.hours), start)
        old_file = json.loads(path.read_text(encoding="utf-8"))
        del old_file["batteries"]
        path.write_text(json.dumps(old_file), encoding="utf-8")
        from_before = sw.load_previous_plan()
        assert [b.name for b in from_before.batteries] == ["home"]
        assert solver_plan._anchor_plan(from_before, fleet) is from_before
        assert np.allclose(from_before.batteries[0].charge_kw, before.battery_charge_kw)
        pins.clear()
        free, judged = _judged(_export(0.083), from_before)
        assert judged is free and pins == []
        # A stored battery whose arrays are not the plan's length, that holds
        # a value that is not a number, or that cannot be read, is left out;
        # the others are kept.
        old_file["batteries"] = [
            {"name": "home", "charge_kw": [1.0] * n, "discharge_kw": [0.0] * n},
            {"name": "car", "charge_kw": [1.0], "discharge_kw": [0.0]},
            {"name": "van", "charge_kw": "?", "discharge_kw": [0.0] * n},
            {
                "name": "ute",
                "charge_kw": [1.0] * (n - 1) + [float("nan")],
                "discharge_kw": [0.0] * n,
            },
            "not a battery",
        ]
        path.write_text(json.dumps(old_file), encoding="utf-8")
        partly = sw.load_previous_plan()
        assert [b.name for b in partly.batteries] == ["home"]
        assert np.allclose(partly.batteries[0].charge_kw, 1.0)

    # test_the_home_battery_charges_first_beside_a_car
    # (household, 13 Dec 2026: "House battery first always.") 8 kW of spare
    # solar for two hours, a home battery that takes 5 kW and a car that takes
    # 11 kW, each kWh stored worth the same in either.
    def _spare(batteries, previous=None, options=True, solar_kw=9.0, grid=periods):
        return network.build_plan(
            periods=grid,
            grid=GridConfig(
                import_price=np.full(n, 0.30),
                export_price=np.full(n, 0.04),
                import_limit_kw=40.0,
                export_limit_kw=40.0,
            ),
            batteries=batteries,
            solar=SolarConfig(forecast_kw=np.full(n, solar_kw)),
            loads=[LoadConfig(name="load", forecast_kw=np.full(n, 1.0))],
            previous_plan=previous,
            solve_options=lp.CalibratedOptions() if options else None,
        )

    # an earlier test may have left the solver in its cooldown (no tie-break)
    monkeypatch.setattr(lp, "_lex_calibration_failed_until", 0.0)
    home = _cell("home")
    same_value = _car(initial_soc_kwh=30.0, salvage_value=0.1)
    first = _spare([home, same_value])
    # The home battery at its full rate, the car on what is left, none sold.
    assert _kw(first, "home") == pytest.approx(5.0, abs=1e-3)
    assert _kw(first) == pytest.approx(3.0, abs=1e-3)
    assert float(first.grid_export_kw[0]) == pytest.approx(0.0, abs=1e-3)
    # The next solve is tied to the home battery's previous plan. A plan that
    # had it at 2 kW (the even spread this replaces) does not hold it there.
    spread = _spare([_cell("home", max_charge_kw=2.0), same_value])
    assert _kw(spread, "home") == pytest.approx(2.0, abs=1e-3)
    tied = solver_plan._anchor_plan(spread, [home, same_value])
    again = _spare([home, same_value], tied)
    assert _kw(again, "home") == pytest.approx(5.0, abs=1e-3)
    assert _kw(again) == pytest.approx(3.0, abs=1e-3)
    # It is a tie-break and outbids no real price. A car whose kWh is worth
    # 2 c more than the home battery's takes all 8 kW, as before.
    worth_more = _car(initial_soc_kwh=30.0)
    dearer = _spare([home, worth_more])
    assert _kw(dearer) == pytest.approx(8.0, abs=1e-3)
    assert _kw(dearer, "home") == pytest.approx(0.0, abs=1e-3)
    # Nor does it hold a car back from a charge it must have by a departure:
    # 2 kWh in the next quarter hour is more than the spare solar, so the car
    # takes all of it and the home battery, far from charging, makes up the
    # rest.
    leaving = dataclasses.replace(
        same_value, must_have_soc_by_period_index=2, must_have_soc_kwh=32.0
    )
    hurried = _spare([home, leaving])
    assert hurried.status == "optimal"
    into_car = sum(_kw(hurried, t=t) for t in range(3)) * (5.0 / 60.0) * 0.95
    assert into_car >= 2.0 - 1e-6
    assert _kw(hurried, "home") < -1.0
    assert float(hurried.grid_import_kw[0]) == pytest.approx(0.0, abs=1e-3)
    # Nor does a previous plan of 0 kW (a car's departure charge had taken
    # everything) hold it idle while spare solar is sold: in one-minute
    # periods, where waiting a minute costs next to nothing.
    minutes = PeriodGrid(np.full(n, 1.0 / 60.0), start=start)
    idle = _spare([_cell("home", max_charge_kw=0.0), same_value], grid=minutes)
    assert _kw(idle, "home") == 0.0
    tied = solver_plan._anchor_plan(idle, [home, same_value])
    woken = _spare([home, same_value], tied, grid=minutes)
    assert _kw(woken, "home") == pytest.approx(5.0, abs=1e-3)
    # A morning with more sun than the previous plan expected. That plan had
    # the home battery (nearly full) charging from the twelfth minute; with
    # sun from the start it charges at once and is done by then. It is tied
    # to its previous plan for the period being dispatched only: tied for the
    # whole plan, charging less LATER than that plan said cost more than
    # charging first gained, and it waited while the car took the sun
    # (measured from 05:30: 1.34 kWh into it against 2.60 on main).
    topping = _cell("home", initial_soc_kwh=13.0)
    late_sun = np.array([1.0] * 12 + [9.0] * 12)
    expected = network.build_plan(
        periods=minutes,
        grid=GridConfig(
            import_price=np.full(n, 0.30),
            export_price=np.full(n, 0.04),
            import_limit_kw=40.0,
            export_limit_kw=40.0,
        ),
        batteries=[topping, same_value],
        solar=SolarConfig(forecast_kw=late_sun),
        loads=[LoadConfig(name="load", forecast_kw=np.full(n, 1.0))],
        solve_options=lp.CalibratedOptions(),
    )
    assert [_kw(expected, "home", t) for t in (0, 11, 12)] == pytest.approx(
        [0.0, 0.0, 5.0], abs=1e-3
    )
    tied = solver_plan._anchor_plan(expected, [topping, same_value])
    sunny = _spare([topping, same_value], tied, grid=minutes)
    assert [_kw(sunny, "home", t) for t in (0, 5, 12)] == pytest.approx(
        [5.0, 5.0, 0.0], abs=1e-3
    )
    assert _kw(sunny) == pytest.approx(3.0, abs=1e-3)
    # A car plugged in while spare solar is being sold (the home battery is
    # full; the car has room for two minutes of it, so when it charges is a
    # tie): selling LESS than the previous plan said is free beside a
    # participant, so the car takes it at once. Held to that plan's export,
    # a car took 0.2 to 1.9 kW while 1.4 kW was sold for 90 minutes more.
    full = _cell("home", initial_soc_kwh=13.5)
    nearly = dataclasses.replace(same_value, initial_soc_kwh=59.8)
    unplugged = dataclasses.replace(nearly, available=False)
    selling = _spare([full, unplugged], grid=minutes)
    assert float(selling.grid_export_kw[0]) == pytest.approx(8.0, abs=1e-3)
    tied = solver_plan._anchor_plan(selling, [full, nearly])
    plugged_in = _spare([full, nearly], tied, grid=minutes)
    assert _kw(plugged_in) == pytest.approx(8.0, abs=1e-3)
    assert float(plugged_in.grid_export_kw[0]) == pytest.approx(0.0, abs=1e-3)
    # Which ties to the previous plan are loosened, and only beside a
    # participant that is there: the home battery's to period 0 with more
    # being free, the export's downward. A site with one battery, or with
    # its car away, is tied exactly as before.
    ties = {}
    real_tie = network._add_proximal_penalty

    def _spy_tie(p, var_names, family, alignment, previous_values, weight, **kw):
        ties[family] = (
            tuple(sorted(alignment)),
            kw.get("free_increase", False),
            kw.get("free_decrease", False),
        )
        return real_tie(p, var_names, family, alignment, previous_values, weight, **kw)

    every = tuple(range(n))
    with monkeypatch.context() as mp:
        mp.setattr(network, "_add_proximal_penalty", _spy_tie)
        _spare([full, nearly], tied, grid=minutes)
        assert ties["grid_export"] == (every, False, True)
        assert ties["grid_import"] == (every, False, False)
        assert ties["charge_home"] == ((0,), True, False)
        assert ties["discharge_home"] == ((0,), True, False)
        for site in ([full, unplugged], [full]):
            ties.clear()
            _spare(site, tied, grid=minutes)
            assert set(ties.values()) == {(every, False, False)}
            assert "charge_home" in ties and "grid_export" in ties
    # A second battery's kWh out is dearer the sooner it is taken, so when
    # both batteries will be needed before the sun is back, the home battery
    # goes first and the second battery last.
    small = _cell("home", initial_soc_kwh=1.7)  # 0.95 kWh to give: under an hour
    both = _spare([small, _cell("pack", initial_soc_kwh=1.7)], solar_kw=0.0)
    assert both.status == "optimal"
    assert _kw(both, "home") == pytest.approx(-1.0, abs=1e-3)
    assert _kw(both, "pack") == pytest.approx(0.0, abs=1e-3)
    assert _kw(both, "pack", 1) == pytest.approx(0.0, abs=1e-3)
    assert _kw(both, "pack", n - 1) == pytest.approx(-1.0, abs=1e-3)
    # At night, beside a second battery that could carry the house just as
    # well, the home battery carries it.
    pack = _cell("pack")
    night = _spare([home, pack], solar_kw=0.0)
    assert _kw(night, "home") == pytest.approx(-1.0, abs=1e-3)
    assert _kw(night, "pack") == pytest.approx(0.0, abs=1e-3)
    # And when the house then uses more than the home battery's previous
    # plan covered (0.5 kW here), the home battery takes the rise, not the
    # second battery: doing MORE than its previous plan is not held back.
    # In one-minute periods, as the live plan starts with.
    halved = _spare(
        [_cell("home", max_discharge_kw=0.5), pack], solar_kw=0.0, grid=minutes
    )
    assert _kw(halved, "home") == pytest.approx(-0.5, abs=1e-3)
    assert _kw(halved, "pack") == pytest.approx(-0.5, abs=1e-3)
    tied = solver_plan._anchor_plan(halved, [home, pack])
    risen = _spare([home, pack], tied, solar_kw=0.0, grid=minutes)
    assert _kw(risen, "home") == pytest.approx(-1.0, abs=1e-3)
    assert _kw(risen, "pack") == pytest.approx(0.0, abs=1e-3)
    # A site with one battery is not touched: the same plan, to the last
    # digit, whatever the weight; and with no tie-break objective (the
    # calibrated objective off) nothing is added for anyone.
    alone = _spare([home])
    plain = _spare([home, same_value], options=False)
    with monkeypatch.context() as mp:
        mp.setattr(network, "HOME_FIRST_EARLINESS_FACTOR", 0.0)
        heavy = _spare([home])
        assert np.array_equal(heavy.battery_charge_kw, alone.battery_charge_kw)
        assert np.array_equal(heavy.grid_export_kw, alone.grid_export_kw)
        assert heavy.total_cost == alone.total_cost
        plain_heavy = _spare([home, same_value], options=False)
        assert plain_heavy.total_cost == plain.total_cost
        for b_heavy, b_plain in zip(
            plain_heavy.batteries, plain.batteries, strict=True
        ):
            assert np.array_equal(b_heavy.charge_kw, b_plain.charge_kw)

    # Charging first, the home battery fills while the sun is still up. Its
    # own keep rule (#1654) may then ask for its last charge rate for a
    # quarter hour it has no room for. Beside a participant that attempt is
    # the rule's own answer ("switched"), not a solver fault: nothing logged
    # as one, and no five-minute cooldown (the live plan without tie-breaks:
    # measured, a car stopped and 5 kW sold). On a site with one battery the
    # attempt runs exactly as it did.
    nearly_full = _cell("home", initial_soc_kwh=13.4)
    away_car = dataclasses.replace(same_value, available=False)
    for site, quiet in (
        ([nearly_full, same_value], True),
        ([nearly_full], False),
        ([nearly_full, away_car], False),
    ):
        caplog.clear()
        with monkeypatch.context() as mp:
            mp.setattr(lp, "_lex_calibration_failed_until", 0.0)
            seen = []

            def _build_spare(batteries, seen=seen):
                seen.append(batteries)
                return _spare(batteries)

            pin_home = solver_plan._home_pin_resolver(_build_spare, site)
            with caplog.at_level(logging.WARNING):
                held = pin_home(-5.0, 3)
            assert seen[0][0].period0_pin_net_kw == -5.0
            assert seen[0][0].period0_pin_periods == 3
            assert seen[0][1:] == site[1:]
            assert held.status != "optimal"
            assert (lp._lex_calibration_failed_until == 0.0) is quiet
            assert ("#773" not in caplog.text) is quiet

    # test_state_of_health_derates_the_pack_and_a_nonsense_value_is_ignored_once
    caplog.clear()
    with monkeypatch.context() as mp:
        for soh, capacity in [(80.0, 32.0), (100.0, 40.0), (0.0, 40.0), (130.0, 40.0)]:
            caplog.clear()
            with mp.context() as mp:
                shared = importlib.import_module("solver_shared")
                mp.setattr(shared, "_SOH_RANGE_WARNED", set())
                cfg = {
                    "solver_battery_capacity_kwh": 40.0,
                    "solver_battery_soh_percent": soh,
                }
                with caplog.at_level(logging.WARNING):
                    assert shared.resolve_effective_capacity_kwh(cfg) == pytest.approx(
                        capacity
                    )
                    shared.resolve_effective_capacity_kwh(cfg)
                assert caplog.text.count("State of Health") == (
                    0 if 0 < soh <= 100 else 1
                )

    # test_an_uncovered_period_inside_a_block_takes_the_median_and_outside_it_nothing
    # test_an_uncovered_period_inside_a_block_takes_the_median_and_outside_it_nothing
    feed = _source(
        T0, (0, p2p.P2P_RATE, 0.2), (1, p2p.P2P_RATE, 0.0), (2, p2p.P2P_NO_MATCH, 0.0)
    )
    # Period 3 is uncovered: inside a block it takes the median of the
    # published rates (the $0 match counts, the no-match does not).
    assert _resolve(feed, blocks=[5.0, 5.0, 5.0, 5.0]) == [0.2, 0.0, 0.0, 0.1]
    assert _resolve(feed, blocks=[5.0, 5.0, 5.0, 0.0])[3] == 0.0  # outside the block
    assert _resolve(feed)[3] == 0.0  # no blocks configured
    down = _source(T0, (3, p2p.P2P_RATE, 0.4), status=p2p.P2P_UNAVAILABLE)
    assert (
        _resolve(down, blocks=[5.0] * 4) == [0.0] * 4
    )  # an unavailable feed gives nothing

    # test_inside_a_feeds_horizon_silence_is_no_match_and_past_it_uncovered
    horizon = (T0, T0 + 2 * M5)
    feed = _source(T0, (0, p2p.P2P_RATE, 0.3), horizon=horizon)
    assert p2p._p2p_observation_at(feed, T0 + M5) == (p2p.P2P_NO_MATCH, 0.0)
    assert p2p._p2p_observation_at(feed, T0 + 3 * M5) == (p2p.P2P_UNCOVERED, 0.0)
    assert _resolve(feed, blocks=[5.0] * 4) == [0.3, 0.0, 0.3, 0.3]

    # test_no_source_one_unreadable_source_or_the_same_one_twice
    with monkeypatch.context() as mp:
        grid = _grid(3, minutes=5)
        assert p2p.resample_real_p2p_rate(grid, None) == [0.0] * 3
        mp.setattr(
            solver_shared, "ha_get", lambda eid: {"state": "1", "attributes": "broken"}
        )
        assert p2p._read_p2p_state("sensor.p2p") is None
        assert p2p.resample_real_p2p_rate(grid, "sensor.p2p") == [0.0] * 3
        asked = []
        mp.setattr(
            solver_shared, "ha_get", lambda eid: asked.append(eid) or {"attributes": {}}
        )
        p2p.resample_real_p2p_rate(grid, "sensor.p2p", fallback_sensor_id="sensor.p2p")
        assert asked == ["sensor.p2p"]  # configured twice, read once

    # test_one_raw_triple_feed_keeps_the_original_step_lookup: The single raw-triple path is the pre-#1537 algorithm, unchanged:
    with monkeypatch.context() as mp:
        rows = [
            {"time": _iso(T0), "volume": 2.0, "proportionP2P": 0.5, "matchedCost": 0.2},
            {"time": _iso(T0 + M5), "volume": "lots"},  # skipped, not fatal
            {
                "time": _iso(T0 + M5),
                "volume": 1.0,
                "proportionP2P": 1.0,
                "matchedCost": 0.4,
            },
        ]
        mp.setattr(
            solver_shared,
            "ha_get",
            lambda eid: {"state": "1", "attributes": {"forecast": rows}},
        )
        grid = _grid(4, minutes=5)
        assert p2p.resample_real_p2p_rate(grid, "sensor.p2p") == pytest.approx(
            [0.4, 0.0, 0.0, 0.0]
        )
        blocks = [5.0, 5.0, 5.0, 5.0]
        assert p2p.resample_real_p2p_rate(grid, "sensor.p2p", blocks) == pytest.approx(
            [0.4, 0.3, 0.3, 0.3]
        )

    # test_a_second_rate_source_changes_neither_the_commitment_nor_the_volume: A rate observation creates no commitment. Without a settlement
    with monkeypatch.context() as mp:
        from solver_inputs import prices

        grid = _grid(3, minutes=5)
        n = len(grid)
        states = {
            "sensor.a": {"state": "1", "attributes": {"forecast": []}},
            "sensor.b": _p2p_state(
                [{"time": _iso(t), "value": 0.5} for t in grid],
                unit_of_measurement="$/kWh",
            ),
        }
        for name, value in {
            "ha_get": lambda e: states.get(e, {"attributes": {"forecast": []}}),
            "fetch_aemo_forecast": lambda _e: None,
            "fetch_price_history": lambda *a, **k: [],
            "compute_5min_offset": lambda *a, **k: {},
            "compute_price_percentile_band": lambda *a, **k: {},
            "resample_price_with_extrapolation": lambda *a, **k: (
                [0.1] * n,
                [True] * n,
            ),
            "check_aemo_p5min_disagreement": lambda *a, **k: None,
            "p2p_match_fraction": lambda **k: 0.65,
            "p2p_recent_avg_volume_kwh": lambda **k: 60.0,
        }.items():
            mp.setattr(
                p2p
                if hasattr(p2p, name)
                else price_blend
                if hasattr(price_blend, name)
                else sw,
                name,
                value,
            )
            if name == "ha_get":
                mp.setattr(solver_shared, name, value)

        def build(cfg):
            return prices.build_price_arrays(
                {
                    "solver_import_price_sensor": "sensor.i",
                    "solver_export_price_sensor": "sensor.e",
                    "solver_p2p_matched_rate_forecast_sensor": "sensor.a",
                    **cfg,
                },
                grid,
                n,
                grid[0],
                True,
                "sensor.array",
            )

        with_fallback = {
            **BLOCKS,
            "solver_p2p_matched_rate_forecast_sensor_2": "sensor.b",
        }
        a, b = build(BLOCKS), build(with_fallback)
        assert a.p2p_recent_volume_kwh == b.p2p_recent_volume_kwh
        assert a.p2p_recent_volume_kwh == pytest.approx(
            sw.p2p_blocks_daily_energy_kwh(BLOCKS)
        )
        assert a.p2p_recent_volume_kwh != 60.0
        in_block = _grid(3, minutes=5, start=T0 + timedelta(hours=1))  # 17:00 Brisbane
        committed = sw.fetch_p2p_fixed_export_kw(BLOCKS, in_block)
        assert committed == pytest.approx([11.5] * 3)
        np.testing.assert_array_equal(
            committed, sw.fetch_p2p_fixed_export_kw(with_fallback, in_block)
        )

    # test_a_feeds_freshness_is_the_providers_own_stamp_before_home_assistants
    for state, snapshot in [
        ({"attributes": {"lastUpdate": _iso(T0)}, "last_updated": _iso(T0 + M5)}, T0),
        ({"attributes": {}, "last_updated": _iso(T0 + M5)}, T0 + M5),
        ({"attributes": {"lastUpdate": "garbage"}, "last_updated": _iso(T0)}, T0),
        ({"attributes": {}}, None),
    ]:
        assert p2p._p2p_snapshot_time(state) == snapshot


# --- two matched-rate sources, one answer per period (#1537) ---------------------------------

M5 = timedelta(minutes=5)


def _source(snapshot, *intervals, horizon=None, status="ok"):
    return {
        "status": status,
        "snapshot": snapshot,
        "horizon": horizon,
        "intervals": [
            (T0 + M5 * i, T0 + M5 * (i + 1), state, rate)
            for i, state, rate in intervals
        ],
    }


def _resolve(*sources, blocks=None, n=4):
    return p2p._resolve_p2p_observations(list(sources), _grid(n, minutes=5), blocks)


BLOCKS = {
    "solver_p2p_block_1_rate_kw": 11.5,
    "solver_p2p_block_1_start_hour": 17,
    "solver_p2p_block_1_end_hour": 24,
}


# --- a price event the household arms to test the plan (#1213) ------------------------------

EVENT_DAY = datetime(2026, 9, 26, tzinfo=UTC)
ARMED = {
    "solver_price_event_enabled": True,
    "solver_price_event_sensor": "sensor.event",
}


def _steps(*pairs):
    return [
        {"time": (EVENT_DAY + timedelta(hours=h)).isoformat(), "value": v}
        for h, v in pairs
    ]


@pytest.fixture
def event(monkeypatch):
    def run(state, n=8, cfg=ARMED, minutes=30):
        monkeypatch.setattr(sw, "ha_get", lambda _e: state)
        return price_inputs.resolve_price_event_delta(
            cfg, _grid(n, minutes=minutes, start=EVENT_DAY)
        )

    return run


def _forecast(points):
    return {"state": "0.0", "attributes": {"forecast": points}}


def test_an_event_that_is_not_armed_or_not_here_is_none_not_zeros(
    event, caplog, monkeypatch, array_branch, ha
):
    # test_an_event_that_is_not_armed_or_not_here_is_none_not_zeros
    for cfg, n, points in [
        (
            {**ARMED, "solver_price_event_enabled": False},
            8,
            _steps((0, 20.0), (2, 0.0)),
        ),
        ({"solver_price_event_enabled": True}, 8, _steps((0, 20.0))),
        (ARMED, 0, _steps((0, 20.0))),
        (ARMED, 8, _steps((48, 20.0), (50, 0.0))),  # misses this horizon
    ]:
        assert event(_forecast(points), n=n, cfg=cfg) is None

    # test_an_armed_event_that_cannot_be_read_warns_and_applies_nothing
    caplog.clear()
    for state in [
        None,
        {"state": "0.0", "attributes": {}},
        _forecast([{"time": "not-a-date", "value": "nope"}, {"nothing": 1}, "x"]),
    ]:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert event(state, n=4) is None
        assert "#1213" in caplog.text

    # test_an_event_that_never_closes_holds_and_says_so
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert event(_forecast(_steps((0, 20.0))), n=6) == [20.0] * 6
    assert "never closes" in caplog.text and "#1213" in caplog.text

    # test_a_days_event_lands_on_its_own_hours_only
    for points, window, delta in [
        (_steps((18, 20.0), (20, 0.0)), range(36, 40), 20.0),  # a price-cap evening
        (_steps((11, -1.0), (15, 0.0)), range(22, 30), -1.0),  # a negative midday
    ]:
        out = event(_forecast(points), n=48)
        assert [i for i, d in enumerate(out) if d] == list(window)
        assert {out[i] for i in window} == {delta}

    # test_the_matched_rate_counts_inside_the_households_own_blocks
    with monkeypatch.context() as mp:
        for grid, window, expected in [
            (MIDDAY, [5.0] * 3, [LV_RATE] * 3),  # a block at any hour gets its rate
            (EVENING, [NAN] * 3, [0.0] * 3),  # outside the blocks, even at 17:00
            (MIDDAY, [NAN, 5.0, 0.0], [0.0, LV_RATE, 0.0]),  # per period; 0 kW pins
            (MIDDAY, None, [LV_RATE] * 3),  # no block: matched at any hour (#1559)
            (EVENING, None, [LV_RATE] * 3),
        ]:
            with mp.context() as mp:
                assert _lv_rates(mp, grid, window) == pytest.approx(expected)

    # test_the_generic_branchs_p2p_volume
    with monkeypatch.context() as mp:
        for cfg, volume in [
            (
                _blocks((11.5, 17, 24)),
                80.5,
            ),  # the wizard's default 0 becomes the blocks'
            ({**_blocks((11.5, 17, 24)), "solver_p2p_bonus_volume_kwh": 40}, 40.0),
            ({}, 0.0),
        ]:
            with mp.context() as mp:
                from solver_inputs import prices

                n = len(EVENING)
                mp.setattr(
                    price_blend,
                    "resample_generic_price_forecast_with_coverage",
                    lambda *_a: ([0.1] * n, [True] * n),  # noqa: B023
                )
                out = prices.build_price_arrays(
                    {
                        "solver_import_price_sensor": "sensor.i",
                        "solver_export_price_sensor": "sensor.e",
                        **cfg,
                    },
                    EVENING,
                    n,
                    EVENING[0],
                    False,
                    None,
                )
                assert out.p2p_recent_volume_kwh == pytest.approx(volume)

    # test_on_the_price_array_branch_the_blocks_are_the_window_and_the_volume
    blocks = _blocks((11.5, 17, 24))
    out = array_branch(blocks)
    assert array_branch.seen["window"] == [11.5] * 3
    assert out.p2p_recent_volume_kwh == pytest.approx(80.5)
    assert out.export_bonus_price == pytest.approx([0.4] * 3)  # premium over spot
    settled = {**blocks, "solver_p2p_settlement_history_sensor": "sensor.hist"}
    assert array_branch(settled, recent=47.7).p2p_recent_volume_kwh == 47.7
    none = array_branch({})
    assert array_branch.seen["window"] is None and none.p2p_recent_volume_kwh == 60.0

    # --- one entity's recorded history, and the price history that wraps it (#363) ---------------
    # test_history_is_read_sorted_skipping_what_is_not_a_number
    def pt(minutes, state):
        return HistoryPoint(_iso(T0 + timedelta(minutes=minutes)), state, {})

    ha.history["sensor.price"] = [
        pt(60, "0.25"),
        pt(0, "0.10"),
        pt(10, "unknown"),
        pt(20, "unavailable"),
        pt(30, "not-a-number"),
    ]
    got = sw.fetch_entity_history_range(
        "sensor.price", T0 - timedelta(hours=1), T0 + timedelta(hours=2)
    )
    assert [v for _t, v in got] == [0.10, 0.25]
    assert got[0][0] < got[1][0]
    assert (
        sw.fetch_entity_history_range("sensor.none", T0, T0 + timedelta(hours=1)) == []
    )

    # test_a_failed_history_read_is_no_history
    with monkeypatch.context() as mp:

        def boom(*_a, **_k):
            raise RuntimeError("recorder read failed")

        mp.setattr(solver_shared, "native_state_changes", boom)
        assert (
            sw.fetch_entity_history_range("sensor.price", T0, T0 + timedelta(hours=1))
            == []
        )


# --- P2P follows the household's own blocks (#1537) ------------------------------------------

LV_ROW = {"proportionP2P": 0.569915, "matchedCost": 0.268861, "volume": 0.9368}
LV_RATE = 0.268861 / (0.9368 * 0.569915)
MIDDAY = _grid(
    3, minutes=5, start=datetime(2026, 10, 6, 1, 0, tzinfo=UTC)
)  # 11:00 local
EVENING = _grid(
    3, minutes=5, start=datetime(2026, 10, 6, 7, 0, tzinfo=UTC)
)  # 17:00 local


def _lv_rates(monkeypatch, grid, window, rows=None, **row):
    if rows is None:
        rows = [
            {"intervalEnd": (t + timedelta(minutes=5)).isoformat(), **LV_ROW, **row}
            for t in grid
        ]
    monkeypatch.setattr(
        solver_shared, "ha_get", lambda _e: {"attributes": {"forecast": rows}}
    )
    return p2p.resample_real_p2p_rate(grid, "sensor.p2p", window)


NAN = float("nan")


def _blocks(*blocks):
    cfg = {}
    for n, (rate, start, end) in enumerate(blocks, 1):
        cfg[f"solver_p2p_block_{n}_rate_kw"] = rate
        cfg[f"solver_p2p_block_{n}_start_hour"] = start
        cfg[f"solver_p2p_block_{n}_end_hour"] = end
    return cfg


@pytest.fixture
def array_branch(monkeypatch):
    from solver_inputs import prices

    n = len(EVENING)
    seen = {}

    def rate(grid, sensor_id=None, window=None, **_k):
        seen["window"] = window
        return [0.5] * len(grid)

    def build(cfg, recent=60.0):
        for name, value in {
            "ha_get": lambda _e: {"attributes": {"forecast": []}},
            "fetch_aemo_forecast": lambda _e: None,
            "fetch_price_history": lambda *a, **k: [],
            "compute_5min_offset": lambda *a, **k: {},
            "compute_price_percentile_band": lambda *a, **k: {},
            "resample_price_with_extrapolation": lambda *a, **k: (
                [0.1] * n,
                [True] * n,
            ),
            "resample_real_p2p_rate": rate,
            "check_aemo_p5min_disagreement": lambda *a, **k: None,
            "p2p_match_fraction": lambda **k: 0.65,
            "p2p_recent_avg_volume_kwh": lambda **k: recent,
        }.items():
            monkeypatch.setattr(
                p2p
                if hasattr(p2p, name)
                else price_blend
                if hasattr(price_blend, name)
                else sw,
                name,
                value,
            )
            if name == "ha_get":
                monkeypatch.setattr(solver_shared, name, value)
        return prices.build_price_arrays(
            {
                "solver_import_price_sensor": "sensor.i",
                "solver_export_price_sensor": "sensor.e",
                **cfg,
            },
            EVENING,
            n,
            EVENING[0],
            True,
            "sensor.array",
        )

    build.seen = seen
    return build


@pytest.mark.parametrize(("kwargs", "days"), [({"days": 3}, 3), ({}, 5)])
def test_price_history_is_the_last_days_up_to_now(monkeypatch, kwargs, days):
    calls = []
    monkeypatch.setattr(
        solver_shared, "fetch_entity_history_range", lambda *a: calls.append(a) or []
    )
    price_blend.fetch_price_history("sensor.price", **kwargs)
    ((entity, start, end),) = calls
    assert entity == "sensor.price" and end - start == timedelta(days=days)
    assert datetime.now(UTC) - end < timedelta(seconds=10)


def test_the_p2p_share_is_matched_volume_over_volume_per_period(monkeypatch):
    # test_the_p2p_share_is_matched_volume_over_volume_per_period
    # Household, 14 Nov 2026: the Whole Plan table shows P2P whenever it is
    # matched, rate and share ("20.3c - 51%"), also below spot.
    step = timedelta(minutes=5)
    rows = [  # interval-END stamped, as the raw triple is
        {
            "intervalEnd": _iso(T0 + step),
            "volume": 3.0,
            "proportionP2P": 0.2,
            "matchedCost": 0.1,
        },
        {
            "intervalEnd": _iso(T0 + 2 * step),
            "volume": 1.0,
            "proportionP2P": 1.0,
            "matchedCost": 0.4,
        },
        {
            "intervalEnd": _iso(T0 + 7 * step),
            "volume": 0.0,
            "proportionP2P": 0.5,
            "matchedCost": 0.0,
        },
    ]
    with monkeypatch.context() as mp:
        mp.setattr(
            solver_shared, "ha_get", lambda eid: {"attributes": {"forecast": rows}}
        )
        grid = _grid(3)  # 16:00, 16:30, 17:00
        # First period: (3 x 0.2 + 1 x 1.0) / 4 = 0.4; the second holds a
        # zero-volume row only, so its plain share; the third is past the feed.
        assert p2p.resample_p2p_share(grid, "sensor.p2p") == [0.4, 0.5, None]
    # No feed, an unreadable one, or rate-shape rows: no share at all.
    assert p2p.resample_p2p_share(_grid(2), None) is None
    with monkeypatch.context() as mp:
        mp.setattr(
            solver_shared,
            "ha_get",
            lambda eid: {
                "attributes": {"forecast": [{"time": _iso(T0), "value": 0.3}]}
            },
        )
        assert p2p.resample_p2p_share(_grid(2), "sensor.p2p") is None
