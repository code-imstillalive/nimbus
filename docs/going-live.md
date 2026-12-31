# Going live: letting Nimbus drive your battery

Nimbus **plans**; it never commands your inverter by itself. Out of the box it
is in shadow: it publishes a plan every minute or so, scores itself against
what really happened, and changes nothing. Going live means adding one Home
Assistant automation that reads the plan and sends your inverter the matching
command. That step is deliberately yours, because it is specific to your
hardware and it moves real money.

This page takes you from shadow to live, safely. It comes with a ready-made
automation **blueprint** you can import, so you only supply the parts that are
specific to your inverter.

Read it through once before you start. Take each step in order, and do not
skip the observation days.

## Quick start

If you have done this kind of thing before, here is the whole job:

1. **Watch** Nimbus's plan for a few days with the dry-run switch on ([step 1](#step-1-watch-it-in-shadow-at-least-a-few-days)).
2. **Write** your inverter's actions and test each by hand ([step 2](#step-2-build-your-inverters-actions)).
3. **Create** two helpers: an arm switch and a mode text ([step 3](#step-3-create-two-helpers)).
4. **Import** the blueprint and fill it in ([step 4](#step-4-import-the-blueprint-and-create-the-automation)).
5. **Test the stop**, then arm it and watch for an hour ([step 5](#step-5-the-first-supervised-trial)).

Everything below explains each step, what keeps you safe, and what to do when
something looks wrong.

## What you need before you start

- **An inverter Home Assistant can command.** Your inverter's integration must
  let you switch its mode (forced charge, forced discharge, self-consumption)
  and set a power, from Home Assistant, usually over a local connection such
  as Modbus. If you can only *read* your inverter, Nimbus can plan but not
  drive it.
- **Nimbus solving properly.** `sensor.nimbus_solver_battery_forecast` shows a
  number and its `status` attribute reads `optimal`.
- **Your battery's real numbers** on the Solver tab: capacity, maximum charge
  and discharge power, and minimum charge. The plan is only as good as these.
- **About an hour** for the first supervised trial, at a time you can watch the
  battery and the grid meter.
- **If your inverters are ever held back** (an export limit, or a full battery
  at a negative price), two settings on the Forecaster's Settings step tell
  Nimbus, and they are read by different forecasters:
  - **Measured curtailment signal**, for the solar forecaster: an on/off entity
    that is on while the inverters are held back now, or a numeric export or
    output limit in percent. Those minutes then don't read as cloud.
  - **Curtailment switch**, for the load forecaster: on while the inverter is
    curtailing, optionally with a forward `forecast`. It only matters for a
    load run to soak up otherwise-curtailed solar, such as a pool heater.

## The words used on this page

| Word | Means |
|---|---|
| **Charge / Discharge** | The inverter forced to charge or discharge the battery at a set power, whatever the house is doing. |
| **Self-Consume** | The inverter's own everyday mode: solar feeds the house first, spare solar goes into the battery, and the battery covers the house when there is no sun. |
| **Hold** | The battery kept idle while the grid supplies the house, to save the battery's charge for later (only if your inverter can do this). |
| **Fallback** | What the inverter does whenever Nimbus is not in control. Normally Self-Consume. |
| **Armed** | Your arm switch is on, so the plan may move the battery. |
| **Deadband** | A small band around 0 kW (±0.05 kW) treated as "idle", so tiny plan values don't send commands. |
| **Dwell** | The minimum time (3 minutes) the battery stays in one mode before it may switch to another. |

## How it fits together

```
 Nimbus (plans)                    Your automation (acts)            Your inverter
 sensor.nimbus_solver_     ──►     reads the plan every minute  ──►  Charge / Discharge /
 battery_forecast                  checks it is safe to follow       Self-Consume / Hold
 (kW, + discharge, − charge)       runs YOUR actions for the mode    at the planned kW
                                   gated by YOUR arm switch
```

| Part | Who owns it | What it does |
|---|---|---|
| The plan | Nimbus | What the battery should do now, and for the next days |
| The arm switch | You (an `input_boolean` helper) | The single on/off for "Nimbus may move my battery" |
| The dispatch automation | You (from the blueprint) | Turns the plan into your inverter's commands, only while armed |
| The inverter actions | You | The actual service calls or scripts your inverter integration needs |
| The fallback | You | What the inverter does whenever Nimbus is not in control |

## What Nimbus publishes for you to act on

| Entity / attribute | Meaning |
|---|---|
| `sensor.nimbus_solver_battery_forecast` (state) | Planned battery power **now**, in kW, AC side. **Positive = discharge, negative = charge**, 0 = idle. |
| … attribute `home_battery_kw` | The **home battery's own** planned power now, same sign. With a car or second battery added as a Battery Participant, the state above is every battery together and this is the house inverter's share; with no participant the two are equal. The blueprint follows this one. |
| … attribute `status` | `optimal` when the plan solved properly. Anything else: do not follow it. |
| … attribute `generated_at` | When this plan was made. A plan that stops updating must not be followed. |
| … attribute `absorb_surplus` (`absorb_surplus_reason`) | True when there is spare solar the plan did not count on, and exporting it pays less than your *Don't sell below* price: put the inverter in self-consumption so the spare goes into the battery. See [Configuration reference](configuration-reference.md). |
| … attribute `price_spike_active` | A price spike is on. Never delay acting on it. |
| … attributes `reason_now_code`, `reason_now` | Why the plan does what it does now: a code and the same in words. The codes are `p2p_block`, `sell_now`, `charge_to_sell_later`, `charge_for_later_need`, `curtailing`, `solar_charge`, `solar_export`, `battery_covers_house`, `hold`, `grid_covers_house` and `idle`. Each row of the plan's `forecast` carries its own as `reason`. For reading and display; it doesn't change what the plan does. |
| `sensor.nimbus_solver_current_dispatch_mode` | The mode the plan means for your site now: `self_consume` (the default: what your inverter does by itself), `hold` (the battery idle), `export` (the battery sells: it discharges beyond what the house needs) or `import` (the battery charges from the grid). Those two are the only modes that send the battery a forced command. Each row of the plan's `forecast` carries the same as `dispatch_mode`. |
| `sensor.nimbus_solver_current_dispatch_hold` | True when the plan keeps the battery idle **while the grid supplies the house** (self-consumption would drain the battery instead). |
| `sensor.nimbus_solver_current_dispatch_solar_charge` | True when the plan charges the battery **from solar alone** and sells nothing: self-consumption does what the plan wants, and on a duller morning than forecast it charges from the sun there is instead of the grid. Within 5 minutes of a solar charge, a hold that is short by at most 2 kW stays a solar charge, so the inverter doesn't switch modes every minute while solar is about equal to the load. |
| `sensor.nimbus_solver_current_dispatch_direction` | The plan's direction now, in words: handy for dashboards. |
| `switch.nimbus_solver_dispatch_dry_run` | Records what would have been dispatched, as history, without commanding anything. |

The sign convention is fixed and declared on the plan itself
(`battery_kw_sign_convention: positive_discharge_negative_charge`). Your
inverter's own sign may differ: the blueprint always hands your actions a
**positive** power, and you choose charge or discharge by which action runs.

## With an EV or a second battery

Add a car or a second battery as a **Battery Participant** (setup guide,
section 14) and Nimbus plans all of them together. The blueprint still drives
only your **house inverter**, with the home battery's own share of the plan
(`home_battery_kw`); a car's planned charging never reaches it. The hold and
solar-charge signals are worked out for the home battery alone too.

Each battery also gets its own planned-power sensor,
`sensor.nimbus_solver_battery_N_kw` (N = 0 for the home battery, then each
participant in order, each with a `battery_name` attribute), next to its SoC
sensor `sensor.nimbus_solver_battery_N_soc_pct`. Positive is discharge,
negative is charge. A charger automation can follow its car's sensor.

## Step 1: watch it in shadow (at least a few days)

1. Leave any existing battery automation as it is, or disabled; Nimbus changes
   nothing yet.
2. Turn on `switch.nimbus_solver_dispatch_dry_run`.
3. For a few days, compare the plan (the Solver tab's **Battery: plan against
   measured** chart, and `sensor.nimbus_solver_dispatch_dry_run` in History)
   with what you would have wanted. Check:
   - it charges and discharges at sensible times and prices;
   - your battery capacity, power limits and minimum charge are right
     (Solver tab, Basic settings);
   - the daily score (Performance) is steady.

Only go on when the plan is one you would be happy to follow.

## Step 2: build your inverter's actions

The blueprint asks you for these. Each is a list of ordinary Home Assistant
actions (a script call, a `select.select_option`, a `number.set_value`, …).
Write and test each one **by hand first** (Settings → Developer tools →
Actions, or run the script), with the battery watched, before any
automation uses it.

Your inverter's integration decides what these look like. A typical *Enter
Charge mode* action, written for an inverter whose integration offers a mode
`select` and a power `number` (replace the entity names with your own, and
check your integration's documentation for its exact options):

```yaml
- action: select.select_option
  target:
    entity_id: select.my_inverter_remote_mode   # your inverter's mode entity
  data:
    option: "Charge"                            # its option for forced charge
```

and *Set charge/discharge power*:

```yaml
- action: number.set_value
  target:
    entity_id: number.my_inverter_remote_power  # your inverter's power entity
  data:
    value: "{{ (power_kw * 1000) | int }}"      # if it wants watts; just {{ power_kw }} for kW
```

If your integration already has scripts for these, call the script instead.
The blueprint passes `power_kw` (positive, in kW, capped at your maximum) to
the power action; you choose charge or discharge by which mode action runs.

**Which value to send.** `power_kw` is the battery's power on the **AC side**
(what the plan has the battery deliver, house load included). It suits an
inverter whose setpoint is AC battery power. Two other cases:

- **Your inverter has an export-target mode** ("sell power", "feed-in
  power"): set the blueprint's **Discharge setpoint** to **Grid export**, and
  put that mode in *Enter Discharge mode*. While discharging, `power_kw` is
  then the plan's **grid export** (kW, 0 or more), and the inverter covers the
  house load and its own conversion losses itself. Charging still sends
  battery power. (`{{ export_kw }}` holds the planned export at all times,
  for an action that needs it separately.)
- **Your inverter delivers a little less than asked** (measured at its own
  output rather than the meter): set **Discharge setpoint correction**, for
  example 104.5 % for 4.5 % short. Discharge setpoints are scaled by it, never
  above *Maximum battery power*; charging is not.
- **Your grid meter shows a steady amount less than the planned export**
  while discharging (for example 13.6 kW for a 14 kW plan, and about the same
  kW short at lower power): set **Export bias** on the Solver tab's P2P card
  (or the blueprint's own *Export bias* input) to that shortfall, for example
  0.4 kW. It is added to the value sent while the plan exports to the grid,
  never above *Maximum battery power*; charging, and discharging only to cover
  the house, are not changed. It reads no meter, so it cannot swing; measure
  the shortfall over a block (planned export minus meter export) and set it.
- **Your sell-power inverter imports a little when asked for 0** (in Grid
  export mode, a discharge that only covers the house sends 0 kW, and the
  meter shows a small import): set the blueprint's **Zero-export offset**, for
  example 0.25 kW. It is added only while the plan exports 0.5 kW or less;
  above that, *Export bias* applies. With it set, a battery covering the
  house (which the plan calls Self-Consume) stays in your sell-power mode at
  the offset, for an inverter whose own self-consumption imports. Battery
  power mode and charging are not changed.
- **Your setpoint is battery (DC) side** and you see a little less export than
  planned (a 15 kW plan exporting about 14.7 kW): conversion losses, about 3 %
  each way. The export-target mode above avoids this; if your inverter has
  none, scale the value, for example `{{ power_kw / 0.97 }}`.

| Action | What it must do | Typical example |
|---|---|---|
| **Enter Charge mode** | Put the inverter in forced/remote **charging** | remote-control mode on, command "charge" |
| **Enter Discharge mode** | Forced/remote **discharging** | remote-control mode on, command "discharge" |
| **Set charge/discharge power** | Write the power setpoint. Use `{{ power_kw }}`: always positive, kW, already capped at your maximum | `number.set_value` on the inverter's power setpoint |
| **Enter Self-Consume mode** | The inverter's own self-consumption mode: solar to the house first, spare solar into the battery | remote-control off / "self-consumption" mode |
| **Enter Hold mode** (optional) | Keep the battery idle while the grid supplies the house | remote mode with a stop / 0 kW command |
| **Keep-alive** (optional) | For inverters whose remote mode times out without a periodic command | the vendor's heartbeat |
| **Fallback** | What the inverter should do whenever Nimbus is **not** in control | normally the same as Self-Consume |

Mode actions run **when the mode changes** (with the mode helper below), after
every Home Assistant start, and again every *Re-send the mode command* minutes
(10 by default) while the mode stays the same; the power setpoint and
keep-alive run every cycle. So a mode action may safely do several writes, you
are not re-writing the inverter's mode every minute (which some Modbus
integrations do not tolerate), and a mode command that was lost, or an
inverter that reverted on its own, is put right within minutes. The fallback
is re-sent the same way.

## Step 3: create two helpers

Settings → Devices & services → Helpers → Create helper:

1. **Toggle** named *Nimbus dispatch armed* → `input_boolean.nimbus_dispatch_armed`.
   This is the arm switch. Leave it **off** for now.
2. **Text** named *Nimbus dispatch mode* → `input_text.nimbus_dispatch_mode`.
   The automation writes the mode it set here (`CHG`, `DIS`, `SC`, `HOLD`,
   `FALLBACK`). Leave it empty.

## Step 4: import the blueprint and create the automation

1. Import the blueprint with this button:

   [![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fcode-imstillalive%2Fnimbus%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fnimbus%2Fbattery_dispatch.yaml)

   or by hand: Settings → Automations & scenes → Blueprints → **Import
   blueprint**, and paste
   `https://github.com/code-imstillalive/nimbus/blob/main/blueprints/automation/nimbus/battery_dispatch.yaml`
2. Select **Nimbus battery dispatch** → **Create automation**, and fill in:
   - **Nimbus plan sensor:** `sensor.nimbus_solver_battery_forecast`;
   - **Nimbus hold signal:** `sensor.nimbus_solver_current_dispatch_hold`
     (only if you wrote a Hold action);
   - **Nimbus solar-charge signal:** `sensor.nimbus_solver_current_dispatch_solar_charge`
     (recommended: a charge the plan takes from solar then uses
     Self-Consume, never the grid);
   - **Arm switch:** `input_boolean.nimbus_dispatch_armed`;
   - **Maximum battery power:** your inverter's real limit or below;
   - your actions from step 2;
   - **Mode helper:** `input_text.nimbus_dispatch_mode` (Behaviour section);
   - **Hold solar back** (optional): if your inverter can curtail, give
     *Start holding solar back* (turn its curtailment on, or limit its export
     to `{{ curtail_export_kw }}`, the plan's grid export now) and *Stop
     holding solar back* (turn it off, or put the limit back), plus an
     `input_boolean` as the curtailment helper. Then turn the Solver's
     **Curtailment Control** switch on, so the plan counts on it. Leave both
     empty and the switch off if your inverter can't curtail.
3. Save. With the arm switch off, it does nothing.

### Or fill it in as YAML

The blueprint holds all the logic: the arm switch, the fallback, the stale-plan
check, the power cap and the minimum dwell. An automation made from it only
fills in its inputs. If you would rather paste than click through the form,
create an automation, choose ⋮ → **Edit in YAML**, and paste something like
this, with your own entities and actions. The blueprint must be imported first;
check its path under Settings → Automations & scenes → Blueprints.

```yaml
alias: Nimbus battery dispatch
use_blueprint:
  path: code-imstillalive/battery_dispatch.yaml
  input:
    plan_sensor: sensor.nimbus_solver_battery_forecast
    hold_sensor: sensor.nimbus_solver_current_dispatch_hold
    solar_charge_sensor: sensor.nimbus_solver_current_dispatch_solar_charge
    allowed_charge_sensor: sensor.nimbus_battery_allowed_charge_kw
    arm_switch: input_boolean.nimbus_dispatch_armed
    mode_helper: input_text.nimbus_dispatch_mode
    max_power_kw: 10
    charge_actions:
      - action: select.select_option
        target:
          entity_id: select.my_inverter_mode
        data:
          option: "Charge"
    discharge_actions:
      - action: select.select_option
        target:
          entity_id: select.my_inverter_mode
        data:
          option: "Discharge"
    set_power_actions:
      - action: number.set_value
        target:
          entity_id: number.my_inverter_power
        data:
          value: "{{ (power_kw * 1000) | int }}"
    self_consume_actions:
      - action: select.select_option
        target:
          entity_id: select.my_inverter_mode
        data:
          option: "Self-consumption"
    fallback_actions:
      - action: select.select_option
        target:
          entity_id: select.my_inverter_mode
        data:
          option: "Self-consumption"
```

### Your site's supply limit (strongly recommended)

The plan keeps the battery and the *forecast* house load under **Grid Max
Import**, but an EV charger, an oven or a kettle can switch on at any moment.
Grid-charging the battery at full power on top of those can trip the
property's main supply. It happened on one household's site: 30 kW battery
+ 10.7 kW car + 5.5 kW hot water and pool, and then a toaster.

1. On the Solver tab, set **Site Import Limit**
   (`number.nimbus_solver_site_import_limit_kw`) to your supply's trip point
   less room for an appliance switching on: for example **44 kW** against a
   46 kW supply. 0 leaves it off. The plan then keeps a grid charge to this
   limit less the forecast house. It leaves solar out, because a cloud can
   take most of it within a minute. Charging from spare solar is not held back.
2. Check **Grid Meter Positive Is Import**
   (`switch.nimbus_solver_grid_meter_positive_is_import`): on when the
   Forecaster's grid sensor reads positive while you import (most meters).
   `sensor.nimbus_battery_allowed_charge_kw` shows the reading it used as
   `grid_kw`. That should be positive while you import.
3. In the dispatch automation, leave **Nimbus allowed charge** on
   `sensor.nimbus_battery_allowed_charge_kw` (the default). A charge is
   then never sent above what the live meter allows, and a load switching
   on is answered within seconds.

   With a **Whole-house power sensor** set (a measured meter, not one worked
   out from the grid and battery readings), the allowance is the limit less
   that load, less any car charging outside it (a car on Automatic counts as
   outside here), so it doesn't jump when the battery's own reading lags the
   grid meter. The grid meter still cuts at once when import passes the
   limit. Without one, the allowance moves only on grid and battery readings
   taken within 2 s of each other. `worked_out_from` on the sensor says which.
   A car outside the house meter whose power sensor gives no number counts as
   0 kW; `cars_outside_not_reading` names it.
4. Also import **Nimbus site import guard**
   (`https://github.com/code-imstillalive/nimbus/blob/main/blueprints/automation/nimbus/site_import_guard.yaml`)
   and point it at the number entity that sets your battery's charge power.
   It trims any charge, including a manual one or another automation's,
   once import passes the limit, and never raises it.

## Step 5: the first supervised trial

Pick a daytime hour when you can watch the battery and the grid meter.

1. **Test the stop first:** turn the arm switch on, wait a minute, turn it off.
   The fallback must run (check the automation's trace and the inverter).
2. Turn the arm switch on and watch for an hour:
   - the mode in `input_text.nimbus_dispatch_mode` matches the plan's direction;
   - the battery's measured power follows the plan's kW (within a few %);
   - the inverter really changed mode (its own status, not only Home
     Assistant's);
   - nothing exports when the plan is soaking up spare solar.
3. If anything does not match, **turn the arm switch off**. That is always
   safe: the fallback runs.

Then leave it armed, and keep an eye on the Performance score for the first
days.

### A card to keep an eye on it

Add this to any dashboard (Edit dashboard → Add card → Manual) to see at a
glance whether Nimbus is in control and what it is doing. Use your own helper
names if you chose different ones.

```yaml
type: entities
title: Nimbus battery control
entities:
  - entity: input_boolean.nimbus_dispatch_armed
    name: Nimbus may move the battery
  - entity: input_text.nimbus_dispatch_mode
    name: Mode the automation set
  - entity: sensor.nimbus_solver_current_dispatch_direction
    name: What the plan wants now
  - entity: sensor.nimbus_solver_battery_forecast
    name: Planned battery power (kW, + discharge, − charge)
  - entity: sensor.nimbus_solver_current_dispatch_solar_charge
    name: Charging from solar only
  - entity: sensor.nimbus_solver_current_dispatch_hold
    name: Holding the battery
```

## Driving the car's charger (optional)

With a car added as a Battery Participant, Nimbus plans its charging (departure
hour, required charge, the car's live charge limit, trips in a calendar) and
publishes it on the car's own sensor, `sensor.nimbus_solver_battery_N_kw`
(negative = charge). The **Nimbus EV charger dispatch** blueprint makes the
charger follow it:

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fcode-imstillalive%2Fnimbus%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fnimbus%2Fev_charger_dispatch.yaml)

or import `https://github.com/code-imstillalive/nimbus/blob/main/blueprints/automation/nimbus/ev_charger_dispatch.yaml`.

| Input | Give it |
|---|---|
| The cars' planned power | `sensor.nimbus_solver_battery_N_kw` for the car (its `battery_name` attribute names it), or for every car that uses this charger |
| Which car is plugged in | only for a charger shared by several cars: for each car, in the same order, a binary sensor that is on while that car is the one plugged in |
| Arm switch | a new Toggle helper, for example *Nimbus EV charging armed* |
| Start / Stop charging | your charger's own start and stop (a switch, a button, an OCPP or Tesla action) |
| Set the charging current | your charger's current setting, using `{{ amps }}` (whole amps) or `{{ power_kw }}` |
| Supply voltage, phases, minimum and maximum current | your supply and charger (230 V, 1 phase, 6 A and 32 A by default) |
| Fallback actions | what the charger does when Nimbus is not in control: stop, or its own schedule |
| Hold at the minimum before stopping | how long to keep charging at the minimum current when the plan drops below it (5 minutes by default) |
| Charger state helper | a new Text helper, so start and stop run only on a change and the hold can be timed |

Every minute it starts the charger when the plan charges the car, sets the
current to the planned power (kept between your minimum and maximum), and stops
it when the plan stops charging. When the plan drops below your minimum
current while charging, it holds the minimum for the hold time and then stops,
so a plan moving either side of the minimum does not start and stop the charger
every cycle; a plan of no charge, or a discharge, stops it at once. Off, failed
or stale: the fallback.

Use **one automation per charger**, and turn off the charger's own solar or
price modes, and the car's own scheduled charging, while it is armed. Two cars
taking turns on one charger are one automation: give it both cars and both
plugged-in sensors, and it follows the car that is plugged in. With no car
plugged in the charger is stopped; if both read as plugged in, or the sensors
and cars do not pair up, it runs the fallback rather than guess. Never give
one charger two automations.

Nimbus plans the car's charge up to its configured **Max charge** kW and its
live charge limit (the SoC ceiling). A car that slows its own charging as it
fills simply draws less than the current set; and a car that was asleep can
take a little while to accept the first new current after it wakes, so the
charger may show the old current briefly.

## Manual modes (optional)

To take over by hand without disarming, create a **Dropdown** helper
(Settings → Devices & services → Helpers → Create helper → Dropdown) named
*Nimbus dispatch manual mode*, with exactly these options: `Automatic`,
`Charge`, `Discharge`, `Preserve`, `Self-Consume`. Set it on the blueprint as
**Manual mode select**, and in Nimbus's settings (Solver step 1) as
**Dispatch mode select**, so the Control Panel card's AUTO, CH, DIS, PRE and SC
buttons set it.

| Option | The automation |
|---|---|
| Automatic | follows the plan, as without the select |
| Charge | forced charge at your *Maximum battery power*, never above the allowed charge |
| Discharge | forced discharge at your *Maximum battery power* |
| Preserve | your Hold actions (Self-Consume if you gave none) |
| Self-Consume | your Self-Consume actions |

A manual mode holds until you choose Automatic again, takes effect as soon as
the button is pressed, and is never delayed by the minimum dwell. The arm switch still gates
everything: disarmed, nothing runs but the fallback.

## What the arm switch does, and why it is separate

The arm switch is the **only** thing that lets the plan move your battery.

- **Off:** the automation does nothing at all, except run your fallback **once**,
  at the moment you switch it off, so the inverter is not left in a forced mode.
- **On:** the automation follows the plan, subject to every safety check below.

It is a separate helper, not the automation's own on/off, on purpose. An
automation can be switched back on without anyone meaning to (a restart, a
reload, a restore), and disabling an automation **does not undo the last
command your inverter received**: a battery left in forced discharge stays in
forced discharge. Keeping "the code is loaded" (the automation) apart from
"dispatch is authorised" (the arm switch) means only a deliberate switch arms
it, and switching it off always hands the inverter back.

## Failsafes at a glance

What happens when something goes wrong, with the blueprint as shipped:

| If… | The automation… |
|---|---|
| you turn the arm switch **off** | runs your fallback once, then does nothing until you arm it again |
| Nimbus stops publishing a plan (it is disabled, removed, or stuck) | sees the plan go stale after 10 minutes (*Stale plan after*) and runs the fallback |
| …and that happens inside one of your P2P blocks, with *Keep a P2P block going on a stale plan* on (off by default) | keeps discharging at the block's rate (plus your *House load* in Battery power mode, plus the export bias) until the plan is back, the block ends or the battery reaches the Solver's reserve; then the fallback |
| you save a Nimbus setting (Nimbus reloads, and its plan is unavailable for a few seconds) | keeps the last command for up to 2 minutes (*Ride through a Nimbus reload*); if the plan is still missing after that, runs the fallback |
| the plan is `unknown`, `unavailable` or not a number for longer than that | runs the fallback, never a power command |
| the plan did not solve properly (`status` is not `optimal`) | runs the fallback |
| Home Assistant restarts | runs again at start: re-sends the mode for a valid plan; while the plan is still loading, keeps the inverter as it is for up to 2 minutes, then runs the fallback if it still isn't valid |
| a mode command is lost, or the inverter reverts on its own | re-sends the mode every 10 minutes (*Re-send the mode command*) |
| the plan asks for more power than your inverter can give | caps the power at your *Maximum battery power* |
| a car, oven or kettle switches on while the battery grid-charges | caps the charge at `sensor.nimbus_battery_allowed_charge_kw`, so grid import stays under your **Site Import Limit**; the site import guard trims a manual charge too |
| the plan wobbles around zero | ignores anything inside the deadband (±0.05 kW) and keeps each mode at least 3 minutes, except for a price spike, a big reversal or the fallback |
| a slow inverter action is still running when the next trigger comes | waits, then reads everything afresh; more than three waiting is logged as a warning |

Your inverter's own protections (its minimum charge, temperature and current
limits) always stay in force: Nimbus asks, the inverter decides.

## What the automation does, every minute

It runs 10 seconds after each new plan, every minute as a watchdog, when Home
Assistant starts, and when the arm switch changes.

1. **Armed?** If not, stop (after running the fallback once on disarm).
2. **Is the plan safe to follow?** Its state is a number, its `status` is
   `optimal`, and it is no older than *Stale plan after* (10 minutes by
   default). If not: **fallback**, never a power command.
   **Which minute of the plan?** Normally the plan's first minute. When the
   clock has moved past it to a minute where a price changes (import, export
   or P2P rate), the plan's row for that minute: a discharge planned for a
   17:00 price rise starts at 17:00, not after the next plan lands. That row's
   own power and mode are used.
3. **Which mode?** The plan says it, for every period (`dispatch_mode` on each
   row of the plan; now: `sensor.nimbus_solver_current_dispatch_mode`), and
   **Self-Consume is the default**. Nimbus compares the grid flow it plans
   with what your inverter would give by itself, and takes the first that
   matches:
   - `self_consume`, what self-consumption gives on its own: **Self-Consume**.
     The battery covers the house and charges from the sun as far as it can,
     and only what it cannot absorb or supply crosses the meter. A full
     battery exporting spare solar, and an empty one importing for the house,
     are both this. The inverter follows the load and the sun that are really
     there, so a morning brighter or duller than the forecast is followed
     without waiting for the next plan;
   - `hold`, what an idle battery gives (and you gave the hold signal and a
     Hold action): **Hold**. Spare solar exported to keep room for later, or
     the house imported to keep the battery for later;
   - `export`, the battery discharging beyond what self-consumption would,
     for example selling into a P2P block or a price spike: **Discharge** at
     the plan's kW;
   - `import`, the battery charging beyond what self-consumption would, for
     example from the grid at a low price: **Charge** at the plan's kW.

   A plan between an idle battery and self-consumption is `self_consume`
   too: the battery covering only part of the house, or charging from spare
   solar at a slower rate than it could. So Discharge and Charge are only
   ever sent for a real sale or a real grid charge. The row's own
   `battery_kw`, `solar_kw`, `load_kw` and `grid_import_kw` /
   `grid_export_kw` show what makes the flow up.

   Spare solar to soak up (`absorb_surplus`) is also Self-Consume. On a plan
   from a Nimbus version that did not publish the mode yet, the blueprint
   reads the plan's kW as it did before (above +0.05 kW: Discharge; below
   −0.05 kW: Charge, or Self-Consume with the solar-charge signal).
4. **Minimum dwell:** once in a mode, stay at least *Minimum dwell* (3 minutes)
   before switching to another, so the battery does not flip back and forth.
   Never delayed: a price spike, a switch straight between Charge and Discharge
   of *Reversal* kW (5) or more, or the fallback. The power setpoint within
   the current mode still follows the plan every cycle.
   Nimbus damps flips on its own side too, in the plan. Its *Mode Change
   Minimum Gain* (`number.nimbus_solver_period0_hysteresis`, 1 cent by
   default) is what leaving Self-Consume or Hold for Hold, a grid charge or a
   sale must earn, over as long as the new mode would last (up to 15
   minutes). A change that earns it is made at once; one that does not is
   not made. Going back to Self-Consume, and ending a grid charge or a sale,
   are never held back. Two plans in the same mode are never a change: the
   battery moving between covering the house and charging from the sun is
   all Self-Consume. The plan's `period0_hysteresis` attribute says what it
   did on each solve (`same_mode`, `kept`, `switched`, `self_consume`,
   `left_forced`, ...) and `period0_hysteresis_delta` what the change earns.
   **Why the dwell is in the follower at all.** The rule for a follower is that
   it only turns the plan into what the device accepts and protects hardware
   limits the plan cannot see; it does not add logic to change the outcome. The
   economic damping above lives in the plan, as it should. The dwell is the one
   deliberate exception, and it is a hardware one: it holds only the inverter's
   *mode*, never the power, to spare the mode switch itself (on many inverters
   a mode change is a register write or a contactor operation with a wear cost
   the plan does not model). If your inverter changes modes at no cost, set
   *Minimum dwell* to 0 and the automation becomes a pure follower; nothing
   else changes (#2658).
5. **Act:** run the mode's action if the mode changed, after a Home Assistant
   start, or when its re-send is due; while charging or discharging, set the
   power (capped at your maximum); run the keep-alive.
6. **Record** the mode in the mode helper.

A trigger that arrives while a slow action is still running waits its turn
and then reads everything afresh; more than three waiting is logged as a
warning rather than dropped silently.

## Stopping, and going back

- **To stop now:** turn the arm switch off. The fallback runs.
- **To stop for good:** turn the arm switch off, then disable or delete the
  automation. Nimbus keeps planning in shadow.
- **If you had a previous battery automation:** keep it disabled while Nimbus
  is armed (two controllers fighting over one inverter is the most common way
  to get erratic behaviour), and re-enable it only after disarming Nimbus.

## When something looks wrong

| You see… | Check |
|---|---|
| **Armed, but nothing happens** | The automation is enabled (Settings → Automations). Open its trace: it says which check stopped it. `sensor.nimbus_solver_battery_forecast`'s `status` is `optimal`, and its `generated_at` is recent. |
| **The mode helper says `FALLBACK`** | The plan was refused: the trace says why (stale, failed or not a number). Nimbus's own log (Settings → System → Logs, filter "Nimbus") usually names the cause. |
| **The battery doesn't reach the planned power** | Your *Maximum battery power* setting, your inverter's own limits, and your *Set charge/discharge power* action's units (W or kW). |
| **It charged from the grid on a dull morning** | Set the blueprint's *Nimbus solar-charge signal* input (step 4): a charge the plan takes from solar then runs as Self-Consume. |
| **It switches mode often** | The plan's `period0_hysteresis` attribute shows what Nimbus did each solve, and `period0_hysteresis_delta` what each change earns. Raise *Mode Change Minimum Gain* to ask more of a change. In the follower, a mode switch within the *Minimum dwell* of the last one is held back; raise it only if you accept the delay. |
| **Something else is also controlling the battery** | Disable any other battery automation while Nimbus is armed (see below). |

If you're unsure, turn the arm switch off. That is always safe.

## Before you arm it: the checklist

The [control-readiness gate](setup-guide.md#control-readiness-gate) in the
setup guide lists everything to confirm before a supervised trial. The
blueprint covers the automation's side (explicit arming, a tested stop,
invalid and stale plans refused, a watchdog, a deadband and minimum dwell, a
defined fallback); the rest is your equipment's own protections, which must
stay in force whatever Nimbus asks for.

## Writing your own instead

You do not have to use the blueprint. If you write your own automation, keep
the same guarantees: a separate arm switch, a fallback on disarm and on any
plan that is unknown, failed or stale, a power cap, and a minimum dwell. The
blueprint's source is a readable reference:
[battery_dispatch.yaml](https://github.com/code-imstillalive/nimbus/blob/main/blueprints/automation/nimbus/battery_dispatch.yaml).
