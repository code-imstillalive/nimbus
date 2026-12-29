"""DC-005 step 4: rediscovery against a stored document, with DC-000's F06
cases: rename, reorder, repeated discovery, equal candidates and replaced
equipment (device_discovery.rediscover). Synthetic only."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

_PKG = Path(__file__).resolve().parents[2] / "custom_components" / "nimbus_load"
sys.path.insert(0, str(_PKG))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _PKG / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dc = _load("device_contract")
dr = _load("device_resolver")
dd = _load("device_discovery")

PREFS = {
    "energy_sources": [
        {
            "type": "grid",
            "stat_energy_from": "sensor.grid_in_kwh",
            "stat_rate": "sensor.grid_power",
        },
        {
            "type": "battery",
            "stat_energy_from": "sensor.bat_out_kwh",
            "stat_energy_to": "sensor.bat_in_kwh",
            "stat_rate": "sensor.bat_power",
            "stat_soc": "sensor.bat_soc",
        },
        {
            "type": "solar",
            "stat_energy_from": "sensor.pv_kwh",
            "stat_rate": "sensor.pv_w",
        },
    ],
    "device_consumption": [
        {
            "stat_consumption": "sensor.pool_kwh",
            "name": "Pool",
            "stat_rate": "sensor.pool_w",
        }
    ],
}
REGS = {
    "sensor.grid_power": "r_grid",
    "sensor.bat_power": "r_bat",
    "sensor.bat_soc": "r_soc",
    "sensor.pv_w": "r_pv",
    "sensor.pool_w": "r_pool",
}


def _propose(prefs=PREFS, regs=REGS):
    return dd.propose_from_energy_dashboard(prefs, registry_ids=regs)


def _stored(prefs=PREFS, regs=REGS):
    """A stored document as the household would have it after confirming the
    first discovery: every binding confirmed."""
    doc = copy.deepcopy(_propose(prefs, regs).document)
    for device in doc["devices"]:
        for binding in device["bindings"].values():
            binding["provenance"]["confirmed"] = True
    return doc


def _kinds(r):
    return [d["kind"] for d in r.differences]


def test_dc_r02_f06_a_renamed_entity_is_the_same_source_and_says_so():
    # test_dc_r02_f06_a_renamed_entity_is_the_same_source_and_says_so
    prefs = copy.deepcopy(PREFS)
    prefs["energy_sources"][1]["stat_rate"] = "sensor.battery_power_renamed"
    regs = {**REGS, "sensor.battery_power_renamed": "r_bat"}
    regs.pop("sensor.bat_power")
    r = dd.rediscover(
        _stored(), _propose(prefs, regs), present_registry_ids=frozenset(regs.values())
    )
    assert r.differences == [
        {
            "kind": "renamed",
            "device": "battery",
            "role": "power",
            "registry_id": "r_bat",
            "stored_entity_id": "sensor.bat_power",
            "entity_id": "sensor.battery_power_renamed",
        }
    ]
    assert not [q for q in r.questions if q["code"] == "replaced_equipment"]

    # test_dc_r02_f06_replaced_equipment_is_a_question_not_a_swap
    prefs = copy.deepcopy(PREFS)
    prefs["energy_sources"][1]["stat_rate"] = "sensor.new_battery_power"
    regs = {**REGS, "sensor.new_battery_power": "r_bat_new"}
    present = frozenset(v for v in regs.values() if v != "r_bat")
    r = dd.rediscover(_stored(), _propose(prefs, regs), present_registry_ids=present)
    (q,) = [q for q in r.questions if q["code"] == "replaced_equipment"]
    assert (q["device"], q["role"]) == ("battery", "power")
    assert q["stored_source"]["registry_id"] == "r_bat"
    assert q["candidate"]["source"] == "sensor.new_battery_power"
    assert r.differences == []

    # test_a_new_device_is_proposed_and_a_missing_one_is_kept
    stored = _stored()
    prefs = copy.deepcopy(PREFS)
    prefs["device_consumption"] = [
        {
            "stat_consumption": "sensor.spa_kwh",
            "name": "Spa",
            "stat_rate": "sensor.spa_w",
        }
    ]
    r = dd.rediscover(stored, _propose(prefs))
    assert [(d["kind"], d["device"]["name"]) for d in r.differences] == [
        ("new_device", "Spa")
    ]
    assert [
        (f["code"], f["device"]) for f in r.findings if f["code"] == "not_seen"
    ] == [("not_seen", "load_pool")]

    # test_a_discovered_device_matching_two_stored_ones_is_asked
    stored = _stored()
    pool = next(d for d in stored["devices"] if d["id"] == "load_pool")
    twin = copy.deepcopy(pool)
    twin["id"] = "load_pool_twin"
    stored["devices"].append(twin)
    r = dd.rediscover(stored, _propose())
    (q,) = [q for q in r.questions if q["code"] == "device_match_ambiguous"]
    assert q["stored_devices"] == ["load_pool", "load_pool_twin"]

    # test_a_role_the_stored_document_binds_is_never_asked_again
    # DC-005: only an empty role is proposed into; a stored binding is kept
    # and a different source is an alternative (decision 5), never a
    # "which one" question whose answer would replace it.
    prefs = copy.deepcopy(PREFS)
    prefs["energy_sources"].append(
        {
            "type": "grid",
            "stat_energy_from": "sensor.grid_in_2_kwh",
            "stat_rate": "sensor.grid_power_2",
        }
    )
    regs = {**REGS, "sensor.grid_power_2": "r_grid_2"}
    stored = _stored()
    r = dd.rediscover(stored, _propose(prefs, regs))
    assert not [q for q in r.questions if q.get("role")]
    (alt,) = [d for d in r.differences if d["kind"] == "alternative"]
    assert (alt["device"], alt["role"]) == ("grid", "power")
    assert alt["stored_source"]["entity_id"] == "sensor.grid_power"
    assert alt["candidate"]["source"] == "sensor.grid_power_2"
    choose = {"device": "grid", "role": "power", "entity_id": "sensor.grid_power_2"}
    _, refusals, _ = dd.apply_confirmation(
        stored, r, [{"kind": "several_sources", **choose}]
    )
    assert refusals
    document, refusals, changed = dd.apply_confirmation(
        stored, r, [{"kind": "alternative", **choose}]
    )
    assert not refusals and changed == [("grid", "power")]
    new_grid = next(d for d in document["devices"] if d["id"] == "grid")
    assert new_grid["bindings"]["power"]["source"]["entity_id"] == "sensor.grid_power_2"


def test_dc_r02_f06_confirming_a_rename_or_a_new_device_applies_only_what_was_offered():
    """#2393: `apply_confirmation`'s rename and new-device paths had no test.
    A confirmed rename re-points the stored binding; a new battery needs its
    capacity; a choice that was never offered, or for a device the document
    does not have, is refused, and any refusal leaves the document as stored."""
    prefs = copy.deepcopy(PREFS)
    prefs["energy_sources"][1]["stat_rate"] = "sensor.battery_power_renamed"
    regs = {**REGS, "sensor.battery_power_renamed": "r_bat"}
    regs.pop("sensor.bat_power")
    stored = _stored()
    r = dd.rediscover(
        stored, _propose(prefs, regs), present_registry_ids=frozenset(regs.values())
    )
    rename = {"kind": "renamed", "device": "battery", "role": "power"}
    document, refusals, changed = dd.apply_confirmation(
        stored, r, [{**rename, "entity_id": "sensor.battery_power_renamed"}]
    )
    assert (refusals, changed) == ([], [("battery", "power")])
    battery = next(d for d in document["devices"] if d["id"] == "battery")
    assert (
        battery["bindings"]["power"]["source"]["entity_id"]
        == "sensor.battery_power_renamed"
    )

    document, refusals, changed = dd.apply_confirmation(
        stored,
        r,
        [
            {**rename, "entity_id": "sensor.battery_power_renamed"},
            {**rename, "entity_id": "sensor.somewhere_else"},
            {**rename, "device": "battery_9", "entity_id": "sensor.x"},
        ],
    )
    assert [x["reason"] for x in refusals] == [dd.R_NOT_OFFERED, dd.R_UNKNOWN_DEVICE]
    assert (document, changed) == (stored, [])

    # A battery the stored document lacks is offered as a new device.
    without = copy.deepcopy(stored)
    without["devices"] = [d for d in without["devices"] if d["id"] != "battery"]
    r = dd.rediscover(without, _propose())
    new = {"kind": "new_device", "device": "battery"}
    _, refusals, _ = dd.apply_confirmation(without, r, [new])
    assert [x["reason"] for x in refusals] == [dd.R_CAPACITY_NEEDED]
    _, refusals, _ = dd.apply_confirmation(without, r, [{**new, "device": "spa"}])
    assert [x["reason"] for x in refusals] == [dd.R_NOT_OFFERED]

    capacity = {"value": 13.5, "unit": "kWh", "basis": "usable"}
    document, refusals, changed = dd.apply_confirmation(
        without, r, [{**new, "capacity": capacity}]
    )
    assert refusals == []
    battery = next(d for d in document["devices"] if d["id"] == "battery")
    assert battery["capacity"] == capacity
    assert battery["bindings"]
    assert all(b["provenance"]["confirmed"] for b in battery["bindings"].values())
    assert sorted(changed) == sorted(("battery", role) for role in battery["bindings"])

    # test_solar_or_a_battery_under_other_sensors_may_be_the_one_already_there
    # nimbus-issues 53: a home whose device setup has one solar and one
    # battery, and an Energy Dashboard that lists the same equipment as strings
    # and counters. None shares a sensor, so each was offered as new, ticked.
    def solar(name):
        return {
            "type": "solar",
            "name": name,
            "stat_energy_from": f"sensor.{name}_kwh",
            "stat_rate": f"sensor.{name}_w",
        }

    def pack(name):
        return {
            "type": "battery",
            "name": name,
            "stat_energy_from": f"sensor.{name}_out",
            "stat_energy_to": f"sensor.{name}_in",
            "stat_rate": f"sensor.{name}_w",
        }

    def home(*sources):
        return _propose({"energy_sources": list(sources)}, {})

    def new(result):
        return [d for d in result.differences if d["kind"] == "new_device"]

    def same(ident, target):
        return {"kind": "same_device", "device": ident, "stored_device": target}

    def held(document, ident):
        return next(d for d in document["devices"] if d["id"] == ident)

    east_west_pack = home(solar("east"), solar("west"), pack("pack"))
    r = dd.rediscover(stored, east_west_pack)
    assert [[m["id"] for m in d["may_be"]] for d in new(r)] == [
        ["solar"],
        ["solar"],
        ["battery"],
    ]
    ids = [d["device"]["id"] for d in new(r)]
    linked, refusals, changed = dd.apply_confirmation(
        stored,
        r,
        [same(ids[0], "solar"), same(ids[1], "solar"), same(ids[2], "battery")],
    )
    # Said to be the same: nothing the devices are bound to moved, and it is
    # never asked, nor offered as an alternative, again.
    assert (refusals, changed) == ([], [])
    for ident in ("solar", "battery"):
        assert held(linked, ident)["bindings"] == held(stored, ident)["bindings"]
    assert not [p for p in dc.validate(linked) if p not in dc.validate(stored)]
    again = dd.rediscover(linked, east_west_pack)
    assert (again.differences, len(again.linked)) == ([], 3)
    # Taken back, one is asked about again and the others stay answered.
    undone, refusals, _ = dd.apply_confirmation(
        linked, again, [{"kind": "unlink", "device": ids[1]}]
    )
    assert refusals == []
    asked = dd.rediscover(undone, east_west_pack)
    assert ([d["device"]["name"] for d in new(asked)], len(asked.linked)) == (
        ["west"],
        2,
    )

    # test_the_only_candidate_fills_empty_roles_and_undo_empties_them
    bare = copy.deepcopy(stored)
    for role in ("charge_energy", "discharge_energy"):
        held(bare, "battery")["bindings"].pop(role)
    r = dd.rediscover(bare, home(pack("pack")))
    filled, _, changed = dd.apply_confirmation(bare, r, [same("battery", "battery")])
    assert sorted(changed) == [
        ("battery", "charge_energy"),
        ("battery", "discharge_energy"),
    ]
    again = dd.rediscover(filled, home(pack("pack")))
    assert again.differences == []
    undone, _, _ = dd.apply_confirmation(
        filled, again, [{"kind": "unlink", "device": "battery"}]
    )
    assert undone == bare
    # One of two may be a part of the total, so neither fills anything.
    r = dd.rediscover(bare, home(pack("a"), pack("b")))
    _, _, changed = dd.apply_confirmation(bare, r, [same("battery", "battery")])
    assert changed == []

    # test_a_second_battery_is_still_a_second_battery
    r = dd.rediscover(stored, home(pack("garage")))
    choice = {"kind": "new_device", "device": "battery", "capacity": capacity}
    two, refusals, _ = dd.apply_confirmation(stored, r, [choice])
    assert refusals == []
    assert [d["id"] for d in two["devices"] if d["kind"] == "battery"] == [
        "battery",
        "battery_2",
    ]
    assert dd.rediscover(two, home(pack("garage"))).differences == []
    # With two stored, both are named; an answer for neither, or two answers
    # for one, changes nothing.
    r = dd.rediscover(two, home(pack("shed")))
    assert [m["id"] for m in new(r)[0]["may_be"]] == ["battery", "battery_2"]
    for bad in (
        [same("battery", "solar")],
        [same("battery", "battery_2"), choice],
        [{"kind": "unlink", "device": "battery"}],
    ):
        document, refusals, _ = dd.apply_confirmation(two, r, bad)
        assert refusals and document == two

    # test_a_summed_solar_knows_each_of_its_strings
    summed = copy.deepcopy(stored)
    held(summed, "solar")["bindings"] = {
        "power": {
            "sources": [
                {"kind": "entity_state", "entity_id": "sensor.east_w"},
                {"kind": "entity_state", "entity_id": "sensor.west_w"},
            ],
            "combine": "sum",
        }
    }
    assert dd.rediscover(summed, home(solar("east"), solar("west"))).differences == []
    # A string is not the whole: its energy is not offered as the system's.
    assert dd.rediscover(summed, home(solar("east"))).differences == []

    # test_a_home_with_none_yet_is_offered_new_ones_as_before
    empty = copy.deepcopy(stored)
    empty["devices"] = [
        d for d in empty["devices"] if d["kind"] not in ("solar", "battery")
    ]
    r = dd.rediscover(empty, east_west_pack)
    assert len(new(r)) == 3 and not any("may_be" in d for d in new(r))

    # test_a_load_under_other_sensors_may_be_one_already_there
    # nimbus-issues 58: loads set up by their power sensors, and an Energy
    # Dashboard that lists the same ones by their energy counters.
    def circuit(ident, name, sensor):
        source = {"kind": "entity_state", "entity_id": sensor}
        return {
            "id": ident,
            "kind": "load",
            "name": name,
            "load_class": "circuit",
            "bindings": {"power": {"source": source}},
        }

    def dashboard(*stats):
        return _propose(
            {"device_consumption": [{"stat_consumption": s} for s in stats]}, {}
        )

    loads = copy.deepcopy(empty)
    loads["devices"] += [
        circuit("pump", "Filter", "sensor.pool_pump_power"),
        circuit("oven", "Oven", "sensor.meter_ch1_power"),
        circuit("dryer", "Dryer", "sensor.meter_ch2_power"),
        circuit("fan", "Fan", "sensor.ch3_kwh"),
        circuit("spare", "Spare", "sensor.unused"),
    ]
    held(loads, "spare")["bindings"]["power"]["source"] = {
        "kind": "recorder_statistic",
        "statistic_id": "sensor.spare_kwh",
    }
    seen = dashboard(
        "sensor.pool_pump_energy",  # the pump's name
        "sensor.clamp_total",  # the meter two loads share
        "sensor.garage_fridge_energy",  # nothing in common
        "sensor.ch3_kwh",  # the fan's very sensor, bound as an entity there
        "sensor.spare_kwh",  # found by its own sensor
    )
    owner = dict.fromkeys(
        ("sensor.meter_ch1_power", "sensor.meter_ch2_power", "sensor.clamp_total"),
        "one meter",
    )
    r = dd.rediscover(loads, seen, equipment=owner)
    pump, clamp, fridge, fan = new(r)
    assert [m["name"] for m in fan["may_be"]] == ["Fan"]
    assert [m["name"] for m in pump["may_be"]] == ["Filter"]
    assert [m["name"] for m in clamp["may_be"]] == ["Oven", "Dryer"]
    assert "may_be" not in fridge
    ids = [d["device"]["id"] for d in (pump, clamp, fridge)]
    named, refusals, changed = dd.apply_confirmation(
        loads, r, [same(ids[0], "pump"), same(ids[1], "dryer")]
    )
    # Its counter fills the empty role; its power sensor stays.
    assert (refusals, sorted(changed)) == (
        [],
        [("dryer", "energy"), ("pump", "energy")],
    )
    kept = held(named, "pump")["bindings"]["power"]
    assert kept == held(loads, "pump")["bindings"]["power"]
    again = dd.rediscover(named, seen, equipment=owner)
    assert [d["device"]["id"] for d in new(again)] == [ids[2], fan["device"]["id"]]
    # Two said to be one load are its parts: neither's counter is the whole's.
    parts = dashboard("sensor.dryer_energy", "sensor.dryer_total_kwh")
    r = dd.rediscover(loads, parts)
    dryer = [same(d["device"]["id"], "dryer") for d in new(r)]
    both, refusals, changed = dd.apply_confirmation(loads, r, dryer)
    assert (len(dryer), refusals, changed) == (2, [], [])
    assert dd.rediscover(both, parts).differences == []
    # A name with all the other's words in it is asked about; the same name
    # settles it, so one "pump" among two is not asked about both.
    loads["devices"] += [
        circuit("spa", "CB-3 Spa Pump", "sensor.ch7_power"),
        circuit("kiln", "Kiln", "sensor.ch8_power"),
    ]
    r = dd.rediscover(
        loads, dashboard("sensor.spa_pump_energy", "sensor.pool_pump_kwh")
    )
    assert [[m["id"] for m in d["may_be"]] for d in new(r)] == [["spa"], ["pump"]]
    # Without the registry the sensor and the name are left to go by.
    assert ["may_be" in d for d in new(dd.rediscover(loads, seen))] == [
        True,
        False,
        False,
        True,
    ]
