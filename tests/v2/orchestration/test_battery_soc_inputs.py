"""The battery SoC envelope the solver plans within (#735) (#1837)."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import solver_shared
import solver_writer
from solver_inputs import battery_soc, price_blend

CAPACITY = 40.0


def _resolve(*, min_pct=10.0, max_pct=90.0, initial_pct=50.0, efficiency=95.0):
    cfg = {"solver_efficiency_percent": efficiency}
    return battery_soc.resolve_soc_envelope(
        cfg,
        capacity_kwh=CAPACITY,
        min_pct=min_pct,
        max_pct=max_pct,
        initial_pct=initial_pct,
    )


class _WarnStateReset(unittest.TestCase):
    """The warn-once flag is module state and genuinely persists across
    calls — that is its whole point. Every test here resets it, so a
    failure is never inherited from whichever test ran first."""

    def setUp(self):
        battery_soc._HOME_BATTERY_SOC_EXCURSION_WARNED = False
        self.addCleanup(
            setattr, battery_soc, "_HOME_BATTERY_SOC_EXCURSION_WARNED", False
        )


class TestThePhysicalClampIsADifferentClamp(_WarnStateReset):
    def test_a_zero_capacity_battery_does_not_divide_by_zero(self):
        """The percent used in the log message divides by capacity. A
        misconfigured install reading 0 kWh must not crash the solve."""
        cfg = {"solver_efficiency_percent": 95.0}
        got = battery_soc.resolve_soc_envelope(
            cfg, capacity_kwh=0.0, min_pct=10.0, max_pct=90.0, initial_pct=50.0
        )
        self.assertEqual(got.initial_soc_kwh, 0.0)


class TestIssue601WarnOnceThenRecover(_WarnStateReset):
    def test_recovery_logs_once_and_rearms(self):
        """Rearming is the half a naive "log once ever" would miss — a
        second, genuinely new excursion has to warn again."""
        with patch.object(solver_shared, "_LOGGER") as log:
            _resolve(min_pct=20.0, initial_pct=5.0)
            _resolve(min_pct=20.0, initial_pct=50.0)
            _resolve(min_pct=20.0, initial_pct=50.0)
            _resolve(min_pct=20.0, initial_pct=5.0)
        self.assertEqual(log.info.call_count, 1)
        self.assertEqual(log.warning.call_count, 2)

    def test_the_physical_clamp_warns_every_time_deliberately(self):
        """Not covered by the #601 dedup, and correctly so: a sensor
        returning nonsense on every cycle is a different, louder problem
        than a battery sitting outside its configured floor."""
        with patch.object(solver_shared, "_LOGGER") as log:
            _resolve(initial_pct=130.0)
            _resolve(initial_pct=130.0)
        # One excursion warning (deduped) plus one physical-clamp warning
        # per call.
        self.assertEqual(log.warning.call_count, 3)


class TestTheResultShape(_WarnStateReset):
    def test_the_percents_are_keyword_only(self):
        """Three bare floats of the same unit. A transposed min/initial
        pair would produce a plausible envelope and a wrong plan."""
        with self.assertRaises(TypeError):
            battery_soc.resolve_soc_envelope({}, CAPACITY, 10.0, 90.0, 50.0)

        # test_a_missing_reading_is_never_taken_as_zero
        # A tester, 27 Dec 2026: after a restart his battery's level was
        # unavailable, was planned as 0 %, and the plan charged at full power.
        # The buy and sell price had the same fault: 0 is free power.
        def level():
            cfg = {
                "solver_battery_soc_sensor": "sensor.level",
                "solver_max_charge_kw": 5.0,
                "solver_max_discharge_kw": 5.0,
                "solver_battery_capacity_kwh": 10.0,
                "solver_grid_max_import_kw": 10.0,
                "solver_grid_max_export_kw": 10.0,
            }
            now = datetime(2026, 12, 27, 2, 0, tzinfo=UTC)
            return solver_writer._limits_phase(cfg, [now], False, 1, [0.2]).initial_pct

        def buy():
            return price_blend.needed_price("sensor.buy", "the buy price")

        for read, entity, good in ((level, "level", "63"), (buy, "buy", "0.31")):
            said = {"state": "unavailable", "attributes": {}}
            clock = [1000.0]
            with (
                patch.dict(solver_shared._LAST_GOOD_NEEDED, clear=True),
                patch.object(solver_shared, "ha_get", lambda _e, s=said: s),
                patch.object(solver_writer, "ha_get", lambda _e, s=said: s),
                patch.object(solver_shared.time, "monotonic", lambda c=clock: c[0]),
            ):
                for bad in ("unavailable", "unknown", "", "nan"):
                    said["state"] = bad  # after a restart: nothing to hold
                    with self.assertRaisesRegex(solver_shared.MissingInput, entity):
                        read()
                said["state"] = good
                self.assertAlmostEqual(read(), float(good))
                said["state"] = "unavailable"
                clock[0] += solver_shared.NEEDED_HOLD_SECONDS
                self.assertAlmostEqual(read(), float(good))  # a brief gap
                clock[0] += 1.0
                with self.assertRaises(solver_shared.MissingInput):
                    read()
                said["state"] = "0"  # a real zero is still a zero
                self.assertEqual(read(), 0.0)


if __name__ == "__main__":
    unittest.main()
