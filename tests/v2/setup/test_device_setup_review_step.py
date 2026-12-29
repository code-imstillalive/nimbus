"""Configure -> Device setup -> Review what Nimbus finds: fills, renames and new devices come pre-ticked,
an alternative never does; what is ticked is confirmed against the revision it was found on, and a
refusal is shown, not swallowed (#2393: flows/device_setup.py's coverage, one behaviour per test).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from custom_components.nimbus_load import device_contract_ha
from custom_components.nimbus_load.flows.device_setup import DeviceSetupSteps

FOUND = {
    "revision": 7,
    "differences": [
        {
            "kind": "fill",
            "device": "battery_1",
            "role": "state_of_charge",
            "binding": {"source": {"entity_id": "sensor.soc"}},
        },
        {
            "kind": "alternative",
            "device": "site",
            "role": "grid_power",
            "candidate": {"source": "sensor.meter_b"},
        },
        {
            "kind": "new_device",
            "device": {"id": "battery_2", "kind": "battery", "name": "Battery 2"},
        },
        {"kind": "conflict", "device": "site", "role": "x"},  # not offered on Review
    ],
}


class _Flow(DeviceSetupSteps):
    def __init__(self) -> None:
        self.hass = MagicMock()
        self.config_entry = MagicMock(options={"kept": True})
        self.async_show_form = MagicMock(side_effect=lambda **kw: kw)
        self.async_create_entry = MagicMock(
            side_effect=lambda **kw: {"type": "create_entry", **kw}
        )


def _review(confirm_result=None, found=FOUND):
    flow = _Flow()
    confirm = AsyncMock(return_value=confirm_result or {"ok": True})
    discover = AsyncMock(
        side_effect=lambda *_a: {**found, "differences": list(found["differences"])}
    )
    with (
        patch.object(device_contract_ha, "async_discover", discover),
        patch.object(device_contract_ha, "async_confirm", confirm),
    ):
        form = asyncio.run(flow.async_step_device_setup_review(None))
        return flow, form, confirm, discover


def _schema(form):
    return {str(k): (k, v) for k, v in form["data_schema"].schema.items()}


def test_review_pre_ticks_fills_renames_and_new_devices_never_an_alternative():
    # test_review_pre_ticks_fills_renames_and_new_devices_never_an_alternative
    _flow, form, _confirm, _discover = _review()
    fields = _schema(form)
    marker, select = fields["choices"]
    labels = [o["label"] for o in select.config["options"]]
    assert labels == [
        "Fill battery_1 state of charge: sensor.soc",
        "Alternative for site grid power: sensor.meter_b (yours stays unless you tick this)",
        "New device: Battery 2",
    ]
    assert marker.default() == [
        "0",
        "2",
    ]  # the alternative (1) waits for the household's own tick
    assert "capacity_kwh_1" in fields  # a new battery asks for its capacity


def test_review_confirms_exactly_what_is_ticked_against_the_revision_it_found():
    # test_review_confirms_exactly_what_is_ticked_against_the_revision_it_found
    flow, _form, confirm, discover = _review()
    with (
        patch.object(device_contract_ha, "async_discover", discover),
        patch.object(device_contract_ha, "async_confirm", confirm),
    ):
        done = asyncio.run(
            flow.async_step_device_setup_review(
                {"choices": ["2", "1"], "capacity_kwh_1": 13.5}
            )
        )
    assert done["type"] == "create_entry" and done["data"] == {"kept": True}
    revision, choices = confirm.call_args.args[2], confirm.call_args.args[3]
    assert revision == 7
    assert choices == [
        {
            "kind": "new_device",
            "device": "battery_2",
            "capacity": {"value": 13.5, "unit": "kWh", "basis": "usable"},
        },
        {
            "kind": "alternative",
            "device": "site",
            "role": "grid_power",
            "entity_id": "sensor.meter_b",
        },
    ]


def test_two_new_batteries_each_keep_their_own_capacity():
    # test_two_new_batteries_each_keep_their_own_capacity
    # #2537 (reference household, 14 Nov 2026): two inverters' batteries, both
    # named "Battery", shared one capacity box, so each got the same number.
    def battery(ident, sensor):
        return {
            "kind": "new_device",
            "device": {
                "id": ident,
                "kind": "battery",
                "name": "Battery",
                "bindings": {"energy": {"source": {"statistic_id": sensor}}},
            },
        }

    two = {
        "revision": 3,
        "differences": [
            battery("battery_a", "sensor.discharge_inv1"),
            battery("battery_b", "sensor.discharge_inv2"),
        ],
    }
    flow, form, confirm, discover = _review(found=two)
    fields = _schema(form)
    assert "capacity_kwh_1" in fields and "capacity_kwh_2" in fields
    labels = [o["label"] for o in fields["choices"][1].config["options"]]
    assert labels == [
        "New device: Battery (sensor.discharge_inv1)",
        "New device: Battery (sensor.discharge_inv2)",
    ]
    assert (
        "battery 2 is Battery (sensor.discharge_inv2)"
        in (form["description_placeholders"]["batteries"])
    )
    with (
        patch.object(device_contract_ha, "async_discover", discover),
        patch.object(device_contract_ha, "async_confirm", confirm),
    ):
        asyncio.run(
            flow.async_step_device_setup_review(
                {"choices": ["0", "1"], "capacity_kwh_1": 25.6, "capacity_kwh_2": 12.8}
            )
        )
    got = {c["device"]: c["capacity"]["value"] for c in confirm.call_args.args[3]}
    assert got == {"battery_a": 25.6, "battery_b": 12.8}


def test_review_shows_a_refusal_and_finishes_untouched_when_nothing_is_ticked():
    # test_review_shows_a_refusal_and_finishes_untouched_when_nothing_is_ticked
    flow, _form, confirm, discover = _review(
        confirm_result={"ok": False, "code": "stale_revision"}
    )
    with (
        patch.object(device_contract_ha, "async_discover", discover),
        patch.object(device_contract_ha, "async_confirm", confirm),
    ):
        refused = asyncio.run(flow.async_step_device_setup_review({"choices": ["0"]}))
        assert refused["errors"] == {
            "base": "stale_revision"
        }  # shown again, with the reason
        untouched = asyncio.run(flow.async_step_device_setup_review({"choices": []}))
    assert untouched["type"] == "create_entry"
    assert confirm.await_count == 1  # an empty tick list confirms nothing


def test_review_with_nothing_new_says_so():
    # test_review_with_nothing_new_says_so
    _flow, form, _confirm, _discover = _review(
        found={"revision": 3, "differences": [{"kind": "conflict"}]}
    )
    assert form["step_id"] == "device_setup_nothing"

    # test_what_may_be_already_there_is_asked_on_its_own_page_with_nothing_ticked
    # nimbus-issues 53: two strings and a battery under other sensors.
    def unsure(ident, kind, *yours):
        return {
            "kind": "new_device",
            "device": {"id": ident, "kind": kind, "name": ident},
            "may_be": [{"id": y, "name": y} for y in yours],
        }

    found = {
        "revision": 4,
        "differences": [
            unsure("pack", "battery", "battery", "battery_2"),
            unsure("east", "solar", "solar"),
            unsure("west", "solar", "solar"),
        ],
        "linked": [],
    }

    async def walk(found, *answers):
        flow = _Flow()
        confirm = AsyncMock(return_value={"ok": True})
        discover = AsyncMock(
            side_effect=lambda *_a: {**found, "differences": list(found["differences"])}
        )
        with (
            patch.object(device_contract_ha, "async_discover", discover),
            patch.object(device_contract_ha, "async_confirm", confirm),
        ):
            shown = [await flow.async_step_device_setup_review(None)]
            for answer in answers:
                step = getattr(flow, f"async_step_{shown[-1]['step_id']}")
                shown.append(await step(answer))
        return shown, confirm

    shown, confirm = asyncio.run(
        walk(
            found,
            {"same": ["0", "1"], "separate": ["1"]},
            {"same": ["0", "1"], "separate": []},
            {"same": ["0"], "separate": []},
            {"same": [], "separate": ["0"]},
            {"same": ["0"], "stored_device": "battery_2"},
        )
    )
    solar, both, battery, which, size, done = shown
    # Nothing else to review, so it opens on the question: both strings on
    # one page, solar first, nothing ticked.
    assert solar["step_id"] == "device_setup_match"
    fields = _schema(solar)
    assert [o["label"] for o in fields["same"][1].config["options"]] == ["east", "west"]
    assert fields["same"][0].default() == fields["separate"][0].default() == []
    assert "stored_device" not in fields and "capacity_kwh_1" not in fields
    assert both["errors"] == {"base": "match_both"}
    # With two batteries stored it asks which; one of its own needs its size.
    assert {"stored_device", "capacity_kwh_1"} <= set(_schema(battery))
    assert which["errors"] == {"base": "match_which"}
    assert size["errors"] == {"base": "match_capacity"}
    assert done["type"] == "create_entry"
    assert confirm.call_args.args[3] == [
        {"kind": "same_device", "device": "east", "stored_device": "solar"},
        {"kind": "same_device", "device": "west", "stored_device": "solar"},
        {"kind": "same_device", "device": "pack", "stored_device": "battery_2"},
    ]
    assert confirm.await_count == 1  # every answer is saved together

    # test_loads_that_may_be_there_are_asked_on_one_page
    # nimbus-issues 58: a row for each pair, and each found load once more.
    loads = {
        "revision": 6,
        "differences": [
            unsure("clamp", "load", "oven", "dryer"),
            unsure("pool pump", "load", "filter"),
        ],
        "linked": [],
    }
    # With no name of its own, a load is its sensor: shown once, not twice.
    loads["differences"][0]["device"]["bindings"] = {
        "energy": {"source": {"statistic_id": "clamp"}}
    }
    shown, confirm = asyncio.run(
        walk(
            loads,
            {"same": ["0", "1"], "separate": []},
            {"same": ["1"], "separate": ["0"]},
            {"same": ["1"], "separate": ["1"]},
        )
    )
    page, twice, both, done = shown
    assert page["step_id"] == "device_setup_match_loads"
    fields = _schema(page)
    assert [o["label"] for o in fields["same"][1].config["options"]] == [
        "clamp = your oven",
        "clamp = your dryer",
        "pool pump = your filter",
    ]
    assert fields["same"][0].default() == fields["separate"][0].default() == []
    assert twice["errors"] == both["errors"] == {"base": "match_once"}
    assert done["type"] == "create_entry"
    assert confirm.call_args.args[3] == [
        {"kind": "same_device", "device": "clamp", "stored_device": "dryer"},
        {"kind": "new_device", "device": "pool pump"},
    ]

    # test_an_answer_can_be_left_out_or_taken_back
    shown, confirm = asyncio.run(walk(found, {}, {}))
    assert shown[-1]["type"] == "create_entry" and confirm.await_count == 0
    answered = {
        "revision": 5,
        "differences": [],
        "linked": [{"device": found["differences"][1]["device"], "stored_device": "s"}],
    }
    shown, confirm = asyncio.run(walk(answered, {"linked": []}))
    assert _schema(shown[0])["linked"][0].default() == ["0"]
    assert confirm.call_args.args[3] == [{"kind": "unlink", "device": "east"}]


def test_a_refused_or_empty_step_says_why_on_its_own_screen():
    """A mode change Nimbus refuses is shown on the same form; a site with no
    device to edit or control gets its own screen; those screens just close."""
    flow = _Flow()
    refused = AsyncMock(return_value={"ok": False, "code": "dry_run_not_clean"})
    preview = AsyncMock(return_value={"mode": "legacy", "clean": True})
    empty = AsyncMock(return_value={"revision": 1, "document": {"devices": []}})
    with (
        patch.object(device_contract_ha, "async_preview", preview),
        patch.object(device_contract_ha, "async_set_mode", refused),
        patch.object(device_contract_ha, "async_state", empty),
    ):
        dry = asyncio.run(flow.async_step_device_setup_dry_run({"go_shadow": True}))
        mode = asyncio.run(flow.async_step_device_setup_mode({"mode": "shadow"}))
        edit = asyncio.run(flow.async_step_device_setup_edit(None))
        control = asyncio.run(flow.async_step_device_setup_control(None))
    assert (dry["step_id"], dry["errors"]) == (
        "device_setup_dry_run",
        {"base": "mode_refused"},
    )
    assert (mode["step_id"], mode["errors"]) == (
        "device_setup_mode",
        {"base": "mode_refused"},
    )
    assert edit["step_id"] == "device_setup_nothing"
    assert control["step_id"] == "device_setup_no_control"
    for step in (
        flow.async_step_device_setup_nothing,
        flow.async_step_device_setup_no_control,
    ):
        assert asyncio.run(step(None))["type"] == "create_entry"
