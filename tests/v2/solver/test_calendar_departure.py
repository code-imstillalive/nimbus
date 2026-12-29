"""A calendar trip reaches the LP as a departure, end to end through a real
solve (#467) (#1837).
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from solver.elements import (
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver.network import build_plan

_MODULE_PATH = (
    Path(__file__).resolve().parents[3]
    / "custom_components"
    / "nimbus_load"
    / "solver_inputs"
    / "calendar_trips.py"
)


def _load_calendar_trips():
    spec = importlib.util.spec_from_file_location("calendar_trips", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["calendar_trips"] = module
    spec.loader.exec_module(module)
    return module


ct = _load_calendar_trips()
TripEvent = ct.TripEvent

# Brisbane; HA hands calendar events tz-aware datetimes.
_AEST = timezone(timedelta(hours=10))
_T0 = datetime(2026, 9, 27, 0, 0, tzinfo=_AEST)
_N = 24
_GRID_TIMES = [_T0 + timedelta(hours=i) for i in range(_N)]
_HORIZON_END = _GRID_TIMES[-1] + timedelta(hours=1)

# A cheap window in the middle of the night, expensive either side. This is the
# whole point of the scenario: the LP should put the charge in the cheap hours
# rather than immediately before the deadline.
_CHEAP_FROM, _CHEAP_TO = 1, 5
_EV_CAPACITY = 60.0
_EV_MIN_SOC = 6.0


def _prices() -> np.ndarray:
    price = np.full(_N, 0.45)
    price[_CHEAP_FROM:_CHEAP_TO] = 0.05
    return price


def _ev(must_have: tuple[int, float] | None, **extra) -> BatteryConfig:
    """The EV as a storage participant, with or without a trip deadline."""
    index, kwh = (None, None) if must_have is None else must_have
    return BatteryConfig(
        name="ev",
        capacity_kwh=_EV_CAPACITY,
        initial_soc_kwh=extra.pop("initial_soc_kwh", 10.0),
        min_soc_kwh=_EV_MIN_SOC,
        max_soc_kwh=_EV_CAPACITY,
        max_charge_kw=7.0,
        max_discharge_kw=0.0,  # no V2G here; the trip is the only draw
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        # Not zero: `BatteryConfig` rejects charge_cost + discharge_cost below
        # 0.01 as a wash-trade degeneracy (DegenerateConfigError). The first
        # draft of this fixture used
        # 0.0/0.0 and the guard caught it, which is the guard working.
        charge_cost=0.01,
        discharge_cost=0.0,
        salvage_value=0.0,
        must_have_soc_by_period_index=index,
        must_have_soc_kwh=kwh,
        **extra,
    )


def _home_battery() -> BatteryConfig:
    return BatteryConfig(
        name="home",
        capacity_kwh=10.0,
        initial_soc_kwh=5.0,
        min_soc_kwh=1.0,
        max_soc_kwh=10.0,
        max_charge_kw=3.0,
        max_discharge_kw=3.0,
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        charge_cost=0.01,
        discharge_cost=0.01,
        salvage_value=0.05,
    )


def _solve(must_have: tuple[int, float] | None, **extra):
    return build_plan(
        periods=PeriodGrid(hours=np.full(_N, 1.0), start=None),
        grid=GridConfig(
            import_price=_prices(),
            export_price=np.full(_N, 0.03),
            import_limit_kw=15.0,
            export_limit_kw=15.0,
        ),
        batteries=[_home_battery(), _ev(must_have, **extra)],
        solar=SolarConfig(forecast_kw=np.zeros(_N)),
        loads=[LoadConfig(name="load", forecast_kw=np.full(_N, 0.5))],
    )


def _resolve(events, **kw):
    kw.setdefault("kwh_per_100km", 18.0)
    kw.setdefault("horizon_end", _HORIZON_END)
    kw.setdefault("min_soc_kwh", _EV_MIN_SOC)
    kw.setdefault("max_soc_kwh", _EV_CAPACITY)
    return ct.resolve_trip_deadline(events, _GRID_TIMES, **kw)


def _ev_soc(plan) -> np.ndarray:
    for b in plan.batteries:
        if b.name == "ev":
            return np.asarray(b.soc_kwh)
    raise AssertionError("no 'ev' participant in the plan")


def _ev_charge(plan) -> np.ndarray:
    for b in plan.batteries:
        if b.name == "ev":
            return np.asarray(b.charge_kw)
    raise AssertionError("no 'ev' participant in the plan")


class TestTheChainReachesTheLP(unittest.TestCase):
    """The `scenario7_ev` shape: pre-charge cheap, arrive ready."""

    def setUp(self):
        # Departure at 08:00, 120 km ahead -> 21.6 kWh of driving, so the pack
        # must hold min_soc + 21.6 = 27.6 kWh when the car leaves.
        self.events = [
            TripEvent(
                start=_T0 + timedelta(hours=8),
                end=_T0 + timedelta(hours=17),
                summary="Trip to Brisbane 120 km",
            )
        ]


class TestOnlyTheSoonestTripIsPlannedFor(unittest.TestCase):
    """A real limitation of the primitive, pinned so it is not mistaken for a
    bug later: `BatteryConfig` carries ONE deadline pair."""

    def test_the_soonest_wins_and_the_rest_are_reported(self):
        events = [
            TripEvent(
                start=_T0 + timedelta(hours=16),
                end=_T0 + timedelta(hours=18),
                summary="evening 40 km",
            ),
            TripEvent(
                start=_T0 + timedelta(hours=8),
                end=_T0 + timedelta(hours=10),
                summary="morning 120 km",
            ),
        ]
        with self.assertLogs(ct._LOGGER, level="INFO") as cm:
            resolved = _resolve(events)
        index, kwh = resolved
        self.assertEqual(_GRID_TIMES[index].hour, 8, "the soonest departure")
        self.assertAlmostEqual(kwh, _EV_MIN_SOC + 21.6, places=4)
        joined = "\n".join(cm.output)
        self.assertIn("2 trips", joined, "say that one was set aside")
        self.assertIn("soonest", joined)


class TestABiggerTripCostsMoreCharge(unittest.TestCase):
    """The requirement is sized from the distance, not a fixed percentage --
    which is the whole difference from the pre-existing fixed `departure_hour`
    mechanism (#563)."""

    def test_a_trip_larger_than_the_pack_asks_to_arrive_full(self):
        """Clamped, because demanding more than the ceiling is infeasible and
        `must_have_soc_*` has no slack -- it would take the whole plan down."""
        resolved = _resolve(
            [
                TripEvent(
                    start=_T0 + timedelta(hours=8),
                    end=_T0 + timedelta(hours=20),
                    summary="1000 km",
                )
            ]
        )
        self.assertAlmostEqual(resolved[1], _EV_CAPACITY, places=6)
        plan = _solve(resolved)
        self.assertEqual(
            plan.status,
            "optimal",
            "an over-large trip must not make the whole plan infeasible",
        )

        # test_a_trip_empties_the_pack_and_the_next_one_is_charged_for (#2914):
        # 120 km at 08:00-10:00 takes 21.6 kWh, 40 km at 16:00-18:00 takes 7.2.
        trips = [
            TripEvent(
                start=_T0 + timedelta(hours=8, minutes=30),
                end=_T0 + timedelta(hours=10, minutes=30),
                summary="morning 120 km",
            ),
            TripEvent(
                start=_T0 + timedelta(hours=16),
                end=_T0 + timedelta(hours=18),
                summary="evening 40 km",
            ),
            TripEvent(
                start=_T0 + timedelta(hours=12),
                end=_T0 + timedelta(hours=13),
                summary="lunch, no distance",
            ),
        ]
        drive = {"kwh_per_100km": 18.0, "horizon_end": _HORIZON_END}
        driven, away = ct.resolve_trip_drive(trips, _GRID_TIMES, **drive)
        self.assertEqual(sorted(away), [8, 9, 10, 16, 17])
        self.assertAlmostEqual(sum(driven), 28.8, places=6)
        self.assertAlmostEqual(driven[8], 21.6 * 0.25, places=6)
        self.assertAlmostEqual(driven[9], 21.6 * 0.5, places=6)
        self.assertAlmostEqual(driven[10], 21.6 * 0.25, places=6)
        self.assertAlmostEqual(driven[16], 3.6, places=6)
        windows = ct.resolve_trip_windows(trips, _GRID_TIMES, **drive)
        targets = [
            (d - 1, ct.trip_must_have_soc_kwh(_EV_MIN_SOC, k, max_soc_kwh=_EV_CAPACITY))
            for _e, d, k in windows
        ]
        self.assertEqual([d for d, _k in targets], [7, 15])
        extra = {
            "trip_energy_kwh_by_period": driven,
            "later_departure_targets": targets[1:],
            "unavailable_period_indices": away,
        }
        off, on = _solve(targets[0]), _solve(targets[0], **extra)
        self.assertEqual((off.status, on.status), ("optimal", "optimal"))
        self.assertAlmostEqual(_ev_soc(off)[-1], 27.6, places=3)  # flat, as today
        soc, charge = _ev_soc(on), _ev_charge(on)
        self.assertGreaterEqual(soc[7], 27.6 - 1e-6)
        self.assertAlmostEqual(soc[10], soc[7] - 21.6, places=5)
        self.assertGreaterEqual(soc[15], _EV_MIN_SOC + 7.2 - 1e-6)
        self.assertAlmostEqual(soc[17], soc[15] - 7.2, places=5)
        self.assertAlmostEqual(float(sum(charge[t] for t in away)), 0.0, places=6)
        self.assertEqual(on.departure_target_shortfall_kwh, {})
        # The driving has no price and is not on the meter: what the house buys
        # is what charges the packs and runs the house, in every period.
        home = next(b for b in on.batteries if b.name == "home")
        np.testing.assert_allclose(
            on.grid_import_kw - on.grid_export_kw,
            0.5 + charge + home.charge_kw - home.discharge_kw,
            atol=1e-5,
        )

        # test_a_trip_larger_than_the_charge_stops_at_the_minimum: it can't
        # charge before it leaves, has 10 kWh and drives 21.6, then has two
        # hours for a trip that needs more. The plan still solves, says how far
        # short it is, and never shows a fuller car than there would be.
        drain = [0.0] * _N
        drain[1], drain[4] = 21.6, 40.0
        flat = _solve(
            None,
            trip_energy_kwh_by_period=drain,
            later_departure_targets=[(0, 27.6), (3, 46.0)],
            unavailable_period_indices={0, 1, 4},
        )
        self.assertEqual(flat.status, "optimal")
        soc = _ev_soc(flat)
        self.assertAlmostEqual(soc[1], _EV_MIN_SOC, places=5)
        self.assertAlmostEqual(soc[3], _EV_MIN_SOC + 13.3, places=4)
        self.assertAlmostEqual(soc[4], _EV_MIN_SOC, places=5)
        self.assertAlmostEqual(
            flat.departure_target_shortfall_kwh["ev"],
            (27.6 - 10.0) + (46.0 - 19.3),
            places=3,
        )

        # Over several periods the car drives on what it has first, and the
        # next trips' targets gain nothing from what was left out, however many
        # of the periods are short.
        long = _solve(
            None,
            trip_energy_kwh_by_period=[3.0] * 6,
            later_departure_targets=[(8, 60.0), (10, 60.0), (12, 60.0)],
            unavailable_period_indices=set(range(_N)),
        )
        np.testing.assert_allclose(_ev_soc(long)[:7], [7.0] + [6.0] * 6, atol=1e-5)

        # What the car charges on the way is no cost to the house: a longer
        # trip on an empty car costs what a shorter one does.
        costs = [
            _solve(
                None,
                trip_energy_kwh_by_period=[kwh],
                unavailable_period_indices=set(range(_N)),
            ).total_cost
            for kwh in (4.0, 54.0)
        ]
        self.assertAlmostEqual(costs[0], costs[1], places=4)

        # Already under its minimum when it leaves: it stays where it is.
        low = _solve(
            None,
            initial_soc_kwh=2.0,
            trip_energy_kwh_by_period=[20.0],
            unavailable_period_indices=set(range(_N)),
        )
        self.assertEqual(low.status, "optimal")
        self.assertAlmostEqual(_ev_soc(low)[-1], 2.0, places=5)

        # test_a_trip_under_way: half of it is left; at home it is left out.
        # One that runs past the horizon drives only its share inside it.
        now = [
            TripEvent(_T0 - timedelta(hours=2), _T0 + timedelta(hours=2), "120 km"),
            TripEvent(_HORIZON_END, _HORIZON_END + timedelta(hours=1), "50 km"),
        ]
        driven, away = ct.resolve_trip_drive(now, _GRID_TIMES, **drive)
        self.assertEqual(sorted(away), [0, 1])
        self.assertAlmostEqual(sum(driven), 10.8, places=6)
        self.assertIsNone(
            ct.resolve_trip_drive(now, _GRID_TIMES, known_home=True, **drive)
        )
        # Leaving within the current period: still home in it.
        soon = [TripEvent(_T0 + timedelta(minutes=30), _GRID_TIMES[2], "10 km")]
        driven, away = ct.resolve_trip_drive(soon, _GRID_TIMES, **drive)
        self.assertEqual(sorted(away), [1])
        self.assertAlmostEqual(driven[1], 1.8, places=6)
        late = [
            TripEvent(
                _HORIZON_END - timedelta(hours=2),
                _HORIZON_END + timedelta(hours=2),
                "120 km",
            )
        ]
        driven, away = ct.resolve_trip_drive(late, _GRID_TIMES, **drive)
        self.assertEqual(sorted(away), [_N - 2, _N - 1])
        self.assertAlmostEqual(sum(driven), 10.8, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
