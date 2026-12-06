# Changelog

All notable changes to Nimbus are recorded here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This project adopts [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Versioned from `custom_components/nimbus_load/manifest.json` — the Nimbus Solver add-on (`nimbus_solver_app`) that used to share this version line was removed in v0.94.85 (see [#357](https://github.com/code-imstillalive/nimbus/issues/357)).

Entries call out real, user-visible changes. They are not a `git log` dump; the commit history is the source of truth for the underlying diffs.

## [Unreleased]

- **A P2P block the battery cannot deliver in full is delivered from its start, not in pieces.** Before, the plan fell short in the cheapest minutes of the block, so the export stopped and started at full power every few minutes, and it bought the house's power from the grid all night and ran the battery to its minimum to push a little more into the block (a tester, 5 Dec 2026, whose block rate jumped from 4.8 to 11.5 kW). Now a short block runs at its full rate from the start for as long as selling that energy is worth more than keeping it for the house and the reserve, then stops for the rest of the block. `sensor.nimbus_solver_p2p_block_short_kwh` (new) says how many kWh short it is, and the plan sensor's `p2p_block_short_from` when delivery stops. A block the battery can deliver is delivered exactly, as before. Once a block is short it stays in that mode to its end.
- **The Hold check's verdicts are counted per day.** The diagnostics download now has `hold_check_daily_counts`: for each of the last 8 local days, how many solves gave each Hold check verdict (`pays`, `self_consume`, `floor` and the rest), how many were marked `would_cap`, and the number of solves. It's for judging the record-only week (#1654 step 1) on numbers before the check is switched on (Mark Purcell's review, 6 Dec 2026). It's kept in memory, so it starts again after a restart.
- **Solar Lab says why its scoreboard is empty.** The scoreboard needs 12 days of the panels' output beside the weather. When it has fewer, it now says how many it has, and names any PV sensor that keeps no long-term statistics (only the recorder's last days of such a sensor can be used, so the 12 days are never reached until it gets `state_class: measurement`). Before, the table only said it "fills in from the first night" (a tester, 3 Dec 2026).
- **Solar Lab's scoreboard fills on installs whose inverter sleeps at night.** A PV string that reports "unknown" after dark (Fronius does) made the whole system's output a gap every night, so no day had enough readings to score and the scoreboard stayed empty, with no learned 2-4-day corrections either. While the sun is down, a missing reading from a string now counts as 0 kW; in daylight a missing reading is still a gap (a tester, 3 Dec 2026). A day is scored only when at least 80 % of its daylight was measured, so a day with a string offline for most of daylight is never scored on its night zeros. This changes what the plan sees, not only the scoreboard: once 10 days score at a lead, the 2-4-day corrections turn on and the plan can use those days.

## [0.130.0] - 2026-12-05

**A solar forecast is never above a clear sky.**

- **Solar forecasts, their likely range included, stop at a clear sky.** The forecast and its P10 to P90 range could reach 108 % of a clear sky, and the factor learned for days 2 to 4 ahead had no limit at all; a tester saw a P90 day of 157 kWh against a 148 kWh clear day. One ceiling now holds the forecast, its range, the live correction through the day, and the learned factor at a clear sky (#2750; Forgejo nimbus-issues #15).
- Internal: tests 1020 -> 1020 (the guard is part of the existing solar forecaster test).
- Install shapes (#2394): installs that plan on Nimbus's own solar forecast can see a little less solar on clear days, where the forecast or its range had been above a clear sky; plans can change on those days. Installs that show the forecast only (the default, `forecast_only`) see the numbers change on Solar Lab and in `sensor.nimbus_solar_forecast`, with no plan changes. Installs without the solar forecaster see no change.

## [0.129.0] - 2026-12-03

**The nightly retrain no longer causes memory spikes; HiGHS stays on the version it was checked with.**

- **The nightly retrain no longer loads its whole history into memory at once.** Each load model's retrain read 30 days of the battery, grid and solar sensors' raw history inside Home Assistant, as full states, and every model read them again: on the reference household each retrain raised memory by 1 to 2 GB, at 03:00 to 03:59 on a default install, which can be enough to restart Home Assistant on a small machine. History is now read 6 hours at a time, and the battery, grid, solar, temperature, humidity and curtailment series keep only the reading training uses in each 15-minute step, so a 2-second sensor's 30 days go from about 1.3 million readings to under 3,000. What training learns is unchanged: a test shows its inputs are identical (#2743).
- **The solver stays on the HiGHS version it was checked with.** HiGHS 1.16.1, published 3 Dec 2026, changed some plans. New installs now get 1.16.0, as existing installs already have, until 1.16.1 has been checked the way each new version is.
- **Hold only when it pays, recorded first.** When the plan leaves the battery idle while the house buys from the grid, Nimbus now solves the plan again with the battery covering that import for as long as the hold would last (up to 15 minutes). The second plan counts the battery's later value, its losses and the discharge cost. If covering the import costs less than holding, by more than $0.001, the Hold does not pay. For now Nimbus only records this verdict on the plan (`period0_hold_check`); after about a week of records it will also publish Self-Consume when the Hold doesn't pay. A battery about to reach its Min SoC or reserve still holds. While it only records, its verdicts don't use up the 6 switches an hour that direction changes share; a verdict the cap would have refused is marked `period0_hold_check_would_cap`. Once it acts, a change between Hold and Self-Consume counts towards those 6 switches (#1654).
- **The direction margin counts a switch over how long it would last.** Keeping the battery in its old direction was costed over one minute, so on 2 Dec 2026 the battery stayed idle for $0.0019 while the house bought about 2.2 kW for eight minutes. Now it is costed over as long as the new direction would last (up to 15 minutes), with at most 6 switches an hour so a plan that flips doesn't make the inverter chatter (#1654).
- **The solar forecaster leaves the Energy dashboard when told to.** Choosing "Not in the Energy dashboard", or another solar source, now takes Nimbus off the source it was on; before, its old entry stayed and the dashboard counted the forecast twice. Another integration's forecast on that source is left as it is (#2737).
- **Solar Lab shows when "the rest of today" was worked out.** The Today tile reads "rest N kWh at HH:MM", so a figure that has not been refreshed is obvious at a glance (follow-up to #2731).
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): no plan changes on any install: the retrain's inputs are identical and HiGHS is the version already installed. New installs get HiGHS 1.16.0 instead of 1.16.1. The Solar Lab time is display only. Installs that had chosen "Not in the Energy dashboard", or another solar source, lose Nimbus's leftover entry on the Energy dashboard's old source.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at 93d1c644** (`release/0.129.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 14:12 AEST, 3 Dec; read through 14:14).
  - 125 of the 129 Nimbus entities carrying a version read 0.129.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 14:14). All 65 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - The served Solar Lab card carries the "worked out at" time, and the solar forecast publishes it (rest of today 17.1 kWh, worked out 14:14).
  - Not exercised on devhub: the retrain's memory, which first runs at 03:00 on 4 Dec, and the Energy dashboard unlink, which needs the solar source changed. Both are covered by their tests in CI; the retrain's inputs are shown identical to before.
- Consumer check: no entity id or name changes, no plan changes. The nightly retrain uses far less memory; new installs get HiGHS 1.16.0; Solar Lab's Today tile shows its time; installs that had moved their solar source lose a leftover Energy dashboard entry.

## [0.128.0] - 2026-12-02

**Solcast and Open-Meteo are read for every day they publish; Solar Lab's KT for today reads right.**

- **Solcast and Open-Meteo are read for every day they publish, even when only one of their entities is chosen.** A Solver pointed at Solcast's "forecast today" entity (in settings, or in a device setup imported from them) used to see no sun after today and could plan to fill the battery from the grid. Nimbus now finds the integration's other days itself.
- **A Repair when the solar forecast stops short of the plan.** When whole days of the plan have next to no solar while another day has real solar, Settings → Repairs names those days. It points at the source, since Solcast and Open-Meteo no longer cause it.
- **Diagnostics include Solar Lab's own forecast:** its rows, today and the day totals, so a day's total can be checked against its curve from a download (#2731).
- **Solar Lab's KT for today is the rest of the day's share of a clear sky.** Today's row divided the whole day's total by the clear sky of the rest of the day only, so it read about 6 in the afternoon (the other days read 0 to 1). Each day's KT now comes from the part of the day forecast (#2732).
- **Solar Lab's day totals match its curve.** Each day's total, and today's rest, is the area under the rows the card plots; a test now pins it (#2731).
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): the plan changes only where the Solver's solar forecast is one Solcast or Open-Meteo entity on its own (a settings field with auto-include off, or a device setup imported from one): those installs now plan with the integration's later days instead of no solar after today. Every other install plans as before. The Repair is new everywhere; Solar Lab's KT and the diagnostics download are display only.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at c8b62f11** (`release/0.128.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 16:27 AEST, 2 Dec; read through 16:29).
  - 125 of the 129 Nimbus entities carrying a version read 0.128.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 16:29). All 65 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log since the restart.
  - Solar Lab's KT reads 0.92 for today (0.88, 0.85 and 0.85 for the next three days), and the served card shows the published KT. The diagnostics download carries Solar Lab's forecast (239 rows, three day totals) and no days without solar.
  - Not exercised on devhub: devhub's Solver does not read one Solcast or Open-Meteo entity on its own, so the widening to every day and the stops-short Repair did not fire live. Both are verified by their guard tests, shown failing first, and the device setup reads exactly what the settings read (the DC-006 parity tests).
- Consumer check: no entity id or name changes. Installs whose Solver solar forecast is one Solcast or Open-Meteo entity on its own now plan with that integration's later days; every other plan is unchanged. One new Repair, which clears itself. Solar Lab's KT for today now reads 0 to 1.

## [0.127.0] - 2026-12-02

**Solar Lab scores its own forecast from the first night.**

- **Solar Lab scores its own forecast from the first night.** At 21:00 it notes its own forecast for tomorrow and what the panels made today; each day with both is a scoreboard row, marked *live*, the morning after. Before, the scoreboard stayed empty until 12 days had been forecast from the evening-before weather and measured (a tester saw it empty for days after setting up). Those cross-validated days still join it once there are 12. Display only: the forecast, the model and the plan are unchanged.
- Internal: tests 1020 -> 1020 (the guard is a named part of an existing test).
- Install shapes (#2394): display only. Solar Lab's scoreboard gains live rows from its own 21:00 figures on every install with the solar forecaster on; the forecast, the model and the plan are unchanged everywhere.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at ea686a91** (`release/0.127.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 08:13 AEST, 2 Dec; read through 08:15).
  - 125 of the 129 Nimbus entities carrying a version read 0.127.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 08:15). All 65 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - The served Solar Lab card carries the live-row label and the new empty-scoreboard wording. The scoreboard kept its 38 cross-validated rows.
  - Not exercised on devhub: the first live row. It needs a 21:00 note under 0.127.0 and then the measured day, so it first appears on 3 Dec. The note, the merge of a day's log and the live row are verified by the guard test, shown failing first.
- Consumer check: no entity id or name changes. Solar Lab's scoreboard fills from the first night with rows marked live, and an empty scoreboard says so. The forecast and the plan are unchanged.

## [0.126.0] - 2026-12-01

**Solar Lab keeps its scoreboard through a retrain, says what an empty one waits for, and names its weather runs straight after a restart.**

- **Solar Lab keeps its scoreboard on show while it retrains after a PV-string change.** Changing your PV strings (adding or removing one, or setting a string's tilt or direction) rightly makes Nimbus throw away its model and learn afresh, but the scoreboard went blank with it, which looked broken (a tester saw "after the first training" the day after setting his strings' tilt and direction). The last scoreboard now stays, labelled as from the model trained before the change, until the retrained model has a scoreboard of its own. The old model is still never used for the new strings. The empty scoreboard now says what it waits for: 12 days forecast from the evening-before weather and measured.
- **Solar Lab names its weather runs straight after a restart.** The header read "weather: -" until the first weather pass finished, which can take a while after an update (a tester saw it for 50 minutes), though the forecast was already using the stored weather. The runs on hand are now read from the store when Nimbus starts.
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): display only. The Solar Lab card and its sensor's attributes change; the forecast, the model and the plan are unchanged everywhere.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at 7933cb2e** (`release/0.126.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 20:19 AEST, 1 Dec; read through 20:21).
  - 125 of the 129 Nimbus entities carrying a version read 0.126.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 20:20). All 65 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - Weather runs exercised: straight after the restart, before the first weather pass, the solar forecast already named its runs (ECMWF 1 Dec 00Z, GFS and GEFS 30 Nov 06Z) instead of "-".
  - Scoreboard exercised in part: devhub's PV strings were not changed, so its scoreboard kept its 38 rows and `scoreboard_from_before` is empty, as it should be. The served Solar Lab card carries the new empty-scoreboard wording and the from-before note. Keeping the old scoreboard through a PV-string change is verified by the guard test, shown failing first; it was not exercised on devhub.
- Consumer check: no entity id or name changes. Solar Lab shows its weather runs straight after a restart; after a PV-string change its last scoreboard stays, labelled, until the retrained model has its own; an empty scoreboard says it waits for 12 days. The forecast and the plan are unchanged.

## [0.125.0] - 2026-11-30

**Find my panels first lists the solar inverters it found and asks which to use.**

- Find my panels names each PV String by its own title in its note and its *PV Strings to remove* list (0.124.1 read "PV String String 3" for a PV String titled "String 3").
- **Find my panels asks which solar inverters to use** (#2712). It first lists the integrations on this Home Assistant that report solar power, found by what they report (per-MPPT, per-string, numbered PV inputs or an inverter's DC power), not from a list of brands, and only from integrations that are set up and enabled. The ones the Energy dashboard's solar production leads to are pre-ticked; when it leads to none, every inverter found is. An integration with only a single "solar power" reading is listed only when your Energy dashboard leads to it or no inverter reports per-array power; otherwise it is another integration's derived figure (Amber's, say) and is left out. Ticking none says so, instead of reading like a failed search. Where an inverter reports both DC and AC power, only the DC is offered, so two inverters no longer come out as four arrays.
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): Find my panels changes only when it is run; it now starts with the inverters screen, pre-ticked from the Energy dashboard or, when that leads nowhere, every inverter found. Nothing is created or removed without a tick. The plan is unchanged everywhere.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at e0b25c9e** (`release/0.125.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 14:04 AEST, 30 Nov; read through 14:05).
  - 125 of the 129 Nimbus entities carrying a version read 0.125.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 14:04). All 65 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - #2716 exercised: Configure, Solar forecaster, Find my panels opens on *Solar inverters found*, listing the Sungrow integration (6 array inputs, pre-ticked: devhub's Energy dashboard solar production leads to it) and a test feed's copy (6, unticked). With the Sungrow kept, the next screen offers only its six MPPT sensors and ticks the three with output; the three PV Strings on the test feed are named by their own titles and kept unless ticked. The flow was aborted, nothing saved. The single-reading, DC-over-AC and none-ticked rules are verified by the guard test, shown failing first; devhub has no such integrations.
- Consumer check: no entity id or name changes. Find my panels has a new first screen; nothing is created or removed without a tick. The plan is unchanged.

## [0.124.1] - 2026-11-30

**Find my panels never removes a PV String you didn't tick and finds an inverter behind another integration, and the Energy dashboard's solar forecast shows whole hours.**

- **Find my panels never removes a PV String you didn't tick** (#2712). 0.124.0 removed, on Submit, every PV String on an integration the Energy dashboard doesn't list as solar, which took out a tester's strings on a second, older inverter (a Fronius beside a GoodWe). Those PV Strings are now listed under *PV Strings to remove*, unticked, and only the ticked ones go. A found sensor that reads the same panels as an older PV String still replaces it, as before.
- **Find my panels finds the inverter behind another integration** (#2712). 0.124.0 counted as solar inverters only the integrations the Energy dashboard's solar sources come from, so on an install whose source is made by an integration between the inverter and the dashboard (a flow splitter) it found nothing at all. A source is now followed through whatever it is made from: an entity named in its config, its `source_entity` or `source` attribute, or one of its integration's own entities whose state names a sensor. Every integration along the way with per-array power sensors counts. If the sources still lead to nothing to offer, nothing is filtered, and the screen says so.
- **The Energy dashboard's solar forecast shows whole hours** (Nimbus's own solar forecaster). The forecast is remade every 15 minutes from the time it is made, and each hour that has passed stays on the dashboard as it was last forecast, so each past hour kept only the last quarter-hour or so of its forecast: about a quarter of the real figure (9.4 kW forecast for 09:00 read 2.35 kWh). An hour a forecast starts part-way through is now given the whole hour at the mean of its rows. The forecast itself, Solar Lab and the plan are unchanged.
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): Find my panels changes only when it is run, and nothing is removed without a tick; where nothing can be traced it offers every integration's arrays, as before 0.124.0. The Energy dashboard change touches only Nimbus's own solar forecast as the dashboard sees it, on installs with the solar forecaster on. The plan is unchanged everywhere.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at 5b6e59da** (`release/0.124.1`, installed untagged through Home Assistant's marketplace by branch and restarted at 12:40 AEST, 30 Nov; read through 12:42).
  - 125 of the 129 Nimbus entities carrying a version read 0.124.1; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 12:41). All 65 Solver numbers present and unchanged from a read before the restart (12:25). No Nimbus Repair; no Nimbus error in the system log.
  - #2713 exercised with a declared solar source this time (devhub's Energy dashboard lists its two Sungrow inverters, set up for this test): Find my panels offers only the Sungrow inverter's six MPPT sensors and ticks the three with output; devhub's three PV Strings on a test feed are listed as not from a solar inverter and kept unless ticked (0.124.0 would have removed them). The flow was aborted, nothing saved. The flow-splitter walk is verified by its guard test, shown failing first; devhub has no such integration.
  - #2714 is not exercised on devhub (its Energy dashboard does not use Nimbus's solar forecast); verified by its guard test, shown failing first.
  - Seen on screen: the not-from-a-solar-inverter note reads "PV String String 3" for a PV String titled "String 3" (wording only; fixed next).
- Consumer check: no entity id or name changes. Find my panels removes no PV String unless ticked under the new *PV Strings to remove*, and where the Energy dashboard can't be traced it offers every integration's arrays again. The Energy dashboard's Nimbus solar forecast shows whole hours from this release on (hours already past stay as they were drawn).

## [0.124.0] - 2026-11-30

**Find my panels uses only your solar inverters, the overnight need holds the whole night without buying into a gap, a car's power limits can follow a forecast, and shadow prices per limit and per battery.**

- **Find my panels uses only your solar inverters, and counts nothing twice** (#2678). It picked one integration and dropped the rest, so a site with two inverter brands was offered only one brand's arrays, or, on a tie, an unrelated integration's "solar power" sensor (an EV charger app's), and a hybrid system's own `pv1`-style sensors were missed. Now it offers only the sensors of the site's solar inverters: the integrations behind the Energy dashboard's solar production sources, following a helper (a Riemann sum, a utility meter) to the sensor it reads; every integration when there is no solar source. A PV String on any other integration's sensor is replaced on Submit. A site total that reads the sum of other sensors is the input and the sensors it counts are left unticked; a total whose parts are already PV Strings, and a copy of the same panels (recorded hourly readings within 1 %, best match by a clear margin), are left unticked. To pick up the change on an install that already ran it: Configure -> Solar forecaster -> Find my panels, then Submit.
- **The overnight need holds the whole night's need, without buying into a gap** (#2651, Mark Purcell's decision on #2650). The need curve is no longer capped at what the battery could reach from solar alone, so on a day the battery fills from cheap midday grid the rule still holds the evening back for the night. A battery already under the curve when a solve lands mid-night is priced from where it is: only selling further below the need pays the premium, so the plan never buys from the grid into a gap it can't change (#2667). Still off unless *Battery Overnight Need Premium* is set.
- **A battery participant's power limits can follow a forecast** (#2699, part of #2650). Two optional fields, *Charge power limit forecast* and *Discharge power limit forecast*, take an entity whose `forecast` attribute says how much the battery can charge or discharge in each period, in kW or W (a charger-availability template, say: 25 kW on a DC charger, 11.52 kW on an AC one, 0 on neither). Each period's limit comes from it, under the participant's own max power and any limit the charger model already sets; with no forecast its reading now holds for every period. Blank: no change.
- **Shadow prices per constraint and per battery** (#2684). The plan sensor's shadow prices were four single figures for the whole site. A new attribute beside them, `binding_constraints_now`, lists every limit that carries a price in the current period, largest first (up to 12), each with what it is, what it belongs to (`site`, `grid`, `battery`, `reserve`, `charger` or `p2p`), which battery or shared charger, and its $/kWh: each battery's own power limits, energy limits, availability, departure target, discharge budget and value of stored energy (the home battery and every battery participant by name), the reserve and the overnight need, the grid import and export limits, a shared charger and the P2P commitments. **Download diagnostics** carries the list in full and `battery_stored_energy_value`, each battery's value of one more stored kWh for every period of the plan. Every existing field (`energy_shadow_price_now`, `reserve_shadow_price_now`, `p2p_volume_cap_shadow_price`, `binding_constraint_now`, `binding_constraint_shadow_price`, the per-period `shadow_price`) is unchanged; the new list is live only, not recorded. The setup guide explains each row (*What is limiting the plan, and what each limit is worth*). Internal: tests 1020 -> 1020 (new checks are named parts of existing tests); golden snapshots unchanged.
- The Solar forecaster screen now says the *Find my panels now* tick, at the bottom of the same form, is where the PV Strings change.
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): Find my panels changes only what the options screen offers and ticks; with no solar source in the Energy dashboard nothing is filtered, as before. The overnight need still changes the plan only where its premium is set (0 = off). The power-limit forecast fields are blank by default (no change). Shadow prices per limit and per battery are new attributes beside the old ones; the plan itself is unchanged where none of these is set (golden snapshots unchanged).
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at d8ff6cd3** (`release/0.124.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 06:33 AEST, 30 Nov; read through 06:36).
  - 125 of the 129 Nimbus entities carrying a version read 0.124.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 06:35). All 65 Solver numbers present and unchanged from a read before the restart (06:22). No Nimbus Repair; no Nimbus error in the system log. The plan publishes `binding_constraints_now` (#2684) and `overnight_need` (#2651).
  - #2678: Find my panels on devhub, which has no solar source in its Energy dashboard, so nothing is filtered (the documented fallback): it offers the Sungrow inverter's six MPPT sensors and a test feed's copies of them; the copies are marked "already counted" and left unticked, and the three MPPTs with output are ticked. The flow was aborted, nothing saved.
  - #2651/#2703 exercised with the rule on: devhub keeps an earlier test's premium (0.40) and contingency (3 %), and the plan publishes `overnight_need` (target 18.76 % from period 31, the next night, 22.4 h until solar covers the house) and solves `optimal`. The mid-night case (a night already running at period 0) is verified by its guard test, shown failing first.
  - #2699 is verified by its guard test, shown failing first; the two fields are new in this release and are blank on devhub's one participant (Test EV), so its plan is unchanged.
- Consumer check: no entity id or name changes. Find my panels may now offer fewer sensors where the Energy dashboard lists solar sources (only those integrations), and replaces on Submit a PV String on any other integration. Two new optional battery-participant fields (blank by default). The overnight need, where switched on, no longer buys into a gap already there mid-night. New plan attributes `binding_constraints_now` and per-battery shadow prices.

## [0.123.0] - 2026-11-29

**A Home Assistant restart no longer waits on the solar forecaster, and "what's limiting the plan" can name a battery at its full rate.**

- **A Home Assistant restart never waits on the solar forecaster** (#2695). Its worker process was not stopped when Home Assistant stopped (a restart doesn't unload integrations), and Python waits for a process pool's running work at exit, so a weather decode or training job in progress could hold a restart for minutes. The worker is now terminated when Home Assistant stops, and when the forecaster is switched off.
- **"What's limiting the plan now" names a battery at its power limit** (#2692). `binding_constraint_now` looked up battery variables under names the plan never uses, so a battery charging or discharging at its full rate was never named; only grid limits could be. It now reads the home battery's real variables and its own power, not the fleet total.
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): the restart fix applies only where the solar forecaster is on; the label fix changes only `binding_constraint_now` (and its shadow price) on a period where a battery sits at its own power limit. The plan itself is unchanged everywhere (golden snapshots unchanged).
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at a284b066** (`release/0.123.0`, installed untagged through Home Assistant's marketplace by branch and restarted at 18:21 AEST, 29 Nov; read through 18:27).
  - 125 of the 129 Nimbus entities carrying a version read 0.123.0; the other four are the daily reports. No Nimbus entity unavailable; plan `optimal` (solved 18:25). All 65 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log. What's new leads with 0.123.0. Topology unchanged; the diagnostics download works and carries no email address.
  - #2695, measured on devhub with the solar forecaster on (`ready`): a restart shut down by 0.122.0 took 3 min 45 s from the restart call to the API answering (18:21:16 to 18:25:01); the next restart, shut down by 0.123.0, took 71 s (down after 24 s, back at 18:27:23).
  - #2692 is verified by its guard test, shown failing first ("Nothing currently binding" for a battery at its discharge limit); devhub's plan had no battery at its power limit at read time.
- Consumer check: no setting, entity id or name changes. A restart with the solar forecaster on no longer waits for its worker. `binding_constraint_now` can now name a battery at its power limit (and give that limit's shadow price) where it used to say nothing or name a grid row.

## [0.122.0] - 2026-11-29

**The Cottonwood golden rules: the battery can hold tonight's need, cars follow their charger, and every settings change is recorded and can be backtested first.**

- **The plan re-solves when a car is plugged in or out** (#2659, part of #2650). A Battery Participant's availability change used to reach the plan at the next regular solve, up to five minutes later. Now one solve runs about 10 seconds after its **Availability sensor** changes between available and not. Changes within those 10 seconds make one solve, two of these solves start at least a minute apart, and a change that means the same (one listed state to another, a dropout that comes back, an attribute update) makes none. Nothing to set; a participant with no availability sensor is not watched. See [How Nimbus updates](docs/how-nimbus-updates.md).
- **Deferrable loads can be worth more on solar** (#2654, part of #2650). A new optional field, *Solar credit*, gives a deferrable load a higher $/kWh credit in the periods where the solar forecast covers the house's forecast use plus the load's own power, and its normal credit everywhere else. The Solver already accepted a per-period credit; the load builder now builds one from the solar and house forecasts instead of always flattening it to one number. Blank = off, and nothing changes for an install that doesn't set it.
- **A car's availability follows where it is plugged in, and rolls with the clock** (#2652, part of #2650). A Battery Participant gains optional fields, all blank by default (nothing changes until one is set): **Away hours** (was a fixed 1 hour) and a **Return-by time**; **This car is the one on the charger**, for two cars sharing a charger that does not say which is on it; a **Session running sensor** (plugged in with the session off, the car is left alone for the away hours), read by its states or, for a power sensor, by a reading above a threshold; a **Second charger** (its on-it sensor or power reading, its own charge and discharge limits, swap hours, a stays-until time, and whether the car may charge and discharge or only discharge on the main charger after the swap), so a car on a slower or charge-only charger is planned at that charger's limits now and on its main charger after the swap hours; a daily **Plugged-in-only window** (e.g. 22:00 to 06:00) in whose current or next occurrence a car has only what it is plugged into now; and a **Discharge budget per plug-in**, in kWh or in Ah at the pack voltage, for a car that ends a discharge session itself: the plan counts only on what is left of this plug-in until the car is really replugged, or on one plug-in's budget per interval when a replug interval is set. Every window is measured from each solve, so it moves out until the car is really moved. A car on its second charger is left out of its shared charger group's limit. The plan also re-solves when one of the new entities changes. See [the setup guide](docs/setup-guide.md#14-battery-participants--a-second-battery-or-an-ev).
- **A settings history** (#2656, part of #2650). Nimbus now records every change to its settings with the time and the old and new value: a Solver-tab value when it is saved, the hub options and each part's settings (parts added, removed or renamed too) at the reload that follows: the latest 10 on `sensor.nimbus_status` (`settings_changes`, not recorded), up to 500 in **Download diagnostics** (`settings_history`). See [Settings history](docs/settings-history.md).
- **Extreme-event scenarios for the Solver** (#2657, part of #2650). `solver/scenarios.py` injects five synthetic events into the reference household's day and checks what the plan does in each: baseline (S0), minimum system load at -28 c with high solar (no export, battery full by the end, S1), a morning and an evening lack-of-reserve event at 100-230 c (no import, S2/S3), and a 1500 c spike (no import, export at what the battery allows, S4). It runs in CI and can be run after any tuning or Solver change.
- **The daily quality report names a battery limit the plan doesn't know** (#2653, part of #2650). New `delivery_limits` on `sensor.nimbus_solver_quality_report`: for each SoC band and direction, hours where the home battery was following the plan but delivered clearly less than it asked (for example a discharge derate near empty), with the most it delivered against the most the plan asked. Compares the recorded `sensor.nimbus_solver_current_battery_kw` with the battery power sensor. Empty when nothing is systematic. `tracking_fidelity` is unchanged.
- **The battery can hold what the house needs tonight** (Solver tab → *Reserve and price spikes* → **Below-need premium** and **Morning contingency**, off by default; #2651, part of #2650, Mark Purcell): with a premium above 0, the plan keeps the forecast house load from each period of the night until solar next covers the house, plus the contingency, and releases it as the night goes on, so the battery reaches the morning near-empty without importing overnight because it sold too much in the evening. Energy above that sells as before; a kWh below it sells only when the price beats the premium on top of buying it back (a spike). Nothing is bought to reach it, and a battery already below it is kept on the house. Worked out from the load and solar forecasts the plan already uses, with no clock times. The flat Battery Reserve is unchanged, and so is every plan while the premium is 0. `sensor.nimbus_solver_battery_forecast` gains an `overnight_need` attribute while it is on. See [the configuration reference](docs/configuration-reference.md).
- Internal: tests 1020 → 1020 (the new checks went into existing tests).
- **Backtest a settings change before making it** (#2655, part of #2650). New action `nimbus_load.backtest_settings_change`: plans each of the last N real days (default 14) with the live settings and with the proposed ones, judges both in real money, and returns a verdict (`beats`, `does_not_beat`, `not_enough_days`, `untestable`), the per-day costs and both sides' battery throughput. Read-only. See [Backtest a settings change](docs/backtest-a-settings-change.md).
- Install shapes (#2394): what changes the plan is opt-in and leaves it unchanged until its own setting is filled in: the overnight need (#2651, premium 0 = off), the charger model (#2652, no charger entity = off) and the solar credit (#2654, no credit = off). Always on, without changing the plan: the re-solve on a plug change (#2659, sooner re-solves only), the settings history (#2656) and the quality report's battery-limit line (#2653). The scenarios (#2657) are tests only; the backtest (#2655) runs only when asked. Golden snapshots: unchanged apart from the history request #2653's scoring adds. The reference household: plan unchanged.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at d43cb9b6** (`release/0.122.0`, installed untagged through Home Assistant's marketplace by branch and restarted by 16:22 AEST, 29 Nov; read through 16:26).
  - 125 of the 129 Nimbus entities carrying a version read 0.122.0; the other four are the daily reports (three on 0.118.0, the quality report on 0.119.0). No Nimbus entity unavailable; plan `optimal` (solved 16:26). All 63 earlier Solver numbers present and unchanged from a read before the restart; the two new ones (#2651) present. No Nimbus Repair; no Nimbus error in the system log. What's new leads with 0.122.0.
  - #2651 exercised with the rule on: devhub kept an earlier test's premium (0.40) and contingency (3 %), so `sensor.nimbus_solver_battery_forecast` publishes `overnight_need` (target 20.15 % on entering the night, 13.6 h until solar covers the house) and the plan solves `optimal`. Both numbers default to 0 (off) on any install that never set them.
  - #2655: `nimbus_load.backtest_settings_change` is registered (15 services). #2656: the diagnostics download carries `settings_history` (empty here: no change since the upgrade), and still no email address. #2652: the one battery participant reports without `ev_availability` (no charger entity set: model off).
  - Topology unchanged (devhub has Power Sources).
- Consumer check: two new Solver-tab numbers (*Battery Overnight Need Premium*, *Battery Morning Contingency*, both 0 = off), new optional fields on the battery participant form (charger and session entities, budgets), a *Solar credit* field on deferrable loads, and a new action (`nimbus_load.backtest_settings_change`). No existing setting, entity id or name changes. Until those are set, the plan is unchanged; the re-solve on a plug change only makes re-solves sooner.

## [0.121.0] - 2026-11-29

**Turning the solar forecaster on no longer hides the home system on the Topology diagram, and diagnostics never carry another integration's email address.**

- **The Topology diagram keeps the home system when the solar forecaster is on** (#2680). Find my panels makes PV Strings with no Power Source; one of them was enough to drop the diagram's derived home inverter and battery (#575), leaving only battery participants. With no Power Source, the home system is still drawn, with those PV Strings (and any unassigned Battery Towers) under it in place of its own solar sensor or battery, so nothing is drawn twice.
- **Diagnostics never carry an email address from another integration** (#2681). An integration that puts a person's email in an entity's id and name (an EV app's "Solar power" sensor, on one install) had it copied into the diagnostics download through any Nimbus setting that names that entity. The download now replaces every email address, and its entity-id form, with a placeholder; Nimbus's stored settings are unchanged.
- Internal: tests 1020 -> 1020 (each guard is a named part of an existing test).
- Install shapes (#2394): the Topology change applies only to installs with no Power Source and at least one PV String or Battery Tower (the reference household has Power Sources: unchanged). Diagnostics change only where an entity's name carries an email address.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at 2ad1b3a3** (`release/0.121.0`, installed untagged through Home Assistant's marketplace by branch and restarted by 15:19 AEST, 29 Nov; read through 15:23).
  - 125 of the 129 Nimbus entities carrying a version read 0.121.0; the other four are the daily reports (three on 0.118.0, the quality report on 0.119.0). No Nimbus entity unavailable; plan `optimal` (solved 15:23). All 63 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log. What's new leads with 0.121.0.
  - Topology: devhub has Power Sources, so `sensor.nimbus_topology_config`'s power sources, PV strings and battery towers read identical before and after (the new path applies only with no Power Source; it is verified by its guard test, shown failing first with only the participant drawn).
  - Diagnostics: the config-entry download works (1.6 MB, 42 subentries) and carries no email address. The scrub is verified by its guard test, shown failing first: an email in another integration's entity name and id reached the dump.
- Consumer check: no setting, entity id or name changes. On an install with no Power Source and a PV String or Battery Tower, the Topology diagram now draws the home system with them under it; everywhere else it is unchanged. Diagnostics downloads replace email addresses with a placeholder; stored settings are unchanged.

## [0.120.0] - 2026-11-29

**With no P2P block, the plan sells at the best prices again, and a P2P block set above the export limit no longer stops Nimbus.**

- **With no P2P block, the plan sells on price** (#2671). The battery's end-of-horizon value was also credited at every midnight in the plan, so energy merely held through midnight earned a credit and was sold an hour later: a tester's plan skipped 15.0-15.6 c hours before midnight to sell at 12.2-12.9 c after it. The midnight credits now apply only while a P2P block is configured (the committed-window case they were built for); installs with blocks are unchanged.

- **A P2P block above the export limit no longer stops Nimbus** (#2674). A block rate above the export limit (a tester set 21 kW against a 20 kW limit) made every solve fail, so every Nimbus sensor went unavailable. The block is now planned at the export limit, with a warning in the log saying to lower it.
- **Docs: why the battery dispatch blueprint's *Minimum dwell* is in the follower** (#2658, part of #2650). It is the follower's one deliberate exception to "followers add no logic": it holds only the inverter's mode (never the power) to spare the mode switch, a hardware cost the plan doesn't see; the economic damping is the plan's own *Direction Change Margin*. Set it to 0 for a pure follower. No behaviour change (the default stays 3 minutes).
- Internal: tests 1020 -> 1020 (the guard is a named part of an existing test).
- Install shapes (#2394): changes the plan only on installs with no P2P block configured (all three block rates 0) and a horizon crossing midnight; seen on a tester's install. The reference household and any install with a block: unchanged (verified by the golden snapshots of block scenarios, unchanged). The block cap changes only installs with a block rate above their export limit, which previously could not solve at all.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at dc5db9d9** (`release/0.120.0` with #2674 cherry-picked and the What's new line for it, installed untagged through Home Assistant's marketplace by branch and restarted by 12:48 AEST, 29 Nov; read through 12:52). Earlier reads at bbd540ec (11:53-11:57, before #2674) and adde8e81 (12:33-12:37, before its What's new line) gave the same results.
  - 125 of the 129 Nimbus entities carrying a version read 0.120.0; the other four are the daily reports (three on 0.118.0, the quality report on 0.119.0). No Nimbus entity unavailable from this release; plan `optimal` (solved 12:52). All 63 Solver numbers present and unchanged from a read before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - `sensor.nimbus_status` What's new leads with 0.120.0, with both items (selling on price with no block; a block above the export limit capped).
  - The no-block fix (terminal value at the horizon's end only) is verified by its guard test and the golden snapshots: the 18 no-block scenarios crossing midnight changed, the block scenarios did not (regenerated with CI's highspy 1.16.0; a control run on the previous main reproduced every snapshot unchanged). It was also reproduced from the tester's own diagnostics: before, the plan sold at 12.2-12.9 c after midnight while skipping 15.0-15.6 c before it; with the fix it sells at 15.0-17.0 c before midnight.
  - The block cap (#2674) is verified by its guard test, shown failing first (a 31 kW block against a 30 kW export limit raised the same `ValueError` the tester's install logged on every solve) and passing with the fix (plan `optimal`, block planned at 30 kW). devhub's own blocks sit under its export limit, so on devhub the cap leaves the plan unchanged, as expected.
- Consumer check: no setting, entity id or name changes. With no P2P block configured, a plan spanning midnight sells at different (better) hours; with any block configured, nothing changes. A block set above the export limit now runs at the export limit (with a log warning) instead of making Nimbus unavailable; a block at or under the limit is unchanged.

## [0.119.0] - 2026-11-29

**Nimbus can forecast your solar itself, from free weather models, and shows the weather with it.**

- **Nimbus's own solar forecast** (Configure → *Solar forecaster*, off by default): forecasts your panels from three free global weather models (ECMWF, NOAA GFS, NOAA GEFS), learning each PV String's size, shading and scattered light from its own output; `sensor.nimbus_solar_forecast` carries p10/p50/p90 for about four days (all three models to 120 hours; the plan takes the days after tomorrow only once the install has learned its bias at that range), its learned arrays and its own score. Choose what the plan does with it: forecast only, blend, or plan on it alone. *Find my panels now* adds a PV String for each per-MPPT or per-string power sensor. PV Strings gain optional tilt and direction. Two Repairs: no PV Strings, and no weather for over a day. The **Solar Lab** tab shows it all, with a gently animated weather strip under the chart: sun, cloud, rain, showers and thunderstorms every 3 hours, day and night (hover or tap for the numbers). The same weather is `weather.nimbus_weather`, a standard weather entity (now, 3-hourly and daily forecasts) for weather cards and automations, shown from the first download. It can be the solar forecast on Home Assistant's Energy dashboard (Configure → Solar forecaster → *Show it in the Energy dashboard for*; Nimbus keeps itself there, as the Energy settings screen lists only service-type integrations), and kWh sensors give today, the rest of today and tomorrow. Its weather strip and weather entity take ECMWF's newer 12Z run for the next 48 hours (the solar forecast stays on the evening-before run, measured no worse). It downloads about 230 MB of weather a day. See [the docs page](docs/solar-forecaster.md).
- Reviewed by Mark Purcell across several passes (#2644, #2645, #2646), no blockers.
- Internal: tests 1020 → 1020 (the new checks went into existing tests).
- Install shapes (#2394): off by default, so nothing changes until it is turned on in Configure. Once on, the plan uses it only as chosen (forecast only, blend or alone), and the days after tomorrow only once learned. Seen on the reference household and the test box; Mark Purcell's install: unseen, nothing changes unless turned on.
- Devhub validation: **confirmed live on devhub (HA 2026.11.3) at 29a0d80d** (`release/0.119.0`, installed untagged through Home Assistant's marketplace by branch at 06:36 AEST, 29 Nov, restarted; read through 06:41).
  - 125 of the 129 Nimbus entities carrying a version read 0.119.0; the other four are the daily reports (0.118.0). No Nimbus entity unavailable; plan `optimal` (solved 06:41). All 63 Solver numbers present and unchanged from a read just before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - With the solar forecaster on: `sensor.nimbus_solar_forecast`, `weather.nimbus_weather` and the three kWh sensors report values after the restart; the forecast carries its weather strip and `plan_until`; the served `nimbus-solar-card.js` has the weather strip.
  - `sensor.nimbus_status` What's new leads with 0.119.0.
- Consumer check: the solar forecaster is off by default. New entities only while it is on: `sensor.nimbus_solar_forecast`, `weather.nimbus_weather`, `sensor.nimbus_solar_forecast_today`, `_today_remaining` and `_tomorrow`; a Solar Lab tab after Forecaster. New options under Configure → Solar forecaster; PV Strings gain optional tilt and direction. No existing setting, entity id or name changes.

## [0.118.0] - 2026-11-27

**The settings forms for a car, a controllable load and a power signal now save what you enter.**

- **An emptied optional setting stays empty** (#2640). Reopening a Battery Participant, Controllable Load or Power Signal and emptying an optional field (an EV's departure hour and required SoC, a load's *Device to command*, a schedule's hours) put the old value back on Save, so it could not be removed. Now it is removed. Seen by a tester removing an EV's departure target.
- **Decimals are accepted in those forms** (#2640). Money, kW, kWh, degree and hour boxes took whole numbers only, so a 0.15 $/kWh Salvage value or a 7.4 kW charger could not be entered. Minutes stay whole.
- **Docs:** *Auto-include solar* finds Open-Meteo Solar Forecast by its integration, whatever its sensors are called (#2639).
- Internal: tests 1019 → 1020.
- Install shapes (#2394): touches anyone who edits a Battery Participant, Controllable Load or Power Signal; nothing changes for a part that is not edited. Seen on a tester's EV participant. The reference household and Mark Purcell's install: unseen, no change expected.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at e56cd1e3** (`release/0.118.0`, installed untagged through Home Assistant's marketplace by branch at 12:00 AEST, 27 Nov, restarted; read through 12:03).
  - 125 of the 129 Nimbus entities carrying a version read 0.118.0; the other four are the daily reports (0.117.0). No Nimbus entity unavailable; plan `optimal` (solved 12:02). All 63 Solver numbers present and unchanged from a read just before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - The test box's EV Battery Participant, reopened: its money, kW and kWh boxes take any decimal (`step: any`); departure hour and required SoC are pre-filled as suggestions, not defaults. Saved with both emptied and a 0.15 Salvage value, then reopened: departure hour and required SoC empty, Salvage value 0.15. Restored to its earlier settings afterwards (reopened: identical).
  - `sensor.nimbus_status` What's new leads with 0.118.0.
- Consumer check: no setting, entity id or name changes. A part's emptied optional field is now left out of its saved settings (before, the old value stayed); number boxes accept decimals.

## [0.117.0] - 2026-11-26

**An export that is almost all solar stays in self-consume.**

- **New plan flag `dispatch_solar_export`, and the battery dispatch blueprint self-consumes on it** (#2633). With the battery full, the plan may sell spare solar while giving the battery a small discharge. The blueprint used to force Discharge, and in *Grid export* (sell power) mode it sent the whole planned export as the target, so when the sun came in under forecast a tester's inverter discharged the battery to hold it. Now, while the battery's discharge is at most 10 % of the planned export (and the export is above 0.5 kW), the blueprint self-consumes, which exports the solar that is really there. A battery sale such as a P2P block (discharge about equal to the export) still forces Discharge. Reviewed by Mark Purcell. **Re-import the battery dispatch blueprint** to use it.
- Internal: tests 1015 → 1019.
- Install shapes (#2394): touches installs that discharge with the battery dispatch blueprint; seen on a tester's GoodWe in sell-power mode. The reference household's dispatch automation is its own and does not read the flag. In the recorded scenarios one row in 24 sets the flag.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at b99325df** (`release/0.117.0`, installed untagged through Home Assistant's marketplace by branch at 18:37 AEST, 26 Nov, restarted; read through 18:39).
  - 125 of the 129 Nimbus entities carrying a version read 0.117.0; the other four are the daily reports (0.114.0). No Nimbus entity unavailable; plan `optimal` (solved 18:39). All 63 Solver numbers present and unchanged from a read just before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - `dispatch_solar_export` on all 202 rows of the test box's plan, true on 14 (tomorrow's daytime spare-solar export rows).
  - `sensor.nimbus_status` What's new leads with 0.117.0.
- Consumer check: one new per-row plan attribute, `dispatch_solar_export`. No setting, entity id or name changes. The battery dispatch blueprint self-consumes on it; re-import the blueprint.

## [0.116.0] - 2026-11-26

**Two dispatch fixes: a charge that is almost all solar stays in self-consume, and the dispatch no longer runs several times a second.**

- **A charge with a small grid share stays a solar charge** (#2631). The plan sometimes takes a sliver of a big charge from the grid (a tester's: about 1 kW of a 17 kW charge). Any grid share above 0.05 kW used to switch the dispatch to a forced Charge at the full rate for minutes. Now a charge with at most 10 % from the grid stays in self-consume, which soaks up the solar that is really there; a real grid charge (a cheap-price top-up) still forces Charge. Reviewed by Mark Purcell.
- **The battery dispatch wakes only when the allowed charge itself moves** (#2632). The allowed-charge sensor rewrote its live attributes on every meter tick, and the dispatch woke on each one: 2-5 runs a second on a tester's install, each leaving a trace, so the decisions worth reading were gone within a minute. The blueprint's trigger now fires only on the value ("to: ~"; checked on a live Home Assistant: 7 runs before, 2 after, on the same updates), and the value publishes a fall at once and a rise in 0.1 kW steps, so it never shows more headroom under the site limit than is real. The site import guard is unchanged. **Re-import the battery dispatch blueprint** to use it.
- Internal: tests 1007 → 1015.
- Install shapes (#2394): both touch every install that charges with the battery dispatch blueprint. Seen on a tester's GoodWe (both); the reference household's dispatch automation is its own and does not use the blueprint's trigger. Mark Purcell's install: unseen, no change expected beyond fewer automation runs.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at fcc41c41** (`release/0.116.0`, installed untagged through Home Assistant's marketplace by branch at 16:05 AEST, 26 Nov, restarted; read through 16:08).
  - 125 of the 129 Nimbus entities carrying a version read 0.116.0; the other four are the daily reports (0.114.0). No Nimbus entity unavailable; plan `optimal` (solved 16:07). All 63 Solver numbers present and unchanged from a read just before the restart. No Nimbus Repair; no Nimbus error in the system log. `sensor.nimbus_battery_allowed_charge_kw` live (44.9 kW against the test box's 44 kW limit).
  - `sensor.nimbus_status` What's new leads with 0.116.0.
  - The blueprint trigger (`to: ~`) was checked on this Home Assistant before merge (#2632: 7 runs with a plain trigger, 2 with `to: ~`, on 5 attribute-only and 2 value updates). The small-grid-share rule is covered by `test_solar_charge_small_grid_share.py`; the test box has no inverter to drive.
- Consumer check: no setting, entity id or name changes. `dispatch_solar_charge` is now also true for a charge with up to 10 % from the grid; `sensor.nimbus_battery_allowed_charge_kw`'s value moves in 0.1 kW steps on a rise (a fall at once); the battery dispatch blueprint's allowed-charge trigger ignores attribute-only updates (re-import it).

## [0.115.0] - 2026-11-26

**A zero-export offset for sell-power inverters, and safer cards.**

- **New battery dispatch blueprint input: Zero-export offset** (#2626, 0-1 kW, default 0). In *Grid export* (sell power) mode, a discharge that only covers the house sends 0 kW, and some inverters then import a little (a tester's imported about 0.22 kW; 0.25 kW gave a small export instead). Set the offset and it is added while the plan exports 0.5 kW or less; above that the export bias applies. Battery power mode and charging are unchanged. In the going-live guide. **Re-import the battery dispatch blueprint** to use it.
- **Cards:** the dispatch card's source labels and the forecast card's chart error message are now escaped before they reach the page (#2628). An injection test rendered all six cards with real plan data and every text value replaced by a script: no outside text (entity names, units, card settings) ran; these two only ever carried Nimbus's own words or a chart library's message.
- Internal: tests 1004 → 1007.
- Install shapes (#2394): the offset is opt-in (default 0) on every shape; seen on a tester's GoodWe in sell-power mode. Reference household and Mark Purcell's install: Battery power mode, no change. The card change has no visible effect on any install.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 6c0324ca** (`release/0.115.0`, installed untagged through Home Assistant's marketplace by branch at 07:42 AEST, 26 Nov, restarted; read through 07:45).
  - 125 of the 129 Nimbus entities carrying a version read 0.115.0; the other four are the daily reports (0.114.0). No Nimbus entity unavailable; plan `optimal` (solved 07:44). All 63 Solver numbers present and unchanged from a read just before the restart. No Nimbus Repair; no Nimbus error in the system log.
  - Served cards: `/nimbus_load/nimbus-dispatch-card-v4.js` escapes the source labels and `/nimbus_load/nimbus-forecast-card.js` writes a chart error as text (both read from the served files).
  - `sensor.nimbus_status` What's new leads with 0.115.0.
  - The Zero-export offset is a blueprint input (the blueprint is imported from the repository, not installed with the integration): covered by `test_a_zero_export_offset_stops_the_import_at_a_zero_sell_power`; not driven on the test box, which has no sell-power inverter.
- Consumer check: no setting, entity id or name changes in the integration. The battery dispatch blueprint gains one input, *Zero-export offset* (default 0: no behaviour change until set); re-import the blueprint to use it.

## [0.114.0] - 2026-11-25

**Export bias: a steady top-up while selling, on the Solver tab's P2P card.**

- **New setting: Solver tab → P2P → Export bias** (#2621, #2623; `number.nimbus_solver_p2p_export_bias_kw`, 0-3 kW, default 0). Some inverters deliver a steady amount less at the grid meter than they are asked for: a household's 14 kW block exported 13.6 kW, its 10.5 kW block 10.2 kW (measured with the panels dark: 0.40 and 0.33 kW short). Set the gap here and the battery dispatch blueprint adds it to the battery while the plan exports to the grid; charging, and discharging only to cover the house, are unchanged. **It reads no meter, so it cannot swing** (an earlier draft that trimmed against the meter each cycle was dropped on Mark Purcell's review). Also in Help → Start here (step 7) and the going-live guide. The blueprint also has its own *Export bias* input, which takes priority when set. **Re-import the battery dispatch blueprint** to use it.
- Internal: tests 999 → 1004.
- Install shapes (#2394): opt-in (default 0) on every shape. Reference household: its own dispatch automation reads the same setting (its config repo). Unseen on Mark Purcell's install and the test box (default 0, no change).
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 817d3963** (`release/0.114.0`, installed untagged through Home Assistant's marketplace by branch at 07:41 AEST, 25 Nov, restarted; read through 07:43).
  - 125 of the 129 Nimbus entities carrying a version read 0.114.0; the other four are the daily reports (0.113.0). No Nimbus entity unavailable; plan `optimal` (solved 07:42). 63 Solver numbers: the 62 from before the restart unchanged, plus the new `number.nimbus_solver_p2p_export_bias_kw` ("P2P Export Bias", 0-3 kW, state 0.0), published on `sensor.nimbus_solver_config`.
  - `sensor.nimbus_status` What's new leads with 0.114.0.
  - The stored Solver tab on the test box is unchanged by an upgrade, as designed (Nimbus writes no dashboard): the new P2P row reaches a dashboard through Help → *Check for updates* → *Add updated tabs beside mine*. Not pressed here by Claude (dashboards are the household's); the row's presence in the tab template is covered by `test_p2p_export_bias_setting.py`.
- Consumer check: one new setting, `number.nimbus_solver_p2p_export_bias_kw` (default 0: no behaviour change until set). The battery dispatch blueprint reads it; re-import the blueprint. Help's Start here gains step 7. No other entity id, name or behaviour changes.

## [0.113.0] - 2026-11-24

**A P2P settlement history that stops advancing is reported.**

- **New Repair: "your P2P settlement history has stopped advancing"** (#2618). A tester's retailer stopped publishing settled meter data for four days. Nimbus kept planning each night's P2P volume and match share from the last settled days it had, and the daily report had no settled figures, with nothing to say so. When the **P2P settlement history** sensor's newest settled day is more than 3 days old (it normally runs one day behind), a Repair names the sensor and the day and says what is affected. Nothing needs changing in Nimbus; it clears itself once the retailer catches up.
- Internal: tests 997 → 999.
- Install shapes (#2394): touches installs with a P2P settlement history sensor (LocalVolts v2). Seen on a tester's install (diagnostics: four days behind). Reference household: one day behind, no Repair. Mark Purcell's install: no settlement history sensor, unchanged.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at d396d429** (`release/0.113.0`, installed untagged through Home Assistant's marketplace by branch at 12:17 AEST, 24 Nov, restarted; read through 12:20).
  - 125 of the 129 Nimbus entities carrying a version read 0.113.0; the other four are the daily reports (0.111.0). No Nimbus entity unavailable; plan `optimal` (solved 12:19); all 62 Solver numbers present and unchanged from a read just before the restart.
  - The test box's settlement history sensor's newest settled day is 23 Nov (one day behind): no Repair, as expected. The Repair itself was not raised live here (that needs a settlement history more than 3 days behind); its finding and wording are covered by the tests (`test_settlement_history_stale.py`, `test_setup_health.py`); the condition was seen in a tester's diagnostics.
  - `sensor.nimbus_status` What's new leads with 0.113.0.
- Consumer check: no setting, entity id or name changes; one new Repair (`p2p_settlement_history_stale`). Plans are unchanged.

## [0.112.0] - 2026-11-24

**Prices past your retailer's forecast keep your retail markup, and a regional price sensor that stops updating is reported.**

- **Fix: days past your retailer's own price forecast were priced at bare wholesale, with spikes at a few fixed times** (#2615). Nimbus prices the days your retailer's forecast does not reach as the regional wholesale forecast plus your retail markup, learned per 5-minute slot of the day from **Source 2, AEMO: regional price now**. A tester's sensor there had stopped updating: it recorded a value only a few times a day, so the markup was learned in just those slots, as almost the whole retail price (spikes at about 03:30, 11:00 and 13:30 every day), and every other slot had none, so buy and sell were both bare wholesale and overnight grid power looked about half its real cost. The same happened, without the spikes, to a sensor the recorder keeps no history for. Now:
  - a regional price sensor that recorded a value in under half of the last five days' 5-minute intervals, or none, teaches no markup;
  - a new **Repair**, "the regional spot price sensor has stopped updating", names the sensor and says what to pick instead; it clears itself once the sensor updates again;
  - a slot with no learned markup takes the average markup, and with no markup learned at all, prices past the forecast follow wholesale's daily shape at the gap to your last real retail price, never bare wholesale.
- **Check your setting:** **Source 2, AEMO: regional price now** should be a 5-minute *current* price that changes every 5 minutes (for AEMO NEM Data, *Current 5min Period Price* for your region), not a forecast sensor. The markup relearns within about three days of a change.
- Internal: tests 993 → 997. The four rich-site golden scenarios change past the feed (buy and sell kept apart instead of both bare wholesale); the other 18 are unchanged.
- Install shapes (#2394): touches every install with a price forecast array and a regional sensor (the price path past the feed). Seen on a tester's install (stuck regional sensor, diagnostics). Reference household: its regional "now" field pointed at a forecast sensor the recorder does not keep; changed by the household to the 5-minute current price on 24 Nov, after which the markup appeared at once. Mark Purcell's install (Amber, same-poll wholesale): unseen; a slot with no markup now takes the average instead of zero.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 57623f20** (`release/0.112.0`, installed untagged through Home Assistant's marketplace by branch at 08:37 AEST, 24 Nov, restarted; read through 08:40).
  - 125 of the 129 Nimbus entities carrying a version read 0.112.0; the other four are the daily reports (0.111.0). No Nimbus entity unavailable; plan `optimal` (solved 08:39); all 62 Solver numbers present and unchanged from a read just before the restart.
  - The fix, on the test box's price path (a LocalVolts forecast array and a live 5-minute regional sensor): past the array's last row (08:30, 25 Nov) all 144 rows keep buy and sell apart with the learned markup (for example 21:00, 25 Nov: buy 0.1908, sell 0.1055); none at bare wholesale.
  - Repairs: none for Nimbus, as expected with a live regional sensor. The new Repair was not raised live here (that needs the test box's Solver settings pointed at a stuck sensor); its finding and its wording are covered by the tests (`test_stuck_regional_spot.py`, `test_setup_health.py`). On a tester's install the condition was seen in diagnostics.
  - `sensor.nimbus_status` What's new leads with 0.112.0. Log: no Nimbus error; warnings present are known and not from this release (the test car's departure target, two implausible test-meter rows).
- Consumer check: no setting, entity id or name changes. One new Repair (`regional_spot_not_updating`). Prices past the retailer's forecast keep the retail markup where none was learned for a slot, so plans for days 2 to 4 can change on installs whose regional "now" sensor was stuck or unrecorded.

## [0.111.0] - 2026-11-23

**Nimbus is in the HACS default list. Welcome, and thank you for trying it.**

Nimbus is maturing: 1.0 is planned for around January 2027. It drives real battery and grid dispatch on live homes every day, but expect a new release most weeks and some settings to move before 1.0. Start with the [setup guide](https://code-imstillalive.github.io/nimbus/setup-guide/); if anything is wrong or unclear, [open an issue](https://github.com/code-imstillalive/nimbus/issues/new/choose) with a diagnostics download.

This release:

- **Install straight from HACS** (#2606). Search **Nimbus** in HACS; no custom repository needed. Accepted into the HACS default list on 23 Nov 2026 after Frenck's review (hacs/default#12099).
- **Battery dispatch starts on the minute at a price change** (#2597, blueprint). A tester's discharge for a 17:00 price rise started at 17:01:45, two days running. When the clock reaches a minute where a price (import, export or P2P rate) changes, the dispatch follows the plan's row for that minute instead of waiting for the next plan. Between price changes nothing changes.
- **Sell-power inverters: Grid export setpoint and a correction %** (#2599, #2601, #2603, blueprint). Two new, optional settings in the battery dispatch blueprint: **Discharge setpoint** (*Battery power*, the default, or *Grid export* for an inverter driven by an export target, which covers the house load and its own losses) and **Discharge setpoint correction** (default 100 %; for example 104.5 % for an inverter that delivers about 4.5 % short). A tester's 15 kW P2P export arrived as about 14.7 kW. Both default to today's behaviour, so no existing automation changes. Actions also get `export_kw`, the planned grid export. The [going-live guide](https://code-imstillalive.github.io/nimbus/going-live/) says which to use.
- **Fix: a small disk access on Home Assistant's event loop at startup** (#2605, from the HACS review). Finding the temp folder writes and deletes a probe file the first time; it now runs off the event loop.
- **Better first-run help.** The README and docs say where Nimbus stands; Home Assistant's *Documentation* link for Nimbus opens the docs site; a bug-report form asks for the versions and diagnostics we need; and the setup guide covers cards that show "Custom element doesn't exist" (#2513).
- Blueprints are imported from GitHub: **re-import the battery dispatch blueprint** to get the dispatch changes above.
- Internal: tests 988 → 993.
- Install shapes (#2394): the blueprint settings are opt-in, defaults unchanged on every shape; seen on a tester's install (sell-power inverter, P2P blocks). The startup fix touches every shape (setup path only). Reference household and Mark Purcell's install: defaults, no change expected.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at cd622faf** (`release/0.111.0`, installed untagged through Home Assistant's marketplace by branch at 19:14 AEST, 23 Nov, restarted; read through 19:17).
  - 125 of the 129 Nimbus entities carrying a version read 0.111.0; the other four are the daily reports (0.110.0). No Nimbus entity unavailable; plan `optimal` (solved 19:16); all 62 Solver numbers present and unchanged from a read just before the install; no Repairs.
  - The startup fix: no "blocking call" warning in the log after the restart; no Nimbus error. Warnings present are known and not from this release (the test car's low live SoC, two implausible test-meter rows, one skipped tick while the first solve ran).
  - `sensor.nimbus_status` What's new leads with the 0.111.0 entries.
  - The battery dispatch blueprint from this commit saved to devhub through the blueprint websocket: Home Assistant accepted it, shows *Discharge setpoint* (Battery power default / Grid export) and *Discharge setpoint correction* (default 100), and the test dispatch automation using it stayed loaded (`on`). The dispatch behaviour itself is covered by the blueprint tests; live sell-power export is the tester's evening of 23 Nov.
- Consumer check: no setting, entity id or name changes in the integration. The battery dispatch blueprint gains two optional inputs whose defaults keep every existing automation's behaviour; re-importing it is needed for the on-the-minute start. Home Assistant's Documentation link for Nimbus now opens the docs site.

## [0.110.0] - 2026-11-22

**A car charging inside the house is counted once: the house battery no longer holds while the car charges.**

- **Fix: a car charging inside the whole-house meter was counted twice** (#2593). The plan's current period takes its house load from the live whole-house meter, which already includes a car charging in the house; the car's charge was then planned again as the Battery Participant's own battery. A tester's plan (13.0 kW on the meter, 11 kW of it the car) saw no spare solar, held the house battery and exported at -0.1c, and with his grid import limit the house battery's charge rate stepped up and down every minute. The current period now takes what the participants are charging right now off the meter, from each participant's own power sensor (a required participant field). Charging only; an unreadable sensor changes nothing. The meter's own reading is still published as `load_whole_house_live_now_kw`.
- Internal: tests 987 → 988.
- Install shapes (#2394): touches installs with a Battery Participant whose charging is inside the whole-house meter (a tester's car; the test box's Test EV). The reference household has no participant: no change. Mark Purcell's install has two cars as participants; unseen there.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 217bffc2** (`release/0.110.0`, installed untagged through Home Assistant's marketplace by commit at 13:31 AEST, 22 Nov, restarted; read through 13:35).
  - 125 of the 129 Nimbus entities carrying a version read 0.110.0; the other four are the daily reports (0.109.0). No Nimbus entity unavailable; plan `optimal`; all 62 Solver numbers present and unchanged from a read just before the restart; no Repairs.
  - The fix, on the test box's Test EV (its power sensor set to 11 kW charging through its own MQTT topic for two minutes): on this release the whole-house reading was 2.62 kW, so period 0's house load went to the floor, 0.0, not negative (13:33 and 13:34 solves); on the same fix code at 13:06-13:07, 13.12 and 13.08 kW became 2.12 and 2.08. With the car at 0 kW period 0 equals the meter. `load_whole_house_live_now_kw` kept the meter's own reading throughout. Test EV set back to 0 kW afterwards.
  - Log: no Nimbus error; two forecaster drift notices and the known implausible meter rows, neither from this release.
- Consumer check: no setting, entity id or name changes. The plan's current-period house load leaves out what Battery Participants are charging now, so on an install with a car charging inside the house the house battery is planned against the real spare solar. Installs without a participant see no change.

## [0.109.0] - 2026-11-21

**With a car added, the plan tables show the house battery, with House / EV / All chips; a charger can follow its car's plan; dispatch rides through a Nimbus reload.**

- **House battery by default, with House / EV / All chips** (#2585; household, 21 Nov: "I like that chips change. Perfect. But for all tables." and "House. EV. All"). With a car or second battery as a Battery Participant, the plan's battery power and SoC are every battery together, so the plan table read about 75 % when the house battery was planned at 99 %. The Control Panel plan table and the Forecaster's battery and SoC lines now show the house battery, with chips for **House**, **EV** and **All** (with several participants, each chip carries its own name). The Power Flow card and the Solver tab (Whole Plan, Daily Summary, Energy Plan sums) show the house battery. No new columns; a house with no participant sees no chips and no change.
- **EV charger dispatch blueprint** (#2583, reviewed by Mark Purcell). A charger follows its car's own plan (`sensor.nimbus_solver_battery_N_kw`): starts, sets the current in amps for your supply, and stops. One automation per charger: a charger shared by several cars takes each car's plugged-in sensor and follows the car that is connected. Below the charger's minimum current while charging, it holds the minimum for a few minutes before stopping. Arm switch, fallback and stale-plan checks as the battery blueprint. Blueprints are imported from `main`, so it has been usable since 21 Nov.
- **Dispatch rides through a Nimbus reload** (#2588, fix). Saving any Nimbus setting reloads Nimbus and its plan is unavailable for a few seconds; a minute tick in that gap ran the fallback (a tester's inverter went to its own mode for a minute mid-export). Both blueprints now keep the last command while the plan has only just gone missing, for up to *Ride through a Nimbus reload* (2 minutes). Re-import the blueprint to get it.
- Internal: tests 980 → 987.
- Install shapes (#2394): #2585 touches installs with Battery Participants (the test box's Test EV; a tester's car); the reference household has no participant and sees no change. #2583 and #2588 touch blueprint users (testers); the reference household and Mark Purcell's install drive their batteries and cars with their own automations, so unseen there.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at d4b78d0d** (`release/0.109.0`, installed untagged through Home Assistant's marketplace by commit at 22:38 AEST, 21 Nov, restarted; read through 22:41).
  - 125 of the 129 Nimbus entities carrying a version read 0.109.0; the other four are the daily reports (0.106.1). No Nimbus entity unavailable; plan `optimal`; all 62 Solver numbers present and unchanged from a read just before the restart; no Repairs.
  - The cards devhub serves carry the change: the Control Panel and Forecaster cards read `flex_vehicle_participants` and number the cars. The served Control Panel card's own chip code, run against devhub's live plan and Solver settings (Test EV, a car by its settings): chips **House / EV / All**, House selected; the house row read 24.73 kW against `home_battery_kw` 24.72 while the plan's fleet figure was 12.73 (the Test EV charging). Not opened on screen: the test box's web UI needs the household's sign-in. EV 1 / EV 2 numbering with two cars is covered by `test_the_dispatch_card_shows_the_house_battery_and_offers_chips`.
  - Log: no new warning from this release (its only Python changes are help text and the Solver tab's templates). Present and not from it: the test box's Test EV reads 5 % SoC, below its own 20 % floor, all day, so the plan schedules recovery and the flex telemetry clamps a shadow price; one skipped Solver tick just after the restart; the known implausible meter rows.
  - The two blueprints (#2583, #2588) were road-tested on the test box before they merged (21 Nov 15:16-15:21 and 18:44-18:50; see #2583 and #2588); a blueprint is imported from `main`, not installed with this release.
- Consumer check: no setting, entity id or name is moved or renamed. The plan sensor and every Nimbus entity publish exactly as in 0.108.0; the change is in the cards and the Solver tab's tables, which show the house battery when a participant exists, and in the two blueprints, which users re-import. Installs with no participant see no change.

## [0.108.0] - 2026-11-21

**With a car or second battery as a participant, the house inverter follows the home battery's own plan.**

- **The dispatch blueprint drives the house inverter with the home battery's own share** (#2575, for #2573, reviewed by Mark Purcell). With an EV or second battery added as a Battery Participant, the plan sensor's state is every battery together, and the blueprint sent that to the house inverter: a car charging 7 kW from the grid made the house battery charge 7 kW too. The plan now publishes `home_battery_kw` (the home battery's own planned power now, same sign; equal to the state with no participant) and the blueprint follows it. The hold, solar-charge and spare-solar signals are worked out from the home battery alone. The state itself is unchanged.
- **Each battery's planned power on its own sensor**: `sensor.nimbus_solver_battery_N_kw` (positive = discharge), beside `sensor.nimbus_solver_battery_N_soc_pct`, on sites with participants. A charger automation can follow its car's.
- **Dispatch arm switch help text** matches what the card does when it is blank (#2580).
- Internal: tests 977 → 980.
- Install shapes (#2394): #2575 touches installs with Battery Participants (an EV or a second battery), the dispatch blueprint's users among them; a tester's EV install prompted it; Mark Purcell's install has two cars as participants but drives them with its own automation; single-battery installs see only the new attribute.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 534ecc84** (`release/0.108.0`, installed untagged through Home Assistant's marketplace by commit and restarted at 12:24 AEST, 21 Nov; read through 12:26).
  - 125 of the 129 Nimbus entities carrying a version read 0.108.0; the other four are the daily reports (0.106.1). No Nimbus entity unavailable; plan `optimal`; all 62 Solver numbers present.
  - The test box has a Test EV participant: `home_battery_kw` and the two new sensors are published (`sensor.nimbus_solver_battery_0_kw` -40.0 "home", `sensor.nimbus_solver_battery_1_kw` 0.0 "Test EV"). The car was idle in the read, so home equalled the state; the car-charging case is covered by `test_the_home_battery_is_the_fleet_less_its_participants` and the regenerated `rich_site_native_with_ev` snapshot.
  - Road test asked for by Mark Purcell's review: an automation from the current blueprint (actions writing only to text helpers; the test box has no inverter), armed with the test box's own helpers. Following the plan it took CHG at 40 kW from `home_battery_kw`; the manual mode select gave DIS, HOLD, SC and CHG in turn, back to the plan on Automatic; disarming ran the fallback.
- Consumer check: no setting, entity id or name is moved or renamed. The plan sensor's state is unchanged; it gains the attribute `home_battery_kw`. Sites with Battery Participants gain `sensor.nimbus_solver_battery_N_kw`. A blueprint automation follows the home battery's share where it differed (sites with participants); single-battery sites dispatch exactly as before.

## [0.107.0] - 2026-11-21

**The Control Panel card shows whether dispatch is really armed again, and its manual mode buttons work.**

- **The Control Panel card links your dispatch arm switch and mode select from Nimbus's settings** (#2576). Since the generated Control Panel tab arrived (3 Nov) its card carried no arm switch or mode select, and it cannot be edited, so it read DISARMED / OFF and "Dispatch is off" on an install whose dispatch was armed and running, and its toggle and mode buttons did nothing. Two optional settings on Solver settings step 1, **Dispatch arm switch** and **Dispatch mode select**, link them; the card also takes the grid meter from Nimbus's settings. The card looks and works exactly as it did before 3 Nov once they are picked.
- **The battery dispatch blueprint obeys a manual mode select** (#2577). With the optional **Manual mode select** set (Automatic, Charge, Discharge, Preserve, Self-Consume), anything but Automatic overrides the plan until Automatic is chosen again: Charge and Discharge at the maximum battery power (a charge never above the allowed charge), Preserve your Hold actions, Self-Consume your Self-Consume actions. Never delayed by the minimum dwell; disarming still runs the fallback. See the going-live guide.
- Internal: tests 974 → 977.
- Install shapes (#2394): #2576 touches every install with the generated Control Panel tab; seen on the reference household (Control Panel read DISARMED while armed) and a tester's blueprint install. #2577 touches installs running the dispatch blueprint; seen on a tester's install.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 39e7089e** (`release/0.107.0`, installed untagged through Home Assistant's marketplace by commit and restarted at 10:50 AEST, 21 Nov; read through 10:53).
  - 123 of the 127 Nimbus entities carrying a version read 0.107.0; the other four are the daily reports (0.106.1). No Nimbus entity unavailable; plan `optimal` (10:52, and again after the settings change, 10:53).
  - Solver settings step 1 shows the two new fields; set to the test box's own `input_boolean.nimbus_test_dispatch_armed` and `input_select.nimbus_test_dispatch_mode` through the options flow, both appear on `sensor.nimbus_solver_config`, and every other Solver setting read back unchanged.
  - The served `nimbus-dispatch-card-v4.js` carries the adoption of the two settings. The card on screen was not opened here (the test box's browser session needs a sign-in); the adoption is covered by `test_blank_arm_mode_and_grid_fields_follow_nimbus_settings`, and the household checks it on screen after install.
  - #2577: the test box runs no dispatch automation, so the manual mode was not driven live; covered by `test_a_manual_mode_overrides_the_plan_until_automatic`.
- Consumer check: no setting, entity id or name is moved or renamed. Two optional settings are added, blank by default; the card and the blueprint behave exactly as before until they are set.

## [0.106.1] - 2026-11-20

**A plan kept by the 10-second stall rule is no longer logged as a slow-solve alarm.**

- **The stall rule's stop is logged as what it is** (#2567, for #2566, reported by Mark Purcell). When 0.105.2's rule stops the main plan within 0.02% of the best possible, HiGHS reports the solve as "Interrupted by user". The slow-call diagnostic did not know that status, so each such stop logged a WARNING tied to the old #773 investigation and saved the model to `nimbus_diagnostics`, although the plan was kept and correct (seen on Mark Purcell's install at 09:04, 20 Nov: 15.8 s, gap 0.0). Now such a stop is logged at DEBUG as `Stall accepted`, with no file written. A solve that is slow past half its time limit, or stopped outside the rule's gap, still warns and saves the model as before.
- Internal: tests 973 → 974.
- Install shapes (#2394): #2567 touches any install whose main plan reaches the 10 s stall; seen on Mark Purcell's install; not seen on the reference household or the test box this release.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at cbbd73af** (`release/0.106.1`, installed untagged through Home Assistant's marketplace and restarted at 09:31 AEST, 20 Nov; read through 09:33).
  - 123 of the 127 Nimbus entities carrying a version read 0.106.1; the other four are the daily reports (0.106.0).
  - The same 388 Nimbus entity ids as a read at 09:22 before the install, none unavailable; plan `optimal` on the first solve after the restart (solved 09:33); all 62 Solver numbers present with the same values as before the restart.
  - Help's What's New shows 0.106.1. No Nimbus Repairs. Log: no Nimbus ERROR and no `#773` line.
  - #2567: the stall rule did not fire in the read (no main solve reached 10 s), so the new label was not seen live here; it is covered by `test_2566_a_stall_accepted_main_plan_is_not_a_773_slow_call_alarm` (failed before the fix in CI run 44634559928, passes after).
- Consumer check: no setting, entity id or name is moved or renamed. Only logging changes: a stall-accepted main solve logs at DEBUG with no model file; the plan itself is unchanged.

## [0.106.0] - 2026-11-19

**Solcast is read for all seven days.**

- **A Solcast-only plan has solar after tomorrow again** (#2561, for #2560). Nimbus read only Solcast's today and tomorrow forecasts. Solcast PV Forecast also has Forecast Day 3 to Day 7, with the same half-hourly forecast, and Nimbus never read them, so with Solcast as the only solar source every period from the day after tomorrow had 0 kW solar: a tester's plan showed 100.2 kWh tomorrow, then 0.0 kWh on each of the next three days, midday included. Now all seven days are read, everywhere Solcast is used: the auto-included source, Device setup's solar binding and the solar-running-low check.
- Internal: tests 972 → 973.
- Install shapes (#2394): #2561 touches any install with Solcast PV Forecast; seen in a tester's diagnostics (Solcast as the only solar source); not measured on the reference household or Mark Purcell's install, which also have other solar sources.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 061668fb** (`release/0.106.0`, installed untagged through Home Assistant's marketplace and restarted at 12:15 AEST, 19 Nov; read through 12:17).
  - 123 of the 127 Nimbus entities carrying a version read 0.106.0; the other four are the daily reports (0.105.2).
  - The same 388 Nimbus entity ids as a read at 12:01 before the install, none unavailable; plan `optimal` on the first solve after the restart (solved 12:16); all 62 Solver numbers present with the same values as before the restart.
  - Help's What's New shows 0.106.0. No Nimbus Repairs. Log: no Nimbus ERROR; the Nimbus WARNING lines are the test box's known ones (the flex-telemetry clamp, two implausible imported meter rows dropped).
  - #2561: the test box has no Solcast PV Forecast, so `known_sources.solcast` is empty there and the change does not run; it is covered by `test_2560_solcast_is_read_for_all_seven_days` (failed before the fix in CI run 44426989322, passes after). Checked live on the reference household after its install.
- Consumer check: no setting, entity id or name is moved or renamed. An install with Solcast PV Forecast now reads its Forecast Day 3 to Day 7 as well; nothing else changes.

## [0.105.2] - 2026-11-18

**A plan solve that gets stuck proving its last fraction of a cent stops and keeps its plan.**

- **The main plan stops after 10 s once it is within 0.02% of the best possible** (#2553, for #2552, reviewed by Mark Purcell). On Mark Purcell's install a plan solve took 30 s, and the overlap guard then skipped ticks and the shadow plans ran out of time. The test box's own saved slow solve showed why: the plan was found in about a second, then the solver spent the rest of its 60 s proving the last 0.0123% (about 6 cents of $509) without improving it, on HiGHS 1.15.1 and 1.16.0 alike. Now a main plan that has run 10 s and is within 0.02% stops there with the plan it has: on that saved solve, 10.0–10.8 s instead of 60 s, the identical plan. A solve that finishes in under 10 s is unchanged, and no other solve has the rule.
- Internal: tests 969 → 972.
- Install shapes (#2394): #2553 touches any install whose main plan is a MIP; the stall is seen in the test box's saved model and in Mark Purcell's install's log; unseen on the reference household.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 6611281b** (`release/0.105.2`, installed untagged through Home Assistant's marketplace and restarted at 00:45 AEST, 18 Nov; read through 00:47).
  - 123 of the 127 Nimbus entities carrying a version read 0.105.2; the other four are the daily reports (0.105.1).
  - The same 388 Nimbus entity ids as a read at 00:44 before the install, none unavailable; plan `optimal` on the first solve after the restart (solved 00:46); all 62 Solver numbers present with the same values as before the restart.
  - Help's What's New shows 0.105.2. No Nimbus Repairs. Log: no Nimbus ERROR; the Nimbus WARNING lines are the test box's known ones (the flex-telemetry clamp, the test EV below its floor, two implausible imported meter rows dropped).
  - #2553: the stall rule did not trigger in the read (no main solve ran 10 s); its effect was measured before the release on the test box's saved slow model (stopped at 10.0–10.8 s, identical objective, pinned refresh Optimal in 0.04 s).
- Consumer check: no setting, entity id or name is moved or renamed. A main plan that stalls 10 s within 0.02% of the best possible keeps the plan it has; any other solve is unchanged.

## [0.105.1] - 2026-11-15

**The plan keeps its tie-breaks when the solver gets stuck on a hairline.**

- **A stuck tie-break solve is retried once instead of dropped** (#2546, for #2545, reviewed by Mark Purcell). After phase 2 of the plan's solve used its time budget, the tie-break LP on phase 1's own switch choices could end `Unknown`: the row holding the plan's cost at its optimum left only about $2e-7 of room, too thin for the solver. Nimbus then fell back to the plain solve without tie-breaks and skipped the full solve for 5 minutes, about once every 7–11 minutes on the test box. Now that LP is retried once with the row opened by $1e-5 (a thousandth of a cent) before anything is reported. A solve that works today is unchanged.
- Internal: tests 968 → 969.
- Install shapes (#2394): #2546 touches any install whose plan uses the phased solve; seen live on the test box (12 fallbacks in 85 minutes on 0.105.0, then 0 fallbacks and 10 recovered retries in 30 minutes with the change); unseen on the reference household and Mark Purcell's install, where the log has not been read.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 9bc91568** (`release/0.105.1`, installed untagged through Home Assistant's marketplace and restarted at 06:15 AEST, 15 Nov; read through 06:23).
  - 123 of the 127 Nimbus entities carrying a version read 0.105.1; the other four are the daily reports (0.104.0).
  - The same 388 Nimbus entity ids as a read at 06:14 before the install, none unavailable, no name changed; plan `optimal`; all 62 Solver numbers present with the same values as before the restart.
  - #2546: three phased solves in the read hit the pinned LP's `Unknown` and each reached `Optimal` on the one retry (15â€“53 iterations); no single-objective fallback and no Nimbus ERROR. The same change ran on devhub 04:03â€“06:14 as a branch: 10 retries in its first 30 minutes, all recovered, no fallback.
  - Help's What's New shows 0.105.1. No Nimbus Repairs. Log: the Nimbus WARNING lines are the test box's known ones (slow-phase breakdowns, the flex-telemetry clamp, the test EV below its floor and short of its departure target, two implausible imported meter rows dropped, forecaster residual-drift notes after a restart).
- Consumer check: no setting, entity id or name is moved or renamed. A plan that hit the fallback keeps its tie-breaks instead; its primary cost may differ from the strict optimum by at most $1e-5.

## [0.105.0] - 2026-11-15

**The P2P column shows whenever P2P is matched, a day-ahead spike counts for more only as it gets closer, and Device setup gets the grid and each battery right.**

- **Prices past your retailer's own forecast are trusted by how close they are** (#2535, for #2534, reviewed by Mark Purcell). Past the retailer's horizon, the plan used the regional forecast at full height, so a day-ahead spike (98.6c on 13 Nov, gone an hour later) priced the plan, the Prices ahead chart and the next day's summary as if certain. Each such price now moves towards the usual price for that time of day by how far a forecast that far ahead can be trusted: at or above the spike threshold, by how often spikes at that range have settled as spikes, from a cautious start (half at 6 hours, under a fifth a day out); below it, only once that source's error has been measured. The retailer's own prices and the current interval are never changed.
- **Device setup checks the grid's import and export the right way round** (#2538). Review what Nimbus finds copied the Energy Dashboard's grid pairing as it was; when the counter proposed as export clearly rose more between 01:00 and 05:00 (when a house imports) over several nights, the two are now swapped in the proposal, with a note saying why.
- **Each new battery gets its own capacity box** (#2537). Review what Nimbus finds had one box for every new battery, so two batteries got the same number each. Each battery's line also names its sensor, so two called "Battery" can be told apart.
- **The Whole Plan tables show the matched P2P rate and share whenever P2P is matched** (#2540). The P2P column showed a rate only when it beat the spot price, so evenings when spot paid more showed 0 even with P2P volume committed. It now shows the matched rate in every period with matched volume, with the matched share beside it (for example "20.1 · 31%"), on the Solver tab and the dispatch card.
- Internal: the price error history is now read by the plan (`read_by_dispatch`). Tests 964 → 968.
- Install shapes (#2394): #2535 touches any install whose plan runs past its price source's horizon (seen live on the reference household, 13–14 Nov); #2540 touches any LocalVolts install with matched P2P (seen live on the reference household, 14 Nov; unseen on Mark Purcell's install); #2537 and #2538 touch Device setup's review on any install with an Energy Dashboard (both found on the reference household's walkthrough, 14 Nov; unseen on the test box and Mark Purcell's install).
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at 418d21f8** (`release/0.105.0`, installed untagged through Home Assistant's marketplace and restarted at 00:25 AEST, 15 Nov; read through 00:34).
  - 123 of the 127 Nimbus entities carrying a version read 0.105.0; the other four are the daily reports (0.104.0).
  - The same 388 Nimbus entity ids as a read at 00:24 before the install, none unavailable, no name changed; plan `optimal` on the first solve after the restart; all 62 Solver numbers present with the same values as before the restart.
  - #2540: all 206 plan rows carry `p2p_rate`, and the 58 inside the P2P feed's coverage carry `p2p_share`. The Solver tab's Whole Plan cell, rendered against the live plan, reads "31.6 · 49%" at 17:00 on 15 Nov and "47.8" (rate only) on days past the feed. The release's standard Solver tab carries the new cell, so the Help tab's Nimbus Tabs card offers it as "Solver (new)" beside an existing Solver tab; it was not added on devhub. The served dispatch card carries the share.
  - Help's What's New shows 0.105.0. No Nimbus Repairs. Log: one Nimbus ERROR, the #773 phased-solve fallback on the first phased solve after the restart (plain solve used, plan `optimal`); the same fallback is on devhub's record from 13 Nov (0.104.0) and 14 Nov (before #2535), and the next phased solve after its 300 s back-off did not fail. The other Nimbus WARNING lines are the test box's known ones (the test EV below its floor, two implausible imported meter rows dropped).
  - Not seen live: #2535's trust weights on devhub's plan (not inspected in this read), and #2537/#2538 (no new battery or reversed grid pairing on devhub). #2535 was checked against a full evening of settled prices on #2535 itself; #2537 and #2538 are covered by the tests in their PRs.
- Consumer check: no setting, entity id or name is moved or renamed. Plan rows gain `p2p_rate` and `p2p_share`. Prices past the retailer's forecast can be lower or higher than before, by their trust weight. An existing install gets the new Whole Plan P2P column through Help → Nimbus Tabs card, which adds "Solver (new)" beside its Solver tab. Device setup's review asks one capacity per new battery and can propose a swapped grid pairing.

## [0.104.0] - 2026-11-13

**Device setup finds a Sigenergy system, and Nimbus runs on HiGHS 1.16.**

- **A Sigenergy system fills its own devices in Device setup** (#2523, #2526, for #2514, reviewed by Mark Purcell). With the `sigen` integration installed, **Configure → Device setup → Review what Nimbus finds** proposes the battery's power and charge level, the solar power, the plant's Total Load as the Whole house, and the grid's import and export power, found by the integration's own keys, so a renamed entity is still found. The battery's power reads positive while charging on that key, and the proposal records it. The plant has no single net grid sensor, so the net is worked out as import minus export and no template helper is needed; an Energy Dashboard net grid power, where you have one, is kept instead. A sensor the Energy Dashboard already names differently becomes a question, never overridden. Two Sigenergy plants propose nothing rather than guess. Nothing changes until you review and apply the proposal.
- **HiGHS 1.16 is allowed** (#2522, evaluated in #2520 with Mark Purcell). The solver library may now be 1.15.1 up to, not including, 1.17. On 1.16 plans cost the same; only ties between equally good plans can break differently.
- Internal: the support matrix lists equipment profiles, and its test checks them (#2514). Tests 963 → 964.
- Install shapes (#2394): #2523 and #2526 touch only a Sigenergy install; they were built from keys read live on Mark Purcell's install and are unseen on any install until he or Justin reviews a proposal. #2522 touches every install; devhub ran HiGHS 1.16 against 1.15.1 in #2520.
- Devhub validation: **confirmed live on devhub (HA 2026.11.1) at d15ab1fa** (`release/0.104.0`, installed untagged through Home Assistant's marketplace and restarted at 15:17 AEST, 13 Nov; read through 15:20).
  - 123 of the 127 Nimbus entities carrying a version read 0.104.0; the other four are the daily reports (0.103.0).
  - The same 388 Nimbus entity ids as a read at 15:16 before the install, none unavailable, no name changed; plan `optimal` on the first solve after the restart (15:19); all 62 Solver numbers present with the same values as at 15:16.
  - #2522: Home Assistant installed HiGHS 1.16.0 on the restart, and that first solve ran on it.
  - Help's What's New shows 0.104.0. No Repairs at all. Log: no Nimbus ERROR; the Nimbus WARNING lines are the test box's known ones (two P5MIN/AEMO price diagnostics, an implausible meter row), none from this release.
  - Not seen live: the Sigenergy profile (#2523, #2526), since devhub has no Sigenergy system. It is covered by the tests in its PRs, built from keys read live on Mark Purcell's install.
- Consumer check: no setting, entity id or name is moved or renamed. A Sigenergy install sees a new proposal in Device setup, applied only when reviewed. Any install may move to HiGHS 1.16 on its next restart.

## [0.103.0] - 2026-11-11

**Fewer false Repairs, the Regret card on your own midnight, and a temperature forecast that survives a reload.**

- **An entity that reads `unknown` on purpose is not a Repair** (#2502). 0.102.0's Repair for a chosen entity that has gone quiet also named one reading `unknown` by design while its integration still reported it: a retailer's spot rate on the unmatched share is empty while import is fully matched, for hours, every evening. An `unknown` reported within the last hour now counts as an answer. `unavailable`, a missing entity and an `unknown` that has stopped being reported still raise it.
- **The Regret card scores each day from Home Assistant's own midnight** (#2506). It asked for `<day>T00:00:00+10:00`, Brisbane's offset, so every install in another zone, or on daylight saving, was scored on Brisbane's midnight. It now sends local midnight, which Nimbus reads in Home Assistant's time zone. Brisbane installs see no change.
- **A temperature forecast that worked survives a reload** (#2443, for #2442, reviewed by Mark Purcell). The last good forecast is kept per weather entity across a settings save or reload, and a first empty fetch is asked again before it warns, so one reload no longer logs four "yielded 0 forecast entries" warnings at once.
- Internal: every module, all 137 files, is in the blocking strict type check, and the quality scale's `strict-typing` is done, the last rule left (#2477–#2503 under #2392, reviewed by Mark Purcell). A test runs the device import over three install shapes, the test box, the reference household and Mark Purcell's install (#2504, #2394). Tests 961 → 963.
- Install shapes (#2394): #2502 touches every shape (any chosen entity); its false Repair was seen live on the reference household, and the change is unseen elsewhere until installed. #2506 touches every shape with a Regret card; the reference household is in Brisbane, so a zone difference is unseen live on any of the three. #2443 touches any install with a temperature forecast; its warnings were seen live on Mark Purcell's install, and the fix is unseen there until he installs it.
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at 0974108c** (`release/0.103.0`, installed untagged through Home Assistant's marketplace and restarted at 06:34 AEST, 11 Nov; read through 06:36).
  - 123 of the 127 Nimbus entities carrying a version read 0.103.0; the other four are the daily reports (0.102.0).
  - The same 388 Nimbus entity ids as a read at 06:22 before the install, none unavailable, no name changed; plan `optimal` on the first solve after the restart (06:35); all 62 Solver numbers present with the same values as at 06:22.
  - #2506: the served `nimbus-regret-card.js` carries no `+10:00`; `compute_quality_report` called as the card now calls it (`2026-11-10T00:00:00` to `2026-11-11T00:00:00`, no offset) answered in 5 s with the window 14:00 UTC to 14:00 UTC, local midnight to midnight.
  - Help's What's New shows 0.103.0. No Nimbus Repairs. Log: no Nimbus ERROR; the four Nimbus WARNING lines are the test box's known ones (the flex-telemetry clamp, the test EV's unreachable departure target and its SoC below floor, an implausible meter row), none from this release.
  - Not seen live: #2502's skipped Repair (no chosen entity on devhub reads `unknown` for an hour) and #2443's reload path (no temperature forecast went empty). Both are covered by the tests in their PRs; #2502's case was seen on the reference household on 10 Nov.
- Consumer check: no setting, entity id or name is moved or renamed. A chosen entity reading `unknown` while still reported no longer raises the Repair. Regret days outside Brisbane's zone, or on daylight saving, move to the install's own midnight.

## [0.102.0] - 2026-11-10

**A Repair names an entity you chose that has gone quiet, and entity names and icons come from translations.**

- **A Repair for a chosen entity that stays unavailable** (#2437, for #2436, reviewed by Mark Purcell). When an entity picked in setup reads `unavailable` or `unknown`, or is missing, for an hour, **Settings → Repairs** names it and every setting that uses it, and clears itself once it reports again. The hour counts from Home Assistant's start, so a restart never raises it. An availability entity is left out, because `unavailable` can be its real answer.
- **Entity names come from translations** (#2411, quality scale `entity-translations`). All 241 names move into `strings.json`, word for word; names and entity ids are unchanged.
- **Icons come from translations** (#2412, quality scale `icon-translations`). Each action has an icon; the three entities that set one in code show the same icon as before.
- Internal: every part of Nimbus with code is now at least 95% covered by tests, 97.9% overall (#2413–#2479 under #2393; the count goes from 956 to 961, mostly as cases added to existing tests), and the quality scale's `test-coverage` is done (#2476).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at 68ebe8a5** (`release/0.102.0`, installed untagged through Home Assistant's marketplace and restarted at 07:43 AEST, 10 Nov; read through 07:47).
  - 123 of the 127 Nimbus entities carrying a version read 0.102.0; the other four are the daily reports.
  - None of the 388 Nimbus entities unavailable; plan `optimal` on the first solve after the restart (07:45); all 62 Solver numbers present with the same values as a read taken at 07:31 before the install.
  - Names and ids unchanged by #2411: the same 388 Nimbus entity ids as before, and none of their names differs from the 07:31 read.
  - Icons by #2412: Home Assistant serves `mdi:list-status`, `mdi:cash-sync` and `mdi:file-tree` for the three entities from `icons.json`, and an icon for each Nimbus action.
  - Help's What's New shows 0.102.0. No Repairs at all. Log: no Nimbus ERROR; the Nimbus WARNING lines are the test box's known ones (forecast residual drift, the flex-telemetry clamp, the test EV's unreachable departure target, an implausible meter row, the P5MIN diagnostic, an empty temperature forecast), none from this release.
  - Not seen live: the new Repair (#2437) raising, since no chosen entity on devhub has been unavailable for an hour. It is covered by the tests in its PR.
- Consumer check: no setting, entity id or name is moved or renamed; three icons now come from `icons.json` and look the same. A new Repair kind, `configured_entity_unavailable`, can appear in Settings → Repairs.

## [0.101.0] - 2026-11-08

**Setup refuses an entity that does not exist, errors read in plain words, and new installs start with fewer entities switched on.**

- **The setup wizard refuses an entity that does not exist** (#2404, reviewed by Mark Purcell). A mistyped entity id is refused on the form with "entity not found", and nothing is created. An entity that exists but is not reporting yet (unavailable or unknown) is still accepted, with a log warning, and revoking control of a device always goes through.
- **Diagnostic entities start disabled on new installs** (#2403, reviewed by Mark Purcell). The 86 diagnostic entities start switched off, except the 29 that Nimbus's own tabs and cards show. Existing installs keep every entity as it is; Home Assistant applies this only when an entity is first created.
- **Every error a household can see is translated** (#2401): the messages from actions and setup read in plain words instead of internal codes.
- **The Set controllable load action** is described like the other actions (#2400).
- Docs: what Nimbus provides, what people use it for, how often it updates, and its known limitations (#2396–#2399).
- Internal: a read-only replay that compares staleness weightings for the price blend (#2405, for #1786, reviewed by Mark Purcell); the test cap counts a parametrised test once (#2406).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at e19f0c28** (`release/0.101.0`, installed untagged through Home Assistant's marketplace and restarted at 18:51 AEST, 8 Nov; read through 18:54).
  - 123 of the 127 Nimbus entities carrying a version read 0.101.0; the other four are the daily reports.
  - None of the 388 Nimbus entities unavailable; plan `optimal` (solved 18:53); all 62 Solver numbers kept their values over the restart.
  - Help's What's New shows 0.101.0. No Repairs at all. Log: no Nimbus ERROR.
  - Existing install unchanged by #2403: the same 388 Nimbus entities are present and none was disabled, as Home Assistant applies "disabled by default" only to entities created for the first time.
  - Not seen live: the wizard refusing a mistyped entity (#2404). It is covered by the real Home Assistant test on CI (three cases), not exercised on devhub.
- Consumer check: no setting, entity or card is moved or renamed. New installs get the 57 diagnostic entities Nimbus's own tabs do not show switched off; existing installs keep every entity as it is. Error messages change wording only.

## [0.100.1] - 2026-11-08

**Internal only: the Solver's code is reorganised and more of it is type-checked. Plans are unchanged.**

- **The Solver's main program is split up** (#2289 item 6, reviewed by Mark Purcell). `solver_writer.py` goes from 8,786 lines at 0.100.0 to 4,231, the rest now in modules by job (inputs, prices, P2P, reports, publishing), and its main program is nine named steps in order: settings, inputs, price sources, price blend, limits, price arrays, battery, solve and publish (#2349, #2351–#2353, #2358, #2359, #2361, #2362, #2364, #2365, #2368, #2371, #2374–#2381). Every move is word for word; the regression scenarios show the same plans.
- **Strict type checking** now covers every part of Nimbus that does not use Home Assistant itself, 60 modules in all (#2289 item 9: #2370, #2384–#2387, reviewed by Mark Purcell).
- **Changelog**: releases before 0.95.0 move word for word into `docs/changelog/` (#2383).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at 1260be25** (`release/0.100.1`, installed untagged through Home Assistant's marketplace and restarted at 11:02 AEST, 8 Nov; read through 11:06).
  - 123 of the 127 Nimbus entities carrying a version read 0.100.1; the other four are the daily reports.
  - None of the 388 Nimbus entities unavailable. Plan `optimal` on the first solve after the restart (11:03) and on the next two (11:04, 11:05), all run by the nine-phase `main()`.
  - All 62 Solver numbers present, with the same values as a read taken at 09:38 before the install.
  - Help's What's New shows 0.100.1. No Repairs at all. Log: no Nimbus ERROR; the Nimbus WARNING lines are the test box's known ones (solver phase timing, flex-telemetry clamp, an implausible meter row, an empty temperature forecast), none from this release.
  - Plans unchanged: checked by the 22 regression scenarios on CI for every part, not by comparing live plans, which move with prices from one solve to the next.
- Consumer check: nothing a household sees changes. No setting, entity, attribute or card is added, moved or renamed; the one visible difference is the What's New line.

## [0.100.0] - 2026-11-07

**A second whole-house meter can say so, and the Solver runs only inside Home Assistant.**

- **Power signal role "Whole house"** (#2350, #2299, reviewed by Mark Purcell). Some inverters report the whole house twice, such as a Sigenergy "Total Load" beside "Consumed Power". Give the second one the role **Whole house** (Reconfigure → Role) and the Power Flow card no longer draws it again as a circuit; the Forecast card charts it with the loads. Display only: forecasts and plans are unchanged.
- **The standalone Solver script is retired** (#2333). `solver_writer.py` no longer runs from cron or the Supervisor; Nimbus's own integration has run the Solver for every install for some time. If you still run the old standalone script, see the README.
- Internal (all reviewed by Mark Purcell): the Solver reads and writes only through Home Assistant, and the REST transport and its token handling are gone (#2337, #2341); the regression tests run every scenario the way installs do; the first two steps of splitting the Solver's largest file (#2346, #2347).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at 83616636** (`release/0.100.0`, installed untagged through Home Assistant's marketplace and restarted at 15:19 AEST, 7 Nov; read through 15:23).
  - 123 of the 127 Nimbus entities carrying a version read 0.100.0; the other four are the daily reports.
  - None of the 388 Nimbus entities unavailable; plan `optimal` (solved 15:20); all 62 Solver numbers kept their values over the restart.
  - Help's What's New shows 0.100.0. No Nimbus Repairs. Log: no Nimbus ERROR.
  - The power signal form offers **Whole house** (`whole_house`): a new-signal form was opened, its role options read, and cancelled, so nothing was created. The served Forecast card carries the Whole house routing.
  - Not seen live: the duplicate bubble disappearing, because devhub has no second whole-house meter. It's covered by the card's source test. Cottonwood (Mark) will see it after setting the role.
  - The native-only Solver ran its first solve and those since without error on the same restart.
- Consumer check: no setting or entity is moved or renamed. A new optional role value, `whole_house`, is added. The standalone `solver_writer.py` entry is retired; Home Assistant installs never used it.

## [0.99.0] - 2026-11-07

**Topology: a circuit's own devices are easier to read; Power Flow says when it is waiting for a plan.**

- **Topology** (#2338, #2343, #2344): a circuit with several devices under it now has one line down to them, with one arrow, and each device has its own arrow into its tile, indented further (64 px) and, while drawing power, in a deeper shade of purple than its circuit. The arrows no longer pile on top of each other.
- **Power Flow says "Waiting for the plan"** (#2340) for the minute after Nimbus reloads, such as after saving a circuit's name, instead of keeping the last plan's "On plan" and "Solar xx% of forecast" up with no Buy/Sell price.
- **Power Flow: no line through Grid** (#2342). With two or more inverters, Grid now sits a little below their row, so power going from one inverter to the other no longer runs through the Grid bubble on top of Grid's own lines. The Buy/Sell price stays above the row.
- Internal: long incident notes moved out of five more modules' code comments into history files (#2331, #2332, #2334–#2336).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at 7d67af49** (`release/0.99.0`, installed untagged through Home Assistant's marketplace; the checks below were read at 12:43 on `eba97443`, which differs only by the sub-device colour, and devhub was restarted onto `7d67af49` at 12:50).
  - 123 of the 127 Nimbus entities carrying a version read 0.99.0; the other four are the daily reports.
  - Re-read on `7d67af49` at 12:58: the same 123 at 0.99.0, none of the 388 unavailable, plan `optimal` (solved 12:58), all 62 Solver numbers present.
  - None of the 388 Nimbus entities unavailable; plan `optimal` (solved 12:43); all 62 Solver numbers kept their values over the restart.
  - Help's What's New shows 0.99.0. No Nimbus Repairs. Log: no ERROR.
  - The cards are served with every change: the Power Flow card carries "Waiting for the plan" and Grid's lower row; the Topology card carries the 64 px indent and the deeper purple (`#6a2486`, served at 12:51).
  - The plan sensor had no forecast for 53 s after the restart, and the plan returned at 12:28:51. That is the window "Waiting for the plan" covers, the same ~50 s measured on a reload at 11:27.
  - On screen, checked by the household on devhub: Power Flow with Grid below the inverter row and no line through it; Topology with sub-devices indented further and, after a second, deeper shade (#2344), in a purple they said reads distinctly ("thats better"). "Waiting for the plan" itself was not watched on screen; the 53 s window was measured on the plan sensor.
- Consumer check: no setting or entity is moved or renamed; the changes are to the Power Flow and Topology cards' drawing only.

## [0.98.0] - 2026-11-07

**"Part of another circuit" is now recorded in the device contract.**

- **Device setup** (#2323, #2293, reviewed by Mark Purcell). A Load or plain Power Signal set as "part of" a circuit is recorded in the device contract as that circuit's sub-device, and it's counted once, inside its circuit. A plain ("Other") power signal on its own sensor is now a circuit in the contract. One on a sensor Nimbus already reads, such as the battery or grid meter, stays as it was. With device setup in `active`, setting "part of" shows **Settings → Repairs → Keep my change** once, which records it. Display only: forecasts and plans are unchanged.
- Internal: the regression tests now also run every scenario in the mode real installs use (#2324–#2326), and long incident notes moved out of two modules' code comments into a history file (#2327, #2328).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at a3823f28** (`release/0.98.0`, installed untagged through Home Assistant's marketplace and restarted at 09:19 AEST, 7 Nov; read through 09:22).
  - 123 of the 127 Nimbus entities carrying a version read 0.98.0; the other four are the daily reports.
  - None of the 388 Nimbus entities unavailable; plan `optimal` (solved 09:21); all 62 Solver numbers kept their values over the restart.
  - Help's What's New shows 0.98.0.
  - The device contract (`active`) stayed at revision 4, holding the test pairing's `part_of` that "Keep my change" recorded on the PR build (#2323). The preview is clean, and there are no Nimbus Repairs.
  - The Repair-and-keep path itself was exercised on the PR build: one `device_contract_drift`, kept, revision 3 → 4.
  - Not seen live: a plain signal on its own sensor becoming a circuit, because the test box's plain signals are all on hub sensors. It's covered by the import test.
  - Log: no ERROR.
- Consumer check: no setting or entity is moved or renamed. A Load's or plain Power Signal's `part_of` is now an owned key in device setup, so in `active` a change to it shows as drift until kept. Forecasts and plans are unchanged.

## [0.97.0] - 2026-11-07

**A circuit's own devices, shown under it; Regret cards that recover after a restart.**

- **Part of another circuit** (#2310, #2293). A Load or a plain Power Signal can say it is part of another circuit, such as a pool pump wired on Circuit 1 or a fridge on the kitchen circuit (Add or Reconfigure → *Part of another circuit*).
  - **Power Flow** lists it under the circuit's bubble with its power, and the rest as "other", instead of as a bubble of its own.
  - **Topology** shows its tile indented under the circuit's.
  - One level only: a circuit with devices under it can't itself be part of another. Removing the circuit unlinks them.
  - When the Energy Dashboard's "Upstream device" says where a meter sits, the question names it. That's a hint only; nothing is chosen for you.
  - Display only: forecasts and plans are unchanged.
- **Regret cards recover after a restart** (#2320). A Home Assistant restart while the cards were loading left them on "Couldn't score yesterday: … not found" until the page was reloaded. An error that clears once Nimbus is back up is now tried again after 15 s, 30 s and 60 s. The 2- and 3-days-ago cards name their own date in an error.
- **Solver settings saved through the API keep their advanced fields** (#2311). A save that left a whole section out cleared it; it now keeps what is stored. Saves made in the UI were never affected.
- **A smaller database** (#2317). The plan sensor no longer records two attributes it recomputes every solve, about half of each recorded row. What you see is unchanged.
- **Topology's "nothing set up yet" banner** is readable on a light theme (#2318).
- Internal: strict type checks now cover 39 more modules (#2313–#2316), and a design note covers splitting the Solver's largest file (#2312).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at dc486a3e** (`release/0.97.0`, installed untagged through Home Assistant's marketplace and restarted at 06:22 AEST, 7 Nov; read through 06:25).
  - 123 of the 127 Nimbus entities carrying a version read 0.97.0; the other four are the daily reports.
  - None of the 388 Nimbus entities unavailable; plan `optimal`, with `solved_at` 06:23; all 62 Solver numbers kept their values over the restart.
  - Cards are served at `?v=0.97.0-<digest>`.
  - The test pairing (a lighting load set as part of the COMMS circuit) carried `part_of_source_sensor`. Power Flow listed it under the COMMS bubble with "other", on screen. Topology and the Reconfigure form were checked on screen on the PR build (#2310).
  - The Regret cards recovering after a restart was checked live on the PR build (#2320): all three scored about 90 s after a restart, with no reload.
  - Help's What's New shows 0.97.0.
  - Not seen live: the Energy Dashboard hint (the test box sets no Upstream device), the wizard save fix (an API-only path, covered by its CI test) and the Topology banner on a light theme (the test box's Topology has data, so no banner).
  - Log: no ERROR.
- Consumer check: no setting or entity is moved or renamed. Loads and Power Signals gain an optional `part_of` field, and forecast sensors gain a `part_of_source_sensor` attribute. The plan sensor stops recording `solar_quantile_calibration` and `cost_breakdown_by_day`, which are still live on the state. Plans are unchanged.

## [0.96.0] - 2026-11-06

**Fewer needless re-sends and notices, and the plan's status says when it last solved.**

- **A device already set as commanded isn't re-sent** (#2298, #2297). Nimbus judges whether a controllable load follows its plan from the load's power sensor. A water heater set to the commanded mode, or a switch already on, that wasn't drawing power (its thermostat satisfied, say) was re-sent up to 20 times a day, and then reported as if something else were writing to it. Nimbus now checks the device's own setting first. If it already matches, nothing is re-sent, and the log says once a day that the device is set as commanded but isn't drawing power. An unreadable setting, or a failed last command, re-sends as before.
- **The LocalVolts notice is asked once** (#2307). With LocalVolts v2 installed, Nimbus said at every start that LocalVolts price fields were empty. It now asks once, again only if the set of empty fields changes, and not at all when your import or export price comes from another retailer.
- **`solved_at` on Solver LP Status** (#2305, #2295). Home Assistant moves no timestamp when a state doesn't change, so a plan that stayed `optimal` looked frozen. `sensor.nimbus_solver_lp_status` now carries the time of the latest solve, live only (not recorded).
- **Power Flow: no house total drawn twice** (#2306, #2299). The whole-house cross-check sensor and every further household load forecast's source are no longer drawn as circuits, as the load forecast's own source already wasn't.
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at bfbf6fc1** (`release/0.96.0`, installed untagged through Home Assistant's marketplace and restarted at 19:11 AEST, 6 Nov; read through 19:14). 123 of the 127 Nimbus entities carrying a version read 0.96.0; the other four are the daily reports. None of the 388 Nimbus entities unavailable; plan `optimal`; all 62 Solver numbers kept their values over the restart. `sensor.nimbus_solver_lp_status` carried `solved_at` 19:12:00, then 19:13:00 on the next solve, while its state stayed `optimal` and `last_changed` stayed at the restart. Not seen live: the re-send change, because the test box's controllable loads had no device set as commanded and not drawing power during the read; the LocalVolts notice, because the test box's LocalVolts readings come from copies, not the LocalVolts v2 integration; the Power Flow change, because the test box's cross-check sensor is the load forecast's own source. Each is covered by its CI test. Log: no Nimbus ERROR. The Nimbus WARNING lines are the test box's known ones: AEMO forecast disagreement, a flex-telemetry clamp, two skipped ticks and a deterministic-too-slow stochastic fallback in the first minutes after the restart, an implausible meter row and an empty temperature forecast. None comes from this release.
- Consumer check: no setting or entity is added, moved or renamed. `sensor.nimbus_solver_lp_status` gains a `solved_at` attribute, not recorded. A controllable load already set as commanded is no longer re-sent, so it can show fewer re-sends; that is the intended change. The LocalVolts notice is shown once, using a new per-entry store (`nimbus_load.asked_<entry_id>`). Plans are unchanged.

## [0.95.0] - 2026-11-06

**A new Power Flow layout with room for every circuit, and a reminder when your dashboard has no "Check for updates" button.**

The first release under the new numbering (#2289): a release you would notice moves the middle number.

- **Power Flow layout** (#2294). Grid sits on the inverters' row between them, House in the centre below, and your circuits fan out underneath House, widening up to a half circle as you add them (up to twelve), with room left for the devices inside a circuit to come. An EV is a darker green and sits beside House; up to four EVs fit clear of the circuits.
- **"Check for updates" reminder** (#2300). Tabs pasted before 0.94.507 have no Nimbus Tabs card, so no *Check for updates* button, and Nimbus never edits your dashboard to add it. Settings → Repairs now says how to add it in four clicks when a dashboard shows Nimbus cards but none has the Tabs card. It only reads your dashboards, and clears itself once the card is on one.
- **Cards reload when they change** (#2301). A card's web address now changes whenever its file does, so a browser can't keep showing an old card after an update.
- Internal: the arithmetic for a meter inside another meter (a pool pump inside a circuit) is in place for the Power Flow and Topology cards to use (#2296); nothing reads it yet, and plans are unchanged. Shipped code no longer points readers at a private repository (#2292).
- Devhub validation: **confirmed live on devhub (HA 2026.11.0) at 482865e8** (`release/0.95.0`, installed untagged through Home Assistant's marketplace and restarted at 17:32 AEST, 6 Nov; read through 17:36). 123 of the 127 Nimbus entities carrying a version read 0.95.0; the other four are the daily reports. None of the 388 Nimbus entities unavailable; plan `optimal` on the first solve; all 62 Solver numbers kept their values over the restart. Every card is served at `?v=0.95.0-<digest>` and the browser loaded those addresses. The Power Flow tab was opened on screen: Grid on the inverters' row between them, House in the centre below, the test EV beside it, six circuits fanned below House, nothing overlapping. Help's What's New shows 0.95.0. The "Check for updates" Repair is correctly absent, since the test box's dashboard has the Tabs card; its raised case was not seen live, because showing it would mean removing the card from the household's dashboard, and it is covered by the CI test instead. Log: no Nimbus ERROR; the Nimbus WARNING lines are the test box's known ones (solver phase timing, flex-telemetry clamp, an implausible meter row, an empty temperature forecast), none from this release.
- Consumer check: no setting, entity or attribute is added, moved or renamed. A new Repair (`tabs_card_missing`) can appear; it reads dashboards and writes none. Card addresses gain a file digest, which a dashboard does not reference, so nothing needs changing. The Power Flow card's layout changes on the standard tab with no config change. Plans are unchanged.

## Earlier releases

Older entries are kept word for word in `docs/changelog/`, newest first:

- [0.94.450 to 0.94.521](docs/changelog/0.94.450-0.94.521.md) (72 releases)
- [0.94.400 to 0.94.449](docs/changelog/0.94.400-0.94.449.md) (49 releases)
- [0.94.300 to 0.94.399](docs/changelog/0.94.300-0.94.399.md) (99 releases)
- [0.94.0 to 0.94.299](docs/changelog/0.94.0-0.94.299.md) (298 releases)
- [0.64.0 to 0.93.0](docs/changelog/0.64.0-0.93.0.md) (38 releases)

---

## How to write a changelog entry

Sections use these labels (in order): **Added**, **Changed**, **Deprecated**, **Removed**, **Fixed**, **Security**. Omit any that don't apply.

One line per user-visible change, present tense, human phrasing (not the commit subject verbatim). Link the relevant PR (`[#NN]`) or, when there is no PR, the commit hash (`[abcdef1]`). If an issue drove the change, prefer linking the issue over the commit.

New PRs add entries under `## [Unreleased]`. When a release PR lands, that PR renames `## [Unreleased]` to the new `## [X.Y.Z] — YYYY-MM-DD` heading and creates a fresh empty `## [Unreleased]` above it. See `.github/PULL_REQUEST_TEMPLATE.md` for the release-PR checklist.
