"""#2014: a Repair when a battery participant's "States that mean available"
never matches what its availability entity reports, so the participant reads
as away on every cycle and is never planned. Example from the issue: the
list says `Charging`, the charger reports `Charge`.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

sh = importlib.import_module("custom_components.nimbus_load.setup_health")
av = importlib.import_module("custom_components.nimbus_load.availability")
const = importlib.import_module("custom_components.nimbus_load.const")

NOW = datetime(2026, 10, 25, 6, 0, tzinfo=UTC)


# --- the pure check ---------------------------------------------------------


def test_which_entities_are_checked():
    # test_which_entities_are_checked
    # A list set: always checked.
    assert av.needs_listed_match("device_tracker.car", "home, charging")
    # A plain sensor with no list is never available: checked.
    assert av.needs_listed_match("sensor.charger_status", "")
    # A standard kind on its standard state: not checked, so a car simply
    # away all week ("not_home") raises nothing.
    assert not av.needs_listed_match("device_tracker.car", None)
    assert not av.needs_listed_match("binary_sensor.plugged_in", " , ")

    # test_only_the_mismatched_participant_is_reported_over_a_week
    entry = _entry(
        p1=_participant("sensor.charger_a", "Charging", name="Tesla"),
        p2=_participant("sensor.charger_b", "Connected", name="Mini"),
        p3=_participant("device_tracker.car", "", name="Away car"),
    )
    history = {
        "sensor.charger_a": ["Charge", "Idle"],
        "sensor.charger_b": ["Idle", "Connected"],
        "device_tracker.car": ["not_home"],
    }
    found, calls, _ = _run(entry, history)
    assert found == [
        ("p1", "Tesla", "sensor.charger_a", ("Charge", "Idle"), "Charging")
    ]
    # The tracker on its standard meaning is not even read.
    ((entity_ids, start, end),) = calls
    assert entity_ids == ("sensor.charger_a", "sensor.charger_b")
    assert end - start == timedelta(days=7)

    # test_the_recorder_is_read_at_most_every_six_hours
    entry = _entry(p1=_participant("sensor.charger_a", "Charging"))
    history = {"sensor.charger_a": ["Charge"]}
    found, calls, state = _run(entry, history)
    assert len(found) == 1 and len(calls) == 1
    again, calls2, _ = _run(entry, {}, state, NOW + timedelta(hours=1))
    assert again == found and calls2 == []
    later, calls3, _ = _run(
        entry, {"sensor.charger_a": ["Charging"]}, state, NOW + timedelta(hours=6)
    )
    assert later == [] and len(calls3) == 1

    # test_a_new_entity_is_read_at_once
    entry = _entry(p1=_participant("sensor.charger_a", "Charging"))
    _, _, state = _run(entry, {"sensor.charger_a": ["Charging"]})
    moved = _entry(p1=_participant("sensor.charger_b", "Charging"))
    found, calls, _ = _run(
        moved, {"sensor.charger_b": ["Charge"]}, state, NOW + timedelta(minutes=5)
    )
    assert len(found) == 1 and len(calls) == 1
    assert calls[0][0] == ("sensor.charger_b",)

    # test_a_failed_read_raises_no_repair
    async def broken(*_a, **_k):
        raise RuntimeError("recorder not ready")

    original = sh._async_states_seen
    sh._async_states_seen = broken
    try:
        entry = _entry(p1=_participant("sensor.charger_a", "Charging"))
        assert (
            asyncio.run(sh._async_availability_mismatches(None, entry, {}, NOW)) == []
        )
    finally:
        sh._async_states_seen = original

    # test_a_cars_departure_entities_win_over_the_form (household and a
    # tester, 13 Dec 2026): a car's departure time and required charge as
    # entities, changed without a reload. Both readable entities win; a
    # required charge of 0 clears the deadline; a missing or unavailable
    # entity leaves the form's values; the deadline lands on the minute.
    pl = importlib.import_module("custom_components.nimbus_load.participant_live")
    form = {pl.DEPARTURE_KEY: 7.0, pl.REQUIRED_KEY: 60.0}
    assert pl.time_entity_id("Our EV") == "time.nimbus_our_ev_departure"

    def _states(t, n):
        table = {
            pl.time_entity_id("Our EV"): t,
            pl.number_entity_id("Our EV"): n,
        }
        return SimpleNamespace(
            get=lambda eid: (
                None if table.get(eid) is None else SimpleNamespace(state=table[eid])
            )
        )

    live = pl.resolve(form, "Our EV", _states("07:30:00", "80"))
    assert (live[pl.DEPARTURE_KEY], live[pl.REQUIRED_KEY]) == (7.5, 80.0)
    off = pl.resolve(form, "Our EV", _states("07:30:00", "0"))
    assert off[pl.DEPARTURE_KEY] is None and off[pl.REQUIRED_KEY] is None
    assert pl.resolve(form, "Our EV", _states(None, "80")) == form
    assert pl.resolve(form, "Our EV", _states("unavailable", "80")) == form
    assert pl.resolve(form, "Our EV", None) == form
    starts = [NOW + timedelta(minutes=30 * i) for i in range(8)]  # 06:00 UTC..
    local = lambda t: t
    assert pl.departure_index(starts, 7.5, local) == 3  # 07:30
    assert pl.departure_index(starts, 7.25, local) == 3  # first at/after 07:15
    assert pl.departure_index(starts, 7.0, local) == 2
    assert pl.departure_index(starts, 23.0, local) is None
    # Latest edit wins: a Configure save that changed the form's value
    # since the entity last saw it is newer; otherwise the entity's stays.
    assert pl.initial({"value": 7.5, "form": 7.0}, 7.0, 7.0) == (7.5, 7.0)
    assert pl.initial({"value": 7.5, "form": 7.0}, 8.0, 7.0) == (8.0, 8.0)
    assert pl.initial(None, None, 7.0) == (7.0, None)

    # test_a_cars_charger_settings_are_read_live_and_only_for_a_car (13 Dec
    # 2026): the start cost and the charger minimum come from the car's own
    # entities; an unreadable or negative value is the default; anything not
    # a car has neither, even with an entity left behind from when it was one.
    def _numbers(**values):
        return SimpleNamespace(
            get=lambda eid: (
                SimpleNamespace(state=values[eid.rsplit(".", 1)[1]])
                if eid.rsplit(".", 1)[1] in values
                else None
            )
        )

    assert (
        pl.start_cost_entity_id("Our EV") == "number.nimbus_our_ev_charger_start_cost"
    )
    assert (
        pl.min_charge_entity_id("Our EV") == "number.nimbus_our_ev_charger_minimum_kw"
    )
    set_ = _numbers(
        nimbus_our_ev_charger_start_cost="0.25", nimbus_our_ev_charger_minimum_kw="4.1"
    )
    assert pl.start_cost({}, "Our EV", set_, True) == 0.25
    assert pl.min_charge_kw({}, "Our EV", set_, True) == 4.1
    assert pl.start_cost({}, "Our EV", set_, False) == 0.0  # no longer a car
    assert pl.min_charge_kw({}, "Our EV", set_, False) == 0.0
    for states in (
        None,
        _numbers(),
        _numbers(
            nimbus_our_ev_charger_start_cost="unavailable",
            nimbus_our_ev_charger_minimum_kw="-1",
        ),
        _numbers(
            nimbus_our_ev_charger_start_cost="nan",
            nimbus_our_ev_charger_minimum_kw="unknown",
        ),
    ):
        assert pl.start_cost({}, "Our EV", states, True) == pl.DEFAULT_CAR_START_COST
        assert (
            pl.min_charge_kw({}, "Our EV", states, True) == pl.DEFAULT_CAR_MIN_CHARGE_KW
        )
    assert pl.min_charge_kw({}, None, set_, True) == pl.DEFAULT_CAR_MIN_CHARGE_KW
    zero = _numbers(
        nimbus_our_ev_charger_start_cost="0", nimbus_our_ev_charger_minimum_kw="0"
    )
    assert pl.start_cost({}, "Our EV", zero, True) == 0.0  # 0 turns it off
    assert pl.min_charge_kw({}, "Our EV", zero, True) == 0.0
    assert pl.is_car({"battery_participant_asset_kind": "vehicle"})
    assert not pl.is_car({"battery_participant_asset_kind": "stationary"})
    assert pl.is_car({pl.DEPARTURE_KEY: 7.0}) and not pl.is_car({})
    # purcell-lab nimbus-issues#36: on Automatic a session or charger-car
    # entity makes it a car; an availability entity alone does not (a
    # stationary battery can have one); Report as Stationary still wins.
    plugged = {"battery_participant_available_entity": "binary_sensor.plugged"}
    assert not pl.is_car(plugged)
    assert pl.is_car({"battery_participant_session_entity": "switch.charge"})
    assert pl.is_car({"battery_participant_charger_car_entity": "binary_sensor.me"})
    second = {"battery_participant_second_charger_car_entity": "binary_sensor.ac"}
    assert pl.is_car(second)
    assert not pl.is_car({**second, "battery_participant_asset_kind": "stationary"})
    assert not pl.is_car({"battery_participant_soc_sensor": "sensor.soc"})


# --- the Repair ---------------------------------------------------------------


def _entry(**participants):
    subs = {
        sid: SimpleNamespace(
            subentry_type=const.SUBENTRY_TYPE_BATTERY_PARTICIPANT,
            title=sid,
            data=data,
        )
        for sid, data in participants.items()
    }
    subs["load1"] = SimpleNamespace(
        subentry_type=const.SUBENTRY_TYPE_LOAD, title="l", data={}
    )
    return SimpleNamespace(subentries=subs)


def _participant(entity, listed, name="Car"):
    return {
        const.CONF_BATTERY_PARTICIPANT_NAME: name,
        const.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY: entity,
        const.CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES: listed,
    }


def _run(entry, history, state=None, now=NOW):
    calls = []

    async def fake_seen(hass, entity_ids, start, end):
        calls.append((tuple(entity_ids), start, end))
        return history

    original = sh._async_states_seen
    sh._async_states_seen = fake_seen
    try:
        state = {} if state is None else state
        found = asyncio.run(sh._async_availability_mismatches(None, entry, state, now))
    finally:
        sh._async_states_seen = original
    return found, calls, state
