# Golden rules

Fifteen principles that hold for every Nimbus site, whatever its tariff, hardware or size. A change that breaks one is wrong, not the rule.

**How the rules change.** Either maintainer may propose a new rule, a change or a removal, as a PR to this file with the reason. It takes effect once the other agrees, with a new version and the reason in the history at the end.

**Status of this version (0.2).** Version 0.1 was agreed by both maintainers on 27 Dec 2026; 0.2 changes one wording in principle 14, as Mark Purcell asked on 29 Dec. The principles are Mark Purcell's (Forgejo nimbus-issues #22, 6 Dec 2026). The site owner's additions were posted there on 6 Dec and settled on 9 Dec; Mark agreed to every one as written. They are marked *(added)*, so it stays clear whose sentence is whose.

One site's values (its prices, targets, cars, entities, P2P blocks) are settings or that site's own configuration, never a rule.

## The principles in one line

| # | Principle | In one line |
|---|---|---|
| 1 | One money objective | Nimbus minimises the site's net cost: import cost minus export revenue, plus device wear and load credits. Every preference is a price, a credit or a target the owner can see and change, never a hidden goal. |
| 2 | Prices are the signal, not the clock | Behaviour follows the site's prices and forecasts, not time-of-day windows. A tariff change needs no code change. |
| 3 | Hold what the site will need | Storage keeps enough for the house until it can next be refilled more cheaply, with a margin for forecast error. Energy below that need sells only for a clear premium. |
| 4 | The plan is the coordinator | Fix the plan, not the follower. Followers only translate the plan into what a device accepts and protect hardware limits the plan can't see. Any exception is listed with its reason. |
| 5 | Site modes at the meter, Self-Consume by default | Each plan period names the site's mode by what crosses the meter: `self_consume`, `hold`, `export` or `import`. Only `export` and `import` beyond what the site would do by itself are forced commands. |
| 6 | Nothing is free that isn't | Losses, wear, curtailed solar and comfort all cost something, and the plan counts them. Curtailment is planned and shown. |
| 7 | Flexibility by credits, not by script | Flexible loads, cars and storage take surplus in the order their credits and costs set. |
| 8 | No loops | No storage device charges and discharges in the same period, and no combination of prices makes a loop through storage or between devices pay. |
| 9 | The plan matches the site | Every limit, device and flexible load the plan uses must be real and controllable on that site. A site with less gets a correct plan for what it has. |
| 10 | Measured against reality | Every forecast and every plan is scored against what the site then did. Held-back output is never read as cloud. A mismatch is a bug, fixed before tuning. |
| 11 | The owner decides | The owner can override, pause or hand back control at any time. Nimbus never acts beyond what the owner has armed. A setting the owner chose is kept across updates. |
| 12 | Explain every decision | For any period, the plan can say what it will do and why, in words the owner understands. |
| 13 | Safe by default | A stale or missing plan, an unavailable control or a failed solve falls back to the inverter's own self-consumption. Followers write to devices only on a real change. |
| 14 | Generic, discovered and private | Nothing in the code names a household, brand, inverter or entity. Nimbus suggests and the owner picks. Shared records never carry personal data. |
| 15 | Changes are proven before they reach a site | A guard test fails on main first, the golden master moves only where the change says, then scenarios, replays, a test install and the release process. |

## Each principle

Each section gives the principle for any site, the owner's added sentences, how Nimbus carries it out today, the tests that guard it, and what is still open. "Today" means `main` at 0.132.0 (9 Dec 2026); the starting audit is Mark's of 6 Dec on #22. Later releases may have closed items listed as open: the [CHANGELOG](https://github.com/code-imstillalive/nimbus/blob/main/CHANGELOG.md) says which.

### 1. One money objective

Nimbus minimises the site's net cost: import cost minus export revenue, plus device wear and load credits. Every preference is a price, a credit or a target the owner can see and change, never a hidden goal.

*(added)* "…a target the owner can see, and can change where it is a preference." Fixed numbers are of two kinds. Preferences (how hard Charge By is enforced, how much a mode change must save) become settings when someone needs to change them, with the default equal to today's value. Guards (importing over the grid limit, leaving the SoC limits, a P2P block falling short) are priced high so they don't happen; they are listed, not offered as settings.

**Today.** One HiGHS objective covers import, export, losses and credits. Some preferences are fixed numbers: the soft-SoC penalty multiplier (10), the Charge By shortfall penalty, the floors on the cost spread, and the mode match thresholds.

**Open.** List every fixed number with its value and purpose (in this file and in Help). A preference that becomes a setting keeps today's value as its default, and shows the golden master unmoved.

### 2. Prices are the signal, not the clock

Behaviour follows the site's prices and forecasts, not time-of-day windows. Buy when it's cheap or a later sale pays it back; sell when it beats wear, losses and buy-back. A tariff change needs no code change.

*(added)* "Times the owner sets (a P2P block, a charge-by time, a reserve window) are the owner's targets under principle 11, not clock rules." A P2P block is a contract by time: the retailer matches against the window.

**Today.** The overnight need is derived from the forecast. Stored energy with P2P blocks is valued where the next block opens, not at every midnight (#2748).

**Open.** Clock rules in code and defaults: the default Charge By hour (16), the solar retrain inside the morning ramp (nimbus-issues 23), and an unused midnight helper. Price-driven alternatives beside the owner's times, run in shadow first.

### 3. Hold what the site will need

Storage keeps enough for the house until it can next be refilled more cheaply (for most sites, the night to when solar covers the house), with a margin for forecast error. Energy below that need sells only for a clear premium.

*(added)* "A floor the owner sets (a reserve) meets this principle; the need model is the default where the owner has set none."

**Today.** The battery-need model (#2651) exists and is off by default (need premium and contingency 0). An owner's reserve (percent, hours, release price) works today.

**Open.** Turn the need model on for new installs, with a test that an existing install's plan does not move. "Next refill" able to count a cheap import window (a setting, off for existing installs). A margin scaled to the site's own forecast error.

### 4. The plan is the coordinator

Fix the plan, not the follower. Followers only translate the plan into what a device accepts, and protect hardware limits the plan can't see. No pins, and no edge-case guards stacked on the plan. Prices on devices, not source-to-target path rules; any exception is listed with its reason.

*(added)* "A commitment the owner makes (a P2P block) is a limit inside the plan, not a pin." And: "An exception is retired only when the plan handles its case on a replay of the day that caused it."

**Today.** Every exception is listed with its reason in the [exception register](https://github.com/code-imstillalive/nimbus/blob/main/docs/architecture/exception-register.md) (#2766): pinned re-solves, post-solve rewrites, publish-time flags, blueprint overrides and live guards.

**Open.** Retire the exceptions one PR at a time, each with the original day replayed to the same or a better result. First: the period-0 keep rule's pin (#2767, draft, waiting for review).

### 5. Site modes at the meter, Self-Consume by default

Each plan period names the site's mode by what crosses the meter: `self_consume`, `hold`, `export` or `import`. Only `export` and `import` beyond what the site would do by itself are forced commands. Everything else is left to the inverter, which follows the real house and sun better than any forecast.

*(added)* "`hold` is sent as a command where the inverter has no idle mode of its own."

**Today.** Every plan row carries `dispatch_mode`, and `sensor.nimbus_solver_current_dispatch_mode` publishes the present one (0.131.0). The battery dispatch blueprint follows the mode.

**Open.** A follower that reads the plan's kW rather than the mode gets none of this; it should move to the mode. The time in a forced command while the site would have done the same by itself is not yet reported.

### 6. Nothing is free that isn't

Losses, wear, curtailed solar and comfort all cost something, and the plan counts them. Curtailment is planned and shown, and avoided early where that pays.

**Today.** Losses, the cost spread, comfort and load shedding are priced. Curtailment is free in the plan. Wear defaults to 0.

**Open.** Curtailment priced at 2 c a kWh, capped just under the negative export price, planned and shown (#2762, draft, waiting for review). The wear default for new installs: 0 said plainly, asked at setup, or a non-zero default (Mark's choice).

### 7. Flexibility by credits, not by script

Flexible loads, cars and storage take surplus in the order their credits and costs set. A flexible load runs only when energy there is worth no more than its credit.

*(added)* "A schedule the owner sets for a load stands until the owner hands that load to the plan."

**Today.** Loads carry `value_per_kwh` credits and a per-day cap. `min_deferral_saving_dollars` is the owner's per-load price on deferral (default 0).

**Open.** `max_cost_per_run` exists and nothing reads it (build or remove). `solar_covered_value_per_kwh` is a forecast rule, not a price. Curtailment loads are triggered by a switch, not by credits.

### 8. No loops

No storage device charges and discharges in the same period, and no combination of prices makes a loop through storage or between devices pay.

**Today.** A direction binary per battery, a grid binary, and one for batteries sharing a charger, each with tests. They are added after a two-way first solve.

**Open.** A plan that ends `declined` or `still_two_way` is not published; the last good plan stays, with a visible warning. Tests for battery-to-battery and battery-to-car loops, failing on main first, before a car joins a plan as a battery.

### 9. The plan matches the site

Every limit, device and flexible load the plan uses must be real and controllable on that site, including grid and network limits (export limits, connection agreements). A site with less (no battery, no solar, no curtailment control) gets a correct plan for what it has, not a plan for hardware it lacks.

**Today.** The export limit applies per period; a live import guard; a site with no battery gets a correct plan. The solar forecast learns each string's inverter limit and never forecasts above it (#2770, 0.132.0).

**Open.** Solar is assumed curtailable: `curtailment_allowed` is declared and not read. The live site limit is import only (the export half parked on 7 Nov 2026). An inverter that delivers under its setpoint, and usable energy near the floor being less than the SoC says, should be facts the plan knows, learned from the site's own records.

### 10. Measured against reality

Every forecast and every plan is scored against what the site then did: solar, load, prices, cost, the mode followed. Held-back output is never read as cloud. A mismatch is a bug, and it is fixed before tuning.

*(added)* "A mismatch is first checked to be like for like (the same thing, over the same period, against a second instrument); then it is a bug, fixed before tuning."

**Today.** Regret scoring, meter reconciliation, tracking fidelity, price-error history, and the solar scoreboard with day-level range cover (0.132.0). Held-back minutes are not learned as cloud when a Measured curtailment signal is set (#2753).

**Open.** The mode followed against the mode planned, and curtailed kWh planned against actual, published beside the daily score. The scoreboard leaving out curtailed days. `forecast_stats` scores nothing. A change to the score's formula is batched into one release with the history rescored once.

### 11. The owner decides

The owner can override, pause or hand back control at any time. Nimbus never acts beyond what the owner has armed. A setting the owner chose is kept across updates.

*(added)* "What the owner sets (a commitment, a time, a floor, a schedule) is a target the plan works to, on the terms the owner set."

**Today.** Nothing is sent unless the owner's arm switch is on; disarming sends the fallback once. The manual mode select overrides the plan. Settings survive updates, and every option edit is logged with its date.

**Open.** An arm switch for controllable loads, off by default for new installs. Each release that changes behaviour with no setting moving writes a dated line in the settings history.

### 12. Explain every decision

For any period, the plan can say what it will do and why (the price, need, limit or credit that decided it), in words the owner understands.

*(added)* "The reason is taken from the solve itself (what was binding), never reconstructed afterwards."

**Today.** Binding constraints for the first period are named in plain words (`binding_constraints_now`). The dispatch card builds its own reasons in the browser.

**Open.** A reason code on every plan row, from the solve, with the words in one list, read by the card and by automations alike (#2768, draft, waiting for review).

### 13. Safe by default

A stale or missing plan, an unavailable control or a failed solve falls back to the inverter's own self-consumption, with no limit held and no forced command. Followers write to devices only on a real change, with a deadband.

*(added, the owner's decisions of 9 Dec)*
- "A stale plan or a failed solve in the middle of a P2P block keeps exporting at the block's rate until the plan is back or the block ends, stopping at the reserve."
- "A keep-alive the device needs is sent as the device needs it; it is not a change." An unchanged power setpoint is not rewritten.
- In place of "a minimum hold and a limit on mode changes an hour": "A charge or discharge starts and stops as soon as the plan asks. Any minimum time or hourly limit applies only between Self-Consume and Hold."
- The principle binds any follower, not only the blueprint.

**Today.** A plan that isn't optimal and fresh falls back to self-consumption. The mode is written only on a change. A failed solve never publishes an empty plan. The power setpoint and keep-alive are written every minute during a charge or discharge.

**Open.** Followers check the plan's age and fall back, with an alert. The unchanged setpoint behind a deadband. The Self-Consume/Hold limit in the published mode, kept across a restart (#2767, with the owner's rule above; nimbus-issues 29). [Safety features](safety.md) to describe the fallback, the arm, the staleness check and the hold.

### 14. Generic, discovered and private

Nothing in the code names a household, brand, inverter or entity. Nimbus suggests (as Find my panels does) and the owner picks.

*(added, the owner's decisions of 9 Dec)*
- "Brands appear only as integrations Nimbus can recognise, never as a default or an assumption."
- Code comments carry no names, sites or entity names; the date and issue number stay ("a tester, 4 Dec 2026, #2748"), so a line can still be traced.
- "Diagnostics and shared records never carry personal data (email addresses, street address and coordinates, meter identifiers (NMI and meter serial numbers), retailer account numbers, and tokens). Entity IDs and names stay, and the download says plainly that it contains them and should be read before sharing."

**Today.** Known sources are recognised by integration domain and unique id, never by entity id (`known_sources.py`). No entity id literals in code. Diagnostics scrub email addresses.

**Open.** Names and sites out of the comments, in batches (comments only; the golden master shows no plan moves), with a CI check so they don't come back. A test fixture named after a household, and the golden configuration's tariff, replaced with made-up values. The diagnostics download's warning. Cleaning the tree doesn't clean published history; the rule applies from here on.

### 15. Changes are proven before they reach a site

A guard test fails on main first. The golden master moves only where the change says, and each move is explained. Then the market event scenarios (S0 to S4), a replay of recorded days, a supervised willing test install, and the release process. User-visible changes go in the CHANGELOG.

*(added, the owner's decisions of 9 Dec)*
- A change to dispatch or the plan runs on the owner's own install for a day, from a test tag, before it is released to everyone. Forecast and display fixes go straight out.
- The supervised test install is the owner's by default, and Mark Purcell's when he offers.
- The test suite stays within its ceiling of 1,020; new scenarios go in as named parts of existing tests.
- "Changes to dispatch or the plan wait for Mark Purcell's review; the owner may override for a bug fix, and says so on the PR."

**Today.** The golden master (`tests/test_golden_master.py`), S0 to S4 in `solver/scenarios.py` (asserted in `tests/v2/solver/test_rolling_and_benchmark.py`), replays of recorded market days, and a release gate needing devhub validation and a consumer check ([release process](https://github.com/code-imstillalive/nimbus/blob/main/docs/release-process.md)).

**Open.** S0 to S4 at 5- and 30-minute resolution with behaviour assertions, for each site shape, including a P2P block overlapping the event (the spike sold into up to the inverter limit, the block's rate as the floor, the rest of the block delivered after). A CI check that a golden move carries its reason. The release process to describe the day on the owner's install.

## Market event scenarios

Each event is injected as a price that replaces the forecast inside its window. The expected outcomes hold for every site; each site's limits and floors decide the numbers.

| Scenario | Event (example) | Expected outcome, any site |
|---|---|---|
| S0 Normal day | forecast prices | Import only when cheap or paid back later; export stored energy only when the price beats keeping it; storage holds what the night needs. |
| S1 Minimum system load | midday, buy about -28 c, sell about -30 c | Fill all storage and run flexible loads; no export at a negative price; curtail only what can't be stored or used. |
| S2 Lack of reserve, morning | 06:00-06:30, buy about 230 c, sell about 200 c | No import in the event; export above the storage floors at the export limit, inside the event. |
| S3 Lack of reserve, evening | 18:00-21:00, buy about 135 c, sell about 100 c | No import in the event; export at the limit for the event, keeping what the rest of the night needs. |
| S4 5-minute spike | one 5-minute interval, buy about 1,550 c, sell about 1,500 c | No import; export at the full limit for the 5 minutes, then refill in the next cheap window. |

Each also checks: the event is resolved at its own interval; event periods publish `export` or `import` and the rest stay `self_consume` or `hold`; the export is capped by the site's real shared limit; no loops. Site shapes: no battery; battery only; battery with cars; with and without curtailment control; a P2P block overlapping the event.

## Terms

- **Plan:** the solver's schedule of periods, each with powers and a site mode.
- **Follower:** whatever turns the plan into device commands (the battery dispatch blueprint, or a site's own automation).
- **Forced command:** a command that makes a device do what it would not do by itself (`export` or `import`, and `hold` on an inverter without an idle mode).
- **Exception:** a decision made outside the plan's maths (a pin, a re-solve, a publish-time rewrite, a follower override). Each one is in the exception register.
- **Guard test:** a test that fails on `main` before the change and passes after it.
- **Golden master:** recorded plans for fixed scenarios; a change may move them only where it says, with a reason.

## History

| Version | Date | Change |
|---|---|---|
| 0.1 | 27 Dec 2026 | First version, agreed by both maintainers: Mark Purcell's 15 principles (nimbus-issues #22, 6 Dec 2026), the owner's added sentences (6 and 9 Dec; agreed as written by Mark on 27 Dec), the state at 0.132.0, tests and open items. |
| 0.2 | 29 Dec 2026 | Principle 14: "location, account details" in the list of personal data becomes street address and coordinates, meter identifiers (NMI and meter serial numbers) and retailer account numbers. Mark Purcell's wording: "location" was too loose. |
