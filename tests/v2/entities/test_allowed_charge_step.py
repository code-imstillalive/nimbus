"""The allowed-charge value: a fall is published at once, a rise in steps of 0.2 kW.

A tester, 26 Nov 2026: the value (rounded to 0.01 kW) changed on almost every
meter tick, and the dispatch woke on each change. The figure is rounded down to
0.1 kW and a rise waits until it reaches 0.2 kW, while a fall (less headroom under the site limit) is
published at once, so the value never shows more headroom than is real; so the dispatch (which only acts
on a 0.5 kW change) wakes far less often. Since 27 Dec 2026 (a tester: 2 million
rows in the database) the meters' own readings are written with the figure, not on
every tick.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest

from custom_components.nimbus_load import site_limit


def test_any_fall_is_published_at_once():
    assert site_limit.stepped_allowed_kw(12.0, 11.93) == 11.9
    assert site_limit.stepped_allowed_kw(12.0, 11.996) == 12.0  # rounds to the same
    # Rounded down at every step, never up, and no step lost to floating point.
    for tenths in range(500):
        assert site_limit.stepped_allowed_kw(None, tenths / 10) == tenths / 10
        assert site_limit.stepped_allowed_kw(None, tenths / 10 + 0.09) == tenths / 10


def test_a_rise_waits_for_a_step_and_then_takes_the_new_value():
    assert site_limit.stepped_allowed_kw(12.0, 12.04) == 12.0  # a small rise
    assert site_limit.stepped_allowed_kw(12.0, 12.19) == 12.0
    assert site_limit.stepped_allowed_kw(12.0, 12.2) == 12.2
    assert site_limit.stepped_allowed_kw(12.0, 9.456) == 9.4  # a kettle on


def test_no_previous_value_or_no_reading():
    assert site_limit.stepped_allowed_kw(None, 7.123) == 7.1
    assert site_limit.stepped_allowed_kw(12.0, None) is None

    # the_sensor_counts_a_discharge_and_holds_through_a_dropout
    with pytest.MonkeyPatch.context() as mp:
        _the_sensor_counts_a_discharge_and_holds_through_a_dropout(mp)


def test_a_stale_battery_reading_beside_a_fresh_meter_cuts_nothing():
    """nimbus-issues #41: 21 Dec 11:31:40 on the reference household's site,
    limit 44 kW, charging about 38. The grid meter read 42.6 kW while the
    battery reading was still -14.8 kW (charging 14.8), so the old sum gave
    1.4 kW and a dispatch following it cut the charge. Mark Purcell's design:
    the measured house load where there is one, the grid meter as the
    backstop, and without a house meter only a settled pair of readings."""

    def allowance(**kw):
        args = {
            "limit_kw": 44.0,
            "importing_kw": 42.6,
            "charging_kw": 14.8,
            "house_kw": 5.9,
            "outside_kw": 0.0,
            "previous": 39.3,
            "pair_gap_s": 8.0,
            "unsettled_for_s": 8.0,
        }
        args.update(kw)
        return site_limit.allowance_kw(**args)

    # The old sum: the false low this replaces.
    assert site_limit.allowed_charge_kw(
        44.0, 42.6, 14.8, battery_positive_is_charge=True
    ) == pytest.approx(16.2)
    # House meter: 44 - 5.9, so no cut; a fall below the last value is
    # published at once, as before.
    value, source = allowance()
    assert (value, source) == (38.1, "house meter")
    # A car charging outside the house meter takes its share.
    assert allowance(outside_kw=10.0)[0] == pytest.approx(28.1)
    # Backstop: import over the limit cuts at once by the excess, whatever
    # the house sum says (charging 38, import 46.5: 2.5 over).
    assert allowance(importing_kw=46.5, charging_kw=38.0) == (
        35.5,
        "grid meter over the limit",
    )
    # No house meter: an unpaired grid/battery pair holds the last value ...
    held = allowance(house_kw=None)
    assert held[0] == 39.3 and held[1].startswith("grid and battery (held")
    # ... a settled pair is published ...
    assert allowance(house_kw=None, pair_gap_s=0.1, charging_kw=37.7)[0] == (
        pytest.approx(39.1)
    )
    # ... after 30 s without a pair the sum is published anyway ...
    assert allowance(house_kw=None, unsettled_for_s=30.0)[0] == pytest.approx(16.2)
    # ... and over the limit it cuts at once, paired or not.
    assert allowance(house_kw=None, importing_kw=46.5, charging_kw=38.0)[0] == 35.5
    # Off and missing readings: no number, never a guessed 0.
    assert allowance(limit_kw=0.0)[0] is None
    assert allowance(importing_kw=None)[0] is None
    assert allowance(house_kw=None, charging_kw=None)[0] is None

    # steady_solar_counts_towards_the_charge
    # A tester, 31 Dec 2026: limit 32, house 1.8, solar 21.1 and a 36 kW charge,
    # held at 30.2 although the grid gave under 17.
    tester = {
        "limit_kw": 32.0,
        "house_kw": 1.8,
        "importing_kw": 10.8,
        "charging_kw": 30.1,
        "previous": None,
    }
    assert allowance(**tester) == (30.2, "house meter")
    room = site_limit.SolarRoom()
    for second in range(0, 300, 10):
        assert room.kw(second, 21.1) == 0.0  # not yet five minutes of it
    counted = room.kw(300, 21.1)
    assert counted == pytest.approx(10.55)
    value, source = allowance(**tester, solar_room_kw=counted)
    assert (value, source) == (40.7, "house meter and solar")
    # The grid meter still cuts at once, solar or not.
    over = {**tester, "importing_kw": 34.0, "charging_kw": 36.0}
    assert allowance(**over, solar_room_kw=counted)[0] == 34.0
    # A cloud counts at once, and for five minutes after it has gone.
    assert room.kw(310, 4.0) == 2.0
    assert [room.kw(t, 21.1) for t in range(320, 611, 10)] == [2.0] * 30
    assert room.kw(620, 21.1) == pytest.approx(10.55)
    # A short dropout keeps the figure; over a minute of it counts none, and
    # five new minutes are needed.
    assert room.kw(670, None) == pytest.approx(10.55)
    assert room.kw(690, None) == 0.0
    assert room.kw(700, 21.1) == room.kw(720, 21.1) == 0.0


def _the_sensor_counts_a_discharge_and_holds_through_a_dropout(monkeypatch):
    """26 Dec 2026. Discharging 10 kW at 20 kW import against 44 allows 14,
    not 24 (Mark Purcell, #2258): the sensor had clamped the discharge to 0.
    And a meter that drops out for a moment no longer takes the cap with it."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from custom_components.nimbus_load import sensor

    states: dict = {}
    timers: list = []
    clock = SimpleNamespace(now=1000.0)

    def put(entity_id, value):
        states[entity_id] = SimpleNamespace(
            state=str(value),
            attributes={"unit_of_measurement": "kW"},
            last_updated=datetime(2026, 12, 26, tzinfo=UTC),
        )

    def later(_hass, delay, action):
        timers.append((delay, action))
        return lambda: timers.clear()

    monkeypatch.setattr(sensor, "async_call_later", later)
    monkeypatch.setattr(sensor.time, "monotonic", lambda: clock.now)
    cls = sensor.NimbusBatteryAllowedChargeSensor
    monkeypatch.setattr(cls, "_own", lambda _self, domain, key: f"{domain}.{key}")
    monkeypatch.setattr(cls, "async_write_ha_state", lambda _self: None, raising=False)
    entry = SimpleNamespace(
        entry_id="hub",
        subentries={},
        options={
            sensor.CONF_GRID_SENSOR: "sensor.grid",
            sensor.CONF_SOLVER_BATTERY_POWER_SENSOR: "sensor.battery",
        },
    )
    limit = f"number.{sensor.CONF_SOLVER_SITE_IMPORT_LIMIT_KW}"
    s = cls(entry, "1")
    s.hass = SimpleNamespace(states=states)

    put(limit, 44)
    put("sensor.grid", 20)
    put("sensor.battery", 10)  # + is discharge here
    s._recompute()
    assert s._attr_native_value == 14.0
    assert s._attr_extra_state_attributes["charging_kw"] == 0.0  # not charging

    put("sensor.grid", "unavailable")
    s._recompute()
    assert (s._attr_available, s._attr_native_value) == (True, 14.0)
    assert "held" in s._attr_extra_state_attributes["worked_out_from"]
    clock.now += site_limit.MISSING_HOLD_S + 1
    timers[0][1](None)  # nothing reported again: the timer ends it
    assert (s._attr_available, s._attr_native_value) == (False, None)

    put("sensor.grid", 20)
    s._recompute()
    assert s._attr_native_value == 14.0
    # Every write is a row in the database: a meter reading alone is not one;
    # the figure, and the battery starting to charge, are, at once.
    writes: list = []
    monkeypatch.setattr(cls, "async_write_ha_state", lambda _self: writes.append(1))
    s._on_change(None)
    assert len(writes) == 1
    for tick in range(100):
        clock.now += 1
        put("sensor.grid", 19.98 + tick % 2 / 100)
        put("sensor.battery", 9.99 + tick % 2 / 100)
        s._on_change(None)
    assert len(writes) == 1 and s._attr_native_value == 14.0
    clock.now += 200  # the readings beside it are never older than 5 minutes
    s._on_change(None)
    assert len(writes) == 2
    put("sensor.grid", 21)  # a kettle
    s._on_change(None)
    assert len(writes) == 3 and s._attr_native_value == 13.0
    put("sensor.grid", 32)
    put("sensor.battery", -1)  # the same room, but charging now
    s._on_change(None)
    assert len(writes) == 4 and s._attr_native_value == 13.0
    # nimbus-issues #41: a car outside the house meter whose sensor gives no
    # number counts as 0 kW, and is named.
    car = {
        sensor.CONF_BATTERY_PARTICIPANT_POWER_SENSOR: "sensor.car",
        sensor.CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE: True,
    }
    kind = sensor.SUBENTRY_TYPE_BATTERY_PARTICIPANT
    entry.subentries = {"c": SimpleNamespace(subentry_type=kind, data=car)}
    for reading, kw, silent in (("unavailable", 0.0, ["sensor.car"]), (7, 7.0, [])):
        put("sensor.car", reading)
        s._on_change(None)
        said = s._attr_extra_state_attributes
        assert said["cars_outside_house_meter_kw"] == kw
        assert said["cars_outside_not_reading"] == silent
    # steady_solar_counts_towards_the_charge, through the sensor: limit 32,
    # house 1.8, charging 30.1 with 10.8 from the grid, so 21.1 kW of solar.
    entry.subentries = {}
    entry.options[sensor.CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR] = "sensor.house"
    monkeypatch.setattr(
        sensor.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _id: None),
        raising=False,
    )
    wall = SimpleNamespace(now=datetime(2026, 12, 26, tzinfo=UTC))
    monkeypatch.setattr(sensor.dt_util, "utcnow", lambda: wall.now, raising=False)
    put(limit, 32)
    put("sensor.grid", 10.8)
    put("sensor.battery", -30.1)
    put("sensor.house", 1.8)
    for solar_id in ("sensor.solar", None):  # with a solar sensor, and without
        entry.options[sensor.CONF_SOLVER_SOLAR_POWER_SENSOR] = solar_id
        put("sensor.solar", 21.1)
        clock.now += 1000
        s._published = None
        seen = []
        for _ in range(32):
            s._recompute()
            seen.append(s._attr_native_value)
            clock.now += 10
        assert (seen[0], seen[-1]) == (30.2, 40.7)
        assert s._attr_extra_state_attributes["solar_counted_kw"] == 10.55
    # A solar reading that is an hour old isn't one: the meters say it instead,
    # and with those apart too nothing is counted.
    entry.options[sensor.CONF_SOLVER_SOLAR_POWER_SENSOR] = "sensor.solar"
    wall.now += timedelta(hours=1)
    assert s._solar_now() is None
    put(limit, 0)  # switched off is not a dropout: no cap at once
    s._recompute()
    assert (s._attr_available, s._attr_native_value) == (True, None)
