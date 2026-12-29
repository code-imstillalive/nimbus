"""nimbus #1800 on real Home Assistant: the wizard's battery and grid answers
are written through the Nimbus number entity's own async_set_native_value,
found by unique_id in the real entity registry, and only when the registry
says the entity belongs to nimbus_load. A placeholder reads as blank; an
entity that is missing, not loaded or another integration's is skipped,
never written (DC-R15: setup never operates equipment)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nimbus_load import household_members
from custom_components.nimbus_load.const import DOMAIN
from custom_components.nimbus_load.flows import live_numbers


class _Entity:
    def __init__(self) -> None:
        self.written: list[float] = []

    async def async_set_native_value(self, value: float) -> None:
        self.written.append(value)


class _Component:
    def __init__(self, entities: dict[str, _Entity]) -> None:
        self._entities = entities

    def get_entity(self, entity_id: str):
        return self._entities.get(entity_id)


async def test_only_a_loaded_nimbus_entity_is_written(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, title="Nimbus (1800)", data={})
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    cap = reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{entry.entry_id}_solver_battery_capacity_kwh",
        config_entry=entry,
    )
    chg = reg.async_get_or_create(
        "number", DOMAIN, f"{entry.entry_id}_solver_max_charge_kw", config_entry=entry
    )
    # Same unique_id shape, another integration: must never be written.
    foreign = reg.async_get_or_create(
        "number", "sungrow", f"{entry.entry_id}_solver_max_discharge_kw"
    )
    hass.states.async_set(cap.entity_id, "0.1")
    hass.states.async_set(chg.entity_id, "40.0")
    cap_entity, foreign_entity = _Entity(), _Entity()
    hass.data.setdefault("entity_components", {})["number"] = _Component(
        {cap.entity_id: cap_entity, foreign.entity_id: foreign_entity}
    )

    assert (
        live_numbers.current_value(hass, entry.entry_id, "solver_battery_capacity_kwh")
        is None
    )
    assert (
        live_numbers.current_value(hass, entry.entry_id, "solver_max_charge_kw") == 40.0
    )

    skipped = await live_numbers.async_apply(
        hass,
        entry.entry_id,
        {
            "solver_battery_capacity_kwh": 119.7,
            "solver_max_charge_kw": 40.0,  # registered but not loaded
            "solver_max_discharge_kw": 40.0,  # only another integration's
            "solver_grid_max_import_kw": 60.0,  # not registered
        },
    )
    assert cap_entity.written == [119.7]
    assert foreign_entity.written == []
    assert sorted(skipped) == [
        "solver_grid_max_import_kw",
        "solver_max_charge_kw",
        "solver_max_discharge_kw",
    ]

    # test_who_is_home_tonight_and_on_past_nights (26 Dec 2026): household
    # members are Nimbus subentries, not Home Assistant users.
    await hass.config.async_set_time_zone("Australia/Brisbane")
    people = MockConfigEntry(
        domain=DOMAIN,
        data={},
        subentries_data=[
            ConfigSubentryData(
                data={
                    "household_member_name": name,
                    "household_member_usual_days": days,
                    **more,
                },
                subentry_type="household_member",
                title=name,
                unique_id=None,
            )
            for name, days, more in (
                ("Alex", ["thu", "fri", "sat"], {}),
                ("Guests", [], {}),
                ("Sam", [], {"household_member_follows": "person.sam"}),
            )
        ],
    )
    people.add_to_hass(hass)
    log = await household_members.async_log(hass, people)
    by = {s.title: s for s in household_members.members(people)}
    # Wednesday 23 Dec 2026, 18:00 in Brisbane.
    now = datetime(
        2026, 12, 23, 18, tzinfo=household_members.dt_util.get_default_time_zone()
    )
    wed = date(2026, 12, 23)

    def nights(name: str) -> list[bool]:
        return [
            household_members.expected(
                hass, by[name], log, wed + timedelta(days=i), now
            )
            for i in range(6)
        ]

    assert household_members.stay_day(now.replace(hour=2)) == date(2026, 12, 22)
    assert nights("Alex") == [False, True, True, True, False, False]
    # Here a day early: tonight, then their usual nights again.
    log.tapped(by["Alex"].subentry_id, True, now)
    assert nights("Alex") == [True, True, True, True, False, False]
    # Not coming this week: every usual night, until they change over.
    log.tapped(by["Alex"].subentry_id, False, now + timedelta(days=1))
    assert nights("Alex")[1:] == [False, False, False, False, False]
    # Without usual nights a tap stands until the next one.
    log.tapped(by["Guests"].subentry_id, True, now)
    assert all(nights("Guests"))
    # Leaving in the morning doesn't undo the night.
    guests = by["Guests"].subentry_id
    log.tapped(guests, False, now + timedelta(hours=16))
    assert log.row(guests)["nights"] == {"2026-12-23": True}
    hass.states.async_set("person.sam", "home")
    assert nights("Sam")[0]
    hass.states.async_set("person.sam", "not_home")
    assert not nights("Sam")[0]
    # At work, in a zone of its own, is not home.
    hass.states.async_set("person.sam", "Work")
    assert not nights("Sam")[0]
    # Not home yet at 18:00: as on the last settled night. At 23:00: away.
    sam = by["Sam"].subentry_id
    log.saw(sam, True, now - timedelta(days=1))
    assert nights("Sam")[0]
    late = now.replace(hour=23)
    assert not household_members.expected(hass, by["Sam"], log, wed, late)
    # A tap in the morning is about the coming night, and still stands then.
    log.tapped(by["Alex"].subentry_id, False, now.replace(day=24, hour=9))
    evening = now.replace(day=24, hour=17)
    assert not household_members.expected(
        hass, by["Alex"], log, date(2026, 12, 24), evening
    )
    # Past nights: what was told, and nothing where nothing says; their usual
    # nights would be a guess to learn from.
    start = datetime(2026, 12, 18, 6, tzinfo=UTC)  # Friday, 16:00
    names, home = await household_members.async_presence(
        hass, people, start, 7 * 96, now
    )
    row = {n: home[i][::96] for i, n in enumerate(names)}
    assert np.isnan(row["Alex"][:4]).all() and row["Sam"][4] == 1.0
    assert np.isnan(row["Guests"][:5]).all()

    # test_a_member_is_added_with_only_a_name
    flow = await hass.config_entries.subentries.async_init(
        (people.entry_id, "household_member"), context={"source": "user"}
    )
    done = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"household_member_name": " Kim "}
    )
    assert done["type"] == "create_entry" and done["title"] == "Kim"
