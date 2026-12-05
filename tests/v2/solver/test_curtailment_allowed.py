"""A site that cannot curtail never plans to (SolarConfig.curtailment_allowed).

Until this, every plan could leave solar unused for free. On a site with no
curtailment control that solar is exported anyway, so the plan's "curtailed"
kW was a fiction: a period-0 pin that discharged the battery while the sun was
above the house cost the plan nothing, was kept, and the surplus went to the
grid at a negative price. With `curtailment_allowed=False` every unused kW is
priced just above exporting it (`network.solar_held_back_rates`), so the plan
sends surplus where it will really go, the export shows as export (which the
keep rule's export-floor guard can see), and only a real limit holds solar
back.
"""

from __future__ import annotations

import dataclasses

import numpy as np
from solver import network
from solver.elements import (
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver.network import build_plan

TOL = 1e-6


def _battery(**over):
    return BatteryConfig(
        **{
            "name": "home",
            "capacity_kwh": 10.0,
            "initial_soc_kwh": 9.0,
            "min_soc_kwh": 1.0,
            "max_soc_kwh": 9.0,
            "max_charge_kw": 5.0,
            "max_discharge_kw": 5.0,
            "charge_efficiency": 0.95,
            "discharge_efficiency": 0.95,
            "charge_cost": 0.005,
            "discharge_cost": 0.005,
            "salvage_value": 0.0,
            **over,
        }
    )


def _plan(*, allowed, export_limit=20.0, battery=None, hours=None, export_price=-0.05):
    n = 4
    return build_plan(
        periods=PeriodGrid(np.ones(n) if hours is None else hours),
        grid=GridConfig(
            import_price=np.full(n, 0.30),
            export_price=np.full(n, export_price),
            import_limit_kw=20.0,
            export_limit_kw=export_limit,
        ),
        batteries=[battery or _battery()],
        solar=SolarConfig(forecast_kw=np.full(n, 6.0), curtailment_allowed=allowed),
        loads=[LoadConfig(name="house", forecast_kw=np.full(n, 1.0))],
    )


def test_a_site_that_cannot_curtail_never_plans_to(subtests):
    with subtests.test("the default is the behaviour before the setting"):
        assert SolarConfig(forecast_kw=np.zeros(1)).curtailment_allowed is True
        free = _plan(allowed=True)
        assert free.status == "optimal"
        # Full battery, export pays -5 c: the plan leaves the 5 kW unused.
        assert np.allclose(free.solar_curtailed_kw, 5.0, atol=TOL)
        assert np.allclose(free.grid_export_kw, 0.0, atol=TOL)
        assert free.solar_held_back_kw.size == 0
        assert free.solar_held_back_penalty_cost == 0.0

    with subtests.test("no control: the surplus is exported, as it really is"):
        plan = _plan(allowed=False)
        assert plan.status == "optimal"
        assert np.allclose(plan.solar_curtailed_kw, 0.0, atol=TOL)
        assert np.allclose(plan.grid_export_kw, 5.0, atol=TOL)
        assert np.allclose(plan.solar_held_back_kw, 0.0, atol=TOL)
        assert plan.solar_held_back_penalty_cost == 0.0

    with subtests.test("holding back always costs a little more than exporting"):
        prices = np.array([-1.0, -0.05, 0.0, 0.0005, 0.08])
        rates = network.solar_held_back_rates(prices)
        assert np.all(rates > np.maximum(-prices, 0.0))
        assert np.allclose(
            rates, np.maximum(-prices, 0.0) + network.SOLAR_HELD_BACK_MARGIN
        )
        assert network.SOLAR_HELD_BACK_MARGIN > network.EXPORT_FLOOR_RESIDUAL_VALUE

    with subtests.test("no control: only a real export limit holds solar back"):
        plan = _plan(allowed=False, export_limit=2.0)
        assert plan.status == "optimal"
        assert np.allclose(plan.grid_export_kw, 2.0, atol=TOL)
        assert np.allclose(plan.solar_held_back_kw, 3.0, atol=TOL)
        assert np.allclose(plan.solar_curtailed_kw, 3.0, atol=TOL)
        # The battery is not cycled to burn the surplus in its losses.
        assert np.allclose(plan.battery_charge_kw, 0.0, atol=TOL)
        assert np.allclose(plan.battery_discharge_kw, 0.0, atol=TOL)
        # 3 kW for 4 hours at (5 c + the margin), apart from the energy's cost.
        assert (
            abs(
                plan.solar_held_back_penalty_cost
                - 12.0 * (0.05 + network.SOLAR_HELD_BACK_MARGIN)
            )
            < 1e-6
        )

    with subtests.test("no control: a kept discharge shows the export it causes"):
        # A one-minute period 0 with the battery nearly empty and the sun 5 kW
        # above the house, the previous plan's 1 kW discharge pinned. The plan
        # used to park the 6 kW as "curtailed", with no export for the keep
        # rule's export-floor guard to see. Now it is the export it really is.
        hours = np.array([1.0 / 60.0, 1.0, 1.0, 1.0])
        pinned = dataclasses.replace(
            _battery(initial_soc_kwh=2.0), period0_pin_net_kw=1.0
        )
        fiction = _plan(allowed=True, battery=pinned, hours=hours)
        assert abs(fiction.solar_curtailed_kw[0] - 6.0) < TOL
        assert abs(fiction.grid_export_kw[0]) < TOL
        real = _plan(allowed=False, battery=pinned, hours=hours)
        assert real.status == "optimal"
        assert abs(real.solar_curtailed_kw[0]) < TOL
        assert abs(real.grid_export_kw[0] - 6.0) < TOL
