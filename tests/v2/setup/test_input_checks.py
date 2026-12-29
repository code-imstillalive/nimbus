"""The checks a setting must pass before Nimbus trusts it, and the small
pieces setup is built from: power units, energy counters offered as power,
frozen price signals, the household's NEM region, the pricing source
profiles, and the first-install flow (#1837).

Covers what lived in #1562, #1570, #1643, #1825, the frozen-price, pricing
source, NEM region and config-flow files.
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

install_ha_stubs()

pic = importlib.import_module("custom_components.nimbus_load.power_input_check")
prc = importlib.import_module("custom_components.nimbus_load.price_input_check")
pu = importlib.import_module("custom_components.nimbus_load.power_units")
nem = importlib.import_module("custom_components.nimbus_load.nem_region")
ps = importlib.import_module("custom_components.nimbus_load.pricing_source")
cf = importlib.import_module("custom_components.nimbus_load.config_flow")
const = importlib.import_module("custom_components.nimbus_load.const")


def _hass(units: dict, extra_attrs=None):
    def get(eid):
        if eid not in units:
            return None
        return SimpleNamespace(
            state="1",
            attributes={
                "unit_of_measurement": units[eid],
                **(extra_attrs or {}).get(eid, {}),
            },
        )

    return SimpleNamespace(states=SimpleNamespace(get=get))


# --- power units -----------------------------------------------------------------------


# --- energy counters offered as power ------------------------------------------------------


def _entry(options=None, subentries=()):
    return SimpleNamespace(
        options=options or {}, subentries={s.subentry_id: s for s in subentries}
    )


def _sub(sid, kind, title, **data):
    return SimpleNamespace(subentry_id=sid, subentry_type=kind, title=title, data=data)


def test_a_non_power_unit_is_found_in_every_power_field_but_not_on_a_temperature_signal(
    caplog, monkeypatch
):
    # test_a_non_power_unit_is_found_in_every_power_field_but_not_on_a_temperature_signal
    units = {
        "sensor.amps": "A",
        "sensor.kva": "kVA",
        "sensor.kwh": "kWh",
        "sensor.temp": "°C",
        "sensor.w": "W",
    }
    entry = _entry(
        {
            "solver_solar_power_sensor": "sensor.amps",
            "solver_battery_power_sensor": "sensor.kwh",
            const.CONF_GRID_SENSOR: "sensor.kva",
            const.CONF_SOLAR_SENSOR: "sensor.kwh",
        },
        [
            _sub(
                "t",
                const.SUBENTRY_TYPE_SIGNAL,
                "Outside",
                **{
                    const.CONF_LOAD_SENSOR: "sensor.temp",
                    const.CONF_SIGNAL_ROLE: const.SIGNAL_ROLE_TEMPERATURE,
                },
            ),
            _sub(
                "s",
                const.SUBENTRY_TYPE_SIGNAL,
                "Inverter",
                **{
                    const.CONF_LOAD_SENSOR: "sensor.amps",
                    const.CONF_SIGNAL_ROLE: "battery",
                },
            ),
            _sub(
                "l",
                const.SUBENTRY_TYPE_LOAD,
                "Pool",
                **{const.CONF_LOAD_SENSOR: "sensor.kwh"},
            ),
            _sub(
                "b",
                "battery_participant",
                "Car",
                battery_participant_power_sensor="sensor.kwh",
            ),
            _sub(
                "c",
                "controllable_load",
                "HW",
                controllable_load_power_sensor="sensor.w",
            ),
        ],
    )
    found = pic.find_non_power_unit_inputs(_hass(units), entry)
    assert found == [
        ("Solver settings: solar power sensor", "sensor.amps", "A"),
        ("Solver settings: battery power sensor", "sensor.kwh", "kWh"),
        ("Forecaster: grid sensor", "sensor.kva", "kVA"),
        ("Power Signal 'Inverter'", "sensor.amps", "A"),
        ("Battery 'Car'", "sensor.kwh", "kWh"),
    ]

    # test_each_warning_is_logged_once_per_entity
    caplog.clear()
    with monkeypatch.context() as mp:
        mp.setattr(pic, "_WARNED", set())
        mp.setattr(pic, "_WARNED_NON_POWER", set())
        mp.setattr(pic, "_WARNED_REFUSED", set())
        with caplog.at_level(logging.WARNING, logger=pic._LOGGER.name):
            for _ in range(2):
                pic.warn_ignored_once("sensor.a", "kWh", "battery")
                pic.warn_non_power_once("sensor.b", "A")
                pic.warn_refused_input_once("sensor.c", "kVA")
        assert len(caplog.records) == 3


# --- frozen price signals ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entity_id", "attrs", "unique_id", "why"),
    [
        (
            "sensor.lv_rate",
            {"source_field": "rateAllVar"},
            None,
            "source_field rateAllVar",
        ),
        ("sensor.lv_rate", {}, "x_rate_all_var", "unique id ends _rate_all_var"),
        ("sensor.lv_rate_all_var", {}, None, "entity id ends _rate_all_var"),
        ("sensor.flex_up", {"source_field": "costsFlexUp"}, "x_buy_flex_up", None),
    ],
)
def test_a_price_signal_that_never_changes_is_named_with_how_it_was_recognised(
    monkeypatch, entity_id, attrs, unique_id, why
):
    er = sys.modules["homeassistant.helpers.entity_registry"]
    monkeypatch.setattr(
        er,
        "async_get",
        lambda hass: SimpleNamespace(
            async_get=lambda eid: SimpleNamespace(unique_id=unique_id)
        ),
        raising=False,
    )
    hass = _hass({entity_id: "$/kWh"}, {entity_id: attrs})
    assert prc.frozen_rate_field(hass, entity_id) == why
    options = {const.CONF_SOLVER_IMPORT_PRICE_SENSOR: entity_id}
    assert prc.find_frozen_price_inputs(hass, options) == (
        [] if why is None else [("Solver settings: import price", entity_id, why)]
    )
    assert prc.frozen_price_field_errors(
        hass, options, [const.CONF_SOLVER_IMPORT_PRICE_SENSOR]
    ) == (
        {}
        if why is None
        else {const.CONF_SOLVER_IMPORT_PRICE_SENSOR: "frozen_price_signal"}
    )
    assert prc.frozen_rate_field(hass, None) is None


# --- price-field combinations (nimbus #2191) --------------------------------------------------


def test_a_half_set_loss_factor_pair_is_refused_but_both_or_neither_is_fine():
    tni, dlf = (
        const.CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
        const.CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
    )
    assert prc.price_combination_errors({tni: "sensor.tni"}) == {
        dlf: "loss_factor_pair_incomplete"
    }
    assert prc.price_combination_errors({dlf: "sensor.dlf"}) == {
        tni: "loss_factor_pair_incomplete"
    }
    assert prc.price_combination_errors({tni: "sensor.tni", dlf: "sensor.dlf"}) == {}
    assert prc.price_combination_errors({}) == {}


def test_the_same_entity_as_one_sources_buy_and_sell_price_is_refused():
    imp, exp = (
        const.CONF_SOLVER_IMPORT_PRICE_SENSOR,
        const.CONF_SOLVER_EXPORT_PRICE_SENSOR,
    )
    imp2, exp2 = (
        const.CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
        const.CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
    )
    assert prc.price_combination_errors({imp: "sensor.x", exp: "sensor.x"}) == {
        exp: "import_export_same_entity"
    }
    # Different sources' fields are unrelated -- no cross-position check.
    assert prc.price_combination_errors({imp: "sensor.x", exp2: "sensor.x"}) == {}
    # Each source pair is checked independently.
    assert prc.price_combination_errors(
        {imp: "sensor.x", exp: "sensor.x", imp2: "sensor.y", exp2: "sensor.y"}
    ) == {exp: "import_export_same_entity", exp2: "import_export_same_entity"}
    assert prc.price_combination_errors({imp: "sensor.x", exp: "sensor.y"}) == {}
    assert prc.price_combination_errors({imp: "sensor.x"}) == {}


def test_a_broken_registry_never_breaks_the_price_check(monkeypatch, providers):
    # test_a_broken_registry_never_breaks_the_price_check
    with monkeypatch.context() as mp:
        er = sys.modules["homeassistant.helpers.entity_registry"]
        mp.setattr(er, "async_get", lambda hass: 1 / 0, raising=False)
        assert prc.frozen_rate_field(_hass({"sensor.x": "$/kWh"}), "sensor.x") is None

    # --- the NEM region from an address -----------------------------------------------------------
    # test_the_region_and_postcode_prefix_come_from_the_geocoded_address
    for address, region, prefix in [
        ("12 Smith St, Brisbane City QLD 4000, Australia", "QLD1", "400"),
        ("1 Main Rd, Canberra ACT 2600", "NSW1", "260"),
        ("Hobart tas 7000", "TAS1", "700"),
        ("Perth WA 6000", None, "600"),  # not in the NEM
        ("Darwin NT 0800", None, "080"),
        ("1 King William St, Adelaide SA 5000", "SA1", "500"),
        # "Wantirna" holds "NT"; the state is the one beside the postcode.
        ("2 High St, Wantirna South VIC 3152", "VIC1", "315"),
        ("4 George St, Sydney NSW 2000", "NSW1", "200"),
        ("75001 Paris, France", None, None),
        ("Somewhere", None, None),
        (None, None, None),
    ]:
        assert nem.resolve_region_and_prefix(address) == (region, prefix)

    # test_a_postcode_setting_gives_the_region_and_prefix
    # nimbus #2133: set once in Configure when no single geocoded sensor
    # gives them; Australia Post's ranges, NT and WA outside the NEM.
    for postcode, region, prefix in [
        ("4000", "QLD1", "400"),
        ("9726", "QLD1", "972"),
        ("2000", "NSW1", "200"),
        ("2600", "NSW1", "260"),  # ACT
        ("0200", "NSW1", "020"),  # ACT
        ("3152", "VIC1", "315"),
        ("8001", "VIC1", "800"),
        ("5000", "SA1", "500"),
        ("7000", "TAS1", "700"),
        ("0800", None, "080"),  # NT
        ("6000", None, "600"),  # WA
        (" 4000 ", "QLD1", "400"),
        ("400", None, None),
        ("40001", None, None),
        ("QLD", None, None),
        (None, None, None),
    ]:
        assert nem.resolve_from_postcode(postcode) == (region, prefix), postcode

    # test_only_complete_profiles_are_offered
    providers["lv"] = {f: f"sensor.lv_{i}" for i, f in enumerate(ps.pa.LV_V2_PROFILE)}
    providers["express"] = {IMPORT: "sensor.ae_buy"}  # no export: not offered
    providers["core"] = {IMPORT: "sensor.amber_buy", EXPORT: "sensor.amber_sell"}
    profiles = ps.detected_profiles(None)
    assert list(profiles) == ["LocalVolts v2", "Amber Electric"]
    assert profiles["Amber Electric"] == {
        IMPORT: "sensor.amber_buy",
        EXPORT: "sensor.amber_sell",
        ARRAY: None,
    }

    # test_switching_profile_sets_its_sensors_and_clears_what_it_does_not_use
    profile = {IMPORT: "sensor.amber_buy", EXPORT: "sensor.amber_sell", ARRAY: None}
    options = ps.applied({IMPORT: "x", ARRAY: "sensor.lv_array", "other": 1}, profile)
    assert options == {
        IMPORT: "sensor.amber_buy",
        EXPORT: "sensor.amber_sell",
        "other": 1,
    }
    assert ps.active_label(options, {"Amber Electric": profile}) == "Amber Electric"
    assert (
        ps.active_label({IMPORT: "sensor.mine"}, {"Amber Electric": profile})
        == ps.MANUAL
    )
    status = ps.status(options, {"Amber Electric": profile})
    assert (
        status["import_price_sensor"] == "sensor.amber_buy"
        and "Amber Electric" in status["detected_providers"]
    )

    # test_a_profile_with_a_missing_or_unavailable_sensor_lists_the_problem
    # test_a_profile_with_a_missing_or_unavailable_sensor_lists_the_problem
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get={
                "sensor.b": SimpleNamespace(state="unavailable"),
                "sensor.c": SimpleNamespace(state="0.2"),
            }.get
        )
    )
    problems = ps.problems(
        hass, {IMPORT: "sensor.a", EXPORT: "sensor.b", ARRAY: None, "x": "sensor.c"}
    )
    assert problems == [
        f"{ps.pa.PRICING_FIELD_LABELS[IMPORT]}: sensor.a does not exist",
        f"{ps.pa.PRICING_FIELD_LABELS[EXPORT]}: sensor.b is unavailable",
    ]

    # --- the first install -------------------------------------------------------------------------------
    # test_installing_creates_the_hub_once_and_points_at_the_settings
    calls, flow = [], cf.NimbusConfigFlow()

    async def call(domain, service, data):
        calls.append(data["notification_id"])

    async def unique(uid):
        flow.uid = uid

    flow.hass = SimpleNamespace(services=SimpleNamespace(async_call=call))
    flow.async_set_unique_id = unique
    flow._abort_if_unique_id_configured = lambda: None
    created = asyncio.run(flow.async_step_user())
    assert created == {"type": "create_entry", "title": "Nimbus", "data": {}}
    assert flow.uid == const.DOMAIN and calls == ["nimbus_setup_incomplete"]
    kinds = cf.NimbusConfigFlow.async_get_supported_subentry_types(None)
    assert set(kinds) == {
        const.SUBENTRY_TYPE_LOAD,
        const.SUBENTRY_TYPE_SIGNAL,
        const.SUBENTRY_TYPE_POWER_SOURCE,
        const.SUBENTRY_TYPE_PV_STRING,
        const.SUBENTRY_TYPE_BATTERY_TOWER,
        const.SUBENTRY_TYPE_CONTROLLABLE_LOAD,
        const.SUBENTRY_TYPE_BATTERY_PARTICIPANT,
        const.SUBENTRY_TYPE_HOUSEHOLD_MEMBER,
    }
    assert (
        type(
            cf.NimbusConfigFlow.async_get_options_flow(SimpleNamespace(options={}))
        ).__name__
        == "NimbusHubOptionsFlow"
    )

    # test_the_region_is_read_from_the_one_geocoded_location_that_answers
    sd = importlib.import_module("custom_components.nimbus_load.sensor_discovery")

    def state(eid, value):
        return SimpleNamespace(entity_id=eid, state=value)

    phone = state(
        "sensor.phone_geocoded_location", "1 Queen St, Brisbane QLD 4000, Australia"
    )
    asleep = state("sensor.tablet_geocoded_location", "unavailable")
    assert sd.resolve_geocoded_region_and_prefix([phone, asleep]) == (
        nem.resolve_region_and_prefix(phone.state)
    )
    other = state(
        "sensor.car_geocoded_location", "1 George St, Sydney NSW 2000, Australia"
    )
    assert sd.resolve_geocoded_region_and_prefix([phone, other]) == (None, None)
    assert sd.resolve_geocoded_region_and_prefix([asleep]) == (None, None)

    # test_a_phone_that_travels_says_nothing_about_the_home (nimbus-issues 53):
    # either app's spelling of where it is; the phone left at home still counts.
    home = (-27.47, 153.03)
    away = SimpleNamespace(
        entity_id="sensor.phone_geocoded_location",
        state="1 Elizabeth St, Hobart TAS 7000, Australia",
        attributes={"Location": [-42.88, 147.33]},
    )
    here = SimpleNamespace(
        entity_id="sensor.tablet_geocoded_location",
        state="1 Queen St, Brisbane QLD 4000, Australia",
        attributes={"location": [-27.5, 153.0]},
    )
    assert sd.resolve_geocoded_region_and_prefix([away], home) == (None, None)
    assert sd.resolve_geocoded_region_and_prefix([away, here], home) == ("QLD1", "400")
    assert sd.resolve_geocoded_region_and_prefix([phone], home) == ("QLD1", "400")


# --- the pricing source profiles ------------------------------------------------------------------


@pytest.fixture
def providers(monkeypatch):
    found = {"lv": {}, "express": {}, "core": {}}
    monkeypatch.setattr(ps.pa, "detect_localvolts_v2_profile", lambda hass: found["lv"])
    monkeypatch.setattr(
        ps.pa, "detect_amber_express_profile", lambda hass: found["express"]
    )
    monkeypatch.setattr(ps.pa, "detect_amber_core_profile", lambda hass: found["core"])
    return found


IMPORT, EXPORT, ARRAY = (
    const.CONF_SOLVER_IMPORT_PRICE_SENSOR,
    const.CONF_SOLVER_EXPORT_PRICE_SENSOR,
    const.CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
)
