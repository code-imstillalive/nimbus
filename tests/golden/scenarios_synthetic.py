"""Part A synthetic scenarios.

Each one is built to reach a named path in ``main()``; the golden test
asserts that it does (non-vacuity), so a scenario that silently stops
reaching its path fails rather than pinning an early return.
"""

from __future__ import annotations

import copy
from typing import Any

from golden.fake_ha import FakeHA
from golden.scenarios import Scenario, register

LOAD = "sensor.nimbus_sigen_plant_total_load_power_forecast"

BASE_CONFIG = {
    "solver_battery_soc_sensor": "sensor.fake_soc",
    "solver_battery_capacity_kwh": 40.0,
    "solver_max_charge_kw": 5.0,
    "solver_max_discharge_kw": 5.0,
    "solver_grid_max_import_kw": 15.0,
    "solver_grid_max_export_kw": 15.0,
    "solver_import_price_sensor": "sensor.fake_import_price",
    "solver_export_price_sensor": "sensor.fake_export_price",
    "solver_solar_forecast_sensor": "",
    "solver_load_forecast_sensor": LOAD,
    "solver_load_forecast_entities": [],
    # The snapshots were taken with the old 1.95 fallback; stated here so a
    # change to the default does not move reporting-only golden output.
    "solver_fixed_daily_charge": 1.95,
}


def base_states(config: dict | None = None) -> dict:
    return {
        "sensor.nimbus_solver_config": {
            "state": "configured",
            "attributes": copy.deepcopy(config or BASE_CONFIG),
        },
        "sensor.fake_soc": {"state": "55.0", "attributes": {}},
        "sensor.fake_import_price": {"state": "0.30", "attributes": {}},
        "sensor.fake_export_price": {"state": "0.05", "attributes": {}},
        LOAD: {
            "state": "1.5",
            "attributes": {
                "unit_of_measurement": "kW",
                "forecast": [
                    {"time": "2026-09-06T20:30:00+10:00", "value": 1.5},
                    {"time": "2026-09-06T20:45:00+10:00", "value": 1.4},
                    {"time": "2026-09-06T21:00:00+10:00", "value": 1.3},
                ],
            },
        },
    }


# The fixture of tests/test_main_golden_output_guardrail.py, unchanged, so
# the new golden master starts from the one output Nimbus already pins.


# Two cycles five minutes apart over one workdir: the second cycle reads
# the plan_state.json the first one wrote, so the proximal (plan-stability)
# term and the plan-state reload are inside the golden master.


# nimbus #2026: an armed spike rate within the static max-discharge setting
# but above the live ceiling's `max`, during a spike. The plan must still be
# published, discharging at the live ceiling, with one warning.
def _spike_above_live_ceiling() -> FakeHA:
    config = {
        **BASE_CONFIG,
        "solver_max_discharge_live_entity": "number.fake_max_discharge",
        "solver_price_spike_override_armed": True,
        "solver_price_spike_discharge_kw": 5.0,
        "solver_price_spike_alert_entity": "binary_sensor.fake_spike",
    }
    states = base_states(config)
    states["number.fake_max_discharge"] = {"state": "4.0", "attributes": {"max": 4.0}}
    states["binary_sensor.fake_spike"] = {"state": "on", "attributes": {}}
    return FakeHA(states=states)


# nimbus #2289 item 5 (Mark Purcell, 7 Nov 2026): these scenarios run in
# native mode, the mode every install uses. B.1 added the native twins; B.2a
# retired the REST originals with the standalone mode.
def _plain_native(fake: FakeHA) -> Any:
    from golden.fake_native import FakeNativeHass

    return FakeNativeHass(fake=fake)


for _name, _build, _cycles, _purpose in (
    (
        "guardrail_baseline",
        lambda: FakeHA(states=base_states()),
        1,
        "the #363 guardrail fixture",
    ),
    (
        "guardrail_two_cycles",
        lambda: FakeHA(states=base_states()),
        2,
        "plan_state.json written by cycle 1 and read back by cycle 2",
    ),
    (
        "spike_override_above_live_ceiling",
        _spike_above_live_ceiling,
        1,
        "#2026: the spike rate is clamped to the live ceiling",
    ),
):
    register(
        Scenario(
            name=f"native_{_name}",
            instant="2026-09-06T10:00:00+00:00",
            build=_build,
            native=_plain_native,
            purpose=f"native twin of {_name}: {_purpose}",
            cycles=_cycles,
        )
    )


# Mark Purcell, nimbus-issues #46, 27 Dec 2026: a battery at its minimum, 0.3 kW
# of sun forecast, 1 kW of house, power cheap only later. With the real sun at
# 0.3 kW it is held; with 3 kW measured the current period is Self-Consume and
# the spare sun goes into the battery, not to the grid.
def _at_minimum(real_sun_kw: float) -> FakeHA:
    config = {
        **BASE_CONFIG,
        "solver_battery_min_soc_percent": 10.0,
        "solver_battery_max_soc_percent": 100.0,
        "solver_solar_forecast_sensor": "sensor.fake_solar_fc",
        "solver_solar_power_sensor": "sensor.fake_sun",
    }

    def series(unit, now, late):
        times = [(h, m) for h in range(12, 24) for m in (0, 15, 30, 45)]
        return {
            "state": str(now),
            "attributes": {
                "unit_of_measurement": unit,
                "forecast": [
                    {
                        "time": f"2026-09-06T{h:02d}:{m:02d}:00+10:00",
                        "value": now if h < 16 else late,
                    }
                    for h, m in times
                ],
            },
        }

    states = base_states(config)
    states["sensor.fake_soc"]["state"] = "10.0"
    states["sensor.fake_solar_fc"] = series("kW", 0.3, 0.0)
    states["sensor.fake_sun"] = {
        "state": str(real_sun_kw),
        "attributes": {"unit_of_measurement": "kW"},
    }
    states[LOAD] = series("kW", 1.0, 1.0)
    states["sensor.fake_import_price"] = series("$/kWh", 0.60, 0.02)
    states["sensor.fake_export_price"] = series("$/kWh", 0.05, 0.01)
    return FakeHA(states=states)


for _name, _sun in (("as_forecast", 0.3), ("far_more", 3.0)):
    register(
        Scenario(
            name=f"native_at_minimum_sun_{_name}",
            instant="2026-09-06T02:00:00+00:00",
            build=lambda _sun=_sun: _at_minimum(_sun),
            native=_plain_native,
            purpose="nimbus-issues #46: held at the minimum, unless the sun is there",
        )
    )
