"""The Help tab (nimbus #1823): set Nimbus up so every tab works, and what
every figure and setting means.

Household, 17 Oct 2026: "a new tab - install steps and glossary... where it
is all explained live view by view and all the wizard steps too", a link to
report issues on GitHub, every setting "short and concise but very
comprehensive" with its formula and an example, and "make very very clear
that BASIC INSTALL WILL LEAVE SOME FEATURES BLANK". A tester (#1526)
finished the basic setup and was left with an empty Topology and no
Forecaster chart: the guide described outcomes without the steps that reach
them. So the tab is organised by what each TAB needs, each with a live tick
for this install, not by wizard screen.

Built like the Solver tab (`solver_tab.template()`): sections with `@key`
placeholders that `solver_tab.resolve()` binds to this install's entities.
The wizard reference is generated from `strings.json`, the text the wizard
itself shows, so the two cannot drift; every Solver-tab setting has an
entry here, and `tests/v2/entities/test_help_tab.py` fails if one is missing.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

try:
    from . import solver_tab, used_here
except ImportError:  # pragma: no cover - loaded as a top-level module in tests
    import solver_tab  # type: ignore[no-redef]
    import used_here  # type: ignore[no-redef]

ISSUES_URL = "https://github.com/code-imstillalive/nimbus/issues"
NEW_ISSUE_URL = f"{ISSUES_URL}/new"

# Live values used below. Each card names at least one entity every install
# with a Solver has, so `resolve()` keeps the card; an unresolved `${@...}`
# renders empty and the tick reads "not set".
_PLAN = "${@nimbus_solver_battery_forecast}"
_STATUS = "${@status}"
_QUALITY = "${@nimbus_solver_quality_report}"

# ---- start here -------------------------------------------------------------

_BASIC_WARNING = (
    '<ha-alert alert-type="error" title="A basic install leaves some tabs blank">'
    "The basic setup (the Solver wizard) makes Nimbus plan your battery. "
    "<b>The Forecaster, Topology, Regret and Stochastic views need the extra "
    "steps below</b>; until they are done those tabs show little or nothing. "
    "That is expected, not a fault. Work down the table until every row is "
    "ticked.</ha-alert>"
)

_WHERE = (
    "**Where things are**\n\n"
    "| Place | How to get there | What is there |\n|:---|:---|:---|\n"
    "| **Integration page** | Settings → Devices & services → **Nimbus** | "
    "the **+ Add** buttons: power signal, load, power source, PV string, "
    "battery tower, controllable load, battery participant |\n"
    "| **Configure menu** | Integration page → gear icon (Configure) on the "
    "Nimbus hub | **Forecaster settings** (1 screen) · **Solver settings** "
    "(3 screens: Battery, Grid Prices, Solar & Load Forecasts) · "
    "**Topology diagram settings** (1 screen) |\n"
    "| **Solver tab** | this dashboard | blocks: Performance · Money · Plan · "
    "Basic settings · Advanced settings · Stochastic |\n"
    "| **Repairs** | Settings → Repairs | setup gaps, each with a Fix button |\n"
    "| **Diagnostics** | Integration page → ⋮ → Download diagnostics | "
    "everything a bug report needs |"
)

_TICK = "{{ '✅' if %s else '⬜' }}"

_START_HERE = (
    _BASIC_WARNING
    + "\n\n"
    + f"{{% set plan = states.{_PLAN} %}}"
    + f"{{% set q = states.{_QUALITY} %}}"
    + "{% set stoch = (plan.attributes.get('stochastic') or {}) if plan else {} %}"
    + "{% set forecasts = integration_entities('nimbus_load') "
    "| select('search', '^sensor\\\\.nimbus_.*_forecast$') "
    "| reject('search', 'solver|household_load_total|p5min') | list %}"
    + "{% set real_sources = (state_attr('sensor.nimbus_topology_config', "
    "'power_sources') or []) | rejectattr('derived', 'defined') | list %}"
    + "\n| | Step | For | How |\n|:---:|:---|:---|:---|\n"
    + "| "
    + _TICK % "plan and plan.attributes.get('status') == 'optimal'"
    + " | **1. Solver settings** (basic) | Solver, Control Panel | "
    "Integration page → **Configure → Solver settings → screens 1-3** "
    "(Battery, Grid Prices, Solar & Load Forecasts); fill every 🔴 field. "
    "Each screen is under Setup wizard, below. |\n"
    + "| "
    + _TICK
    % "plan and (plan.attributes.get('solve_diagnostics') or {}).get("
    "'battery_effective_capacity_kwh', 0) > 1"
    + " | **2. Your battery and grid numbers** (basic) | Solver | "
    "Solver settings screen 1 asks for capacity, max charge and max discharge, "
    "screen 2 for grid max import (#1800). The rest (SoH, min / max SoC, max "
    "export) is on the **Solver tab → Basic settings**. A placeholder 0.1 "
    "shows in the table below and in Repairs. **Safety:** set **Site import "
    "limit** there too: your supply's trip point less room for a kettle (for "
    "example 44 against 46 kW), so the battery never trips your supply. |\n"
    + "| "
    + _TICK % "forecasts | count > 0"
    + " | **3. A whole-house Power Signal**, then Loads | Forecaster, Topology | "
    "Nimbus integration page → **+ Add power signal** (your measured "
    "whole-house load), then **+ Add load** per circuit you want learned. "
    "The charts come with Nimbus; nothing to install. |\n"
    + "| "
    + _TICK % "real_sources | count > 0"
    + " | **4. Topology entries** | Topology | Nimbus integration page → "
    "**+ Add power source** (one per inverter), then **+ Add PV string** and "
    "**+ Add battery tower** under it; Configure → **Topology diagram "
    "settings** for the daily kWh figures. Loads appear by themselves. |\n"
    + "| "
    + _TICK % "q and q.attributes.get('latest_date')"
    + " | **5. One full day scored** | Regret, Performance | Nothing to do: "
    "scored each morning at 06:17 from yesterday's real data. |\n"
    + "| "
    + _TICK % "stoch.get('solar_band') == 'calibrated'"
    + " | **6. Solar band calibrated** | Stochastic | Nothing to do: needs "
    "some days of solar history; until then it says why it is waiting. |\n"
    + solver_tab.only_for(
        "p2p",
        "| "
        + _TICK % "states('number.nimbus_solver_p2p_export_bias_kw') | float(0) > 0"
        + " | **7. P2P: check what reaches the meter** (if you sell P2P) | Solver | "
        "While a block sells, compare the grid meter with the block amount. If the "
        "meter reads short (e.g. 13.6 kW for a 14 kW block), set **Solver tab → P2P "
        "→ Export bias** to the gap (e.g. 0.4 kW); the battery dispatch blueprint "
        "adds it while selling. 0 = off. |\n",
    )
    + "\n{% if plan %}Nimbus {{ plan.attributes.get('nimbus_version') }} · "
    "plan {{ plan.attributes.get('status') }}{% endif %}"
)

# nimbus #1800: the basic inputs, live. Each row reads the hub option or the
# number entity the Solver itself reads, so it says what is configured now
# and what still needs the user; Repairs say why, with what to fix.
_OPT = "${@option:%s}"
_NUM = "${@%s}"


def _input_row(label: str, ref: str, *, number: bool = False, unit: str = "") -> str:
    if number:
        ok = "states(e) | float(0) > 0.1"
        now = (
            "(states(e) ~ ' " + unit + "') if states(e) | float(0) > 0.1 "
            "else 'placeholder 0.1'"
        )
    else:
        ok = "e != '' and states(e) not in ['unknown', 'unavailable']"
        now = (
            "(e ~ ': ' ~ states(e) ~ ' ' ~ (state_attr(e, 'unit_of_measurement') "
            "or '')) if e != '' else 'not set'"
        )
    return (
        "{% set e = '" + ref + "' %}"
        "| {{ '✅' if (" + ok + ") else '⬜' }} | " + label + " | {{ " + now + " }} |\n"
    )


_BASIC_INPUTS = (
    "**Basic inputs, live**\n\n"
    "| | Input | Now |\n|:---:|:---|:---|\n"
    + _input_row("Battery State of Charge", _OPT % "solver_battery_soc_sensor")
    + _input_row("Import price", _OPT % "solver_import_price_sensor")
    + _input_row("Export price", _OPT % "solver_export_price_sensor")
    + _input_row("Solar forecast", _OPT % "solver_solar_forecast_sensor")
    + _input_row(
        "Battery capacity",
        _NUM % "solver_battery_capacity_kwh",
        number=True,
        unit="kWh",
    )
    + _input_row("Max charge", _NUM % "solver_max_charge_kw", number=True, unit="kW")
    + _input_row(
        "Max discharge", _NUM % "solver_max_discharge_kw", number=True, unit="kW"
    )
    + _input_row(
        "Grid max import", _NUM % "solver_grid_max_import_kw", number=True, unit="kW"
    )
    + "\nPrice sensors Nimbus found (LocalVolts, Amber) are offered under "
    "**Configure → Review pricing suggestions**, applied only when you submit. "
    "Anything else it spots is under **Settings → Repairs**, saying what to fix."
)


_TRAPS = (
    "**Common traps**\n\n"
    "- **Never point a Power Signal at a plan or forecast entity** (Nimbus's "
    "own, or another optimiser's). Use measured sensors only, or the model learns "
    "from its own predictions.\n"
    "- **`sensor.nimbus_household_load_total_forecast` is an output.** Never "
    "select it as an input.\n"
    "- **Units:** a power sensor in W is converted; an energy sensor (kWh) in "
    "a power field is not. Pick the kW / W sensor.\n"
    "- **Battery numbers live on the Solver tab**, not in the wizard: the "
    "wizard only asks which SoC sensor to read.\n"
    "- **A Topology diagram with only the basic setup** shows a stand-in "
    '"Nimbus" inverter from the Solver\'s sensors. Add Power Sources (step 4) '
    "to draw your real system.\n"
    "- **Setup gaps are raised as Repairs** (Settings → Repairs) with a Fix "
    "button: check there first."
)

_REPORT = (
    '<ha-alert alert-type="info" title="Report a problem or ask a question">'
    f'<a href="{ISSUES_URL}" target="_blank">Search existing issues</a> · '
    f'<a href="{NEW_ISSUE_URL}" target="_blank">Open a new issue on GitHub</a>'
    "</ha-alert>\n\n"
    "Include:\n\n"
    "1. Your Nimbus version: "
    f"**{{{{ state_attr('{_PLAN}', 'nimbus_version') }}}}** "
    "and Home Assistant's (Settings → About).\n"
    "2. **Diagnostics:** Settings → Devices & services → Nimbus → ⋮ → "
    "**Download diagnostics**, attached to the issue.\n"
    "3. What you expected, what you saw, and when (a screenshot helps).\n"
    "4. Never paste tokens, passwords or your address."
)

# ---- what's new -------------------------------------------------------------

RELEASES_URL = "https://github.com/code-imstillalive/nimbus/releases"

#: (version, date, highlights), newest first. HACS installs only this folder,
#: not the repo's CHANGELOG, so the notes live here. Every release adds its
#: entry: tests/v2/entities/test_help_tab.py fails when manifest.json's version is
#: not listed.
WHATS_NEW: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "0.160.0",
        "1 Jan 2027",
        (
            (
                "The plan keeps a grid charge within your Site Import Limit, as "
                "the live control already did, and says when that limit holds it."
            ),
            (
                "The battery plan chart shows solar held back: planned, past, "
                "and where Curtailment control asked for it."
            ),
            (
                "Battery dispatch blueprint: import it again and restart Home "
                "Assistant to stop a log warning with curtailment actions."
            ),
        ),
    ),
    (
        "0.159.0",
        "31 Dec 2026",
        (
            (
                "The solar forecaster finds an inverter's output limit it used to "
                "miss, so sunny hours are no longer forecast above it."
            ),
            (
                "A sensor whose history is switched off is named in Settings > "
                "Repairs, and that time is no longer learned as a flat day."
            ),
        ),
    ),
    (
        "0.158.1",
        "30 Dec 2026",
        (
            (
                "Help on the self-updating tabs and in Lightstream says what the "
                "release changed, and gives you tabs of your own again."
            ),
        ),
    ),
    (
        "0.158.0",
        "30 Dec 2026",
        (
            (
                "The plan holds solar back only when it has to: it first sells early or "
                "fills the battery later. The plan chart shows when, and each row why."
            ),
            (
                "Curtailment Control on the Solver tab, off: turn it on when something "
                "at your home can hold solar back when Nimbus asks."
            ),
            (
                "Mornings: the first hour of each forecast uses the model that does best "
                "one step ahead."
            ),
            (
                "The drift warning comes on only when a forecast has really got worse than "
                "its own past week."
            ),
            (
                "Fees shows fees only, and device setup asks before it adds a load you "
                "already have."
            ),
        ),
    ),
    (
        "0.157.0",
        "29 Dec 2026",
        (
            (
                "Tabs that update themselves: press Self-updating tabs on this "
                "page once. After an update you only refresh the page."
            ),
            (
                "Device setup asks before it adds solar or a battery the home "
                "may already have."
            ),
            (
                "Cars, experimental and off: with a Trip calendar, each trip's "
                "energy leaves the car's battery in the plan."
            ),
            (
                "The allowed charge names a car whose power sensor gives no "
                "number, and an unknown region names the setting that fixes it."
            ),
        ),
    ),
    (
        "0.156.0",
        "29 Dec 2026",
        (
            (
                "Every card and Lightstream show the home's own time, also on a "
                "phone or PC in another time zone."
            ),
            (
                "Forecaster: 'Battery forecast' is what the battery usually does, "
                "'Battery plan' is what Nimbus plans. Grid and battery level the same."
            ),
            (
                "If you ran the rescore_history action on 0.154.0 or 0.155.0, run it "
                "once more: only the newest day had reached the lasting archive."
            ),
            (
                "The home's region comes from the postcode in Configure first, and "
                "never from a phone that is away from home."
            ),
        ),
    ),
    (
        "0.155.0",
        "28 Dec 2026",
        (
            (
                "Lightstream's Solver tab opens with any number of batteries and "
                "cars. With three or more it could stay empty."
            ),
            (
                "The forecast table leaves out Fees, Cons and P2P where they say "
                "nothing. Press show beside its legend to bring them up."
            ),
            (
                "Batteries are drawn in the order of their names, and the Solver "
                "tab's last-night tables stand side by side."
            ),
        ),
    ),
    (
        "0.154.0",
        "28 Dec 2026",
        (
            (
                "Lightstream's Power Flow and Topology are drawn anew: your home "
                "as one core, with everything that feeds it and everything it "
                "feeds. On a phone they have drawings of their own."
            ),
            (
                "Scoring yesterday runs beside the plan, so a slow machine no "
                "longer stands still. A price in ct/kWh is scored right too."
            ),
            (
                "New, off: Battery Reserve Hourly Cost (Solver tab) makes a short "
                "dip under your reserve cheap and a long one dear."
            ),
        ),
    ),
    (
        "0.153.0",
        "27 Dec 2026",
        (
            (
                "Nimbus now has two looks: Standard, and Lightstream, one "
                "full-screen page with every tab. Press Lightstream on this "
                "tab to add it as its own dashboard; nothing of yours changes."
            ),
            (
                "The Scorecard draws the night: how the battery went down, why "
                "it ended there, and a peg for each day of proof."
            ),
            (
                "The Solver tab has a chart under each of the two night cards. "
                "Help starts with setup, settings and the glossary."
            ),
        ),
    ),
    (
        "0.152.0",
        "27 Dec 2026",
        (
            (
                "A battery level or a price that can't be read is never taken as "
                "zero: Nimbus makes no plan until it reads again, and your "
                "inverter goes to its fallback."
            ),
            (
                "New tab, Scorecard: Nimbus learns from its own price forecasts "
                "and shows what that is worth in your home."
            ),
            (
                "Turn on Use Learned Prices there and the plan uses them by "
                "itself once your own days have proved them, after about 18 "
                "days. It leaves them when they stop earning."
            ),
            (
                "A price in ct/kWh is right on the Topology card, the charts can "
                "be read on a light theme, and each battery has its own name."
            ),
        ),
    ),
    (
        "0.151.0",
        "27 Dec 2026",
        (
            (
                "An air conditioner or a pump marked part of another circuit "
                "is forecast with the house, so it follows the weather again."
            ),
            (
                "A new home gets through the Solver setup without losing its "
                "answers, and the setup forms are in your own currency."
            ),
            (
                "A battery back over its minimum level stays over it for the "
                "rest of the plan."
            ),
        ),
    ),
    (
        "0.150.0",
        "27 Dec 2026",
        (
            (
                "Outside Australia: money is in your own currency, a price in "
                "ct/kWh is read as cents, and P2P and AEMO settings you can't "
                "use are left out."
            ),
            (
                "A load marked part of another circuit no longer drops out of "
                "the house's forecast."
            ),
            (
                "Far fewer database rows from the allowed charge sensor, and "
                "the Solver tab's sliders no longer need the Mushroom cards "
                "where another card has mushroom in its name."
            ),
        ),
    ),
    (
        "0.149.0",
        "27 Dec 2026",
        (
            (
                "Household members: add who lives or stays with you (+ Add "
                "household member on the integration page). Nimbus learns what "
                "each one uses and forecasts it for the nights they are home. "
                "Each has a Home switch."
            ),
            (
                "Using the battery dispatch blueprint? Import it again: it "
                "follows the plan inside P2P blocks too, where it sent the "
                "block's rate whatever the plan said."
            ),
            (
                "A P2P block may run over midnight, up to 12 hours, and one "
                "bigger than the inverter can carry shows what is short."
            ),
            (
                "A battery under its minimum is charged back at the cheapest "
                "time within a day, not at once at any price."
            ),
        ),
    ),
    (
        "0.148.0",
        "26 Dec 2026",
        (
            (
                "A big load that is running (a car charger, a spa, an oven) is in "
                "the plan while it runs, with or without a meter of its own."
            ),
        ),
    ),
    (
        "0.147.0",
        "26 Dec 2026",
        (
            (
                "Load forecasts follow the weather: each load learns what it uses "
                "for cooling on hot days and heating on cold nights. It needs the "
                "hub's Temperature sensor. The switch is on the Solver tab, Features."
            ),
        ),
    ),
    (
        "0.146.1",
        "26 Dec 2026",
        (
            (
                "The Solver tab's settings and score cards no longer need a "
                "scrollbar. Use Check for updates at the top of this tab to get it."
            ),
        ),
    ),
    (
        "0.146.0",
        "26 Dec 2026",
        (
            (
                "New under Performance: how last night really went against the plan, "
                "with every kWh accounted for, and, after 14 nights, how the coming "
                "night may end."
            ),
            (
                "New under Performance: what 1 % of your battery really gives, "
                "learned from its own nights. Battery learning under Features "
                "switches it off. No plan uses it."
            ),
            (
                "After a restart the plan keeps the last good load forecast until "
                "Nimbus has read back what it has learned. Keep forecast after "
                "restart, under Features, sets the longest: 10 minutes to 6 hours."
            ),
            (
                "Cars charging inside the house meter are no longer learned as house "
                "load, so they aren't counted twice in tomorrow's forecast."
            ),
        ),
    ),
    (
        "0.145.0",
        "25 Dec 2026",
        (
            (
                "With a site import limit set, the allowed charge now comes from "
                "the house meter, so a late battery reading no longer cuts a "
                "charge for a moment."
            ),
            (
                "Cars: a charge planned for tomorrow runs at full speed from "
                "spare solar instead of a thin trickle, a car on Report as: "
                "Automatic is recognised from its charger settings, and a car on "
                "a charger outside the house meter no longer hides the house's "
                "own load."
            ),
            (
                "New for each car: Car awake draw while charging (off at 0) "
                "counts what the car uses just by being awake to charge."
            ),
            (
                "On Amber Express, Charge Start Wait For Firm Price ends as soon "
                "as Amber's price is firm."
            ),
        ),
    ),
    (
        "0.144.0",
        "21 Dec 2026",
        (
            (
                "A grid charge no longer starts on a price that is only the "
                "retailer's forecast: the Charge Start Firm Price Guard (on) "
                "prices it at the dearer of the forecast and the last firm "
                "price. A new switch, off by default, waits for the firm price "
                "before starting a grid charge."
            ),
        ),
    ),
    (
        "0.143.0",
        "20 Dec 2026",
        (
            (
                "One rule for a change of battery mode: a change into Hold, a "
                "grid charge or a sale is made only when it earns at least the "
                "Mode Change Minimum Gain (1 cent by default), and at once when "
                "it does. The 6-changes-an-hour limit and Hold Minimum Saving "
                "are gone."
            ),
        ),
    ),
    (
        "0.142.0",
        "20 Dec 2026",
        (
            (
                "A car charger is no longer switched on and off for a few "
                "cents: each start costs the plan (Charger start cost, per "
                "car, default 0.10 $), and while charging it never goes below "
                "the charger's minimum (Charger minimum, default 1.4 kW)."
            ),
        ),
    ),
    (
        "0.141.0",
        "18 Dec 2026",
        (
            (
                "The update card at the top of this Help tab opens the new "
                'tab by itself after "Add updated tabs beside mine": no '
                "manual reload."
            ),
        ),
    ),
    (
        "0.140.0",
        "18 Dec 2026",
        (
            (
                "Charge held for later (the orange line on the plan chart) "
                "now counts the energy that ends up in the battery, after "
                "charging losses, so it never reads above 100 %."
            ),
            (
                "Solver tab: the cards in each row end at the same line, and "
                "the plan chart's note no longer overlaps the graph. Add the "
                "updated tab from the card at the top of this Help tab."
            ),
        ),
    ),
    (
        "0.139.0",
        "18 Dec 2026",
        (
            (
                "Hold minimum saving (Solver tab): a hold that keeps the "
                "battery idle while the house runs from the grid stands only "
                "when it saves at least this much per kWh. 0 = off."
            ),
        ),
    ),
    (
        "0.138.0",
        "14 Dec 2026",
        (
            (
                "A car charging from spare solar is no longer switched off "
                "and on every few minutes."
            ),
            (
                "The house battery fills first; a car or second battery "
                "takes what it cannot (a car's departure target still comes "
                "first)."
            ),
        ),
    ),
    (
        "0.137.0",
        "13 Dec 2026",
        (
            (
                "Each car has a Departure time and a Required charge by "
                "departure you can change from a dashboard or an automation, "
                "with no reload (0 % means no deadline)."
            ),
            (
                "A load set as Part of the house total now stays set after "
                "Keep my change."
            ),
            (
                "The EV charger blueprint only accepts a car's planned power "
                "(kW); re-import it."
            ),
        ),
    ),
    (
        "0.136.0",
        "13 Dec 2026",
        (
            (
                "Load forecasts keep up with how your house is used now: a new "
                "pattern (guests, heat, a busy week) shows within a day or two. "
                "Mark a load as Part of a signal (a car charger inside the whole "
                "house) to have it forecast on its own."
            ),
            (
                "Every row of the plan says why (selling now, a P2P block, "
                "charging to sell later, and more)."
            ),
        ),
    ),
    (
        "0.135.0",
        "12 Dec 2026",
        (
            (
                "With P2P blocks, only the energy the evening needs is kept "
                "for it, so a small spike before the first block can sell the rest."
            ),
            (
                "Fixes: regret says when it can't be read; the last good "
                "weather forecast survives a restart; training leaves out hours "
                "with no temperature reading; delivery limits use the home "
                "battery's own plan."
            ),
        ),
    ),
    (
        "0.134.0",
        "12 Dec 2026",
        (
            (
                "An EV keeps charging, or keeps off, for up to 15 minutes "
                "unless switching saves more than the period-0 margin, so the "
                "charger is no longer started and stopped every few minutes."
            ),
            (
                "EV charger blueprint: the charging current is set before the "
                "charger starts. Re-import the blueprint to get it."
            ),
        ),
    ),
    (
        "0.133.1",
        "11 Dec 2026",
        (
            (
                "Chart cards line up: each fills its space on the dashboard, and "
                "nothing is drawn outside a card at any window width."
            ),
        ),
    ),
    (
        "0.133.0",
        "10 Dec 2026",
        (
            (
                "Nimbus draws its own charts (ECharts, shipped with Nimbus): the "
                "Forecaster and Solver tabs no longer need apexcharts-card from HACS."
            ),
            (
                "Charts read only new history each minute and redraw once a minute, "
                "so they are lighter on the browser."
            ),
            (
                "With more than one battery, the house battery's charge is shaded on "
                "the Solver chart; a car stays a plain line."
            ),
        ),
    ),
    (
        "0.132.0",
        "9 Dec 2026",
        (
            (
                "The solar forecast learns when an inverter caps a string's output, "
                "and its forecast and likely range stop at that limit."
            ),
            (
                "Each day's solar P10 to P90 total is the day's own range, not the sum "
                "of every 5-minute range, so it no longer comes out far too wide."
            ),
            (
                "Battery allowed charge reads off, not unavailable, when the Site "
                "Import Limit is 0."
            ),
        ),
    ),
    (
        "0.131.0",
        "6 Dec 2026",
        (
            (
                "The plan says the mode each period means for your site, and "
                "Self-Consume is the default: the battery gets a forced command "
                "only for a real sale or a real grid charge."
            ),
            (
                "A P2P block the battery cannot deliver in full runs from its "
                "start and then stops; it no longer pauses and resumes or buys "
                "the house's power to feed the block. A new sensor says how far "
                "short it is."
            ),
            (
                "With P2P blocks, the plan no longer passes up a better evening "
                "price to sell after midnight for less."
            ),
            (
                "A Hold is checked for whether it pays (recorded for now), and a "
                "change of mode is judged over how long it would last."
            ),
            (
                "A new Measured curtailment signal setting tells the solar "
                "forecaster when your inverters are held back, so those minutes "
                "no longer read as cloud."
            ),
        ),
    ),
    (
        "0.130.0",
        "5 Dec 2026",
        (("A solar forecast, its likely range included, is never above a clear sky."),),
    ),
    (
        "0.129.0",
        "3 Dec 2026",
        (
            (
                "The nightly retrain no longer loads its whole history into memory "
                "at once: no more 1-2 GB spikes on small machines."
            ),
            (
                "Solar Lab shows when the rest of today was worked out; the "
                "Energy dashboard entry goes when you choose another source."
            ),
        ),
    ),
    (
        "0.128.0",
        "2 Dec 2026",
        (
            (
                "Solcast and Open-Meteo are read for every day they publish, even "
                "when only one of their entities is chosen."
            ),
            (
                "A Repair names the days a solar forecast does not reach; Solar "
                "Lab's KT for today reads 0 to 1."
            ),
        ),
    ),
    (
        "0.127.0",
        "2 Dec 2026",
        (
            (
                "Solar Lab scores its own forecast from the first night: each day is "
                "scored the morning after, instead of waiting 12 days."
            ),
        ),
    ),
    (
        "0.126.0",
        "1 Dec 2026",
        (
            (
                "Solar Lab keeps its last scoreboard on show while it retrains after your "
                "PV strings change, and an empty scoreboard says what it waits for."
            ),
            "Solar Lab names its weather runs straight after a restart.",
        ),
    ),
    (
        "0.125.0",
        "30 Nov 2026",
        (
            (
                "Find my panels first lists the solar inverters it found and asks which "
                "to use; an inverter's DC power is offered, not its AC as well."
            ),
        ),
    ),
    (
        "0.124.1",
        "30 Nov 2026",
        (
            "Find my panels never removes a PV String unless you tick it.",
            (
                "Find my panels finds your inverter through another integration, and "
                "offers every integration's arrays when it can't tell."
            ),
            "The Energy dashboard's solar forecast shows whole hours.",
        ),
    ),
    (
        "0.124.0",
        "30 Nov 2026",
        (
            (
                "Find my panels offers only your solar inverters' sensors, the ones "
                "your Energy dashboard lists as solar production."
            ),
            (
                "The overnight need holds the whole night's need without buying from "
                "the grid into a gap that is already there."
            ),
            "A car's charge and discharge limits can follow a forecast entity.",
            "Shadow prices are now given per limit and per battery.",
        ),
    ),
    (
        "0.123.0",
        "29 Nov 2026",
        (
            "A Home Assistant restart no longer waits on the solar forecaster.",
            (
                "What's limiting the plan now can name your battery when it charges "
                "or discharges at its full rate."
            ),
        ),
    ),
    (
        "0.122.0",
        "29 Nov 2026",
        (
            (
                "The battery can hold what the house needs tonight: set a premium "
                "on the Solver tab and the evening stops selling into the night's need."
            ),
            "A car's availability follows the charger it's on, and rolls with the clock.",
            "The plan re-solves as soon as a car is plugged in or out.",
            "Deferrable loads can earn more while forecast solar covers them.",
            "Every settings change is recorded with its time, in the diagnostics too.",
            (
                "Backtest a settings change on real past days before making it "
                "(action: Backtest a settings change)."
            ),
            "The daily quality report names a battery limit the plan doesn't know.",
            "Five extreme-event scenarios check the Solver on every change.",
        ),
    ),
    (
        "0.121.0",
        "29 Nov 2026",
        (
            (
                "Turning the solar forecaster on no longer hides your home system on "
                "the Topology diagram."
            ),
            (
                "Diagnostics downloads no longer carry an email address that another "
                "integration put in a sensor's name."
            ),
        ),
    ),
    (
        "0.120.0",
        "29 Nov 2026",
        (
            (
                "With no P2P block set, the plan sells at the best prices again: "
                "it no longer holds energy past midnight to sell it later for less."
            ),
        ),
    ),
    (
        "0.119.0",
        "29 Nov 2026",
        (
            (
                "Nimbus's own solar forecast (Configure, Solar forecaster; off by "
                "default), from free ECMWF and NOAA weather, learned from your own "
                "panels. New Solar Lab tab with an animated weather strip, a "
                "weather entity, today and tomorrow kWh sensors, and an Energy "
                "dashboard option."
            ),
        ),
    ),
    (
        "0.118.0",
        "27 Nov 2026",
        (
            (
                "Car, controllable load and power signal settings: an emptied "
                "field stays empty, and decimals such as 0.15 or 7.4 are accepted."
            ),
        ),
    ),
    (
        "0.117.0",
        "26 Nov 2026",
        (
            (
                "Selling mostly spare solar now stays in self-consume, so the "
                "battery is not drained to meet a forecast export (re-import the "
                "blueprint)."
            ),
        ),
    ),
    (
        "0.116.0",
        "26 Nov 2026",
        (
            (
                "A charge that is almost all solar now stays in self-consume, "
                "and the battery dispatch runs far less often (re-import the "
                "blueprint)."
            ),
        ),
    ),
    (
        "0.115.0",
        "26 Nov 2026",
        (
            (
                "**Battery dispatch blueprint → Zero-export offset:** for a "
                "sell-power inverter that imports a little at 0 (re-import the "
                "blueprint)."
            ),
        ),
    ),
    (
        "0.114.0",
        "25 Nov 2026",
        (
            (
                "**Solver tab → P2P → Export bias:** if your grid meter shows less "
                "than the block while selling, set the gap here (re-import the "
                "battery dispatch blueprint)."
            ),
        ),
    ),
    (
        "0.113.0",
        "24 Nov 2026",
        (
            (
                "A Repair says when your P2P settlement history stops "
                "advancing (your retailer has not published settled meter data)."
            ),
        ),
    ),
    (
        "0.112.0",
        "24 Nov 2026",
        (
            (
                "Prices past your retailer's forecast keep your retail markup "
                "instead of falling to bare wholesale."
            ),
            (
                "A Repair says when the regional price sensor (Source 2, AEMO: "
                "regional price now) stops updating."
            ),
        ),
    ),
    (
        "0.111.0",
        "23 Nov 2026",
        (
            (
                "Nimbus is in the HACS default list: install it by searching "
                "Nimbus in HACS. It is maturing, with 1.0 planned for around "
                "January 2027."
            ),
            (
                "Battery dispatch starts on the minute when the price changes "
                "(re-import the battery dispatch blueprint)."
            ),
            (
                "Sell-power inverters: new optional Discharge setpoint (Grid "
                "export) and Discharge setpoint correction settings in the "
                "battery dispatch blueprint."
            ),
        ),
    ),
    (
        "0.110.0",
        "22 Nov 2026",
        (
            (
                "Fix: a car charging inside your house is counted once, so "
                "the house battery no longer holds while the car charges."
            ),
        ),
    ),
    (
        "0.109.0",
        "21 Nov 2026",
        (
            (
                "With a car added, the plan table and Forecaster show your "
                "house battery, with House / EV / All chips to switch."
            ),
            (
                "New EV charger blueprint: your charger follows its car's "
                "plan, including a charger shared by two cars."
            ),
            (
                "Dispatch blueprints keep their last command through a "
                "Nimbus reload instead of falling back; re-import them."
            ),
        ),
    ),
    (
        "0.108.0",
        "21 Nov 2026",
        (
            (
                "With a car or second battery added as a Battery Participant, "
                "the battery dispatch blueprint drives your house inverter "
                "with the home battery's own plan, not every battery's "
                "together, and each battery's planned power has its own "
                "sensor."
            ),
        ),
    ),
    (
        "0.107.0",
        "21 Nov 2026",
        (
            (
                "The Control Panel card shows whether dispatch is really "
                "armed again: pick your arm switch and mode select under "
                "Nimbus settings, Solver step 1."
            ),
            (
                "The battery dispatch blueprint obeys a manual mode select: "
                "the Control Panel's CH, DIS, PRE and SC buttons override the "
                "plan until AUTO."
            ),
        ),
    ),
    (
        "0.106.1",
        "20 Nov 2026",
        (
            (
                "When the plan's 10-second stop keeps a finished plan, the log "
                "no longer reports it as a slow-solve warning or saves a "
                "diagnostic file."
            ),
        ),
    ),
    (
        "0.106.0",
        "19 Nov 2026",
        (
            (
                "Solcast is read for all seven days. With Solcast as your "
                "only solar forecast, the plan had no solar at all from the "
                "day after tomorrow; it now has Solcast's forecast there too."
            ),
        ),
    ),
    (
        "0.105.2",
        "18 Nov 2026",
        (
            (
                "A plan solve that gets stuck proving its last fraction of a "
                "cent now stops after 10 seconds and keeps its plan, instead "
                "of running for a minute."
            ),
        ),
    ),
    (
        "0.105.1",
        "15 Nov 2026",
        (
            (
                "The plan keeps its tie-breaks when the solver gets stuck "
                "on a hairline, instead of dropping them for 5 minutes."
            ),
        ),
    ),
    (
        "0.105.0",
        "15 Nov 2026",
        (
            (
                "The Whole Plan's P2P column shows the matched rate and "
                "share whenever P2P is matched."
            ),
            (
                "Prices more than a day ahead count for more as they get "
                "closer, so a forecast spike no longer prices the plan at "
                "full height."
            ),
            (
                "**Device setup** checks the grid's import and export are "
                "the right way round, and asks each new battery's capacity "
                "separately."
            ),
        ),
    ),
    (
        "0.104.0",
        "13 Nov 2026",
        (
            (
                "**Device setup** finds a Sigenergy system: battery, solar, "
                "whole house and grid, with the net grid power worked out "
                "from import and export."
            ),
            "Nimbus runs on HiGHS 1.16 as well as 1.15.",
        ),
    ),
    (
        "0.103.0",
        "11 Nov 2026",
        (
            (
                "**Repairs** no longer names an entity that reads "
                "unknown on purpose while its integration still reports it."
            ),
            ("The Regret card scores each day from your own midnight, not Brisbane's."),
            (
                "A temperature forecast that worked survives a reload, and "
                "a first empty fetch is asked again before it warns."
            ),
        ),
    ),
    (
        "0.102.0",
        "10 Nov 2026",
        (
            (
                "**Repairs** names an entity you chose in setup that has "
                "been unavailable for an hour, and every setting using it."
            ),
            "Entity names and icons come from translations; none changes.",
        ),
    ),
    (
        "0.101.0",
        "8 Nov 2026",
        (
            (
                "**Setup** refuses an entity that does not exist; one that "
                "is not reporting yet is still accepted."
            ),
            "Errors read in plain words.",
            (
                "New installs start with diagnostic entities switched off, "
                "except those Nimbus's own tabs show."
            ),
        ),
    ),
    (
        "0.100.1",
        "8 Nov 2026",
        (
            (
                "Internal: the Solver's code is reorganised and more of it "
                "is type-checked. Plans are unchanged."
            ),
        ),
    ),
    (
        "0.100.0",
        "7 Nov 2026",
        (
            (
                "**Whole house** power signal role: a second meter of the "
                "house's total is no longer drawn as a circuit."
            ),
        ),
    ),
    (
        "0.99.0",
        "7 Nov 2026",
        (
            (
                "**Topology:** a circuit's own devices hang off one line, "
                "with their arrows no longer piled up."
            ),
            (
                '**Power Flow** says "Waiting for the plan" for the minute '
                "after Nimbus reloads."
            ),
        ),
    ),
    (
        "0.98.0",
        "7 Nov 2026",
        (
            (
                "**Part of another circuit** is recorded in device setup; "
                "with setup active, confirm it once under Repairs."
            ),
        ),
    ),
    (
        "0.97.0",
        "7 Nov 2026",
        (
            (
                "**Part of another circuit:** a pool pump or fridge can sit "
                "under its circuit on Power Flow and Topology."
            ),
            "**Regret cards** recover by themselves after a restart.",
        ),
    ),
    (
        "0.96.0",
        "6 Nov 2026",
        (
            (
                "**Controllable loads:** a device already set as commanded "
                "isn't re-sent; the log says when it isn't drawing power."
            ),
            "**LocalVolts notice** asked once, not at every start.",
            "**Solver LP Status** carries `solved_at`, its latest solve time.",
        ),
    ),
    (
        "0.95.0",
        "6 Nov 2026",
        (
            (
                "**Power Flow:** a new layout. Grid between the inverters, "
                "House in the centre, your circuits fanned out below."
            ),
            (
                "**Repairs** reminds you to add the Nimbus Tabs card when "
                "your dashboard has no *Check for updates* button."
            ),
        ),
    ),
    (
        "0.94.521",
        "5 Nov 2026",
        ("**Power Flow:** circuits carry the names you gave them.",),
    ),
    (
        "0.94.520",
        "5 Nov 2026",
        (
            (
                "**Power Flow:** readable on a light theme, and every powered "
                "circuit shows under your names for it."
            ),
        ),
    ),
    (
        "0.94.519",
        "5 Nov 2026",
        (
            (
                "**Regret tab:** its three cards share one score per day, so "
                "it no longer loads a small install while you edit your "
                "dashboard."
            ),
        ),
    ),
    (
        "0.94.518",
        "5 Nov 2026",
        (
            (
                "**Solver tab:** the Stochastic chart draws at full width "
                "on a first visit."
            ),
        ),
    ),
    (
        "0.94.517",
        "4 Nov 2026",
        (
            (
                "**Solver tab:** Site import limit is first in Grid and fees, "
                "and the Basic settings cards line up."
            ),
        ),
    ),
    (
        "0.94.516",
        "4 Nov 2026",
        (
            (
                "**Safety: Site Import Limit.** Set it, and the battery never "
                "pushes grid import past your supply, whatever else switches "
                "on (see Going live)."
            ),
        ),
    ),
    (
        "0.94.515",
        "4 Nov 2026",
        (
            (
                "**Help:** What's new is read live, so this list is always "
                "current, even on a Help tab you kept."
            ),
        ),
    ),
    (
        "0.94.514",
        "4 Nov 2026",
        (
            (
                "**Solver tab:** the Price sources table shows a day-ahead "
                "source's share where it counts."
            ),
        ),
    ),
    (
        "0.94.513",
        "4 Nov 2026",
        (
            (
                "**Tabs card:** a tab you renamed in the dashboard editor "
                "no longer reads as changed."
            ),
        ),
    ),
    (
        "0.94.512",
        "4 Nov 2026",
        (
            (
                "**Device setup:** discovery offers alternatives for what is "
                "already set up instead of asking again."
            ),
        ),
    ),
    (
        "0.94.511",
        "3 Nov 2026",
        (
            (
                "**Power Flow tab:** your site's live power as an animated "
                "flow, beside the Control Panel's forecast table."
            ),
        ),
    ),
    (
        "0.94.510",
        "3 Nov 2026",
        (
            (
                "**Device setup:** a Load on the whole-house sensor counts as "
                "the house, not a second device."
            ),
        ),
    ),
    (
        "0.94.509",
        "3 Nov 2026",
        (
            (
                "Store review fixes: settings-changing actions need an admin; "
                "no more event-loop stalls."
            ),
        ),
    ),
    (
        "0.94.508",
        "3 Nov 2026",
        (
            (
                "**Nimbus Tabs card** knows a tab you kept and renamed; "
                "**Regret** shows three days."
            ),
        ),
    ),
    (
        "0.94.507",
        "3 Nov 2026",
        (
            (
                "**Nimbus Tabs card:** check this dashboard against the "
                "release and add updated tabs beside yours, without YAML."
            ),
        ),
    ),
    (
        "0.94.506",
        "3 Nov 2026",
        (
            (
                "**Battery Sell Margin:** a cost on battery energy sold to the "
                "grid only, so a guard against selling cheap no longer stops "
                "the battery covering the house."
            ),
        ),
    ),
    (
        "0.94.505",
        "1 Nov 2026",
        (
            (
                "**Training history:** a power sensor that has not reported "
                "yet after a restart keeps its history in the right unit."
            ),
        ),
    ),
    (
        "0.94.504",
        "1 Nov 2026",
        (
            (
                "**Grid Prices:** AEMO's own price forecast sits with the other "
                "AEMO sources, and Advanced sections show their labels."
            ),
            (
                "**Price consolidation:** every source is scored fairly, with "
                "the offset known when its forecast was made."
            ),
        ),
    ),
    (
        "0.94.503",
        "1 Nov 2026",
        (
            (
                "**Price cross-check:** every price source is compared with "
                "the wholesale price, and a stale one is reported."
            ),
            (
                "**Price sources:** the Now column shows the settled price, "
                "and a Learned correction row makes the Blend add up."
            ),
        ),
    ),
    (
        "0.94.502",
        "31 Oct 2026",
        (
            (
                "**Faster solves:** about half the time, and the scenario "
                "plan finishes inside its limit, so the Solver's sensors no "
                "longer go unavailable on a slow host."
            ),
            (
                "**Grid Prices:** an impossible price-source combination is "
                "refused on the form."
            ),
        ),
    ),
    (
        "0.94.501",
        "30 Oct 2026",
        (
            (
                "**Missing entity:** one that disappears from Home Assistant "
                "no longer stops every solve; Nimbus uses its fallback."
            ),
            (
                "**Home / away:** a setting for an away switch, which is on "
                "while you are away."
            ),
            "**Fewer repeated warnings** in the log.",
        ),
    ),
    (
        "0.94.500",
        "29 Oct 2026",
        (
            (
                "**Offer curve:** a point it cannot work out keeps the last "
                "curve instead of failing the whole solve (which showed "
                "Needs attention)."
            ),
        ),
    ),
    (
        "0.94.499",
        "29 Oct 2026",
        (
            (
                "**Solve now** that arrives while a plan is being made asks "
                "that plan to run once more, instead of logging a warning."
            ),
        ),
    ),
    (
        "0.94.498",
        "29 Oct 2026",
        (
            (
                "**Price sources table:** each source is named from your "
                "current settings, a removed source has no share (the shares "
                "add up to 100%), and price sources 2 and 3 are scored again "
                "from scratch once, so a source changed before 0.94.497 no "
                "longer carries the old sensor's score. Re-add the Solver tab "
                "once to get the new names."
            ),
            (
                "**After a start or reload:** the status reads Starting and "
                "Configure asks you to try again in a minute, instead of "
                "showing Not yet configured and blank battery numbers."
            ),
            ("**Diagnostics:** downloading them during a reload works."),
        ),
    ),
    (
        "0.94.497",
        "29 Oct 2026",
        (
            (
                "**Home / away:** Configure -> Forecaster settings now keeps "
                "Home / away, Planned departure and Planned return; before, "
                "they reset to blank."
            ),
            (
                "**Device setup:** a restart no longer shows a false "
                "`capacity_missing` problem for its first five minutes."
            ),
            (
                "**Battery participants:** a new *Report as* setting; flex "
                "telemetry reports a car (one with a departure time or trip "
                "calendar) as an EV."
            ),
            (
                "**Price sources:** a source you switch to another sensor (a "
                "new tariff, say) is scored afresh, not on the old one's record."
            ),
        ),
    ),
    (
        "0.94.496",
        "28 Oct 2026",
        (
            (
                "**Price blend:** its own accuracy is now measured against "
                "the price that settles, so you can see whether it beats your "
                "provider before turning *Blend drives plan* on."
            ),
            (
                "**Device setup:** its check now names each problem it "
                "finds, and the setup also covers your summed load circuits."
            ),
        ),
    ),
    (
        "0.94.495",
        "28 Oct 2026",
        (
            (
                "**Site postcode:** Configure -> Grid Prices -> Advanced -> Site "
                "postcode is now saved, so flex telemetry knows your region."
            ),
            (
                "**A load that runs in bursts,** such as an AC, is forecast as "
                "off as soon as it switches off, not as still running."
            ),
            (
                "**Steadier midday hint:** when solar is about equal to the "
                "house, the solar-charge hint no longer flips to hold every "
                "minute."
            ),
        ),
    ),
    (
        "0.94.494",
        "28 Oct 2026",
        (
            (
                "**No plan meets your settings?** The Repair now names the "
                "settings in the way, such as Max Discharge Power or Grid Max "
                "Import, instead of a list of things to check."
            ),
            (
                "**Faster dispatch:** the plan is published before the offer "
                "curve is worked out, so an EV on a shared charger no longer "
                "slows the battery's decision."
            ),
            (
                "**Each controllable load** now shows what its plan adds up to: "
                "energy, cost, runtime and average price, for the next 24 hours "
                "and the whole plan."
            ),
        ),
    ),
    (
        "0.94.493",
        "27 Oct 2026",
        (
            (
                "**Home / away:** set who is home (and a trip's departure and "
                "return) on Configure -> Forecaster settings, and each load's "
                "forecast falls to your base load while you're away."
            ),
            (
                "**Device setup:** Add Nimbus now shows what it found in your "
                "Energy Dashboard, and Configure -> Device setup reviews it, "
                "edits a source, allows or stops control of a load, and sets the mode."
            ),
        ),
    ),
    (
        "0.94.492",
        "27 Oct 2026",
        (
            (
                "**Midday:** a solar charge is held instead of flipping "
                "between charge and idle every few minutes."
            ),
            (
                "**Device setup:** in `active`, the Solver reads its solar "
                "forecast through the device setup, the same sensors as before."
            ),
        ),
    ),
    (
        "0.94.491",
        "26 Oct 2026",
        (
            (
                "**Dawn:** a charge the sun can cover no longer buys from the "
                "grid. Set the dispatch blueprint's new Nimbus solar-charge "
                "signal to have a solar-only charge run as Self-Consume."
            ),
        ),
    ),
    (
        "0.94.490",
        "26 Oct 2026",
        (
            (
                "**Dashboard:** Nimbus no longer writes any dashboard. Run "
                "Get the Nimbus dashboard (Developer Tools, Actions) and paste "
                "the result to get the standard tabs; yours are left as they are."
            ),
        ),
    ),
    (
        "0.94.489",
        "25 Oct 2026",
        (
            (
                "**Forms:** a subentry opened from its cog is titled Edit, "
                "not Add, and the schedule-hour fields' unit is just h."
            ),
        ),
    ),
    (
        "0.94.488",
        "25 Oct 2026",
        (
            (
                "**Shared charger:** batteries on one charger all charge or all "
                "discharge in a period; one is never charged from another."
            ),
        ),
    ),
    (
        "0.94.487",
        "25 Oct 2026",
        (
            (
                "**Stochastic plan:** a cycle whose main plan alone took half "
                "the check's time skips the check, which reads \"too slow to "
                'check" instead of failing.'
            ),
            ("**Solver tab:** the Plan comes first, then Money, then Performance."),
        ),
    ),
    (
        "0.94.486",
        "24 Oct 2026",
        (
            (
                "**Price spikes:** with the spike override armed, a live "
                "discharge limit below your spike rate no longer stops the "
                "plan; Nimbus discharges at the live limit."
            ),
            (
                "**Stochastic plan:** its summary records each solve it "
                "attempts, so a time-out can be traced to the one that ran out."
            ),
        ),
    ),
    (
        "0.94.485",
        "23 Oct 2026",
        (
            (
                "**Topology** draws your EV, every controllable load, the "
                "whole house and today's solar, battery and load figures, with "
                "nothing to add to the card."
            ),
            (
                "**Grid box** shows the grid even when no Power Signal has the "
                "Grid role, from the Forecaster's Grid sensor."
            ),
            ("**One SoC per battery** on the Solver tab when you have an EV."),
            ("**A revised tab** goes right beside your own tab of the same title."),
        ),
    ),
    (
        "0.94.484",
        "23 Oct 2026",
        (
            (
                "**Faster solves:** choosing between equally cheap plans now "
                "takes at most 5 seconds; the plan's cost never changes."
            ),
            (
                "**Price changes mid-solve** get one re-plan straight after, "
                "instead of waiting for the next tick."
            ),
            (
                "**Time zones:** a forecast time with no time zone is read in "
                "yours, not UTC."
            ),
        ),
    ),
    (
        "0.94.483",
        "23 Oct 2026",
        (
            (
                "**Your time zone:** time-of-use fees, the EV departure hour "
                "and day boundaries use your install's own time zone (they "
                "used Brisbane's everywhere). Nothing changes in Brisbane."
            ),
            (
                "**Open-Meteo solar** is read at the right time, so the next "
                "hour's solar is no longer 5-15 minutes early."
            ),
            (
                "**Two new Repairs:** when Nimbus cannot make a plan, and when "
                "a load forecast has no whole-house sensor set."
            ),
            (
                "**Load forecasts** show their energy for the next 24 hours "
                "and the peak. **An EV's availability** can be a tracker, a "
                "person or a charger status."
            ),
        ),
    ),
    (
        "0.94.482",
        "22 Oct 2026",
        (
            (
                "**Solar auto-include:** Solcast and Open-Meteo are found by their "
                "integration, so a renamed entity is still read. LocalVolts' "
                "stale-price check works on renamed entities too."
            ),
        ),
    ),
    (
        "0.94.481",
        "22 Oct 2026",
        (
            (
                "**Offer curve:** every point, and the price range shown with it, "
                "is what a plan at that price would do. Dispatch is unchanged."
            ),
        ),
    ),
    (
        "0.94.480",
        "22 Oct 2026",
        (
            (
                "**Terminal-value tiers:** a battery reading above its Max SoC no "
                "longer makes the whole plan fail; the excess is planned off."
            ),
            (
                "**Flex signals:** a battery's ranged headroom never exceeds its "
                "physical headroom, and a load's shut period always reads as "
                "degenerate."
            ),
        ),
    ),
    (
        "0.94.479",
        "21 Oct 2026",
        (
            (
                "**Device setup (`active` only):** the Forecaster reads its battery, "
                "grid and solar inputs from the device setup. Installs on `legacy` "
                "or `shadow` see no change."
            ),
        ),
    ),
    (
        "0.94.478",
        "21 Oct 2026",
        (
            (
                "**P2P export bonus:** claimed in one block at the end of the "
                "window again, without dropping out and back in."
            ),
        ),
    ),
    (
        "0.94.477",
        "21 Oct 2026",
        (
            (
                "**Price sources:** a source on another contract (its own fees "
                "per kWh) no longer pulls the blend up: Nimbus learns its steady "
                "premium and blends without it."
            ),
        ),
    ),
    (
        "0.94.476",
        "21 Oct 2026",
        (
            (
                "**Price sources:** the Now column shows your provider's price "
                "for the interval running now, and its Gap."
            ),
        ),
    ),
    (
        "0.94.475",
        "21 Oct 2026",
        (
            (
                "**Going live:** a step-by-step guide, and a battery dispatch "
                "blueprint with an arm switch, a fallback and a dwell."
            ),
            (
                "**Solver tab:** the Price sources Now column is one column; "
                "Prices ahead is full width on the first visit."
            ),
            (
                "**Deferrable loads:** a value per kWh counts again on a load "
                "without per-day windows."
            ),
        ),
    ),
    (
        "0.94.474",
        "21 Oct 2026",
        (
            (
                "**Price sources:** the table starts with the interval running "
                "now, in yellow, with the price that settles for it."
            ),
            (
                "**Device setup:** in shadow or active, a power sensor with no "
                "unit raises a Repair asking whether it reads W or kW."
            ),
        ),
    ),
    (
        "0.94.473",
        "21 Oct 2026",
        (
            (
                "**Price sources:** a source you add later counts in the "
                "blend only once it has been scored against settled prices."
            ),
        ),
    ),
    (
        "0.94.472",
        "20 Oct 2026",
        (
            (
                "**Spare solar:** the plan's `absorb_surplus` says when your "
                "automation can let the inverter soak up extra solar instead "
                "of exporting it cheaply."
            ),
            (
                "**Setup:** your load forecast is filled in, Auto-include "
                "solar starts on with Solcast, and price sources 1 to 4 sit "
                "on one wizard screen, with Amber and PD7DAY proposed."
            ),
            (
                "**Charts and tables:** the Whole Plan table has a Grid "
                "column; the stochastic chart draws at the right times."
            ),
        ),
    ),
    (
        "0.94.471",
        "20 Oct 2026",
        (
            (
                "**Plan cost:** setting *Don't sell below* no longer shifts "
                "the plan cost; the floor's penalty is shown on its own, and "
                "P2P blocks never carry it."
            ),
        ),
    ),
    (
        "0.94.470",
        "20 Oct 2026",
        (
            (
                "**Don't sell below:** under your set export price, spare "
                "solar fills the battery before any is sold. Solver tab, "
                "Reserve and price spikes; 0 = off."
            ),
            (
                "**Reserve:** now holds in every night's window, not only one "
                "already running when the plan was made."
            ),
            (
                "**Solar running low:** no longer misjudges solar while a "
                "backup has locked Home Assistant's history."
            ),
            (
                "**Solver tab:** the cost chart is now *How the plan's 4-day "
                "estimate has moved*, spikes clipped and explained; *Prices "
                "ahead* draws full width on a first visit."
            ),
        ),
    ),
    (
        "0.94.469",
        "20 Oct 2026",
        (
            (
                "**After midnight:** *Self-consume after midnight* now defaults "
                "to 0, and an install still on 4 moves to 0 once. The plan may "
                "charge or sell after midnight; the battery reserve guards the "
                "bottom. Set 4 again on the Solver tab to keep the old rule."
            ),
            (
                "**Loss factors:** with your site's TNI and DLF code sensors "
                "(LocalVolts v2 2.13.0), the AEMO price source is built from "
                "AEMO's price and your site's loss factors. Shadow only."
            ),
            (
                "**Device readiness:** `sensor.nimbus_device_readiness` shows "
                "which of observe, forecast, plan and score are ready."
            ),
            (
                "**Solver fixes:** a float-noise coefficient no longer breaks a "
                "solve, and an impossible re-solve is no longer attempted."
            ),
        ),
    ),
    (
        "0.94.468",
        "19 Oct 2026",
        (
            (
                "**Fees¢ and Cons¢:** Fees¢ shows only your fees; the new violet "
                "Cons¢ column shows how far price consolidation moved each price."
            ),
            (
                "**Control Panel:** the interval table is as wide as it needs, "
                "with no sideways scrolling, and the plan chart takes the rest."
            ),
            (
                "**Device setup:** Nimbus can find your site from the Energy "
                "Dashboard and your price provider, and save what you accept."
            ),
            (
                "**Price sources:** the Solver tab shows each price source's "
                "accuracy, share and next prices. Keep *Blend drives plan* "
                "off for now; it is experimental (#1786)."
            ),
        ),
    ),
    (
        "0.94.467",
        "19 Oct 2026",
        (
            (
                "**Device setup:** try Nimbus's new device model in *shadow* "
                "(changes nothing), then *active*. Choose with *Device setup "
                "mode* on the Solver tab."
            ),
            (
                "**In active mode:** a setting changed elsewhere raises a "
                "Repair (*Keep my change* or *Restore*), and the Solver "
                "sliders edit the device setup directly."
            ),
            (
                "**Combined price forecast:** keeps a spike any source "
                "forecasts. Turn it on with *Blend drives plan* on the "
                "Solver tab (experimental)."
            ),
        ),
    ),
    (
        "0.94.466",
        "19 Oct 2026",
        (
            (
                "**Battery direction:** it switches between charging and "
                "discharging only when the switch is worth more than "
                "*Direction Change Margin*."
            ),
            (
                "**Price spikes near Min SoC:** the spike override discharges "
                "what is left instead of leaving Nimbus without a plan."
            ),
            (
                "**Setup:** the Solver wizard asks for battery capacity, charge "
                "and discharge limits and grid import; Help shows your basic "
                "inputs live."
            ),
            "**Control Panel on an iPhone** no longer resets while you scroll.",
            "**User docs** are published at code-imstillalive.github.io/nimbus.",
        ),
    ),
    (
        "0.94.465",
        "18 Oct 2026",
        (
            (
                "**False price spikes:** the P5MIN guard also catches a wrong "
                "control-room limit by comparing it with dispatch's."
            ),
            "**Control Panel on a phone** no longer jumps back while you scroll.",
            "**Bank solar first** is removed; its switch is deleted on start.",
        ),
    ),
    (
        "0.94.464",
        "18 Oct 2026",
        (
            (
                "**Bank solar first:** a switch on the Battery card that charges "
                "solar into the battery before any is exported."
            ),
            (
                "**More settings** on the Solver tab: household mode, pricing "
                "source, re-planning, charge taper and the solar check."
            ),
            "**Features, explained** below, with pictures.",
        ),
    ),
    (
        "0.94.463",
        "18 Oct 2026",
        (
            (
                "**Repairs for a battery still on its placeholder settings,** "
                "or with Min, Max or Charge By SoC that contradict each other."
            ),
            "**A load forecast's lower bound** no longer dips below zero.",
            (
                "**Comparison price sources:** list extra price sensors to record "
                "for scoring how prices should be combined; the plan never uses them."
            ),
        ),
    ),
    (
        "0.94.462",
        "17 Oct 2026",
        (
            (
                "**This Help tab:** what each tab needs, where every setting is "
                "and what it means."
            ),
            "**Stochastic settings explained** on their card.",
            (
                "**A stale price source no longer counts in the daily score:** "
                "its periods are re-priced from AEMO plus your learned markup."
            ),
        ),
    ),
    (
        "0.94.461",
        "17 Oct 2026",
        (
            (
                "**Stochastic dispatch, in shadow:** plans for a low, middle and high "
                "solar day at once; its own block at the end of the Solver tab. "
                "Switch on **Drive the battery** when you choose."
            ),
            "**Calibrated solar p10 / p90** from your own history.",
            "**An unreachable EV departure target** no longer stops the whole plan.",
            "**One SoC line per battery** on multi-battery sites.",
            (
                "**Solver tab:** the quality card once, no scrollbar; days 3 and 4 of "
                "the plan."
            ),
        ),
    ),
    (
        "0.94.460",
        "16 Oct 2026",
        (
            (
                "**Price safety row** on the Solver tab: the false-spike guard, the "
                "price source's freshness, the battery hold and the price mode."
            ),
            "**Charge By holds its target** for the whole final hour.",
        ),
    ),
    (
        "0.94.459",
        "16 Oct 2026",
        (
            (
                "**A stale price source is no longer planned on**; AEMO plus your "
                "learned markup stands in."
            ),
            (
                "**Consolidated price forecast** and each source's running error, in "
                "shadow."
            ),
        ),
    ),
    (
        "0.94.458",
        "16 Oct 2026",
        (
            (
                "**P5MIN false-spike guard:** a spike from an infeasible AEMO run is "
                "not planned on."
            ),
            "**The plan says when the battery should hold.**",
            (
                "**Solar running low:** when measured PV falls well below forecast, "
                "the rest of today is planned on the low case."
            ),
        ),
    ),
)


def whats_new_markdown() -> str:
    """The panel reads the list live off sensor.nimbus_status (`whats_new`),
    so the Help tab itself never changes with a release. Household, 4 Nov
    2026: "panel should always be current"; written into the tab, every
    release made the Tabs card offer a new Help."""
    return (
        "**What's new**\n\n"
        f"You are on **{{{{ state_attr('{_PLAN}', 'nimbus_version') }}}}**. "
        f'<a href="{RELEASES_URL}" target="_blank">Every release, in full</a>.\n\n'
        f"{{% for r in state_attr('{_STATUS}', 'whats_new') or [] %}}"
        "{% if loop.index == 4 %}<details><summary><b>Earlier releases</b> "
        "({{ loop.length - 3 }})</summary>\n\n{% endif %}"
        "**{{ r.version }}** · {{ r.date }}\n"
        "{% for i in r['items'] %}- {{ i }}\n{% endfor %}\n"
        "{% if loop.last and loop.index > 3 %}</details>{% endif %}"
        "{% endfor %}"
    )


def whats_new_attribute() -> list[dict[str, Any]]:
    """WHATS_NEW as sensor.nimbus_status publishes it."""
    return [
        {"version": version, "date": day, "items": list(items)}
        for version, day, items in WHATS_NEW
    ]


# ---- each tab ---------------------------------------------------------------

_TABS = (
    "**Each tab, and how to read it**\n\n"
    "| Tab | What it shows | Blank until |\n|:---|:---|:---|\n"
    "| **Forecaster** | Each Power Signal's measured history, forecast and "
    "band, and each Load's forecast; the Solver's planned battery, grid and SoC "
    "on top. | Step 3, plus the first nightly retrain. |\n"
    "| **Solver** | *Performance:* how yesterday scored and what the plan ahead "
    "should earn. *Money:* the figures behind it. *Plan:* the battery plan "
    "against measured, prices ahead, the price guards, the whole plan table and "
    "each day's totals. *Settings:* every dial. *Stochastic:* the plan for a "
    "low, middle and high solar day. | Steps 1 and 2 (Performance: step 5; "
    "Stochastic: step 6). |\n"
    "| **Power Flow** | What is happening right now as a live flow through "
    "your inverters, strings and battery towers: the price being paid or "
    "earned, whether the plan is being followed, the circuits drawing now, "
    "the Control Panel's forecast table beside it and today's totals. | Steps "
    "1 and 2; inverters, strings, towers and today's totals come from Step 4. |\n"
    "| **Topology** | Your switchboard: inverters, PV strings, battery towers, "
    "loads and the grid, with live flow arrows. | Step 4 (a stand-in until then). |\n"
    "| **Control Panel** | Mode and kill switch, SoC gauge with the reason, risk "
    "sliders, the 96 h plan against actual, and economics. | Step 1; the actual "
    "line needs the battery power sensor (Configure → Forecaster settings). |\n"
    "| **Scorecard** | Last night's plan against what happened, and what the "
    "prices Nimbus has learned to correct are worth here, with their settings. | "
    "Three days for the learning, 14 more for the proof. |\n"
    "| **Regret** | A scored day replayed: doing nothing, what happened, and "
    "perfect hindsight, with regret by hour. | Step 5. |\n"
    "| **Help** | This page. | Never. |"
)

# ---- features, explained -------------------------------------------------------
#
# Household, 18 Oct 2026: "make sure all new features are described in the help
# section... it needs a lot more detail... preferably with some images". One
# entry per feature: what it does, when to use it, how to turn it on, what you
# see, and its limits. Images are this repo's own screenshots under
# docs/images/, served from GitHub (HACS installs only the integration folder);
# `tests/v2/entities/test_help_tab_features.py` fails if one is missing.

IMAGES_URL = (
    "https://raw.githubusercontent.com/code-imstillalive/nimbus/main/docs/images"
)

#: (title, body, pictures). Pictures are paths under docs/images: one, a
#: tuple shown in order, or None. Bodies are markdown.
FEATURES: tuple[tuple[str, str, str | tuple[str, ...] | None], ...] = (
    (
        "The plan: how the Solver decides",
        (
            "**What it does.** Plans the battery, the grid and any controllable "
            "loads about four days ahead, at the lowest total cost: 5-minute steps "
            "for the first hour, 30-minute steps after.\n\n"
            "**What is acted on.** Only the current step. The plan is solved again "
            "on its own cycle, at once with **Solve now** (top of the Solver tab), "
            "and on every price update if *Re-plan on price change* is on.\n\n"
            "**What you see.** Solver tab → Plan: the battery plan against what "
            "really happened, prices ahead, each day's totals. *Plan status* "
            "should read `optimal`; anything else names its reason.\n\n"
            "**Reading the battery chart** (Plan, *Battery: plan against measured*). "
            "kW, up is discharging. White (dark on a light theme): what the battery really did. Teal: "
            "what each plan said to do at that moment (its first minute only); "
            "dashed teal: the plan ahead. Orange: the charge the plan is holding "
            "for the next P2P block, as % of the battery; high and never worked "
            "off means the plan keeps putting it off. Green and yellow: state of "
            "charge, one line per battery. Red: the buy price, dashed ahead. The "
            "tiles above the chart are the same series, now.\n\n"
            "**Limits.** The plan is only as good as its forecasts and prices; the "
            "price safety checks and risk sliders below are how it hedges."
        ),
        "tabs/plan-battery.png",
    ),
    (
        "Prices ahead, and each day's prices",
        (
            "**What it shows.** Solver tab → Plan. The chart is the buy (red) "
            "and sell (blue) price the plan works with, c/kWh, fees included. "
            "Solid: your price provider's own forecast. Dashed: Nimbus's "
            "estimate past the end of it, the wholesale forecast plus the markup "
            "learned from your own price history.\n\n"
            "**The day cards.** One per day: lowest, average and highest buy "
            "and sell, the 17:00-21:00 evening average, the cheapest time to buy "
            "and the best time to sell. The last line says where the prices "
            "came from: the provider, the provider then Nimbus's estimate from "
            "a named time, or Nimbus's estimate only.\n\n"
            "**Limits.** Days past the provider's forecast are an estimate; "
            "the risk sliders decide how far the plan trusts them."
        ),
        ("tabs/plan-prices-ahead.png", "tabs/plan-days.png"),
    ),
    (
        "Price safety: stale feeds and false spikes",
        (
            "**Stale price feed.** If your price provider has not rebuilt its "
            "forecast for **60 minutes**, those periods are planned from AEMO's "
            "price plus your own learned retail markup instead, and the daily score "
            "re-prices them the same way. Solver tab → Plan → Price safety shows "
            "when this is in force.\n\n"
            "**False spikes.** AEMO's 5-minute pre-dispatch (P5MIN) can forecast "
            "the price cap from a constraint that real dispatch never applies. "
            "When a forecast spike at or above the *P5MIN false spike* level "
            "(default $5,000/MWh, Advanced settings → Costs and stability) comes "
            "from a run that breaks its own constraints, the spike is held back "
            "until real dispatch confirms it.\n\n"
            "**Limits.** A real spike that arrives in dispatch is still sold into. "
            "A provider that publishes no refresh time cannot be checked for "
            "staleness."
        ),
        None,
    ),
    (
        "Charge By: a SoC by a time of day",
        (
            "**When to use.** You need the battery at least X% by a set time every "
            "day, for example before an evening P2P block.\n\n"
            "**How.** Solver tab → Basic settings → Battery card: *Charge by* "
            "(time) and *Charge to* (%). 0% = off.\n\n"
            "**How it works.** Soft, never infeasible: each kWh short at the "
            "deadline costs $2.00 in the plan, so it charges in the cheapest "
            "periods before the deadline and holds the target through the final "
            "hour."
        ),
        None,
    ),
    (
        "Reserve and price spikes",
        (
            "**Reserve.** The bottom share of the battery is kept back between "
            "*Hold from* and *Release at*, and sold only when the price beats the "
            "*Release margin*. 0% = off. Advanced settings → Reserve and price "
            "spikes.\n\n"
            "**Price spikes.** A buy price at or above the *Spike threshold* "
            "($/kWh, 0 = off) is a spike. With *Spike override armed* on, the "
            "battery sells at the *Spike discharge* power, a steady rate rather "
            "than an instant dump on a long spike. Off, Nimbus only shows the "
            "spike."
        ),
        None,
    ),
    (
        "Household mode",
        (
            "**What it does.** One switch for home, away, guests or economy. Each "
            "load can carry different targets per mode, for example no hot-water "
            "deadline while away, or a bigger target with guests.\n\n"
            "**Where.** Solver tab → More settings → Household and re-planning.\n\n"
            "**Limits.** It changes what the plan aims for. It does not tell the "
            "load forecast that nobody is home; that is issue #1847."
        ),
        "tabs/more-settings-household.png",
    ),
    (
        "Re-plan on price change",
        (
            "**What it does.** Solves again as soon as a configured price sensor "
            "updates, instead of waiting for the next cycle. Updates within the "
            "*Re-plan delay* (default 5 s) make one solve.\n\n"
            "**Where.** Solver tab → More settings → Household and re-planning. "
            "*Price to plan time* shows how long the last one took.\n\n"
            "**When to use.** Prices that move within a 5-minute block (Amber, "
            "LocalVolts). Off by default."
        ),
        None,
    ),
    (
        "Pricing source",
        (
            "**What it does.** Lists every price provider Nimbus finds on this "
            "install (LocalVolts v2, Amber Express, Amber Electric) plus Manual. "
            "Picking one switches the import and export prices together, after "
            "checking every sensor it needs is reporting; a failed check changes "
            "nothing and says which sensor failed.\n\n"
            "**Where.** Solver tab → More settings → Household and re-planning. "
            "*Manual* changes nothing: prices stay as saved in the wizard."
        ),
        None,
    ),
    (
        "Charging near full (taper)",
        (
            "**What it does.** A battery cannot take full charge power near full. "
            "From *Taper starts at* (default 90% SoC) the plan's charge limit falls "
            "in a straight line to *Power at full* (default 10% of max charge) at "
            "100%.\n\n"
            "**Where.** Solver tab → More settings → Charging near full. Taper "
            "starts at 100 = off.\n\n"
            "**Why.** Without it the plan expects a full battery sooner than it "
            "can happen and arrives at an evening block short."
        ),
        "tabs/more-settings-taper.png",
    ),
    (
        "Solar running low",
        (
            "**What it does.** While measured solar runs below *On below* "
            "(default 70%) of the solar forecast's middle estimate (p50) for "
            "*Confirm for* (default 10 min), the rest of today is planned on the "
            "low estimate (p10). Back above *Off above* (default 90%), it plans on "
            "p50 again. Judged only while p50 is at least *Judge above* "
            "(default 2 kW).\n\n"
            "**Where.** Solver tab → More settings → Solar running low. Judge "
            "above 0 = off.\n\n"
            "**When it helps.** A cloudy afternoon the forecast missed: the plan "
            "stops counting on solar that is not coming."
        ),
        "tabs/more-settings-solar-low.png",
    ),
    (
        "Risk sliders",
        (
            "**Import price risk / Export price risk.** 0 trusts the price "
            "forecast; toward 1 the plan prices each side at its historical "
            "worst case for that time of day, and acts now instead of waiting "
            "for a forecast better price.\n\n"
            "**Solar forecast risk.** 0 trusts the solar forecast; toward 1 the "
            "plan assumes less solar and more load, and keeps more in the "
            "battery.\n\n"
            "**Where.** Solver tab → Plan, the three sliders. The *effect now* "
            "figures beside them show what each one is changing."
        ),
        None,
    ),
    (
        "Stochastic dispatch",
        (
            "**What it does.** Plans a low, middle and high solar day at once, so "
            "the next stretch of decisions suits all three.\n\n"
            "**Off by default (shadow).** It only plans beside the main plan, "
            "shown in its own block at the end of the Solver tab. Turn on "
            "**Drive the battery** to let it run the battery; if it cannot be "
            "trusted on a cycle (too slow, or its solar band is not calibrated), "
            "the main plan runs that cycle.\n\n"
            "**Needs.** Some days of solar history to calibrate the band; until "
            "then it says why it is waiting.\n\n"
            "**Reading it** (the picture below, left to right):\n\n"
            "- **Now**: whether the stochastic plan agrees with the main plan "
            "this minute. Under it: shadow or driving, whether the solar band "
            "is calibrated, how long the solve took and when.\n"
            "- **Battery now**: the battery power each plan wants this period, "
            "in kW (− = charging).\n"
            "- **Solar day**: for a low, middle and high solar day, the grid "
            "money over the next two days (imports paid minus exports and P2P "
            "earned) and the battery left at the end. **Expected** weighs the "
            "three days (low / middle / high = w / 1−2w / w); **spread** is "
            "high minus low, how much the weather alone moves the result. "
            "**Main plan** is the ordinary plan, for comparison.\n"
            "- **Battery by how much sun**: the battery, in %, under each solar "
            "day; dashed is the main plan. Lines that lie on top of each other "
            "mean the weather barely changes what the battery should do.\n"
            "- **Settings**: Drive the battery, the commit window, the low / "
            "high day weight (w), the drive time limit, and how often it "
            "re-plans while off."
        ),
        "tabs/stochastic.png",
    ),
    (
        "The daily score: EPR and regret",
        (
            "**What it is.** Each morning at about 06:17, yesterday is scored "
            "from real data against doing nothing and against perfect hindsight. "
            "*EPR* is the share of the possible saving captured; *regret* is the "
            "money left on the table. See the Glossary for the formulas.\n\n"
            "**Re-score a day** (after a release that changes scoring, or once a "
            "settlement arrives): Developer tools → Actions → "
            '`nimbus_load.rescore_history` with `date: "2026-10-16"`. Only '
            "yesterday is re-scored automatically.\n\n"
            "**Reliability.** A day whose inputs were not trustworthy (a stalled "
            "price feed, SoC sensors that disagree) is flagged with the reason, "
            "not hidden.\n\n"
            "**Where.** Solver tab → Performance: the rings (EPR last day, battery "
            "now, P2P matched, each out of 100), *Score by day* (EPR as the line, "
            "regret in dollars as bars) and where the plan's cost comes from. "
            "Money, below it: the last day scored, the plan ahead's cost with "
            "its likely best and worst case, the five parts that add up to it, "
            "and the plan's cost by day. Negative cost means the plan earns."
        ),
        ("tabs/score-overview.png", "tabs/score-money.png"),
    ),
    (
        "Repairs: setup problems, found for you",
        (
            "**Where.** Settings → Repairs. Each Nimbus repair says what is wrong "
            "and how to fix it, and clears itself once fixed.\n\n"
            "**Includes.** A Solver field left empty that a sensor you already "
            "chose could fill (one click), a power field given an energy sensor, "
            "battery settings still on their 0.1 placeholders (capacity, max "
            "charge, max discharge, grid max import), and settings that "
            "contradict (Min SoC at or above Max SoC, or a Charge By target above "
            "Max SoC)."
        ),
        None,
    ),
    (
        "Forecaster: your load and power signals",
        (
            "**What it does.** Learns each Power Signal and Load from its own "
            "history (k-NN and gradient-boosted models, picked on held-out "
            "accuracy) and forecasts it with a confidence band. Retrains each "
            "night at the retrain hour (default 3 am).\n\n"
            "**How.** Integration page → **+ Add power signal** for your measured "
            "whole-house load, then **+ Add load** per circuit you want learned. "
            "The chart comes with Nimbus.\n\n"
            "**Reading the band.** A load's lower edge never goes below 0; a "
            "battery's or grid's can, because they really do."
        ),
        "setup/forecaster-chart.png",
    ),
    (
        "Topology: your switchboard",
        (
            "**What it does.** Draws your inverters, PV strings, battery towers, "
            "loads and grid with live flow arrows.\n\n"
            "**How.** Integration page → **+ Add power source** (one per "
            "inverter), then **+ Add PV string** and **+ Add battery tower** under "
            "it. Loads appear by themselves. Until then it shows a stand-in "
            "inverter from the Solver's sensors."
        ),
        "setup/topology.png",
    ),
    (
        "Diagnostics readings",
        (
            "**What they are.** Readings for checking the plan, nothing to set. "
            "Solver tab → More settings → Diagnostics.\n\n"
            "**Each one.** *Solver config* reads `configured` once the setup "
            "wizard is complete. *Discharge efficiency* is one leg of the round "
            "trip (0.9263 here: about 86% round trip). *Own dispatcher would set* "
            "is what Nimbus's own dispatcher would command now, in dry run; it "
            "commands nothing. *Counterfactual SoC* is yesterday's real closing "
            "SoC, with what Nimbus alone would have reached in its attributes."
        ),
        "tabs/more-settings-diagnostics.png",
    ),
    (
        "Price records and comparison sources",
        (
            "**What it does.** Nimbus records each price source's forecast with "
            "the plan it fed, so ways of combining sources can be scored later "
            "against what prices really were.\n\n"
            "**Comparison sources.** Solver settings → Sources → Advanced → "
            "*price sources to record for comparison only*: list extra price "
            "sensors (another retailer, AEMO's 30-minute forecast). They are "
            "recorded only; the plan never uses them.\n\n"
            "**Reading them.** Developer tools → Actions → "
            "`nimbus_load.export_decision_inputs` with a start and end time."
        ),
        None,
    ),
    (
        "Nimbus's own solar forecast",
        (
            "**What it does.** Forecasts your panels itself, from three free global "
            "weather models (ECMWF, NOAA GFS and NOAA's 31-run GEFS ensemble), "
            "read straight from their public archives: no account, no key, and "
            "your location is never sent anywhere. It learns each array's size, "
            "its shading (morning and afternoon apart) and how much scattered light "
            "it gets from your own measured output, so there are no dampening "
            "factors to set. The likely range (p10 to p90) is widened until 80 % "
            "of real readings fall inside it, so the Stochastic plan can trust it. "
            "Through the day the last 30 minutes measured correct the next hours.\n\n"
            "**How to turn it on.** Configure → *Solar forecaster*: switch it on, "
            "and tick *Find my panels now* to add a PV String for each per-MPPT or "
            "per-string power sensor (or add PV Strings by hand on the hub's device "
            "page). Give each PV String its tilt and the direction it faces if you "
            "know them; blank, they are learned.\n\n"
            "**What the plan does with it.** *Forecast only* (start here and compare), "
            "*Blend* (one more solar source) or *Plan on it alone* (your other "
            "forecasts fill in only where it has none, e.g. past its horizon).\n\n"
            "**What you see.** `sensor.nimbus_solar_forecast`: kW now, about the next four "
            "days as `forecast` (days after tomorrow planned on only once it has learned its bias there), each day's p10/p50/p90 kWh as `days`, what it "
            "learned about each array as `arrays`, and its own honest score "
            "(`score`: daily error on weeks it was not trained on).\n\n"
            "**Limits.** It needs about a week of history before its first "
            "forecast; it downloads about 230 MB a day (plus about 35 MB per history "
            "day the first time); cloud timing on stormy days cannot be known the "
            "evening before, by it or anyone."
        ),
        None,
    ),
)


def feature_images(images: str | tuple[str, ...] | None) -> tuple[str, ...]:
    """A feature's pictures as a tuple, whichever form it was written in."""
    if images is None:
        return ()
    return (images,) if isinstance(images, str) else images


def features_markdown() -> str:
    """Every feature, collapsible, with its picture where there is one."""
    parts = ["**Every feature, explained**\n"]
    for title, body, images in FEATURES:
        text = [f"<details><summary><b>{title}</b></summary>\n", body]
        for image in feature_images(images):
            text.append(
                f'\n<img src="{IMAGES_URL}/{image}" alt="{title}" width="100%">\n'
            )
        text.append("\n</details>")
        # Both halves of Price safety work from AEMO's prices.
        what = "aemo" if title.startswith("Price safety") else None
        parts.append(solver_tab.only_for(what, "\n".join(text)))
    return "\n".join(parts)


#: Screenshots of the setup screens, shown under Start here.
SETUP_PICTURES: tuple[tuple[str, str], ...] = (
    ("The Nimbus integration page and its + Add buttons", "setup/integration-page.png"),
    ("Adding a Power Signal", "setup/add-power-signal.png"),
    ("Solver settings, screen 1: Battery", "setup/solver-wizard-1-battery.png"),
    ("Solver settings, screen 2: Grid Prices", "setup/solver-wizard-2-prices.png"),
    (
        "Solver settings, screen 3: Solar & Load Forecasts",
        "setup/solver-wizard-3-forecasts.png",
    ),
)


def setup_pictures_markdown() -> str:
    parts = ["**The setup screens, in pictures**\n"]
    for caption, image in SETUP_PICTURES:
        parts.append(f"<details><summary><b>{caption}</b></summary>\n")
        parts.append(f'<img src="{IMAGES_URL}/{image}" alt="{caption}" width="100%">')
        parts.append("\n</details>")
    return "\n".join(parts)


# ---- glossary ---------------------------------------------------------------

#: (term, meaning, formula or example). Kept short; the formula is the detail.
GLOSSARY: tuple[tuple[str, str, str], ...] = (
    (
        "Plan",
        "The Solver's battery, grid and load schedule for the next ~4 days, re-solved every 5 minutes.",
        "Only the first minutes are acted on; the rest is re-planned as data changes.",
    ),
    (
        "Period",
        "One step of the plan: 5 minutes for the first hour, then 30 minutes.",
        "96 h ≈ 12 × 5 min + 190 × 30 min.",
    ),
    (
        "SoC",
        "State of charge: how full the battery is.",
        "kWh = capacity × SoH × SoC %.",
    ),
    (
        "Site mode",
        "What each period of the plan means for your site. Self-consume is the default: the inverter covers the house from the battery and charges it from spare solar by itself. Hold keeps the battery idle. Export means the battery sells (it discharges beyond what the house needs) and import that it charges from the grid; those two are the only modes that send the battery a forced command. A battery covering part of the house, or charging from spare solar more slowly than it could, is self-consume too.",
        "The battery covering a 2 kW house overnight: self_consume. A full battery with spare solar going out: self_consume. A 12 kW P2P block: export. A cheap-hours grid charge: import.",
    ),
    (
        "EPR",
        "Economic performance ratio: share of the possible saving the real day captured.",
        "(J_ref − J_ach) ÷ (J_ref − J*). 16 Oct: (2.21 + 19.96) ÷ (2.21 + 48.88) = 43.4%.",
    ),
    (
        "J_ref",
        "The day's cost if the battery had done nothing.",
        "Imports × buy price − exports × sell price, battery idle.",
    ),
    (
        "J_ach",
        "The day's real cost, from what the battery actually did.",
        "Same formula on measured flows.",
    ),
    (
        "J* (perfect foresight)",
        "The best possible cost for the day, planned knowing every real price, load and solar value.",
        "An oracle; no plan can beat it.",
    ),
    ("Regret", "Money the real day left on the table.", "J_ach − J*. $0 = perfect."),
    (
        "Value captured",
        "What the battery earned or saved against doing nothing.",
        "J_ref − J_ach.",
    ),
    (
        "Best possible",
        "What perfect foresight would have earned against doing nothing.",
        "J_ref − J*.",
    ),
    (
        "Grid money",
        "What the plan pays the grid, after exports and P2P.",
        "Σ hours × (import × buy − export × sell − P2P × bonus). Negative = earns.",
    ),
    (
        "Shadow price",
        "What one more kWh stored is worth to the plan at that moment.",
        "From the LP; high = the plan wants energy then.",
    ),
    (
        "p10 / p50 / p90",
        "Low, middle and high solar: the solar falls below p10 about one day in ten.",
        "Calibrated from your own solar history by lead time.",
    ),
    (
        "Risk aversion",
        "How far a forecast is leaned toward its bad case before planning.",
        "Solar used = p50 − r × (p50 − low). r = 0.25, p50 6 kW, low 2 kW → 5 kW.",
    ),
    (
        "Shadow mode",
        "A feature computes and shows its answer but does not act.",
        "Stochastic is in shadow until Drive the battery is on.",
    ),
    (
        "Drive",
        "The stochastic plan runs the battery.",
        "Falls back to the main plan on any cycle it cannot be trusted, and says why.",
    ),
    (
        "Commit window",
        "The stretch whose decisions must suit all three solar days.",
        "30 min = the first six 5-minute periods.",
    ),
    (
        "Expected (stochastic)",
        "The weighted average over the three solar days.",
        "0.3 × low + 0.4 × middle + 0.3 × high.",
    ),
    (
        "P2P block",
        "A window when you have agreed to sell a set kW to peers.",
        "Earns sell price + bonus price on the matched volume.",
    ),
    (
        "Short block",
        "A P2P block the battery cannot deliver in full. The plan delivers it from its start at the full rate for as long as selling that energy is worth more than keeping it (for the house overnight, for the reserve), then stops for the rest of the block. It does not pause and resume, and it does not buy the house's power from the grid to feed the block. The Solver P2P Block Short sensor says how many kWh short the block is.",
        "A 12 kW block to midnight with 20 kWh to spare runs at 12 kW for 1 h 40 min, then stops: 0 kW for the rest, and the sensor reads the kWh not delivered.",
    ),
    (
        "Charge By",
        "Be at least the target SoC by a time, and stay there for the final hour.",
        "80% by 07:00 → planned to reach 80% by 06:00 at the latest.",
    ),
    (
        "Reserve",
        "The bottom share of the battery, sold only above a release margin.",
        "10% reserve, margin $0.20 → that 10% exports only when the price beats the plan's value by $0.20/kWh.",
    ),
    (
        "Salvage value",
        "What each kWh left at the plan's end is worth.",
        "Credit = salvage × kWh left. $0.15 × 50 kWh = $7.50.",
    ),
    (
        "Effective inputs",
        "The solar and prices the plan counted on after the risk dials.",
        "Recorded on each plan row for replays.",
    ),
    (
        "Repair",
        "A Home Assistant notice (Settings → Repairs) for a setup gap, with a Fix button.",
        "",
    ),
)

# ---- every Solver-tab row ---------------------------------------------------

#: entity key -> (what it is, formula or example). Every entity row on the
#: Solver tab must have one (tests/v2/entities/test_help_tab.py).
SETTINGS: dict[str, tuple[str, str]] = {
    # Last day, scored
    "nimbus_quality_epr": (
        "Yesterday's EPR (see Glossary).",
        "(J_ref − J_ach) ÷ (J_ref − J*).",
    ),
    "nimbus_quality_regret_dollars": (
        "Money yesterday left on the table.",
        "J_ach − J*.",
    ),
    "nimbus_quality_value_captured": (
        "What the battery earned or saved yesterday against doing nothing.",
        "J_ref − J_ach.",
    ),
    "nimbus_quality_theoretical_maximum_yield": (
        "What perfect foresight would have earned.",
        "J_ref − J*.",
    ),
    "nimbus_quality_achieved_energy_in_kwh": (
        "Energy that went into the battery yesterday, measured.",
        "kWh.",
    ),
    "nimbus_quality_achieved_energy_out_kwh": (
        "Energy that came out of the battery yesterday, measured.",
        "kWh; in ÷ out shows the real round trip.",
    ),
    # Money, plan ahead
    "nimbus_solver_total_cost": (
        "The whole plan ahead (~4 days), in dollars; below zero earns.",
        "Grid net + charging + discharging + battery wear + value left.",
    ),
    "nimbus_solver_total_cost_with_fixed_costs": (
        "Plan cost plus your fixed daily charges.",
        "Plan cost + days × fixed daily charge.",
    ),
    "nimbus_solver_cost_band_lower": (
        "Likely best case for the plan's cost.",
        "Re-priced at the favourable edge of the forecast bands.",
    ),
    "nimbus_solver_cost_band_upper": (
        "Likely worst case.",
        "Re-priced at the unfavourable edge.",
    ),
    "nimbus_solver_current_import_price": (
        "What a kWh bought now costs, fees included.",
        "$/kWh.",
    ),
    "nimbus_solver_current_export_price": ("What a kWh sold now earns.", "$/kWh."),
    # Where the cost comes from
    "nimbus_solver_cost_breakdown_grid_net": (
        "Grid imports paid minus exports and P2P earned.",
        "See Grid money in the Glossary.",
    ),
    "nimbus_solver_cost_breakdown_charge_fee": (
        "Charge cost × kWh charged.",
        "$0.01 × 100 kWh = $1.",
    ),
    "nimbus_solver_cost_breakdown_discharge_fee": (
        "Discharge cost × kWh discharged.",
        "",
    ),
    "nimbus_solver_cost_breakdown_degradation": (
        "Battery wear cost × kWh through the battery, both ways.",
        "",
    ),
    "nimbus_solver_cost_breakdown_terminal_value_credit": (
        "Credit for energy left at the plan's end (negative = a credit).",
        "−salvage × kWh left.",
    ),
    # Battery, now
    "nimbus_solver_current_dispatch_direction": (
        "What the plan has the battery doing this period.",
        "Charge, discharge, self-consume or hold.",
    ),
    "nimbus_solver_current_dispatch_mode": (
        "The mode the plan means for your site this period (see Site mode in the Glossary).",
        "self_consume (the default), hold, export or import.",
    ),
    "nimbus_solver_current_battery_kw": (
        "Planned battery power now.",
        "+ discharging, − charging, kW.",
    ),
    "nimbus_solver_current_soc_pct": (
        "Planned state of charge now (the fleet, on a multi-battery site).",
        "%.",
    ),
    **{
        f"nimbus_solver_battery_{slot}_soc_pct": (
            (
                "The home battery's planned state of charge now, shown in "
                "place of the fleet figure on a site with an EV or other "
                "battery participant."
                if slot == 0
                else f"Battery participant {slot}'s planned state of charge "
                "now, under its own name."
            ),
            "% of that battery's own capacity.",
        )
        for slot in range(4)
    },
    "nimbus_solver_equivalent_full_cycles": (
        "How hard the plan works the battery.",
        "kWh discharged over the plan ÷ usable capacity.",
    ),
    "nimbus_solver_lp_status": (
        "Whether the last solve succeeded.",
        "optimal = good; anything else, see its reason.",
    ),
    "nimbus_solver_solve_seconds": (
        "How long the last solve took.",
        "Seconds; under ~10 s is normal.",
    ),
    # Battery (basic)
    "solver_battery_capacity_kwh": (
        "Nameplate usable capacity.",
        "kWh. Set your real value; the default is a placeholder.",
    ),
    "solver_battery_soh_percent": (
        "State of health: how much of the capacity is left.",
        "Usable = capacity × SoH. 122 kWh × 98% = 119.6 kWh.",
    ),
    "solver_battery_min_soc_percent": (
        (
            "The plan never goes below this. A battery already under it is charged "
            "back at the cheapest time within a day."
        ),
        "% of usable capacity.",
    ),
    "solver_battery_max_soc_percent": (
        "The plan never goes above this.",
        "% of usable capacity.",
    ),
    "solver_charge_by_hour": (
        "Charge By: the time the target must be reached.",
        "Held for the whole final hour; blank = off.",
    ),
    "solver_charge_by_percent": (
        "Charge By: the target.",
        "80% by 07:00 → at least 80% from 06:00. 0 = off.",
    ),
    "solver_max_charge_kw": ("Your inverter's charging limit.", "kW, AC side."),
    "solver_max_discharge_kw": ("Your inverter's discharging limit.", "kW, AC side."),
    "solver_efficiency_percent": (
        "Round-trip efficiency.",
        "Each leg √η: 95% → 97.5% in, 97.5% out; 10 kWh in returns 9.5 kWh.",
    ),
    "solver_inverter_self_consumption_kw": (
        "Power the inverter uses itself, always on.",
        "Added to load every period. 0.05 kW = 1.2 kWh/day.",
    ),
    # Grid and fees
    "solver_grid_max_import_kw": (
        "What the plan aims for at most.",
        "kW; a little below Site import limit, for forecast error.",
    ),
    "solver_grid_max_export_kw": (
        "Most the connection may export.",
        "kW; your export limit.",
    ),
    "solver_site_import_limit_kw": (
        (
            "Safety: the battery never pushes grid import past this, whatever "
            "else switches on."
        ),
        "kW; your supply's trip point less room for a kettle. 0 = off.",
    ),
    "solver_network_fee_default_rate": (
        "Network fee on every imported kWh, outside the blocks.",
        "$/kWh added to the buy price.",
    ),
    "solver_network_fee_1_rate": (
        "Fee block 1: replaces the default fee inside its hours.",
        "$/kWh; 0 = unused.",
    ),
    "solver_network_fee_1_start_hour": ("Fee block 1 starts.", "Local time."),
    "solver_network_fee_1_end_hour": ("Fee block 1 ends.", "Local time."),
    "solver_network_fee_2_rate": ("Fee block 2, as block 1.", "$/kWh; 0 = unused."),
    "solver_network_fee_2_start_hour": ("Fee block 2 starts.", ""),
    "solver_network_fee_2_end_hour": ("Fee block 2 ends.", ""),
    "solver_network_fee_3_rate": ("Fee block 3, as block 1.", "$/kWh; 0 = unused."),
    "solver_network_fee_3_start_hour": ("Fee block 3 starts.", ""),
    "solver_network_fee_3_end_hour": ("Fee block 3 ends.", ""),
    "solver_flat_fee_rate": (
        "A flat add-on to every imported kWh at any hour (e.g. certificates).",
        "$/kWh. Buy = price + network fee + flat fee.",
    ),
    "solver_fixed_daily_charge": (
        "Your daily supply charge.",
        "$/day; shown in With fixed charges, does not change the plan.",
    ),
    # P2P
    "solver_p2p_block_1_rate_kw": (
        "Block 1: the kW you sell to peers in its hours.",
        "0 = unused.",
    ),
    "solver_p2p_block_2_rate_kw": ("Block 2, as block 1.", ""),
    "solver_p2p_block_3_rate_kw": ("Block 3, as block 1.", ""),
    "solver_p2p_block_lead_time_minutes": (
        "Starts each block this many minutes early.",
        "Covers a ramp before the block opens.",
    ),
    "solver_p2p_export_bias_kw": (
        "Added to the battery while selling, if the grid meter shows less than the block.",
        "kW; steady, never reads the meter. 0 = off. Battery dispatch blueprint.",
    ),
    "solver_p2p_bonus_price": (
        "Paid above the sell price on P2P volume.",
        "Earns (sell + bonus) × matched kWh.",
    ),
    "solver_p2p_bonus_volume_kwh": ("How much a day earns the bonus.", "kWh."),
    "nimbus_solver_current_bonus_price": ("The bonus in force now.", "$/kWh."),
    "solver_post_window_self_consume_hours": (
        "After a P2P block closes at midnight, the battery only self-consumes this long.",
        "Hours; a hard rule, no export.",
    ),
    # P2P hours and matching
    "solver_p2p_block_1_start_hour": ("Block 1 opens.", "Local time."),
    "solver_p2p_block_1_end_hour": (
        "Block 1 closes.",
        (
            "A block ending at midnight shows 00:00. Earlier than it opens = the "
            "next morning, up to 12 hours."
        ),
    ),
    "solver_p2p_block_2_start_hour": ("Block 2 opens.", ""),
    "solver_p2p_block_2_end_hour": ("Block 2 closes.", ""),
    "solver_p2p_block_3_start_hour": ("Block 3 opens.", ""),
    "solver_p2p_block_3_end_hour": ("Block 3 closes.", ""),
    "nimbus_solver_p2p_block_short_kwh": (
        "How many kWh the plan falls short of the P2P block under way, or the next one it cannot deliver in full (see Short block in the Glossary).",
        "0 when every block is met; 14.8 = the block stops 14.8 kWh early.",
    ),
    "nimbus_solver_planned_curtailment_kw": (
        "Solar the plan holds back right now: more than the house, the battery and the export can take, or not worth exporting. The plan sensor's curtailment_reason says which.",
        "0 when nothing is held back; 1.3 = 1.3 kW of solar unused this period.",
    ),
    "nimbus_solver_expected_curtailment_kwh_today": (
        "How many kWh of solar the plan expects to hold back today: what it expected so far, plus the rest of today.",
        "0 on most days; 6.2 = about 6 kWh unused, usually around a negative export price or an export limit.",
    ),
    "nimbus_solver_p2p_match_fraction": (
        "Share of what you offer that peers recently bought.",
        "0-1; 0.8 of 12 kW → 9.6 kW matched.",
    ),
    "nimbus_solver_p2p_recent_avg_volume_kwh": (
        "Average kWh sold to peers lately.",
        "kWh per block.",
    ),
    # Costs and stability
    "solver_charge_cost": (
        "A cost per kWh charged, so small trades are not worth it.",
        "$/kWh; $0.01 ignores spreads under 1c.",
    ),
    "solver_discharge_cost": ("A cost per kWh discharged.", "$/kWh."),
    "solver_degradation_cost_per_kwh": (
        "Battery wear, per kWh through it either way.",
        "$/kWh; battery cost ÷ lifetime kWh. $15,000 ÷ 300 MWh = $0.05.",
    ),
    "solver_salvage_value": (
        "What each kWh left at the plan's end is worth.",
        "Credit = salvage × kWh left. Higher keeps more in the battery.",
    ),
    "solver_intraplan_smoothness_weight_kw": (
        "Penalty on battery power changing between periods.",
        "$ per kW of change; higher = smoother plans.",
    ),
    "solver_proximal_weight_kw": (
        "Penalty on changing the plan from the last solve.",
        "$ per kW moved; higher = steadier plans.",
    ),
    "solver_battery_charge_earliness_budget_kw": (
        "Tie-break toward charging earlier when two plans cost the same.",
        "Tiny by design (0.005).",
    ),
    "solver_aemo_p5min_disagreement_threshold_dollars": (
        "Flags when your retail price departs from AEMO's live price by more than usual.",
        "$/kWh above your typical markup.",
    ),
    "solver_p5min_false_spike_threshold_mwh": (
        "A forecast price at or above this counts as a spike the guard checks.",
        "AUD/MWh; 5000 = $5/kWh.",
    ),
    # Features
    "solver_load_forecast_source_policy": (
        "Which load forecast the plan uses.",
        "off = Nimbus's own · measure = report only · blend · persistence.",
    ),
    "forecast_hold_time": (
        "The longest the last good load forecast is used after a restart.",
        "6 hours by default; normally over in a few minutes.",
    ),
    "solver_auto_include_known_solar": (
        "Finds Solcast / Open-Meteo solar forecasts automatically.",
        "Recommended on with Solcast.",
    ),
    "solver_charge_start_firm_guard_enabled": (
        "A grid charge starts on the dearer of the retailer's forecast and the last firm price.",
        "On by default; never delays a charge.",
    ),
    "solver_charge_start_wait_firm_enabled": (
        "No grid charge starts until the interval's price is firm (about 20-60 s in).",
        "Off by default; a price below 0 starts at once.",
    ),
    "solver_calibrated_objective_enabled": (
        "Equal-cost plans go to the steadier one.",
        "On by default.",
    ),
    "solver_curtailment_control": (
        (
            "On when the battery dispatch blueprint's Hold solar back actions, or your own "
            "automation, carry out the plan's curtailment; the plan may then hold solar back "
            "wherever that pays."
        ),
        "Off: the plan only counts on what your export limit clips.",
    ),
    "solver_nowcast_measurement_enabled": (
        "Records how the first forecast period tracks reality.",
        "Measurement only.",
    ),
    "solver_price_learning_live": (
        "Automatic: the plan uses the prices Nimbus has learned to correct once your own days have proved them, leaves them when they earn nothing, and takes them up again when they are proved again.",
        "Off by default; on the Scorecard tab. Blocks, limits and settings are never touched.",
    ),
    "solver_price_learning_enabled": (
        "Collects your price forecasts and tests what correcting them is worth.",
        "On by default. Off: nothing is learned or used, and what it knew is kept.",
    ),
    "solver_price_learning_days": (
        "How many of your own days decide whether the learned prices are used.",
        "10 to 30 days. More is surer, and takes longer.",
    ),
    "battery_learning_enabled": (
        "Learns what 1 % of the battery really gives, and shows it under Performance.",
        "On by default. No plan uses it.",
    ),
    "load_weather_enabled": (
        "Load forecasts follow the temperature: cooling on hot days, heating on cold nights, learned from each load.",
        "On by default. A load it doesn't help keeps its forecast as it is.",
    ),
    "solver_offer_curve_enabled": (
        "Publishes how the plan's grid use responds to price.",
        "7 extra re-solves per direction, every cycle.",
    ),
    "solver_flex_signals_enabled": (
        "Publishes how much the plan could flex up or down.",
        "Each solve about 9× slower.",
    ),
    "solver_score_controllable_loads_enabled": (
        "Lets the daily score re-time controllable loads.",
        "",
    ),
    "solver_dispatch_dry_run": (
        "Logs what Nimbus's own dispatcher would command, without commanding.",
        "Log only; recommended on.",
    ),
    # Scoring
    "nimbus_quality_soc_discrepancy_mean_pct": (
        "Average gap between the battery's reported SoC and the one rebuilt from measured power.",
        "Percentage points.",
    ),
    "solver_soc_discrepancy_mean_threshold_pct": (
        "Above this average gap the day's score is flagged.",
        "Default 8 points.",
    ),
    "nimbus_quality_soc_discrepancy_max_pct": (
        "Largest SoC gap in the day.",
        "Percentage points.",
    ),
    "solver_soc_discrepancy_max_threshold_pct": (
        "Above this largest gap the day is flagged.",
        "Default 15 points.",
    ),
    "nimbus_quality_soc_discrepancy_reliable": (
        "The SoC readings agreed well enough to trust.",
        "Both gaps under their limits.",
    ),
    "nimbus_quality_epr_reliable": ("The day had enough good data to score.", ""),
    "nimbus_counterfactual_nimbus_only_soc_close_pct": (
        "Where SoC would have been at 5 pm had only Nimbus acted.",
        "A counterfactual, %.",
    ),
    "nimbus_counterfactual_real_soc_close_pct": ("Where SoC really was at 5 pm.", "%."),
    # Reserve and price spikes
    "solver_battery_reserve_percent": (
        "The bottom share of the battery kept back between the hold times.",
        "% of capacity; 0 = off.",
    ),
    "solver_battery_reserve_release_price": (
        "The reserve is sold only when the price beats this margin.",
        "$/kWh.",
    ),
    "solver_battery_reserve_hourly_cost": (
        "What each kWh under the reserve costs the plan for every hour it stays there, so the battery dips into it for a spike and comes back soon.",
        "$/kWh for each hour; 0 = off. 0.05 = 5c an hour for each kWh short.",
    ),
    "solver_battery_need_premium": (
        "The battery keeps tonight's forecast house load until solar covers the house; selling below that must beat this.",
        "$/kWh; 0 = off.",
    ),
    "solver_battery_need_contingency_percent": (
        "Kept on top of tonight's need, for a house that uses more than forecast.",
        "% of capacity; used only with a premium.",
    ),
    "solver_battery_sell_margin": (
        "A cost on each kWh the battery sells to the grid; covering the house is not charged.",
        "$/kWh; 0 = off.",
    ),
    "solver_export_floor_price": (
        "Under this export price, spare solar fills the battery before any is sold. A full battery still exports.",
        "$/kWh; 0 = off.",
    ),
    "solver_period0_hysteresis": (
        "What a change of mode must earn. The battery leaves Self-Consume or Hold for Hold, a grid charge or a sale only when that earns at least this much, counted over as long as the new mode would last (up to 15 minutes). Going back to Self-Consume, and ending a grid charge or a sale, are never held back, and nothing is ever delayed.",
        "$ per change; 0 = off.",
    ),
    "solver_battery_reserve_start_hour": (
        "The reserve is held from this time.",
        "Local time.",
    ),
    "solver_battery_reserve_end_hour": ("Released at this time.", "Local time."),
    "solver_price_event_enabled": (
        "Arms price events: a sensor you build signals an expected spike.",
        "Off = ignored.",
    ),
    "solver_price_spike_threshold": (
        "A price at or above this is a spike.",
        "$/kWh; 0 = off.",
    ),
    "solver_price_spike_discharge_kw": (
        "How hard to sell into a spike when armed.",
        "kW; a steady rate beats an instant dump on a long spike.",
    ),
    "solver_price_spike_override_armed": (
        "You allow Nimbus to sell into a spike now.",
        "Off = it only shows the spike.",
    ),
    # More settings (household, 18 Oct 2026)
    "household_mode": (
        "Household mode: home, away, guests or economy.",
        "Switches each load to its mode's targets, e.g. no hot-water deadline away.",
    ),
    "pricing_source": (
        "Which provider's prices the Solver uses.",
        "Picking one switches import and export together; Manual changes nothing.",
    ),
    "solve_on_price_change": (
        "Re-plan as soon as a configured price sensor updates.",
        "Off: the plan re-solves on its own cycle only.",
    ),
    "solve_on_price_change_debounce_s": (
        "Re-plan delay: price updates within this many seconds make one solve.",
        "Seconds; stops a burst of updates from solving several times.",
    ),
    "solver_price_response_latency": (
        "How long from a price update to the new plan.",
        "Seconds, last measured.",
    ),
    "solver_charge_taper_start_percent": (
        "SoC at which the charge limit starts to fall.",
        "% SoC. 100 = off, full power right up to Max SoC.",
    ),
    "solver_charge_power_at_full_percent": (
        "Charge power left at 100% SoC, as % of max charge.",
        "The limit falls in a straight line from Taper starts at to this.",
    ),
    "solver_solar_running_low_min_p50_kw": (
        "Solar running low: judged only while forecast p50 is at least this.",
        "kW; 0 = the check is off.",
    ),
    "solver_solar_running_low_on_percent": (
        "Measured solar below this % of p50: the rest of today plans on p10.",
        "% of the forecast p50.",
    ),
    "solver_solar_running_low_off_percent": (
        "Measured solar back above this % of p50: plans on p50 again.",
        "% of the forecast p50.",
    ),
    "solver_solar_running_low_confirm_minutes": (
        "Minutes solar must stay low before the check turns on.",
        "0 = at the first low reading.",
    ),
    "solver_config": (
        "Whether the Solver has the settings it needs.",
        "configured once the setup wizard is complete.",
    ),
    "nimbus_solver_discharge_efficiency": (
        "One leg of the round-trip efficiency.",
        "√ of round trip: 95% → 0.975 each way.",
    ),
    "nimbus_solver_dispatch_dry_run": (
        "What Nimbus's own dispatcher would command now, in dry run.",
        "kW; it commands nothing while dry run is on.",
    ),
    "nimbus_counterfactual_soc": (
        "Yesterday's real end-of-day battery SoC.",
        "%; its attributes add what Nimbus alone would have reached.",
    ),
    # Stochastic settings
    "solver_stochastic_dispatch": (
        "Drive the battery: off, the stochastic plan only runs beside the main plan.",
        "On, it runs the battery unless it cannot be trusted.",
    ),
    "solver_stochastic_stage1_minutes": (
        "Commit window: how far ahead a decision must suit all three solar days.",
        "30 min = first six periods; longer is more cautious.",
    ),
    "solver_stochastic_tail_weight": (
        "Day weight w for the low and high solar days.",
        "Weights w / 1−2w / w; 0.3 → 30 / 40 / 30%.",
    ),
    "solver_stochastic_drive_budget_seconds": (
        "Drive time limit: past it, the main plan runs that cycle.",
        "Seconds.",
    ),
    "solver_stochastic_shadow_interval_minutes": (
        "How often it re-plans while off (shadow).",
        "Minutes; the main plan solves every 5.",
    ),
}

# ---- the wizard, from strings.json ------------------------------------------

#: (section title, path into strings.json) in the order a household meets them.
WIZARD_STEPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Add Nimbus → Here is what Nimbus found (one device per screen)",
        ("config", "step", "device"),
    ),
    ("Add Nimbus → One question about a device", ("config", "step", "question")),
    ("Add Nimbus → The battery's capacity", ("config", "step", "capacity")),
    (
        "Configure → Solver settings → screen 1 of 3",
        ("options", "step", "solver_battery"),
    ),
    ("Configure → Solver settings → screen 2 of 3", ("options", "step", "solver_grid")),
    (
        "Configure → Solver settings → screen 3 of 3",
        ("options", "step", "solver_sources"),
    ),
    ("Configure → Forecaster settings (one screen)", ("options", "step", "forecaster")),
    (
        "Configure → Device setup → Dry run",
        ("options", "step", "device_setup_dry_run"),
    ),
    (
        "Configure → Device setup → Review what Nimbus finds",
        ("options", "step", "device_setup_review"),
    ),
    (
        "Configure → Device setup → Is this what you already have?",
        ("options", "step", "device_setup_match"),
    ),
    (
        "Configure → Device setup → Are these loads you already have?",
        ("options", "step", "device_setup_match_loads"),
    ),
    (
        "Configure → Device setup → Edit a source (device)",
        ("options", "step", "device_setup_edit"),
    ),
    (
        "Configure → Device setup → Edit a source (sensor)",
        ("options", "step", "device_setup_edit_source"),
    ),
    (
        "Configure → Device setup → Control (load)",
        ("options", "step", "device_setup_control"),
    ),
    (
        "Configure → Device setup → Control (allow or stop)",
        ("options", "step", "device_setup_control_device"),
    ),
    ("Configure → Device setup → Mode", ("options", "step", "device_setup_mode")),
    (
        "Configure → Solar forecaster → screen 1 of 3",
        ("options", "step", "solar_forecaster"),
    ),
    (
        "Configure → Solar forecaster → Solar inverters found (screen 2 of 3)",
        ("options", "step", "solar_forecaster_inverters"),
    ),
    (
        "Configure → Solar forecaster → Find my panels (screen 3 of 3)",
        ("options", "step", "solar_forecaster_find"),
    ),
    (
        "Configure → Topology diagram settings (one screen)",
        ("options", "step", "switchboard"),
    ),
    (
        "Integration page → + Add power signal",
        ("config_subentries", "power_signal", "step", "user"),
    ),
    ("Integration page → + Add load", ("config_subentries", "load", "step", "user")),
    (
        "Integration page → + Add power source",
        ("config_subentries", "power_source", "step", "user"),
    ),
    (
        "Integration page → + Add PV string",
        ("config_subentries", "pv_string", "step", "user"),
    ),
    (
        "Integration page → + Add battery tower",
        ("config_subentries", "battery_tower", "step", "user"),
    ),
    (
        "Integration page → + Add controllable load",
        ("config_subentries", "controllable_load", "step", "user"),
    ),
    (
        "Integration page → + Add battery participant",
        ("config_subentries", "battery_participant", "step", "user"),
    ),
    (
        "Integration page → + Add household member",
        ("config_subentries", "household_member", "step", "user"),
    ),
)


@functools.cache
def _strings() -> dict[str, Any]:
    """The wizard's own strings.json, read once. A file read, so it must not
    run first on the event loop: async_dashboard_config() loads it in
    the executor before the Help tab is built (devhub, v0.94.462 validation:
    HA logged "Detected blocking call to read_text" from here)."""
    path = Path(__file__).with_name("strings.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _cell(text: Any) -> str:
    return str(text).replace("|", "/").replace("\n", " ").strip()


def wizard_step(title: str, path: tuple[str, ...]) -> str:
    """One wizard step as a collapsible block: its own title, description and
    every field with the wizard's own explanation (🔴 = required)."""
    node: Any = _strings()
    for part in path:
        node = node[part]
    data = node.get("data") or {}
    help_text = node.get("data_description") or {}
    lines = [
        f"<details><summary><b>{title}</b>: {_cell(node.get('title', ''))}</summary>\n",
        _cell(node.get("description", "")),
        "",
    ]
    if data:
        lines += ["| Field | What to put |", "|:---|:---|"]
        rows = [
            (key, f"| {_cell(label)} | {_cell(help_text.get(key, ''))} |")
            for key, label in data.items()
        ]
        # A row and its line break go together, so none is left blank.
        lines[-1] += "".join(
            solver_tab.only_for(
                next((w for w, keys in used_here.FIELDS.items() if key in keys), None),
                f"\n{row}",
            )
            for key, row in rows
        )
    lines.append("\n</details>")
    # What Home Assistant fills in on the form; `resolve()` puts the currency in.
    return "\n".join(lines).replace("{money}", "$").replace("{cent}", "c")


# ---- assembly ---------------------------------------------------------------


def _markdown(content: str, title: str | None = None) -> dict[str, Any]:
    card: dict[str, Any] = {"type": "markdown", "content": content}
    if title:
        card["title"] = title
    return card


def _full(cards: list[dict[str, Any]]) -> dict[str, Any]:
    """A full-width section whose cards size to their content: no fixed
    height, so no scrollbar and no gap."""
    return {
        "type": "grid",
        "column_span": 4,
        "cards": [{**c, "grid_options": {"columns": "full"}} for c in cards],
    }


def _banner_name(section: Any) -> str | None:
    """A Solver-tab block's name, from its opening band (a lone ha-alert)."""
    cards = section.get("cards") if isinstance(section, dict) else None
    if not cards or len(cards) != 1:
        return None
    content = str(cards[0].get("content", ""))
    if not (content.startswith("<ha-alert") and content.endswith("</ha-alert>")):
        return None
    return content.split('title="', 1)[1].split('"', 1)[0]


def _settings_by_card() -> list[tuple[str, str, str | None, list[tuple[str, Any]]]]:
    """The Solver tab's entities cards in its own order: (block, card, what
    hides it, [(key, what hides that row)])."""
    out: list[tuple[str, str, str | None, list[tuple[str, Any]]]] = []
    block = ""

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "entities":
                keys: list[tuple[str, Any]] = []
                for row in node.get("entities", []):
                    for ref in (
                        row.get("entity"),
                        (row.get("row") or {}).get("entity"),
                    ):
                        if isinstance(ref, str) and ref.startswith("@"):
                            keys.append((ref[1:], row.get("nimbus_hide")))
                out.append(
                    (block, str(node.get("title", "")), node.get("nimbus_hide"), keys)
                )
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for section in solver_tab.template():
        block = _banner_name(section) or block
        walk(section)
    return out


def settings_markdown() -> str:
    """Every Solver-tab row, grouped by the card it sits on."""
    parts = ["**Every figure and setting on the Solver tab, with its formula**\n"]
    for block, title, hide, keys in _settings_by_card():
        rows = "".join(
            solver_tab.only_for(
                row_hide, f"\n| `{key}` | {SETTINGS[key][0]} | {SETTINGS[key][1]} |"
            )
            for key, row_hide in keys
        )
        parts.append(
            solver_tab.only_for(
                hide,
                f"\n<details><summary><b>{title}</b> · Solver tab → {block} → "
                f"{title} card</summary>\n\n| | What it is | Formula / example |"
                f"\n|:---|:---|:---|{rows}\n\n</details>",
            )
        )
    return "".join(parts)


def glossary_markdown() -> str:
    rows = "".join(
        solver_tab.only_for(
            "p2p" if t in ("P2P block", "Short block") else None,
            f"\n| **{t}** | {m} | {f} |",
        )
        for t, m, f in GLOSSARY
    )
    return f"**Glossary**\n\n| Term | Meaning | Formula / example |\n|:---|:---|:---|{rows}"


def _banner(name: str, kind: str, line: str) -> dict[str, Any]:
    return solver_tab._banner(name, kind, line)


def template() -> list[dict[str, Any]]:
    """The tab's sections with `@key` placeholders, before resolution.
    What someone comes here for stands first: the wizard, the settings and
    the glossary; the release list, longest and least needed, is last
    (household, 27 Dec 2026: "somehow everyone needs to scroll down")."""
    return [
        _banner("Start here", "error", "Set Nimbus up so every tab works."),
        _full([_markdown(_START_HERE)]),
        _full([_markdown(_BASIC_INPUTS)]),
        _full([_markdown(setup_pictures_markdown())]),
        _full([_markdown(_WHERE)]),
        _full([_markdown(_TRAPS)]),
        _full([_markdown(_REPORT)]),
        _banner("Setup wizard", "success", "Every screen, in the wizard's own words."),
        _full(
            [
                _markdown(
                    "\n\n".join(wizard_step(t, p) for t, p in WIZARD_STEPS[i : i + 4])
                )
                for i in range(0, len(WIZARD_STEPS), 4)
            ]
        ),
        _banner("Settings", "warning", "Every figure and dial, with its formula."),
        _full([_markdown(settings_markdown())]),
        _banner("Glossary", "warning", "What the words mean."),
        _full([_markdown(glossary_markdown())]),
        _banner("Each tab", "info", "What every view shows, and what it needs."),
        _full([_markdown(_TABS)]),
        _banner("Features", "success", "What each feature does, and how to use it."),
        _full([_markdown(features_markdown())]),
        _banner("What's new", "info", "The latest three releases; older ones fold."),
        _full([_markdown(whats_new_markdown())]),
    ]
