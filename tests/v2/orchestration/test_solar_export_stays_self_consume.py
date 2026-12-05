"""An export that is almost all solar is a solar export (self-consume).

A tester, 26 Nov 2026, 15:15: battery full, the plan selling spare solar with
a small battery discharge. Any discharge above the deadband made the dispatch
force Discharge, and in "Grid export" (sell power) mode it sent the whole
planned export as the target, so when the sun came in under forecast the
battery made up the gap. `dispatch_solar_export` is now true while the home
battery's discharge is at most 10 % of the planned export: a dispatcher should
self-consume, which exports the spare solar that is really there. A real
battery sale (a P2P block) is not a solar export.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from custom_components.nimbus_load import solver_publish, solver_shared


def _flag(home_kw: float, grid_export_kw: float) -> bool:
    return solver_publish._dispatch_solar_export(home_kw, grid_export_kw)


def test_a_small_discharge_while_selling_solar_is_a_solar_export():
    assert _flag(0.4, 8.0) is True  # 5 %
    assert _flag(0.9, 9.5) is True  # under 10 %


def test_a_real_battery_sale_is_not():
    assert _flag(14.6, 14.0) is False  # a P2P block
    assert _flag(2.0, 8.0) is False  # 25 %


def test_no_export_or_no_discharge_is_not():
    assert _flag(0.4, 0.3) is False  # covering the house, not selling
    assert _flag(0.0, 8.0) is False  # idle battery: not a discharge
    assert _flag(-3.0, 8.0) is False  # charging

    # test_self_consume_is_the_default_site_mode
    # Mark Purcell, 6 Dec 2026: "Self consumption if you are not exporting in
    # peak and charging in off peak." Not an exception to a forced mode: the
    # default. Named by what the site does at the meter: export, import,
    # hold, self_consume.
    def mode(home_kw, *, load, solar=0.0, imp=0.0, exp=0.0):
        """One period's mode, from a balanced set of flows (kW), with the
        published flags it must agree with."""
        charge, discharge = max(0.0, -home_kw), max(0.0, home_kw)
        assert abs(solar + discharge + imp - load - charge - exp) < 1e-9
        flows = solver_publish._flow_decomposition(
            solar, load, charge, discharge, grid_export_kw_i=exp
        )
        got = solver_shared.dispatch_mode(
            home_kw=home_kw,
            grid_import_kw=imp,
            grid_export_kw=exp,
            grid_to_battery_kw=flows["grid_to_battery"],
            battery_to_grid_kw=flows["battery_to_grid"],
        )
        hold, solar_charge = solver_publish.dispatch_flags(
            home_kw=home_kw,
            grid_import_kw=imp,
            grid_export_kw=exp,
            grid_to_battery_kw=flows["grid_to_battery"],
        )
        assert (got == "hold") is hold
        if solar_charge or solver_publish._dispatch_solar_export(home_kw, exp):
            assert got == "self_consume"
        return got

    # 6 Dec 2026, 07:27: the plan's next minute, on a 0.36 kW solar forecast,
    # covers a 1.39 kW house from the battery. Self-consume, so with a real
    # 3 to 9 kW of sun the inverter charges instead of discharging.
    assert mode(1.03, load=1.39, solar=0.36) == "self_consume"
    # Overnight: the battery carries the house, or part of it; nothing sold.
    assert mode(2.0, load=2.0) == "self_consume"
    assert mode(1.0, load=3.0, imp=2.0) == "self_consume"
    # A charge from the sun, with or without solar also exported.
    assert mode(-4.0, load=1.0, solar=5.0) == "self_consume"
    assert mode(-2.0, load=1.0, solar=5.0, exp=2.0) == "self_consume"
    # Spare solar sold with a sliver from the battery is still solar's sale,
    # and a sliver of grid in a solar charge is not a grid charge.
    assert mode(0.4, load=1.0, solar=8.6, exp=8.0) == "self_consume"
    assert mode(-10.0, load=1.0, solar=10.5, imp=0.5) == "self_consume"
    # Idle with nothing flowing.
    assert mode(0.0, load=2.0, solar=2.0) == "self_consume"
    # Exporting in the peak: the battery sells (a P2P block, a price spike).
    assert mode(12.5, load=1.0, exp=11.5) == "export"
    assert mode(6.0, load=1.0, solar=2.0, exp=7.0) == "export"
    # Charging off-peak: the battery charges from the grid.
    assert mode(-5.0, load=1.0, imp=6.0) == "import"
    assert mode(-5.0, load=1.0, solar=2.0, imp=4.0) == "import"
    # Kept idle while the grid carries the house (#1654): hold.
    assert mode(0.0, load=2.0, imp=2.0) == "hold"
