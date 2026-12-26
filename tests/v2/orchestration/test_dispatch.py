"""From a plan's first period to a real device command (#476, #484, #534,
#595, #741, #756) (#1837).

Each solve's period-0 decision for a controllable load is debounced into a
commanded state, persisted, and dispatched as the device's own domain
expects -- only on a real change, never more than the daily cap allows,
and never on a decision that has not held for the load's minimum hold.
Driven through `apply_commanded_state_guard()` with a real event loop on
its own thread and an in-memory store; the device calls are recorded.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import ClassVar

import load_run_state
import numpy as np
import pytest
import solver_shared as shared
import solver_writer as sw
import thermal_forecast
from solver_dispatch import guard

TZ = timezone(timedelta(hours=10))
T0 = datetime(2026, 9, 11, 0, 0, tzinfo=TZ)
STEP = timedelta(minutes=5)
ON, OFF = np.array([1.5, 1.5]), np.array([0.0, 0.0])


class Store:
    data: ClassVar[dict] = {}

    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, hass, version, key):
        self.key = key

    async def async_load(self):
        return self.data.get(self.key)

    async def async_save(self, data):
        self.data[self.key] = data


class Site:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        self.calls: list[tuple] = []
        self.failing: set[str] = set()
        self.states: dict = {}

        async def call(domain, service, data, **kw):
            if domain in self.failing:
                raise RuntimeError(f"{domain} failed")
            self.calls.append((domain, service, dict(data)))

        entry = SimpleNamespace(entry_id="hub", subentries={})
        self._entry = entry
        self.hass = SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda domain: [entry]),
            services=SimpleNamespace(async_call=call),
            states=SimpleNamespace(get=self.states.get),
            loop=self.loop,
        )

    def load(self, sid, device=None, **options):
        data = dict(options)
        if device:
            data["controllable_load_device_entity"] = device
        self._entry.subentries[sid] = SimpleNamespace(
            subentry_id=sid, subentry_type="controllable_load", data=data
        )

    def solve(self, now, *, sheddable=None, adequacy=None, hours=None, step=STEP):
        plan = SimpleNamespace(
            sheddable_loads=[
                SimpleNamespace(subentry_id=s, served_kw=kw)
                for s, kw in (sheddable or {}).items()
            ],
            adequacy_loads=[
                SimpleNamespace(subentry_id=s, power_kw=kw, shortfall_kwh=0.0)
                for s, kw in (adequacy or {}).items()
            ],
        )
        grid = [now + step * i for i in range(6)]
        sw.apply_commanded_state_guard(plan, now, grid, hours)

    def state(self, sid):
        store = load_run_state.LoadRunStateStore(
            store=Store(None, 1, "nimbus_load_hub_load_run_state")
        )
        return asyncio.run(store.async_read(sid))

    def seed(self, sid, **fields):
        store = load_run_state.LoadRunStateStore(
            store=Store(None, 1, "nimbus_load_hub_load_run_state")
        )
        asyncio.run(store.async_write(sid, load_run_state.LoadRunState(**fields)))

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        self.loop.close()


@pytest.fixture
def site(monkeypatch):
    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.Store = Store
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    monkeypatch.setattr(Store, "data", {})
    s = Site()
    monkeypatch.setattr(shared.NATIVE, "hass", s.hass)
    # A load's power sensor is the one it names: discovery is not tested here.
    monkeypatch.setattr(
        sw,
        "resolve_controllable_load_power_sensor",
        lambda d: d.get("controllable_load_power_sensor"),
    )
    # No recorder: the daily rate relearn falls back to its defaults.
    monkeypatch.setitem(sys.modules, "homeassistant.components.recorder", None)
    monkeypatch.setattr(guard, "_FLOOR_CROSSING_WARNED", set())
    yield s
    s.close()


@pytest.mark.parametrize(
    ("device", "options", "on_call", "off_call"),
    [
        ("switch.pump", {}, ("switch", "turn_on", {}), ("switch", "turn_off", {})),
        (
            "water_heater.hws",
            {},
            ("water_heater", "set_operation_mode", {"operation_mode": "performance"}),
            ("water_heater", "set_operation_mode", {"operation_mode": "eco"}),
        ),
        (
            "climate.ac",
            {"controllable_load_climate_on_hvac_mode": "cool"},
            ("climate", "set_hvac_mode", {"hvac_mode": "cool"}),
            ("climate", "set_hvac_mode", {"hvac_mode": "off"}),
        ),
    ],
    ids=["switch", "water_heater", "climate"],
)
def test_each_domain_is_commanded_its_own_way_and_off_needs_two_agreeing_solves(
    site, device, options, on_call, off_call
):
    site.load("s", device, controllable_load_min_hold_minutes=0, **options)
    site.solve(T0, sheddable={"s": ON})
    assert site.state("s").commanded_state is True
    assert site.calls == [(*on_call[:2], {"entity_id": device, **on_call[2]})]
    site.solve(T0 + STEP, adequacy={"s": OFF})
    assert len(site.calls) == 1  # one disagreeing solve is not yet a change
    site.solve(T0 + 2 * STEP, adequacy={"s": OFF})
    assert site.calls[-1] == (*off_call[:2], {"entity_id": device, **off_call[2]})
    assert site.state("s").commanded_state is False


def test_a_decision_that_flips_every_solve_never_reaches_the_device_until_it_holds(
    site,
):
    """#741: a heat pump stuck "about to start" all night. The decision
    alternated every 5-minute solve, so it never held for the 15-minute
    minimum and nothing was sent -- and once it settles, exactly one
    command goes out."""
    site.load("s", "water_heater.hws", controllable_load_min_hold_minutes=15)
    site.solve(T0, adequacy={"s": OFF})
    site.calls.clear()
    for i in range(24):
        site.solve(T0 + STEP * (i + 1), adequacy={"s": ON if i % 2 == 0 else OFF})
    assert site.calls == []
    assert site.state("s").commanded_state is False
    settle = T0 + STEP * 26
    for i in range(4):
        site.solve(settle + STEP * i, adequacy={"s": ON})
    assert site.calls == [
        (
            "water_heater",
            "set_operation_mode",
            {"entity_id": "water_heater.hws", "operation_mode": "performance"},
        )
    ]


def test_a_dip_inside_the_hold_window_does_not_turn_a_load_off_or_one_on_early(site):
    # test_a_dip_inside_the_hold_window_does_not_turn_a_load_off_or_one_on_early: #595: a jagged plan that dips for one period while the load is wanted
    site.load("on")
    site.load("off")
    hours = np.full(5, 5.0 / 60.0)
    later = np.array([0, 0, 0.65, 0.65, 0.65])
    site.solve(T0, adequacy={"on": np.full(5, 0.65), "off": later}, hours=hours)
    dip = np.array([0.0, 0.65, 0.0, 0.65, 0.0])
    site.solve(T0 + STEP, adequacy={"on": dip, "off": later}, hours=hours)
    assert site.state("on").commanded_state is True
    assert site.state("off").commanded_state is False

    # test_the_daily_activation_cap_stops_a_second_start
    site.load(
        "s",
        "switch.pump",
        controllable_load_max_activations_per_day=1,
        controllable_load_min_hold_minutes=0,
    )
    for i, kw in enumerate([ON, OFF, OFF, ON, ON]):
        site.solve(T0 + STEP * i, sheddable={"s": kw})
    assert [c[1] for c in site.calls].count("turn_on") == 1
    st = site.state("s")
    assert st.commanded_state is True and st.activations_today == 1
    # ...nor does a reminder get round it, however long the device stays off
    # (26 Dec 2026: 15 minutes later ON went out as a re-send, not counted).
    site.solve(T0 + timedelta(hours=1), sheddable={"s": ON})
    site.solve(T0 + timedelta(hours=2), sheddable={"s": ON})
    assert [c[1] for c in site.calls].count("turn_on") == 1
    # The next day the cap allows it: sent once, and counted.
    site.solve(T0 + timedelta(days=1), sheddable={"s": ON})
    site.solve(T0 + timedelta(days=1) + STEP, sheddable={"s": ON})
    assert [c[1] for c in site.calls].count("turn_on") == 2
    assert site.state("s").activations_today == 1


@pytest.mark.parametrize(
    ("device", "options", "warns"),
    [
        (None, {}, None),
        ("climate.ac", {}, None),  # no mode configured: never guessed
        ("fan.circulator", {}, "unsupported domain"),
    ],
)
def test_a_load_nimbus_cannot_command_is_still_decided_but_nothing_is_sent(
    site, caplog, device, options, warns
):
    site.load("s", device, **options)
    with caplog.at_level(logging.WARNING):
        site.solve(T0, sheddable={"s": ON})
    assert site.calls == []
    assert site.state("s").commanded_state is True
    if warns:
        assert warns in caplog.text


def test_a_failing_device_does_not_stop_the_others(site, monkeypatch, caplog):
    # test_a_failing_device_does_not_stop_the_others
    site.load("bad", "switch.bad")
    site.load("good", "switch.good")
    site.failing = {"switch"}
    site.solve(T0, sheddable={"bad": ON, "good": ON})
    assert site.state("bad").commanded_state and site.state("good").commanded_state

    # test_a_reading_taken_while_heating_or_settling_never_becomes_the_anchor
    for seed, live, kw, anchor, first in [
        ({}, 55.2, 0.0, 55.2, 55.2 - 0.25),  # settled: the reading is the anchor
        (
            {"currently_on": True, "last_idle_temperature": 50.0},
            40.0,
            3.7,
            50.0,
            50.0 + 14.8,
        ),
        (
            {
                "off_since": (T0 + timedelta(hours=8, minutes=-1)).timestamp(),
                "last_idle_temperature": 50.0,
            },
            39.0,
            0.0,
            50.0,
            49.75,
        ),  # stopped a minute ago: still settling
    ]:
        _heater(site, live, seed=seed)
        st = _forecast(site, kw)
        assert st.last_idle_temperature == anchor
        assert st.temperature_forecast[0]["value"] == pytest.approx(first, abs=0.01)

    # test_the_forecast_never_heats_past_the_tanks_ceiling
    for live, attrs, done_when, first, last in [
        (58.0, {"temperature": 60.0}, None, 60.0, 60.0),  # its own setpoint
        (58.0, {}, None, 58.0 + 14.8, None),  # nothing to cap at
        (45.0, {"temperature": 45.0, "max_temp": 65.0}, None, 45.0 + 14.8, 65.0),
        (58.0, {}, ">= 60", 60.0, 60.0),  # the done condition's threshold
    ]:
        _heater(site, live, done_when=done_when, **attrs)
        st = _forecast(site, 3.7)
        assert st.temperature_forecast[0]["value"] == pytest.approx(first, abs=0.01)
        if last is not None:
            assert st.temperature_forecast[-1]["value"] == last

    # test_the_rates_are_relearned_once_a_day_and_fall_back_without_a_recorder
    for seed, source, rate in [
        ({"thermal_rates_learned_day_key": ""}, "fallback", None),
        ({"thermal_rates_source": ""}, "fallback", None),  # stamped by an older learner
        ({"thermal_heating_rate_c_per_kwh": 1.2}, "learned", 1.2),
    ]:
        _heater(site, 55.0, seed=seed)
        st = _forecast(site, 0.0)
        assert st.thermal_rates_source == source
        assert st.thermal_rates_learned_day_key == "2026-09-11"
        expect = (
            thermal_forecast.DEFAULT_HEATING_RATE_C_PER_KWH if rate is None else rate
        )
        assert st.thermal_heating_rate_c_per_kwh == expect

    # test_a_recorder_that_fails_mid_fetch_falls_back_like_no_recorder
    caplog.clear()
    with monkeypatch.context() as mp:

        class Broken:
            async def async_add_executor_job(self, *_args):
                raise RuntimeError("recorder gone")

        recorder = types.ModuleType("homeassistant.components.recorder")
        recorder.get_instance = lambda _hass: Broken()
        recorder.history = SimpleNamespace(state_changes_during_period=None)
        mp.setitem(sys.modules, "homeassistant.components.recorder", recorder)
        _heater(site, 55.0, seed={"thermal_rates_learned_day_key": ""})
        with caplog.at_level(logging.DEBUG, logger=shared._LOGGER.name):
            st = _forecast(site, 0.0)
        assert st.thermal_rates_source == "fallback"
        assert st.thermal_heating_rate_c_per_kwh == (
            thermal_forecast.DEFAULT_HEATING_RATE_C_PER_KWH
        )
        assert "thermal history fetch failed for water_heater.hws/sensor.hws_power" in (
            caplog.text
        )


# --- the water heater's own temperature forecast ------------------------------------------

HALF_HOUR = timedelta(minutes=30)
LEARNED = {
    "thermal_rates_learned_day_key": "2026-09-11",
    "thermal_heating_rate_c_per_kwh": 8.0,
    "thermal_idle_decay_c_per_hour": 0.5,
    "thermal_rates_source": "learned",
}


def _heater(site, live, *, seed=None, done_when=None, **attrs):
    data = {
        "deferrable_done_entity": "water_heater.hws",
        "controllable_load_power_sensor": "sensor.hws_power",
        "deferrable_max_power_kw": 3.7,
    }
    if done_when:
        data["deferrable_done_when"] = done_when
    site.load("hws", **data)
    site.seed("hws", **{**LEARNED, **(seed or {})})
    site.states["water_heater.hws"] = SimpleNamespace(
        state="eco", attributes={"current_temperature": live, **attrs}
    )


def _forecast(site, kw, *, step=HALF_HOUR, n=4):
    site.solve(
        T0 + timedelta(hours=8),
        adequacy={"hws": np.full(n, kw) if np.isscalar(kw) else kw},
        hours=np.full(n, step / timedelta(hours=1)),
        step=step,
    )
    return site.state("hws")


def test_a_tank_forecast_to_reach_its_floor_says_when_and_warns_once_a_day(
    site, caplog
):
    _heater(site, 45.4, min_temp=45.0)
    with caplog.at_level(logging.WARNING):
        st = _forecast(site, 0.0)
        _forecast(site, 0.0)
    assert st.floor_crossing_forecast_time is not None
    assert st.floor_crossing_forecast_temperature <= 45.0
    assert caplog.text.count("hardware floor") == 1
    _heater(site, 55.0, min_temp=45.0)
    assert _forecast(site, 0.0).floor_crossing_forecast_time is None


# --- each load's own published plan ------------------------------------------------------------


def test_each_load_publishes_its_plan_and_what_it_costs(site, monkeypatch, caplog):
    # test_each_load_publishes_its_plan_and_what_it_costs
    site.load("hws", deferrable_target_kwh=5.0)
    site.load("pump", sheddable_nominal_kw=1.5)
    hws = SimpleNamespace(
        subentry_id="hws",
        power_kw=np.array([2.0, 2.0, 0.0, 0.0]),
        shortfall_kwh=0.3,
        marginal_cost=21.891646007035034,
        profit_horizon=3.140159265358979,
    )
    pump = SimpleNamespace(subentry_id="pump", served_kw=np.array([1.5, 0.8, 1.5, 1.5]))
    plan = SimpleNamespace(sheddable_loads=[pump], adequacy_loads=[hws])
    grid = [T0 + HALF_HOUR * i for i in range(4)]
    sw.apply_commanded_state_guard(
        plan,
        T0,
        grid,
        np.full(4, 0.5),
        tariff_attributed_cost_by_subentry={"hws": 21.891646007035034},
    )
    st = site.state("hws")
    assert [p["value"] for p in st.plan_forecast] == [2.0, 2.0, 0.0, 0.0]
    assert st.plan_forecast[0]["time"] == grid[0].isoformat()
    assert [p["value"] for p in st.plan_delivered_kwh_forecast] == pytest.approx(
        [1.0, 2.0, 2.0, 2.0]
    )
    assert (st.plan_target_kwh, st.plan_shortfall_kwh) == (5.0, 0.3)
    assert (st.plan_marginal_cost, st.plan_profit_horizon) == (21.8916, 3.1402)
    assert st.plan_tariff_attributed_cost == 21.8916 and st.plan_nominal_kw is None
    shed = site.state("pump")
    assert shed.plan_forecast[1]["value"] == 0.8 and shed.plan_nominal_kw == 1.5
    assert shed.plan_target_kwh is None and shed.plan_tariff_attributed_cost is None

    # test_a_plan_load_whose_subentry_is_gone_is_still_decided_but_not_sent
    site.solve(T0, sheddable={"gone": ON})
    assert site.state("gone").commanded_state is True and site.calls == []

    # --- a failure is reported, and costs no more than it must (#1019) ---------------------------
    # test_a_load_that_fails_costs_only_itself_and_says_so
    caplog.clear()
    with monkeypatch.context() as mp:
        site.load("bad", "switch.bad")
        site.load("good", "switch.good")
        real = sw._resolve_controllable_load_tuning

        def tuning(data, subentry):
            if subentry.subentry_id == "bad":
                raise RuntimeError("one load's config could not be read")
            return real(data, subentry)

        mp.setattr(sw, "_resolve_controllable_load_tuning", tuning)
        with caplog.at_level(logging.WARNING):
            site.solve(T0, sheddable={"bad": ON, "good": ON})
        assert [c[2]["entity_id"] for c in site.calls] == ["switch.good"]
        assert "'bad'" in caplog.text and "NOT commanded" in caplog.text


def test_a_failure_of_the_whole_cycle_is_a_warning_never_an_exception(site, caplog):
    def broken(domain):
        raise RuntimeError("config entries unavailable")

    site.hass.config_entries = SimpleNamespace(async_entries=broken)
    site.load("s", "switch.pump")
    with caplog.at_level(logging.WARNING):
        site.solve(T0, sheddable={"s": ON})  # does not raise
    assert site.calls == []
    assert "NOT commanded" in caplog.text


# --- a device that will not follow, once the day's re-sends are spent (#875) ------------------


def test_a_device_still_disobeying_after_the_days_resends_is_warned_about_once(
    site, monkeypatch, caplog
):
    # test_a_device_still_disobeying_after_the_days_resends_is_warned_about_once: Commanded on five hours ago, measured off ever since, and today's
    caplog.clear()
    with monkeypatch.context() as mp:
        mp.setattr(guard, "_REAFFIRM_CAP_WARNED", set())
        site.load("hws", "water_heater.hws")
        now = T0 + timedelta(hours=10)
        day = now.strftime("%Y-%m-%d")
        site.seed(
            "hws",
            commanded_state=True,
            commanded_since=now.timestamp() - 5 * 3600,
            currently_on=False,
            off_since=now.timestamp() - 4 * 3600,
            day_key=day,
            reaffirms_today=load_run_state.DEFAULT_MAX_REAFFIRMS_PER_DAY,
            reaffirms_today_day_key=day,
        )
        with caplog.at_level(logging.WARNING):
            site.solve(now, sheddable={"hws": ON})
            site.solve(now + STEP, sheddable={"hws": ON})
        assert site.calls == []
        warned = [r for r in caplog.records if "re-send cap" in r.getMessage()]
        assert len(warned) == 1 and "'hws'" in warned[0].getMessage()

    # test_a_device_already_set_as_commanded_is_not_resent: #2297, a heat pump
    # whose mode already reads `performance` (the ON Nimbus sent) but draws no
    # power is not running for its own reasons. Re-sending the same mode cannot
    # change that and spent the day's 20 re-sends; it is reported once instead,
    # and no re-send is counted.
    caplog.clear()
    site.calls.clear()
    with monkeypatch.context() as mp:
        mp.setattr(guard, "_REAFFIRM_CAP_WARNED", set())
        mp.setattr(guard, "_APPLIED_NOT_RUNNING_WARNED", set(), raising=False)
        site.load("hws", "water_heater.hws")
        now = T0 + timedelta(hours=10)
        day = now.strftime("%Y-%m-%d")
        site.seed(
            "hws",
            commanded_state=True,
            commanded_since=now.timestamp() - 5 * 3600,
            currently_on=False,
            off_since=now.timestamp() - 4 * 3600,
            day_key=day,
        )
        site.states["water_heater.hws"] = SimpleNamespace(
            state="performance", attributes={"operation_mode": "performance"}
        )
        with caplog.at_level(logging.WARNING):
            site.solve(now, sheddable={"hws": ON})
            site.solve(now + STEP, sheddable={"hws": ON})
        assert site.calls == []
        assert site.state("hws").reaffirms_today == 0
        said = [r for r in caplog.records if "set as commanded" in r.getMessage()]
        assert len(said) == 1 and "'hws'" in said[0].getMessage()
        site.states.pop("water_heater.hws")

    # test_a_thermal_load_samples_and_learns_its_own_rates: #873: the idle sampler and the rate fitter run for every load kind;
    from solver.network import ThermalLoadPlan

    site.load(
        "hws",
        deferrable_done_entity="water_heater.hws",
        controllable_load_power_sensor="sensor.hws_power",
        controllable_load_kind="thermal",
    )
    site.seed("hws", thermal_rates_learned_day_key="")
    site.states["water_heater.hws"] = SimpleNamespace(
        state="eco", attributes={"current_temperature": 55.2}
    )
    now = T0 + timedelta(hours=8)
    plan = SimpleNamespace(
        sheddable_loads=[],
        adequacy_loads=[],
        thermal_loads=[
            ThermalLoadPlan(
                name="hws",
                subentry_id="hws",
                power_kw=np.zeros(4),
                temperature_c=np.full(4, 55.0),
            )
        ],
    )
    sw.apply_commanded_state_guard(
        plan, now, [now + HALF_HOUR * i for i in range(4)], np.full(4, 0.5)
    )
    st = site.state("hws")
    assert st.last_idle_temperature == pytest.approx(55.2)
    assert st.thermal_rates_learned_day_key == "2026-09-11"
    assert (
        st.thermal_rates_source == "fallback"
    )  # no recorder here: the defaults, stamped

    # test_the_rates_are_learned_from_the_recorder_and_the_weather: The recorder path end to end: the tank's readings and its power
    with monkeypatch.context() as mp:
        now = T0 + timedelta(hours=8)
        temps, powers, ambient = _tank_history(now)
        junk_t = temps[0][0] - timedelta(minutes=1)
        history = {
            "water_heater.hws": [
                *[_row(t, "eco", current_temperature=v) for t, v in reversed(temps)],
                _row(junk_t, "eco", current_temperature=None),
                _row(junk_t, "eco", current_temperature="n/a"),
            ],
            "sensor.hws_power": [
                *[_row(t, str(kw * 1000), unit_of_measurement="W") for t, kw in powers],
                _row(junk_t, "unavailable", unit_of_measurement="W"),
                _row(junk_t, "9", unit_of_measurement="A"),
            ],
            "weather.home": [
                *[_row(t, "sunny", temperature=v) for t, v in ambient],
                _row(junk_t, "sunny", temperature=None),
                _row(junk_t, "sunny", temperature="n/a"),
            ],
        }
        _recorder(mp, history)
        asked = []

        async def forecast(_hass, entity_id):
            asked.append(entity_id)
            return [
                {
                    "datetime": (now + timedelta(hours=1)).isoformat(),
                    "temperature": 18.0,
                },
                {"datetime": None, "temperature": 18.0},
                "not a forecast",
            ]

        # Awaited on the loop, never the blocking executor-side fetch (HACS
        # review, hacs/default#12099, 2 Nov 2026: that froze HA 15 s a solve).
        mp.setattr(guard, "async_hourly_forecast", forecast)
        mp.setattr(sw, "_fetch_weather_hourly_forecast", None)
        _heater(site, 55.0, seed={"thermal_rates_learned_day_key": ""})
        plan = SimpleNamespace(
            sheddable_loads=[],
            adequacy_loads=[
                SimpleNamespace(
                    subentry_id="hws", power_kw=np.zeros(4), shortfall_kwh=0.0
                )
            ],
        )
        sw.apply_commanded_state_guard(
            plan,
            now,
            [now + HALF_HOUR * i for i in range(4)],
            np.full(4, 0.5),
            cfg={"solver_weather_forecast_sensor": "weather.home"},
        )
        expected = thermal_forecast.learn_thermal_rates(
            [(t, v, kw) for (t, v), (_t, kw) in zip(temps, powers, strict=True)],
            on_threshold_kw=load_run_state.DEFAULT_ON_THRESHOLD_KW,
            ambient_history=ambient,
        )
        assert expected.is_learned and expected.loss_coeff_per_h is not None
        st = site.state("hws")
        assert st.thermal_rates_source == "learned"
        assert st.thermal_heating_rate_c_per_kwh == pytest.approx(
            expected.heating_rate_c_per_kwh
        )
        assert st.thermal_idle_decay_c_per_hour == pytest.approx(
            expected.idle_decay_c_per_hour
        )
        assert st.thermal_loss_coeff_per_h == pytest.approx(expected.loss_coeff_per_h)
        assert asked == ["weather.home"]

    # test_a_failed_weather_history_read_learns_without_ambient
    caplog.clear()
    with monkeypatch.context() as mp:
        now = T0 + timedelta(hours=8)
        temps, powers, _ambient = _tank_history(now)
        history = {
            "water_heater.hws": [
                _row(t, "eco", current_temperature=v) for t, v in temps
            ],
            "sensor.hws_power": [_row(t, str(kw)) for t, kw in powers],
        }

        class Instance:
            async def async_add_executor_job(self, fn, *args):
                if args[3] == "weather.home":
                    raise RuntimeError("recorder gone")
                return fn(*args)

        def changes(_hass, _start, _end, entity_id, _no_attributes):
            return {entity_id: list(history.get(entity_id, []))}

        recorder = types.ModuleType("homeassistant.components.recorder")
        recorder.get_instance = lambda _hass: Instance()
        recorder.history = SimpleNamespace(state_changes_during_period=changes)
        mp.setitem(sys.modules, "homeassistant.components.recorder", recorder)

        async def no_forecast(_hass, _entity_id):
            return None

        mp.setattr(guard, "async_hourly_forecast", no_forecast)
        _heater(site, 55.0, seed={"thermal_rates_learned_day_key": ""})
        plan = SimpleNamespace(
            sheddable_loads=[],
            adequacy_loads=[
                SimpleNamespace(
                    subentry_id="hws", power_kw=np.zeros(4), shortfall_kwh=0.0
                )
            ],
        )
        with caplog.at_level(logging.DEBUG, logger=shared._LOGGER.name):
            sw.apply_commanded_state_guard(
                plan,
                now,
                [now + HALF_HOUR * i for i in range(4)],
                np.full(4, 0.5),
                cfg={"solver_weather_forecast_sensor": "weather.home"},
            )
        st = site.state("hws")
        assert st.thermal_rates_source == "learned"
        assert st.thermal_loss_coeff_per_h is None
        assert "ambient history fetch failed for weather.home" in caplog.text

    # test_an_unreadable_ceiling_floor_and_done_condition_cap_nothing: max_temp, min_temp and done_when all unreadable: no ceiling, no floor,
    _heater(site, 58.0, done_when="hot enough", max_temp="n/a", min_temp="n/a")
    st = _forecast(site, 3.7)
    assert st.temperature_forecast[0]["value"] == pytest.approx(58.0 + 14.8, abs=0.01)
    assert st.floor_crossing_forecast_time is None

    # test_a_plan_that_wants_on_only_after_the_hold_window_lets_the_load_go_off: #595's look-ahead is bounded by the hold: an ON beyond it is a new
    site.load("s", "switch.pump", controllable_load_min_hold_minutes=10)
    hours = np.full(5, 5.0 / 60.0)
    for i in range(4):
        site.solve(T0 + STEP * i, adequacy={"s": np.full(5, 0.65)}, hours=hours)
    assert site.state("s").commanded_state is True
    late = np.array([0.0, 0.0, 0.0, 0.65, 0.65])
    for i in range(4, 9):
        site.solve(T0 + STEP * i, adequacy={"s": late}, hours=hours)
    assert site.state("s").commanded_state is False
    assert site.calls[-1] == ("switch", "turn_off", {"entity_id": "switch.pump"})


# --- the paths the coverage-by-risk map found untested (#1837) ---------------------------------


def _recorder(monkeypatch, history):
    """A recorder that answers from `history`, {entity_id: [state, ...]}."""

    class Instance:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    def changes(_hass, _start, _end, entity_id, _no_attributes):
        return {entity_id: list(history.get(entity_id, []))}

    recorder = types.ModuleType("homeassistant.components.recorder")
    recorder.get_instance = lambda _hass: Instance()
    recorder.history = SimpleNamespace(state_changes_during_period=changes)
    monkeypatch.setitem(sys.modules, "homeassistant.components.recorder", recorder)


def _tank_history(now):
    """Three days of a tank: idle at 0.5 C/h, one 2 h run at 3.7 kW and
    2 C/kWh, readings every half hour, ambient every hour."""
    temps, powers, ambient = [], [], []
    temp = 60.0
    t = now - timedelta(hours=60)
    while t < now - timedelta(hours=1):
        heating = now - timedelta(hours=50) <= t < now - timedelta(hours=48)
        kw = 3.7 if heating else 0.0
        temps.append((t, temp))
        powers.append((t, kw))
        temp += 3.7 * 0.5 * 2.0 if heating else -0.25
        t += HALF_HOUR
    t = now - timedelta(hours=60)
    while t < now - timedelta(hours=1):
        ambient.append((t, 20.0 + (t.hour % 6)))
        t += timedelta(hours=1)
    return temps, powers, ambient


def _row(t, state="", **attributes):
    return SimpleNamespace(state=state, attributes=attributes, last_changed=t)


def test_a_failed_off_is_recorded_so_it_is_sent_again(site, caplog):
    site.load("s", "switch.pump", controllable_load_min_hold_minutes=0)
    site.solve(T0, sheddable={"s": ON})
    site.failing = {"switch"}
    with caplog.at_level(logging.WARNING):
        site.solve(T0 + STEP, sheddable={"s": OFF})
        site.solve(T0 + 2 * STEP, sheddable={"s": OFF})
    st = site.state("s")
    assert st.commanded_state is False and st.last_dispatch_failed is True
    assert "dispatch OFF failed for controllable load 's'" in caplog.text
    site.failing = set()
    site.solve(T0 + 3 * STEP, sheddable={"s": OFF})
    assert site.calls[-1] == ("switch", "turn_off", {"entity_id": "switch.pump"})
    assert site.state("s").last_dispatch_failed is False


def test_a_failed_resend_is_recorded_and_warned(site, caplog):
    site.load("s", "switch.pump")
    site.seed(
        "s",
        commanded_state=True,
        commanded_since=T0.timestamp() - 3600,
        last_dispatch_failed=True,
    )
    site.failing = {"switch"}
    with caplog.at_level(logging.WARNING):
        site.solve(T0, sheddable={"s": ON})
    st = site.state("s")
    assert st.commanded_state is True and st.last_dispatch_failed is True
    assert "re-send failed for controllable load 's' (switch.pump)" in caplog.text

    # test_a_first_on_that_fails_is_counted_when_it_goes_out (26 Dec 2026)
    site.load("f", "switch.fan")
    site.solve(T0, sheddable={"f": ON})
    site.solve(T0 + STEP, sheddable={"f": ON})
    st = site.state("f")
    assert st.commanded_state is True and st.activations_today == 0
    site.failing = set()
    site.solve(T0 + 2 * STEP, sheddable={"f": ON})
    st = site.state("f")
    assert st.activations_today == 1 and st.last_dispatch_failed is False


def test_with_no_hub_entry_nothing_is_decided_or_sent(site, monkeypatch):
    site.load("s", "switch.pump")
    monkeypatch.setattr(site.hass.config_entries, "async_entries", lambda _d: [])
    site.solve(T0, sheddable={"s": ON})
    assert site.calls == []
    assert site.state("s") == load_run_state.LoadRunState()
