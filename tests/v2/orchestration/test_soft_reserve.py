"""A soft battery reserve: kept unless a spike pays for it (#1654, #1658)
(#1837).
"""

from __future__ import annotations

import dataclasses
import unittest
from datetime import UTC, datetime, timedelta

import numpy as np
from solver.elements import (
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver.network import build_plan
from solver_inputs import battery_soc

N = 6
HOURS = np.full(N, 5 / 60)


def _battery(initial_soc: float, reserve: float = 0.0, release: float = 0.0):
    return BatteryConfig(
        name="home",
        capacity_kwh=100.0,
        initial_soc_kwh=initial_soc,
        min_soc_kwh=2.0,
        max_soc_kwh=100.0,
        max_charge_kw=36.0,
        max_discharge_kw=36.0,
        charge_efficiency=0.97,
        discharge_efficiency=0.97,
        charge_cost=0.0,
        discharge_cost=0.01,
        salvage_value=0.05,  # a low value on energy left at the end
        reserve_kwh=reserve,
        reserve_release_price=release,
    )


def _plan(battery, export_price, import_price=0.39):
    return build_plan(
        periods=PeriodGrid(hours=HOURS, start=datetime(2026, 10, 9, 4, 25, tzinfo=UTC)),
        grid=GridConfig(
            import_price=np.full(N, import_price),
            export_price=np.asarray(export_price, dtype=float),
            import_limit_kw=60.0,
            export_limit_kw=40.0,
        ),
        batteries=[battery],
        solar=SolarConfig(forecast_kw=np.zeros(N)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(N, 1.0))],
    )


def _sold_kwh(plan) -> float:
    return float(np.sum(plan.batteries[0].discharge_kw * HOURS))


# ---- the daily window (#1654: "hold 15% through the pre-dawn hours, then
# sell it before the morning price drop") ---------------------------------

W_N = 12  # one hour of 5-minute periods
W_HOURS = np.full(W_N, 5 / 60)


def _window_plan(battery, export_price, import_price, load_kw=1.0):
    return build_plan(
        periods=PeriodGrid(
            hours=W_HOURS, start=datetime(2026, 10, 11, 5, 0, tzinfo=UTC)
        ),
        grid=GridConfig(
            import_price=np.full(W_N, import_price),
            export_price=np.asarray(export_price, dtype=float),
            import_limit_kw=60.0,
            export_limit_kw=40.0,
        ),
        batteries=[battery],
        solar=SolarConfig(forecast_kw=np.zeros(W_N)),
        loads=[LoadConfig(name="house", forecast_kw=np.full(W_N, load_kw))],
    )


def _windowed(initial_soc, reserve, release, window):
    return dataclasses.replace(
        _battery(initial_soc, reserve=reserve, release=release),
        reserve_period_indices=window,
    )


class TestReserveWindow(unittest.TestCase):
    """The first six periods are the window; the last six are after it."""

    WINDOW = range(6)

    def test_a_margin_too_small_sells_before_the_drop(self):
        # test_a_margin_too_small_sells_before_the_drop
        # 5c is less than the 13.9c -> 6.9c drop, so selling early still wins:
        # the margin must cover the gap to the after-window price.
        prices = np.full(W_N, 0.139)
        prices[6:] = 0.069
        plan = _window_plan(_windowed(20.0, 15.0, 0.05, self.WINDOW), prices, 0.228)
        sold = float(np.sum(plan.grid_export_kw[:6] * W_HOURS[:6]))
        self.assertGreater(sold, 5.0)

        # test_the_hourly_cost_never_cuts_a_committed_block (Mark Purcell, 27
        # Dec 2026): a block that needs energy from the reserve is delivered in
        # full whatever an hour under the reserve costs.
        n = 24
        hourly = dataclasses.replace(
            _battery(40.0, reserve=20.0), reserve_hourly_cost=0.05
        )
        block = np.full(n, np.nan)  # no block: free, not pinned at 0
        block[2:5] = 10.0  # 30 kWh of the 40, with a 1 kW house
        sold = build_plan(
            periods=PeriodGrid(np.ones(n), start=datetime(2026, 10, 11, tzinfo=UTC)),
            grid=GridConfig(
                import_price=np.where(np.arange(n) < 8, 0.40, 0.15),
                export_price=np.full(n, 0.10),
                import_limit_kw=30.0,
                export_limit_kw=30.0,
                fixed_export_kw=block,
            ),
            batteries=[hourly],
            solar=SolarConfig(forecast_kw=np.zeros(n)),
            loads=[LoadConfig(name="house", forecast_kw=np.ones(n))],
        )
        np.testing.assert_allclose(sold.grid_export_kw[2:5], 10.0, atol=1e-4)
        level = sold.battery_soc_kwh
        self.assertLess(level[4], 10.0)  # it did dip into the reserve
        self.assertGreaterEqual(level[8:18].min(), 20.0 - 1e-6)  # back when cheap

        # test_an_empty_window_is_no_reserve
        a = _window_plan(_battery(20.0), np.full(W_N, 0.139), 0.228)
        b = _window_plan(
            _windowed(20.0, 15.0, 0.20, frozenset()), np.full(W_N, 0.139), 0.228
        )
        np.testing.assert_allclose(a.batteries[0].soc_kwh, b.batteries[0].soc_kwh)

        # test_a_reserve_being_drawn_is_listed_at_its_release_price (#2684)
        # Starting AT the reserve, selling before the drop draws it from the
        # first period: listed for that battery at the 5c it pays. A reserve
        # that is only held (release price out of reach) is not a binding
        # constraint of period 0 and is not listed.
        def reserve_rows(release):
            plan = _window_plan(
                _windowed(15.0, 15.0, release, self.WINDOW), prices, 0.228
            )
            return [
                r for r in plan.binding_constraints_now if r["resource"] == "reserve"
            ]

        self.assertEqual(
            reserve_rows(0.05),
            [
                {
                    "constraint": "Reserve drawn (release price)",
                    "resource": "reserve",
                    "participant": "home",
                    "shadow_price": 0.05,
                }
            ],
        )
        self.assertEqual(reserve_rows(5.0), [])


class TestReserveWindowAhead(unittest.TestCase):
    """A window that opens LATER in the plan (household, 20 Oct 2026): the
    first six periods are before it, the next six are the window. Entry used
    to be free, so the plan started `held` at 0 and the reserve did nothing
    in any window not already running when it was solved."""

    WINDOW = frozenset(range(6, 12))

    def _plan(self, initial, release, export_price, import_price=0.228):
        return _window_plan(
            _windowed(initial, 15.0, release, self.WINDOW),
            export_price,
            import_price,
        )

    def test_a_price_above_the_release_price_still_sells_it(self):
        # Four 5-minute periods at 36 kW sell 12 kWh: past the 5 kWh above
        # the reserve and into it. Grid energy at 60c, so the plan cannot
        # simply buy ahead (at 22.8c it does, and keeps the reserve whole).
        prices = np.full(W_N, 0.15)
        prices[7:11] = 0.88
        plan = self._plan(20.0, 0.30, prices, import_price=0.60)
        self.assertLess(float(min(plan.batteries[0].soc_kwh[6:])), 15.0 - 1.0)

        # ---- #2651: the overnight need, the same idea on a curve ----------
        # test_the_need_curve_is_the_house_load_left_until_solar_covers_it
        target = _need_targets(30.0)
        night_kwh = (0.5 * 0.5 + 26 * 1.0 * 0.5 + 0.5 * 0.5) / 0.97
        self.assertEqual(target[:O_ENTRY], (0.0,) * O_ENTRY)
        self.assertAlmostEqual(target[O_ENTRY], 2.0 + night_kwh + 1.2, places=6)
        self.assertTrue(
            all(a >= b for a, b in zip(target[O_ENTRY:O_COVER], target[O_ENTRY + 1 :]))
        )
        # The last period before solar covers the house: floor + contingency.
        self.assertAlmostEqual(target[O_COVER - 1], 2.0 + 1.2, places=6)
        self.assertEqual(target[O_COVER:], (0.0,) * (O_N - O_COVER))

        # test_without_it_the_plan_sells_the_night_and_buys_it_back
        night = slice(O_ENTRY + 1, O_COVER)
        off = _need_plan(_battery_o(30.0))
        self.assertGreater(float(np.sum(off.grid_import_kw[night] * 0.5)), 5.0)
        # A curve with no premium is off: the same plan.
        same = _need_plan(_battery_o(30.0, target, 0.0))
        np.testing.assert_allclose(
            same.batteries[0].soc_kwh, off.batteries[0].soc_kwh, atol=1e-6
        )

        # test_with_it_the_night_needs_no_import_and_ends_near_empty
        on = _need_plan(_battery_o(30.0, target, 0.40))
        soc = on.batteries[0].soc_kwh
        self.assertLess(float(np.sum(on.grid_import_kw[night] * 0.5)), 1e-6)
        self.assertTrue(all(soc[t] >= target[t] - 1e-6 for t in range(O_N)))
        self.assertAlmostEqual(float(soc[O_COVER - 1]), 2.0 + 1.2, places=4)
        # It still sells what is above the need at the evening price.
        self.assertGreater(float(np.sum(on.grid_export_kw[:8] * 0.5)), 5.0)

        # test_a_spike_above_the_premium_still_sells_below_the_need: from
        # 18 kWh there is little above the need to sell, a 1 kW grid
        # connection cannot buy much ahead, and an hour at $1.50 is worth
        # more than the premium and the buy-back together.
        spike = O_EXPORT.copy()
        spike[12:14] = 1.50
        low = _need_targets(18.0)
        self.assertEqual(low, target)  # solar still fills it to the need
        kept = _need_plan(_battery_o(18.0, low, 0.40), import_limit_kw=1.0)
        self.assertGreaterEqual(float(kept.batteries[0].soc_kwh[13]), low[13] - 1e-6)
        sold = _need_plan(_battery_o(18.0, low, 0.40), spike, import_limit_kw=1.0)
        self.assertLess(float(sold.batteries[0].soc_kwh[13]), low[13] - 1.0)

        # test_the_need_being_drawn_now_is_listed_at_its_premium (#2684): a
        # need curve already in force, a $1.50 hour right now and a 1 kW grid
        # connection. At a 40c premium the plan sells below the need at once,
        # and that is listed for the battery at the 40c it pays; at $5 it
        # holds, and a need that is only held is not listed.
        now = O_EXPORT.copy()
        now[0:2] = 1.50
        in_force = (17.0,) * 10 + (0.0,) * (O_N - 10)

        def need_rows(premium):
            plan = _need_plan(
                _battery_o(18.0, in_force, premium), now, import_limit_kw=1.0
            )
            return [
                r for r in plan.binding_constraints_now if r["resource"] == "reserve"
            ]

        self.assertEqual(
            need_rows(0.40),
            [
                {
                    "constraint": "Overnight need drawn (premium)",
                    "resource": "reserve",
                    "participant": "home",
                    "shadow_price": 0.4,
                }
            ],
        )
        self.assertEqual(need_rows(5.0), [])

        # test_a_battery_already_under_the_need_is_held_not_refilled: solved
        # inside the night at 5 kWh. The curve is the full need (no cap at what
        # the battery could reach: Mark Purcell, #2650), so it sits well above
        # the battery; the shortfall it starts with is a fact this solve cannot
        # change, so nothing is bought into it and nothing more is sold (#2667).
        late = slice(8, O_N)
        held = battery_soc.overnight_need_targets(
            load_kw=O_LOAD[late],
            solar_kw=O_SOLAR[late],
            period_hours=O_HOURS[late],
            initial_soc_kwh=5.0,
            contingency_kwh=1.2,
            **O_LIMITS,
        )
        full = battery_soc.overnight_need_targets(
            load_kw=O_LOAD[late],
            solar_kw=O_SOLAR[late],
            period_hours=O_HOURS[late],
            initial_soc_kwh=40.0,
            contingency_kwh=1.2,
            **O_LIMITS,
        )
        np.testing.assert_allclose(held, full)
        self.assertGreater(held[0], 5.0 + 1.0)
        short = build_plan(
            periods=PeriodGrid(hours=O_HOURS[late]),
            grid=GridConfig(
                import_price=O_IMPORT[late],
                export_price=O_EXPORT[late],
                import_limit_kw=30.0,
                export_limit_kw=15.0,
            ),
            batteries=[_battery_o(5.0, held, 0.40)],
            solar=SolarConfig(forecast_kw=O_SOLAR[late]),
            loads=[LoadConfig(name="house", forecast_kw=O_LOAD[late])],
        )
        dark = O_COVER - 1 - 8
        self.assertLess(float(np.sum(short.batteries[0].charge_kw[:dark])), 1e-6)
        self.assertLess(float(np.sum(short.grid_export_kw[:dark])), 1e-6)

        # test_a_daytime_solve_fills_to_the_need_only_when_the_premium_pays (#2703):
        # solved in the day at 5 kWh, with the night starting later in the horizon, the
        # whole shortfall at nightfall is priced. Export is flat at 8c, so buying to resell
        # earns nothing; only the premium can make filling before dark worth it.
        def day_plan(premium, day_import):
            imports = O_IMPORT.copy()
            imports[:O_ENTRY] = day_import
            return build_plan(
                periods=PeriodGrid(hours=O_HOURS),
                grid=GridConfig(
                    import_price=imports,
                    export_price=np.full(O_N, 0.08),
                    import_limit_kw=30.0,
                    export_limit_kw=15.0,
                ),
                batteries=[_battery_o(5.0, _need_targets(5.0), premium)],
                solar=SolarConfig(forecast_kw=O_SOLAR),
                loads=[LoadConfig(name="house", forecast_kw=O_LOAD)],
            )

        # buying at 20c to use tonight instead of 20c night power costs only the
        # losses, well under a 40c premium: it fills before dark
        filled = day_plan(0.40, 0.20)
        self.assertGreater(float(np.sum(filled.grid_import_kw[:O_ENTRY] * 0.5)), 1.0)
        # at 60c by day the fill costs about 40c a kWh more than night power, far
        # above a 10c premium: it does not
        kept = day_plan(0.10, 0.60)
        self.assertLess(float(np.sum(kept.grid_import_kw[:O_ENTRY] * 0.5)), 1e-6)

        # test_no_night_in_the_forecast_is_no_curve: no solar at all, and a
        # dull spell in the day with no dark period.
        for solar in (np.zeros(5), np.array([5.0, 5.0, 0.5, 5.0, 5.0])):
            self.assertIsNone(
                battery_soc.overnight_need_targets(
                    load_kw=np.ones(5),
                    solar_kw=solar,
                    period_hours=np.full(5, 0.5),
                    initial_soc_kwh=20.0,
                    **O_LIMITS,
                )
            )

        # test_the_setting_is_off_at_a_premium_of_zero_and_publishes_nothing
        envelope = battery_soc.SocEnvelope(
            initial_soc_kwh=30.0,
            min_soc_kwh=2.0,
            max_soc_kwh=40.0,
            charge_discharge_efficiency=0.97,
        )
        resolve = {
            "load_kw": O_LOAD,
            "solar_kw": O_SOLAR,
            "period_hours": O_HOURS,
            "capacity_kwh": 40.0,
            "soc_envelope": envelope,
            "max_charge_kw": 12.0,
            "max_discharge_kw": 12.0,
        }
        self.assertEqual(
            battery_soc.resolve_overnight_need(
                premium=0.0, contingency_percent=3.0, **resolve
            ),
            (None, 0.0),
        )
        self.assertEqual(battery_soc.published_overnight_need(), {})
        curve, premium = battery_soc.resolve_overnight_need(
            premium=0.40, contingency_percent=3.0, **resolve
        )
        self.assertEqual((curve, premium), (target, 0.40))
        self.assertEqual(
            battery_soc.published_overnight_need()["overnight_need"],
            {
                "premium": 0.4,
                "contingency_kwh": 1.2,
                "first_period": O_ENTRY,
                "target_kwh": round(target[O_ENTRY], 3),
                "target_percent": round(target[O_ENTRY] / 40.0 * 100.0, 2),
                "hours_until_solar_covers": O_COVER * 0.5,
            },
        )
        battery_soc.resolve_overnight_need(
            premium=0.0, contingency_percent=0.0, **resolve
        )


# ---- #2651: an evening, a night and a morning in 30-minute periods, from
# 16:00. Solar stops covering the 1 kW house in period 3 and covers it again
# in period 31; the evening pays 30c to export and the night costs 20c to
# import, so a plan with nothing held sells the night's energy and buys it
# back.

O_N = 36
O_ENTRY = 2  # the last period before the night
O_COVER = 31  # the first period solar covers the house again
O_HOURS = np.full(O_N, 0.5)
O_SOLAR = np.array([4.0, 3.0, 2.0, 0.5] + [0.0] * 26 + [0.5, 2.0, 4.0, 5.0, 6.0, 6.0])
O_LOAD = np.full(O_N, 1.0)
O_EXPORT = np.full(O_N, 0.08)
O_EXPORT[2:8] = 0.30
O_IMPORT = np.full(O_N, 0.20)
O_IMPORT[2:8] = 0.35
O_LIMITS = {
    "min_soc_kwh": 2.0,
    "max_soc_kwh": 40.0,
    "max_charge_kw": 12.0,
    "max_discharge_kw": 12.0,
    "charge_efficiency": 0.97,
    "discharge_efficiency": 0.97,
}


def _need_targets(initial_soc):
    return battery_soc.overnight_need_targets(
        load_kw=O_LOAD,
        solar_kw=O_SOLAR,
        period_hours=O_HOURS,
        initial_soc_kwh=initial_soc,
        contingency_kwh=1.2,
        **O_LIMITS,
    )


def _battery_o(initial_soc, target=None, premium=0.0):
    return BatteryConfig(
        name="home",
        capacity_kwh=40.0,
        initial_soc_kwh=initial_soc,
        charge_cost=0.0,
        discharge_cost=0.01,
        salvage_value=0.05,
        need_target_kwh=target,
        need_premium=premium,
        **O_LIMITS,
    )


def _need_plan(battery, export_price=O_EXPORT, import_limit_kw=30.0):
    return build_plan(
        periods=PeriodGrid(hours=O_HOURS),
        grid=GridConfig(
            import_price=O_IMPORT,
            export_price=np.asarray(export_price, dtype=float),
            import_limit_kw=import_limit_kw,
            export_limit_kw=15.0,
        ),
        batteries=[battery],
        solar=SolarConfig(forecast_kw=O_SOLAR),
        loads=[LoadConfig(name="house", forecast_kw=O_LOAD)],
    )


class TestReserveWindowIndices(unittest.TestCase):
    """solver_plan.reserve_window_indices: local hours -> period indices."""

    def _times(self, start_hour, n, minutes=30):
        from solver_shared import LOCAL_TZ

        t0 = datetime(2026, 10, 10, start_hour, 0, tzinfo=LOCAL_TZ)
        return [t0 + timedelta(minutes=minutes * i) for i in range(n)]


if __name__ == "__main__":
    unittest.main()
