"""The downloadable diagnostics: one file that says what this install is
configured as and what every part last did (#1837).

Covers what lived in #1658 (the plan this install posted), the flex,
offer-curve and telemetry sections and the diagnostics files.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

dg = importlib.import_module("custom_components.nimbus_load.diagnostics")
const = importlib.import_module("custom_components.nimbus_load.const")
shared = importlib.import_module("custom_components.nimbus_load.solver_shared")
flattened = importlib.import_module("custom_components.nimbus_load.sensor_flattened")


def _state(state, **attrs):
    return SimpleNamespace(state=state, attributes=attrs)


def _hass(states):
    return SimpleNamespace(states=SimpleNamespace(get=states.get))


@pytest.fixture
def registry(monkeypatch):
    er = sys.modules["homeassistant.helpers.entity_registry"]
    ids = {}
    monkeypatch.setattr(
        er,
        "async_get",
        lambda hass: SimpleNamespace(
            async_get_entity_id=lambda d, p, uid: ids.get(uid)
        ),
        raising=False,
    )
    monkeypatch.setattr(shared.NATIVE, "hass", None)
    return ids


@pytest.fixture
def run_state(monkeypatch):
    lrs = importlib.import_module("custom_components.nimbus_load.load_run_state")

    class Store:
        def __init__(self, store):
            pass

        async def async_read(self, subentry_id):
            return SimpleNamespace(
                to_dict=lambda: {"subentry": subentry_id, "commanded": "on"}
            )

    monkeypatch.setattr(lrs, "LoadRunStateStore", Store)
    monkeypatch.setattr(dg, "Store", lambda *a: None)


def _entry(subentries=None, runtime=None):
    return SimpleNamespace(
        entry_id="hub1",
        title="Nimbus",
        options={"solver_import_price_sensor": "sensor.price"},
        subentries=subentries or {},
        runtime_data=runtime or {},
    )


def test_a_fresh_install_says_each_part_is_not_configured_yet(
    registry, run_state, monkeypatch
):
    # test_a_fresh_install_says_each_part_is_not_configured_yet
    out = asyncio.run(dg.async_get_config_entry_diagnostics(_hass({}), _entry()))
    assert out["entry"] == {
        "title": "Nimbus",
        "options": {"solver_import_price_sensor": "sensor.price"},
        # #2656: no stored history here (storage stubbed); never raises.
        "settings_history": [],
    }
    assert out["subentries"] == []
    assert out["solver"] == {"configured": False}
    assert out["solver_config"] == {"configured": False}
    assert out["offer_curve"] == {"enabled": False}
    assert out["flex_telemetry"] == {"enabled": False}
    # #2731: Solar Lab's own forecast, beside the Solver's (absent here)
    assert out["solar_forecaster"] == {"enabled": False, "days_without_solar": []}
    sunny = _state(
        "11.6", days=[{"date": "2026-12-03", "p50": 126.2}], today={"p50": 136.2}
    )
    lab = asyncio.run(
        dg.async_get_config_entry_diagnostics(
            _hass({dg._SOLAR_FORECASTER_ENTITY_ID: sunny}), _entry()
        )
    )["solar_forecaster"]
    assert lab["enabled"] is True and lab["state"] == "11.6"
    assert lab["days"] == [{"date": "2026-12-03", "p50": 126.2}]
    assert lab["today"] == {"p50": 136.2}
    assert (
        out["flex"]["report_entity_found"] is False
        and out["flex"]["signals_entity_found"] is False
    )
    assert all(v is None for v in out["flex"]["signals"].values())
    # An entry that is reloading has no runtime_data at all.
    reloading = _entry()
    del reloading.runtime_data
    out = asyncio.run(dg.async_get_config_entry_diagnostics(_hass({}), reloading))
    assert out["subentries"] == []

    # test_an_email_in_an_upstream_name_never_reaches_the_dump (#2681): another
    # integration put an email in its entity id and name; the dump carries neither the
    # address nor its entity-id form (the stored config keeps the real values)
    pv = SimpleNamespace(
        subentry_type=const.SUBENTRY_TYPE_PV_STRING,
        title="EV app a.b@x.id.au Solar power",
        data={const.CONF_PV_STRING_ENTITY: "sensor.ev_app_a_b_x_id_au_solar_power"},
    )
    out = asyncio.run(
        dg.async_get_config_entry_diagnostics(_hass({}), _entry({"pv": pv}))
    )
    assert "x.id.au" not in repr(out) and "a_b_x_id_au" not in repr(out)
    assert (
        out["subentries"][0]["config"][const.CONF_PV_STRING_ENTITY]
        == "sensor.ev_app_email_redacted_solar_power"
    )
    assert pv.data[const.CONF_PV_STRING_ENTITY].endswith("a_b_x_id_au_solar_power")

    # test_every_part_of_a_running_install_is_reported
    forecast = [{"time": "a", "value": 1}, {"time": "b", "value": 2}]
    coord = SimpleNamespace(
        last_update_success=True,
        data={"mode": "learned", "trained_at": "t", "forecast": forecast},
    )
    subs = {
        "load1": SimpleNamespace(
            subentry_type=const.SUBENTRY_TYPE_LOAD, title="House", data={"k": 1}
        ),
        "cl1": SimpleNamespace(
            subentry_type=const.SUBENTRY_TYPE_CONTROLLABLE_LOAD, title="Pool", data={}
        ),
        "ev": SimpleNamespace(
            subentry_type=const.SUBENTRY_TYPE_BATTERY_PARTICIPANT,
            title="Car",
            data={
                const.CONF_BATTERY_PARTICIPANT_SOC_SENSOR: "sensor.car_soc",
                const.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY: "binary_sensor.car_home",
                const.CONF_BATTERY_PARTICIPANT_CHARGE_LIMIT_ENTITY: "number.car_limit",
            },
        ),
        "other": SimpleNamespace(subentry_type="signal", title="Temp", data={}),
    }
    spec = flattened.FLATTENED_ATTRS_FLEX[0]
    registry[f"hub1_nimbus_flex_{spec.entity_id_suffix}"] = "sensor.flex_one"
    states = {
        "sensor.car_soc": _state("55"),
        "binary_sensor.car_home": _state("on"),
        "number.car_limit": _state("90"),
        dg._SOLVER_ENTITY_ID: _state("1.5", forecast=[1], extra=True),
        dg._HOUSEHOLD_LOAD_ENTITY_ID: _state(
            "2", forecast=[2], failed_load_entities=["sensor.x"]
        ),
        dg._SOLVER_CONFIG_ENTITY_ID: _state("configured", region="QLD1"),
        dg._FLEX_REPORT_ENTITY_ID: _state("3", days=1),
        dg._FLEX_SIGNALS_ENTITY_ID: _state("0", **{spec.source_key: 5, "kept": 1}),
        "sensor.flex_one": _state("7"),
        dg._OFFER_CURVE_ENTITY_ID: _state("0", curve=[1]),
        dg._FLEX_TELEMETRY_ENTITY_ID: _state(
            "2026-09-20T06:00:00Z",
            record="no",
            clamped_fields=("p",),
            nimbus_version="v",
        ),
    }
    out = asyncio.run(
        dg.async_get_config_entry_diagnostics(
            _hass(states), _entry(subs, {"load1": coord})
        )
    )
    by_id = {s["subentry_id"]: s for s in out["subentries"]}
    assert by_id["load1"]["coordinator"]["forecast_point_count"] == 2
    assert (
        by_id["load1"]["coordinator"]["forecast_first_time"],
        by_id["load1"]["coordinator"]["forecast_last_time"],
    ) == ("a", "b")
    assert by_id["cl1"]["load_run_state"] == {"subentry": "cl1", "commanded": "on"}
    assert by_id["ev"]["live_resolution"] == {
        "soc_sensor": "sensor.car_soc",
        "soc_sensor_state": "55",
        "available_entity": "binary_sensor.car_home",
        "available_entity_state": "on",
        "available": True,
        "charge_limit_entity": "number.car_limit",
        "charge_limit_entity_state": "90",
    }
    assert set(by_id["other"]) == {"subentry_id", "subentry_type", "title", "config"}
    solver = out["solver"]
    assert (
        solver["plan_source"] == "state_machine"
        and solver["state"] == "1.5"
        and solver["extra"] is True
    )
    assert solver["household_load_forecast"] == [2] and solver[
        "load_failed_entities"
    ] == ["sensor.x"]
    assert out["solver_config"] == {
        "configured": True,
        "native_value": "configured",
        "region": "QLD1",
    }
    assert out["flex"]["signals"][spec.entity_id_suffix] == {
        "entity_id": "sensor.flex_one",
        "state": "7",
    }
    assert (
        out["flex"]["kept"] == 1 and spec.source_key not in out["flex"]
    )  # flattened values are not repeated
    assert out["offer_curve"] == {"enabled": True, "state": "0", "curve": [1]}
    assert out["flex_telemetry"]["record"] is None and out["flex_telemetry"][
        "clamped_fields"
    ] == ["p"]

    # test_the_plan_this_install_posted_wins_over_the_state_machine
    hass = _hass({dg._SOLVER_ENTITY_ID: _state("9", forecast=["mirrored"])})
    shared.NATIVE.hass = hass
    shared._LAST_POSTED[dg._SOLVER_ENTITY_ID] = (1.0, {"forecast": ["own"]})
    # nimbus #2684: what the publish set beside its payload. The download
    # carries every binding constraint (the attribute only the dearest few)
    # and each battery's value of stored energy for every period.
    every_row = [{"constraint": f"c{i}", "shadow_price": 1.0} for i in range(20)]
    stored_value = {"home": [0.12, 0.11], "car": [0.0, 0.3]}
    shared.set_publish_extras(
        dg._SOLVER_ENTITY_ID,
        live={"binding_constraints_now": every_row[:12]},
        diagnostics={
            "binding_constraints_now": every_row,
            "battery_stored_energy_value": stored_value,
        },
    )
    try:
        solver = dg._solver_diagnostics(hass)
        shared._LAST_POSTED.pop(dg._SOLVER_ENTITY_ID, None)
        mirrored = dg._solver_diagnostics(hass)
    finally:
        shared.NATIVE.hass = None
        shared._LAST_POSTED.pop(dg._SOLVER_ENTITY_ID, None)
        shared._PUBLISH_EXTRAS.pop(dg._SOLVER_ENTITY_ID, None)
    assert solver["plan_source"] == "this_install"
    assert (solver["state"], solver["forecast"]) == (1.0, ["own"])
    assert solver["binding_constraints_now"] == every_row
    assert solver["battery_stored_energy_value"] == stored_value
    # Another install's mirrored plan is never given this install's prices.
    assert mirrored["plan_source"] == "state_machine"
    assert "binding_constraints_now" not in mirrored
    assert "battery_stored_energy_value" not in mirrored

    # test_a_participant_that_is_away_or_has_no_entities_is_reported_as_such
    away = dg._battery_participant_diagnostics(
        _hass({"binary_sensor.car_home": _state("off")}),
        {const.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY: "binary_sensor.car_home"},
    )
    assert away["available"] is False
    bare = dg._battery_participant_diagnostics(_hass({}), {})
    assert bare["available"] is True and bare["soc_sensor_state"] is None
    assert "ev_availability" not in away and "ev_availability" not in bare

    # test_a_participant_using_the_charger_model_shows_what_the_plan_read
    # (#2652): on its 7 kW charge-only second charger, with a spent budget
    # that does not apply off the main charger.
    on_second = dg._battery_participant_diagnostics(
        _hass(
            {
                "binary_sensor.car_home": _state("off"),
                "sensor.ac_status": _state("Charging"),
            }
        ),
        {
            const.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY: "binary_sensor.car_home",
            const.CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW: 11.0,
            const.CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW: 11.0,
            const.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY: "sensor.ac_status",
            const.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES: "Charging",
            const.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_CHARGE_KW: 7.0,
            const.CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH: 4.8,
        },
    )["ev_availability"]
    assert on_second["state"] == "on_second_charger"
    assert (on_second["charge_limit_now_kw"], on_second["discharge_limit_now_kw"]) == (
        7.0,
        0.0,
    )
    assert on_second["main_charger_assumed_from"] is not None
    assert on_second["plugged_only_window"] is None
    assert on_second["session_budget_left_kwh"] is None
    assert on_second["entity_states"] == {
        "binary_sensor.car_home": "off",
        "sensor.ac_status": "Charging",
    }

    # nimbus issue #2656: the settings history records each changed, added or
    # removed setting, dated; the first run (no snapshot yet) records nothing.
    sh = importlib.import_module("custom_components.nimbus_load.settings_history")
    old = sh.snapshot(
        {"solver_battery_reserve_percent": 4.0, "gone": 1},
        {"a": {"title": "Hot water", "type": "controllable_load", "data": {"kw": 3.6}}},
    )
    new = sh.snapshot(
        {"solver_battery_reserve_percent": 5.0, "added": "x" * 500},
        {
            "a": {
                "title": "Hot water",
                "type": "controllable_load",
                "data": {"kw": 3.0},
            },
            "b": {"title": "Car", "type": "battery_participant", "data": {}},
        },
    )
    lines = sh.diff(old, new, "2026-11-29T08:08:00+00:00")
    got = {
        (
            x["part"],
            x["key"],
            x["old"],
            x["new"] if x["key"] != "added" else len(x["new"]),
        )
        for x in lines
    }
    assert got == {
        ("hub", "added", None, sh.MAX_VALUE_CHARS),
        ("hub", "gone", 1, None),
        ("hub", "solver_battery_reserve_percent", 4.0, 5.0),
        ("Hot water", "kw", 3.6, 3.0),
        ("Car", "(added)", None, "battery_participant"),
    }
    assert all(x["time"] == "2026-11-29T08:08:00+00:00" for x in lines)
    assert sh.diff(None, new, "t") == [] and sh.diff(new, new, "t") == []

    # nimbus issue #2656 (Mark Purcell's review): async_record() itself, against a
    # real-shaped entry with parts. First run saves the snapshot only; a changed
    # hub option and a renamed part are then recorded, and status shows them.
    saved: dict = {}

    class _Store:
        async def async_load(self):
            return saved.get("data")

        async def async_save(self, data):
            saved["data"] = data

    monkeypatch.setattr(sh, "_store", lambda hass, entry_id: _Store())
    part = SimpleNamespace(
        title="Hot water", subentry_type="controllable_load", data={"kw": 3.6}
    )
    entry = SimpleNamespace(
        entry_id="e1",
        options={"solver_battery_reserve_percent": 4.0},
        subentries={"a": part},
    )
    assert asyncio.run(sh.async_record(None, entry)) == 0
    entry.options = {"solver_battery_reserve_percent": 5.0}
    entry.subentries = {
        "a": SimpleNamespace(
            title="Boost", subentry_type="controllable_load", data={"kw": 3.6}
        )
    }
    assert asyncio.run(sh.async_record(None, entry)) == 2
    keys = [(x["part"], x["key"], x["old"], x["new"]) for x in sh.recent("e1")]
    assert keys == [
        ("hub", "solver_battery_reserve_percent", 4.0, 5.0),
        ("Boost", "(name)", "Hot water", "Boost"),
    ]

    # nimbus #2656, found on a real Home Assistant: Solver-tab values save to
    # their own stores with no reload, so each save notes its own change. A first
    # value or an unchanged one is not a change.
    asyncio.run(
        sh.async_note(
            None, "nimbus_load_e1_solver_numbers", "battery_need_premium", 0.0, 0.4
        )
    )
    asyncio.run(sh.async_note(None, "nimbus_load_e1_selects", "mode", None, "drive"))
    asyncio.run(sh.async_note(None, "nimbus_load_e1_switches", "armed", True, True))
    assert sh.recent("e1")[-1] == {
        "time": sh.recent("e1")[-1]["time"],
        "part": "Solver tab",
        "key": "battery_need_premium",
        "old": 0.0,
        "new": 0.4,
    }
    assert len(sh.recent("e1")) == 3
