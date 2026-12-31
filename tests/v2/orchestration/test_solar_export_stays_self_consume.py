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

import pytest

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
    # Mark Purcell, 6 Dec 2026: "Don't make it an edge case, make it a core
    # default." The planned grid flow is compared with what self-consumption,
    # then an idle battery, would give at the same solar and house load; only
    # a plan that wants more export or more import than those is forced.
    def mode(battery, *, load, solar=0.0, room=True, energy=True):
        """One period's mode: the battery's planned kW (+ discharge) against
        a house and a sun, with a battery that has room / energy or not."""
        return solver_shared.dispatch_mode(
            battery_kw=battery,
            grid_net_kw=load - solar - battery,
            charge_cap_kw=5.0 if room else 0.0,
            discharge_cap_kw=5.0 if energy else 0.0,
        )

    # 6 Dec 2026, 07:27: the plan's next minute, on a 0.36 kW solar forecast,
    # covers a 1.39 kW house from the battery. Self-consume, so with a real
    # 3 to 9 kW of sun the inverter charges instead of discharging.
    assert mode(1.03, load=1.39, solar=0.36) == "self_consume"
    # The battery carries the house overnight, or charges from the sun.
    assert mode(2.0, load=2.0) == "self_consume"
    assert mode(-4.0, load=1.0, solar=5.0) == "self_consume"
    # A full battery exporting surplus solar, and an empty one importing for
    # the house, are what self-consumption gives on its own: it wins the tie
    # with hold.
    assert mode(0.0, load=1.0, solar=6.0, room=False) == "self_consume"
    assert mode(0.0, load=2.0, energy=False) == "self_consume"
    # At its power limit, the rest crosses the meter: still self-consumption.
    assert mode(-5.0, load=1.0, solar=9.0) == "self_consume"
    assert mode(5.0, load=8.0) == "self_consume"
    # Small differences fall to self_consume: a sliver from the battery in a
    # solar export, a sliver of grid in a solar charge (26 Nov 2026).
    assert mode(0.4, load=1.0, solar=8.6, room=False) == "self_consume"
    assert mode(-5.0, load=1.0, solar=5.5) == "self_consume"
    assert mode(0.0, load=2.0, solar=2.0) == "self_consume"

    # hold: an idle battery, so solar less the house goes to or from the grid.
    assert mode(0.0, load=1.0, solar=6.0) == "hold"  # headroom kept for later
    assert mode(0.0, load=2.0) == "hold"  # the battery kept for later (#1654)

    # Between idle and self-consumption is self-consumption too (Mark
    # Purcell's review, 6 Dec 2026: "force only an export in peak or a charge
    # off peak"): a set, slower charge from spare solar, and the battery
    # covering only a part of the house, are neither.
    assert mode(-2.0, load=1.0, solar=6.0) == "self_consume"
    assert mode(1.0, load=3.0) == "self_consume"

    # export: the battery discharges beyond what self-consumption would.
    assert mode(4.5, load=1.0) == "export"  # a P2P block, a price spike
    assert mode(4.0, load=1.0, solar=2.0) == "export"
    assert mode(2.0, load=1.0, solar=4.0) == "export"  # with solar to charge from
    # import: it charges beyond what self-consumption would.
    assert mode(-5.0, load=1.0) == "import"  # charging from the grid
    assert mode(-5.0, load=1.0, solar=2.0) == "import"
    assert mode(-2.0, load=3.0) == "import"  # while the house needs it

    # So export always discharges and import always charges.
    # The match never grows past 1.5 kW (the same review): 3 kW of grid in a
    # 33 kW charge is a grid charge, not a sliver; 0.4 kW in it still is one,
    # and so is the tester's own case, about 1 kW of a 17 kW charge (#2631).
    def big(battery, grid):
        return solver_shared.dispatch_mode(
            battery_kw=battery,
            grid_net_kw=grid,
            charge_cap_kw=40.0,
            discharge_cap_kw=40.0,
        )

    assert big(-33.0, 3.0) == "import"
    assert big(-30.4, 0.4) == "self_consume"
    assert big(-17.0, 1.0) == "self_consume"
    assert big(36.0, -33.0) == "export"  # 3 kW house, 33 kW sold
    assert big(-36.5, 38.0) == "import"  # a 38 kW grid charge

    # What the battery can do by itself: its power, its room, its energy.
    caps = {
        "min_soc_kwh": 1.0,
        "max_soc_kwh": 10.0,
        "max_charge_kw": 5.0,
        "max_discharge_kw": 5.0,
        "charge_efficiency": 0.95,
        "discharge_efficiency": 0.95,
    }
    assert solver_shared.battery_caps_kw(soc_start_kwh=10.0, hours=0.5, **caps) == (
        0.0,
        5.0,
    )
    assert solver_shared.battery_caps_kw(soc_start_kwh=1.0, hours=0.5, **caps) == (
        5.0,
        0.0,
    )
    charge, discharge = solver_shared.battery_caps_kw(
        soc_start_kwh=9.5, hours=1.0, **caps
    )
    assert charge == pytest.approx(0.5 / 0.95) and discharge == 5.0

    # test_every_plan_row_says_why
    # Mark Purcell's audit (Forgejo nimbus-issues #22, rule 12, step 9): a
    # reason code on every row, made by the integration (it was built only in
    # the dispatch card's JavaScript, for period 0), so automations and
    # diagnostics can read why the plan does what it does.
    def row(mode_, battery, imp=0.0, exp=0.0, *, ip=0.2, ep=0.0, curtail=0.0):
        return {
            "dispatch_mode": mode_,
            "battery_kw": battery,
            "grid_import_kw": imp,
            "grid_export_kw": exp,
            "import_price": ip,
            "export_price": ep,
            "bonus_price": 0.0,
            "flow_pv_to_curtailment_kw": curtail,
            "solar_kw": 5.0,
            "load_kw": 1.0,
        }

    sc, ex, im, hd = (
        solver_shared.DISPATCH_MODE_SELF_CONSUME,
        solver_shared.DISPATCH_MODE_EXPORT,
        solver_shared.DISPATCH_MODE_IMPORT,
        solver_shared.DISPATCH_MODE_HOLD,
    )
    rows = [
        row(ex, 14.0, exp=14.0, ep=0.30),  # in a P2P block
        row(ex, 8.0, exp=8.0, ep=0.30),  # selling now beats later
        row(im, -5.0, imp=5.0, ip=0.10),  # a later sale (0.40) pays for it
        row(im, -5.0, imp=5.0, ip=0.50),  # no later sale pays: a later need
        row(sc, -3.0),  # spare solar into the battery
        row(sc, 0.0, exp=4.0, ep=0.40),  # spare solar sold
        row(sc, 2.0),  # the battery covers the house
        row(hd, 0.0, imp=1.0),  # kept for later
        row(sc, 0.0, imp=1.0),  # the grid covers the house
        row(sc, 0.0, exp=3.0, curtail=2.0),  # solar held back
    ]
    reasons = solver_publish.plan_row_reasons(rows, [14.0] + [float("nan")] * 9)
    assert reasons == [
        "p2p_block",
        "sell_now",
        "charge_to_sell_later",
        "charge_for_later_need",
        "solar_charge",
        "solar_export",
        "battery_covers_house",
        "hold",
        "grid_covers_house",
        "curtailing",
    ]
    assert [r["reason"] for r in rows] == reasons  # written onto each row
    assert set(reasons) <= set(solver_publish.ROW_REASONS)
    # Period 0 also in words, from the same code.
    assert solver_publish.reason_text(rows, 0).startswith("P2P block")
    assert solver_publish.reason_text(rows, 3).startswith("Charging from the grid")
    # A grid charge the Site Import Limit holds says so: 5 kW bought beside
    # 27 kW of solar is a site drawing 32 kW.
    held = [{**rows[3], "solar_kw": 27.0}]
    solver_publish.plan_row_reasons(held, None, 32.0)
    assert "Held to 5.0 kW: the Site Import Limit (32 kW)" in (
        solver_publish.reason_text(held, 0)
    )
    free = [{**rows[3], "solar_kw": 20.0}]
    solver_publish.plan_row_reasons(free, None, 32.0)
    assert "Held" not in solver_publish.reason_text(free, 0)
    # No block configured: the first row is an ordinary sale.
    assert solver_publish.plan_row_reasons([dict(rows[0])], None) == ["sell_now"]
