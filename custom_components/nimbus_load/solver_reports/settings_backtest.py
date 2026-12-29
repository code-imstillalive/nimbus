"""Test a proposed Solver setting on real days before adopting it (nimbus issue #2655).

Mark Purcell's golden rules (Rule 6 step 1): a price, target or tuning change is
tested on at least 14 real days and must beat the live configuration in total cost.
`nimbus_load.backtest_settings_change` does that: it rebuilds each of the last N real
days (solar, house load and prices from the recorder, the same reconstruction as the
efficiency backtest), plans each day with the live settings and with the proposed
ones, and scores both plans under the live battery (`solver/backtest.py`,
`compare_settings_over_days`).

Only settings that change what the plan does even with the day already known can be
tested this way (see `solver/backtest.py`'s module docstring): battery efficiency,
wear costs, salvage value, SoC floor and ceiling, battery and grid power limits.
Risk aversion and forecast-source choices cannot, and are refused by name rather than
silently scored as "no difference".

Blocking (recorder reads, one LP per day per side): run it in an executor.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

try:
    from .. import price_intervals, report_helper
except ImportError:  # pragma: no cover - standalone/cron path
    import price_intervals  # type: ignore[no-redef]
    import report_helper  # type: ignore[no-redef]
try:
    from ..solver import backtest, elements
except ImportError:  # pragma: no cover - standalone/cron path
    from solver import backtest, elements  # type: ignore[no-redef]

#: Settings this backtest can measure honestly, and their defaults.
TESTABLE: dict[str, float] = {
    "solver_efficiency_percent": 90.0,
    "solver_charge_cost": 0.01,
    "solver_discharge_cost": 0.01,
    "solver_salvage_value": 0.15,
    "solver_battery_min_soc_percent": 5.0,
    "solver_battery_max_soc_percent": 100.0,
    "solver_max_charge_kw": 5.0,
    "solver_max_discharge_kw": 5.0,
    "solver_grid_max_import_kw": 20.0,
    "solver_grid_max_export_kw": 20.0,
}


def _sw():
    try:
        from .. import solver_writer
    except ImportError:  # pragma: no cover - standalone/cron path
        import solver_writer
    return solver_writer


def untestable(changes: dict) -> list[str]:
    """The proposed keys this backtest cannot measure (refused, not scored)."""
    return sorted(k for k in changes if k not in TESTABLE)


def _battery(cfg: dict, n: int) -> elements.BatteryConfig:
    sw = _sw()
    capacity = sw.resolve_effective_capacity_kwh(cfg)
    leg = float(
        np.sqrt(min(sw._cfg_num(cfg, "solver_efficiency_percent", 90.0), 99.9) / 100.0)
    )
    return elements.BatteryConfig(
        name="home",
        capacity_kwh=capacity,
        initial_soc_kwh=capacity
        * 0.5,  # same starting assumption as the efficiency backtest
        min_soc_kwh=capacity
        * sw._cfg_num(cfg, "solver_battery_min_soc_percent", 5.0)
        / 100.0,
        max_soc_kwh=capacity
        * sw._cfg_num(cfg, "solver_battery_max_soc_percent", 100.0)
        / 100.0,
        max_charge_kw=sw._cfg_num(cfg, "solver_max_charge_kw", 5.0),
        max_discharge_kw=sw._cfg_num(cfg, "solver_max_discharge_kw", 5.0),
        charge_efficiency=leg,
        discharge_efficiency=leg,
        charge_cost=sw._cfg_num(cfg, "solver_charge_cost", 0.01),
        discharge_cost=np.full(n, sw._cfg_num(cfg, "solver_discharge_cost", 0.01)),
        salvage_value=sw._cfg_num(cfg, "solver_salvage_value", 0.15),
    )


def _real_day(cfg: dict, day_start: datetime) -> dict | None:
    """One real, elapsed day's inputs, or None if its history is missing."""
    sw = _sw()
    solar_sensor = cfg.get("solver_solar_power_sensor")
    load_sensor = cfg.get("solver_whole_house_cross_check_sensor")
    day_end = day_start + timedelta(days=1)
    period_hours = sw.TIER2_PERIOD_HOURS
    n = round(24.0 / period_hours)
    grid_times = [day_start + timedelta(hours=i * period_hours) for i in range(n)]
    solar_hist = sw.fetch_entity_history_range(solar_sensor, day_start, day_end)
    load_hist = sw.fetch_entity_history_range(load_sensor, day_start, day_end)
    if not solar_hist or not load_hist:
        return None
    imp_hist = price_intervals.history_in_dollars(
        cfg["solver_import_price_sensor"],
        sw.fetch_entity_history_range(
            cfg["solver_import_price_sensor"], day_start, day_end
        ),
    )
    exp_hist = price_intervals.history_in_dollars(
        cfg["solver_export_price_sensor"],
        sw.fetch_entity_history_range(
            cfg["solver_export_price_sensor"], day_start, day_end
        ),
    )
    s_scale, l_scale = (
        sw._kw_scale_factor(solar_sensor),
        sw._kw_scale_factor(load_sensor),
    )
    solar_kw = np.array(
        [
            max(0.0, v * s_scale)
            for v in sw.resample_history_nearest(solar_hist, grid_times)
        ]
    )
    load_kw = np.array(
        [
            max(0.0, v * l_scale)
            for v in sw.resample_history_nearest(load_hist, grid_times)
        ]
    )
    import_price = np.array(
        [
            v + sw.import_fee_rate(cfg, sw._local(grid_times[i]).hour)
            for i, v in enumerate(
                sw.resample_history_nearest(
                    imp_hist, grid_times, default=0.20, backfill_first=True
                )
            )
        ]
    )
    export_price = np.array(
        sw.resample_history_nearest(
            exp_hist, grid_times, default=0.05, backfill_first=True
        )
    )
    return {
        "label": day_start.date().isoformat(),
        "periods": elements.PeriodGrid(
            hours=np.full(n, period_hours), start=grid_times[0]
        ),
        "grid": elements.GridConfig(
            import_price=import_price,
            export_price=export_price,
            import_limit_kw=sw._cfg_num(cfg, "solver_grid_max_import_kw", 20.0),
            export_limit_kw=sw._cfg_num(cfg, "solver_grid_max_export_kw", 20.0),
        ),
        "solar": elements.SolarConfig(forecast_kw=solar_kw),
        "load": elements.LoadConfig(name="whole_house", forecast_kw=load_kw),
    }


def compute_settings_change_backtest(
    cfg: dict, now: datetime, changes: dict, days: int = backtest.MIN_GATE_DAYS
) -> dict:
    """Plan the last `days` real days (ending yesterday) with the live settings and
    with `changes` applied, score both under the live battery, and return the
    comparison with its verdict. Untestable keys are refused (verdict "untestable")."""
    refused = untestable(changes)
    if refused:
        return {
            "verdict": "untestable",
            "untestable_settings": refused,
            "testable_settings": sorted(TESTABLE),
        }
    sw = _sw()
    if not cfg.get("solver_solar_power_sensor") or not cfg.get(
        "solver_whole_house_cross_check_sensor"
    ):
        return {
            "verdict": "not_enough_days",
            "reason": "solar or whole-house power sensor not configured",
        }
    proposed = {**cfg, **changes}
    today = sw._local(now).date()
    inputs = []
    for back in range(days, 0, -1):
        d = today - timedelta(days=back)
        day = _real_day(cfg, datetime(d.year, d.month, d.day, tzinfo=sw.LOCAL_TZ))
        if day is not None:
            inputs.append(day)
    n = (
        len(inputs[0]["periods"].hours)
        if inputs
        else round(24.0 / sw.TIER2_PERIOD_HOURS)
    )
    out = report_helper.run(
        backtest.compare_settings_over_days,
        days=inputs,
        live_battery=_battery(cfg, n),
        candidate_battery=_battery(proposed, n),
        candidate_grid_limits=(
            sw._cfg_num(proposed, "solver_grid_max_import_kw", 20.0),
            sw._cfg_num(proposed, "solver_grid_max_export_kw", 20.0),
        ),
        min_days=backtest.MIN_GATE_DAYS,
    )
    out["changes"] = {k: changes[k] for k in sorted(changes)}
    out["live"] = {k: sw._cfg_num(cfg, k, TESTABLE[k]) for k in sorted(changes)}
    out["days_requested"] = days
    out["days_without_history"] = days - len(inputs)
    out["scored_under"] = "live battery, real money"
    return out
