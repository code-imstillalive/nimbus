# Setting up Nimbus

Use this guide to install Nimbus and check its plans before you connect them to
hardware. It is for Home Assistant users who already have working energy sensors.

- **Part 1: Basic.** Install Nimbus, create a load forecast, complete five required
  Solver fields, and set the numeric limits for your equipment.
- **Part 2: Advanced.** Everything else: dashboards, per-appliance learning,
  controllable loads Nimbus physically switches, EVs, the daily quality score,
  price events, tuning.

If you want the exhaustive field-by-field table instead, see
[`configuration-reference.md`](configuration-reference.md). Use that reference to
check individual fields. This guide follows the installation sequence.

**First-run Solver goal:** a current plan based on your sensors and equipment limits.
Completing the wizard alone does not meet this goal. Use the checks in
[§8](#8-check-it-actually-worked) before you consider control.

**Control boundary:** leave every **Device to command** field blank during
observation. Keep external dispatch automations disabled. The dry-run switch
records observations but does not disable other control paths.

This guide follows the repository's `main` branch. Your installed release can
differ. Check its version before you report a mismatch. Entity IDs below are
defaults. If you renamed an entity, use its current ID.

> **About the images:** screenshots illustrate one installation. Their capacities,
> prices, timings and entity names are not recommended settings. Follow the written
> steps if your screen differs.

---

## Contents

**Part 1: Basic**
1. [What Nimbus is, in one minute](#1-what-nimbus-is-in-one-minute)
2. [What you need before you start](#2-what-you-need-before-you-start)
3. [Install it](#3-install-it)
4. [Add the integration](#4-add-the-integration)
5. [Create the forecast the Solver needs](#5-create-the-forecast-the-solver-needs)
6. [Run the Solver settings wizard](#6-run-the-solver-settings-wizard)
7. [Set your real battery and grid numbers](#7-set-your-real-battery-and-grid-numbers)
8. [Check it actually worked](#8-check-it-actually-worked)
9. [Put a dashboard on it](#9-put-a-dashboard-on-it)
10. [What "working" looks like after a week](#10-what-working-looks-like-after-a-week)

**Part 2: Advanced**
11. [Forecaster settings: make the learning better](#11-forecaster-settings--make-the-learning-better)
12. [Loads: learn one appliance at a time](#12-loads--learn-one-appliance-at-a-time)
13. [Controllable loads: let Nimbus switch things](#13-controllable-loads--let-nimbus-switch-things)
14. [Battery participants: a second battery or an EV](#14-battery-participants--a-second-battery-or-an-ev)
15. [The daily quality score](#15-the-daily-quality-score)
16. [The topology diagram](#16-the-topology-diagram)
17. [Tuning knobs](#17-tuning-knobs)
18. [Optional inputs](#18-optional-inputs)
19. [Services you can call](#19-services-you-can-call)
20. [Actually driving your battery with the plan](#20-actually-driving-your-battery-with-the-plan)

**Reference**
- [Troubleshooting](#troubleshooting)
- [Every check in one place](#every-check-in-one-place)
- [Removing Nimbus](#removing-nimbus)

---

<a id="part-1--basic"></a>

# Part 1: Basic

## 1. What Nimbus is, in one minute

Nimbus does two separate jobs. You can use either on its own.

**The Forecaster** uses measured power history to estimate future demand.
Accuracy depends on the available history and how regularly the household uses
each load.

**The Solver** combines forecasts, prices and equipment limits to calculate a
plan. It publishes proposed battery charging, discharging, imports and exports as
sensors. The plan is optimal for its model, not a guarantee of the lowest real bill.

### What Nimbus does and does not control

This matters, so it is stated plainly rather than buried:

| | |
|---|---|
| **Your battery / inverter** | Nimbus publishes a plan. An external automation can read that plan and command your inverter. See [§20](#20-actually-driving-your-battery-with-the-plan) before you connect one. |
| **Controllable loads** (hot water, pool pump, aircon) | Nimbus can directly command `switch`, `water_heater` and `climate` entities. Assigning a **Device to command** enables this path. Read [§13](#13-controllable-loads--let-nimbus-switch-things) first. |
| **Everything else** | Nimbus only reads. |

On a new installation, Part 1 configures observation and planning only.
An existing automation that reads these sensors can still act on them.

### Brand independence

Nimbus uses Home Assistant sensors rather than a single inverter or retailer
brand. Compatibility still depends on the sensor's units, forecast format and
available history. Hardware control requires a separate, device-specific integration.

### Terms used in this guide

| Term | Meaning |
|---|---|
| SoC | State of charge, expressed as a percentage of the battery's capacity basis |
| SoH | State of health, used here to derate configured capacity |
| LP | Linear programming, the mathematical optimisation method |
| EPR | Economic Performance Ratio, a comparison with modelled available value |
| Oracle | A comparison model that uses known past inputs instead of forecasts |
| kW / kWh | Power / energy. These units are not interchangeable. |

---

## 2. What you need before you start

### Choose your route

| Goal | Follow these steps |
|---|---|
| Forecast an appliance or circuit only | Install Nimbus (§3), add the hub (§4), then add a Load (§12). |
| Forecast whole-house consumption only | Install Nimbus (§3), add the hub (§4), then create a Power Signal (§5). |
| Plan battery operation | Complete §§3 to 8, including the Solver wizard and numeric limits. |

Forecasting-only users do not need a battery, price sensors or a solar forecast.
They still need a measured power sensor and usable history.
Skip the Solver wizard and Solver acceptance checks on that route.

**Required for all routes:**

- **Home Assistant 2026.8.0 or later**, with HACS installed. This is the minimum
  declared in [`hacs.json`](https://github.com/code-imstillalive/nimbus/blob/main/hacs.json).
- **A measured power sensor** in W or kW for the quantity you want to forecast.
- **Usable recorded measurements** for initial model training.

**Also required for battery optimisation:**

- **A battery with a State-of-Charge sensor** (a `sensor.*` reading 0 to 100 %).
- **An import price sensor and an export price sensor** in $/kWh.
  If you lack these, use the [flat-tariff example](#create-price-sensors-for-a-flat-tariff) where applicable.
- **A solar forecast** with a supported time-series format. Examples include
  Solcast, Open-Meteo Solar Forecast and Forecast.Solar.
- **A whole-house power sensor** (kW or W). Nimbus builds the household load
  forecast from this itself.

Newly created source sensors might not yet have enough history.
Check training progress before assuming the forecast is ready.

### Choose the right consumption measurement

Select total household consumption, not net grid import/export.
Grid power alone excludes demand supplied by solar or the battery.

| Source describes | Use for the whole-house load forecast? |
|---|---|
| Total measured household consumption in W or kW | Yes, after checking its meaning and coverage |
| Grid import/export in W or kW | No. This is exchange with the grid, not total consumption. |
| Today's consumption in kWh | No. This is energy, not instantaneous power. |
| Another optimiser's proposed load or battery power | No. This is a plan, not a measurement. |

If you cannot identify total consumption, stop before creating its Power Signal.
Check your equipment integration's documentation rather than choosing by name alone.

**Architecture note:** Nimbus declares `highspy` as an installation requirement
in its [manifest](https://github.com/code-imstillalive/nimbus/blob/main/custom_components/nimbus_load/manifest.json).
Use a supported 64-bit Home Assistant installation.
If this dependency cannot install, Nimbus setup can fail, including forecasting.
Do not assume that the Forecaster remains available on an unsupported platform.

### Check the inputs before installation

1. Open **Developer Tools → States**.
2. Check that each source has a numeric state rather than `unknown` or `unavailable`.
3. Confirm the unit of each source.
4. Check the forecast attributes for future timestamps and values.
   A timestamp should carry its time zone (`+10:00`, `Z`); one without is read in your Home Assistant time zone.
5. Check the source sensors in **History**.

Use power sensors in W or kW, not cumulative energy meters in kWh.
For prices, `30 c/kWh` (or `30 ct/kWh`) means `0.30 $/kWh`, not `30 $/kWh`.
Confirm that the selected solar forecast exposes intervals, not only a daily total.
Use the [configuration reference](configuration-reference.md) for the available fields.

### A note on required fields

The Solver wizard marks required fields with **🔴** and explains the marker.
For the basic path, leave optional fields blank.
Advanced features can require related fields together, even when each field is
individually optional. Read that feature's instructions before enabling it.

---

## 3. Install it

Nimbus is in the HACS default list (since 23 Nov 2026), so you don't need to
add a custom repository.

1. Open **HACS**.
2. Search for **Nimbus**.
3. Open its page.
4. Select **Download**.
5. Restart Home Assistant from **Settings → System**.

**Expected outcome:** after the restart, Nimbus appears in Settings → Devices &
Services → **Add Integration** search.

> **Restart Home Assistant after installation or an update.**
> A config-entry reload does not reliably load changed Python modules.

---

## 4. Add the integration

1. Open **Settings → Devices & Services → + Add Integration**.
2. Search for **Nimbus**.
3. Select **Nimbus**.
4. **If you use Home Assistant's Energy Dashboard** (or a recognised price
   provider: LocalVolts v2, Amber Express, Amber Electric), Nimbus shows
   **what it found**, one device per screen: your grid connection, the house,
   solar, the battery and any individual devices, each with the sensors it will
   use. Keep a device ticked to include it; untick anything you don't want.
5. It then asks **only what it couldn't work out**, one question per screen:
   which of two sources measures something, or each battery's capacity, one
   box per battery, named by its sensor (the Energy Dashboard doesn't record
   it). You can leave a capacity empty and set it later. If the Energy
   Dashboard has your grid's import and export the wrong way round (the one
   it calls export rises overnight, when a house imports), Nimbus swaps them
   in what it proposes and says why.
6. Select **Submit** on **Ready to set up**. Nimbus saves the site and fills
   in the settings it implies, so the hub is configured. The device setup is
   kept beside your settings (shadow) until you choose to put it in charge
   (Configure → Device setup → Mode). Control of your battery stays off.

**With no Energy Dashboard** set up, there is nothing to show: select
**Submit** in the **"Set up Nimbus"** dialog and it creates an empty hub, as
in earlier versions. Set it up from §5 on.

![The Select brand dialog with "nimbu" typed, showing Nimbus and JustNimbus](images/setup/setup-nimbus-dialog.png)

> **Select the integration named exactly "Nimbus", not "JustNimbus".**
> Use the name to identify it. Icons can vary between Home Assistant versions.

**Expected outcome:** you land on the Nimbus device page, and a **persistent
notification** appears. After steps 4 to 6 it points you at the Solver tab's
**Device setup** card, which shows what works now and what still needs one
more fact. With an empty hub it points you at Configure → Solver settings. That
notification is not an error: it exists because of the trap in [§7](#7-set-your-real-battery-and-grid-numbers).

On the Nimbus integration page, two things matter:

- **The `+` buttons along the top**: one per thing you can add (Load, Power
  Signal, Controllable Load, Battery Participant, and three diagram-only types).
  This guide writes these as **"+ Add → Power Signal"** and so on.
- **The gear icon on the `Nimbus` hub row**: settings that apply to everything at
  once. This guide calls it **Configure**, which is what Home Assistant calls it
  elsewhere.

![The Nimbus integration page](images/setup/integration-page.png)

The integration page has controls for adding devices and signals.
The gear icon opens the hub configuration. Nimbus creates reporting sub-devices
such as Backtest and Counterfactual automatically.

> **Forecasting only:** follow your route in [§2](#choose-your-route).
> Create the relevant Load or Power Signal, then verify that its forecast appears.
> Do not continue into the Solver wizard.

---

## 5. Create the forecast the Solver needs

Create the household load forecast before opening the Solver wizard.
The wizard needs the resulting forecast entity.

Create a **Power Signal** from your measured whole-house power sensor.
Do not select a forecast or an optimiser output as its source.

### Create the whole-house load signal

1. On the Nimbus device page: **+ Add → Power Signal**.
2. Dialog: **"Add a power signal"**. (Opened later from its cog, the same form reads **"Edit a power signal"**.)
3. **🔴 Sensor to forecast** → your **whole-house power sensor**.
4. **Role** → leave as **Other**. (Battery, Solar and Grid mark a signal for the dashboard
   cards and keep it out of the Solver's household-load list. If your inverter has a second
   sensor for the whole house's total, such as a "Total Load" beside a "Consumed Power", add it
   with Role **Whole house** (not the signal the Solver plans with: the pattern learner
   runs on role *Other* only) so the Power Flow card doesn't draw it again as a circuit.
   [§16](#16-the-topology-diagram) shows which roles the topology diagram reads.)
5. Submit.

![The Add a power signal dialog, with Role left as Other](images/setup/add-power-signal.png)

The Power Signal screen takes a measured sensor as its input.
The **Other** role is suitable for a whole-house consumption signal.

**Expected outcome:** a new sensor named after your source:
`sensor.nimbus_<your_sensor_name>_forecast`. The name is derived from your source sensor's own name, so a
whole-house sensor called `house_total_power` produces a Nimbus forecast entity
ending `_house_total_power_forecast`.

### Find the forecast you just created

**Skip this on a new install.** When this Power Signal is your only Load or
Power Signal (other than Battery, Solar or Grid ones), screen 3 of the Solver
wizard arrives with its forecast already chosen. You need these steps only if
you have several, so the wizard can't tell which is the whole house:

1. Open **Settings → Devices & Services → Entities**.
2. Filter the list to the Nimbus integration.
3. Find the forecast whose name matches your selected source.
4. Open the entity and its settings.
5. Copy its actual **Entity ID**.
6. Find that ID in **Developer Tools → States**.
7. Inspect its `forecast` attribute for timestamped values.

Record both the displayed name and entity ID.
Select this same entity in the Solver's household-load field.
Names can differ between installations or after renaming.
Do not enter `sensor.nimbus_<your_sensor_name>_forecast` literally.

> **Initial training can take several minutes.**
> If the forecast remains `unknown`, check its training status and source history.
> See [Troubleshooting](#troubleshooting). Fifteen minutes is a diagnostic prompt,
> not a guaranteed training deadline.

### Optionally, a solar signal

If your solar forecast integration already gives you a forecast sensor (Solcast
etc.), you do **not** need this: use theirs. Only add a Power Signal for solar if
you want Nimbus to forecast your inverter's DC power itself.

### The two traps on this screen

> **Never point a Power Signal at an optimiser's plan entity.** Use real,
> measured sensors only. Point it at an optimiser's output, Nimbus's own
> included, and the model learns from predictions, and the forecast slowly
> becomes nonsense.

> **Do not use `sensor.nimbus_household_load_total_forecast` as a forecasting or Solver input.**
> It is an output for display and diagnostics. Feeding it back into planning creates
> a circular dependency. Select the Power Signal forecast instead.

---

## 6. Run the Solver settings wizard

**Nimbus integration page → the gear icon on the `Nimbus` hub row.**

You get a menu, **"Nimbus settings"**, with three options:

| Menu option | Do it now? |
|---|---|
| Forecaster settings (shared sensors + tuning) | **No**: entirely optional, [§11](#11-forecaster-settings--make-the-learning-better) |
| **Solver settings (your real battery/grid/solar setup)** | **Yes: this one** |
| Topology diagram settings | **No**: cosmetic, [§16](#16-the-topology-diagram) |

![The Nimbus settings menu](images/setup/settings-menu.png)

The basic path uses **Solver settings**.
Forecaster tuning and topology settings are optional.

Pick **Solver settings**. It is a three-screen wizard.

<a id="screen-1-of-3--solver-battery"></a>

### Screen 1 of 3: "Solver: Battery"

**One required field, and the battery's three numbers.**

| Field | What to put |
|---|---|
| **🔴 Battery State of Charge sensor (%)** | Your inverter's own live SoC sensor. A real 0 to 100 % measurement, not a target or setpoint. |
| Battery capacity (kWh) | The whole system's usable capacity. See [§7](#7-set-your-real-battery-and-grid-numbers) for matching it to your SoC sensor. |
| Max charge power (kW) | The system's AC charge limit, from the inverter. |
| Max discharge power (kW) | The system's AC discharge limit, from the inverter. |
| Live max-discharge setpoint entity | **Leave blank.** Correct for almost every install. |
| Dispatch arm switch | The `input_boolean` that arms your own dispatch automation (for example the going-live guide's `input_boolean.nimbus_dispatch_armed`). The Control Panel tab's card shows ARMED or DISARMED from it, and its ON/OFF toggle flips it. Blank: the card cannot show it. |
| Dispatch mode select | The `input_select` of your dispatch modes, if you have one. The Control Panel card's mode buttons set it. Blank: the buttons do nothing. |

The three numbers are written to the same live `number.*` entities the Solver
tab shows, so you can change them there later without re-running the wizard. A
blank field keeps the current value. Screen 2 asks for **Grid max import (kW)**
the same way ([#1800](https://github.com/code-imstillalive/nimbus/issues/1800)).

![Solver Battery, screen 1 of 3, with the State of Charge sensor selected](images/setup/solver-wizard-1-battery.png)

> **Check the rest in [§7](#7-set-your-real-battery-and-grid-numbers)** before
> evaluating the plan: SoH, Min and Max SoC, efficiency and grid max export are
> still set on their live `number.*` entities.

<a id="screen-2-of-3--solver-grid-prices"></a>

### Switching between price providers

`select.nimbus_pricing_source` (on the Nimbus device, under Configuration) lists every complete pricing
provider Nimbus finds (LocalVolts v2, Amber Express, Amber Electric) plus **Manual**. It shows the
provider your saved prices match, or Manual when you set them yourself.
Picking a provider changes import and export together, after checking that each of its sensors exists
and is reporting. If one is not, nothing changes and the message names it. Only the price fields
change; fees, P2P blocks and every other setting stay as they are. Picking Manual changes nothing,
so while your saved prices still match a provider, the select goes back to that provider's name
within five minutes or at the next restart. It reads Manual once you edit a price field yourself
([#1550](https://github.com/code-imstillalive/nimbus/issues/1550)).

### Other price sources are proposed too

Under **Review pricing suggestions**, Nimbus also proposes other price
forecasts it finds as **sources 3 and 4** on the Grid Prices screen, to compare
with your provider's: Amber (Amber Express, else Amber Electric) when it is
not already your provider, and a NEM PD7DAY network tariff when exactly one is
configured (with several, choose the one your meter is on yourself). Empty
fields only, applied only when you submit. A new source is scored against the
prices that settle and counts in the combined price only once it has earned
a weight.

### If you are on LocalVolts: install LocalVolts v2 first

With the [LocalVolts v2](https://github.com/purcell-lab/localvolts_v2)
integration (2.9.0 or later) installed, Nimbus proposes its five sensors for
any of these fields that are empty, and says so in a notification at startup,
once (it is asked again only if the set of empty fields changes). It doesn't
ask when your import or export price comes from another retailer.
Open **Nimbus → Configure → Review pricing suggestions**: each proposed change
is listed there, and Submit applies exactly those. Nothing changes until you
do, and saving the Solver settings screens never applies a suggestion. A field
you have already set is never proposed for, even if its sensor is missing for a
while ([#1686](https://github.com/code-imstillalive/nimbus/issues/1686)).

| Solver setting | screen | LocalVolts v2 sensor |
|---|---|---|
| Import price | 2 | Buy Flex Up |
| Export price | 2 | Sell Flex Up |
| Price forecast array | 3 | Flex Up Forecast |
| P2P matched rate | 3 | Current Sell Rate |
| P2P settlement history | 3 | P2P Settlement History |

**A second P2P matched-rate source (optional, transitional).** Screen 3's
advanced section also has a second P2P matched-rate field. Sell P2P Matched Cost
is proposed for it, under Review pricing suggestions, when it is empty. You do not need it to finish setup, and
Nimbus never reports it as missing. It is a temporary binding until the
LocalVolts provider profile reads both of LocalVolts' matched-rate sensors itself
([#1537](https://github.com/code-imstillalive/nimbus/issues/1537)).

How the two are combined, for each 5-minute interval:

- The sensor with the newer data decides, whether it says matched (at any rate,
  $0 included) or not matched. Current Sell Rate's own LocalVolts timestamp is
  used where it has one.
- The other sensor is used only for an interval the first has no answer for.
- A sensor whose data is more than an hour old is ignored.
- Your P2P blocks, P2P volume and settlement history are not changed by it.

Sensors are matched by integration, not by name, so renamed entities are still
found. With more than one LocalVolts v2 account nothing is proposed, since
the site would be a guess. Nimbus also warns if the P2P matched rate is set
without a price forecast array (without the array the matched rate is not
read, so the plan shows no P2P), and if a price setting names an entity this
install does not have.

**Use Flex Up for prices, never Rate All Var.** LocalVolts v2 also offers "Rate
All Var" sensors. Their figure is fixed when LocalVolts builds the forecast for
an interval and is not revised when the price settles, so it does not follow a
spike: on 9 Oct 2026 Sell Rate All Var stayed near 13c while Sell Flex Up and
the wholesale price reached about $1.04. A plan built on it never sees the
spike. Nimbus refuses a Rate All Var sensor in the price fields, and warns at
startup (a Repair) if one is already set
([#1661](https://github.com/code-imstillalive/nimbus/issues/1661)).

**Leave the network and flat fee rates at 0 with LocalVolts.** Buy Flex Up
already includes your network charges and LocalVolts' fees (its own sensor
describes it as spot plus the network layer), so a fee set in Nimbus is counted
a second time and the plan sees grid energy as dearer than it is. Nimbus warns
at startup if fees are set alongside Buy Flex Up.

### Screen 2 of 3: "Solver: Grid Prices"

Two fields are required for the basic path.
Leave the remaining fields blank initially.

| Field | What to put |
|---|---|
| **🔴 Live import (buy) price sensor ($/kWh)** | What you pay to import, right now. It must follow the live price; on LocalVolts, Buy Flex Up, not Buy Rate All Var. |
| **🔴 Live export (sell) price sensor ($/kWh)** | What you are paid to export, right now. It must follow the live price; on LocalVolts, Sell Flex Up, not Sell Rate All Var. |
| Source 2, AEMO (regional forecast, price now, TNI and DLF code sensors) | NEM sites: your region's forecast and 5-minute price, and your provider's TNI and DLF code sensors if it has them. Otherwise **leave blank.** [§18](#18-optional-inputs) |
| Sources 3 and 4 (other price forecasts) | **Leave blank** to start. Add another forecast later to compare; it counts in the blend only once it has been scored. |
| Advanced (site postcode, price-event simulation, DNSP envelopes) | **Leave blank**, except **Site postcode** if you'd like Nimbus to know your region without relying on a phone (see [Configuration reference](configuration-reference.md)). The rest: [§18](#18-optional-inputs) |

![Solver Grid Prices, screen 2 of 3, with the two required price sensors set](images/setup/solver-wizard-2-prices.png)

> **For a flat tariff:** use existing price sensors or create the helpers below.
> Savings depend on your equipment and usage, not only the tariff.
>
> **If the source provides a supported price forecast, Nimbus uses it for planning.**
> Otherwise, it can hold the current price across the horizon.
> Check the resulting plan prices rather than assuming a forecast was accepted.

#### Create price sensors for a flat tariff

Skip this example if your retailer already provides suitable price sensors.
Do not use fixed prices to represent time-of-use or dynamic tariffs.

1. Open **Settings → Devices & Services → Helpers**.
2. Select **Create helper → Template → Sensor**.
3. Enter the import sensor's name, state template and unit from the table below.
4. Leave **Device class** and **State class** unset.
5. Select **Submit**.
6. Repeat for the export sensor.
7. Copy each helper's actual entity ID from its settings.
8. Inspect both entities in **Developer Tools → States**.

| Field | Import example | Export example |
|---|---|---|
| Name | Flat import price | Flat export price |
| State | `{{ 0.30 }}` | `{{ 0.05 }}` |
| Unit of measurement | `$/kWh` | `$/kWh` |

Replace the example rates with your actual tariff before saving.
These examples represent 30 cents paid per imported kWh and 5 cents received per exported kWh.
With these example rates, the states must be `0.30` and `0.05`, not `30` and `5`.
Home Assistant can display equivalent values without trailing zeros.
Confirm that both units are `$/kWh`, then select the helpers in the Solver wizard.

Use only the per-kWh rates here, not a daily supply charge.
For a negative export price, retain its sign.
Update these helpers when your fixed rates change.
If Template is missing from the helper list, consult the
[Home Assistant template instructions](https://www.home-assistant.io/integrations/template/).
The UI helper route requires Home Assistant's `default_config` integration.

<a id="screen-3-of-3--solver-solar--load-forecasts"></a>

### Screen 3 of 3: "Solver: Solar & Load Forecasts"

The Solver needs two of the fourteen fields.

**Don't have one of them yet?** Leave it empty and submit: your answers so far are
saved, and a Repair says what is still missing. Nimbus can make both for you: the
load forecast from a Power Signal ([§5](#5-create-the-forecast-the-solver-needs)), and a
solar forecast with **Configure → Solar forecaster**. Then come back to this page.

| Field | What to put |
|---|---|
| **🔴 Solar generation forecast sensor** | Your Solcast / Open-Meteo / Forecast.Solar sensor. |
| **🔴 Household load forecast sensor** | **The Power Signal you made in [§5](#5-create-the-forecast-the-solver-needs)**: `sensor.nimbus_<your_sensor>_forecast`. Already chosen when it's your only one; otherwise pick it from the list, which offers only Nimbus's own forecasts. |
| Optional: individual circuit forecast sensors | **Leave completely blank.** See the warning below. |
| Everything else | **Leave blank.** [§15](#15-the-daily-quality-score) and [§18](#18-optional-inputs) cover them. |

![Solver Solar and Load Forecasts, screen 3 of 3](images/setup/solver-wizard-3-forecasts.png)

> **Individual circuit forecasts take priority over the household forecast.**
> For the basic whole-house path, leave the circuit list empty.
> If you previously added entries, remove all of them to restore the household source.
> Check `load_forecast_source_used` in the [template check](#every-check-in-one-place).

Submit. **Expected outcome:** the dialog closes and a batch of new
`number.nimbus_solver_*` entities exists on the Nimbus device.

---

## 7. Set your real battery and grid numbers

**This is the single most important step in this guide, and the easiest to miss.**

Numeric Solver settings live on `number.*` entities. The wizard asks for four
of them (capacity, max charge, max discharge, grid max import) and writes your
answers there. On a fresh installation any of the four left blank, and grid max
export, stay at the placeholder **0.1**, and a Repair says so. Other settings
have their own defaults.
Existing installations can restore previously saved values.

An incorrect capacity can still produce an optimal solve.
Replace the placeholders before you evaluate the plan.

### Set these now

Use the entity controls to save these settings:

1. Open **Settings → Devices & Services → Entities**.
2. Filter to Nimbus and find the number entity from the table.
3. Open its control and enter your value.
4. Confirm the change if the dialog requests it.
5. Close and reopen the control to check the saved value.
6. Repeat for the remaining settings.
7. After the next solve, confirm that the values remain correct.

Use equipment and connection documentation for these values.
If you cannot establish a limit or capacity basis, stop rather than guessing.
Do not use **Developer Tools → States → Set state** to configure a number.
That changes the displayed state, not the underlying configuration.

| Entity | Set it to |
|---|---|
| `number.nimbus_solver_battery_capacity_kwh` | Capacity before the configured SoH derating. See the capacity example below. |
| `number.nimbus_solver_max_charge_kw` | Real max charge power |
| `number.nimbus_solver_max_discharge_kw` | Real max discharge power |
| `number.nimbus_solver_site_import_limit_kw` | **Safety setting.** Your supply's trip point less room for an appliance switching on, e.g. `44` against a 46 kW supply. Unlike the others it is checked against the live grid meter, not planned with: the battery's charge is held so import stays at or below it, whatever else switches on. `0` (the default) leaves it off. See [Your site's supply limit](going-live.md#your-sites-supply-limit-strongly-recommended). |
| `number.nimbus_solver_grid_max_import_kw` | Your permitted import power in kW, a little below the site import limit. Do not enter a breaker rating in amperes. |
| `number.nimbus_solver_grid_max_export_kw` | Your approved export limit |
| `number.nimbus_solver_battery_min_soc_percent` | Your floor, e.g. `10` |
| `number.nimbus_solver_battery_max_soc_percent` | Your ceiling, e.g. `100` |
| `number.nimbus_solver_efficiency_percent` | Round-trip efficiency, e.g. `90` |
| `number.nimbus_solver_battery_soh_percent` | State of health (SoH), applied to the capacity above |

![Nimbus number entities on a dashboard](images/setup/load-controls.png)

The number entities can appear together on a dashboard.
The screenshot includes optional settings from Part 2 as well as the basic limits.

### Match capacity to the SoC sensor

Nimbus calculates effective capacity as:

```text
effective capacity = configured capacity × SoH / 100
minimum stored energy = effective capacity × minimum SoC / 100
maximum stored energy = effective capacity × maximum SoC / 100
```

This follows the [capacity calculation](https://github.com/code-imstillalive/nimbus/blob/main/custom_components/nimbus_load/solver_shared.py).
The SoC limits apply after SoH derating.

For example, `10 kWh` with `90%` SoH gives `9 kWh` effective capacity.
A `10%` to `100%` SoC range then permits `0.9 kWh` to `9 kWh`.
These are illustrative values, not recommended limits.

Use capacity and SoC values that describe the same battery measurement basis.
If capacity already includes degradation, do not apply that reduction again through SoH.
Likewise, do not subtract a reserve from capacity and apply the same reserve through
the SoC floor. Confirm the correct basis with your equipment documentation.

Use manufacturer and connection limits for power settings.
Do not convert an amperage rating to a kW limit without confirming the supply
voltage, phase configuration and applicable connection limits.

> Every one of these is live-editable forever. You never need to re-run the wizard
> to change a number.

---

## 8. Check it actually worked

Open **Developer Tools → States**. First confirm that Nimbus has produced a plan.
Then complete the input and plausibility checks below.

| # | Entity | Expected | If it is wrong |
|---|---|---|---|
| 1 | `sensor.nimbus_solver_config` | **`configured`** | Wizard did not complete: re-run [§6](#6-run-the-solver-settings-wizard) |
| 2 | `sensor.nimbus_solver_lp_status` | **`optimal`** | See [Troubleshooting](#troubleshooting) |
| 3 | `sensor.nimbus_solver_solve_seconds` | A numeric solve duration | If absent, check whether a solve completed |
| 4 | `sensor.nimbus_solver_battery_forecast` | a kW number with a long `forecast` attribute | If `unknown`, no plan yet |

![Nimbus Solver dashboard showing config, solve status and parameters](images/setup/solver-overview.png)

This dashboard shows solver status and configured parameters.
Its example capacity and solve time are not acceptance criteria.

**`optimal` describes the mathematical solve, not the installation's safety or accuracy.**
It does not prove correct inputs, physical delivery, forecast accuracy or realised
savings. Some model limits can carry penalties rather than prevent a solution.

### Sanity-check the plan is about your house

| Entity | Should look like |
|---|---|
| `sensor.nimbus_solver_current_soc_pct` | The plan's current-period SoC. Compare it with the independent battery measurement. With a battery participant (an EV) it is every battery together; each battery's own is `sensor.nimbus_solver_battery_N_soc_pct`, and the Solver tab shows those instead. |
| `sensor.nimbus_solver_current_load_kw` | The current-period load used in the plan, not an independent household measurement |
| `sensor.nimbus_solver_current_import_price` | The price used for the current plan period. Compare it with the source tariff. |
| `sensor.nimbus_solver_horizon_hours` | The planning horizon, which can exceed the coverage of the source forecasts |
| `sensor.nimbus_solver_binding_constraint_now` | An explanation such as "Grid export at zero (not economical right now)" |

`binding_constraint_now` explains the model's current constraint.
It helps diagnose a plan but does not confirm that hardware followed it.

#### What is limiting the plan, and what each limit is worth

The plan sensor (`sensor.nimbus_solver_battery_forecast`) carries the Solver's shadow prices for the current period. A shadow price is what one more kWh of room in a limit would be worth to the plan, in $/kWh: a limit with a high price is the one holding the plan back.

| Attribute | Meaning |
|---|---|
| `energy_shadow_price_now` | What one more kWh of energy is worth to the whole site right now. Usually close to the price you would buy or sell it at. |
| `binding_constraint_now`, `binding_constraint_shadow_price` | The largest single power limit, as one label, and its price. |
| `reserve_shadow_price_now` | With a battery reserve set: what one more kWh above the reserve is worth. |
| `p2p_volume_cap_shadow_price` | With a P2P volume cap: what one more kWh of the current cap is worth. |
| `binding_constraints_now` | The same picture as a list: every limit that carries a price right now, largest first, each with the battery it belongs to. Up to 12 rows. |

Each row of `binding_constraints_now` has four fields:

| Field | Meaning |
|---|---|
| `constraint` | What the limit is, in words (see below). |
| `resource` | What it belongs to: `site`, `grid`, `battery`, `reserve` (a battery reserve or the overnight need), `charger` or `p2p`. |
| `participant` | Which battery it is: `home` for the home battery, or a battery participant's own name. For a shared charger, the charger group. Empty for the site, the grid and P2P. |
| `shadow_price` | $/kWh. What one more kWh of room in this limit is worth to the plan. |

The rows you can see:

| `constraint` | Means |
|---|---|
| `Energy balance` | The site's energy price, the same figure as `energy_shadow_price_now`. |
| `Stored energy value` | What one more kWh already stored in that battery is worth. Each battery has its own: a car that leaves soon and a home battery with a full night ahead can value the same kWh differently. |
| `Max charge power`, `Max discharge power` | That battery is running at its power limit, and more power would be worth this much per kWh. |
| `Charge not available`, `Discharge not available` | That battery cannot charge (or discharge) this period: it is away, or it is not allowed to (inside a P2P block, for example). |
| `Charge at zero (not economical right now)`, `Discharge at zero (not economical right now)` | That battery is idle by choice. The price is how far the market is from making it worth running. |
| `Min SoC`, `Max SoC`, `Battery full`, `Battery empty` | That battery is at an energy limit. |
| `Departure charge target`, `Departure charge target (out of reach)` | That battery has a charge to reach by its departure time, and reaching it is shaping the plan now. Out of reach: it cannot get there in time, and the price is the penalty for each kWh short. |
| `Reserve floor`, `Reserve drawn (release price)` | That battery's reserve: held at its floor, or being sold at the release price shown. |
| `Overnight need floor`, `Overnight need drawn (premium)` | The same for the overnight need: held at the need, or being sold below it at the premium shown. |
| `Discharge budget` | A vehicle with a discharge budget per plug-in is going to use all of it, so each kWh of it is worth this much. |
| `Shared charger limit` | Batteries sharing one charger are using all of it. |
| `Grid import limit`, `Grid export limit` | The site is at its import or export limit. |
| `Minimum export commitment` | A minimum amount to export over the plan is being met at a cost. |
| `Grid import at zero (not economical right now)`, `Grid export at zero (not economical right now)` | The plan is choosing not to buy, or not to sell. |
| A name ending `pinned`, `minimum` or `not available` | A setting is holding that flow at a fixed value, at a floor, or at zero: a price spike override, or a limit set to 0. |
| `Grid export pinned by P2P export commitment`, `Grid import held at zero by P2P export commitment`, `P2P block delivery`, `P2P volume cap` | A P2P commitment is setting the grid's flows. |

Two things to know when reading it:

- `Energy balance` and `Stored energy value` can be negative: energy is worth less than nothing when you are paid to import and have nowhere to put it. Every other row is zero or above.
- When several limits bind at once, the Solver can share one price between them in more than one valid way. Read a row as "this limit matters now" and its figure as a guide, not as a quote.

The list is for the live state and is not recorded; the single figures above have their own sensors with history (`sensor.nimbus_solver_binding_constraint_now`, `sensor.nimbus_solver_energy_shadow_price_now` and the others). **Download diagnostics** carries the list in full, with no 12-row limit, and `battery_stored_energy_value`: each battery's value of stored energy for every period of the plan, by battery name.

### First-run acceptance gate

- [ ] Capacity, SoH, SoC limits and power limits match the equipment and connection.
- [ ] The selected inputs have correct units and plausible values.
- [ ] The load forecast comes from measured consumption, not another plan.
- [ ] The plan's `forecast` timestamps cover the current time and future periods.
- [ ] A new solve produces current results, rather than leaving an old plan on display.
- [ ] The proposed flows are plausible against independent measurements.
- [ ] `recent_errors`, `recent_warnings` and `subentry_status` have no unexplained problems.
- [ ] Device command fields are blank and external dispatch automations are disabled during observation.

If a check fails, correct it before enabling control.
A week of observation can reveal recurring patterns, but elapsed time alone is not
an acceptance test.

### A paste-ready template check

This check is read-only. It does not enable control or request a solve.
Open **Developer Tools → Template** and paste the complete block:

```jinja
{% set rows = state_attr('sensor.nimbus_solver_battery_forecast', 'forecast') %}
{% set first = rows[0] if rows is sequence and rows is not string
    and rows is not mapping and rows | length > 0 and rows[0] is mapping else {} %}
{% set start = as_timestamp(first.get('time'), none) %}
{% set hours = first.get('hours') | float(0) %}
{% set clock = as_timestamp(now()) %}
Config:      {{ states('sensor.nimbus_solver_config') }}
LP status:   {{ states('sensor.nimbus_solver_lp_status') }}
Solve time:  {{ states('sensor.nimbus_solver_solve_seconds') }} s
Periods:     {{ states('sensor.nimbus_solver_n_periods') }}
Horizon:     {{ states('sensor.nimbus_solver_horizon_hours') }} h
Capacity:    {{ states('number.nimbus_solver_battery_capacity_kwh') }} kWh
Max charge:  {{ states('number.nimbus_solver_max_charge_kw') }} kW
Max dischg:  {{ states('number.nimbus_solver_max_discharge_kw') }} kW
SoC now:     {{ states('sensor.nimbus_solver_current_soc_pct') }} %
Load now:    {{ states('sensor.nimbus_solver_current_load_kw') }} kW
Solar now:   {{ states('sensor.nimbus_solver_current_solar_kw') }} kW
Import now:  {{ states('sensor.nimbus_solver_current_import_price') }} $/kWh
Direction:   {{ states('sensor.nimbus_solver_current_dispatch_direction') }}
Plan cost:   {{ states('sensor.nimbus_solver_total_cost') }} (model objective, not a bill)
Why:         {{ states('sensor.nimbus_solver_binding_constraint_now') }}
Health:      {{ states('sensor.nimbus_health_report') }} errors
Load source: {{ state_attr('sensor.nimbus_household_load_total_forecast', 'load_forecast_source_used') }}
First period: {{ first.get('time', 'missing') }}
Period hours: {{ first.get('hours', 'missing') }}
Period check: {% if not is_number(start) or not is_number(hours) or hours <= 0 %}missing or invalid period
{% elif clock < start %}future period, not current
{% elif clock >= start + hours * 3600 %}expired period, inspect solve progress
{% else %}covers now, continue the other checks
{% endif %}
Recent errors: {{ state_attr('sensor.nimbus_health_report', 'recent_errors') }}
Recent warnings: {{ state_attr('sensor.nimbus_health_report', 'recent_warnings') }}
Training detail: {{ state_attr('sensor.nimbus_health_report', 'subentry_status') }}
Never trained: {{ state_attr('sensor.nimbus_health_report', 'never_trained') }}
```

The period check uses the published start time and duration, not a guessed solve cadence.
Missing, non-positive or non-finite durations are rejected by this example.
A current period does not prove that the source measurements are fresh.
Check their values and timestamps separately.

### Request and verify one solve

1. Confirm that external dispatch automations are disabled.
2. Confirm that all controllable-load **Device to command** assignments are blank.
3. Record the template output above.
4. Open **Developer Tools → Actions**.
5. Select `nimbus_load.solve_now` from the action picker.
6. Select **Perform action**.
7. Return to **Template** and inspect the output after the solve completes.
8. Reopen the edited number controls to confirm their values.

The action takes no entity target or other fields.
It recomputes the plan. It is not inherently an observation-only action.
The first two steps prevent the configured control paths from using that plan.

| Result | Next step |
|---|---|
| Missing or invalid period, or absent plan | Inspect source availability and training details. Do not enable control. |
| Future or expired period | Inspect solve progress and logs. A successful action call is not proof of a current plan. |
| Entries in `never_trained`, or missing forecast data | Check recorded source history and training progress before retrying. |
| Errors, warnings or missing diagnostic attributes (`None`) | Investigate before treating the check as complete. Empty lists are different from missing attributes. |
| Current period, optimal result and plausible inputs | Complete the remaining first-run checks. This is not permission to enable hardware control. |

Two solves within one period can have identical timestamps and values.
Use the action result and logs to confirm solve execution.
Use the template to inspect the plan, not to prove that its inputs were refreshed.
Avoid repeated calls while a solve is still running.

The following shows selected scalar values from one installation.
It is not the complete template output or an acceptance threshold:

```
Config:      configured
LP status:   optimal
Solve time:  1.17 s
Periods:     202
Horizon:     96.3 h
Capacity:    122.2 kWh
SoC now:     97.52 %
Load now:    0.89 kW
Why:         Grid export pinned at 12.00 kW by P2P export commitment
Health:      0 errors
```

**If capacity is still a placeholder, return to [§7](#7-set-your-real-battery-and-grid-numbers).**
Check power limits too. An `optimal` result can still use incorrect configuration.

---

## 9. Put a dashboard on it

Nimbus ships its own cards, installed automatically with the integration:
there is nothing to copy into `www/` and no resource to register by hand.

| Card | Shows |
|---|---|
| **Control Panel** (`custom:nimbus-dispatch-card-v4`) | The live plan: what it is doing now, why, prices, SoC, upcoming schedule |
| **Topology** (`custom:nimbus-topology-card`) | An animated diagram of power flowing between solar, battery, house and grid. Set it up with [§16](#16-the-topology-diagram) |
| **Scorecard** (`custom:nimbus-scorecard-card`) | Last night's plan against what happened, drawn, and what the learned prices are worth here |
| **Lightstream** (`custom:nimbus-lightstream-card`) | Every tab on [one full-screen page](dashboards.md#lightstream), as a dashboard of its own |
| **Regret** (`custom:nimbus-regret-card`) | Yesterday's score: what the plan captured vs what perfect foresight would have |
| **Forecaster** (`custom:nimbus-forecast-card`) | The Power Signals and Load Forecasts charts, built automatically from your own Loads and Power Signals |

### The fastest way in

**Settings → Dashboards → + Add Dashboard → Nimbus** gives you every standard
tab, filled in for your home and
[kept up to date by itself](dashboards.md#self-updating-tabs).

For a single card of your own, start with a sensor-only **Entities** card.
It needs no mode selector, armed helper or household-specific sensor placeholders.

1. Open **Settings → Dashboards → + Add Dashboard**.
2. Create a new dashboard from scratch and name it **Nimbus**.
3. Open the dashboard and select **Edit**.
4. Select **Add card**, or the add-card control inside a section.
5. Choose the **Entities** card.
6. Add the sensor entities listed below.
7. Save the card and finish editing the dashboard.

The following is optional card-editor YAML, not a complete dashboard configuration:

```yaml
type: entities
title: Nimbus observation
show_header_toggle: false
entities:
  - sensor.nimbus_solver_lp_status
  - sensor.nimbus_solver_current_dispatch_direction
  - sensor.nimbus_solver_binding_constraint_now
  - sensor.nimbus_solver_current_soc_pct
  - sensor.nimbus_solver_current_import_price
  - sensor.nimbus_solver_current_export_price
  - sensor.nimbus_solver_total_cost
```

Use your actual IDs if you renamed these entities.
Do not paste this single-card block into the dashboard's raw configuration editor.
The [Home Assistant card instructions](https://www.home-assistant.io/dashboards/cards/)
explain the card picker and layout differences.

**Expected outcome:** one card displays solver status and plan values.
It has no switches, number controls or dispatch helpers.
Compare its values with the acceptance check before adding advanced cards.

<a id="three-view-dashboard-optional"></a>

### Four-view dashboard (optional)

The [four-view template](dashboards.md#full-four-view-nimbus-dashboard-copy-paste)
adds Control Panel, Topology, Regret and Forecaster.
The Forecaster view needs no entity mapping.
It is not ready to paste unchanged into a new household's installation.

Prepare its entity mappings first:

| Template field | What to do |
|---|---|
| `battery_power_entity` | Replace the placeholder with your measured battery-power entity. Check the sign options in the card reference. |
| `battery_soc_entity` | Use your measured battery SoC entity. |
| `grid_power_entity` | Use measured grid power, not whole-house consumption. Check the card's required units and sign. |
| `solar_power_entity` | Use measured solar power, not a solar forecast. |
| `mode_select_entity` and `armed_entity` | For observation, remove both configuration lines. Do not create dispatch helpers just to complete basic setup. |

If you later use the helper controls, create and configure them before mapping them.
The [card reference](dashboards.md) specifies the helper types and mode options.
An external automation must explicitly implement their meaning.
They do not establish a hardware control path by themselves.

To install the mapped four-view template:

1. **Settings → Dashboards → + Add Dashboard** → "New dashboard from scratch".
   Name it **Nimbus**.
2. Open it, pencil icon (top right) → three-dot menu → **Raw configuration editor**.
3. In this new dashboard only, replace the contents with your mapped block from
   [the four-view template](dashboards.md#full-four-view-nimbus-dashboard-copy-paste),
   **Save**.

![The dashboard edit menu, with Raw configuration editor highlighted](images/setup/raw-config-editor.png)

The dashboard edit menu opens the raw YAML editor.
Use a new dashboard so that you do not overwrite an existing layout.

**Expected outcome:** four views: Control Panel, Topology, Regret, Forecaster.

![Nimbus Control Panel view](images/setup/control-panel.png)

The Control Panel explains the proposed dispatch and displays prices and risk settings.
Its ARMED/OFF toggle controls the helper configured as `armed_entity`.

> **The card toggle is not a built-in hardware interlock.**
> It changes an `input_boolean` helper only.
> Your external dispatch automation must check that same helper and implement a
> safe response when it turns off. It does not stop Nimbus controllable-load commands.

![Nimbus Topology view](images/setup/topology.png)

The Topology view illustrates a two-inverter system with four battery towers.
Its detail depends on the entries you add. [§16](#16-the-topology-diagram) shows
which entry draws which part, and why a new install's diagram is nearly empty.

![Nimbus Regret view](images/setup/regret.png)

The Regret view compares actual performance with modelled alternatives.
`J_REF` is the baseline, `J_ACH` the achieved cost, and `J_STAR` the perfect-foresight cost.
`REGRET` is the gap between achieved and perfect-foresight costs.

![Nimbus Forecaster view](images/setup/forecaster-chart.png)

The Forecaster view shows two charts: Power Signals, and Load Forecasts.
It is the **Forecaster** tab of the standard dashboard, which Nimbus returns when you run
**Get the Nimbus dashboard** (see [Dashboards](dashboards.md); Nimbus never writes a dashboard itself).
Its charts come with Nimbus (Nimbus's own chart card, drawn with ECharts); nothing else to install.
Each series is found automatically from your Loads and Power Signals.
A Load you add later appears without any change.

> **"Custom element doesn't exist"?** Hard-refresh the browser (Ctrl-F5 /
> Cmd-Shift-R). The cards are registered by the integration at startup, and the
> browser caches the old resource list. If it persists, restart Home Assistant.
> The cards never appear under Settings → Dashboards → Resources; that is
> expected, whether Nimbus came from HACS or the Marketplace.
>
> **Still missing after a restart?** Add the cards yourself as a last resort:
> **Settings → Dashboards → ⋮ → Resources → Add resource**, type
> **JavaScript module**, one entry per card:
>
> - `/nimbus_load/nimbus-dispatch-card-v4.js`
> - `/nimbus_load/nimbus-flow-card.js`
> - `/nimbus_load/nimbus-forecast-card.js`
> - `/nimbus_load/nimbus-regret-card.js`
> - `/nimbus_load/nimbus-tabs-card.js`
> - `/nimbus_load/nimbus-topology-card.js`
>
> Then hard-refresh. Each card guards against being loaded twice, so these
> entries don't clash with the copy Nimbus loads itself, and they can stay
> after an update. If you needed this step, please say so on
> [#2513](https://github.com/code-imstillalive/nimbus/issues/2513) with your
> Home Assistant version and browser, so the cause can be found.

> The Regret view stays empty until the quality score is switched on and has had
> a full day to score: see [§15](#15-the-daily-quality-score). An empty Regret card
> on day one is expected, not broken.

### Other views worth building

The four cards above are what Nimbus ships. The reference household adds a few
ordinary-Lovelace views on top, shown here as ideas rather than as something you
have to reproduce:

![Shadow-mode comparison chart](images/setup/solver-shadow-comparison.png)

This example compares a proposed plan with actual operation.
It helps evaluate a change of controller, but it does not prove that the alternative
dispatch was physically achievable.

![Solver parameters and counterfactual](images/setup/solver-fees-counterfactual.png)

This example groups tuning settings with the daily counterfactual.
The counterfactual estimates another dispatch outcome from the configured model.

### If you would rather not use the custom cards

Keep the [sensor-only Entities card](#the-fastest-way-in).
The custom cards and their helper controls are not required to inspect a plan.

---

## 10. What "working" looks like after a week

- Check that plans continue to update across changes in prices, demand and solar output.
- Compare forecasts with measured consumption over several representative days.
- Investigate non-optimal results and unexplained health errors or warnings.
- Review planned costs as model estimates, not settled bills or proven savings.

`sensor.nimbus_solver_total_cost` is the model objective over its horizon.
It can include configured costs, penalties and terminal energy value.
A negative value alone does not demonstrate a financial benefit.

Proceed to Part 2 when the first-run checks pass.
Add one feature at a time and repeat the relevant checks.

---

<a id="part-2--advanced"></a>

# Part 2: Advanced

Everything below is optional. Add one thing at a time and check
`sensor.nimbus_solver_lp_status` is still `optimal` after each.

<a id="11-forecaster-settings--make-the-learning-better"></a>

## 11. Forecaster settings: make the learning better

Open **Configure → Forecaster settings** to change shared model settings.
The basic path can use the defaults. These settings apply across loads and signals.

### Context sensors

Context sensors help the model relate demand to other conditions.
For example, a load can behave differently while the battery charges.

| Field | Why bother |
|---|---|
| Temperature sensor | Additional context for weather-sensitive loads |
| Temperature forecast sensor | Select your weather entity. Nimbus calls `weather.get_forecasts`. |
| Humidity sensor | Smaller effect, same idea |
| Home / away, planned departure and return | While you're away, the forecast falls to the house's base load instead of drifting down over hours, and climbs back before you return |
| Battery / Grid / Solar power sensors | System context |
| Curtailment switch | Only if you have a load run specifically to soak up curtailed solar |
| Measured curtailment signal | If your inverters are ever held back (an export limit), so the solar forecaster doesn't read curtailed minutes as cloud |

> **"Never an optimizer's own plan/forecast"** appears on three of these fields
> and it is not boilerplate. Measured sensors only.

### Tuning

| Field | Default | Change it when |
|---|---|---|
| Forecast horizon (hours) | 97 | Never less than the Solver's 96-hour plan, so every planned hour has a real load forecast. Longer forecasts need more computation. |
| Retrain at this hour | 3 | Choose a quiet hour for model training |
| Days of history to train on | 30 | More = steadier, but slower to adapt to a genuine habit change |
| **Training data source** | Recorder history | **See below** |
| Hybrid: recent days | Not applicable to Recorder-only mode | Used when the source is Hybrid |

> **Match the training window to available history.**
> Recorder retention limits the full-resolution data available for training.
> Requesting 30 days cannot restore records purged after 10 days.
>
> Long-term statistics use hourly summaries where suitable statistics exist.
> They reduce detail for short appliance cycles.
> Hybrid mode combines recent full-resolution data with older statistics.
> Neither option creates history that was never recorded.

<a id="12-loads--learn-one-appliance-at-a-time"></a>

## 12. Loads: learn one appliance at a time

Select **+ Add → Load** for each appliance or circuit you want to forecast.
Examples include hot water, a pool pump and an EV charger.

| Field | Notes |
|---|---|
| **🔴 Power sensor to learn from** | One real circuit/appliance power sensor |
| Fixed schedule start / end hour | Only for a load on a real fixed timer. **24-hour decimal**: `12.5` = 12:30pm |
| Expected power while running (kW) | Used with a schedule. Enter the equipment's actual power. |
| Running above (kW) | For a load that runs in bursts: a washer, an oven, an AC, an EV charger. While it draws at least this much, the forecast holds its current draw for the hold below, then nothing; while it is below this, nothing is forecast for it. Checked every 2 minutes, so a run that keeps going keeps extending and a switch-off clears it. Example: `0.6`. Leave blank to use the learned forecast instead. |
| Hold while running (hours) | How long a running load is forecast to keep going from its latest reading. Default `1`. |
| While off, forecast its usual runs | Only with Running above. Off (the default): nothing is forecast while the load is off. On: the runs it usually makes, learned from its history, are forecast instead. Use it for a load with a regular pattern, such as an AC on hot afternoons. |
| Part of another circuit | Only when another Load's or Power Signal's meter already measures this one: a pool pump wired on Circuit 1, a fridge on the kitchen circuit. Pick that circuit. The Power Flow card then lists this one under the circuit's bubble with its power, and the rest as "other"; the Topology card shows its tile indented under the circuit's. One level only: a circuit with devices under it can't itself be part of another. Removing the circuit unlinks them. For a load that usually runs at 5 kW or more it also changes the forecast: the circuit's learned forecast takes it out and forecasts it as its own part (a car charger inside a whole-house total, say), so a one-off charge isn't learned as house usage and a charge in progress is expected to carry on for a typical length. A smaller one stays in the circuit's forecast. The same question is on a Power Signal whose role is Other. With device setup in `active`, a change here shows once under **Settings → Repairs**; choose **Keep my change** to record it. |

**Expected outcome:** `sensor.nimbus_<name>_forecast` per load, plus the whole-house
roll-up `sensor.nimbus_household_load_total_forecast`. Each Load also gets its own
tile on the topology diagram, with no further setup ([§16](#16-the-topology-diagram)).

> **Load vs Power Signal.** A **Load** is one appliance or circuit. A **Power
> Signal** is a whole-system quantity (total battery power, total solar, the grid
> meter). Same engine, different intent. If unsure: one appliance → Load.

<a id="13-controllable-loads--let-nimbus-switch-things"></a>

## 13. Controllable loads: let Nimbus switch things

**This is the one place Nimbus physically commands your hardware.** Everything else
only reads and plans.

**+ Add → Controllable Load.** Pick a **Kind**:

| Kind | Meaning | Use for |
|---|---|---|
| **Sheddable** | Can be reduced under price pressure, down to an optional floor | Pool heater, a dump load |
| **Deferrable** | Has an energy target and a deadline. Nimbus chooses the planned timing. | Hot water, EV charging |
| **Thermal** | Plans against a temperature constraint. Actual temperature depends on measurement and hardware response. | A tank with a temperature target |

Complete the fields for your chosen Kind. Leave unrelated fields blank.

> **WARNING: Do not use a Nimbus schedule as the only protection for hot-water hygiene.**
> A missed temperature target can create a health risk.
> Retain the equipment's independent hygiene controls and applicable temperature requirements.
>
> **CAUTION: Retain the equipment's independent operating limits.**
> Incorrect commands or rapid cycling can damage equipment.
> Software hold times and activation caps do not replace manufacturer protections.

### The field that makes it act

**"Device to command"**: the entity Nimbus switches:

| Domain | What Nimbus does |
|---|---|
| `switch` | `turn_on` / `turn_off` |
| `water_heater` | `set_operation_mode`: `performance` for on, `eco` for off |
| `climate` | `set_hvac_mode`: your configured mode for on, `off` for off |

Other domains log a warning and receive no command.
Before assigning a device, confirm that it supports the exact modes in this table.
Not every `water_heater` supports `performance` and `eco`.

> **Leave "Device to command" blank during observation.**
> Assigning it enables Nimbus to command the load.
> Verify supported modes, equipment limits and the stop procedure first.

> **For a `climate` device you must also set "HVAC mode to command when ON".**
> Nimbus never guesses it from the device's supported modes. Left blank, ON commands
> are skipped with a warning. OFF still works.

### Safety rails worth setting

| Field | Does |
|---|---|
| Minimum hold between commands (minutes) | Stops rapid cycling |
| Max activations per day | Hard cap, whatever the plan wants |
| Re-send command after (minutes) | Re-send interval, default 15. `0` disables re-sends. Re-sends do not count against the daily cap. A device already set as commanded (a switch on, a water heater's mode, a climate HVAC mode) that isn't drawing power is not re-sent; the log says once a day that it is set but not running. |

### Deferrable, the common case

```
Kind:                   Deferrable
Device to command:      [leave blank for observation]
Deferrable: max power:  3.7      kW
Deferrable: target:     10       kWh by the deadline
Earliest start:         0        (midnight)
Deadline:               6.5      (6:30am)
Done condition:         [configure the actual sensor and threshold]
```

This example describes a planning target, not a safe hot-water operating procedure.
Configure the done-condition sensor and threshold for your equipment.
Do not infer that an energy target proves a hygiene temperature was reached.

Two optional refinements:

- **"Run as soon as it's this cheap"**: allows early delivery below your price threshold.
- **"Don't wait unless it saves at least $X"**: sets the saving required to justify a delay.

The quoted labels match the interface. Select values appropriate to the appliance.

<a id="14-battery-participants--a-second-battery-or-an-ev"></a>

## 14. Battery participants: a second battery or an EV

**+ Add → Battery Participant.** Only for an **additional** battery. Your main
household battery is already configured in Solver settings and is always the `home`
participant: do not add it again.

**Which one is used first.** The home battery. Where two choices cost the same, it is
charged and discharged before a participant. A participant goes first only where that
earns more, for example because it loses less or has to be full by a departure time.

Core fields: name, capacity, SoC sensor, power sensor, **"Positive reading means
charging"** (check a real reading while it is charging: conventions differ by
vendor), max charge/discharge power, min/max SoC, efficiency.

EV-specific fields worth knowing:

| Field | Does |
|---|---|
| Availability sensor | Says whether this participant is here: a `binary_sensor` ("plugged in"), a `device_tracker` or `person` ("at home"), or a `sensor`, `input_boolean` or `switch`. While it is not in an available state, this participant cannot charge or discharge at all |
| States that mean available | Optional, comma-separated, e.g. `Charging, Connected` for a charger status sensor (case is ignored). Blank: `on` for a binary_sensor, input_boolean or switch, `home` for a device_tracker or person. A plain sensor needs its states listed, otherwise it never counts as available. If the entity reported real states for 7 days and none is in the list, a Repair names them |
| Departure hour + Required SoC by departure | Set both to define the planning target. Check availability, achievable charging time and actual SoC before departure. |
| Departure / Required charge by departure (entities) | Each car also gets `time.nimbus_<car>_departure` and `number.nimbus_<car>_required_charge_by_departure`, so you can change them from a dashboard, your phone or an automation without opening Configure; the next plan uses them, with no reload. The departure counts to the minute. A required charge of 0 means no deadline. The latest change wins: a Configure save that changes these fields resets the entities to the form's values. |
| Charger start cost (entity, cars only) | `number.nimbus_<car>_charger_start_cost`, $ per start, default 0.10. The plan pays it each time the car's charging starts, so it keeps charging in steady blocks and only stops and restarts when that gains more than this (with only solar, the house battery and the car are worth almost the same, and the charger used to switch on and off). Raise it for calmer charging; 0 turns it off. Starts are counted for the next 6 hours of the plan; any charging after that costs one start, whatever its rate. |
| Charger minimum (entity, cars only) | `number.nimbus_<car>_charger_minimum_kw`, kW, default 1.4 (6 A on one phase; a three-phase charger's 6 A is about 4.1). While the plan charges the car it charges at no less than this, so the charger is never asked for a rate it cannot hold. It is never more than the charger can give in that period, and the last few minutes before the car is full may be planned below it. It applies to the next 6 hours of the plan; further out the plan may show less, and holds the minimum once that time is within 6 hours. Used only while Charger start cost is above 0. |
| Car awake draw while charging (entity, cars only) | `number.nimbus_<car>_car_awake_draw_kw`, kW, default 0 (off). What the car draws at the wall while it is awake to charge, on top of the charge itself, so a slow charge (awake for longer) costs what it really does. The plan counts it as load while the car charges in the next 6 hours, and further out as if the car charged at its full rate. Leave it at 0 if the car's charging efficiency was measured from wall to battery: the draw is already in it. |
| Live charge-limit entity | Uses the vehicle's charge limit instead of the configured Max SoC for that solve |
| Trip calendar | Include distance in the event title, such as "Trip to Brisbane 120 km". Events without distance are ignored. |
| Take trip energy out of the battery (experimental) | Off by default. With a Trip calendar set, the plan lowers the car's battery by each trip's energy while the event runs, so it shows how empty the car comes back and how much room it then has. The car counts as away from the start of the plan period it leaves in until the event ends, and every trip in the plan gets its own charge target, not only the next one. The driving has no price and is not part of the house's use. If a second trip is too soon after the first to charge for, the plan charges what it can and publishes the shortfall. A trip that needs more than the car holds stops at its Min SoC, as the car has to charge on the way. If an availability sensor says the car is home during an event, that trip is left out. A charge or discharge power forecast entity still decides when the car can be used |
| Shared charger group + max kW | Constrains combined planned charging power for a shared charger. Its batteries all charge or all discharge in a period: one is never charged from another through the charger |
| Report as | Whether this battery is a car. A car gets the charger start cost and charger minimum (0.142.0), and flex telemetry reports it as a vehicle. *Automatic* (the default): a car when a Departure hour, a Trip calendar, a charger session entity or a charger-car entity is set, otherwise a stationary battery. *Vehicle* or *Stationary battery* overrides that |
| Charging is in the whole-house meter | The plan's current period uses the live Whole-house cross-check sensor as the house load, and the forecast on that sensor learns from its history. If the meter includes this battery's charging, it is taken off both, so a car charging inside the house is not counted twice. *Automatic* (the default): taken off only while the meter reads at least that much (with 0.5 kW or 10 % of room for the two sensors updating at different moments), because a charge bigger than the whole meter cannot be inside it. *Inside* always takes it off. *Outside* never does: choose it for a charger the meter never sees, such as a DC charger on the inverter's DC side, where Automatic could still take off a small charge while the house uses more (a 1.4 kW DC charge against a 2 kW meter reads as 0.6 kW of house). With two cars on Automatic, the meter's room is shared out in the order the participants were added Set its **Availability sensor** too if it also charges elsewhere: while that says it is away, its charging is not taken off. |
| Power of the charger inside the meter (optional) | For a car that uses two chargers, one inside the whole-house meter and one outside it (an AC wallbox and a DC charger). Name the power sensor of the one inside: its reading is taken off the meter, instead of the car's own charging, and the setting above is not used. Two cars that share it can name the same sensor |
| That charger sensor is right since (optional) | Only when that sensor was wrong before some day, for example because it also counted the other charger. Hours before this day in which it shows charging are left out of what the house forecast learns from; the rest of the history stays. Blank: always trusted |

### Where the car is plugged in, and when it can be used

By default a participant is either available, or (while its Availability sensor
says it is not) left out of the next hour and planned as usual after that. The
optional fields below tell the plan more: which charger the car is on, whether
its session is running, when it will be back, and what it can still discharge.
Leave them all blank and nothing changes.

Every time below is measured from each solve, so a window keeps moving out
until the car is really plugged in, moved or replugged. A charge or discharge
the plan places after a window is a real plan action: it is carried out when
the car is there, and re-planned otherwise.

| Field | Does |
|---|---|
| Away hours | How long a car that is not available is left alone before the plan counts on it again. Blank: 1 hour |
| Return-by time | An `input_datetime` helper or timestamp sensor. While the car is not plugged in, the plan counts on it from this time if that is later than the away hours. Plugging in always wins; a past or empty time does nothing |
| This car is the one on the charger | For two cars that share one charger whose own entities do not say which car is on it: an entity that is on while this car is the one, for example a template binary sensor that matches the charger's reading of the connected car's charge level to this car's. The car then counts as on the charger only while the Availability sensor (if set) and this both say so |
| Session running sensor + its states, or a reading above | A charge switch, a charger status sensor (list its states, e.g. `Charging, Discharging`), or a power sensor with *Session running: reading above* (0 for any power; the size of the reading counts, so negative power does too). Plugged in with the session off, the car is left alone for the away hours, then planned as usual |
| Second charger: on-it sensor + its states, or a reading above | For a car that also uses a slower or charge-only charger. The Availability sensor is for the main charger (the one *Max charge power* and *Max discharge power* describe); this says the car is on the second one. A charger with nothing but a power sensor: choose that and set *Second charger: reading above* |
| Second charger: this car is the one on it | As above, for the second charger. With the on-it sensor both must say so; it also works by itself |
| Second charger: max charge and discharge power | That charger's own limits. Leave discharge blank for a charge-only charger |
| Second charger: swap hours | On the second charger, the plan uses its limits for this long, then counts on the main charger again. Blank: 2 hours |
| Second charger: after the swap hours | *Charge and discharge on the main charger* (blank means this), or *Discharge only on the main charger*: the car keeps charging at the second charger's rate and only its discharge moves to the main charger |
| Second charger: stays on it until | An `input_datetime` helper or timestamp sensor that keeps the car on the second charger until a later time |
| Plugged-in-only window: start and end | A daily window in which nobody moves a car, e.g. 22:00 to 06:00. In the current or next one a car has only what it is plugged into now: nothing if it is not plugged in, the second charger's limits if it is on that. Later nights are not restricted. Set both or neither |
| Discharge budget per plug-in (kWh, or Ah) + Discharged this plug-in sensor | For a car that ends a discharge session by itself after so much energy and needs replugging. Enter the budget in kWh, or in Ah for a car whose limit is in amp-hours (the Ah figure wins). The sensor counts what this plug-in has discharged, in kWh, Wh or MWh, or in Ah or mAh, by its unit, and must go back to 0 on a replug: that is how the plan knows a new plug-in has begun |
| Pack voltage, or a pack voltage sensor | Converts an Ah budget and an Ah counter to kWh (Ah x V / 1000). The sensor is used while it reads; otherwise the entered figure. With neither, an Ah budget is not applied |
| Assume a replug every | Blank: the plan never assumes a replug. Set (hours): the plan may count on one more plug-in's budget per interval |
| Charge / discharge power limit forecast | An entity (sensor, input_number or number) whose `forecast` attribute says how much the car can charge, or discharge, in each period ahead, in kW or W: for example a template that reads 25 while the car is on a DC charger, 11.52 on an AC one and 0 on neither, with the hours ahead in its forecast. Each period's limit comes from it, under *Max charge power* / *Max discharge power*, and under whatever the fields above already set for that period. With no forecast, its reading now holds for every period; an entity that can't be read changes nothing. With either set, the forecast decides when the car can be used, so the away hours do not apply |

What the plan gives the car in each state:

| The car is | Next hours | After that | In the current or next plugged-in-only window |
|---|---|---|---|
| On its charger, session running (or no session sensor) | Its own limits | Its own limits | Its own limits |
| On its charger, session off | Nothing for the away hours | Its own limits | Its own limits |
| On its second charger | The second charger's limits for the swap hours | The better of the two chargers' limits | The second charger's limits |
| Not plugged in | Nothing for the away hours, or until the return-by time if later | The better of the two chargers' limits | Nothing |

With a discharge budget, the plan never counts on more than the car can
deliver without someone replugging it:

- **No replug interval (the default).** A car on its charger has what is left
  of this plug-in for the whole plan. Spent (under 0.1 kWh left), it discharges
  nothing until its counter goes back to 0. A car that is away or on its second
  charger gets one plug-in's budget from when it is planned back.
- **With *Assume a replug every* set.** What is left covers the first interval
  and the current or next plugged-in-only window. Each later interval gets one
  plug-in's budget at most, so a three-hour evening window with a 45-minute
  interval is planned at four plug-ins, not at the charger's full power. Spent,
  the first interval is nothing, and it keeps moving out until the car is
  really replugged.

While a car is on its second charger it is left out of its *Shared charger
group*'s power limit, so one car can charge on each charger at once.

Limits of this model:

- One battery stands for the car on either charger. Once the plan may assume
  the car can be moved, the shared charger's limit applies to it again, so two
  cars are not planned on the main and the second charger at once that far
  ahead.
- Which car is on a shared charger is read from the entity you give it; Nimbus
  does not work it out from the charger's own readings.
- The daily quality score's best-possible plan does not apply these fields
  yet, so it can assume more of a car than the live plan did.

The plan re-solves about 10 seconds after any of these entities changes
([How Nimbus updates](how-nimbus-updates.md)). A participant's diagnostics
download shows the state the plan read (`ev_availability`).

Each battery's planned power now is on its own sensor,
`sensor.nimbus_solver_battery_N_kw` (positive = discharge, negative = charge),
beside `sensor.nimbus_solver_battery_N_soc_pct`; slot 0 is the home battery.
When Nimbus drives the house inverter ([Going live](going-live.md)), it follows
the home battery's own share only.

## 15. The daily quality score

Nimbus can score **yesterday's real dispatch against a perfect-foresight oracle**
and publish `sensor.nimbus_solver_quality_report`. The headline number is **EPR**:
the percentage of theoretically-available value you actually captured. This is what
feeds the **Regret** dashboard view.

**To turn it on**, fill these three in Solver settings screen 3: **all three, or
there is no score at all**:

1. Household load forecast sensor (already set in Part 1)
2. **Real, measured solar power sensor**: a measurement, not a forecast
3. **Real, measured net battery power sensor**

Plus one checkbox that matters enormously:

> **Check the measured battery sensor's sign during known charging and discharging.**
> Tick **"Tick ONLY if your battery sensor reports positive = charging"** only when
> that describes the source. Leave it unticked for positive discharge.
> An incorrect sign corrupts the score. A negative EPR alone does not prove a sign error.

**Expected outcome:** after the next midnight, `sensor.nimbus_solver_quality_report`
holds a percentage plus a `history` attribute with per-day detail, and the Regret
card fills in.

> **Treat scores as conditional on their inputs.**
> Incomplete measurements, tariff data or settlement data can affect the result.
> A negative score can also represent underperformance against the baseline.
> Check the report details before changing the sign setting.

## 16. The topology diagram

The Topology card ([§9](#9-put-a-dashboard-on-it)) draws your switchboard:
inverters with their PV strings and battery towers on the left, one tile per Load
on the right, and the grid above. It builds that picture from your Nimbus entries,
not from the card's YAML. The documented card config stays `switchboard: {}` and
`inverters: []`.

Once Nimbus holds any Topology setting, the card's own `switchboard` and
`inverters` entries are **ignored** (#1702). To change a sensor, change it in
Nimbus → Configure → Topology diagram settings, and the card follows. The card's
visual editor shows those sensors read-only and lists any of the card's own
entries it is ignoring, with a button to remove them.

> **The diagram is not built from your Energy dashboard.** You add each entry
> below by hand. A few form fields are pre-filled from the Energy dashboard: see
> [What is pre-filled for you](#what-is-pre-filled-for-you).

### What the diagram reads

| Part of the diagram | Comes from | How to add it |
|---|---|---|
| Inverter bar: name, DC power, battery flow | A **Power Source** entry | **+ Add → Power Source** |
| Solar: one box per string | A **PV String** entry assigned to a Power Source | **+ Add → PV String** |
| Battery: one box per tower, with SoC | A **Battery Tower** entry assigned to a Power Source | **+ Add → Battery Tower** |
| One tile per appliance, live and forecast | Every **Load** ([§12](#12-loads--learn-one-appliance-at-a-time)), automatically | **+ Add → Load** |
| One dashed row per controllable load: commanded on/off and today's energy against target | Every **Controllable load**, automatically | Nothing extra |
| An EV as its own source and battery | Every **Battery participant**, automatically | Nothing extra |
| Grid box: live power and arrow direction | The **Power Signal** whose **Role** is **Grid**, else the Forecaster's **Grid sensor** | Nothing extra; optionally **+ Add → Power Signal**, Role **Grid** |
| Battery share of the switchboard colour | The Power Signal whose Role is **Battery** | **+ Add → Power Signal**, Role **Battery** |
| Buy and sell price on the Grid box | The Solver's import and export price fields ([§6](#screen-2-of-3--solver-grid-prices)) | Nothing extra |
| Today's kWh figures | **Configure → Topology diagram settings** | Optional: step 8 below |
| Whole-house headline, live / forecast | The Solver's whole-house sensor and household load forecast, automatically | Optional: step 7 below replaces it |

The diagram does **not** read:

- **The whole-house Power Signal from [§5](#create-the-whole-house-load-signal).**
  Its Role is Other, and the diagram uses only the Grid and Battery roles. The house
  shows in the headline instead, from the Solver's whole-house sensor (step 7).
- Power Signals with Role **Solar**, **Other**, **Temperature** or **Humidity**.
  Solar on the diagram comes from PV Strings. Power Signals, including the
  whole-house one, appear on the Forecaster card instead
  ([§9](#9-put-a-dashboard-on-it)).
- Controllable Loads ([§13](#13-controllable-loads--let-nimbus-switch-things)). Only
  Loads get a tile.

### What you see after Part 1

Part 1 adds no topology entries. What the card draws then depends on screen 3 of
the Solver wizard ([§6](#screen-3-of-3--solver-solar--load-forecasts)):

- **You filled in the measured solar or battery power sensor** (the quality-score
  fields, [§15](#15-the-daily-quality-score)): Nimbus draws a stand-in inverter
  named **Nimbus**. It has a PV string from the solar sensor, if you set one, and
  a battery tower from the Solver's SoC sensor.
- **You left both blank:** there is no inverter to draw, so the card shows the
  empty-state banner (below).

Each Battery Participant ([§14](#14-battery-participants--a-second-battery-or-an-ev))
adds a stand-in inverter and tower of its own, so with one there is no banner.

Either way, the Grid box shows `—` until a Grid-role Power Signal exists
(step 1), and there are no Load tiles until you add a Load (step 6).

> **The stand-in disappears when you add a real Power Source.** Until then, any
> PV String or Battery Tower you add (including the PV Strings *Find my panels*
> makes for the solar forecaster) is drawn under the stand-in, in place of its own
> solar sensor or battery. Once a Power Source exists, assign each PV String and
> Battery Tower to its Power Source.

### The empty-state banner

When the card has no inverter to draw, it shows this banner:

> No topology configured. Nimbus hub → Configure → add a Power Source, PV Strings
> and Battery Towers; this card fills in automatically.

It means there is no Power Source entry and no stand-in. Load tiles and the Grid
box still draw underneath it. Despite its wording, Power Source, PV String and
Battery Tower are **+ Add** buttons on the Nimbus integration page
([§4](#4-add-the-integration)), not items in the **Configure** menu.

The banner also appears on a Nimbus release without `sensor.nimbus_topology_config`,
or when that entity is disabled.

### What is pre-filled for you

Nimbus reads Home Assistant's Energy dashboard configuration in three forms:

| Form | Fields it pre-fills | From the Energy dashboard's |
|---|---|---|
| **Configure → Topology diagram settings** | Import, export and solar energy today; battery charged and discharged today; the two fallback price fields | Grid, solar and battery energy sources, and the grid's price entities |
| **Configure → Solver settings**, screens 1 and 2 | Battery State of Charge; import and export price | Battery SoC entity; the grid's price entities |
| **+ Add → Battery Tower** | State of Charge sensor | The first battery source whose SoC entity reads in % |

These are suggestions. They fill only empty fields, you can change them, and
nothing is saved until you submit the form. A saved value is never overwritten.

Not pre-filled: **House load energy today**. No Power Source, PV String, Load or
Power Signal entry is created from the Energy dashboard, and those forms are not
pre-filled from it. That is tracked in
[#1528](https://github.com/code-imstillalive/nimbus/issues/1528).

> **Check the kWh suggestions.** The Energy dashboard usually holds lifetime
> totals. These fields want energy for today. If a suggested sensor does not reset
> at midnight, create a daily **Utility Meter** helper from it (**Settings →
> Devices & Services → Helpers**) and select the helper instead.

Detected without any entry or setting: Load tiles, the Grid-role and Battery-role
Power Signals, the Solver's prices, and the stand-in inverter.

### Build a complete diagram

These steps end with a diagram that shows solar, battery, house, grid and at
least one Load. Do them in order. Steps 1 to 6 use the **+ Add** buttons on the
Nimbus integration page ([§4](#4-add-the-integration)).

1. **Grid.** **+ Add → Power Signal**.
   - **🔴 Sensor to forecast** → your measured grid power sensor, W or kW. Positive
     must mean importing, negative exporting.
   - **Role** → **Grid**.

   One sensor can back only one Load or Power Signal. If an entry already uses
   your grid sensor, reconfigure that entry and set its Role instead.
2. **Battery flow (optional).** **+ Add → Power Signal** on your measured total
   battery power sensor, positive = discharging, with **Role** → **Battery**. It
   colours the switchboard by the battery's share of the supply.
3. **Inverter.** **+ Add → Power Source**, once per inverter.
   - **🔴 Name**: the label shown on the diagram.
   - **Battery power sensor**: this inverter's own battery power, positive =
     discharging. Leave blank for a solar-only inverter.
   - **Total DC power sensor**: optional. Without it, an inverter passing solar
     through to a full battery can look idle.

   Add the Power Source before its strings and towers. Their forms list only Power
   Sources that already exist.
4. **Solar.** **+ Add → PV String**, once per string.
   - **🔴 Power sensor for this string**: a string-level sensor, not the
     inverter's total.
   - **Label on the diagram**: optional.
   - **Power Source this string is wired through** → your inverter. A PV String
     without a Power Source is saved but not drawn.
5. **Battery.** **+ Add → Battery Tower**, once per tower. Every field is
   optional, but set these two:
   - **State of Charge sensor (%)**: can be pre-filled from the Energy dashboard.
     The tower takes its name from this sensor's name.
   - **Power Source this tower belongs to** → your inverter.

   > The form says you can leave the Power Source blank when you have only one.
   > The diagram does not draw a tower without one, so select it anyway.
6. **A Load.** **+ Add → Load**, as in
   [§12](#12-loads--learn-one-appliance-at-a-time). Its tile appears as soon as its
   forecast entity exists, before training finishes. Keep the forecast's default
   entity ID: the card finds Loads by the `sensor.nimbus_<your_sensor_name>_forecast`
   pattern and reads the live value from the source sensor named inside it.
7. **House (optional).** The headline already shows the Solver's whole-house
   sensor and household load forecast. To show different ones, open the
   Topology card's YAML in the dashboard editor and add a `whole_house` block:

   ```yaml
   type: custom:nimbus-topology-card
   switchboard: {}
   inverters: []
   whole_house:
     live: sensor.<your_sensor_name>
     forecast: sensor.nimbus_<your_sensor_name>_forecast
   ```

   `live` is the measured whole-house power sensor you chose in
   [§5](#create-the-whole-house-load-signal). `forecast` is the forecast that
   Power Signal created. Use your actual entity IDs.
8. **Today's kWh (optional).** **Configure → Topology diagram settings**. Every
   field is optional, and submitting the form blank is valid.
   - Import and export energy today appear on the Grid box.
   - Solar, battery charged, battery discharged and house load today appear in the
     whole-house headline, so they need step 7.
   - The diagram reads these fields only once it has an inverter, real or stand-in.
   - The two price fields are a fallback. The card uses them only when the
     Solver's own price fields are empty.

**Expected outcome:** the Grid box at the top with live power, buy and sell
prices, and today's kWh after step 8; your inverter with its strings and towers on
the left; a tile per Load on the right; the whole-house headline at the top left;
no banner.

If an entry does not appear, refresh the browser page. Then open
`sensor.nimbus_topology_config` in **Developer Tools → States**. Its state is the
number of inverters the card can draw, and its attributes list every Power Source,
PV String and Battery Tower it read.

The card's own YAML options are in the
[Topology card reference](dashboards.md#nimbus-topology-card-customnimbus-topology-card--topology).

## 17. Tuning knobs

All live `number.nimbus_solver_*` entities, editable any time, no wizard, no restart.

| Group | Entities |
|---|---|
| Battery | `capacity_kwh`, `soh_percent`, `min_soc_percent`, `max_soc_percent`, `max_charge_kw`, `max_discharge_kw`, `efficiency_percent` |
| Grid | `max_import_kw`, `max_export_kw`, `flat_fee_rate`, three `network_fee_*` blocks, `network_fee_default_rate` |
| Economics | `charge_cost`, `discharge_cost`, `degradation_cost_per_kwh`, `salvage_value` |
| Risk | `risk_aversion`, `import_price_risk_aversion`, `export_price_risk_aversion` |

The two most useful:

- **`salvage_value` ($/kWh)**: what energy left in the battery at the end of the
  horizon is worth. Too low and Nimbus happily empties the battery at the horizon
  edge. Compare the resulting plan before changing this value again.
- **`degradation_cost_per_kwh`**: a real wear cost per kWh cycled. Raise it if
  Nimbus cycles the battery harder than you are comfortable with for small gains.

> **Change one at a time**, and give it a day. These interact.

### The Solver tab's Features switches

The Solver tab's **Features** card has eight settings
([#1914](https://github.com/code-imstillalive/nimbus/issues/1914)). Four are
worth settling on day one; the other four cost something, and are for a reason
you already have.

**Default tier: set these and leave them.**

| Setting | Shipped | Recommended | Why |
|---|---|---|---|
| Calibrated objective | On | On | When two plans cost the same, the plan goes to the steadier one. It never overrides a real cost difference, and on/off decisions are settled on cost alone first. |
| Auto-include solar | Off | On, if you use Solcast or Open-Meteo Solar Forecast | Picks up Solcast's forecast (today to day 7) and Open-Meteo Solar Forecast's (today to day 7) without you naming their sensors. Nimbus finds them through the integration itself, whatever the sensors are called. With more than one Open-Meteo entry, none is read, because Nimbus can't tell which is your site. With both integrations, their forecasts are blended, not added. A source you have already named isn't counted twice. |
| Own dispatcher: dry run | Off | On | Records what Nimbus's own dispatcher would send, in `sensor.nimbus_solver_dispatch_dry_run`, and sends nothing. It has no write path, so it can't move your battery. If an automation of yours drives the battery from the plan, it keeps doing so either way. |
| Load forecast source | off | off | `off` plans on Nimbus's own load forecast. `measure` only reports which forecast would have done better; `blend` and `persistence` change the plan, so try `measure` first. |

**Advanced tier: each one has a measured cost.**

| Setting | Shipped | What it costs | Turn it on when |
|---|---|---|---|
| Flex signals (slower) | Off | Each solve is about **9× slower**: on one live install the median solve went from 1.16 s to 10.30 s, held for five hours, and nothing failed. On a large enough problem (many periods, many on/off decisions), the plain solve can already approach the solver's 60 s limit, and this is the switch most likely to push it over. | You want the flexibility ranges in `sensor.nimbus_flex_signals`. Watch your solve times after switching it on: a 9× rise is expected; a solve that runs past the next cycle is not. |
| Offer curve | Off | **7 extra re-solves per direction**, every cycle. | You want `sensor.nimbus_offer_curve`, how the plan's grid use would respond to a different price. |
| Nowcast measurement | Off | A recorder history read each time the first two forecast periods disagree. It never changes a plan. | You are helping answer an open forecast question ([#1259](https://github.com/code-imstillalive/nimbus/issues/1259)). Turn it on deliberately, and off again once the data is in. |
| Score controllable loads | Off | Changes your published score and regret, and which way it moves them can't be predicted from the code. | You have controllable loads configured and want to compare the score with them re-timed. With none configured it changes nothing. |

## 18. Optional inputs

Everything you left blank in Part 1, in rough order of usefulness:

| Field | Add it when |
|---|---|
| 2nd/3rd price or solar source | You have an independent forecast. Differences between sources inform the model's uncertainty. |
| Richer per-5-minute price forecast | Your retailer publishes one |
| Regional wholesale spot forecast / history | Australian NEM only: extends the price plan beyond your retailer's horizon |
| Whole-house cross-check sensor | The house load for the plan's current period (less what Battery Participants are charging now), and a live check against the forecast |
| DNSP dynamic import/export limits | You are on a dynamic connection (e.g. Open Dynamic Export) |
| Price-spike alert entity | Your retailer has a named spike product. The plain $/kWh threshold works without it |
| P2P/VPP settlement history | Your retailer pays a real export bonus: improves score accuracy |
| Price-event simulation sensor | A test input enabled by `switch.nimbus_solver_price_event_enabled`. See the warning below. |
| Weather forecast sensor | Purely for the dashboard's temp/humidity chart |

**Disable hardware control before testing simulated prices.**
An enabled simulation changes the plan that external automations can consume.
End each simulation window with an explicit `0`.
Otherwise, its step value continues into later periods.

## 19. Services you can call

From Developer Tools → Actions, or any automation:

**Configure → Device setup** does the same from the hub's own settings, with no actions to type: in `legacy`, a **dry run** of what the device setup would build from your settings, and a tick to move to `shadow` when it is clean; in `shadow` or `active`, **Review what Nimbus finds** (new sources, renames and new devices ticked, an alternative to a source you confirmed never; solar or a battery that may be one you already have is asked about on its own page, with nothing ticked, and the answer can be taken back there), **Edit a source** (choose another sensor for one thing a device measures; Nimbus checks it reads, with its unit, before saving), **Control** (allow Nimbus to run a controllable load, one load at a time, recorded with who and when; untick to stop it at once; finishing setup never allows it) and **Mode**. The actions below remain for automations.

Three of these change your settings, so only an administrator can run them: `nimbus_load.set_controllable_load`, `nimbus_load.device_contract_set_mode` and `nimbus_load.device_contract_confirm`.

| Service | Does |
|---|---|
| `nimbus_load.retrain` | Force an immediate retrain. Blank entity = everything |
| `nimbus_load.solve_now` | Run one solve immediately: useful on a real price change rather than guessing a cron time. If a solve is already running, one more runs straight after it |
| `nimbus_load.compute_quality_report` | Score any past window on demand |
| `nimbus_load.rescore_history` | Re-score the last N days after a formula change. **Each day is a full oracle solve: start with 2 or 3** |
| `nimbus_load.flex_telemetry_record` | Returns a nem-flex-telemetry v2.0 record. Needs `switch.nimbus_solver_flex_signals_enabled` on, which costs real solve time. Each Battery Participant is reported with `kind` `ev` or `stationary_battery` by its *Report as* setting (§14); on *Automatic*, `ev` when a departure hour, a trip calendar, a session or charger-car entity is set |
| `nimbus_load.device_contract_preview` | A dry run of the new device setup on your install: which devices it would build, any conflict between your settings, and every setting that would change (none, on a clean install). Changes nothing |
| `nimbus_load.device_contract_set_mode` | `shadow` keeps a copy of the device setup alongside your settings, and is refused unless the dry run is clean. `legacy` goes back. `active` (from `shadow`, on a clean dry run) puts the device setup in charge; entering it changes no setting. Going back to `legacy` leaves your settings as they are. In active, a setting you change elsewhere raises a Repair: *Keep my change* or *Restore*. In active, the Forecaster's power inputs, the Solver's solar forecast and whole-house load forecast, and an import or export price sensor that isn't a recognised provider's are read through the device setup: the same sensors as before, plus Open-Meteo and Solcast when auto-include is on. A setup imported before 0.94.492 keeps the Solver's own solar and load readings until it is imported again. The same choice is `select.nimbus_device_setup_mode`, on the Solver tab under the price-safety cards. Its attributes give the dry run's counts, and `dry_run_problem_list` names each problem by its code and where it is in the setup. In shadow or active, a power sensor with no unit, or a misspelt one, raises a Repair asking whether it reads W or kW (fixing the sensor's own unit clears it too); active waits until each is answered. `sensor.nimbus_device_readiness` says how many of Nimbus's four functions (observe, forecast, plan, score) are ready, and for each one that is not, what it needs and what would satisfy it; a model still training reads `training`, not a fault |
| `nimbus_load.device_contract_discover` | What Nimbus finds from your Energy Dashboard and recognised price providers (LocalVolts v2, Amber Express, Amber Electric): the devices and sources it proposes, the questions it needs answered, and what it read but did not use. With a stored device setup, the differences against it: a source for something the setup already reads is offered as an alternative, never asked again as a question. When the Energy Dashboard lists several grid import (or export) statistics, Home Assistant adds them together, so Nimbus names them and binds none rather than asking you to pick one. Changes nothing |
| `nimbus_load.device_contract_confirm` | Saves what you accepted from discovery as a new revision of the device setup, in shadow or active mode. Anything discovery did not offer, or a source Nimbus cannot read with its unit and adapter, refuses the whole confirmation and changes nothing |

## 20. Actually driving your battery with the plan

Nimbus publishes the plan. An external automation translates it into
device-specific commands. This section defines the checks that automation needs,
not a ready-to-use controller.

### Plan power and direction

The state of `sensor.nimbus_solver_battery_forecast` is planned net battery power
for the current period, in kW at the AC side of the inverter.
Its sign is fixed:

| Value | Meaning |
|---|---|
| Positive | Discharge |
| Negative | Charge |
| Zero | No net battery power |

The plan attributes declare `battery_kw_side: AC` and
`battery_kw_sign_convention: positive_discharge_negative_charge`.
These values come from the [plan publisher](https://github.com/code-imstillalive/nimbus/blob/main/custom_components/nimbus_load/solver_publish.py).
Compare the proposed direction with `sensor.nimbus_solver_current_dispatch_direction`.
Your inverter's measurement and command signs can differ from Nimbus's sign.
Verify the conversion against the hardware documentation.

### Observe without enabling control

1. Keep external dispatch automations disabled.
2. Leave every controllable load's **Device to command** field blank.
3. Turn on `switch.nimbus_solver_dispatch_dry_run`.
4. Review `sensor.nimbus_solver_dispatch_dry_run` in History.
5. Compare the recorded plan with actual measurements.

**The dry-run switch is a recorder, not a global stop switch.**
It does not disable external automations or controllable-load commands.
The dashboard's `armed_entity` helper also needs an explicit check in your automation.
See the [observation path](https://github.com/code-imstillalive/nimbus/blob/main/custom_components/nimbus_load/solver_runtime.py)
and [card configuration](dashboards.md) for these separate mechanisms.

### Control-readiness gate

The [Going live](going-live.md) guide walks through these steps, with a
ready-made automation blueprint that covers the automation's side of this
list.


Before a supervised trial, verify each item:

- [ ] The first-run acceptance checks in [§8](#8-check-it-actually-worked) pass.
- [ ] Only one controller has authority to command this equipment.
- [ ] The automation requires explicit arming and has a tested stop action.
- [ ] Unknown, unavailable, non-numeric and stale plans cannot issue a power command.
- [ ] A watchdog detects stale plans even when no new state event arrives.
- [ ] The automation checks plan status, current-period timestamps and source availability.
- [ ] Device-side power, SoC and connection limits remain enforced independently.
- [ ] Sign conversion, units and command acknowledgement have been checked.
- [ ] A deadband, direction debounce and minimum dwell prevent rapid mode changes.
- [ ] Restart, communication failure and disarming invoke a defined hardware-safe fallback.

Do not convert invalid data to `0` and treat it as a valid plan.
Do not rely only on a debounce of the raw power state.
Frequent plan changes can restart that timer without producing an accepted command.
Choose timing and stale-data limits for your equipment and observed update cadence.

### First supervised trial

1. Confirm that the independent equipment protections are active.
2. Test the stop action before enabling scheduled commands.
3. Enable one control path at a time.
4. Observe actual power, SoC and command acknowledgement.
5. Stop the trial if measurements do not match the intended command.

Use your equipment's approved fallback procedure after stopping.
Disabling an automation does not necessarily clear the last inverter command.

---

# Reference

## Troubleshooting

### `sensor.nimbus_solver_config` is not `configured`

The Solver wizard did not complete. Re-run **Configure → Solver settings** all the
way through screen 3.

### `sensor.nimbus_solver_lp_status` is not `optimal`

| Status | Meaning | Fix |
|---|---|---|
| `infeasible` | Constraints contradict each other | Usually min SoC > max SoC, an impossible deferrable target/deadline, or a grid limit of 0. Check your `number.nimbus_solver_*` values |
| `unknown` / absent | No usable solve result is available | Check input availability and logs, including dependency installation errors |
| missing entirely | Solver never started | Confirm `sensor.nimbus_solver_config` is `configured` |

### The plan looks wrong / nonsensical

In order:

1. Check capacity, SoH and power limits against [§7](#7-set-your-real-battery-and-grid-numbers).
2. Remove individual circuit forecasts if you intend to use the household source.
3. Check that the load input is a Power Signal forecast, not the Solver output.
4. Read `sensor.nimbus_solver_binding_constraint_now`.
5. Compare units, timestamps and values with independent source measurements.

### A forecast sensor reads `unknown`

Check progress while the initial model trains:

- Does the **source** sensor have real Recorder history? Nimbus cannot learn from
  nothing.
- Is `purge_keep_days` shorter than "days of history to train on"? See the purge
  trap in [§11](#11-forecaster-settings--make-the-learning-better).
- After checking the inputs, call `nimbus_load.retrain` once and inspect the log.
- Check `sensor.nimbus_health_report` for `subentry_status` and `never_trained`.
  These show training progress and entries without a trained model.

### A controllable load is not being switched

1. Is **"Device to command"** actually set? Blank means plan-only, by design.
2. Is the device a `switch`, `water_heater` or `climate`? Nothing else is supported,
   and an unsupported domain logs a warning.
3. `climate` device → is **"HVAC mode to command when ON"** set? Blank means ON
   commands are skipped.
4. Hit the **max activations per day** cap?

### The dashboard cards do not render

Hard-refresh the browser (Ctrl-F5 / Cmd-Shift-R). The cards are registered by the
integration at startup and the browser caches the old resource list. If it persists,
restart Home Assistant.

Nimbus loads its cards itself, so nothing appears under **Settings → Dashboards →
Resources**; an empty list there is normal. If a card still shows "Custom element
doesn't exist" after a hard refresh and a restart:

1. Open `http://<your Home Assistant>/nimbus_load/nimbus-flow-card.js` in the
   browser. You should see JavaScript; if not, reinstall Nimbus and restart.
2. As a workaround, add the card yourself under **Settings → Dashboards →
   Resources → Add resource**: URL `/nimbus_load/<card>.js` (for example
   `/nimbus_load/nimbus-dispatch-card-v4.js`), type **JavaScript module**. It does
   not conflict with what Nimbus loads.
3. Please tell us in [#2513](https://github.com/code-imstillalive/nimbus/issues/2513)
   (Home Assistant version, browser, and whether your dashboards are in YAML
   mode): one tester needs this and we have not reproduced it yet.

### The quality score is missing or impossible-looking

- **Missing**: all three real-measurement sensors must be set: load, real solar
  power, real battery power. Any one blank means no score at all.
- **Unexpected**: verify measured power signs, units, data coverage and tariff or
  settlement data. A negative EPR alone is not proof of a configuration error.

### Nothing works after an update

Restart Home Assistant after an update.
If the problem persists, record both versions and the error before changing configuration.

## Every check in one place

Use the complete [paste-ready check in §8](#a-paste-ready-template-check).
It includes the active load source, current-period coverage and health details.
The same section explains how to request and verify one solve.
There is one maintained template so the two locations cannot drift apart.

## Removing Nimbus

1. Disable external automations that consume Nimbus plans.
2. Remove controllable-load command assignments.
3. Return each device to its approved local or fallback mode.
4. Verify the actual device state.
5. Open **Settings → Devices & Services → Nimbus**.
6. Select the three-dot menu, then **Delete**.
7. Remove Nimbus from HACS if you also want to remove its integration files.
8. Remove obsolete dashboard cards, helpers and automations you created separately.

Deleting Nimbus is not a hardware stop command.
Recorder history and external configuration can remain after removal.

---

## Getting help

- **Bugs**: [open an issue](https://github.com/code-imstillalive/nimbus/issues).
  Include the Nimbus and Home Assistant versions, installation architecture,
  reproduction steps, expected result and actual result.
  Add the relevant template output and redacted error messages.
- **Field-by-field reference**: [`configuration-reference.md`](configuration-reference.md)
- **Dashboards**: [`dashboards.md`](dashboards.md)
- **What every entity means**: [`entities.md`](entities.md)

**Before posting publicly, review all diagnostics and screenshots.**
Remove tokens, credentials, addresses, location details and unnecessary household
or commercial data. Do not attach a complete configuration or `.storage` directory.

If the guide and your installation disagree, report both versions and the exact
step. The mismatch can be a documentation error, a software defect or a release
difference. Do not assume that either side is correct without checking.
