# Exception register: where behaviour is decided outside the LP

Golden rule 4 (Forgejo nimbus-issues #22): *the plan is the coordinator.* Mark Purcell's audit of `main` (6 Dec 2026, step 3 of his order of work) asked for every place behaviour is patched outside the LP to be listed in one place, with its reason, before any is retired.

This is that list, read from `main` at 3ad711a9 (0.131.0). Each entry says:
- where it lives;
- what it does;
- why it was added, as the code records it;
- what could replace it inside the LP, or why it should stay.

Nothing here changes behaviour. Retiring an entry is its own PR, with a fail-first test and a golden move explained.

**Out of scope:** inputs shaped before the solve, which the LP then honours as constraints or prices. These include the charge taper (`charge_taper_curve`), the spike-night block floor and ceiling (`spike_night_block_floor`, `spike_export_ceiling`) and the fixed-export cap at the export limit (`cap_fixed_export_at_limit`). They're part of the plan, not exceptions to it.

## A. Pinned re-solves (a second solve with period 0 fixed, after the free solve)

| # | Where | What it does | Why (as recorded) | In the LP instead | Lean |
|---|---|---|---|---|---|
| A1 | `solver_plan.period0_direction_hysteresis` (#1654 option A) | Re-solves with period 0 pinned to the previous mode's kW. Keeps it when switching gains less than the Direction Change Margin over the switch's dwell (up to 15 min). Outcomes: `same_mode`, `kept`, `switched`, `blocked`, `export_floor`, `grid_charge`, `kept_switch_cap`. | LP degeneracy made period 0 flip charge/idle every few minutes for under a cent; each flip is a real mode change at the inverter. | A switching cost on the change of period-0 mode against the dispatched mode (a binary per mode, priced at the margin), with the dwell as a minimum-up-time constraint. | Retire. Mark (on #19): "Remove the LP pin in its own PR, replacing it with a minimum time on the published mode plus the 6-an-hour cap." |
| A1a | `_sells_below_floor_instead` (inside A1) | Refuses a keep that would export more than the free plan below the export floor. | A kept discharge exported surplus solar at 0 c. | Falls away with A1. | Retire with A1. |
| A1b | `_charges_from_grid_instead` (inside A1) | Refuses a keep that would charge from the grid more than the free plan. | A kept charge, planned on an earlier solar reading, bought the shortfall. | Falls away with A1. | Retire with A1. |
| A1c | `_surplus_charge_pin` (inside A1) | Keeps the previous charge cut to what the surplus carries. | At midday A1a and A1b alternated charge and idle every few minutes. | Falls away with A1. | Retire with A1. |
| A2 | `solver_plan.period0_hold_check` (#1654 step 1, record-only) | When the plan holds the battery while the house imports, re-solves with the battery covering that import for the hold's length. Records whether the Hold pays (`period0_hold_check`). | 16 Oct and 2 Dec: Holds that cost more than letting the battery serve the house. | Price what a Hold costs (the import it causes) in the LP, so a Hold is only chosen when it pays. | Keep record-only for its week, then decide on the numbers (`hold_check_daily_counts`). |
| A3 | `solver_plan.period0_crossing_delta` | Re-solves pinned at the previous kW only to measure what a crossing costs, and logs it. Changes nothing published. | #1417: measuring degeneracy. | Not a behaviour; a diagnostic. | Keep (Mark: "The #1417 debug re-solve can stay"). |
| A4 | `solver/lp.py` `_best_pinned_tie_break` (the #696 primary/secondary objective) | After the MIP, pins the binaries and minimises a secondary objective without making the primary (money) worse. | #696: a real primary/secondary objective; the secondary chooses among plans of equal cost. | It is in the solver, but it's a second objective: a lexicographic step rather than one money objective. | Keep for now; list under rule 1 (one money objective) as a known second stage. |

## B. Post-solve rewrites (the published plan is changed after the solve)

| # | Where | What it does | Why (as recorded) | In the LP instead | Lean |
|---|---|---|---|---|---|
| B1 | `solver_plan.run_stochastic_dispatch` | When the stochastic switch is on and the two-stage solve is at least as safe and in budget, publishes its plan instead. | Hedge solar/price uncertainty. | It is an LP of its own; the exception is choosing between two plans after the fact. | Keep as is: off by default, and the choice rule is explicit. |
| B2 | `solver_publish.resolve_fixed_export_charge_clamp` | Inside a committed P2P export, rewrites the published charge, net battery and grid import when the plan charged battery 0 against the window's ceiling. | #923: a backstop; the LP bounds battery 0's charge to 0 in a committed window, so a violation is a numerical leftover. | Already a constraint in the LP; this only cleans its tolerance. | Keep. Check it logs when it fires: firing means the LP and the backstop disagree. |
| B3 | `solver_publish._steady_solar_charge` | For `SOLAR_CHARGE_GRACE_S` (300 s) after a solar charge, publishes idle with up to `SOLAR_CHARGE_GRACE_KW` (2 kW) of grid import as solar charge, not hold. | #2138 (28 Oct): with solar near the house load, period 0 alternated each minute between solar charge and hold; the dispatcher switched modes about ten times in 13 minutes. | Already inside the published mode: since 0.131.0, period 0's `dispatch_mode` is set after this runs, so a steadied solar charge publishes `self_consume`, not `hold`. Retiring it would change the mode. Its place in the LP is A1's replacement (a switching cost and dwell). | Keep until A1's replacement lands; retire with it. |

## C. Publish-time flags that tell the dispatcher to deviate from the plan's kW

| # | Where | What it does | Why (as recorded) | In the LP instead | Lean |
|---|---|---|---|---|---|
| C1 | `solver_publish._dispatch_hold` (`dispatch_hold`) | Battery idle while the grid flows: hold, don't self-consume. | 16 Oct: Self-Consume served the house from the battery against the plan. | Covered by `dispatch_mode` = `hold`. | The blueprint (0.131.0) follows `dispatch_mode`; this flag is read only for a plan that carries no `dispatch_mode`. Retiring it removes a published entity users' own automations may read: Mark's call, with notice first. |
| C2 | `solver_publish._dispatch_solar_charge` (`dispatch_solar_charge`) | A solar-only charge is sent as Self-Consume, not a forced charge. | #2066 (26 Oct): a forced charge bought the shortfall when the sun fell short. | Covered by `dispatch_mode` = `self_consume`. | Retire with C1. |
| C3 | `solver_publish._dispatch_solar_export` | A mostly-solar export with a small discharge is sent as Self-Consume. | A forced discharge chased a planned export the sun was already making. | Covered by `dispatch_mode`. | Retire with C1. |
| C4 | `solver_publish.absorb_surplus` | Lets the inverter soak up all spare solar (Self-Consume) instead of charging at the plan's kW, when the export price is under the floor. | 20 Oct: the plan planned on the lower risk-adjusted solar; the rest was exported below the floor. | Price held-back solar and plan on the expected solar (curtailment step 1, #2762), so the plan itself charges it. | Retire after curtailment step 1 has run on real days. |

## D. Dispatcher (blueprint) overrides

`blueprints/automation/nimbus/battery_dispatch.yaml`.

| # | Input | What it does | Why (as recorded) | In the LP instead | Lean |
|---|---|---|---|---|---|
| D1 | Minimum dwell; Reversal that skips the dwell | Stays in a mode at least N minutes unless a large reversal. | Inverters mind frequent mode changes. | The plan's own switching cost and dwell (A1's replacement), so the plan never asks for a switch it would undo. | Keep in the follower as a safety backstop even after (rule 13). |
| D2 | Soak up spare solar | Follows C4. | As C4. | As C4. | Retire with C4. |
| D3 | Discharge setpoint correction (%) | Scales the sent discharge. | An inverter delivering about 4.5 % short. | Not a plan matter: device calibration. | Keep; it belongs to the device, not the plan. |
| D4 | Export bias (kW) | Adds kW while the plan exports. | A steady shortfall at the grid meter. | Same as D3. | Keep. |
| D5 | Zero-export offset | Adds a little while the plan exports 0.5 kW or less (grid-export mode). | A sell-power inverter that imports a little when asked for 0. | Same as D3. | Keep. |
| D6 | Deadband (0.05 kW) | A plan within this of 0 counts as idle. | Noise around 0. | Still used: for `export` / `import` the blueprint picks Discharge or Charge from the kW's sign against it. | Keep while the follower reads the kW's sign; retire if the mode ever names the direction itself. |
| D7 | Re-send the mode command | Re-sends the same mode every N minutes. | A missed command at the inverter. | Not a plan matter. | Keep (rule 13). |

## E. Live guards (decide from the meter at dispatch time, not from the plan)

| # | Where | What it does | Why (as recorded) | In the LP instead | Lean |
|---|---|---|---|---|---|
| E1 | `site_limit.allowed_charge_kw` → blueprint "Nimbus allowed charge" | Caps the charge so the live grid import stays under the site's limit. | #2257, 4 Nov: the supply tripped with loads Nimbus doesn't forecast. | Can't be: it reacts to loads the plan doesn't know. | Keep. Export side to follow (#2257). |
| E2 | Spike override (`prices.resolve_price_spike_override`) | On a live price spike, period 0's discharge becomes a floor at the override's kW. | #694: forecasts miss 5-minute spikes. | It enters the LP as a period-0 constraint from a live price; the exception is the trigger, not the plan. | Keep; review under rule 2 (prices, not the clock). |
| E3 | `solver_dispatch/guard.apply_commanded_state_guard` | Controllable loads: on/off from period-0 power, debounced; sent as soon as a device is set. | #484/#534: relay chatter. | The debounce could be a minimum on/off time in the LP. | Mark's audit, rule 11: add an arm switch for controllable loads. |

## Summary

- **To retire into the plan:** A1 (with A1a-c) and B3 together, when A1 gets the switching cost and dwell that Mark described; C4 and D2 after curtailment step 1. C1-C3 are already unused when a plan carries `dispatch_mode`; removing them is Mark's call (published entities).
- **Kept for now, with a way out:** D6 (the deadband on the kW's sign).
- **To decide on numbers:** A2 (its record-only week).
- **To keep, with the reason stated:** A3, A4, B1, B2, D1, D3-D5, D7, E1-E3. Each either reacts to something the plan can't know (the live meter, a device's calibration) or is a diagnostic or a backstop.

Every new exception added to the code belongs in this table in the same PR.
