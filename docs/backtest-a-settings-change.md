# Backtest a settings change before you make it

Before changing a Solver setting, test it on your own real days (#2655, after the
golden rules' rule that a tuning change is tested on at least 14 real days and must
beat the live settings in total cost).

## How

Developer tools -> Actions -> **Nimbus: Backtest a settings change**
(`nimbus_load.backtest_settings_change`), with the proposed setting(s), for example:

```yaml
action: nimbus_load.backtest_settings_change
data:
  changes:
    solver_discharge_cost: 0.05
  days: 14
```

It changes nothing. It returns:

- `verdict`: `beats` (the change is cheaper in total over at least 14 scored days),
  `does_not_beat`, `not_enough_days`, or `untestable`;
- `live_total_cost` and `candidate_total_cost`, and the difference;
- `days_candidate_cheaper`, and every day's costs, so you can see whether a gain is
  broad or one lucky day;
- `live_throughput_kwh` and `candidate_throughput_kwh`: how much energy the battery
  would have moved. A change can earn more money by cycling harder; that trade is
  yours to weigh.

## How it judges

Each of the last N days (ending yesterday) is rebuilt from your history (solar, house
load, import and export prices) and planned twice, with your live settings and with
the proposed ones. Both plans are judged in **real money**: the grid exchange at the
real prices, the battery's losses at your live efficiency, wear priced at zero, and
the energy left at the end of the day valued at your live salvage value, the same
for both. (Judged in your live settings' own costs instead, the live settings would
win by construction.)

## What it can test

Battery efficiency (`solver_efficiency_percent`), wear costs (`solver_charge_cost`,
`solver_discharge_cost`), salvage value (`solver_salvage_value`), SoC floor and ceiling
(`solver_battery_min_soc_percent`, `solver_battery_max_soc_percent`), battery power
(`solver_max_charge_kw`, `solver_max_discharge_kw`) and grid limits
(`solver_grid_max_import_kw`, `solver_grid_max_export_kw`).

Anything else is refused with `verdict: untestable` and named. Risk-aversion dials and
forecast-source choices only matter under forecast uncertainty, and each day here is
replayed with what actually happened, so this method cannot see them.

## Limits

Each day is planned with perfect knowledge of that day, starting at 50 % SoC; the
home battery only. It answers "would this setting have done better on my days", not
"how will it do with tomorrow's forecast". Keep the result with the change: the
[settings history](settings-history.md) records when it was made.
