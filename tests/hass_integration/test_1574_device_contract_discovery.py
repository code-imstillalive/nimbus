"""nimbus #1574, DC-005 step 5a on real Home Assistant: discovery, the
confirmation and the validated source switch.

What this pins:
- discovery writes nothing and calls no service (DC-R13, DC-R15);
- a provider is found by its unique_id, so a renamed entity is still found;
- confirming is refused in legacy, on a moved revision and for anything
  discovery did not offer, each time leaving the store as it was;
- a switch to a source DC-002 cannot read (no entity, a refused unit) is
  refused and changes nothing; a readable one is committed as a new revision,
  confirmed, and today's settings are untouched in shadow.
Synthetic settings only (household: "100% safe").
"""

from __future__ import annotations

import copy
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nimbus_load import device_contract_ha, device_storage
from custom_components.nimbus_load.const import DOMAIN

OPTIONS = {
    "grid_sensor": "sensor.meter_power",
    "solver_import_price_sensor": "sensor.buy",
    "solver_export_price_sensor": "sensor.sell",
}
PREFS = {
    "energy_sources": [
        {
            "type": "grid",
            "stat_energy_from": "sensor.grid_in_kwh",
            "stat_rate": "sensor.meter_power",
            "entity_energy_price": "sensor.ed_buy",
        }
    ]
}


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    hass.config.currency = "AUD"
    entry = MockConfigEntry(
        domain=DOMAIN, title="Nimbus (1574 discovery)", data={}, options=dict(OPTIONS)
    )
    entry.add_to_hass(hass)
    return entry


def _prefs(prefs):
    return patch.object(
        device_contract_ha, "_async_energy_prefs", return_value=copy.deepcopy(prefs)
    )


def _stored(hass_storage, entry):
    return hass_storage.get(device_storage.store_key(entry.entry_id), {}).get("data")


async def test_confirming_in_legacy_is_refused(hass: HomeAssistant, hass_storage):
    entry = await _setup(hass)
    with _prefs(PREFS):
        out = await device_contract_ha.async_confirm(
            hass,
            entry,
            0,
            [{"kind": "fill", "device": "grid", "role": "import_energy"}],
        )
    assert out == {"ok": False, "code": "choose_shadow_first", "mode": "legacy"}
    assert _stored(hass_storage, entry) is None

    # test_the_proposal_needs_no_entry
    # DC-007 slice 1 (#1574): the new-install setup shows the proposal before
    # the hub exists. Without a stored document, the service's proposal is
    # exactly the entry-free one, and making it writes nothing.
    with _prefs(PREFS):
        proposal, regs = await device_contract_ha.async_propose(hass)
        out = await device_contract_ha.async_discover(hass, entry)
    assert out["document"] == proposal.document
    assert out["questions"] == proposal.questions
    assert {d["id"] for d in proposal.document["devices"]} >= {"grid"}
    assert isinstance(regs, dict)
    assert _stored(hass_storage, entry) is None

    # test_add_nimbus_shows_the_site_it_found_and_saves_what_was_kept
    # DC-007 slice 1: *Add Nimbus* runs discovery, shows each device, asks the
    # open questions, and creates the hub carrying the confirmed document.
    # The hub's own setup is patched out here; the part below adopts it.
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.nimbus_load import config_flow

    # Nimbus is one hub per Home Assistant (single_config_entry), so the
    # entry above goes first, as on a fresh install.
    assert await hass.config_entries.async_remove(entry.entry_id)
    with (
        _prefs(PREFS),
        patch("custom_components.nimbus_load.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        seen = []
        while result["type"] == FlowResultType.FORM:
            seen.append(result["step_id"])
            answer = {}
            if result["step_id"] == "device":
                answer = {"keep": True}
            elif result["step_id"] == "question":
                answer = {"source": "skip"}
            elif result["step_id"] == "capacity":
                answer = {"capacity_kwh": 10.0, "basis": "usable"}
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], answer
            )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert seen[0] == "device" and seen[-1] == "finish"
    pending = result["result"].data[config_flow.PENDING_DEVICE_DOCUMENT]
    # HA sets the new hub up with the setup it bound at load, so remove it
    # once checked: nothing it starts may outlive the test.
    await hass.async_block_till_done()
    assert await hass.config_entries.async_remove(result["result"].entry_id)
    assert {d["id"] for d in pending["devices"]} >= {"grid", "load_house"}
    assert all(
        b["provenance"]["confirmed"]
        for d in pending["devices"]
        for b in (d.get("bindings") or {}).values()
    )

    # test_a_new_home_is_asked_for_the_sensors_beside_its_meters
    # 27 Dec 2026, a brand-new install walked through: the Energy Dashboard names
    # no battery level and no house power, and both sat in the inverter's own
    # integration. Offered from there, never from a phone or a calculated sensor.
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    inverter = MockConfigEntry(domain="some_inverter")
    inverter.add_to_hass(hass)
    phone = MockConfigEntry(domain="mobile_app")
    phone.add_to_hass(hass)

    def sensor(owner, name, value, unit, device_class):
        found = registry.async_get_or_create(
            "sensor", owner.domain, name, config_entry=owner, original_name=name
        )
        hass.states.async_set(
            found.entity_id,
            value,
            {"unit_of_measurement": unit, "device_class": device_class},
        )
        return found.entity_id

    imported = sensor(inverter, "Real energy consumed", "9", "kWh", "energy")
    # A level for each module never pushes the whole battery's off the list, and
    # none is left out (Mark Purcell, 27 Dec 2026).
    modules = [
        sensor(inverter, f"A module {n} level", str(40 + n), "%", "battery")
        for n in range(1, 11)
    ]
    level = sensor(inverter, "State of charge", "55", "%", "battery")
    house_kw = sensor(inverter, "Power load consumed", "410", "W", "power")
    sensor(inverter, "Power load", "-410", "W", "power")  # the other sign
    sensor(inverter, "Power grid", "120", "W", "power")
    sensor(phone, "Battery level", "80", "%", "battery")
    prefs = {
        "energy_sources": [
            {"type": "grid", "stat_energy_from": imported},
            {"type": "battery", "stat_energy_from": "sensor.out_kwh"},
        ]
    }
    asked = {}
    with (
        _prefs(prefs),
        patch("custom_components.nimbus_load.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        while result["type"] == FlowResultType.FORM:
            answer = {}
            if result["step_id"] == "device":
                # The house has nothing found yet, so it is asked, not shown.
                assert result["description_placeholders"]["name"] != "Whole house"
                answer = {"keep": True}
            elif result["step_id"] == "question":
                field = result["data_schema"].schema["source"]
                choices = [o["value"] for o in field.config["options"]]
                asked[result["description_placeholders"]["name"]] = choices
                shown = field.config["options"][0]["label"]
                assert shown in (
                    f"{level}: 55 % ({level})",
                    f"{house_kw}: 410 W ({house_kw})",
                )
                answer = {"source": choices[0]}
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], answer
            )
    assert asked["Whole house"] == [house_kw, "skip"]
    assert asked["Battery"][0] == level and asked["Battery"][-1] == "skip"
    assert sorted(asked["Battery"][1:-1]) == sorted(modules)
    home = result["result"].data[config_flow.PENDING_DEVICE_DOCUMENT]
    await hass.async_block_till_done()
    assert await hass.config_entries.async_remove(result["result"].entry_id)
    found = {
        (d["id"], role): b["source"].get("entity_id")
        for d in home["devices"]
        for role, b in (d.get("bindings") or {}).items()
    }
    assert found["load_house", "power"] == house_kw
    assert found["battery", "soc"] == level
    # The house sensor becomes the Power Signal that forecasts it, once.
    from custom_components.nimbus_load import _add_whole_house_signal

    new = MockConfigEntry(domain=DOMAIN, title="Nimbus (new home)", data={})
    new.add_to_hass(hass)
    for _ in range(2):
        _add_whole_house_signal(hass, new, home)
    (signal,) = new.subentries.values()
    assert signal.subentry_type == "power_signal"
    assert signal.data["load_sensor"] == house_kw
    assert await hass.config_entries.async_remove(new.entry_id)

    # test_a_new_install_adopts_its_site_in_shadow
    # The first setup commits that document as revision 1 in `shadow` (DC-008:
    # not `active` by default yet) and writes the settings it implies.
    fresh = MockConfigEntry(domain=DOMAIN, title="Nimbus (new install)", data={})
    fresh.add_to_hass(hass)
    hass.states.async_set("sensor.meter_power", "1.2", {"unit_of_measurement": "kW"})
    adopted = await device_contract_ha.async_adopt_new_install(hass, fresh, pending)
    assert adopted["ok"] is True and adopted["mode"] == "shadow", adopted
    stored = _stored(hass_storage, fresh)
    assert stored["mode"] == "shadow"
    grid = next(d for d in stored["document"]["devices"] if d["id"] == "grid")
    # Each hub binding now names the setting it fills (with_setting_paths).
    assert grid["bindings"]["power"]["provenance"]["source_path"] == (
        "options.grid_sensor"
    )
    assert fresh.options.get("grid_sensor") == "sensor.meter_power"
    again = await device_contract_ha.async_adopt_new_install(hass, fresh, pending)
    assert again == {"ok": False, "code": "already_set_up", "mode": "shadow"}
    # Mark Purcell, #2107: if the settings can't be written after the commit,
    # the hub goes back to `legacy` rather than stay in `shadow` on a document
    # its settings don't match.
    broken = MockConfigEntry(domain=DOMAIN, title="Nimbus (write fails)", data={})
    broken.add_to_hass(hass)
    with patch.object(
        device_contract_ha,
        "_async_write_views",
        return_value=("number_not_written", False),
    ):
        failed = await device_contract_ha.async_adopt_new_install(hass, broken, pending)
    assert failed["ok"] is False and failed["mode"] == "legacy", failed
    assert _stored(hass_storage, broken)["mode"] == "legacy"

    # The settings it wrote reload the entry; unload it at the end.
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(fresh.entry_id)
    await hass.async_block_till_done()


async def _shadow(hass, entry):
    result = await device_contract_ha.async_set_mode(hass, entry, "shadow")
    assert result["ok"] is True, result
    return result["revision"]


async def test_a_moved_revision_or_an_unoffered_choice_changes_nothing(
    hass: HomeAssistant, hass_storage
):
    entry = await _setup(hass)
    revision = await _shadow(hass, entry)
    before = copy.deepcopy(_stored(hass_storage, entry))
    with _prefs(PREFS):
        moved = await device_contract_ha.async_confirm(
            hass, entry, revision + 5, [{"kind": "fill", "device": "grid"}]
        )
        assert moved["code"] == "revision_conflict"
        unoffered = await device_contract_ha.async_confirm(
            hass,
            entry,
            revision,
            [
                {
                    "kind": "fill",
                    "device": "grid",
                    "role": "export_energy",
                    "entity_id": "sensor.anything",
                }
            ],
        )
    assert unoffered["code"] == "choice_refused"
    assert unoffered["refused"][0]["reason"] == "not_offered"
    assert _stored(hass_storage, entry) == before


async def test_rediscovery_offers_the_energy_and_an_alternative_price(
    hass: HomeAssistant, hass_storage
):
    entry = await _setup(hass)
    await _shadow(hass, entry)
    with _prefs(PREFS):
        out = await device_contract_ha.async_discover(hass, entry)
    kinds = {(d["kind"], d.get("role")) for d in out["differences"]}
    assert ("fill", "import_energy") in kinds
    assert ("alternative", "import_price") in kinds
    # The stored grid power is the Energy Dashboard's own power sensor.
    assert ("alternative", "power") not in kinds


async def test_a_switch_to_a_price_in_kilowatts_is_refused(
    hass: HomeAssistant, hass_storage
):
    entry = await _setup(hass)
    revision = await _shadow(hass, entry)
    hass.states.async_set("sensor.ed_buy", "0.31", {"unit_of_measurement": "kW"})
    choice = {
        "kind": "alternative",
        "device": "grid",
        "role": "import_price",
        "entity_id": "sensor.ed_buy",
    }
    with _prefs(PREFS):
        out = await device_contract_ha.async_confirm(hass, entry, revision, [choice])
    assert out["code"] == "binding_refused"
    assert out["refused"][0]["reason"] == "unit_not_price"
    assert _stored(hass_storage, entry)["revision"] == revision


async def test_a_readable_switch_commits_a_confirmed_revision_in_shadow(
    hass: HomeAssistant, hass_storage
):
    entry = await _setup(hass)
    revision = await _shadow(hass, entry)
    hass.states.async_set("sensor.ed_buy", "0.31", {"unit_of_measurement": "AUD/kWh"})
    choices = [
        {
            "kind": "alternative",
            "device": "grid",
            "role": "import_price",
            "entity_id": "sensor.ed_buy",
        },
        {
            "kind": "fill",
            "device": "grid",
            "role": "import_energy",
            "entity_id": "sensor.grid_in_kwh",
        },
    ]
    with (
        _prefs(PREFS),
        # The recorder is not loaded here: a statistic binding is flagged as
        # not validated, never refused on that account.
        patch.object(device_contract_ha, "_async_statistics", return_value=None),
        patch("homeassistant.core.ServiceRegistry.async_call") as calls,
    ):
        out = await device_contract_ha.async_confirm(hass, entry, revision, choices)
    assert calls.call_count == 0
    assert out["ok"] is True, out
    assert out["revision"] == revision + 1
    assert {(c["device"], c["role"]) for c in out["changed"]} == {
        ("grid", "import_price"),
        ("grid", "import_energy"),
    }
    assert [f["reason"] for f in out["flags"]] == ["statistics_not_readable"]
    doc = _stored(hass_storage, entry)["document"]
    grid = next(d for d in doc["devices"] if d["id"] == "grid")
    assert grid["bindings"]["import_price"]["source"]["entity_id"] == "sensor.ed_buy"
    assert grid["bindings"]["import_price"]["provenance"]["confirmed"] is True
    assert grid["bindings"]["import_energy"]["provenance"]["confirmed"] is True
    # Shadow: today's settings stay master.
    assert dict(entry.options) == OPTIONS
