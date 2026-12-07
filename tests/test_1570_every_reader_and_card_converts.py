"""nimbus #1570: the wiring and the text this behaviour depends on. Checks that
read source text, kept apart until the decision on source-reading tests
(#1837); the behaviour is in tests/v2/orchestration/test_power_units.py."""

from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
CC = ROOT / "custom_components" / "nimbus_load"
FE = CC / "frontend"
sys.path.append(str(CC))

import power_units as pu

CARDS = (
    "nimbus-dispatch-card-v4.js",
    "nimbus-forecast-card.js",
    "nimbus-topology-card.js",
)


# --- the Python converter -------------------------------------------------------


@pytest.mark.parametrize(
    ("unit", "scale"),
    [
        ("W", 1e-3),
        ("w", 1e-3),
        (" W ", 1e-3),
        ("kW", 1.0),
        ("KW", 1.0),
        ("kw", 1.0),
        ("MW", 1e3),
        ("mw", 1e3),
        ("mW", 1e-6),
        ("GW", 1e6),
        ("TW", 1e9),
        ("BTU/h", 0.00029307107),
    ],
)
def _tables(src: str) -> tuple[dict, dict]:
    t = re.search(r"const NIMBUS_POWER_TO_KW = (\{[^}]*\});", src)
    e = re.search(r"const NIMBUS_POWER_EXACT = (\{[^}]*\});", src)
    assert t and e
    return json.loads(t.group(1)), json.loads(e.group(1))


def _js_scale_fn(card: str) -> str:
    src = (FE / card).read_text(encoding="utf-8")
    if card == "nimbus-topology-card.js":
        m = re.search(
            r"function topologyPowerScaleToKw\(unit\) \{.*?\n\}\n", src, re.DOTALL
        )
        return m.group(0) + "const f = topologyPowerScaleToKw;"
    m = re.search(r"  static powerScaleToKw\(unit\) \{.*?\n  \}\n", src, re.DOTALL)
    return "function f(unit) {" + m.group(0).split("{", 1)[1].rsplit("}", 1)[0] + "}"


def test_the_solver_and_forecaster_use_it():
    # test_the_solver_and_forecaster_use_it: No hand-rolled W check is left anywhere in the integration.
    pattern = re.compile(r"""==\s*["']W["']|lower\(\)\s*==\s*["']w["']""")
    offenders = [
        f"{p.relative_to(CC)}:{i}"
        for p in CC.rglob("*.py")
        if p.name != "power_units.py"  # its docstring quotes the old check
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line) and not line.lstrip().startswith("#")
    ]
    assert offenders == []
    assert "PowerConverter" not in (CC / "coordinator.py").read_text(encoding="utf-8")
    assert "power_scale_to_kw(unit)" in (CC / "solver_shared.py").read_text(
        encoding="utf-8"
    )

    # test_the_live_whole_house_load_is_converted
    src = (CC / "solver_inputs" / "load.py").read_text(encoding="utf-8")
    assert "sw._kw_scale_factor(whole_house_cross_check_sensor)" in src

    # test_each_card_matches_power_units
    for card in CARDS:
        table, exact = _tables((FE / card).read_text(encoding="utf-8"))
        assert table == pytest.approx(pu.POWER_TO_KW)
        assert exact == pytest.approx(pu._EXACT)

    # test_the_dispatch_card_converts_every_power_entity_and_its_history
    src = (FE / "nimbus-dispatch-card-v4.js").read_text(encoding="utf-8")
    for read in (
        "this._numAsKw(this._battEntity, 0)",
        "this._numAsKw(this._gridEntity, 0)",
        "this._numAsKw(this._evEntity, 0)",
        "this._numAsKw(this._gridEntity, NaN)",
        "this._numAsKw(this._battEntity, NaN)",
        "this._battSign() * this._kwScaleOf(this._battEntity)",
    ):
        assert read in src, read
    for raw in (
        "this._num(this._battEntity",
        "this._num(this._gridEntity",
        "this._num(this._evEntity",
    ):
        assert raw not in src, raw

    # test_forecast_card_history_is_labelled_in_the_unit_it_is_drawn_in: A tester, 11 Oct 2026: a W source behind a kW forecast was drawn at
    src = (FE / "nimbus-forecast-card.js").read_text(encoding="utf-8")
    body = src[src.index("_history(s, name") :]
    body = body[: body.index("\n  }\n")]
    assert 'series.transform = "return x * " + k' in body
    assert 'series.unit = fu || "kW"' in body
    assert body.index("series.transform") < body.index("series.unit")

    # test_the_solver_power_series_are_drawn_as_steps: 11 Oct 2026: a plan row is the START of its period. Drawn as a line,
    src = (FE / "nimbus-forecast-card.js").read_text(encoding="utf-8")
    block = src[src.index("if (f.solver) {") :][:2500]
    assert 'const step = { curve: "stepline" };' in block
    for name in ("Battery", "Grid import", "Grid export"):
        at = block.index(f'"Solver {name} (proposed)"')
        assert "...step" in block[at - 120 : at], name

    # test_the_soc_axis_hides_its_negative_half: SoC is never below 0; its axis runs -100..100 only to line 0% up with
    src = (FE / "nimbus-forecast-card.js").read_text(encoding="utf-8")
    at = src.index('id: "soc", show: true')
    assert "v < 0 ? ''" in src[at : at + 400]

    # test_2257_the_allowed_charge_keeps_import_under_the_site_limit: 4 Nov 2026,
    # a 46 kW supply tripped (a 30 kW grid charge, a 10.7 kW EV, hot water and
    # pool, a toaster). The battery may charge what it charges now plus the
    # headroom the meter shows; nothing is guessed when a reading is missing.
    import site_limit as sl

    # Charging 30 kW, meter importing 48 kW, limit 44: drop to 26 kW.
    got = sl.allowed_charge_kw(44, 48, -30, battery_positive_is_charge=False)
    assert got == 26
    # The same site with the meter's sign the other way.
    got = sl.allowed_charge_kw(
        44, -48, -30, battery_positive_is_charge=False, grid_positive_is_import=False
    )
    assert got == 26
    # Over the limit while charging 5 kW: never below 0. Idle: the headroom.
    assert sl.allowed_charge_kw(44, 50, 5, battery_positive_is_charge=True) == 0
    assert sl.allowed_charge_kw(44, 2, 0, battery_positive_is_charge=True) == 42
    # Mark, #2258: discharging 10 kW while importing 20, then switched to
    # charge: the import rises by the charge plus the 10 kW that stops, so
    # 20 + X + 10 <= 44 allows 14 kW, not 24.
    assert sl.allowed_charge_kw(44, 20, -10, battery_positive_is_charge=True) == 14
    assert sl.allowed_charge_kw(44, 20, 10, battery_positive_is_charge=False) == 14
    # Off (0) or a reading missing: unknown, never 0.
    assert sl.allowed_charge_kw(0, 10, -5, battery_positive_is_charge=False) is None
    assert sl.allowed_charge_kw(44, None, -5, battery_positive_is_charge=False) is None
    assert sl.allowed_charge_kw(44, 10, None, battery_positive_is_charge=False) is None
    # Forgejo #26 (Mark): a limit of 0 is a feature switched off, not a fault:
    # the sensor says "off" (no number, so no cap) and stays available;
    # "no reading" (unavailable) is kept for a meter missing while it is on.
    assert sl.limit_state(0, None) == "off"
    assert sl.limit_state(-1, None) == "off"
    assert sl.limit_state(44, 26) == "on"
    assert sl.limit_state(44, None) == "no reading"
    assert sl.limit_state(None, None) == "no reading"

    # Forgejo #27 (Mark): Min SoC 0 % is a valid choice; its clamp is said at
    # WARNING once per setting, then at DEBUG, not on every solve.
    import logging as _logging

    import solver_writer as _sw

    _sw._MIN_SOC_CLAMP_WARNED.clear()
    seen: list[int] = []

    class _Catch(_logging.Handler):
        def emit(self, record: _logging.LogRecord) -> None:
            if "resolves to" in record.getMessage():
                seen.append(record.levelno)

    catcher = _Catch(level=_logging.DEBUG)
    _sw._LOGGER.addHandler(catcher)
    old_level = _sw._LOGGER.level
    _sw._LOGGER.setLevel(_logging.DEBUG)
    try:
        for _ in range(3):
            assert _sw.resolve_min_soc_kwh(0.0, 40.0, 40.0) > 0
        _sw.resolve_min_soc_kwh(0.0, 20.0, 20.0)  # a new setting: said again
        assert (
            _sw.resolve_min_soc_kwh(10.0, 40.0, 40.0) == 4.0
        )  # no clamp, nothing said
    finally:
        _sw._LOGGER.removeHandler(catcher)
        _sw._LOGGER.setLevel(old_level)
    assert seen == [_logging.WARNING, _logging.DEBUG, _logging.DEBUG, _logging.WARNING]
