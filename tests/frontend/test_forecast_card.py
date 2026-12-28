"""nimbus #1529: the Forecaster charts, auto-detected.

`nimbus-forecast-card.js` builds the reference household's two
apexcharts-card charts ("Nimbus Power Signals", "Nimbus Load Forecasts")
from whatever Nimbus entities the install has, and hands the config to
apexcharts-card. On the reference install those charts were produced by a
Python generator script against its own entity ids.

## How this was verified, and what this file can and cannot check

Run headlessly (Playwright, Chromium) against a fixture of the reference
household's real production state, read-only, 5 Oct 2026, and diffed
series by series against that install's live charts:

* Power Signals: 20 series against the live 20. Every colour, axis, fill
  and dash identical. By design the weather overlay comes from Nimbus's
  own temperature/humidity forecasts rather than a household's weather
  integration.
* Load Forecasts: 40 against the live 38. The two extra are a Load the
  hand-maintained chart had never been given (the EV charger). Every
  circuit colour matched the generator's hash except the five the
  household had hand-picked.

CI has no Node (same posture as every test in this directory), so what is
pinned here is structure that would silently break the card.
"""

from __future__ import annotations

import colorsys
import json
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PKG = REPO_ROOT / "custom_components" / "nimbus_load"
CARD_JS = PKG / "frontend" / "nimbus-forecast-card.js"


def _card() -> str:
    return CARD_JS.read_text(encoding="utf-8")


def test_card_is_registered_with_a_matching_tag():
    # test_card_is_registered_with_a_matching_tag
    # test_card_is_registered_with_a_matching_tag
    frontend_py = (PKG / "frontend.py").read_text(encoding="utf-8")
    assert (
        '_CardAsset("nimbus-forecast-card.js", "nimbus-forecast-card")' in frontend_py
    )
    src = _card()
    assert (
        'nimbusRegisterCard("nimbus-forecast-card", NimbusForecastCard)' in src
    )  # nimbus #1601
    assert 'type: "nimbus-forecast-card"' in src

    # test_renders_through_nimbus_chart_card_not_apexcharts (household, 10 Dec 2026)
    src = _card()
    assert 'document.createElement("nimbus-chart-card")' in src
    assert 'customElements.get("nimbus-chart-card")' in src
    assert 'apexcharts-card")' not in src
    assert "needs ApexCharts" not in src

    # test_chart_card_ships_with_echarts_and_is_registered
    chart = (PKG / "frontend" / "nimbus-chart-card.js").read_text(encoding="utf-8")
    assert '_CardAsset("nimbus-chart-card.js", "nimbus-chart-card")' in frontend_py
    assert '_LIBRARIES: tuple[str, ...] = ("echarts.min.js",)' in frontend_py
    assert (PKG / "frontend" / "echarts.min.js").stat().st_size > 500_000
    assert (PKG / "frontend" / "ECHARTS_LICENSE.txt").is_file()
    assert 'nimbusChartRegisterCard("nimbus-chart-card", NimbusChartCard)' in chart

    # Lightstream (household, 27 Dec 2026: "developed in parallel ... and synced
    # each release", "work offline ... but not become ginormous")
    page_dir = PKG / "frontend" / "lightstream"
    page = (page_dir / "index.html").read_text(encoding="utf-8")
    views = (PKG / "forecaster_dashboard.py").read_text(encoding="utf-8")
    views = views.split("STANDARD_VIEWS:", 1)[1].split("CARD_TYPE =", 1)[0]
    tabs = re.findall(r'<a href="#[a-z-]+" data-v="[a-z-]+">([^<]+)</a>', page)
    standard = re.findall(r'"title": "([^"]+)"', views)
    assert len(standard) >= 9 and set(standard) <= set(tabs), (standard, tabs)
    asks = re.search(r"for \(const n of (\[[^\]]+\])\)", page)
    assert asks, "the page no longer asks Nimbus's cards for their data"
    cards = json.loads(asks[1])
    assert cards and all((PKG / "frontend" / c).is_file() for c in cards)
    for text in (page, (page_dir / "matrix.html").read_text(encoding="utf-8")):
        outside = set(re.findall(r"https?://[^\s\"'<>)]+", text))
        assert outside <= {"http://www.w3.org/2000/svg"}, outside
        for own in re.findall(r'(?:src|href)="(vendor/[^"]+)"', text):
            assert (page_dir / own).is_file(), own
    # On a phone (household, 28 Dec 2026): the Matrix hid nine of its buttons and
    # held every swipe.
    matrix = (page_dir / "matrix.html").read_text(encoding="utf-8")
    assert "STG.style.touchAction='pan-y'" in matrix
    shown = matrix.rindex("@media (max-width:760px){.dock{")
    hidden = matrix.rindex(".dock button:not(.all){display:none}")
    assert hidden < shown and ".dock button:not(.all){display:block}" in matrix[shown:]
    # Topology draws what was found, never what it is called: a home whose
    # batteries aren't called "Tower" had them on top of each other (28 Dec 2026).
    drawing = page[
        page.index("function topologyHome(") : page.index("function scorecard")
    ]
    assert not re.search(r"/\^?(?:string|tower|grid)\b", drawing)
    assert "phone = cw < 820" in drawing  # a phone has a drawing of its own
    # Everything the Topology card finds is asked of it, not found a second way.
    topology = (PKG / "frontend" / "nimbus-topology-card.js").read_text(
        encoding="utf-8"
    )
    for found in ("_discoverLoads", "_discoverControllableLoads"):
        assert f"TC.{found}(" in drawing and f"  {found}(" in topology, found
    assert "failed_load_entities" in drawing and "'no answer'" in page
    # Power Flow and Topology are one drawing seen two ways (household, 28 Dec
    # 2026): both ask the one renderer, fed by the one description of the home.
    assert page.count("function coreStage(") == 1
    flow = page.split("function powerFlow(", 1)[1].split("\n}\n", 1)[0]
    assert "coreStage(box, powerPlan(h," in flow and "topologyHome(TC)" in flow
    assert "coreStage(box, L," in drawing
    # One inverter charging another's battery crosses the switchboard in the
    # colour of its source, and both plugs have their brick (28 Dec 2026).
    assert page.count("fromCore = coreFeed(h)") == 2
    assert page.count(", short ? -i.batt - i.solar : 0])") == 4
    assert "L.ins.filter(q => q[4] > .02).map(q => ({ y: q[0]" in page
    # Without a grid meter there is no grid figure, not a zero.
    assert page.count("if (h.grid != null) fig(Math.abs(h.grid),") == 4
    size = sum(f.stat().st_size for f in page_dir.rglob("*") if f.is_file())
    assert size < 1_500_000, f"Lightstream has grown to {size} bytes"

    # card-mod styles written for apexcharts-card keep their element ids
    for eid in ("header", "header__title", "header__states", "graph-wrapper"):
        assert eid in chart
    # Home Assistant hands a card a frozen config: the card works on a copy,
    # since it keeps prepared transforms on each series (devhub, 10 Dec 2026:
    # every Solver chart with a transform drew empty).
    assert "this._c = JSON.parse(JSON.stringify(config));" in chart
    # history is read once, then only what is new since the last read
    assert "cache.to ? Math.max(cache.to - 6e4, win.start)" in chart
    # text from series names goes in as text, never markup
    assert "innerHTML" not in chart.split("_build()", 1)[1].split("_start()", 1)[1]

    # test_every_nimbus_attribute_the_card_reads_is_published
    src = _card()
    read = set(re.findall(r"\battributes\.([a-z_]+)", src))
    read -= {"friendly_name", "unit_of_measurement", "forecast"}
    assert read, "found no attribute reads -- the pattern above is stale"
    publishers = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (PKG / "const.py", PKG / "sensor.py", PKG / "solver_publish.py")
    )
    missing = sorted(a for a in read if f'"{a}"' not in publishers)
    assert not missing, f"card reads attributes nothing publishes: {missing}"

    # test_discovers_rather_than_lists
    src = _card()
    for needle in (
        'id.startsWith("sensor.nimbus_")',
        'a.subentry_type === "load"',
        'a.subentry_type === "power_signal"',
        "solver_load_forecast_sensor",
        'st["sensor.nimbus_solver_battery_forecast"]',
        "s.attributes.source_sensor",
    ):
        assert needle in src, needle
    # No household entity id may appear in the card.
    assert not re.search(r"sensor\.(cb_|logger_|archerfield|pirateweather)", src)

    # test_w_sources_are_scaled_to_kw
    # nimbus #1570: any power unit through the shared table, not only W
    # behind a kW forecast; test_1570_every_reader_and_card_converts.py checks the table.
    src = _card()
    assert (
        "NimbusForecastCard.powerScaleToKw(unit) / NimbusForecastCard.powerScaleToKw(fu)"
        in src
    )
    assert 'if (k !== 1) series.transform = "return x * " + k + ";";' in src

    # test_python_reference_hash_matches_live_colours: The live chart's circuit colours, as rendered on the reference
    live = {
        "sensor.nimbus_cb_lt_l1_power_forecast": "#CB4D9A",
        "sensor.nimbus_cb_pw_ac_b1_power_forecast": "#4DCB79",
        "sensor.nimbus_cb_pw_comms_power_forecast": "#514DCB",
        "sensor.nimbus_cb_pw_oven_power_forecast": "#92CB4D",
    }
    for eid, colour in live.items():
        assert _py_hash_color(eid) == colour, eid

    # test_the_legend_names_the_next_value_not_the_plans_last_one: the level is
    # drawn at each period's end, so nothing of it lies before now.
    chart = (PKG / "frontend" / "nimbus-chart-card.js").read_text(encoding="utf-8")
    now = chart[chart.index("_current(s, pts, win) {") :]
    now = now[: now.index("\n  }\n")]
    assert "for (const p of pts) if (p[1] !== null) { v = p[1]; break; }" in now
    assert "pts.length - 1" not in now

    # test_a_battery_sensor_counting_charging_is_turned_over, and the chart is
    # built again when that setting arrives late or changes.
    src = _card()
    sig = src[src.index("const sig = JSON.stringify([") :]
    assert "this._countsCharging(s)" in sig[: sig.index("]);")]
    assert 'NIMBUS_FC_GEN[over ? "valueOver" : "value"]' in src
    assert 'lowerOver: "return entity.attributes.forecast.map' in src
    assert "p.upper == null ? null : -p.upper]" in src

    # test_js_hash_port_has_the_same_constants
    src = _card()
    body = src[src.index("function nimbusFcHashColor") :]
    body = body[: body.index("\n}\n")]
    assert "Math.imul(h, 31) + entityId.charCodeAt(i)) >>> 0" in body
    assert "(h % 360) / 360.0" in body
    assert "const l = 0.55;" in body and "const s = 0.55;" in body
    assert "Math.floor(x * 255)" in body

    # test_soc_series_is_labelled_percent_not_the_plan_sensors_kw: The Solver plan sensor's unit is kW, so without an explicit unit the
    src = _card()
    soc = src[src.index('name: "Battery level plan"') :]
    soc = soc[: soc.index("}")]
    assert 'unit: "%"' in soc

    # test_sizes_itself_full_width_in_a_sections_view
    # test_sizes_itself_full_width_in_a_sections_view: Without getGridOptions() a sections view gives the card a small
    src = _card()
    body = src[src.index("getGridOptions()") :]
    body = body[: body.index("}") + 1]
    assert 'columns: "full"' in body
    assert 'rows: "auto"' in body
    assert ":host{display:block;width:100%}" in src

    # test_charts_refresh_once_a_minute_not_on_every_state_change: nimbus #1602: with no update_interval, the chart refreshes on
    src = _card()
    base = src[src.index("_base(title, height) {") :]
    base = base[: base.index("\n  }\n")]
    assert 'update_interval: "1min"' in base
    # Both charts are built from _base(): nothing builds a chart config
    # that could skip it.
    assert src.count('type: "custom:nimbus-chart-card"') == 1
    assert src.count("this._base(") >= 2

    # test_no_loading_spinner_on_each_refresh: The household still saw the spinner on every one-minute refresh with
    src = _card()
    base = src[src.index("_base(title, height) {") :]
    base = base[: base.index("\n  }\n")]
    assert "show: { loading: false }" in base

    # test_history_lines_are_steps_not_smoothed: Household, 9 Oct 2026: hot water history was drawn as a smooth ramp
    src = _card()
    hist = src[src.index("  _history(s, name, color, yaxis, width) {") :]
    hist = hist[: hist.index("\n  }\n")]
    assert 'curve: "stepline"' in hist
    script = (
        pathlib.Path(__file__).resolve().parents[2]
        / "docs/real-world-integration/files/lovelace_build_merged_forecast_chart.py"
    ).read_text(encoding="utf-8")
    assert script.count('"curve": "stepline"') == script.count('(history)",')


def _py_hash_color(entity_id: str) -> str:
    """The generator script's own _hash_color_for(), verbatim in logic."""
    h = 0
    for ch in entity_id:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, 0.55, 0.55)
    return f"#{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"
