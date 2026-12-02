"""Every solar forecast source, read and blended into the solve's three
arrays (#542, #543, #546, #735, #2004) (#1837).

Each source is read in whichever shape it publishes -- a generic forecast,
Solcast's detailed forecast, Open-Meteo's watts -- and a source that cannot
be read is dropped, never zero-filled. Several sources are averaged, their
disagreement widening the band; a known integration is read once, never
also as a configured source; a live solar reading anchors the first
period; with nothing at all the solve still runs, flat at zero, and says so.
"""

from __future__ import annotations

import logging
import urllib.error
from datetime import UTC, datetime, timedelta, timezone

import device_forecasts
import pytest
import solver_shared as shared
import solver_writer as sw
from solver_inputs import solar

T0 = datetime(2026, 9, 14, 0, 0, tzinfo=UTC)
N = 4
GRID = [T0 + timedelta(hours=i) for i in range(N)]


def _forecast(values, lower=None, upper=None, step=timedelta(hours=1)):
    rows = []
    for i, v in enumerate(values):
        row = {"time": (T0 + step * i).isoformat(), "value": v}
        if lower is not None:
            row["lower"], row["upper"] = lower[i], upper[i]
        rows.append(row)
    return {"forecast": rows}


@pytest.fixture
def site(monkeypatch):
    states: dict = {}

    def get(eid):
        value = states[eid]
        if isinstance(value, Exception):
            raise value
        return value if "attributes" in value else {"state": "0", "attributes": value}

    monkeypatch.setattr(sw, "ha_get", get)
    monkeypatch.setattr(shared, "ha_get", get)  # the unit lookup reads it here
    monkeypatch.setattr(sw, "entity_exists", lambda eid: eid in states)
    monkeypatch.setattr(solar, "_SOLAR_SOURCE_WARNED", set())
    return states


def _arrays(cfg, **kw):
    return solar.build_solar_arrays(cfg, GRID, N, **kw)


def test_a_source_that_cannot_be_read_is_dropped_and_said_once(site, caplog):
    # test_a_source_that_cannot_be_read_is_dropped_and_said_once
    caplog.clear()
    for broken in [
        {"something_else": 1},
        urllib.error.URLError("down"),
        # #363: a time that is not ISO at all drops the source, it never takes the solve down
        {"forecast": [{"time": "half past three", "value": 3.0}] * N},
    ]:
        caplog.clear()
        site["sensor.bad"] = broken
        site["sensor.good"] = _forecast([4.0] * N)
        cfg = {
            "solver_solar_forecast_sensor": "sensor.bad",
            "solver_solar_forecast_sensor_2": "sensor.good",
        }
        with caplog.at_level(logging.WARNING):
            assert _arrays(cfg)[0] == [4.0] * N  # never averaged in as zeros
            _arrays(cfg)
        assert caplog.text.count("sensor.bad") == 1

    # test_a_live_solar_reading_anchors_the_first_period_only
    for reading, unit, first in [
        ("3800", "W", 3.8),
        ("3.8", "kW", 3.8),
        ("-1", "kW", 0.0),
        ("unknown", "kW", 2.0),
    ]:
        site["sensor.a"] = _forecast([2.0] * N)
        site["sensor.pv_power"] = {
            "state": reading,
            "attributes": {"unit_of_measurement": unit},
        }
        kw, lo, up = _arrays(
            {
                "solver_solar_forecast_sensor": "sensor.a",
                "solver_solar_power_sensor": "sensor.pv_power",
            }
        )
        assert (kw[0], lo[0], up[0]) == pytest.approx((first, first, first))
        assert kw[1:] == [2.0] * (N - 1)

    # test_a_known_integration_is_read_once_never_also_as_a_configured_source: #546: configuring Solcast's today entity as a source as well as
    site["sensor.solcast_today"] = _solcast([6.0] * N, [5.0] * N, [7.0] * N)
    site["sensor.solcast_tomorrow"] = {"detailedForecast": []}
    cfg = {
        **KNOWN,
        "solver_auto_include_known_solar": True,
        "solver_solar_forecast_sensor": "sensor.solcast_today",
    }
    band = []
    kw, _lo, _up = _arrays(cfg, solcast_band_out=band)
    assert kw == [6.0] * N
    assert band == [([6.0] * N, [5.0] * N, [7.0] * N)]  # as fetched, for the quantiles
    off = {**cfg, "solver_auto_include_known_solar": False}
    assert _arrays(off)[0] == [6.0] * N  # read as a plain source instead

    # test_a_source_that_comes_back_is_announced_and_warned_about_afresh_if_lost_again
    caplog.clear()
    cfg = {"solver_solar_forecast_sensor": "sensor.a"}
    with caplog.at_level(logging.INFO):
        site["sensor.a"] = {"nothing": 1}
        _arrays(cfg)
        site["sensor.a"] = _forecast([2.0] * N)
        _arrays(cfg)
        _arrays(cfg)  # once back, nothing more to say
        site["sensor.a"] = {"nothing": 1}
        _arrays(cfg)
    said = [r.levelname for r in caplog.records if "sensor.a" in r.getMessage()]
    assert said == ["WARNING", "INFO", "WARNING"]

    # test_the_solar_module_reaches_the_writers_helpers_at_call_time: #735: solar.py reaches these through the solver_writer module when it
    for name in ["ha_get", "entity_exists", "resample_forecast", "_kw_scale_factor"]:
        assert not hasattr(solar, name)

    # test_a_solar_forecast_that_stops_short_of_the_plan_is_found_by_day
    # A tester's plan (2 Dec 2026) read Solcast's "today" entity alone: today
    # had solar, the next three days 0 kWh, so the plan saw no sun for 96 h.
    # A full day of the plan with next to no solar while another day has real
    # solar is a forecast that stops short; nothing can be told when no day
    # has solar (at night with a today-only source), and a part day never counts.
    aest = timezone(timedelta(hours=10))
    start = datetime(2026, 12, 2, 15, 0, tzinfo=aest)
    grid = [start + timedelta(minutes=30 * i) for i in range(192)]  # 96 h, to Sun 14:30
    sunny = [6.0 if 6 <= t.hour < 18 else 0.0 for t in grid]
    today_only = [v if t.day == 2 else 0.0 for t, v in zip(grid, sunny, strict=True)]
    short = ["2026-12-03", "2026-12-04", "2026-12-05"]  # the 6th is a part day
    assert solar.judge_solar_days(grid, sunny) == []
    assert solar.judge_solar_days(grid, today_only) == short
    assert solar.judge_solar_days(grid, [0.0] * len(grid)) is None  # nothing to tell
    dull = [v * (0.1 if t.day == 4 else 1.0) for t, v in zip(grid, sunny, strict=True)]
    assert solar.judge_solar_days(grid, dull) == []  # a dull day is still a forecast
    # each solve notes its finding; a night that cannot tell keeps the last one
    solar.note_solar_days(grid, today_only)
    solar.note_solar_days(grid, [0.0] * len(grid))
    assert solar.days_without_solar() == short
    solar.note_solar_days(grid, sunny)
    assert solar.days_without_solar() == []

    # test_one_solcast_entity_reads_all_of_solcasts_days
    # Mark Purcell, 2 Dec 2026: "Nimbus can see the solcast integration, so it
    # can configure itself." A source bound to one of a known integration's
    # entities (an imported device setup, or a settings field with auto-include
    # off) reads that integration's every day, never just the one entity.
    site["sensor.solcast_today"] = _solcast([6.0] * 2, [5.0] * 2, [7.0] * 2)
    site["sensor.solcast_tomorrow"] = {
        "detailedForecast": [
            {
                "period_start": (T0 + timedelta(hours=h)).isoformat(),
                "pv_estimate": 3.0,
                "pv_estimate10": 2.0,
                "pv_estimate90": 4.0,
            }
            for h in (2, 3)
        ]
    }
    one = device_forecasts.forecast_source(["sensor.solcast_today"], "solcast")
    for cfg in [
        {**KNOWN, "device_contract_solar_forecast": {"source": one}},
        {**KNOWN, "solver_solar_forecast_sensor": "sensor.solcast_today"},
    ]:
        assert _arrays(cfg)[0] == [6.0, 6.0, 3.0, 3.0]


def _solcast(values, low, high):
    return {
        "detailedForecast": [
            {
                "period_start": (T0 + timedelta(hours=i)).isoformat(),
                "pv_estimate": v,
                "pv_estimate10": lo,
                "pv_estimate90": hi,
            }
            for i, (v, lo, hi) in enumerate(zip(values, low, high, strict=True))
        ]
    }


KNOWN = {
    "known_sources": {
        "solcast": ["sensor.solcast_today", "sensor.solcast_tomorrow"],
        "open_meteo": ["sensor.om_today", "sensor.om_tomorrow"],
    }
}
