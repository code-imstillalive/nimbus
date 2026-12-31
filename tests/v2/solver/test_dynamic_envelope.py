"""The grid import and export limits may be a per-period dynamic operating
envelope as well as a scalar (#489, #493) (#1837).
"""

from __future__ import annotations

import unittest

import numpy as np
from solver.elements import (
    AdequacyLoadConfig,
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver.network import build_plan


def _battery() -> BatteryConfig:
    return BatteryConfig(
        name="b",
        capacity_kwh=10.0,
        initial_soc_kwh=10.0,
        min_soc_kwh=10.0,
        max_soc_kwh=10.0,
        max_charge_kw=5.0,
        max_discharge_kw=5.0,
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        charge_cost=0.01,
        discharge_cost=0.01,
        salvage_value=0.0,
    )


def _grid_charge(limit=0.0, solar=21.0, house=2.0, target=80.0, flex_kw=0.0):
    """One cheap hour, then a dear one the battery is sold into: how much it
    charges and imports in the cheap hour, and what a flexible load got."""
    plan = build_plan(
        periods=PeriodGrid(hours=np.full(2, 1.0), start=None),
        grid=GridConfig(
            import_price=np.array([0.02, 0.60]),
            export_price=np.array([0.01, 0.50]),
            import_limit_kw=30.0,
            export_limit_kw=100.0,
            site_import_limit_kw=limit,
        ),
        batteries=[
            BatteryConfig(
                name="home",
                capacity_kwh=target,
                initial_soc_kwh=0.0,
                min_soc_kwh=0.0,
                max_soc_kwh=target,
                max_charge_kw=36.0,
                max_discharge_kw=80.0,
                charge_efficiency=0.98,
                discharge_efficiency=0.98,
                charge_cost=0.01,
                discharge_cost=0.01,
                salvage_value=0.0,
            )
        ],
        solar=SolarConfig(forecast_kw=np.array([solar, 0.0])),
        loads=[LoadConfig(name="house", forecast_kw=np.full(2, house))],
        adequacy_loads=[
            AdequacyLoadConfig(
                name="car",
                max_power_kw=flex_kw,
                target_kwh=flex_kw,
                deadline_period=0,
                shortfall_price=10.0,
            )
        ]
        if flex_kw
        else [],
    )
    assert plan.status == "optimal"
    return round(float(plan.battery_charge_kw[0]), 3), round(
        float(plan.grid_import_kw[0]), 3
    )


def _the_plan_keeps_a_grid_charge_to_the_site_import_limit():
    # Off: as before, solar and grid together fill the battery's own power.
    assert _grid_charge(limit=0.0)[0] == 36.0
    # On: the limit less the house, with the 21 kW of solar left out, the
    # figure the live control allows.
    charge, imported = _grid_charge(limit=32.0)
    assert (charge, imported) == (30.0, 11.0)
    # A flexible load drawing beside the battery counts as house.
    assert _grid_charge(limit=32.0, flex_kw=7.0)[0] == 23.0
    # Spare solar is never held back: 40 kW of sun against a 20 kW limit.
    assert _grid_charge(limit=20.0, solar=40.0, house=5.0)[0] == 35.0
    # A house over the limit leaves the battery nothing, and still a plan.
    assert _grid_charge(limit=5.0, solar=0.0, house=8.0)[0] == 0.0
    # Nor does the limit stop a load the grid can feed while the battery waits.
    assert _grid_charge(limit=8.0, solar=0.0, house=2.0, flex_kw=12.0) == (0.0, 14.0)


class TestDynamicExportEnvelopeInTheRealLP(unittest.TestCase):
    def test_a_tighter_import_envelope_forces_the_same_excess_slack_390_already_has(
        self,
    ):
        # A per-period import envelope that dips below what the load
        # genuinely needs must still resolve via #390's own existing
        # grid_import_excess slack (optimal, not infeasible) -- proving
        # the array path reuses that same real safety valve, not a new
        # one.
        _the_plan_keeps_a_grid_charge_to_the_site_import_limit()
        n = 3
        periods = PeriodGrid(hours=np.full(n, 1.0), start=None)
        import_limit = np.array([50.0, 2.0, 50.0])  # period 1 far below load
        grid = GridConfig(
            import_price=np.full(n, 0.30),
            export_price=np.full(n, 0.05),
            import_limit_kw=import_limit,
            export_limit_kw=50.0,
        )
        solar = SolarConfig(forecast_kw=np.zeros(n))
        unavailable_battery = BatteryConfig(
            name="offline",
            capacity_kwh=10.0,
            initial_soc_kwh=5.0,
            min_soc_kwh=0.0,
            max_soc_kwh=10.0,
            max_charge_kw=5.0,
            max_discharge_kw=5.0,
            charge_efficiency=0.95,
            discharge_efficiency=0.95,
            charge_cost=0.01,
            discharge_cost=0.01,
            salvage_value=0.0,
            available=False,
        )
        loads = [LoadConfig(name="house", forecast_kw=np.full(n, 10.0))]
        plan = build_plan(
            periods=periods,
            grid=grid,
            batteries=[unavailable_battery],
            solar=solar,
            loads=loads,
        )
        self.assertEqual(plan.status, "optimal")
        self.assertGreater(plan.import_cap_breach_kwh, 0.0)
        # Period 1 alone carries the whole breach (its own 2kW cap vs
        # 10kW load = 8kW of forced excess); periods 0/2 have no breach.
        self.assertAlmostEqual(float(plan.grid_import_excess_kw[1]), 8.0, places=6)
        self.assertEqual(float(plan.grid_import_excess_kw[0]), 0.0)
        self.assertEqual(float(plan.grid_import_excess_kw[2]), 0.0)


if __name__ == "__main__":
    unittest.main()
