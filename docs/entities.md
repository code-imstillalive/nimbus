# Entities reference: Quality, Backtest, Counterfactual, Flex

Companion to `README.md` "What Nimbus publishes". Covers the sub-devices introduced in Family-A (v0.94.24, Quality/Backtest/Counterfactual) and Flex (v0.94.282-284, nimbus issue #496) and the flattened child sensors they expose. For per-load, whole-house rollup, and solver-plan entities, see the README.

Each sub-device is a HA device parented to the hub via `via_device`. The parent entity retains its full attribute payload for backwards compatibility; per-attribute flattened children are additive and let you graph, template, and script against first-class sensors without unpacking `state_attr`.

!!! note "Diagnostic sensors start disabled on a new install"
    A sensor in the **Diagnostic** category starts disabled on a new install,
    unless a Nimbus tab or card shows it. To use one, open it from
    the device page (Settings → Devices & services → Nimbus), choose
    **Settings**, and turn on **Enabled**. An install that already had these
    sensors keeps them as they were.

## Night record

`sensor.nimbus_night_record` compares what the plan said the night would do with what the meters say it did. The Solver tab shows it under **Performance**, with a chart of what made each of the last 14 nights better or worse. It changes nothing in the plan.

- **The night** comes from the plan: the longest run of hours in which the battery is discharging, or the sun gives less than the house uses and the battery isn't charging. The plan is kept as it stood when the night began.
- **State:** how far the night missed the plan, in kWh. Below zero, it ended worse than planned. It counts the battery level at the end and any buying the plan didn't foresee.
- **`causes_kwh`:** the starting level, the house, export, solar, and the battery and its losses. They always add up to the miss.
- **`balance`:** every kWh accounted for. `remainder_kwh` is what no reading explains: conversion between the battery and the meter, a load the house meter doesn't see, or two meters that disagree.
- **`battery`:** what 1 % of the battery really delivered (`kwh_per_point`), beside what your capacity, health and efficiency settings say (`kwh_per_point_planned`). If the two differ night after night, a setting is off.
- **`watch`:** compares the remainder with the last 14 nights. `check` is one unusual night, `alert` is two in a row the same way. It needs 7 nights first, and can't see a load much under 0.1 kW.
- **`second_opinion`:** where the Energy dashboard's counters differ from the meters by more than 3 %. Only reported, never used.
- **`tonight`:** how the coming night may really end, from about an hour before it begins. `level_low` and `level_high` are where the battery will end on 8 nights in 10, `buying` is whether it may have to buy (unlikely, possible, more likely than not), and `may_buy_kwh` is how much on 1 night in 10. It comes from this record's own last 30 misses and gets wider after rough nights, so it needs 14 recorded nights first. `track_record` is on how many of the last nights it held, and `range` keeps what was said about the night in the record.
- **`missing`:** readings the night couldn't be judged without. A sensor needs a state class (Home Assistant keeps statistics for it) to be read here.

It reads the Solver's battery level, battery power, solar power and whole-house sensors and the grid meter. Without a whole-house sensor the house is worked out from the others (`house_worked_out`), so there is no remainder to watch. 90 nights are kept; the last 14 are in `nights`.

## Price learning

`sensor.nimbus_price_learning` is what the prices Nimbus has learned to correct are worth here. The **Scorecard** tab shows it. Nothing is needed to start it, and no plan uses it until *Automatic* is on and your own days have proved it.

- **What it learns.** Every hour it keeps the price forecast the plan is about to use, whatever its source, and later what the price was. From the last two weeks it learns how much of a surprising price comes true, by how far ahead it was said, and which way the forecast leans at each time of day. The corrected price is the average of the two. The next hour is left alone, and nothing is said in the first three days.
- **How it is proved.** Each hour the plan is solved twice more in the background, for two batteries that don't exist: one on the forecast as it is, one on the corrected one. Both start each day (at 06:00) at your battery's real level and are played against your real house, sun and prices, with the same blocks, limits and settings. What a battery still holds at the end counts at the day's cheap price. Only your home battery is played; a car and the loads Nimbus plans do what the real plan has them do, the same for both.
- **State:** the mean a day over the last counted days (14, or your *Days of proof*), in your currency. Above zero: the corrected prices were cheaper. A day counts with 20 of its 24 hours played.
- **`status`:** `learning` (the first three days), `watching` (too few counted days), `proven` (they earned money, on at least twice as many days as they lost it, and would have without the two best), `unproven` (they earned, but not that clearly), `no_gain`, `off`, or `too_slow` (the plan itself takes 20 seconds or more, so the test is left out).
- **`better`**, **`same`**, **`worse`:** days of those counted; within 2 cents is the same. **`per_day_without_best_two`** says whether one or two days made the gain.
- **`using`:** whether the plan has the corrected prices now. **`automatic`:** whether it may.
- **`lessons`:** per side, `believe_percent` for the next hour, 1-3, 3-6, 6-12, 12-24 and over 24 hours ahead; `lean_cents` for each three hours of the day, 6 to 12 hours ahead; and `miss_cents`, the mean miss 12 to 24 hours ahead, as forecast and corrected.

It all runs by itself. The settings are on the **Scorecard** tab:

- **Automatic** (`switch.nimbus_solver_price_learning_live`, off by default). It can be switched on from the first day: the plan starts using the learned prices once they are proved, and stays with them while they earn. When the last days earn nothing, or lose on more days than they gain, or the last five all lose, the plan leaves them by itself, the test goes on, and it takes them up again once they are proved again. Nimbus sends a notification each time.
- **Days of proof** (`number.nimbus_solver_price_learning_days`, 14; from 10 to 30).
- **Price learning** (`switch.nimbus_solver_price_learning_enabled`, on by default). Off, nothing is learned, tested or used; what it knew is kept.

Changing your buy or sell price sensor starts it all again.

## Battery learned

`sensor.nimbus_battery_learned` is what 1 % of the battery really gives, learned from its own nights, beside what your capacity, health and efficiency settings say. The Solver tab shows it under **Performance**, with a chart of how far off it and your settings were on each of the last 14 nights. It is being tested: no plan uses it. **Battery learning** (`switch.nimbus_battery_learning_enabled`, on by default) switches it off; its card then says so.

- **State:** kWh the house and grid get out of 1 %, over the last nights. `kwh_per_point_low`, `_middle` and `_high` are the same below 20 %, from 20 to 50 % and above 50 %, because 1 % isn't worth the same everywhere. `kwh_per_point_planned` is your settings' figure.
- **`status`:** `shape` (three parts, from 14 nights), `one_number` (3 to 13 nights), `learning` (fewer), `no_history` (Home Assistant keeps no statistics for the sensors: they need a state class), `not_set_up` or `off`.
- **`test`:** the last nights, each predicted only from the nights before it, with the energy that really left the battery. `learned_error` and `settings_error` are how far each was off through the night, in points of battery level; `learned_closer` is on how many nights the learned one won. The settings are today's, also for nights before you changed them. `nine_in_ten_within` is how far the end of the night was off on nine nights in ten.
- **`battery_changed`:** the day the battery's size changed (a module added, or one failed). Only the nights since are used.
- **`arriving_share`:** of what leaves the battery, the share the house and grid receive. Without a whole-house or grid sensor it is unknown and taken as 1.

It reads Home Assistant's hourly long-term statistics, once a day after noon, so it can learn from nights before Nimbus was installed. Nights with readings that can't be true are left out.

## Nimbus Quality

Publishes the Efficiency Performance Ratio (EPR) and the cost decomposition behind it. Recomputed every solve tick.

| Entity | Unit | Meaning |
| --- | --- | --- |
| `sensor.nimbus_solver_quality_report` | % | Legacy parent. Full attribute dict; state equals `nimbus_quality_epr`. |
| `sensor.nimbus_quality_epr` | % | Efficiency Performance Ratio, the headline. Positive = capturing value vs baseline. |
| `sensor.nimbus_quality_j_ref` | currency | Reference 24h cost: what "do nothing" would have cost. |
| `sensor.nimbus_quality_j_ach` | currency | Achieved 24h cost: what Nimbus's plan actually cost. |
| `sensor.nimbus_quality_j_star` | currency | Oracle 24h cost: what a perfect-foresight plan would have cost. |
| `sensor.nimbus_quality_value_captured` | currency | `J_ref - J_ach`. Positive = Nimbus beats do-nothing. |
| `sensor.nimbus_quality_theoretical_maximum_yield` | currency | `J_ref - J_star`. Total spread between do-nothing and oracle. |
| `sensor.nimbus_quality_regret_dollars` | currency | `J_ach - J_star`. Canonical name for regret. |
| `sensor.nimbus_quality_tracking_fidelity` | (dimensionless 0..1) | Plan-vs-actual tracking ratio. **Reads 1.0 on every day and install today**: no generic commanded-dispatch signal exists, so the report sets commanded = actual ([#1465](https://github.com/code-imstillalive/nimbus/issues/1465)). It carries no information about dispatch quality. |
| `sensor.nimbus_quality_tracking_cost` | currency | Cost of deviation between commanded and actual dispatch. **Reads 0 today**, for the same reason as `tracking_fidelity`. |
| `sensor.nimbus_solver_quality_report` → `delivery_limits` | list | A battery limit the plan may not know (#2653): per SoC band and direction, the hours the home battery followed the plan but delivered clearly less than asked (2 or more hours, at least 0.5 kW and 15 % short), with `planned_max_kw` and `delivered_max_kw` and a plain `message`. Uses the recorded plan-now battery power as the command, so it is empty on an install whose dispatch does not follow the plan. |
| `sensor.nimbus_quality_achieved_energy_in_kwh` | kWh | Energy charged over the scored window. **Home battery only** — see the scope note below. |
| `sensor.nimbus_quality_achieved_energy_out_kwh` | kWh | Energy discharged over the scored window. **Home battery only** — see the scope note below. |
| `sensor.nimbus_quality_fleet_achieved_energy_in_kwh` | kWh | Energy charged across the **whole fleet** (home battery + every `battery_participant`). |
| `sensor.nimbus_quality_fleet_achieved_energy_out_kwh` | kWh | Energy discharged across the **whole fleet**. |

**Scope note — which figures are fleet-wide and which are not** (nimbus issue [#858](https://github.com/code-imstillalive/nimbus/issues/858)):

Everything else on this device — EPR, `j_ach`, `regret_dollars`, `value_captured`, `uplift_available`, and the SoC-discrepancy fields — is scored across the **whole fleet**: the home battery plus every configured `battery_participant` (EVs, additional packs).

The two `achieved_energy_*` sensors are the exception: they are **home-battery-only**. That is deliberate, not an oversight — their original purpose ([#532](https://github.com/code-imstillalive/nimbus/issues/532)) is letting you compare the energy that moved through your configured `solver_battery_power_sensor` against your configured `solver_battery_capacity_kwh`, to tell a recorder history gap from a sensor that covers more physical storage than the capacity figure describes. That comparison is inherently a home-battery question.

They were added when the scorer was effectively single-battery, so "home" and "fleet" were the same number. Once `battery_participant` support landed they silently diverged. Rather than redefine a field households already diagnose with, both scopes are now published side by side. **On an install with no participants configured the two pairs are equal by construction**, so nothing changed for single-battery installs.

The parent `sensor.nimbus_solver_quality_report` additionally carries `achieved_energy_by_battery`, a per-battery `{in_kwh, out_kwh}` breakdown keyed by battery name — useful on a fleet install for attributing throughput (or a bad reading) to a specific participant without a manual recorder pull. It is a dict, so it has no flattened child sensor.

**`energy_decomposition` — what the controller did differently** (nimbus issue [#1149](https://github.com/code-imstillalive/nimbus/issues/1149)):

The same parent sensor also carries `energy_decomposition`, four rows — `reference`, `achieved`, `oracle`, `achieved_minus_oracle` — each with `charge_kwh`, `discharge_kwh`, `grid_import_kwh`, `grid_export_kwh`. Also a dict, so also no flattened child.

`hourly_regret` answers *which hour cost money*. It cannot answer *what did the controller do differently*, and when the difference is one decision spread over several hours it actively obscures it — `hourly_regret_breakdown()`'s own docstring already warns the buckets can be large in both directions and cancel out.

A real day (19 Sep 2026, reference household): hourly regret ran −$6.17 at 11:00 against +$11.46 across 12:00–15:00 — a gross positive 3.1× the $3.65 net, with the single largest-magnitude hour being a *negative* one. Ranking the hours points at 14:00. The decomposition says it in one line instead: achieved charged 108.1 kWh against the oracle's 83.1 and imported 60.0 against 39.8, while evening discharge differed by only ~3.5 kWh. One over-charge during the flat-price midday window — not five separate hourly findings.

Before this, only the achieved side was derivable and only partly: the two `fleet_achieved_energy_*` figures above publish achieved charge and discharge, but there was no oracle counterpart and no grid figure for either trajectory, so the delta that explains a day could not be computed from this sensor at all. The achieved row reconciles with those two fields by construction (same arrays, same hours) rather than being a second, independently-derived answer.

Sign conventions match the hourly rows: `grid_import_kwh`/`grid_export_kwh` split one signed grid flow, and `charge_kwh`/`discharge_kwh` are summed per battery as magnitudes rather than taken from the fleet net — on a fleet where one battery charges while another discharges, netting is right for a grid identity and wrong for "how much energy moved". The `reference` row is the idle-battery baseline, so its battery figures are 0.0 by construction while its grid figures show what the house alone would have drawn.

**Identity math** (satisfied to rounding):

```
value_captured + uplift_available = theoretical_maximum_yield
J_ref - J_ach + J_ach - J_star   = J_ref - J_star
```

**Reliability: when the report does not stand behind its own EPR** (nimbus issues [#533](https://github.com/code-imstillalive/nimbus/issues/533), [#956](https://github.com/code-imstillalive/nimbus/issues/956), [#1089](https://github.com/code-imstillalive/nimbus/issues/1089), [#1162](https://github.com/code-imstillalive/nimbus/issues/1162)):

EPR is a ratio of reconstructed quantities, and the reconstruction can be wrong. Three independent signals gate it, and **a definite "no" from any one wins**:

| attribute | meaning |
| --- | --- |
| `epr_reliable` | `true` / `false` / `null`. `null` means the SoC half could not be computed at all — genuinely unknown, not fine. |
| `epr_reason` | Why, when it is not `true`. See values below. |
| `epr_denominator_reason` | #1089's: EPR's denominator is not a positive quantity, so the ratio is not a percentage of anything. Kept as its own field rather than folded into `epr_reason`, because a day can hit both and a reader needs to see both. |
| `soc_discrepancy_reliable` / `soc_discrepancy_reason` | Whether the reconstructed SoC trajectory agrees with the real SoC sensor, and why not. `disagreement` means it exceeded `number.nimbus_solver_soc_discrepancy_max_threshold_pct` or the mean equivalent; `out_of_range` means the reconstruction left `[0, 100]`. |
| `regret_reliable` | `false` when `regret_dollars < 0` — achieved priced out cheaper than perfect foresight, which is not a result but proof the comparison was invalid. |
| `meter_reconciliation` | #1465's: the achieved day's reconstructed grid import and export (`energy_decomposition.achieved`) checked against the grid meter the household already configured (Topology's switchboard grid meter, or the Forecaster's grid sensor). `status` is one of `agrees`, `disagrees`, `not_checked` (no meter configured), or `insufficient_coverage` (the meter has no fresh reading in more than 10 % of the day's periods). The record carries the metered and reconstructed kWh, both residuals, the sign it read the meter with, and the allowed difference. **Tolerance, declared in advance:** each direction may differ by 10 % of the metered import + export, and never less than 2 kWh. Only `disagrees` makes `epr_reliable` false; the other statuses are not evidence either way. |

`epr_reason` values:

| value | meaning |
| --- | --- |
| `null` | Nothing wrong (when `epr_reliable` is `true`). |
| `achieved_soc_unreliable:<verdict>` | The SoC comparison failed; `<verdict>` carries `soc_discrepancy_reason`'s own word so the two fields cannot disagree about one finding. |
| `achieved_soc_unverifiable` | The SoC comparison could not be made — no real SoC history. Distinct from the above on purpose: "we checked and it disagrees" is not "we could not check". |
| `oracle_beaten` | Negative regret with the achieved trajectory inside the LP's SoC envelope. |
| `oracle_beaten_achieved_outside_lp_soc_bounds` | Negative regret with the trajectory outside it — sensor or unit trouble rather than a modelling gap. |
| `grid_meter_disagrees` | The grid import and export the day was priced on do not match the grid meter (see `meter_reconciliation`). Set only when no stronger finding above already named the day. |

**The invariant**: `epr_reliable` not being `true` implies at least one of `epr_reason` / `epr_denominator_reason` is non-null. Before #1162 the SoC half could fire with every one of them reading `null`, so a household was told not to trust the number and given nothing to act on.

**`j_star_path_delta` and `regret_path_delta_share` — how much of the regret is a pricing disagreement** (nimbus issues [#1081](https://github.com/code-imstillalive/nimbus/issues/1081), [#1162](https://github.com/code-imstillalive/nimbus/issues/1162)):

`j_star` is the oracle LP's own objective; `j_star_evaluator` is that same plan repriced through the path `j_ach` takes. They differ because an LP objective carries terms an evaluator does not (soft-SoC penalties, slack, the bonus as a chosen variable). EPR and regret are computed from the **evaluator** figure, so the two are comparable.

`j_star_path_delta` is their difference, and it is exactly the amount the regret moved by that choice:

```
regret_evaluator - regret_raw
  = (j_ach - j_star_evaluator) - (j_ach - j_star)
  = j_star - j_star_evaluator
  = j_star_path_delta
```

`regret_path_delta_share` publishes that as a fraction of the published regret, clamped to `[0, 1]`, magnitudes on both sides (regret can be negative for an unrelated reason), and `0.0` when the paths agree. It is scale-free so one threshold reads the same on a $3 day and a $30 one.

Why it matters: on the reference household's 19 Sep, regret against the raw objective is $1.02 and the published regret is $3.65 — **72% of the headline is the two paths disagreeing about the oracle's own plan**, not the household having dispatched differently. On the dev install the same day reads 90%. A household reading "$3.65 of regret" without this would go looking for a dispatch mistake that is mostly not there.

**`configured_usable_capacity_kwh` — what the solver actually plans against** (nimbus issue [#1172](https://github.com/code-imstillalive/nimbus/issues/1172), [#1013](https://github.com/code-imstillalive/nimbus/issues/1013)):

| attribute | meaning |
| --- | --- |
| `configured_usable_capacity_kwh` | `solver_battery_capacity_kwh` **already derated** by `solver_battery_soh_percent`. Published because SoH was a dashboard dial read by nothing until it was wired up, so a household otherwise had no way to see what capacity the solver believed in. |

**Retracted in v0.94.412: `measured_usable_capacity_kwh`.** v0.94.407 published a
companion "measured" capacity — energy at the battery power sensor over the day's
largest monotonic SoC rise, divided by that rise — and v0.94.408 rendered it on the
Regret card as *"configured usable capacity is N kWh, X% above the M kWh this day's
own charge measures."* Both are gone.

That quotient is `capacity × sensor_error`, not capacity: it is only the pack's
capacity if the power sensor integrates to exactly the energy the pack moved, and
nothing in the calculation can separate the two factors. Checked on the reference
household against the BMS's own energy counter — an independent instrument rather
than another view of the same sensor:

```
combined_battery_charge   109.11 → 21.86 kWh  = −87.25 kWh
logger_battery_level_soc   91.10 → 18.20 %    = −72.90 points
battery power, integrated                     = −82.59 kWh

usable capacity from the BMS counter   87.25 / 0.729 = 119.7 kWh
configured (122.16 nameplate × 0.98 SoH)            = 119.72 kWh
```

The configured value was right to within **0.04 kWh**, while the power sensor accounted
for 82.59 kWh over the same window — a disagreement the retracted field booked entirely as
capacity, reading 113.3 kWh there and 109.4 kWh on a charge window, so the card told a
household with a correctly configured pack that it was ~9% too large.

**Corrected in v0.94.413:** this section previously called that a "5.3% sensor under-read".
The size and direction of the sensor/counter disagreement are **not established** — the BMS
counter re-estimates in discrete steps (9.13 kWh in 12 minutes near the pack floor, while
both power sensors saw a 1.79 kW mean), and excluding those steps the two agree to 1.4%.
This makes the retraction stronger, not weaker: a disagreement that is not a stable fraction
could never have been calibrated out. The four consecutive days that appeared to corroborate it were
four runs of the same method over the same sensor — which is not corroboration.

Measuring capacity needs an input reporting pack **energy** directly (a BMS charge
counter). Nimbus takes no such sensor in config, so it publishes no measurement
rather than a wrong one. `tests/test_1172_no_capacity_measurement_from_a_power_sensor.py`
pins that absence.

## Solar forecast

`sensor.nimbus_solar_forecast` exists while [Nimbus's own solar forecaster](solar-forecaster.md) is
switched on (Configure → Solar forecaster). Its state is the expected PV power now (kW; unknown if
no weather covers now); its `forecast` attribute runs about four days ahead (all three models to 120 hours) as `[{time, value, lower, upper}]` (p50, p10, p90), the
shape every Solver reader understands, with `days`, `arrays`, `score` and `status` beside it.
`weather` is the Solar Lab card's weather strip: one entry per 3-hour ECMWF interval, day and night,
`{time, cloud, low_cloud, rain, shower, cape, temperature, sun_up, sky}` (cloud in %, rain and
shower rain in mm/h, CAPE in J/kg, temperature in °C, `sky` the picture shown). The large
attributes are not recorded.

`sensor.nimbus_solar_forecast_today`, `sensor.nimbus_solar_forecast_today_remaining` and
`sensor.nimbus_solar_forecast_tomorrow` give the same forecast as energy (kWh, p50; `p10` and
`p90` beside it): today's total (made so far plus the rest), the rest of today, and tomorrow. The
forecast can also be the solar forecast line on Home Assistant's Energy dashboard: expected Wh
per hour, with today's earlier hours kept as they were forecast. Home Assistant's Energy settings
list only service-type integrations as forecasts, and Nimbus is a hub, so you choose the solar
source under Configure → Solar forecaster → *Show it in the Energy dashboard for*; Nimbus adds
itself there and puts itself back whenever the Energy settings are saved without it (a Repair
says so if that solar source is deleted).

`weather.nimbus_weather` is the same ECMWF weather as a standard Home Assistant weather entity,
also only while the solar forecaster is on: condition, temperature and cloud now (unavailable
until the first weather arrives); `get_forecasts` gives `hourly` (one per 3-hour ECMWF interval,
rain in mm for the interval) and `daily` (per local day: its worst daytime condition, highest and
lowest temperature, rain in mm, average cloud). Its attributes add `rain_rate` and `shower_rate`
(mm/h) and `storm_energy` (CAPE, J/kg) now. Conditions: `sunny`, `clear-night`, `partlycloudy`,
`cloudy`, `rainy`, `pouring`, `lightning-rainy` (thunderstorms: CAPE of 800 J/kg or more with
shower rain).

## Load forecasts and the weather

A hot day makes most homes use more that evening, and a cold night does the same where the heating is electric. Each load's forecast learns this from the load's own history and the hub's **Temperature sensor**, then follows the temperature forecast ahead. When a heatwave breaks, the forecast comes down the same day.

Nothing is configured. Where cooling and heating start, how much each degree costs at each part of the day, and how many hours the building stays warm or cold are all learned, over a range that covers cold and tropical climates. A load that doesn't follow the weather (a pool pump, gas heating) learns nothing and keeps its forecast as it was. It is used only on a load whose days really rise and fall with the weather, and it stops when it makes the last two weeks clearly harder to forecast, for example after an air conditioner is removed.

It needs a temperature sensor, in °C or °F, and about nine days of history for both it and the load. Beyond the days Home Assistant keeps its readings (10 unless you changed it), it learns from the hourly averages Home Assistant keeps for good, when the sensors have them (`state_class: measurement`). Without a temperature forecast, the hours ahead take yesterday's temperatures. A weather service forecasts for its own spot, so its usual difference from your sensor is learned and added.

A load's power forecast sensor shows what was learned, under `pattern` and then `weather`:

| Attribute | What it is |
|---|---|
| `state` | `on`; `off` (switched off, or no temperature sensor); `not_better` (it would not have helped lately, or there is too little history to tell); `no_effect` (this load doesn't follow the weather); `too_little_temperature` |
| `cooling_from_c`, `heating_from_c` | the temperature past which it starts |
| `cooling_kw_per_c`, `heating_kw_per_c` | kW for each degree past that: at night (02:00 to 08:00), by day (to 16:00), in the afternoon (to 19:00) and in the evening (to 02:00), in local time |
| `cooling_hours_remembered`, `heating_hours_remembered` | how many hours of temperature count |
| `next_24h_kwh` | how much of the next 24 hours' forecast is the weather's |

`switch.nimbus_load_weather_enabled` (Solver tab, **Features**, **Load follows weather**) turns it off for every load.

## Load forecast totals

Each load's power forecast (`sensor.nimbus_<load>_power_forecast`, and each
Power Signal's) also says what its forecast adds up to:

| attribute | meaning |
|---|---|
| `energy_next_24h_kwh` | kWh forecast from now to 24 hours ahead |
| `energy_forecast_kwh` | kWh over the whole published forecast from now |
| `peak_next_24h_kw` | the highest forecast point in the next 24 hours |
| `peak_next_24h_at` | when that peak is |

They read the forecast the way the Solver does: each point holds until the
next, the past does not count, and a point with no value is skipped, never
read as zero. Temperature and humidity forecasts do not carry them.

### Loads that run in bursts

A load that sits near zero and runs in clear blocks, such as an air conditioner, learns how long its runs usually last. Its power forecast carries `run_profile`:

| key | meaning |
|---|---|
| `running_at_kw` | the draw above which it counts as running, halfway between its off and on levels |
| `runs` | how many past runs it learned from |
| `median_hours` | the middle run length |
| `longest_hours` | the longest run |

While it runs, the forecast follows the learned model until the run reaches its usual length, then its usual pattern. The usual length is the middle length of the past runs longer than this one has lasted so far. A run longer than all of them is given a quarter-hour more, and with too little history a run is given 2 hours. Once it switches off, the forecast is its usual pattern straight away, not a run that's still going. A load with a *Running above* threshold set, a seasonal-anchor forecast or a signed signal keeps its own rule instead. It is learned at each retrain, so a new install or a newly added load needs one first.

## Attribute history: the parent sensors store none

**`state_attr()` works live, but returns nothing for any past timestamp** on the large parent sensors (`sensor.nimbus_solver_battery_forecast`, `sensor.nimbus_health_report`). If you are writing a template, automation, or chart that looks back in time, read the flattened child sensors instead — they are ordinary sensors with ordinary history and long-term statistics.

Why (nimbus issue [#849](https://github.com/code-imstillalive/nimbus/issues/849)): Home Assistant's recorder refuses to store attributes for a state whose attribute payload exceeds 16 KB, and it evaluates that size against the **full** payload *before* `_unrecorded_attributes` filtering removes the big arrays. On the reference household `sensor.nimbus_solver_battery_forecast` measures ~307 KB in total (`forecast` 280 KB, `batteries` 24 KB), so although only ~3 KB would actually be written, the whole attribute set is dropped — every historical state records `attributes: {}`.

This is why issues [#59](https://github.com/code-imstillalive/nimbus/issues/59) / [#99](https://github.com/code-imstillalive/nimbus/issues/99) / [#625](https://github.com/code-imstillalive/nimbus/issues/625) each closed as fixed while the recorder warnings kept firing: adding `_unrecorded_attributes` correctly stopped the bulk data being *written*, but never brought the *measured* payload under the gate.

**What this does and doesn't cost you.** Every numeric and short-string field that is worth tracking over time now has its own child sensor with real history — including `sensor.nimbus_solver_lp_status` and `sensor.nimbus_solver_binding_constraint_now`, so "was the solver infeasible overnight" and "what was binding at 03:00" are both answerable. `sensor.nimbus_solver_lp_status` also carries `solved_at`, the time of the latest solve, which moves on every solve even while the status stays `optimal` (live only, not recorded). What has no history, and cannot have: the dict-valued attributes (`solve_diagnostics`, `load_forecast_warnings`, `cost_band_24h`), the list `binding_constraints_now` (every limit that carries a shadow price right now, with the battery it belongs to; its single-figure companions `binding_constraint_now`, `binding_constraint_shadow_price`, `energy_shadow_price_now` and `p2p_volume_cap_shadow_price` are child sensors with history; see the [setup guide](setup-guide.md)) and `load_forecast_source_used`, which measures ~762 characters against Home Assistant's own 255-character limit on a sensor state. Those are live-only by nature.

## Nimbus Backtest

Publishes the results of the offline reference-benchmark harness (`tests/run_reference_benchmark.py`, added in v0.94.24).

| Entity | Unit | Meaning |
| --- | --- | --- |
| `sensor.nimbus_efficiency_backtest` | (ratio) | Legacy parent. Headline efficiency vs reference. |
| `sensor.nimbus_backtest_configured_efficiency_percent` | % | Configured round-trip efficiency used in the backtest. |
| `sensor.nimbus_backtest_best_candidate_cost` | currency | Lowest 24h cost across candidate parameter sweeps. |
| `sensor.nimbus_backtest_worst_candidate_cost` | currency | Highest 24h cost across candidate parameter sweeps. |

Negative cost = net export revenue.

## Nimbus Counterfactual

Publishes what Nimbus's plan would have produced against what the plant actually did. Useful for detecting plant-side deviation from plan (charger overrides, capacity clamps, sign errors).

| Entity | Unit | Meaning |
| --- | --- | --- |
| `sensor.nimbus_counterfactual_soc` | % | Legacy parent. Same as `nimbus_only_soc_close_pct`. |
| `sensor.nimbus_counterfactual_real_soc_anchor_pct` | % | SoC at the start of the counterfactual window (typically 24h ago). |
| `sensor.nimbus_counterfactual_real_soc_close_pct` | % | SoC actually reached by close. |
| `sensor.nimbus_counterfactual_nimbus_only_soc_close_pct` | % | SoC Nimbus's plan would have closed at. |

Delta between real and nimbus-only close = plant-side deviation from plan.

## Nimbus Flex

Publishes what the LP's own HiGHS ranging already knows about headroom, plus a daily flex report -- both from nimbus issue #496 (Signals 7/7 of #489), Mark Purcell-authorized 2026-09-09. Two families on the same sub-device, shipped separately: live period-0 signals (v0.94.282/283) and the daily report (v0.94.284).

Live signals are gated behind `switch.nimbus_solver_flex_signals_enabled` (off by default -- ranging adds real solve overhead, see that switch's own const.py comment). All-`unknown` when the switch is off; that's expected, not a bug.

| Entity | Unit | Meaning |
| --- | --- | --- |
| `sensor.nimbus_flex_signals` | kW | Legacy parent. State mirrors `flex_available_up_kw`; attributes also carry `battery_signals`/`load_signals` (per-participant JSON lists, variable length). |
| `sensor.nimbus_flex_flex_available_up_kw` | kW | Upward flexibility available right now (plan-consistent, from ranging). |
| `sensor.nimbus_flex_flex_available_down_kw` | kW | Downward flexibility available right now. |
| `sensor.nimbus_flex_grid_import_headroom_kw` | kW | How much more import the current period could absorb at the same marginal price. |
| `sensor.nimbus_flex_grid_import_headroom_kwh` | kWh | Same, as energy over the period. |
| `sensor.nimbus_flex_grid_export_headroom_kw` | kW | How much more export the current period could absorb at the same marginal price. |
| `sensor.nimbus_flex_grid_export_headroom_kwh` | kWh | Same, as energy over the period. |
| `sensor.nimbus_flex_forced_import_cost` | currency/kWh | Reduced cost of forcing one more kWh of import right now. |
| `sensor.nimbus_flex_forced_export_cost` | currency/kWh | Reduced cost of forcing one more kWh of export right now. |
| `sensor.nimbus_flex_load_headroom_up_kwh` | kWh | Switchboard-level headroom to absorb more load at the same λ(t), from `power_balance_t` row ranging. |
| `sensor.nimbus_flex_load_headroom_down_kwh` | kWh | Switchboard-level headroom to shed load at the same λ(t). |

The daily report runs once per day for "yesterday" (same convention as `compute_daily_quality_report()`), independent of whether the live-signals switch is currently on.

| Entity | Unit | Meaning |
| --- | --- | --- |
| `sensor.nimbus_flex_report` | kW | Legacy parent. Attributes also carry `latest_date` and `price_response_curve` (a variable-length list of `{price_band_low, price_band_high, mean_net_import_kw, n_samples}`, not flattened -- same reasoning as `battery_signals`/`load_signals` above). |
| `sensor.nimbus_flex_offered_up_kwh` | kWh | `Σ flex_available_up_kw·dt` for the scored day. `null` (not `0`) on a day the live-signals switch was off -- there's genuinely no offered data to report, not zero flex. |
| `sensor.nimbus_flex_offered_down_kwh` | kWh | Same, downward. |
| `sensor.nimbus_flex_realised_up_kwh` | kWh | What the day's real measured battery charge/discharge actually moved, upward direction. |
| `sensor.nimbus_flex_realised_down_kwh` | kWh | Same, downward direction. |
| `sensor.nimbus_flex_envelope_curtailment_kwh` | kWh | `Σ max(0, solar - load - export_limit)·dt` for the day, using the real configured `solver_grid_max_export_kw` (never a hardcoded default). |

## Sub-device structure

Each family is registered by three artefacts in `custom_components/nimbus_load/sensor_flattened.py`:

- Spec dictionary: `FLATTENED_ATTRS_QUALITY`, `FLATTENED_ATTRS_BACKTEST`, `FLATTENED_ATTRS_COUNTERFACTUAL`, `FLATTENED_ATTRS_FLEX`, `FLATTENED_ATTRS_FLEX_REPORT`
- Factory: `create_flattened_entities_quality/backtest/counterfactual/flex/flex_report`
- Dispatch handler: `dispatch_to_flattened_quality/backtest/counterfactual/flex/flex_report`

Flex and Flex Report are a genuine sibling pairing -- both use `entity_id_prefix="nimbus_flex"` and the SAME `device_identifier=(DOMAIN, f"{entry.entry_id}_flex")`, i.e. one "Nimbus Flex" device with two families of children, not two devices.

Children inherit `_FlattenedAttributeSensorSubDevice`, which sets a DeviceInfo whose `via_device` points at the hub `entry.entry_id`.

## Resolved warnings (#283)

[#283](https://github.com/code-imstillalive/nimbus/issues/283) tracked three defects in this family. **All three are fixed**, and that issue closed on 2026-08-29. Until 2026-09-15 this section still described them as live — telling a reader to expect warnings at HA restart that no longer fire, and framing shipped work as a pending follow-up PR.

- **`state_class='measurement'` mismatches at HA restart** — fixed. No spec in `sensor_flattened.py` pairs a `MONETARY` or `ENERGY` device class with a state class any more: 81 of the 107 specs set `device_class=None` explicitly, each with a comment citing this issue, and the only device classes left are `POWER` (19), `BATTERY` (4) and `DURATION` (3) — all of which HA accepts alongside `MEASUREMENT`. The three `MONETARY` sensors in `sensor.py` deliberately carry no `state_class` at all.
- **Duplicate `uplift_available` == `regret_dollars`** — fixed. The flattened child was removed; `regret_dollars` is the canonical entity. `uplift_available` remains an **attribute** on `sensor.nimbus_solver_quality_report` (and on `epr.py`'s own report) for the `value_captured + uplift_available = theoretical_maximum_yield` identity above. This file's own table listed it as a real entity until 2026-09-15.
- **`tracking_fidelity` unit-vs-value** — fixed. Its spec's `unit_of_measurement` is `None`; the value is the dimensionless 0..1 ratio the table above already describes.

Kept as a record rather than deleted, because the shape is worth remembering: a spec table that is easy to get subtly wrong, producing warnings that only surface at restart. `tests/test_entities_doc_references_exist.py` now checks this file's entity names **and units** against the real specs, so the table cannot drift from them again silently.
