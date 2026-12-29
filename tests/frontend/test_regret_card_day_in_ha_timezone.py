"""The Regret card asks for its day in Home Assistant's own time zone.

The card built its window as `<day>T00:00:00+10:00`, Brisbane's offset,
written in when the reference household was the only install. Any install
in another zone, or on daylight saving, was scored on Brisbane's midnight.
`compute_quality_report` already anchors an offset-less time to Home
Assistant's configured zone (`services._coerce_datetime`), so the card
sends local midnight with no offset at all.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess

CARD = (
    pathlib.Path(__file__).resolve().parents[2]
    / "custom_components"
    / "nimbus_load"
    / "frontend"
    / "nimbus-regret-card.js"
)


def test_the_scored_day_carries_no_fixed_utc_offset():
    code = "\n".join(
        line
        for line in CARD.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("//")
    )
    assert not re.search(r"T00:00:00[+-]\d\d:\d\d", code), (
        "a fixed offset scores every other zone on the wrong midnight"
    )
    assert "T00:00:00`" in code

    # test_every_card_reads_the_homes_clock_not_the_devices (Forgejo
    # nimbus-issues 52): one block, the same in every card that shows a time.
    cards = sorted(CARD.parent.glob("nimbus-*.js"))
    clocks = {}
    for card in cards:
        text = card.read_text(encoding="utf-8")
        if "window.NimbusHouseDate" in text:
            start = text.index("window.NimbusHouseDate = window.NimbusHouseDate ||")
            end = text.index("\n})();\n", start) + len("\n})();\n")
            clocks[card.name] = text[start:end]
            text = text[:start] + text[end:]
            assert "window.NimbusHouseDate.zone = " in text, card.name
        if card.name == "nimbus-solar-card.js":
            continue  # names the zone itself, on every line that needs it
        device = (
            r"new Date\([^()]*(\([^()]*\))?[^()]*\)\.(toLocale|get(Hours|Date|Day))"
        )
        assert not re.search(device, text), card.name
    assert len(clocks) == 6 and len(set(clocks.values())) == 1, sorted(clocks)
    page = (CARD.parent / "lightstream" / "index.html").read_text(encoding="utf-8")
    assert "window.Date = window.NimbusHouseDate;" in page

    # test_the_clock_is_right_from_any_device: run where Node is installed.
    node = shutil.which("node")
    if node is None:
        return
    script = (
        "globalThis.window = globalThis;"
        + next(iter(clocks.values()))
        + """
const H = window.NimbusHouseDate, out = [];
const at = (z, t) => { H.zone = z; const d = new H(t); return [d.getFullYear(), d.getMonth() + 1, d.getDate(), d.getDay(), d.getHours(), d.getMinutes()].join(" "); };
const day = (z, t, n) => { H.zone = z; const d = new H(t); d.setHours(0, 0, 0, 0); d.setDate(d.getDate() + n); return d.toISOString(); };
out.push(at("Australia/Brisbane", "2026-12-28T14:30:00Z"));   // half past midnight there
out.push(at("Asia/Kolkata", "2026-12-28T18:45:00Z"));
out.push(day("Australia/Brisbane", "2026-12-28T14:30:00Z", 0));
out.push(day("Europe/Berlin", "2026-03-28T12:00:00Z", 1), day("Europe/Berlin", "2026-03-28T12:00:00Z", 2));   // the clocks change on 29 March
out.push(day("America/New_York", "2026-10-31T16:00:00Z", 2));
H.zone = "Australia/Brisbane";
out.push(new H("2026-12-29T12:00:00").toISOString(), new H(2026, 11, 29).toISOString(), new H("2026-12-29T12:00:00+01:00").toISOString());
out.push(new H("2026-12-28T14:30:00Z").toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }));
out.push(String(new H("2026-12-28T14:30:00Z") instanceof Date), String(new H("nonsense").getHours()));
console.log(JSON.stringify(out));
"""
    )
    for device in ("Australia/Sydney", "America/Los_Angeles", "UTC", "Asia/Kolkata"):
        run = subprocess.run(
            [node, "-e", script],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "TZ": device},
        )
        assert json.loads(run.stdout) == [
            "2026 12 29 2 0 30",
            "2026 12 29 2 0 15",
            "2026-12-28T14:00:00.000Z",
            "2026-03-28T23:00:00.000Z",
            "2026-03-29T22:00:00.000Z",
            "2026-11-02T05:00:00.000Z",
            "2026-12-29T02:00:00.000Z",
            "2026-12-28T14:00:00.000Z",
            "2026-12-29T11:00:00.000Z",
            "00:30",
            "true",
            "NaN",
        ], device
