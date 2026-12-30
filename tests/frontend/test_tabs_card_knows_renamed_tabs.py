"""Household, 3 Nov 2026: after the Tabs card added "Topology (new)" and
"Help (new)", the household kept the new ones, deleted their old tabs and
renamed the copies back to "Topology" and "Help". The copies keep their path
("topology-new", "help-new"), so the card matched by path alone would have
called those tabs missing and added them a second time. Their Forecaster tab
has no path at all, and was added again as a second "Forecaster".

The card now treats the tab at "<path>-new" (no longer titled "(new)") and a
path-less tab under the standard title as the household's own, compares
content without the name and path, and puts a newer version at the free path.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

CARD = (
    pathlib.Path(__file__).resolve().parents[2]
    / "custom_components"
    / "nimbus_load"
    / "frontend"
    / "nimbus-tabs-card.js"
)

SCRIPT = """
const views = %s, standard = %s;
const out = {};
for (const t of standard) {
  const r = nimbusTabsFind(views, t);
  out[t.path] = { ...r, same: r.mine >= 0 && nimbusTabsSame(views[r.mine], t) };
}
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_renamed_and_pathless_tabs_are_the_households_own():
    src = CARD.read_text(encoding="utf-8").split("class NimbusTabsCard")[0]
    standard = [
        {"title": "Topology", "path": "topology", "cards": [1]},
        {"title": "Help", "path": "help", "cards": [2]},
        {"title": "Forecaster", "path": "forecaster", "cards": [3]},
        {"title": "Regret", "path": "regret", "cards": [4]},
        {"title": "Solver", "path": "solver", "cards": [5]},
        {"title": "Control Panel", "path": "control-panel", "sections": [7]},
    ]
    views = [
        {"title": "Forecaster", "cards": [3]},
        {"title": "Topology", "path": "topology-new", "cards": [1]},
        {"title": "Help", "path": "help-new", "cards": [9]},
        {"title": "Regret", "path": "regret", "cards": [4]},
        {"title": "Solver", "path": "solver", "cards": [6]},
        {"title": "Solver (new)", "path": "solver-new", "cards": [5]},
        # Renamed in Home Assistant's view editor, which adds empty lists.
        {
            "title": "Control Panel",
            "path": "control-panel",
            "sections": [7],
            "cards": [],
            "badges": [],
        },
    ]
    res = subprocess.run(
        ["node", "-e", src + SCRIPT % (json.dumps(views), json.dumps(standard))],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    got = json.loads(res.stdout)

    # A kept "(new)" copy, renamed back: theirs, up to date, offered at the base path.
    assert got["topology"] == {
        "mine": 1,
        "offered": -1,
        "offerPath": "topology",
        "same": True,
    }
    # Theirs but older: the new version goes at the free base path, not "help-new".
    assert got["help"] == {"mine": 2, "offered": -1, "offerPath": "help", "same": False}
    # No path, standard title: theirs, so no second Forecaster.
    assert got["forecaster"]["mine"] == 0 and got["forecaster"]["same"] is True
    assert got["regret"]["mine"] == 3 and got["regret"]["same"] is True
    # A "(new)" copy still titled so is the card's proposal, not theirs.
    assert got["solver"] == {
        "mine": 4,
        "offered": 5,
        "offerPath": "solver-new",
        "same": False,
    }
    # NUC1, 4 Nov: the view editor's empty "cards"/"badges" are not a change,
    # so a tab added a minute earlier and renamed reads up to date.
    assert got["control-panel"]["mine"] == 6 and got["control-panel"]["same"] is True

    # test_the_self_updating_dashboard (household, 29 Dec 2026): it holds no
    # tabs, hands over the release's own on opening, and never writes.
    harness = """
    globalThis.HTMLElement = class {}; const defs = {};
    globalThis.window = globalThis; window.addEventListener = () => {};
    globalThis.customElements = { get: (n) => defs[n], define: (n, k) => { defs[n] = k; } };
    require("vm").runInThisContext(require("fs").readFileSync(process.argv[1], "utf8"));
    const S = defs["ll-strategy-dashboard-nimbus"], Card = defs["nimbus-tabs-card"];
    const tabs = [{ title: "Solver", path: "solver", sections: [7] },
      { title: "Help", path: "help", sections: [{ cards: [{ type: "custom:nimbus-tabs-card" }] }] }];
    const own = { strategy: { type: "custom:nimbus" } };
    const home = (boards, sent) => ({ callWS: async (m) => {
      sent.push(m);
      if (m.type === "call_service") return { response: { views: tabs } };
      if (m.type === "lovelace/dashboards/list") return Object.keys(boards).map((url_path) => ({ url_path }));
      if (m.type === "lovelace/config") return boards[m.url_path];
    } });
    const press = async (boards) => {
      const sent = [], card = Object.create(Card.prototype), went = [];
      Object.assign(card, { _hass: home(boards, sent), _config: {}, _render() {}, _go: (p) => went.push(p) });
      await card._selfUpdating();
      return { went, wrote: sent.filter((m) => /create|save/.test(m.type)) };
    };
    (async () => {
      const read = [], ready = { services: { nimbus_load: { get_dashboard: {} } } };
      const made = await S.generate({}, home({}, read));
      const down = await S.generate({}, { callWS: async () => { throw new Error("Service not found"); } });
      const card = Object.create(Card.prototype), sent = [];
      Object.assign(card, { _hass: home({ mine: own }, sent), _config: {}, _render() {}, _urlPath: () => "mine" });
      await card._check(); await card._apply();
      // Told apart by the dashboard itself: "Take control" stores plain tabs.
      const told = async (config) => {
        const c = Object.create(Card.prototype);
        Object.assign(c, { _config: {}, _render() {}, _urlPath: () => "mine" });
        c.hass = home({ mine: config }, []);
        await new Promise((r) => setTimeout(r, 5));
        return !!c._auto;
      };
      // Help there says what it is and offers the same choices as anywhere else.
      const news = { attributes: { whats_new: [{ version: "9.1", items: ["**Loads:** new <dial>"] }] } };
      const help = async (config, extra, tick, then) => {
        const c = Object.create(Card.prototype), asked = [], root = { innerHTML: "", getElementById: () => null };
        Object.assign(c, { _config: {}, shadowRoot: root, _urlPath: () => "mine" }, extra);
        const hass = home({ mine: config }, asked);
        const call = hass.callWS;
        hass.callWS = async (m) => { if (m.type === "lovelace/config" && !config) throw new Error("gone"); return call(m); };
        hass.states = { "sensor.renamed": news }; c.hass = hass;
        await new Promise((r) => setTimeout(r, 5));
        if (tick) { if (then) then(); await c._check(); }
        return { buttons: [...root.innerHTML.matchAll(/<button id="(\\w+)"/g)].map((x) => x[1]), html: root.innerHTML,
          wrote: asked.filter((m) => /create|save/.test(m.type)).length };
      };
      await S.generate({}, { ...home({}, []), states: { a: news } });
      const helps = { standard: await help(own), checked: await help(own, {}, true),
        old: await help(own, {}, true, () => { tabs[0] = { ...tabs[0], sections: [8] }; }),
        theirs: await help({ views: tabs }), alone: await help(null, { _elsewhere: true }),
        never: await help(null, { _elsewhere: true, _nowhere: true }, true), broken: await help(null) };
      const mine = async (boards) => {
        const sent = [], went = [], c = Object.create(Card.prototype);
        Object.assign(c, { _hass: home(boards, sent), _config: {}, _render() {}, _go: (p) => went.push(p) });
        await c._ownTabs();
        return { went, wrote: sent.filter((m) => /create|save/.test(m.type)) };
      };
      const light = { views: [{ cards: [{ type: "custom:nimbus-lightstream-card" }] }] };
      const back = [await mine({ own, light, "nimbus-tabs": light }), await mine({ own, theirs: { views: tabs } })];
      tabs[0] = { ...tabs[0], sections: [7] };
      console.log(JSON.stringify({ helps, back, made, read: read.map((m) => m.type), down, tabs,
        told: [await told(own), await told({ views: tabs })],
        again: [S.shouldRegenerate({}, { services: {} }, ready), S.shouldRegenerate({}, ready, ready)],
        first: await press({ mine: { views: tabs } }), second: await press({ mine: { views: tabs }, there: own }),
        writes: sent.filter((m) => /create|save/.test(m.type)), listed: window.customStrategies }));
      process.exit(0);
    })();
    """
    run = subprocess.run(
        ["node", "-e", harness, str(CARD)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    auto = json.loads(run.stdout)
    assert auto["made"]["views"] == auto["tabs"], "the release's tabs, unchanged"
    assert auto["read"] == ["call_service"], "reads, never writes"
    assert "could not be read" in json.dumps(auto["down"]["views"])
    # Drawn again when Nimbus arrives, not on every change in the registry.
    assert auto["again"] == [True, False]
    # The first press makes a dashboard of its own; the next only opens it.
    create, save = auto["first"]["wrote"]
    assert create["url_path"] == save["url_path"] == "nimbus-standard"
    assert save["config"] == {"strategy": {"type": "custom:nimbus"}}
    assert auto["first"]["went"] == ["/nimbus-standard"]
    assert auto["second"] == {"went": ["/there"], "wrote": []}
    # On that dashboard "Check for updates" has nothing to add, so saves nothing.
    assert auto["writes"] == []
    assert auto["told"] == [True, False]
    assert auto["listed"][0]["strategyType"] == "dashboard"

    # test_help_offers_the_same_choices_when_their_own_dashboard_is_gone
    # (household, 30 Dec 2026: it held one button, Lightstream, and no way to
    # check, to see what changed or to go back to tabs of their own).
    helps = auto["helps"]
    assert helps["standard"]["buttons"] == ["check", "own", "lightstream"]
    assert "These tabs update themselves" in helps["standard"]["html"]
    assert "now from Nimbus 9.1" in helps["standard"]["html"]
    assert "latest tabs: they are from Nimbus 9.1" in helps["checked"]["html"]
    assert "<b>Loads:</b> new &lt;dial&gt;" in helps["checked"]["html"]
    # A page left open over an update says so, names the tab and offers it.
    assert helps["old"]["buttons"] == ["reload", "check", "own", "lightstream"]
    assert "changes Solver." in helps["old"]["html"]
    # Their own dashboard's Help is as it was, and an error is not "gone".
    assert helps["theirs"]["buttons"] == ["check", "auto", "lightstream"]
    assert helps["broken"]["buttons"] == ["check", "auto", "lightstream"]
    assert "Compare this dashboard" in helps["theirs"]["html"]
    # Lightstream with no other dashboard left, or none ever named.
    assert helps["alone"]["buttons"] == ["check", "own", "auto"]
    assert helps["never"]["buttons"] == ["check", "own", "auto"]
    assert "What Nimbus 9.1 changed" in helps["never"]["html"]
    assert "Nimbus 9.1 is installed." in helps["never"]["html"]
    assert "latest tabs" not in helps["never"]["html"]
    assert not any(h["wrote"] for h in helps.values()), "looking never writes"
    # "Tabs of my own": a new dashboard at a free address, or the one they have.
    made, theirs = auto["back"]
    assert [m["url_path"] for m in made["wrote"]] == ["nimbus-tabs-2"] * 2
    assert [v["title"] for v in made["wrote"][1]["config"]["views"]] == [
        "Solver",
        "Help",
    ]
    assert made["went"] == ["/nimbus-tabs-2"]
    assert theirs == {"went": ["/theirs"], "wrote": []}

    # test_lightstream_finds_the_self_updating_tabs_once_the_old_ones_are_gone
    harness = """
    globalThis.HTMLElement = class {}; const defs = {}, went = [];
    globalThis.window = globalThis; window.addEventListener = () => {}; window.dispatchEvent = () => {};
    globalThis.CustomEvent = class {}; globalThis.history = { pushState: (a, b, url) => went.push(url) };
    globalThis.customElements = { get: (n) => defs[n], define: (n, k) => { defs[n] = k; } };
    const frame = { style: {} };
    globalThis.document = { createElement: () => frame };
    require("vm").runInThisContext(require("fs").readFileSync(process.argv[1], "utf8"));
    const own = { strategy: { type: "custom:nimbus" } }, old = { views: [{ path: "solver-new" }] };
    const press = async (boards) => {
      const card = Object.create(defs["nimbus-lightstream-card"].prototype);
      const hass = { callWS: async (m) => {
        if (m.type === "lovelace/dashboards/list") return Object.keys(boards).map((url_path) => ({ url_path }));
        if (!boards[m.url_path]) throw new Error("no such dashboard");
        return boards[m.url_path];
      } };
      Object.assign(card, { shadowRoot: { append() {} }, _hass: hass, _config: { standard: "/old" } });
      card._open(); frame.nimbusHost.openStandard("solver");
      await new Promise((r) => setTimeout(r, 10));
    };
    (async () => {
      await press({ old, other: own }); await press({ map: {}, other: own }); await press({ old: own }); await press({});
      await press({ mine: { views: [{ cards: [{ type: "custom:nimbus-tabs-card" }] }] } });
      console.log(JSON.stringify(went)); process.exit(0);
    })();
    """
    run = subprocess.run(
        ["node", "-e", harness, str(CARD.parent / "nimbus-lightstream-card.js")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    assert json.loads(run.stdout) == [
        "/old/solver-new",  # theirs is there: theirs opens
        "/other/solver",  # theirs is gone: the self-updating one
        "/old/solver",
        "/old",
        "/mine/solver",  # only tabs of their own are left: those
    ]

    # test_the_control_panel_hides_p2p_abroad_unless_used (nimbus #2872)
    text = (CARD.parent / "nimbus-dispatch-card-v4.js").read_text(encoding="utf-8")
    assert "(this._noP2p ? '' : '<span><span class=\"dot\"" in text  # the legend
    assert (
        "(this._noP2p || ftHide('P2P') ? '' : ' &middot; P2P&cent;" in text
    )  # the table's note
    start = text.index("function nimbusDispatchNoP2p(")
    body = text[start : text.index("\n}\n", start) + 3]
    plan = "{attributes: {forecast: [{p2p_rate: %s, bonus_price: 0}]}}"
    cases = [("AU", 0), (None, 0), ("DE", 0), ("DE", 0.2)]
    calls = ",".join(
        f"nimbusDispatchNoP2p({{config: {{country: {json.dumps(c)}}}}}, {plan % r})"
        for c, r in cases
    )
    run = subprocess.run(
        ["node", "-e", f"{body}console.log(JSON.stringify([{calls}]))"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert json.loads(run.stdout) == [False, False, True, False]

    # test_the_cards_show_the_homes_own_currency (nimbus #2872): each card's
    # helper, run with Home Assistant's currency.
    for name, helper in (
        ("nimbus-dispatch-card-v4.js", "nimbusDispatchMoney"),
        ("nimbus-regret-card.js", "nimbusRegretMoney"),
        ("nimbus-scorecard-card.js", "nimbusScorecardMoney"),
        ("nimbus-topology-card.js", "nimbusTopologyMoney"),
    ):
        text = (CARD.parent / name).read_text(encoding="utf-8")
        start = text.index(f"function {helper}(")
        body = text[start : text.index("\n}\n", start) + 3]
        code = "\n".join(
            x
            for x in text.replace(body, "").splitlines()
            if not x.strip().startswith("//")
        )
        assert not any(bare in code for bare in ("'$'", '"$"', ">$<", ">$'")), name
        run = subprocess.run(
            [
                "node",
                "-e",
                body + "console.log(JSON.stringify([undefined, 'AUD', 'USD', 'EUR',"
                f" 'GBP', 'SEK', 'nonsense'].map((c) => {helper}("
                "{ config: { currency: c } }))));",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        )
        dollar = {"sign": "$", "amount": "$", "cent": "c", "centSign": "\u00a2"}
        none, aud, usd, eur, gbp, sek, nonsense = json.loads(run.stdout)
        assert none == aud == usd == nonsense == dollar, name  # as it always was
        assert (eur["amount"], eur["cent"], eur["centSign"]) == ("€", "ct", "ct")
        assert (gbp["amount"], gbp["cent"]) == ("£", "p")
        assert (sek["amount"], sek["sign"], sek["cent"]) == ("kr ", "kr", "öre")

    # test_the_scorecard_draws_the_night (household, 27 Dec 2026): each cause
    # starts where the last one stopped, and they end at the total.
    harness = """
    globalThis.HTMLElement = class {}; const defs = {};
    globalThis.window = globalThis; window.addEventListener = () => {};
    globalThis.customElements = { get: (n) => defs[n], define: (n, k) => { defs[n] = k; } };
    require("vm").runInThisContext(require("fs").readFileSync(process.argv[1], "utf8"));
    const card = Object.create(defs["nimbus-scorecard-card"].prototype);
    card._hass = {}; card._m = { cent: "c", amount: "$" };
    const plan = { level_end: 21 }, real = { level_end: 9 };
    const causes_kwh = { house: -9.4, battery_and_losses: -4, solar: 0.01, export: 2.2 };
    const bridge = card._bridge({ causes_kwh, miss_kwh: -11.2 });
    const at = [...bridge.matchAll(/<rect class="([a-z ]+)" x="([\\d.]+)" y="\\d+" width="([\\d.]+)"/g)];
    const daily = [0.5, -0.4, 0].map((saved) => ({ date: "2026-12-20", saved }));
    const start = "2026-12-26T16:00:00+10:00", end = "2026-12-27T07:00:00+10:00";
    const night = { night: "n", start, end, plan, real };
    const empty = card._curve(night);
    card._level = { night: "n", points: [[+new Date(start), 100], [+new Date(end), 9]] };
    console.log(JSON.stringify({ bars: at.map((x) => [x[1], +x[2], +x[2] + +x[3]]), empty,
      none: card._bridge({ causes_kwh: {}, miss_kwh: 0 }), curve: card._curve(night),
      pegs: card._pegs({ days_needed: 5, daily }).match(/<i[^>]*>/g).map((x) => (x.match(/"(.)"/) || [])[1] || "") }));
    process.exit(0);
    """
    run = subprocess.run(
        ["node", "-e", harness, str(CARD.parent / "nimbus-scorecard-card.js")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    drawn = json.loads(run.stdout)
    (house, battery, export, total) = drawn["bars"]
    assert [b[0] for b in drawn["bars"]] == ["wb", "wb", "wg", "wb sum"]
    assert abs(battery[2] - house[1]) < 0.3 and abs(export[1] - battery[1]) < 0.3
    assert abs(total[1] - export[2]) < 0.3 and abs(total[2] - house[2]) < 0.3
    assert drawn["pegs"] == ["g", "b", "z", "", ""]
    assert drawn["none"] == drawn["empty"] == "", "nothing to draw draws nothing"
    assert "plan 21 %" in drawn["curve"] and "real 9 %" in drawn["curve"]

    # test_the_topology_card_reads_a_price_by_its_unit (noosso, 27 Dec 2026:
    # 7.32 ct/kWh was shown as "€7.32"): the same factor as the plan's own.
    from price_intervals import MINOR_UNIT_SPELLINGS, price_unit_scale

    text = (CARD.parent / "nimbus-topology-card.js").read_text(encoding="utf-8")
    start = text.index("function numOf(")
    body = text[start : text.index("\n}\n", start) + 3]
    start = text.index("const TOPOLOGY_MINOR_UNITS")
    body += text[start : text.index("\n}\n", start) + 3]
    units = [f"{u}/kWh" for u in sorted(MINOR_UNIT_SPELLINGS)]
    units += ["$/kWh", "EUR/kWh", "EUR/MWh", "ct / kWh", "", None]
    run = subprocess.run(
        [
            "node",
            "-e",
            body + f"console.log(JSON.stringify({json.dumps(units)}.map((u) => "
            "topologyPrice({ state: '7.32', attributes: { unit_of_measurement: u } }))))",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    for unit, got_price in zip(units, json.loads(run.stdout), strict=True):
        assert abs(got_price - 7.32 * price_unit_scale(unit)) < 1e-9, unit
    assert "? numOf(this._entityState(cfg.switchboard.import_price))" not in text

    # test_no_card_names_one_homes_city, and the near-white line shows on a
    # light theme (the same report).
    text = (CARD.parent / "nimbus-regret-card.js").read_text(encoding="utf-8")
    assert '"(Brisbane)"' not in text and '" (Brisbane)"' not in text
    text = (CARD.parent / "nimbus-chart-card.js").read_text(encoding="utf-8")
    assert '=== "#e8eaf0" ? ink : c' in text
    assert '=== "#ffffff" ? col.ink' in text  # and the Now line
