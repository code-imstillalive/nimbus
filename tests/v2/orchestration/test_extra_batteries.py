"""From each battery-participant subentry to a battery the solver plans
(#467, #563, #1060, #1111) (#1837).

A participant's capacity, limits, efficiency and live SoC become its own
battery; one that cannot be built is skipped with a warning, never a
crash. While it is away it is gated for the next hour; a departure needs
both fields and binds to the first departure in the horizon; and a SoC
outside its own floor or ceiling is warned about once per excursion.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
import solver_shared as shared
import solver_writer as sw
from solver.elements import MIN_CHARGE_DISCHARGE_COST_SPREAD, PeriodGrid
from solver_inputs import extra_batteries as eb

EV = {
    "battery_participant_name": "ev",
    "battery_participant_capacity_kwh": 60.0,
    "battery_participant_soc_sensor": "sensor.ev_soc",
    "battery_participant_max_charge_kw": 11.0,
    "battery_participant_max_discharge_kw": 11.0,
    "battery_participant_min_soc_percent": 20.0,
    "battery_participant_max_soc_percent": 95.0,
    "battery_participant_efficiency_percent": 92.0,
}


@pytest.fixture
def site(monkeypatch):
    s = SimpleNamespace(states={}, subentries={})
    entry = SimpleNamespace(subentries=s.subentries)
    monkeypatch.setattr(
        shared.NATIVE,
        "hass",
        SimpleNamespace(
            config_entries=SimpleNamespace(async_entries=lambda domain: [entry]),
            states=SimpleNamespace(get=s.states.get),
        ),
    )
    monkeypatch.setattr(eb, "_BATTERY_PARTICIPANT_WARNED", set())

    def add(sid, data, kind="battery_participant"):
        s.subentries[sid] = SimpleNamespace(
            subentry_id=sid, subentry_type=kind, data=data
        )

    def state(eid, value):
        s.states[eid] = SimpleNamespace(entity_id=eid, state=value, attributes={})

    s.add, s.state = add, state
    return s


def _periods(start_hour, n, hours=1.0, tz=UTC):
    return PeriodGrid(
        np.full(n, hours), start=datetime(2026, 9, 8, start_hour, tzinfo=tz)
    )


def test_a_participant_becomes_its_own_battery(site):
    site.add("ev", EV)
    site.add("pool", {"load_sensor": "sensor.pool"}, kind="load")
    site.state("sensor.ev_soc", "55.0")
    (b,) = eb.build_extra_batteries()
    assert (b.name, b.capacity_kwh, b.max_charge_kw, b.max_discharge_kw) == (
        "ev",
        60.0,
        11.0,
        11.0,
    )
    assert (b.min_soc_kwh, b.max_soc_kwh, b.initial_soc_kwh) == pytest.approx(
        (12.0, 57.0, 33.0)
    )
    assert b.charge_efficiency == pytest.approx(0.92**0.5) == b.discharge_efficiency
    assert b.charge_cost + b.discharge_cost >= MIN_CHARGE_DISCHARGE_COST_SPREAD
    assert b.available and b.shared_charger_group is None


def test_a_live_charge_limit_and_a_shared_charger_carry_through(site):
    site.add(
        "ev",
        {
            **EV,
            "battery_participant_charge_limit_entity": "number.ev_limit",
            "battery_participant_shared_charger_group": "dc",
            "battery_participant_shared_charger_max_kw": 25.0,
        },
    )
    site.state("sensor.ev_soc", "55.0")
    site.state("number.ev_limit", "80.0")
    (b,) = eb.build_extra_batteries()
    assert b.max_soc_kwh == pytest.approx(48.0)
    assert (b.shared_charger_group, b.shared_charger_max_kw) == ("dc", 25.0)

    # test_a_charger_power_forecast_sets_the_limits_by_period (#2699): an entity
    # whose `forecast` says how much the car can charge or discharge in each
    # period (a charger-availability template: 25 kW on the DC charger, 11.52 kW on
    # an AC one, 0 when on neither) gives each direction's limit by period, in kW
    # whatever unit the entity uses; the forecast's last value holds past its end.
    start = datetime(2026, 9, 8, 18, tzinfo=UTC)

    def at(h):
        return (start + timedelta(hours=h)).isoformat()

    site.subentries.clear()
    site.states["number.ev_max_charge"] = SimpleNamespace(
        entity_id="number.ev_max_charge",
        state="25.0",
        attributes={
            "unit_of_measurement": "kW",
            "forecast": [
                {"time": at(0), "value": 25.0},
                {"time": at(1), "value": 11.52},
                {"time": at(2), "value": 0.0},
            ],
        },
    )
    site.states["number.ev_max_discharge"] = SimpleNamespace(
        entity_id="number.ev_max_discharge",
        state="25000",
        attributes={
            "unit_of_measurement": "W",
            "forecast": [
                {"time": at(0), "value": 25000.0},
                {"time": at(1), "value": 0.0},
            ],
        },
    )
    site.add(
        "ev",
        {
            **EV,
            "battery_participant_charge_power_forecast_entity": "number.ev_max_charge",
            "battery_participant_discharge_power_forecast_entity": (
                "number.ev_max_discharge"
            ),
        },
    )
    (b,) = eb.build_extra_batteries(_periods(18, 4))
    assert b.charge_limit_kw_by_period == pytest.approx((25.0, 11.52, 0.0, 0.0))
    assert b.discharge_limit_kw_by_period == pytest.approx((25.0, 0.0, 0.0, 0.0))
    assert b.available
    # an entity with no forecast holds its reading now for every period; one that
    # cannot be read leaves the limits as they were (the participant's own fields)
    site.states["number.ev_max_charge"] = SimpleNamespace(
        entity_id="number.ev_max_charge",
        state="11.52",
        attributes={"unit_of_measurement": "kW"},
    )
    del site.states["number.ev_max_discharge"]
    (b,) = eb.build_extra_batteries(_periods(18, 4))
    assert b.charge_limit_kw_by_period == pytest.approx((11.52,) * 4)
    assert b.discharge_limit_kw_by_period is None


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"battery_participant_capacity_kwh": None}, "missing capacity_kwh"),
        ({"battery_participant_soc_sensor": None}, "missing capacity_kwh"),
        ({"battery_participant_name": "home"}, "reserved"),
    ],
    ids=["no_capacity", "no_soc_sensor", "named_home"],
)
def test_a_participant_that_cannot_be_built_is_skipped_with_a_warning(
    site, caplog, change, reason
):
    site.add("ev", {**EV, **change})
    site.state("sensor.ev_soc", "55.0")
    with caplog.at_level(logging.WARNING):
        assert eb.build_extra_batteries() == []
    assert reason in caplog.text


def _departure(site, *, hour=8, pct=90.0, periods=None):
    data = dict(EV)
    if hour is not None:
        data["battery_participant_departure_hour"] = hour
    if pct is not None:
        data["battery_participant_must_have_soc_by_departure_percent"] = pct
    site.add("ev", data)
    site.state("sensor.ev_soc", "55.0")
    (b,) = eb.build_extra_batteries(periods)
    return b.must_have_soc_by_period_index, b.must_have_soc_kwh


def test_a_departure_binds_to_the_first_one_in_the_horizon(site):
    local = sw.LOCAL_TZ
    assert _departure(site, periods=_periods(6, 6, tz=local)) == (
        2,
        pytest.approx(54.0),
    )
    # A 96-hour horizon from 18:00 holds four 07:00s; the first binds.
    four_days = _periods(18, 96, tz=local)
    idx, _kwh = _departure(site, hour=7, periods=four_days)
    assert idx == 13
    assert _departure(site, hour=20, periods=_periods(6, 6, tz=local)) == (None, None)
    assert _departure(site, periods=None) == (None, None)


def test_a_departure_needs_both_fields_and_says_so_once(site, caplog):
    periods = _periods(6, 6, tz=sw.LOCAL_TZ)
    with caplog.at_level(logging.WARNING):
        assert _departure(site, pct=None, periods=periods) == (None, None)
        assert _departure(site, pct=None, periods=periods) == (None, None)
    assert caplog.text.count("only one of") == 1


def test_a_soc_outside_its_own_range_is_warned_once_per_excursion(site, caplog):
    site.add("ev", EV)
    readings = ["98.0", "98.0", "50.0", "98.0"]  # out, still out, back, out again
    logged = []
    for value in readings:
        site.state("sensor.ev_soc", value)
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            eb.build_extra_batteries()
        logged.append(
            {
                r.levelname
                for r in caplog.records
                if "configured floor/ceiling" in r.getMessage()
            }
        )
    assert logged == [{"WARNING"}, {"DEBUG"}, {"INFO"}, {"WARNING"}]


def test_an_away_participant_outside_its_range_is_not_warned_about(site, caplog):
    site.add(
        "ev", {**EV, "battery_participant_available_entity": "binary_sensor.ev_home"}
    )
    site.state("binary_sensor.ev_home", "off")
    site.state("sensor.ev_soc", "5.0")
    with caplog.at_level(logging.WARNING):
        eb.build_extra_batteries()
    assert "configured floor/ceiling" not in caplog.text

    # --- #2652: availability that follows the charger and the clock --------
    local = sw.LOCAL_TZ
    # 20:00 local, hourly: periods 2 to 9 start in tonight's 22:00-06:00.
    night = _periods(20, 30, tz=local)
    tonight = set(range(2, 10))

    def build(fields, periods=night, units=None, **states):
        site.subentries.clear()
        site.states.clear()
        site.add(
            "ev",
            {
                **EV,
                "battery_participant_available_entity": "binary_sensor.ev_home",
                **fields,
            },
        )
        site.state("sensor.ev_soc", "55.0")
        for entity_id, value in states.items():
            domain, _, name = entity_id.partition("__")
            site.state(f"{domain}.{name}", value)
        for entity_id, unit in (units or {}).items():
            site.states[entity_id].attributes["unit_of_measurement"] = unit
        (b,) = eb.build_extra_batteries(periods)
        return b

    # test_the_away_hour_is_a_setting_and_a_return_time_moves_it_out: with
    # none of the model's fields the gate is the old prefix, 1 hour unless
    # set, and a later "return by" wins; a past one does not.
    b = build({}, binary_sensor__ev_home="off")
    assert (b.available, b.unavailable_until_period_index) == (False, 1)
    assert b.charge_limit_kw_by_period is None
    b = build({"battery_participant_away_hours": 3}, binary_sensor__ev_home="off")
    assert b.unavailable_until_period_index == 3
    back = {"battery_participant_return_by_entity": "input_datetime.ev_back"}
    b = build(
        back,
        binary_sensor__ev_home="off",
        input_datetime__ev_back="2026-09-09 01:30:00",
    )
    assert b.unavailable_until_period_index == 6
    b = build(
        back,
        binary_sensor__ev_home="off",
        input_datetime__ev_back="2026-09-08 09:00:00",
    )
    assert b.unavailable_until_period_index == 1
    b = build(back, binary_sensor__ev_home="on", input_datetime__ev_back="unknown")
    assert b.available and b.unavailable_until_period_index is None
    b = build(back, periods=None, binary_sensor__ev_home="off")
    assert (b.available, b.unavailable_until_period_index) == (False, None)

    # test_a_car_on_its_second_charger_has_that_chargers_limits_until_swapped:
    # 7 kW charge-only for the 2 swap hours and through tonight's window,
    # then the better of the two chargers; off the shared charger meanwhile.
    second = {
        "battery_participant_second_charger_entity": "sensor.ac_status",
        "battery_participant_second_charger_states": "Charging, Connected",
        "battery_participant_second_charger_max_charge_kw": 7.0,
        "battery_participant_plugged_only_start": "22:00:00",
        "battery_participant_plugged_only_end": "06:00:00",
    }
    b = build(second, binary_sensor__ev_home="off", sensor__ac_status="connected")
    on_second = {0, 1} | tonight
    assert b.available and b.unavailable_until_period_index is None
    assert (b.max_charge_kw, b.max_discharge_kw) == (11.0, 11.0)
    assert b.off_shared_charger_period_indices == on_second
    for t in range(len(night.hours)):
        want = (7.0, 0.0) if t in on_second else (11.0, 11.0)
        assert (b.charge_limit_kw_by_period[t], b.discharge_limit_kw_by_period[t]) == (
            want
        )
    assert b.discharge_budgets is None
    # A stays-until time later than the swap hours keeps it there.
    b = build(
        {
            **second,
            "battery_participant_second_charger_swap_hours": 0.5,
            "battery_participant_second_charger_until_entity": "input_datetime.ac",
            "battery_participant_plugged_only_start": None,
        },
        binary_sensor__ev_home="off",
        sensor__ac_status="Charging",
        input_datetime__ac="2026-09-08 23:00:00",
    )
    assert b.off_shared_charger_period_indices == {0, 1, 2}
    # A second charger faster than the main one lifts the battery's ceiling.
    b = build(
        {**second, "battery_participant_second_charger_max_charge_kw": 22.0},
        binary_sensor__ev_home="on",
        sensor__ac_status="Faulted",
    )
    assert b.max_charge_kw == 22.0 and set(b.charge_limit_kw_by_period) == {11.0}
    assert b.off_shared_charger_period_indices is None

    # test_a_car_that_is_not_plugged_in_has_nothing_tonight: nothing for the
    # away hour and in the current or next window; later nights are free.
    b = build(second, binary_sensor__ev_home="off", sensor__ac_status="Available")
    for t in range(len(night.hours)):
        want = (0.0, 0.0) if t == 0 or t in tonight else (11.0, 11.0)
        assert (b.charge_limit_kw_by_period[t], b.discharge_limit_kw_by_period[t]) == (
            want
        )
    assert b.charge_limit_kw_by_period[26] == 11.0  # 22:00 the next night
    # No period context: the whole-solve gate, as before.
    b = build(second, periods=None, binary_sensor__ev_home="off")
    assert not b.available and b.charge_limit_kw_by_period is None

    # test_a_plugged_in_car_with_its_session_off_waits_the_away_hours
    session = {
        "battery_participant_session_entity": "switch.dc_charge",
        "battery_participant_away_hours": 2,
    }
    b = build(session, binary_sensor__ev_home="on", switch__dc_charge="off")
    assert b.available
    assert b.charge_limit_kw_by_period[:3] == (0.0, 0.0, 11.0)
    assert b.discharge_limit_kw_by_period[:3] == (0.0, 0.0, 11.0)
    b = build(session, binary_sensor__ev_home="on", switch__dc_charge="on")
    assert set(b.charge_limit_kw_by_period) == {11.0}

    # test_a_per_plug_budget_holds_what_is_left_until_a_real_replug: with
    # no replug interval the plan never assumes one, so what is left of this
    # plug-in is all the car discharges in the whole plan; spent (under
    # 0.1 kWh left), that is nothing.
    budget = {
        "battery_participant_session_budget_kwh": 4.8,
        "battery_participant_session_energy_entity": "sensor.dc_session",
        "battery_participant_plugged_only_start": "22:00",
        "battery_participant_plugged_only_end": "06:00",
    }
    everything = frozenset(range(len(night.hours)))
    b = build(budget, binary_sensor__ev_home="on", sensor__dc_session="1.8")
    assert b.discharge_budgets == ((everything, pytest.approx(3.0)),)
    assert set(b.discharge_limit_kw_by_period) == {11.0}
    b = build(budget, binary_sensor__ev_home="on", sensor__dc_session="unavailable")
    assert b.discharge_budgets == ((everything, 4.8),)  # unreadable: none used
    b = build(budget, binary_sensor__ev_home="on", sensor__dc_session="4.75")
    assert b.discharge_budgets is None
    assert set(b.discharge_limit_kw_by_period) == {0.0}
    assert set(b.charge_limit_kw_by_period) == {11.0}
    # A car that is away gets one fresh plug-in from when it is planned back.
    b = build(budget, binary_sensor__ev_home="off", sensor__dc_session="1.8")
    assert b.discharge_budgets == ((everything - {0}, 4.8),)

    # test_a_replug_interval_gives_one_budget_per_interval_never_open_power:
    # what is left covers the first hour and tonight's window; each later
    # hour gets one plug-in's budget at most. Spent, the first hour and
    # tonight discharge nothing and the later hours keep their one budget.
    hourly = {**budget, "battery_participant_session_replug_hours": 1}
    b = build(hourly, binary_sensor__ev_home="on", sensor__dc_session="1.8")
    first, *later = b.discharge_budgets
    assert first == ({0} | tonight, pytest.approx(3.0))
    assert [kwh for _periods_, kwh in later] == [4.8] * len(later)
    assert all(len(periods_) == 1 for periods_, _kwh in later)
    assert frozenset().union(*(p for p, _kwh in later)) == everything - first[0]
    b = build(hourly, binary_sensor__ev_home="on", sensor__dc_session="4.8")
    assert len(b.discharge_budgets) == len(later)
    for t in range(len(night.hours)):
        want = 0.0 if t == 0 or t in tonight else 11.0
        assert b.discharge_limit_kw_by_period[t] == want

    # test_an_ah_budget_is_converted_at_the_pack_voltage (Mark Purcell: the
    # car's limit is in Ah): 14.2 Ah at 338 V is 4.8 kWh, 7.1 Ah used leaves
    # half; a voltage sensor wins over the entered figure; with no voltage
    # there is no budget.
    amp_hours = {
        "battery_participant_session_budget_ah": 14.2,
        "battery_participant_session_budget_kwh": 99.0,  # the Ah figure wins
        "battery_participant_session_pack_voltage": 338.0,
        "battery_participant_session_energy_entity": "sensor.dc_ah",
    }
    ah = {"sensor.dc_ah": "Ah"}
    b = build(amp_hours, units=ah, binary_sensor__ev_home="on", sensor__dc_ah="7.1")
    ((_all, left),) = b.discharge_budgets
    assert left == pytest.approx(7.1 * 338.0 / 1000.0)
    b = build(
        {
            **amp_hours,
            "battery_participant_session_pack_voltage_entity": "sensor.pack_v",
        },
        units=ah,
        binary_sensor__ev_home="on",
        sensor__dc_ah="0",
        sensor__pack_v="352",
    )
    assert b.discharge_budgets[0][1] == pytest.approx(14.2 * 352.0 / 1000.0)
    no_volts = dict(amp_hours)
    del no_volts["battery_participant_session_pack_voltage"]
    b = build(no_volts, units=ah, binary_sensor__ev_home="on", sensor__dc_ah="7.1")
    assert b.discharge_budgets is None
    assert set(b.discharge_limit_kw_by_period) == {11.0}

    # test_which_car_is_on_a_shared_charger_is_the_installers_entity (Mark
    # Purcell: the charger says it is occupied, not by which car): the car is
    # on the charger only while the charger's entity and "this car is the
    # one" both say so, with or without the rest of the model.
    mine = {"battery_participant_charger_car_entity": "binary_sensor.is_this_car"}
    b = build(mine, binary_sensor__ev_home="on", binary_sensor__is_this_car="off")
    assert (b.available, b.unavailable_until_period_index) == (False, 1)
    b = build(mine, binary_sensor__ev_home="on", binary_sensor__is_this_car="on")
    assert b.available and b.unavailable_until_period_index is None
    b = build(mine, binary_sensor__ev_home="off", binary_sensor__is_this_car="on")
    assert not b.available
    b = build(
        {**mine, **session},
        binary_sensor__ev_home="on",
        binary_sensor__is_this_car="off",
        switch__dc_charge="on",
    )
    assert b.charge_limit_kw_by_period[:3] == (0.0, 0.0, 11.0)  # not plugged in

    # test_a_power_reading_above_a_threshold_says_running_or_on_it (Mark
    # Purcell: the second charger has only its power): by size, so a
    # negative reading counts; unreadable is a no.
    by_power = {
        "battery_participant_session_entity": "sensor.dc_power",
        "battery_participant_session_above": 0.5,
    }
    for reading, running in (("-3.2", True), ("0.2", False), ("unavailable", False)):
        b = build(by_power, binary_sensor__ev_home="on", sensor__dc_power=reading)
        assert (b.charge_limit_kw_by_period[0] == 11.0) is running, reading
    ac_power = {
        "battery_participant_second_charger_entity": "sensor.ac_power",
        "battery_participant_second_charger_above": 0,
        "battery_participant_second_charger_max_charge_kw": 7.0,
        "battery_participant_second_charger_car_entity": "binary_sensor.on_ac",
    }
    b = build(
        ac_power,
        binary_sensor__ev_home="off",
        sensor__ac_power="6.9",
        binary_sensor__on_ac="on",
    )
    assert b.off_shared_charger_period_indices == {0, 1}
    b = build(
        ac_power,
        binary_sensor__ev_home="off",
        sensor__ac_power="6.9",
        binary_sensor__on_ac="off",  # the other car is the one charging
    )
    assert b.off_shared_charger_period_indices is None
    assert b.charge_limit_kw_by_period[0] == 0.0

    # test_after_the_swap_hours_is_both_ways_or_discharge_only (Mark Purcell:
    # configurable until the default is confirmed): discharge only keeps
    # charging at the second charger's rate.
    b = build(
        {
            **ac_power,
            "battery_participant_second_charger_after_swap": "discharge_only",
        },
        binary_sensor__ev_home="off",
        sensor__ac_power="6.9",
        binary_sensor__on_ac="on",
    )
    assert (b.charge_limit_kw_by_period[2], b.discharge_limit_kw_by_period[2]) == (
        7.0,
        11.0,
    )
    b = build(
        {
            **ac_power,
            "battery_participant_second_charger_after_swap": "charge_and_discharge",
        },
        binary_sensor__ev_home="off",
        sensor__ac_power="6.9",
        binary_sensor__on_ac="on",
    )
    assert (b.charge_limit_kw_by_period[2], b.discharge_limit_kw_by_period[2]) == (
        11.0,
        11.0,
    )

    # test_the_window_is_the_current_or_the_next_one_only
    from datetime import datetime as _dt
    from datetime import time as _time

    from solver_inputs import ev_availability as ev

    def window(hour, start=_time(22), end=_time(6)):
        found = ev.plugged_only_window(_dt(2026, 9, 8, hour, tzinfo=local), start, end)
        return found and (found[0].day, found[0].hour, found[1].day, found[1].hour)

    assert window(3) == (7, 22, 8, 6)  # inside the one that began yesterday
    assert window(7) == (8, 22, 9, 6)
    assert window(23) == (8, 22, 9, 6)
    assert window(15, _time(9), _time(17)) == (8, 9, 8, 17)
    assert window(18, _time(9), _time(17)) == (9, 9, 9, 17)
    assert window(3, _time(22), None) is None
    assert window(3, _time(6), _time(6)) is None
    # test_a_time_of_day_alone_is_todays_and_a_wrong_value_says_nothing
    now = _dt(2026, 9, 8, 20, tzinfo=local)
    assert ev.parse_when("21:15", now) == _dt(2026, 9, 8, 21, 15, tzinfo=local)
    assert ev.parse_when("2026-09-09T01:30:00+00:00", now).utcoffset().seconds == 0
    assert ev.parse_when("unavailable", now) is None
    assert ev.parse_when(None, now) is None
    assert ev.parse_time("25:00") is None
    # A session counter in Wh is read as kWh.
    counter = SimpleNamespace(state="1800", attributes={"unit_of_measurement": "Wh"})
    wh = {
        "battery_participant_session_budget_kwh": 4.8,
        "battery_participant_session_energy_entity": "sensor.wh",
    }
    assert ev.read(wh, {"sensor.wh": counter}.get, now).session_discharged_kwh == (
        pytest.approx(1.8)
    )
    counter.state = "nan"
    assert ev.read(wh, {"sensor.wh": counter}.get, now).session_discharged_kwh is None
    assert ev.schedule(ev.Settings(11.0, 11.0), ev.Reading(True), []).charge_kw == ()
    assert ev.settings_from({"battery_participant_away_hours": "x"}).away_hours == 1.0
    assert not ev.model_configured({"battery_participant_away_hours": 3})


# --- what says a participant is here (22 Oct 2026) ---------------------------------------------


# --- a sleeping car's unreadable SoC (#1715) ---------------------------------------------------


@pytest.fixture
def car(site, monkeypatch):
    monkeypatch.setattr(eb, "_LAST_GOOD_SOC", {})
    monkeypatch.setattr(eb, "_SOC_UNREADABLE_WARNED", set())
    site.add("car", EV)

    def build(soc):
        if soc is None:
            site.states.pop("sensor.ev_soc", None)
        else:
            site.state("sensor.ev_soc", soc)
        return eb.build_extra_batteries()

    return build


def _held(caplog):
    return [r.getMessage() for r in caplog.records if "#1715" in r.getMessage()]


def test_an_unreadable_soc_holds_the_last_reading_never_the_floor(car, caplog):
    (awake,) = car("70")
    with caplog.at_level(logging.WARNING):
        (asleep,) = car("unavailable")
    assert awake.initial_soc_kwh == pytest.approx(42.0) == asleep.initial_soc_kwh
    (line,) = _held(caplog)
    assert "holding" in line
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        car("unavailable")
    assert _held(caplog) == []  # once per spell
    car("65")
    assert "car" not in eb._SOC_UNREADABLE_WARNED  # waking ends the spell


def test_with_nothing_to_hold_the_car_sits_out(car, caplog):
    for soc in ["unavailable", None]:
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert car(soc) == []
        assert soc is None or "leaving it out" in caplog.text


# --- a participant that can never move is built, and said once (#1067) ------------------------


def test_a_participant_with_no_power_limits_is_built_and_warned_about_once(
    site, caplog, monkeypatch
):
    monkeypatch.setattr(eb, "_IMMOBILE_PARTICIPANT_WARNED", set())
    stuck = {
        **EV,
        "battery_participant_max_charge_kw": 0.0,
        "battery_participant_max_discharge_kw": 0.0,
    }
    site.add("stuck", stuck)
    site.state("sensor.ev_soc", "55.0")
    for _ in range(2):
        with caplog.at_level(logging.WARNING):
            (b,) = eb.build_extra_batteries()  # still built: a warning, not a skip
    (line,) = [r.getMessage() for r in caplog.records if "#1067" in r.getMessage()]
    assert all(
        s in line for s in ("oracle", "j_star", "Set real", "remove the participant")
    )
    assert (b.max_charge_kw, b.max_discharge_kw) == (0.0, 0.0)


def test_a_one_directional_participant_is_not_warned_about(site, caplog, monkeypatch):
    for limits in [
        {"battery_participant_max_charge_kw": 0.0},  # discharge only: legitimate
        {"battery_participant_max_discharge_kw": 0.0},  # charge only: legitimate
    ]:
        caplog.clear()
        with monkeypatch.context() as mp:
            mp.setattr(eb, "_IMMOBILE_PARTICIPANT_WARNED", set())
            site.add("ev", {**EV, **limits})
            site.state("sensor.ev_soc", "55.0")
            with caplog.at_level(logging.WARNING):
                assert len(eb.build_extra_batteries()) == 1
            assert "#1067" not in caplog.text
