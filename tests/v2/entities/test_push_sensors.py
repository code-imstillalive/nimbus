"""The Solver's push sensors: what each publishes, when it goes stale, and
what survives a restart (#1837).

Every class is driven through the same life: created, added, pushed a plan,
left without one past five minutes, pushed again, restarted, removed. The
per-class facts (entity id, unit, device, restore) are a table, so a new
sensor joins by adding a row. Covers what lived in #85, #289/#292, #335,
#343, the Repairs state-class report (31 Aug 2026) and the push-sensor files.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs
from _module_time import ModuleTime

install_ha_stubs()

sm = importlib.import_module("custom_components.nimbus_load.sensor")

ENTRY = SimpleNamespace(entry_id="hub1")

# class name: (entity id, unit, restored across a restart, device suffix)
PUSH = {
    "NimbusSolverBatteryForecastSensor": (
        "sensor.nimbus_solver_battery_forecast",
        "kW",
        False,
        "",
    ),
    "NimbusHouseholdLoadTotalForecastSensor": (
        "sensor.nimbus_household_load_total_forecast",
        "kW",
        False,
        "",
    ),
    "NimbusDispatchDryRunSensor": (
        "sensor.nimbus_solver_dispatch_dry_run",
        "kW",
        False,
        "",
    ),
    "NimbusOfferCurveSensor": ("sensor.nimbus_offer_curve", "kW", False, ""),
    "NimbusMirrorTemperatureForecastSensor": (
        "sensor.nimbus_mirror_temperature_forecast",
        "°C",
        False,
        "",
    ),
    "NimbusMirrorHumidityForecastSensor": (
        "sensor.nimbus_mirror_humidity_forecast",
        "%",
        False,
        "",
    ),
    "NimbusSolverQualityReportSensor": (
        "sensor.nimbus_solver_quality_report",
        "%",
        True,
        "_quality",
    ),
    "NimbusFlexSignalsSensor": ("sensor.nimbus_flex_signals", "kW", False, "_flex"),
    "NimbusFlexReportSensor": ("sensor.nimbus_flex_report", "kW", True, "_flex"),
    "NimbusFlexTelemetrySensor": ("sensor.nimbus_flex_telemetry", None, False, "_flex"),
    "NimbusEfficiencyBacktestSensor": (
        "sensor.nimbus_efficiency_backtest",
        None,
        True,
        "_backtest",
    ),
    "NimbusCounterfactualSocSensor": (
        "sensor.nimbus_counterfactual_soc",
        "%",
        True,
        "_counterfactual",
    ),
}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(sm, "time", ModuleTime(c))
    return c


def _make(name, *, last_state=None, saved=None):
    cls = getattr(sm, name)
    sensor = cls(ENTRY, "0.94.485")
    writes = []
    sensor.hass = SimpleNamespace(config=SimpleNamespace(currency="AUD"))
    sensor.async_write_ha_state = lambda: writes.append(sensor.native_value)

    async def last():
        return last_state

    async def last_extra():
        return saved

    sensor.async_get_last_state = last
    sensor.async_get_last_extra_data = last_extra
    return sensor, writes


def test_a_pushed_plan_is_published_and_goes_stale_after_five_minutes(
    clock, caplog, monkeypatch
):
    # test_a_pushed_plan_is_published_and_goes_stale_after_five_minutes
    caplog.clear()
    for name in sorted(PUSH):
        caplog.clear()
        sensor, writes = _make(name)
        assert (
            sensor.available and sensor.native_value is None
        )  # nothing yet is not "stale"
        sensor.update_from_solver(1.5, {"forecast": [1], "k": 2})
        assert writes == [1.5]
        assert sensor.extra_state_attributes == {
            "forecast": [1],
            "k": 2,
            "nimbus_version": "0.94.485",
        }
        with caplog.at_level(logging.INFO, logger=sm._LOGGER.name):
            clock.now += sensor._STALE_AFTER_SECONDS - 1
            sensor._async_recheck_availability(None)
            assert sensor.available and len(writes) == 1  # no change, no write
            clock.now += 1
            sensor._async_recheck_availability(None)
            sensor._async_recheck_availability(None)
            assert not sensor.available and len(writes) == 2
            sensor.update_from_solver(2.0, {"nimbus_version": "solver's own"})
            sensor._async_recheck_availability(None)
        assert sensor.available and writes[-1] == 2.0
        assert sensor.extra_state_attributes == {"nimbus_version": "solver's own"}
        messages = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert (
            sum(
                lvl == logging.WARNING and "not received a fresh Solver plan" in m
                for lvl, m in messages
            )
            == 1
        )
        assert (
            sum(lvl == logging.INFO and "available again" in m for lvl, m in messages)
            == 1
        )

    # test_what_a_publish_sets_beside_its_payload_joins_the_live_attributes
    # nimbus #2684: the per-constraint shadow prices are set beside the
    # posted payload (solver_shared.set_publish_extras) and join the entity's
    # own attributes when it writes them, for that entity only. A key the
    # payload carries wins, and nothing is left once the extras are gone.
    shared = importlib.import_module("custom_components.nimbus_load.solver_shared")
    plan_id = PUSH["NimbusSolverBatteryForecastSensor"][0]
    rows = [
        {
            "constraint": "Grid import limit",
            "resource": "grid",
            "participant": None,
            "shadow_price": 0.12,
        }
    ]
    sensor, _ = _make("NimbusSolverBatteryForecastSensor")
    other, _ = _make("NimbusHouseholdLoadTotalForecastSensor")
    sensor.update_from_solver(1.0, {"k": "payload"})
    other.update_from_solver(1.0, {"k": "payload"})
    try:
        shared.set_publish_extras(
            plan_id,
            live={"binding_constraints_now": rows, "k": "beside"},
            diagnostics={"battery_stored_energy_value": {"home": [0.1, 0.2]}},
        )
        assert sensor.extra_state_attributes == {
            "binding_constraints_now": rows,
            "k": "payload",
            "nimbus_version": "0.94.485",
        }
        assert other.extra_state_attributes == {
            "k": "payload",
            "nimbus_version": "0.94.485",
        }
        assert shared.diagnostics_extras(plan_id) == {
            "binding_constraints_now": rows,
            "k": "beside",
            "battery_stored_energy_value": {"home": [0.1, 0.2]},
        }
    finally:
        shared._PUBLISH_EXTRAS.pop(plan_id, None)
    assert sensor.extra_state_attributes == {
        "k": "payload",
        "nimbus_version": "0.94.485",
    }
    assert shared.live_extras(plan_id) == {} == shared.diagnostics_extras(plan_id)
    # A list recomputed every solve and read from the live state: not history.
    assert "binding_constraints_now" in sensor._unrecorded_attributes

    # test_the_flex_record_goes_stale_only_when_an_interval_is_missed
    # #2123 (Mark Purcell): the record comes once per 5-minute interval, so a
    # late solve leaves 6 minutes between pushes; that is not stale, a whole
    # missed interval is.
    sensor, _ = _make("NimbusFlexTelemetrySensor")
    sensor.update_from_solver("2026-10-28T03:00:00Z", {"record": {}})
    clock.now += 6 * 60
    sensor._async_recheck_availability(None)
    assert sensor.available
    clock.now += 6 * 60
    sensor._async_recheck_availability(None)
    assert not sensor.available

    # test_a_slow_offer_curve_is_refreshed_inside_its_staleness
    # Mark Purcell's review of #2132: the 3-minute refresh of a slow curve,
    # plus a slow sweep's own time, must stay inside the curve sensor's
    # staleness, or the sensor reads unavailable between refreshes. Tied
    # here so a change to either side is caught.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import _solver_path  # noqa: F401  -- solver/ on the path for solver_writer

    publish = importlib.import_module("custom_components.nimbus_load.solver_publish")
    slowest_sweep_s = 90  # the longest whole cycle measured on devhub (#2132)
    assert (
        publish.OFFER_CURVE_SLOW_REFRESH_S + slowest_sweep_s
        < sm.NimbusOfferCurveSensor._STALE_AFTER_SECONDS
    )

    # test_only_the_daily_reports_restore_their_last_value_after_a_restart
    with monkeypatch.context() as mp:
        for name in sorted(PUSH):
            with mp.context() as mp:
                _entity_id, _unit, restore, _device = PUSH[name]
                ticks = []
                mp.setattr(
                    sm,
                    "async_track_time_interval",
                    lambda hass, cb, every: ticks.append(every) or (lambda: None),  # noqa: B023
                )
                last = SimpleNamespace(
                    state="42.5",
                    attributes={
                        "unit_of_measurement": "%",
                        "friendly_name": "x",
                        "history": {"d": 1},
                    },
                )
                sensor, _ = _make(name, last_state=last)
                asyncio.run(sensor.async_added_to_hass())
                if restore:
                    assert sensor.native_value == 42.5
                    assert sensor._attrs == {"history": {"d": 1}}
                else:
                    assert sensor.native_value is None
                assert ticks == [sm.timedelta(seconds=sensor._STALE_AFTER_SECONDS / 5)]
                assert len(sensor._on_remove_callbacks) == 1

    # test_a_restore_with_nothing_usable_leaves_the_sensor_empty
    with monkeypatch.context() as mp:
        for state in [
            None,
            SimpleNamespace(state="unavailable", attributes={}),
            SimpleNamespace(state="n/a", attributes={}),
        ]:
            with mp.context() as mp:
                mp.setattr(sm, "async_track_time_interval", lambda *a: lambda: None)
                sensor, _ = _make("NimbusSolverQualityReportSensor", last_state=state)
                asyncio.run(sensor.async_added_to_hass())
                assert sensor.native_value is None and sensor._attrs == {}

    # test_a_daily_report_survives_a_restart_while_it_is_unavailable (#2891):
    # the lapsed state is empty, so the report is saved beside it. A plan is not.
    report = {"latest_date": "2026-12-26", "epr": 0.9}
    lost = SimpleNamespace(state="unavailable", attributes={})
    for name, (_id, _unit, daily, _group) in PUSH.items():
        with monkeypatch.context() as mp:
            c = Clock()
            mp.setattr(sm, "time", ModuleTime(c))
            mp.setattr(sm, "async_track_time_interval", lambda *a: lambda: None)
            before, _ = _make(name)
            before.update_from_solver(90.0, report)
            assert before.extra_restore_state_data is None  # its state is saved
            c.now += 10 * 60  # one plan late
            assert before.available is (daily or name == "NimbusFlexTelemetrySensor")
            c.now += 60
            saved = before.extra_restore_state_data
            assert (saved is not None) is daily
            after, _ = _make(name, last_state=lost, saved=saved)
            asyncio.run(after.async_added_to_hass())
            assert (after.native_value, after._attrs) == (
                (90.0, report) if daily else (None, {})
            )

    # test_a_failing_restore_never_blocks_setup
    with monkeypatch.context() as mp:
        mp.setattr(sm, "async_track_time_interval", lambda *a: lambda: None)
        sensor, _ = _make("NimbusFlexReportSensor")

        async def broken():
            raise RuntimeError("store unreadable")

        sensor.async_get_last_state = broken
        asyncio.run(sensor.async_added_to_hass())
        assert sensor.native_value is None

    # test_a_parent_sensor_hands_each_push_to_its_flattened_children
    with monkeypatch.context() as mp:
        for name, dispatch in [
            ("NimbusSolverQualityReportSensor", "dispatch_to_flattened_quality"),
            ("NimbusFlexSignalsSensor", "dispatch_to_flattened_flex"),
            ("NimbusFlexReportSensor", "dispatch_to_flattened_flex_report"),
            ("NimbusEfficiencyBacktestSensor", "dispatch_to_flattened_backtest"),
            ("NimbusCounterfactualSocSensor", "dispatch_to_flattened_counterfactual"),
            ("NimbusSolverBatteryForecastSensor", "dispatch_to_flattened"),
        ]:
            with mp.context() as mp:
                seen = []
                mp.setattr(
                    sm.sensor_flattened,
                    dispatch,
                    lambda children, attrs: seen.append((children, attrs)),  # noqa: B023
                )
                sensor, _ = _make(name)
                sensor.update_from_solver(1.0, {"a": 1})
                assert seen == []  # no children yet: nothing to hand on
                sensor._flattened_entities = ["child"]
                sensor.update_from_solver(1.0, {"a": 1})
                assert seen == [(["child"], {"a": 1})]

    # test_the_reports_keep_their_oversized_or_churning_fields_out_of_the_recorder: The recorder drops a state's whole attribute dict past 16 KB, and a
    assert sm.NimbusSolverQualityReportSensor._unrecorded_attributes == frozenset(
        {
            "j_ref_hourly",
            "j_ach_hourly",
            "j_star_hourly",
            "hourly_regret",
            "soc_discrepancy_hourly",
        }
    )
    assert sm.NimbusHealthReportSensor._unrecorded_attributes == frozenset(
        {"recent_errors", "recent_warnings", "subentry_status", "generated_at"}
    )
