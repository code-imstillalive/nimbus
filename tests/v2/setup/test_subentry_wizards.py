"""The "+ Add" wizards for a hub's parts: each one creates its part, opens
again on reconfigure with what was saved, names the part sensibly, and
refuses what cannot work (#1837).

Covers what lived in #467, #563, #809/#811, #1067, #1562 and the subentry
flow files.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import voluptuous as vol

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

const = importlib.import_module("custom_components.nimbus_load.const")
flows = importlib.import_module("custom_components.nimbus_load.flows")
RECONFIGURE = sys.modules["homeassistant.config_entries"].SOURCE_RECONFIGURE


def _mod(name):
    return importlib.import_module(f"custom_components.nimbus_load.flows.{name}")


PARTICIPANT = {
    const.CONF_BATTERY_PARTICIPANT_NAME: "Car",
    const.CONF_BATTERY_PARTICIPANT_CAPACITY_KWH: 60.0,
    const.CONF_BATTERY_PARTICIPANT_SOC_SENSOR: "sensor.car_soc",
    const.CONF_BATTERY_PARTICIPANT_POWER_SENSOR: "sensor.car_power",
    const.CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE: True,
    const.CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW: 7.0,
    const.CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW: 5.0,
    const.CONF_BATTERY_PARTICIPANT_MIN_SOC_PERCENT: 20.0,
    const.CONF_BATTERY_PARTICIPANT_MAX_SOC_PERCENT: 100.0,
    const.CONF_BATTERY_PARTICIPANT_EFFICIENCY_PERCENT: 92.0,
}

# module, handler, a complete answer, the title it gets
WIZARDS = {
    "load": (
        "load_subentry",
        "NimbusLoadSubentryFlowHandler",
        {const.CONF_LOAD_SENSOR: "sensor.pool_power"},
        "Pool pump power",
    ),
    "signal": (
        "signal_subentry",
        "NimbusSignalSubentryFlowHandler",
        {
            const.CONF_LOAD_SENSOR: "sensor.pool_power",
            const.CONF_SIGNAL_ROLE: "battery",
        },
        "Pool pump power",
    ),
    "controllable_load": (
        "controllable_load_subentry",
        "NimbusControllableLoadSubentryFlowHandler",
        {
            const.CONF_CONTROLLABLE_LOAD_NAME: "Hot water",
            const.CONF_CONTROLLABLE_LOAD_KIND: "deferrable",
        },
        "Hot water",
    ),
    "battery_participant": (
        "battery_participant_subentry",
        "NimbusBatteryParticipantSubentryFlowHandler",
        PARTICIPANT,
        "Car",
    ),
    "pv_string": (
        "pv_string_subentry",
        "NimbusPvStringSubentryFlowHandler",
        {const.CONF_PV_STRING_ENTITY: "sensor.pool_power"},
        "Pool pump power",
    ),
    "power_source": (
        "power_source_subentry",
        "NimbusPowerSourceSubentryFlowHandler",
        {const.CONF_POWER_SOURCE_NAME: "Generator"},
        "Generator",
    ),
    "battery_tower": (
        "battery_tower_subentry",
        "NimbusBatteryTowerSubentryFlowHandler",
        {const.CONF_BATTERY_TOWER_SOC_SENSOR: "sensor.tower_soc"},
        "Tower 1",
    ),
}

STATES = {
    "sensor.pool_power": SimpleNamespace(
        state="1",
        attributes={"friendly_name": "Pool pump power", "unit_of_measurement": "W"},
    ),
    "sensor.tower_soc": SimpleNamespace(
        state="50", attributes={"friendly_name": "Tower 1 SoC"}
    ),
}


def _flow(kind, *, subentries=None, reconfigure=None, states=None):
    module, handler, _answer, _title = WIZARDS[kind]
    m = _mod(module)
    flow = getattr(m, handler)()
    entry = SimpleNamespace(entry_id="hub1", options={}, subentries=subentries or {})
    flow.hass = SimpleNamespace(
        states=SimpleNamespace(get=(states or STATES).get),
        config=SimpleNamespace(currency="AUD"),
    )
    flow.source = RECONFIGURE if reconfigure is not None else "user"
    flow._get_entry = lambda: entry
    flow._get_reconfigure_subentry = lambda: reconfigure
    return flow, m


@pytest.fixture(autouse=True)
def quiet_checks(monkeypatch):
    for kind in ("load", "signal"):
        monkeypatch.setattr(
            _mod(WIZARDS[kind][0]),
            "energy_unit_field_errors",
            lambda hass, ui, fields: {},
        )

    async def no_suggestion(hass):
        return None

    monkeypatch.setattr(
        _mod("battery_tower_subentry"),
        "_energy_dashboard_soc_suggestion",
        no_suggestion,
    )


def test_each_wizard_creates_its_part_with_a_sensible_name():
    # test_each_wizard_creates_its_part_with_a_sensible_name
    for kind in sorted(WIZARDS):
        flow, _m = _flow(kind)
        form = asyncio.run(flow.async_step_user())
        assert form["type"] == "form" and form["step_id"] == "user"
        answer, title = WIZARDS[kind][2], WIZARDS[kind][3]
        created = asyncio.run(flow.async_step_user(dict(answer)))
        assert created == {"type": "create_entry", "title": title, "data": answer}

    # test_reconfigure_opens_with_what_was_saved_and_updates_in_place
    for kind in sorted(WIZARDS):
        answer = WIZARDS[kind][2]
        saved = SimpleNamespace(subentry_id="s1", data=dict(answer), subentry_type=kind)
        flow, _m = _flow(kind, reconfigure=saved)
        form = asyncio.run(flow.async_step_reconfigure())
        defaults = {}
        for marker in form["data_schema"].schema:
            default = getattr(marker, "default", vol.UNDEFINED)
            suggested = (getattr(marker, "description", None) or {}).get(
                "suggested_value"
            )
            value = default() if default is not vol.UNDEFINED else suggested
            if value is not None:
                defaults[str(marker)] = value
        assert {k: v for k, v in answer.items() if k in defaults} == {
            k: defaults[k] for k in answer if k in defaults
        }
        assert set(answer) <= set(defaults) or kind in ("load", "signal", "pv_string")
        updated = asyncio.run(flow.async_step_reconfigure(dict(answer)))
        assert updated["type"] == "update_and_abort"

    # test_a_sensor_another_forecaster_already_uses_is_refused
    for kind in ["load", "signal"]:
        other = SimpleNamespace(
            subentry_id="other",
            subentry_type=const.SUBENTRY_TYPE_LOAD,
            data={const.CONF_LOAD_SENSOR: "sensor.pool_power"},
        )
        flow, _m = _flow(kind, subentries={"other": other})
        refused = asyncio.run(flow.async_step_user(dict(WIZARDS[kind][2])))
        assert refused["errors"] == {"load_sensor": "duplicate_source_sensor"}
        # Reconfiguring that same forecaster with its own sensor is fine.
        flow, _m = _flow(kind, subentries={"other": other}, reconfigure=other)
        assert (
            asyncio.run(flow.async_step_user(dict(WIZARDS[kind][2])))["type"]
            == "update_and_abort"
        )

    # test_a_signal_can_be_part_of_one_circuit_one_tier_deep
    # nimbus #2293: "Pool pump" part of "Circuit 1". Only top-level plain
    # signals are offered; a circuit with sub-devices gets no question; a
    # removed parent counts as none.
    def sig(sid, title, **data):
        return SimpleNamespace(
            subentry_id=sid,
            subentry_type="power_signal",
            title=title,
            data={const.CONF_LOAD_SENSOR: f"sensor.{sid}", **data},
        )

    c1, grid = sig("c1", "Circuit 1"), sig("g", "Grid", signal_role="grid")
    pool = sig("pool", "Pool pump", part_of="c1")
    fridge = SimpleNamespace(
        subentry_id="fr", subentry_type="load", title="Fridge", data={}
    )
    subs = {"c1": c1, "g": grid, "pool": pool, "fr": fridge}
    parents = flows.part_of_parents
    entry = SimpleNamespace(subentries=subs)
    both = [("c1", "Circuit 1"), ("fr", "Fridge")]
    assert parents(entry, None) == both
    assert parents(entry, "pool") == both
    assert parents(entry, "c1") == []
    assert parents(entry, "fr") == [("c1", "Circuit 1")]
    orphan = SimpleNamespace(subentries={"pool": sig("pool", "Pool", part_of="gone")})
    assert parents(orphan, None) == [("pool", "Pool")]
    flow, _m = _flow("signal", subentries=subs)
    answer = {const.CONF_LOAD_SENSOR: "sensor.pool_power", "part_of": "c1"}
    assert asyncio.run(flow.async_step_user(dict(answer)))["data"] == answer
    flow, _m = _flow("signal", subentries=subs)
    battery = {**answer, const.CONF_SIGNAL_ROLE: "battery"}
    saved = asyncio.run(flow.async_step_user(battery))["data"]
    assert "part_of" not in saved

    # test_the_energy_dashboards_upstream_device_is_suggested
    # The household sets "Upstream device" in the Energy Dashboard; Nimbus
    # names it under the question, matched by the power statistic or by
    # the same Home Assistant device. Only a hint: nothing is selected.
    row = SimpleNamespace
    items = [
        row(stat="sensor.c1_kwh", rate="sensor.c1_w", included_in=None),
        row(stat="sensor.pool_kwh", rate=None, included_in="sensor.c1_kwh"),
    ]
    devices = {"sensor.pool_kwh": "d_pool", "sensor.pool_w": "d_pool"}
    suggest = flows.energy_parent_suggestion
    offered = [("c1", "Circuit 1"), ("fr", "Fridge")]
    sensors = {"c1": "sensor.c1_w", "fr": "sensor.fr_w"}
    assert suggest(items, "sensor.pool_w", offered, sensors, devices.get) == "c1"
    assert suggest(items, "sensor.c1_w", offered, sensors, devices.get) is None
    assert suggest(items, "sensor.pool_w", offered[1:], sensors, devices.get) is None
    assert suggest([], "sensor.pool_w", offered, sensors, devices.get) is None

    # test_names_fall_back_sensibly
    for kind, answer, states, title in [
        ("load", {const.CONF_LOAD_SENSOR: "sensor.unnamed"}, {}, "sensor.unnamed"),
        (
            "pv_string",
            {
                const.CONF_PV_STRING_ENTITY: "sensor.pool_power",
                const.CONF_PV_STRING_LABEL: "East roof",
            },
            STATES,
            "East roof",
        ),
        (
            "pv_string",
            {const.CONF_PV_STRING_ENTITY: "sensor.unnamed"},
            {},
            "sensor.unnamed",
        ),
        ("battery_tower", {}, {}, None),
        (
            "battery_tower",
            {const.CONF_BATTERY_TOWER_SOC_SENSOR: "sensor.x"},
            {"sensor.x": SimpleNamespace(attributes={})},
            None,
        ),
        (
            "battery_tower",
            {const.CONF_BATTERY_TOWER_SOC_SENSOR: "sensor.x"},
            {"sensor.x": SimpleNamespace(attributes={"friendly_name": "Garage soc"})},
            "Garage",
        ),
        (
            "battery_tower",
            {const.CONF_BATTERY_TOWER_SOC_SENSOR: "sensor.x"},
            {"sensor.x": SimpleNamespace(attributes={"friendly_name": "Garage pack"})},
            "Garage pack",
        ),
    ]:
        flow, m = _flow(kind, states=states)
        created = asyncio.run(flow.async_step_user(dict(answer)))
        assert created["title"] == (title or m._TITLE_FALLBACK)

    # test_only_load_and_signal_forecasters_can_collide
    subs = {
        "a": SimpleNamespace(
            subentry_id="a",
            subentry_type=const.SUBENTRY_TYPE_CONTROLLABLE_LOAD,
            data={const.CONF_LOAD_SENSOR: "sensor.p"},
        ),
        "b": SimpleNamespace(
            subentry_id="b",
            subentry_type=const.SUBENTRY_TYPE_SIGNAL,
            data={const.CONF_LOAD_SENSOR: "sensor.p"},
        ),
    }
    entry = SimpleNamespace(subentries=subs)
    assert (
        flows.find_subentry_sharing_source_sensor(entry, "sensor.p").subentry_id == "b"
    )
    assert (
        flows.find_subentry_sharing_source_sensor(
            entry, "sensor.p", exclude_subentry_id="b"
        )
        is None
    )
    assert flows.find_subentry_sharing_source_sensor(entry, "sensor.q") is None

    # test_a_participant_can_be_here_by_any_kind_of_entity_and_listed_states
    availability = importlib.import_module("custom_components.nimbus_load.availability")
    schema = _mod("battery_participant_subentry")._schema({})
    fields = {str(k): k for k in schema.schema}
    entity = fields[const.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY]
    assert list(schema.schema[entity].config["domain"]) == list(availability.DOMAINS)
    assert "battery_participant_available_states" in fields
    root = Path(availability.__file__).resolve().parent
    for name in ("strings.json", "translations/en.json"):
        assert '"battery_participant_available_states"' in (root / name).read_text(
            encoding="utf-8"
        )

    # test_the_charger_model_fields_are_on_the_form_with_a_label_and_help
    # (#2652): every setting the model reads is offered, optional, and
    # labelled; nothing is pre-filled, so a blank form turns nothing on.
    ev = importlib.import_module(
        "custom_components.nimbus_load.solver_inputs.ev_availability"
    )
    model_fields = {
        value
        for name, value in vars(const).items()
        if name.startswith("CONF_BATTERY_PARTICIPANT_")
        and any(
            part in name
            for part in (
                "_AWAY_",
                "_RETURN_BY_",
                "_CHARGER_CAR_",
                "_SESSION_",
                "_SECOND_",
                "_PLUGGED_",
            )
        )
    }
    assert len(model_fields) == 23 and set(ev.MODEL_KEYS) < model_fields
    strings = json.loads((root / "strings.json").read_text(encoding="utf-8"))
    assert set(
        strings["selector"][const.CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_AFTER_SWAP][
            "options"
        ]
    ) == {
        const.PARTICIPANT_AFTER_SWAP_BOTH,
        const.PARTICIPANT_AFTER_SWAP_DISCHARGE_ONLY,
    }
    user_step = json.loads((root / "strings.json").read_text(encoding="utf-8"))[
        "config_subentries"
    ]["battery_participant"]["step"]["user"]
    for key in model_fields:
        assert not isinstance(fields[key], vol.Required), key
        assert user_step["data"][key].strip() and user_step["data_description"][key]
    assert not ev.model_configured(schema(dict(PARTICIPANT)))


@pytest.mark.parametrize(
    ("module", "saved", "cleared"),
    [
        (
            "battery_participant_subentry",
            {
                **PARTICIPANT,
                const.CONF_BATTERY_PARTICIPANT_DEPARTURE_HOUR: 7.0,
                const.CONF_BATTERY_PARTICIPANT_MUST_HAVE_SOC_BY_DEPARTURE_PERCENT: 80.0,
            },
            (
                const.CONF_BATTERY_PARTICIPANT_DEPARTURE_HOUR,
                const.CONF_BATTERY_PARTICIPANT_MUST_HAVE_SOC_BY_DEPARTURE_PERCENT,
            ),
        ),
        (
            "controllable_load_subentry",
            {
                const.CONF_CONTROLLABLE_LOAD_NAME: "Pool",
                const.CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY: "switch.pool",
            },
            (const.CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY,),
        ),
        (
            "load_subentry",
            {
                const.CONF_LOAD_SENSOR: "sensor.pool_power",
                const.CONF_SCHEDULE_START_HOUR: 9.0,
                const.CONF_SCHEDULE_END_HOUR: 15.0,
            },
            (const.CONF_SCHEDULE_START_HOUR, const.CONF_SCHEDULE_END_HOUR),
        ),
    ],
)
def test_a_cleared_optional_setting_stays_cleared_on_save(module, saved, cleared):
    """Reopening a part shows what was saved; emptying an optional field and
    saving removes it. The form had the saved value as the field's default,
    so the empty field (omitted by Home Assistant) came back filled: a
    tester could not remove an EV's departure hour and required SoC."""
    schema = _mod(module)._schema(saved)
    shown = {}
    for k in schema.schema:
        if str(k) in cleared:
            default = getattr(k, "default", vol.UNDEFINED)
            suggested = (getattr(k, "description", None) or {}).get("suggested_value")
            shown[str(k)] = default() if default is not vol.UNDEFINED else suggested
    assert all(shown[k] == saved[k] for k in cleared), shown
    submitted = {k: v for k, v in saved.items() if k not in cleared}
    result = schema(submitted)
    assert not set(cleared) & set(result), result
    # A number box without `step` takes Home Assistant's default step of 1,
    # so the browser refused 0.15 $/kWh or 7.4 kW (a tester, 27 Nov 2026).
    # Every number box chooses its step; only minutes are left whole.
    for marker, field in schema.schema.items():
        config = getattr(field, "config", None)
        if not isinstance(config, dict) or "domain" in config or "options" in config:
            continue
        if "min" in config and config.get("unit_of_measurement") != "min":
            assert "step" in config, (str(marker), config)
