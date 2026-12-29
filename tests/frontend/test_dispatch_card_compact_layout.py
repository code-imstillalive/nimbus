"""Acceptance test for nimbus issue #459 (Mark Purcell): the compact,
phone-width forecast-table layout on `nimbus-dispatch-card-v4.js`.

Approach: parse the CSS embedded in the card's JS file with `tinycss2`
and assert on the rule structure. Zero new infra -- no browser, no Node,
no visual-diff step. This proves:

1. The wide (default) format shows the pill share bar, hides the split
   dot, shows the inline lowercase "now" tag and hides the compact
   "NOW" badge -- Raf's v0.94.157/.158 rendering is preserved.
2. Header spans .hdr-name and .hdr-unit render inline in wide mode
   (unit sits next to name), and stack as blocks in compact mode.
3. A single `@container (max-width: 530px)` rule (on the card) flips the table
   into the compact format when its wrap resolves narrow.
4. Inside that container rule: the table switches to auto layout at
   100% width; TIME is exactly 5ch; source, fees, p2p and net columns
   are hidden; buy is red, sell is green; grid-pos is green and
   grid-neg is red (trader convention).
5. Row rendering emits the classes the compact CSS targets, so a
   silent regression to unclassed cells cannot pass the CSS-only test.

What it does not catch: a browser bug that ignores the container rule,
a visual regression inside the wide format, or a real-device
container-width edge. Those need a browser harness, which nimbus does
not have today -- worth a follow-up if the compact-layout logic ever
grows further.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
from collections.abc import Iterable

import pytest
import tinycss2

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
CARD_JS = (
    REPO_ROOT
    / "custom_components"
    / "nimbus_load"
    / "frontend"
    / "nimbus-dispatch-card-v4.js"
)


# --------------------------------------------------------------------------- #
# CSS extraction                                                              #
# --------------------------------------------------------------------------- #


def _extract_shadow_css(js_src: str) -> str:
    """Concatenate every single-quoted string literal between the
    `'<style>'` opener and the `'</style>'` closer in the card's
    shadowRoot.innerHTML assignment.

    The card file emits CSS as many `'...' +` string literals in a JS
    concatenation. JS `//` comment lines between literals are skipped.
    Escaped characters common to JS string literals are unescaped so
    tinycss2 sees the real CSS bytes.
    """
    lines = js_src.splitlines()
    start = end = None
    for i, line in enumerate(lines):
        if start is None and "'<style>'" in line:
            start = i
        elif start is not None and "'</style>'" in line:
            end = i
            break
    if start is None or end is None:
        raise AssertionError(
            "could not locate <style>...</style> boundaries in the card JS"
        )
    lit = re.compile(r"'((?:[^'\\]|\\.)*)'")
    parts: list[str] = []
    for line in lines[start + 1 : end]:
        stripped = line.strip()
        if stripped.startswith("//"):
            continue
        for m in lit.finditer(line):
            parts.append(m.group(1))
    return "".join(parts).replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n")


@pytest.fixture(scope="module")
def css_text() -> str:
    return _extract_shadow_css(CARD_JS.read_text())


@pytest.fixture(scope="module")
def top_rules(css_text: str):
    return tinycss2.parse_stylesheet(css_text, skip_comments=True, skip_whitespace=True)


# --------------------------------------------------------------------------- #
# Rule helpers                                                                #
# --------------------------------------------------------------------------- #


def _iter_qualified(rules) -> Iterable:
    """Yield qualified (non-at) rules in order."""
    for r in rules:
        if r.type == "qualified-rule":
            yield r


def _prelude_text(rule) -> str:
    return tinycss2.serialize(rule.prelude).strip()


def _decls(rule) -> dict[str, str]:
    """Return a {property: value} dict for a qualified rule's declarations."""
    out: dict[str, str] = {}
    for d in tinycss2.parse_declaration_list(
        rule.content, skip_comments=True, skip_whitespace=True
    ):
        if d.type == "declaration":
            out[d.lower_name] = tinycss2.serialize(d.value).strip()
    return out


def _find_rule(rules, selector_predicate) -> object | None:
    """Return the first qualified rule whose selector matches the predicate."""
    for r in _iter_qualified(rules):
        if selector_predicate(_prelude_text(r)):
            return r
    return None


def _find_container(top_rules, expected_prelude: str):
    """Return the @container at-rule whose prelude matches expected_prelude
    (normalized whitespace). Fails the test with a clear message otherwise.
    """
    for r in top_rules:
        if r.type == "at-rule" and r.at_keyword == "container":
            prelude = _prelude_text(r)
            if " ".join(prelude.split()) == " ".join(expected_prelude.split()):
                return r
    preludes = [
        _prelude_text(r)
        for r in top_rules
        if r.type == "at-rule" and r.at_keyword == "container"
    ]
    raise AssertionError(
        f"@container rule with prelude '{expected_prelude}' not found. "
        f"Saw preludes: {preludes}"
    )


def _container_body_rules(container_rule):
    """tinycss2 stores an at-rule's block body under `.content` as a raw
    component-value list -- parse it as a nested stylesheet."""
    inner_css = tinycss2.serialize(container_rule.content)
    return tinycss2.parse_stylesheet(
        inner_css, skip_comments=True, skip_whitespace=True
    )


# --------------------------------------------------------------------------- #
# Wide-format defaults                                                        #
# --------------------------------------------------------------------------- #


def test_wide_default_pill_visible_and_dot_hidden(top_rules, compact_rules):
    # test_wide_default_pill_visible_and_dot_hidden: At the default (wide) container width, the pill share bar shows and
    wide = _find_rule(top_rules, lambda s: s == ".src-wide")
    assert wide is not None, ".src-wide default rule missing"
    d = _decls(wide)
    assert d.get("display") == "inline-flex", (
        f".src-wide should default to inline-flex, got {d.get('display')!r}"
    )

    compact = _find_rule(top_rules, lambda s: s == ".src-compact")
    assert compact is not None, ".src-compact default rule missing"
    assert _decls(compact).get("display") == "none", (
        ".src-compact should default to display: none on wide cards"
    )

    # test_wide_default_now_tag_wide_visible_compact_hidden: At the default (wide) container width, the inline lowercase 'now'
    wide = _find_rule(top_rules, lambda s: s == ".time-nowtag-wide")
    assert wide is not None, ".time-nowtag-wide default rule missing"
    assert _decls(wide).get("display") == "inline"

    compact = _find_rule(top_rules, lambda s: s == ".time-nowtag-compact")
    assert compact is not None, ".time-nowtag-compact default rule missing"
    assert _decls(compact).get("display") == "none"

    # test_wide_default_header_spans_inline: Wide-card default: .hdr-name and .hdr-unit sit inline so column
    r = _find_rule(top_rules, lambda s: s == ".hdr-name, .hdr-unit")
    assert r is not None, "default rule for .hdr-name, .hdr-unit missing"
    assert _decls(r).get("display") == "inline"

    # test_source_dot_class_defined: The 9px split dot itself must exist as a class so the source cell's
    dot = _find_rule(top_rules, lambda s: s == ".source-dot")
    assert dot is not None, ".source-dot class missing"
    d = _decls(dot)
    assert "border-radius" in d and "50%" in d["border-radius"], (
        ".source-dot must be a circle (border-radius: 50%)"
    )
    # Width must be a small px value -- allow 8-12px inclusive.
    width = d.get("width", "")
    m = re.match(r"(\d+)px", width)
    assert m and 8 <= int(m.group(1)) <= 12, (
        f".source-dot width should be ~9px (a 1ch column fits), got {width!r}"
    )

    seg_a = _find_rule(top_rules, lambda s: s == ".source-dot .seg-a")
    seg_b = _find_rule(top_rules, lambda s: s == ".source-dot .seg-b")
    assert seg_a is not None and seg_b is not None, (
        ".source-dot must define .seg-a and .seg-b sub-rules"
    )
    # Colours from the legend: orange (solar) and blue (grid).
    assert _decls(seg_a).get("background") == "#ffb340"
    assert _decls(seg_b).get("background") == "#4fa3ff"

    # test_compact_container_exists_exactly_once
    matches = [
        r
        for r in top_rules
        if r.type == "at-rule"
        and r.at_keyword == "container"
        and "max-width" in _prelude_text(r)
    ]
    assert len(matches) == 1, (
        f"expected exactly one compact (max-width) @container rule, found {len(matches)}"
    )

    # test_compact_table_layout_auto_and_full_width: Inside the compact block, the table switches to auto layout at
    r = _find_rule(compact_rules, lambda s: s == "table.ftable")
    assert r is not None, "table.ftable rule missing from compact @container"
    d = _decls(r)
    assert d.get("table-layout") == "auto", (
        f"compact table.ftable should be table-layout: auto, "
        f"got {d.get('table-layout')!r}"
    )
    assert d.get("min-width") == "0", (
        f"compact table.ftable should reset min-width to 0, got {d.get('min-width')!r}"
    )
    assert d.get("width") == "100%", (
        f"compact table.ftable should span the full container, "
        f"got width {d.get('width')!r}"
    )

    # test_compact_time_col_is_exactly_5ch: TIME becomes exactly 5 characters (HH:MM or the NOW badge).
    r = _find_rule(
        compact_rules,
        lambda s: "th.time-col" in s and "td.time-col" in s,
    )
    assert r is not None, "compact th/td.time-col rule missing"
    d = _decls(r)
    assert d.get("width") == "5ch", (
        f"time-col width should be 5ch, got {d.get('width')!r}"
    )
    assert d.get("min-width") == "5ch"
    assert d.get("max-width") == "5ch"

    # test_compact_header_spans_stack_as_blocks: Inside the compact block, the two header spans render as blocks so
    name = _find_rule(compact_rules, lambda s: s == "table.ftable thead th .hdr-name")
    unit = _find_rule(compact_rules, lambda s: s == "table.ftable thead th .hdr-unit")
    assert name is not None, "compact block must set .hdr-name to block"
    assert unit is not None, "compact block must set .hdr-unit to block"
    assert _decls(name).get("display") == "block"
    assert _decls(unit).get("display") == "block"

    # test_compact_now_row_shows_now_tag_not_clock: On the now row inside the compact block, the clock text is hidden
    clock_hidden = _find_rule(
        compact_rules,
        lambda s: "tr.now-row" in s and "time-clock" in s,
    )
    assert clock_hidden is not None, (
        "compact block must hide .time-clock on the now-row"
    )
    assert _decls(clock_hidden).get("display") == "none"

    tag_shown = _find_rule(
        compact_rules,
        lambda s: "tr.now-row" in s and "time-nowtag-compact" in s,
    )
    assert tag_shown is not None, (
        "compact block must show .time-nowtag-compact on the now-row"
    )
    assert _decls(tag_shown).get("display") == "inline"

    # test_compact_hides_source_column: Compact block hides the SOURCE column (share pill / dot) entirely.
    _assert_column_hidden(compact_rules, "col-source")

    # test_compact_hides_fees_column: Compact block hides the FEES column entirely.
    _assert_column_hidden(compact_rules, "col-fees")

    # test_compact_hides_p2p_column: Compact block hides the P2P column entirely.
    _assert_column_hidden(compact_rules, "col-p2p")

    # test_compact_hides_net_column: Compact block hides the NET$ column entirely.
    _assert_column_hidden(compact_rules, "col-net")

    # --------------------------------------------------------------------------- #
    # Compact colouring: buy red, sell green, grid trader-convention              #
    # --------------------------------------------------------------------------- #
    # test_compact_buy_color_is_red: Buy data cell and header are red in compact (matches sample).
    for selector in ("table.ftable td.buy-color", "table.ftable th.buy-color"):
        r = _find_rule(compact_rules, lambda s, sel=selector: s == sel)
        assert r is not None, f"compact block missing rule for {selector}"
        assert _decls(r).get("color") == "#e04a3f", (
            f"{selector} should be red (#e04a3f), got {_decls(r).get('color')!r}"
        )

    # test_compact_sell_color_is_green: Sell data cell and header are green in compact (matches sample).
    for selector in ("table.ftable td.sell-color", "table.ftable th.sell-color"):
        r = _find_rule(compact_rules, lambda s, sel=selector: s == sel)
        assert r is not None, f"compact block missing rule for {selector}"
        assert _decls(r).get("color") == "#3ddc84", (
            f"{selector} should be green (#3ddc84), got {_decls(r).get('color')!r}"
        )

    # test_compact_grid_pos_green_neg_red: Trader-convention grid colour in compact: positive (import) green,
    pos = _find_rule(
        compact_rules,
        lambda s: s == "table.ftable td.col-grid.grid-pos",
    )
    neg = _find_rule(
        compact_rules,
        lambda s: s == "table.ftable td.col-grid.grid-neg",
    )
    assert pos is not None, "compact block missing td.col-grid.grid-pos rule"
    assert neg is not None, "compact block missing td.col-grid.grid-neg rule"
    # Values include '!important' which tinycss2 preserves in the serialised
    # value; assert the hex prefix is right rather than exact equality.
    pos_color = _decls(pos).get("color", "")
    neg_color = _decls(neg).get("color", "")
    assert pos_color.startswith("#3ddc84"), (
        f"grid-pos should be green (#3ddc84...), got {pos_color!r}"
    )
    assert neg_color.startswith("#e04a3f"), (
        f"grid-neg should be red (#e04a3f...), got {neg_color!r}"
    )


# --------------------------------------------------------------------------- #
# Compact @container block                                                    #
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def compact_container(top_rules):
    # Household, 19 Oct 2026: the compact query reads the card (:host), not
    # .ftable-wrap, so the table's grid track can size to the table.
    return _find_container(top_rules, "(max-width: 530px)")


@pytest.fixture(scope="module")
def compact_rules(compact_container):
    return _container_body_rules(compact_container)


# --------------------------------------------------------------------------- #
# Compact column drops                                                        #
# --------------------------------------------------------------------------- #


def _assert_column_hidden(compact_rules, col_class: str) -> None:
    r = _find_rule(
        compact_rules,
        lambda s: f"th.{col_class}" in s and f"td.{col_class}" in s,
    )
    assert r is not None, f"compact block must hide .{col_class} column"
    assert _decls(r).get("display") == "none"


# --------------------------------------------------------------------------- #
# Row rendering: the HTML the CSS is targeting must actually exist            #
# --------------------------------------------------------------------------- #


def test_row_html_emits_source_time_and_column_classes():
    # test_row_html_emits_source_time_and_column_classes: Static grep on the JS source: every forecast row includes the wide
    src = CARD_JS.read_text()
    for expected in (
        'class="src-wide"',
        'class="src-compact"',
        'class="time-nowtag-wide',
        'class="time-nowtag-compact',
        'class="time-clock"',
        'class="source-dot',
        # 2026-09-07 (v0.94.163): column classifiers for hide + colour
        "col-source",
        "col-buy buy-color",
        "col-fees",
        "col-sell sell-color",
        "col-p2p",
        "col-load",
        "col-pv",
        "col-batt",
        "col-grid",
        "col-soc",
        "col-net",
        # Header two-line spans
        'class="hdr-name"',
        'class="hdr-unit"',
    ):
        assert expected in src, (
            f"row/header rendering must include '{expected}' -- the CSS "
            f"above targets it and would be silently no-op otherwise"
        )

    # test_row_html_emits_grid_sign_class: Static grep: the sign-conditional grid class (grid-pos / grid-neg)
    src = CARD_JS.read_text()
    assert "grid-pos" in src and "grid-neg" in src, (
        "row rendering must emit grid-pos / grid-neg sign classes"
    )
    assert "gridSignClass" in src, (
        "row rendering must derive gridSignClass from the row's grid value"
    )

    # test_unused_price_columns_are_named (Mark Purcell, 28 Dec 2026): Fees and
    # Cons are hidden while no period of the plan has one, in both looks, and
    # are back as soon as one has.
    if shutil.which("node") is None:
        return
    page = CARD_JS.parent / "lightstream" / "index.html"
    for path, name in (
        (CARD_JS, "nimbusDispatchUnusedColumns"),
        (page, "unusedColumns"),
    ):
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        start = text.index(f"function {name}(")
        body = text[start : text.index("\n}\n", start) + 3]
        plain = "{import_price: .3, import_price_raw: .3}"
        fee = "{import_price: .35, import_price_raw: .3}"
        moved = (
            "{import_price: .32, import_price_raw: .3, "
            "import_price_source: 'consolidated', consolidated_import_price: .32}"
        )
        # Mark Purcell, 29 Dec 2026: a second price source is not a fee, and
        # a fee in rows that are not shown does not bring the column.
        other = (
            "{import_price: .2092, import_price_raw: .2047, "
            "import_price_source: 'secondary', import_price_before_fees: .2092}"
        )
        out = subprocess.run(
            [
                "node",
                "-e",
                (
                    f"{body} console.log(JSON.stringify([[], [{plain}], [{plain},{fee}],"
                    f" [{plain},{moved}], [{fee},{moved}], [{plain},{other}]]"
                    f".map((p) => {name}(p)).concat([{name}([{plain},{fee}], {{}}, [{plain}])])))"
                ),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert out == (
            '[["Fees","Cons"],["Fees","Cons"],["Cons"],["Fees"],[],'
            '["Fees","Cons"],["Fees","Cons"]]'
        )
        # P2P goes by its settings (nimbus-issues 48): a home with none loses
        # the column in any country; one still unread, or any set, keeps it.
        rate = "solver_p2p_block_{}_rate_kw"
        none = {rate.format(n): 0 for n in (1, 2, 3)} | {"solver_p2p_bonus_price": 0}
        homes = [
            {},
            none,
            none | {rate.format(2): 5},
            none | {rate.format(1): None},
            none | {"solver_p2p_bonus_price": 0.1},
            none | {"solver_p2p_matched_rate_forecast_sensor": "sensor.x"},
        ]
        matched = f"{name}([{{p2p_rate: .3}}], {json.dumps(none)})"
        script = (
            f"{body} console.log(JSON.stringify([...{json.dumps(homes)}"
            f".map((s) => {name}([], s)), {matched}].map((c) => c.includes('P2P'))))"
        )
        shown = subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True
        )
        assert json.loads(shown.stdout) == [False, True, *[False] * 5]
    # test_the_rings_fit_any_number (Mark Purcell, 28 Dec 2026): the fifth ring
    # of At a glance had a radius of -2, and Lightstream's Solver tab was gone.
    line = re.search(
        r"^function ringStep\(.*$", page.read_text(encoding="utf-8"), re.MULTILINE
    )
    assert line and "const r = 78 - k * step;" in page.read_text(encoding="utf-8")
    script = f"{line[0]} console.log(JSON.stringify([1, 2, 4, 5, 12].map(ringStep)))"
    steps = json.loads(
        subprocess.run(
            ["node", "-e", script], capture_output=True, text=True, check=True
        ).stdout
    )
    assert steps[:3] == [20, 20, 20]
    assert 78 - 4 * steps[3] >= 14 and 78 - 11 * steps[4] >= 14
    # The Total row has a cell for every column.
    total = src[src.index('<tr class="total-row">') :]
    total = total[: total.index("</tr>")]
    head = src[src.index('<th class="time-col col-time">') :]
    head = head[: head.index("</tr></thead>")]
    assert total.count("<td") + 1 == head.count("<th ")
