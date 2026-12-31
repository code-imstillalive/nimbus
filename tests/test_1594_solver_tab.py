"""nimbus #1594: the standard Solver tab.

Contents agreed by the household (6 and 8 Oct 2026): headline, plan against
actual, money, how well it did, risk sliders, and every setting grouped into
Basic, P2P (optional) and Advanced. It installs itself: second on a new
install's dashboard, and on an existing one beside a household-built tab of
the same title, which is never touched.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

from tests._ha_stubs import install_ha_stubs

install_ha_stubs()

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "nimbus_load"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _PKG / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


solver_tab = _load("solver_tab", "solver_tab.py")
dash = _load("_nimbus_fdash_1594", "forecaster_dashboard.py")

ENTRY = "01TESTENTRY"


def _keys(node) -> set[str]:
    text = json.dumps(node)
    out, i = set(), 0
    while (i := text.find('"@', i)) != -1:
        j = text.index('"', i + 1)
        out.add(text[i + 2 : j])
        i = j
    return out


def _lookup_all(key: str) -> str | None:
    """Every Nimbus entity exists; entity_ids carry a `_2` to prove the
    template never relies on the entity_id itself."""
    if key.startswith("option:"):
        return "sensor.my_battery_power" if key == "option:battery_sensor" else None
    domain = "number" if key.startswith("solver_") else "sensor"
    if key.endswith("_enabled") or key in (
        "solver_dispatch_dry_run",
        "solver_auto_include_known_solar",
        "solver_price_spike_override_armed",
    ):
        domain = "switch"
    if key == "solver_load_forecast_source_policy":
        domain = "select"
    object_id = key if key.startswith("nimbus_") else f"nimbus_{key}"
    return f"{domain}.{object_id}_2"


def _resolve(view):
    return solver_tab.resolve(view, _lookup_all)


def _block(card) -> str | None:
    """A block's opening band: a markdown card holding a coloured ha-alert
    with the block's name as a heading (household, 11 Oct 2026)."""
    content = card.get("content", "")
    # A band is the alert alone; a price-safety card (16 Oct 2026) reads live
    # state first and carries text under its alert.
    if card.get("type") != "markdown" or not content.startswith("<ha-alert"):
        return None
    assert "<h2>" not in content  # does not survive HA's markdown
    return content.split('title="', 1)[1].split('"', 1)[0]


def _what(card):
    if card["type"] == "entities":
        return card["title"]
    if card["type"] == "custom:nimbus-chart-card":
        return card["header"]["title"]
    if card["type"] == "tile":
        features = [f["type"] for f in card.get("features", ())]
        kind = (
            "toggle"
            if features == ["toggle"]
            else "select"
            if features == ["select-options"]
            else "slider"
            if features
            else "tile"
        )
        return f"{kind}: {card['name']}"
    if card["type"] == "markdown" and card.get("title"):
        return card["title"]
    if card["type"] == "markdown" and card.get("content"):
        text = card["content"]
        if "**" not in text and 'title="' in text:
            # A card opening with a coloured ha-alert band (the price-safety
            # cards) is named by the band's title.
            return "markdown: " + text.split('title="', 1)[1].split('"', 1)[0]
        return "markdown: " + text[text.index("**") + 2 :].split("**", 1)[0]
    if card["type"] == "button":
        return f"button: {card['name']}"
    return card["type"]


# Rendered heights in px, measured off the household's screenshots of devhub
# (11 Oct 2026): a number or time box 67, a toggle or a reading 44, a select
# 60, and a divider with a line of text 38 + 21 per wrapped line (about 62
# characters at a quarter of the screen). The first estimate counted rows
# only, and the cards visibly did not line up.
_NUMBER, _OTHER, _SELECT = 67, 44, 60


# Keys whose entity is not what its name suggests to the rule below: two
# selects, one number, and two readings whose key starts with solver_.
_SELECTS = {"@household_mode", "@pricing_source"}
_NUMBERS = {"@solve_on_price_change_debounce_s"}
_READINGS = {"@solver_price_response_latency", "@solver_config"}


def _height(card) -> int:
    total = 0
    for e in card["entities"]:
        if e.get("type") == "conditional":
            continue
        if e.get("type") == "section":
            total += 38 + 21 * -(-len(e["label"]) // 62)
        elif e["entity"].endswith("_policy") or e["entity"] in _SELECTS:
            total += _SELECT
        elif e["entity"] in _NUMBERS:
            total += _NUMBER
        elif e["entity"] in _READINGS:
            total += _OTHER
        elif e["entity"].startswith("@solver_") and not e["entity"].endswith(
            ("_enabled", "_dry_run", "_known_solar", "_armed")
        ):
            total += _NUMBER
        else:
            total += _OTHER
    return total


def test_the_sliders_are_sliders():
    # test_the_sliders_are_sliders: Household, 11 Oct 2026: "u have called it sliders but produced
    def lookup(key):
        return {"card:mushroom": MUSH}.get(key, f"number.nimbus_{key}")

    for MUSH, kind in (("custom:mushroom-number-card", "mushroom"), (None, "tile")):
        cards = [
            c
            for s in solver_tab.resolve(solver_tab.template(), lookup)
            for c in s["cards"]
            if c.get("display_mode") == "slider"
            or any(f["type"] == "numeric-input" for f in c.get("features", ()))
        ]
        assert len(cards) == 3, kind
        for card in cards:
            if MUSH:
                assert card["type"] == MUSH
                assert "--mush-icon-size: 100px" in card["card_mod"]["style"]
                assert card["entity"] in card["card_mod"]["style"]
            else:
                assert card["type"] == "tile"
                assert card["features"] == [
                    {"type": "numeric-input", "style": "slider"}
                ]

    # test_an_entities_card_with_nothing_left_is_dropped: With no entities at all only the Solve now button and the block bands
    view = solver_tab.resolve(solver_tab.template(), lambda _k: None)
    assert [[_block(c) for c in s["cards"]] for s in view] == [
        [None],  # Solve now needs no entity
        ["Plan"],
        ["Money"],
        ["Performance"],
        ["Basic settings"],
        ["Advanced settings"],
        ["More settings"],
        ["Stochastic"],
    ]

    # test_outside_australia_no_column_or_gap_is_left (nimbus #2872, noosso)
    for hidden in ((), ("p2p",), ("aemo",), ("p2p", "aemo")):

        def abroad(key, hidden=hidden):
            if key.startswith("hide:"):
                return "yes" if key[5:] in hidden else None
            return _lookup_all(key)

        tab = solver_tab.resolve(solver_tab.template(), abroad)
        width = 0
        for section in tab:  # rows of four columns, none left short
            assert not any(k.startswith("nimbus_") for k in section)
            width += section["column_span"]
            assert width <= 4, (hidden, section["cards"][0].get("title"))
            width %= 4
        assert width == 0, hidden
        titles = {c.get("title") for s in tab for c in s["cards"]}
        assert ("P2P" in titles) == ("p2p" not in hidden)
        text = json.dumps(tab)
        assert ("P5MIN false spike" in text) == ("aemo" not in hidden)
        (table,) = (
            c["content"]
            for s in tab
            for c in s["cards"]
            if "Whole Plan" in str(c.get("title"))
        )
        columns = 11 if "p2p" in hidden else 12
        head, rule = table[table.index("| Time") :].split("\n")[:2]
        assert head.count("|") == rule.count("|") == columns + 1
        row = table[table.index("| {{ as_timestamp(p.time)") :].split(" |\n")[0]
        row = re.sub(r"{%.*?%}|{{.*?}}", "", row)
        assert row.count("|") == columns, hidden
        for total in re.findall(r"\| \*\*— .*? \|\n", table):
            total = re.sub(r"{{.*?}}", "", total)
            assert total.count("|") == columns + 1, hidden

    # test_money_is_in_the_homes_own_currency (nimbus #2872): the tabs had `$`
    # and `¢` written in, so a home on the euro read "$2.50" for 2.50 euros.
    from custom_components.nimbus_load import help_tab

    def written(currency, build):
        view = solver_tab.resolve(build(), _lookup_all, currency)
        return json.dumps(view, ensure_ascii=False)

    help_tab._strings()
    for build in (solver_tab.template, help_tab.template):
        dollars = written(None, build)
        for currency in ("AUD", "USD", "NZD"):
            assert written(currency, build) == dollars  # as it always was
        euros = written("EUR", build)
        # What is left is code, and three Australian market figures.
        left = re.findall(r"(?<!_forecast)(?<!ha-markdown)\$.{0,8}", euros)
        assert all(x.startswith(("$23.20", "$5,000/M", "$5/kWh")) for x in left), left
        assert "¢" not in euros and " c/kWh" not in euros
    euros = written("EUR", solver_tab.template)
    for text in ("| Buy ct | Fees ct |", "Net€ |", "earns €{{", "'€' + v.toFixed("):
        assert text in euros, text
    krona = written("SEK", solver_tab.template)
    assert "earns kr {{" in krona and "Net kr |" in krona and "öre/kWh" in krona

    # test_help_leaves_out_what_the_solver_tab_leaves_out (nimbus #2872)
    def abroad(key):
        return "yes" if key.startswith("hide:") else _lookup_all(key)

    def help_words(lookup):
        view = solver_tab.resolve(help_tab.template(), lookup)
        return json.dumps(view, ensure_ascii=False)

    here, there = help_words(_lookup_all), help_words(abroad)
    assert "⟦" not in here and "⟦" not in there
    for gone in (
        "solver_p2p_block_1_rate_kw",
        "solver_p5min_false_spike_threshold_mwh",
        "**P2P block**",
        "**7. P2P",
        "False spikes.",
        "transmission node (TNI)",
    ):
        assert gone in here and gone not in there, gone
    assert "solver_charge_cost" in there and "**Charge By**" in there
    # The forms' texts take the currency from their placeholders, never `$`.
    forms = (Path(solver_tab.__file__).parent / "strings.json").read_text("utf-8")
    assert "$/kWh" not in forms.replace("$23.20/kWh", "")
    assert "{money}" not in here and "{cent}" not in here

    # test_every_settings_card_fits_its_box (household, 26 Dec 2026: two rows
    # added to Features left scrollbars). The estimate reads up to 9 % under
    # what their Chrome measured, so a card needs that much room.
    for section in solver_tab.template():
        for card in section["cards"]:
            rows = (card.get("grid_options") or {}).get("rows")
            if card["type"] == "entities" and rows:
                needs = 1.1 * (_height(card) + 64)
                assert needs <= rows * 64 - 8, (card["title"], round(needs), rows)

    # test_the_design_is_the_same_on_every_install
    spec = next(s for s in dash.STANDARD_VIEWS if s["key"] == "solver")
    assert dash.design_of(spec) == dash.design_of(spec)
    assert '"@nimbus_solver_lp_status"' in json.dumps(dash._view_for(spec))

    # test_forecast_card_soc_is_drawn_at_the_end_of_each_period
    import pathlib

    js = (
        pathlib.Path(solver_tab.__file__).parent
        / "frontend"
        / "nimbus-forecast-card.js"
    ).read_text(encoding="utf-8")
    soc = js[js.index('name: "Battery level plan"') :][:400]
    assert "(p.hours || 0) * 3600000, p.soc_pct" in soc

    # test_a_day_whose_regret_cannot_be_read_is_drawn_grey (Forgejo
    # nimbus-issues #34): the Score by day chart drew every day's regret
    # bare, including a day the meter disagreed with by 30 kWh.
    chart = solver_tab._score_chart()
    regret = [s for s in chart["series"] if s["name"].startswith("Regret")]
    assert [s["name"] for s in regret] == ["Regret", "Regret, not reliable"]
    good, bad = regret
    assert good["color"] != bad["color"]
    for s in regret:
        assert "h[d].regret_dollars" in s["data_generator"]
        assert "'smof?'.includes(h[d].r || 'y')" in s["data_generator"]
    assert "filter(d => !bad(d))" in good["data_generator"]
    assert "filter(d => bad(d))" in bad["data_generator"]

    # test_solar_held_back_is_on_the_plan_chart (household, 31 Dec 2026):
    # ahead, past, and where Nimbus asked; nothing along zero on other days;
    # and Lightstream's copy of the chart has the same three.
    cut = [s for s in solver_tab._chart()["series"] if s.get("hide_zero")]
    names = ["Solar held back ahead", "Solar held back", "Asked to hold back"]
    assert [s["name"] for s in cut] == names
    assert cut[2]["attribute"] == "curtail_now"
    front = pathlib.Path(solver_tab.__file__).parent / "frontend"
    card = (front / "nimbus-chart-card.js").read_text(encoding="utf-8")
    assert "x.pts = ncHideZero(x.pts)" in card
    light = (front / "lightstream" / "index.html").read_text(encoding="utf-8")
    assert all(f"name: '{n}'" in light for n in names)

    # test_each_night_is_drawn_under_its_card (household, 27 Dec 2026): the
    # causes stack to the total, no total is drawn a second time at "now",
    # and neither chart shows before there is a night.
    night, battery = solver_tab._night_chart(), solver_tab._battery_chart()
    *causes, total = night["series"]
    assert {s["stack"] for s in causes} == {"night"}
    assert total["marker"] and total["extend_to"] is False
    assert "n.miss_kwh" in total["data_generator"]
    assert "attributes.nights ||" in total["data_generator"]
    assert all(
        "attributes.last_nights ||" in s["data_generator"] for s in battery["series"]
    )
    for c in (night, battery):
        assert c["visibility"][0]["state_not"] == ["unknown", "unavailable"]
    texts = [solver_tab._night_card()["content"], solver_tab._battery_card()["content"]]
    paired = [s for s in solver_tab.template() if s["cards"][0].get("content") in texts]
    assert [[c["type"] for c in s["cards"]] for s in paired] == [
        ["markdown", "custom:nimbus-chart-card"]
    ] * 2
    # test_both_columns_end_on_one_line (household, 28 Dec 2026: "tight no
    # gaps"): the longer night card pushed its chart down, with a hole beside it.
    assert [s["column_span"] for s in paired] == [2, 2]
    heights = [sum(c["grid_options"]["rows"] for c in s["cards"]) for s in paired]
    assert heights[0] == heights[1]
    chart_js = (
        pathlib.Path(solver_tab.__file__).parent / "frontend" / "nimbus-chart-card.js"
    ).read_text(encoding="utf-8")
    assert "if (s.stack) o.stack" in chart_js and "if (s.marker)" in chart_js


def _row(title_or_header: str) -> list[dict]:
    """The sections from the one whose first card is `title_or_header` to
    the next full-width band."""
    sections = solver_tab.template()
    names = [
        s["cards"][0].get("title") or s["cards"][0].get("header", {}).get("title")
        for s in sections
    ]
    i = names.index(title_or_header)
    out = []
    for s in sections[i:]:
        if s["column_span"] == 4 and out:
            break
        out.append(s)
    return out
