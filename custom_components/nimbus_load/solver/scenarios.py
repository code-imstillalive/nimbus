"""Synthetic extreme-event scenarios: does the plan behave right when the market does
something extreme? (nimbus issue #2657, after the golden rules' scenario suite S0-S4)

Each scenario injects one event into the reference household's day
(`reference_benchmark`: a generic 15 kWh / 10 kW battery, a solar hump, a house load
with an evening peak, a time-of-use tariff, hourly periods) and states what the plan
must do during it:

- S0 baseline: no event; no import and export in the same period, SoC within bounds.
- S1 minimum system load: import and export at -28 c from 10:00 to 14:00 with solar
  1.6x; no export in the window and the battery full by its end.
- S2 lack of reserve, morning, and S3 lack of reserve, evening: the golden rules' own
  event, 230 c import / 200 c export, for one period (one hour on the hourly reference
  day; the rules' event is 30 minutes); no import in it.
- S4 price spike: 1500 c at 18:00; export at what the battery, solar and limits allow,
  and no import, in that period.

These are behaviour checks on events where a wrong plan is most expensive, not
feasibility smoke tests. `run_scenarios()` solves each with the real `build_plan()` and
returns the failures; a tuning or solver change can be checked with it the way the
golden rules' suite is used. Pure: no HA, no I/O.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field

import numpy as np

from .elements import LoadConfig, SolarConfig
from .network import build_plan
from .reference_benchmark import build_reference_scenario

TOL_KW = 0.01
#: The network charge on imports in an event, as on a wholesale pass-through tariff:
#: export earns the wholesale price, import pays wholesale plus this. With import and
#: export at the same price the plan is indifferent between selling now and buying
#: later, and between curtailing and cycling the battery, so the checks would test ties.
NETWORK_KW_PRICE = 0.15


@dataclass(frozen=True)
class Scenario:
    """One event: the hours it covers (period indices, end exclusive), the prices it
    sets in them, an optional solar scale, and which checks apply."""

    key: str
    title: str
    start: int = 0
    end: int = 0
    import_price: list[float] | float | None = None
    export_price: list[float] | float | None = None
    solar_scale: float = 1.0
    checks: tuple[str, ...] = field(default_factory=tuple)
    #: True: import pays the event's wholesale price plus NETWORK_KW_PRICE. False: the
    #: event states its own import and export prices (the golden rules' S2/S3 pair).
    add_network: bool = True


SCENARIOS: tuple[Scenario, ...] = (
    Scenario("S0", "Baseline, no event", checks=("invariants",)),
    Scenario(
        "S1",
        "Minimum system load: -28 c, 1.6x solar, 10:00-14:00",
        10,
        14,
        -0.28,
        -0.28,
        1.6,
        ("invariants", "no_export", "storage_full_at_end"),
    ),
    Scenario(
        "S2",
        "Lack of reserve, morning: 230 c import / 200 c export, 07:00-08:00",
        7,
        8,
        2.30,
        2.00,
        add_network=False,
        checks=("invariants", "no_import"),
    ),
    Scenario(
        "S3",
        "Lack of reserve, evening: 230 c import / 200 c export, 18:00-19:00",
        18,
        19,
        2.30,
        2.00,
        add_network=False,
        checks=("invariants", "no_import"),
    ),
    Scenario(
        "S4",
        "Price spike: 1500 c at 18:00",
        18,
        19,
        15.00,
        15.00,
        checks=("invariants", "no_import", "export_at_limit"),
    ),
)


def _inject(base: np.ndarray, start: int, end: int, value) -> np.ndarray:
    out = np.array(base, dtype=float)
    if value is not None and end > start:
        out[start:end] = np.asarray(value, dtype=float)
    return out


def solve(
    scenario: Scenario,
    site: dict | None = None,
    start_kwh: float | None = None,
    **battery_settings,
):
    """Solve the reference day with the scenario's event injected. Returns
    (plan, inputs) where inputs holds what the checks need. `start_kwh`: the
    battery's level at the start, instead of the reference day's; any other
    keyword is a `BatteryConfig` field, such as `reserve_kwh`."""
    site = site or build_reference_scenario()
    grid = site["grid"]
    solar_kw = np.array(site["solar_forecast_kw"], dtype=float)
    solar_kw[scenario.start : scenario.end] *= scenario.solar_scale
    load_kw = np.array(site["load_forecast_kw"], dtype=float)
    grid = dataclasses.replace(
        grid,
        import_price=_inject(
            grid.import_price,
            scenario.start,
            scenario.end,
            None
            if scenario.import_price is None
            else np.asarray(scenario.import_price, dtype=float)
            + (NETWORK_KW_PRICE if scenario.add_network else 0.0),
        ),
        export_price=_inject(
            grid.export_price, scenario.start, scenario.end, scenario.export_price
        ),
    )
    battery = site["battery"]
    if start_kwh is not None:
        battery = dataclasses.replace(battery, initial_soc_kwh=start_kwh)
    battery = dataclasses.replace(battery, **battery_settings)
    plan = build_plan(
        periods=site["periods"],
        grid=grid,
        batteries=[battery],
        solar=SolarConfig(forecast_kw=solar_kw),
        loads=[LoadConfig(name="house", forecast_kw=load_kw)],
    )
    return plan, {
        "grid": grid,
        "battery": battery,
        "solar_kw": solar_kw,
        "load_kw": load_kw,
    }


def evaluate(scenario: Scenario, plan, inputs: dict) -> list[str]:
    """The scenario's failures, each one a plain sentence. Empty = it behaves."""
    fails: list[str] = []
    if plan.status != "optimal":
        return [f"{scenario.key}: plan status {plan.status}"]
    imp, exp = np.asarray(plan.grid_import_kw), np.asarray(plan.grid_export_kw)
    soc = np.asarray(plan.battery_soc_kwh)
    bat, grid = inputs["battery"], inputs["grid"]
    window = slice(scenario.start, scenario.end)
    if "invariants" in scenario.checks:
        both = np.flatnonzero((imp > TOL_KW) & (exp > TOL_KW))
        if both.size:
            fails.append(
                f"{scenario.key}: import and export together in periods {both.tolist()}"
            )
        # From under the minimum the plan may take a day to get back to it, never
        # going lower meanwhile. Once back, the minimum applies.
        back = np.flatnonzero(soc >= bat.min_soc_kwh - 1e-6)
        first = int(back[0]) if back.size else len(soc)
        if bat.initial_soc_kwh >= bat.min_soc_kwh:
            first = 0
        if first and soc[:first].min() < bat.initial_soc_kwh - 1e-6:
            fails.append(f"{scenario.key}: SoC falls further under the minimum")
        if first == len(soc):
            fails.append(f"{scenario.key}: SoC never gets back to the minimum")
        elif (
            soc[first:].min() < bat.min_soc_kwh - 1e-6
            or soc.max() > bat.max_soc_kwh + 1e-6
        ):
            fails.append(
                f"{scenario.key}: SoC outside {bat.min_soc_kwh}-{bat.max_soc_kwh} kWh"
            )
    if "no_import" in scenario.checks and imp[window].max(initial=0.0) > TOL_KW:
        fails.append(
            f"{scenario.key}: imports {imp[window].max():.2f} kW during the event"
        )
    if "no_export" in scenario.checks and exp[window].max(initial=0.0) > TOL_KW:
        fails.append(
            f"{scenario.key}: exports {exp[window].max():.2f} kW at a negative price"
        )
    if (
        "storage_full_at_end" in scenario.checks
        and soc[scenario.end - 1] < bat.max_soc_kwh - 0.05
    ):
        fails.append(
            f"{scenario.key}: battery {soc[scenario.end - 1]:.2f} of {bat.max_soc_kwh} kWh at the event's end"
        )
    if "export_at_limit" in scenario.checks:
        t = scenario.start
        can = min(
            float(grid.export_limit_kw),
            float(bat.max_discharge_kw)
            + float(inputs["solar_kw"][t])
            - float(inputs["load_kw"][t]),
        )
        if exp[t] < can - TOL_KW:
            fails.append(
                f"{scenario.key}: exports {exp[t]:.2f} kW in the spike, could {can:.2f}"
            )
    return fails


def run_scenarios(
    site: dict | None = None, start_kwh: float | None = None, **battery_settings
) -> dict[str, list[str]]:
    """Every scenario solved and checked: {key: failures}."""
    out = {}
    for sc in SCENARIOS:
        plan, inputs = solve(sc, site, start_kwh, **battery_settings)
        out[sc.key] = evaluate(sc, plan, inputs)
    return out
