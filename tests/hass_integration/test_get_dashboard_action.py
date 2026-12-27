"""`nimbus_load.get_dashboard` on a real Home Assistant (#1837: the
coverage-by-risk map found `forecaster_dashboard.py`'s install-bound half
untested after 0.94.490 moved it behind this action).

The action returns this install's standard dashboard and writes nothing
(hacs/default#12099). These tests call it the way a household does and read
what comes back: every placeholder resolved against the real entity
registry, the mushroom slider only where mushroom is installed, a moved
setting's time entity rather than its stale number row, and, with no Nimbus
entry to resolve against, the two install-bound tabs left out.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nimbus_load import forecaster_dashboard as dash
from custom_components.nimbus_load.const import DOMAIN

STANDARD = [
    "Forecaster",
    "Solar Lab",
    "Solver",
    "Power Flow",
    "Topology",
    "Control Panel",
    "Scorecard",
    "Regret",
    "Help",
]
MUSHROOM = "custom:mushroom-number-card"


@pytest.fixture
async def nimbus_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Nimbus (get dashboard)", data={}, options={}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _get(hass: HomeAssistant) -> dict:
    return await hass.services.async_call(
        DOMAIN, "get_dashboard", {}, blocking=True, return_response=True
    )


def _resources(*urls: str):
    return SimpleNamespace(async_items=lambda: [{"url": u} for u in urls])


async def test_the_action_returns_every_tab_resolved_against_this_install(
    hass: HomeAssistant, nimbus_entry: MockConfigEntry
):
    board = await _get(hass)
    assert [v["title"] for v in board["views"]] == STANDARD
    text = json.dumps(board)
    assert "${@" not in text, "a placeholder was left unresolved"
    assert MUSHROOM not in text  # no mushroom resource here: HA's tile slider
    registry = er.async_get(hass)
    ours = {
        e.entity_id
        for e in er.async_entries_for_config_entry(registry, nimbus_entry.entry_id)
    }
    resolved = sorted(e for e in ours if e in text)
    assert resolved, "no entity of this install reached the dashboard"

    # Each card's URL carries its file's digest (household, 6 Nov 2026: a
    # test build kept the release's version and a browser its old card).
    from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL

    from custom_components.nimbus_load import frontend

    urls = getattr(hass.data[DATA_EXTRA_MODULE_URL], "urls", ())
    for card in frontend._CARDS:
        data = (frontend._FRONTEND_DIR / card.filename).read_bytes()
        digest = hashlib.sha256(data).hexdigest()[:8]
        if card.filename == "nimbus-lightstream-card.js":
            # its version is its page's and every card's the page uses as well
            assert frontend._card_digest(card.filename) != digest
            digest = frontend._card_digest(card.filename)
        assert any(
            u.startswith(f"/{DOMAIN}/{card.filename}?v=") and u.endswith(f"-{digest}")
            for u in urls
        ), (card.filename, sorted(urls))

    # An unreadable resource list, or none at all, also means the tile slider.
    class Broken:
        def async_items(self):
            raise RuntimeError("storage not loaded")

    broken = SimpleNamespace(data={"lovelace": SimpleNamespace(resources=Broken())})
    assert dash._has_mushroom(broken) is False
    assert dash._has_mushroom(SimpleNamespace(data={})) is False
    # Another card with "mushroom" in its name brings no sliders (#2872, noosso).
    bubble = "/local/power-flow-card-plus-mushroom-bubble.js?v=1"
    other = SimpleNamespace(data={"lovelace": {"resources": _resources(bubble)}})
    assert dash._has_mushroom(other) is False

    # test_outside_australia_what_only_australia_uses_is_left_out (#2872)
    def words(tab: str) -> str:
        return json.dumps(next(v for v in board["views"] if v["title"] == tab))

    assert "Block 1 amount" in words("Solver"), "no country set: nothing left out"
    hass.config.country = "AU"
    board = await _get(hass)
    assert "Block 1 amount" in words("Solver")
    assert "P5MIN false spike" in words("Solver")
    hass.config.country = "DE"
    board = await _get(hass)
    for gone in ("Block 1 amount", "P2P¢", "P2P matched", "P5MIN", "False-spike"):
        assert gone not in words("Solver"), gone
    rate = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{nimbus_entry.entry_id}_solver_p2p_block_1_rate_kw"
    )
    hass.states.async_set(rate, "5.0")
    board = await _get(hass)
    assert "Block 1 amount" in words("Solver"), "in use, so shown"
    assert "P5MIN" not in words("Solver")

    # The setup forms follow the same rule (used_here.py), and hiding a field
    # never costs a saved one.
    from custom_components.nimbus_load import used_here

    p2p, aemo = used_here.FIELDS["p2p"], used_here.FIELDS["aemo"]

    hass.config.currency = "EUR"  # the forms' texts say € and ct

    async def fields(step: str) -> set[str]:
        form = await hass.config_entries.options.async_init(nimbus_entry.entry_id)
        flow = hass.config_entries.options._progress[form["flow_id"]]
        result = await getattr(flow, f"async_step_{step}")()
        assert result["description_placeholders"] == {"money": "€", "cent": "ct"}
        shown = result["data_schema"].schema
        names = {str(m) for m in shown}
        for part in shown.values():
            names |= {
                str(m) for m in getattr(getattr(part, "schema", None), "schema", ())
            }
        hass.config_entries.options.async_abort(form["flow_id"])
        return names

    assert p2p <= await fields("solver_sources"), "P2P in use, so shown"
    assert not aemo & await fields("solver_grid")
    hass.states.async_set(rate, "0")
    assert not p2p & await fields("solver_sources")
    assert "solver_import_price_sensor" in await fields("solver_grid")
    hass.config.country = "AU"
    assert p2p <= await fields("solver_sources")
    assert aemo <= await fields("solver_grid")
    hass.config.country = "DE"
    for key, group, step in (
        ("solver_loss_factor_tni_sensor", aemo, "solver_grid"),
        ("solver_p2p_settlement_history_sensor", p2p, "solver_sources"),
    ):
        hass.config_entries.async_update_entry(
            nimbus_entry, options={**nimbus_entry.options, key: "sensor.saved"}
        )
        await hass.async_block_till_done()  # the entry reloads on a change
        assert group <= await fields(step), "one saved, so the whole group is shown"


@pytest.mark.parametrize(
    "lovelace",
    [
        SimpleNamespace(
            resources=_resources("/hacsfiles/lovelace-mushroom/mushroom.js")
        ),
        {"resources": _resources("/local/mushroom.js?v=4")},
    ],
    ids=["object", "dict"],
)
async def test_the_solver_tab_uses_mushroom_only_where_it_is_installed(
    hass: HomeAssistant, nimbus_entry: MockConfigEntry, monkeypatch, lovelace
):
    monkeypatch.setitem(hass.data, "lovelace", lovelace)
    assert MUSHROOM in json.dumps(await _get(hass))


async def test_a_moved_settings_stale_number_row_never_wins_over_its_time_entity(
    hass: HomeAssistant, nimbus_entry: MockConfigEntry
):
    """The reserve window moved number -> time on 11 Oct 2026. A number row
    left under the same unique id is skipped, so the tab names the time
    entity, not one about to be deleted."""
    registry = er.async_get(hass)
    key = "solver_battery_reserve_start_hour"
    stale = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{nimbus_entry.entry_id}_{key}",
        config_entry=nimbus_entry,
        suggested_object_id="nimbus_stale_reserve_start",
    )
    text = json.dumps(await _get(hass))
    assert f"time.nimbus_{key}" in text
    assert stale.entity_id not in text


async def test_with_no_nimbus_entry_the_install_bound_tabs_are_left_out(
    hass: HomeAssistant,
):
    board = await dash.async_dashboard_config(hass)
    assert [v["title"] for v in board["views"]] == [
        t for t in STANDARD if t not in ("Solver", "Help")
    ]
