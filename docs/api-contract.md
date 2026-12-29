# API contract

What's stable, what isn't, and what a version bump means when it changes.
Written in direct response to nimbus repo issue #217 (Mark Purcell, "14-day
project health assessment"): a downstream automation or regression fixture
(`tests/regression/`) that keys on an entity attribute needs to know which
attributes it can build on without re-checking every release, and which are
still finding their shape.

This project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
for the **stable subset** defined below, starting from this document's own
introduction (v0.94.6). Versions before this one made no such distinction —
don't assume anything about pre-0.94.6 behaviour from this doc.

**A version bump's meaning, going forward:**
- **PATCH** (`0.94.x`): bug fixes, no stable-subset shape change.
- **MINOR** (`0.x.0`): a new stable attribute/entity added, or a new
  currently-unstable field promoted to stable. Existing stable fields
  unchanged.
- **MAJOR**: a stable field's name, type, unit, or sign convention changes,
  or a stable field is removed. Announced in `CHANGELOG.md` with a migration
  note before it ships, not just discovered by diffing a diagnostic.

This is a real constraint on the codebase, not just a promise: it means a
fix to a bug like #216/#220 (a stable field was computing the WRONG value)
is a PATCH — the field's contract didn't change, its output finally matches
that contract. A fix that would change what a stable field *means* (unit,
sign, or shape) is a MAJOR, even if it's "just" a bug fix from the author's
perspective.

## Why v1.0.0 isn't declared yet

Nimbus's Solver now drives real, live dispatch on the reference household
(see the top-level `README.md`'s "Status and roadmap"), but v1.0.0 itself
isn't declared until the reference-household readiness checklist is green,
independent of this document. Issue #211 (sustained over-frequent writes on
the two aggregate push-sensors, root cause still open as of this writing) is
exactly the kind of live, unresolved correctness issue that should block a
"1.0, this is graduated" declaration — a version number is a promise, and
`v1.0.0` promising stability while a known write-frequency bug is open would
be a promise this project can't currently keep. The stable subset below is
usable and SemVer-protected starting now; the *ceremony* of calling it 1.0
waits for #211 (and the rest of the checklist) to close first.

## Stable subset

### `sensor.nimbus_solver_battery_forecast`

Top-level attributes:

| Attribute | Type | Notes |
|---|---|---|
| `status` | string | `"optimal"` on a normal solve. Any other value means the LP didn't reach a clean solution this cycle — don't trust `forecast` values when this isn't `"optimal"`. |
| `generated_at` | ISO 8601 datetime | Wall-clock time this specific solve was produced. A staleness check (`now() - generated_at`) is the correct way to detect a stuck coordinator — see issue #211's own history for why. |
| `total_cost` | float, $ | Solved objective value over the full horizon. |
| `total_cost_with_fixed_costs` | float, $ | `total_cost` plus any configured flat/fixed charges. |
| `equivalent_full_cycles` | float | Battery throughput this horizon, expressed as full-capacity-equivalent cycles. |
| `total_throughput_kwh` | float | Raw kWh moved through the battery (charge + discharge), gross. |
| `total_charge_kwh` / `total_discharge_kwh` | float | Gross one-directional totals — use these, not a net sum of `forecast[].battery_kw`, to reconcile energy balance (see issue #217's LP-03 finding for why the distinction matters). |
| `battery_kw_side` | string | Always `"AC"` today — `battery_kw` is grid-side of the inverter, not DC/battery-side. |
| `battery_kw_sign_convention` | string | Always `"positive_discharge_negative_charge"` today. |
| `efficiency_convention` | string | Always `"round_trip_symmetric_sqrt"` today — `solver_efficiency_percent` is a single round-trip figure, applied as `sqrt(round_trip)` to each direction independently. |
| `charge_efficiency` / `discharge_efficiency` | float, 0-1 | The actual per-direction efficiency values the LP solved with this cycle. |
| `ac_bus_losses_kwh` | float | Implied $ value of round-trip losses over this horizon's `total_charge_kwh`/`total_discharge_kwh`. |
| `binding_constraint_now` | string | Human-readable label for whatever constraint is actively limiting period-0 dispatch. |
| `n_clamped_periods` | int | How many periods this solve had to clamp a variable against a hard bound. |

`forecast[]` (list, one entry per planning period), stable fields per entry:

| Field | Type | Notes |
|---|---|---|
| `time` | ISO 8601 datetime | Period start. |
| `hours` | float | Real period duration — NOT a fixed 0.25 assumption; the horizon is tiered (fine near-term, coarse further out). |
| `battery_kw` | float | See `battery_kw_side`/`battery_kw_sign_convention` above. |
| `battery_kw_after_efficiency` | float | Physical, post-efficiency energy rate at the battery terminals (issue #229) — `battery_kw` is the LP's own pre-efficiency decision variable, so `(soc_pct[0] - soc_pct[-1]) / 100 * capacity_kwh` only reconciles against `Σ(battery_kw_after_efficiency × hours)`, not against `battery_kw` directly. |
| `soc_pct` | float, 0-100 | |
| `grid_import_kw` / `grid_export_kw` | float, ≥0 | |
| `solar_kw` / `load_kw` | float, ≥0 | |
| `import_price` / `export_price` | float, $/kWh | The full landed price the LP actually optimised against (fees, blending, and the settled-current-block override from issue #220 all already applied). |
| `import_price_raw` / `export_price_raw` | float, $/kWh | The configured source sensor's own value BEFORE any secondary-source blend (issue #216/#220) — a genuine "what did the source actually say" probe, not the LP's landed price. Byte-identical to the `_price` field on any single-source install with no `_sensor_2`/`_sensor_3` configured. |
| `import_price_before_fees` | float, $/kWh, **only on some rows** | The buy price before your own fees, on a row where `import_price_raw` (or the consolidated price) is not that: a second price source, a price event, the trust easing, the false-spike guard or the learned correction set it. Fees are always `import_price` minus this where it is present. |
| `p2p_rate` | float or `null`, $/kWh | The matched P2P rate for the period, from the retailer's P2P feed; `null` on an install with no P2P feed (#2540). |
| `p2p_share` | float 0-1 or `null` | The forecast share of the period's export matched as P2P (matched volume over volume); `null` outside the feed's coverage (#2540). |
| `net_cost` | float, $ | This period's contribution to `total_cost`. |

### `sensor.nimbus_solver_config`

`state` is `"configured"` once every required Solver field has a value, and
stays `"unconfigured"` (with `unresolved_required_keys` naming what's
missing) otherwise — this is the correct machine-readable health check, not
a keys-present heuristic on the config entry. Every attribute this entity
exposes is a live mirror of the corresponding `number.nimbus_solver_*`
entity or config-flow field and is stable by construction (it's already
covered by those entities' own stability below).

### `number.nimbus_solver_*` entities

Every entity in this family (battery capacity/SoC bounds/charge-discharge
limits/efficiency, grid import-export limits, network fee blocks, flat fee
rate, economics, risk aversion, P2P blocks) is stable: its `entity_id`,
unit, and meaning don't change without a MAJOR bump. New `number.nimbus_solver_*`
entities may be added in a MINOR release (e.g. a new fee block); existing
ones are never silently repurposed.

### Config-flow keys

Every key documented in `docs/configuration-reference.md` is stable —that
page is generated from the real source specifically so it can't drift, and
this contract extends to it directly rather than duplicating the field list
here.

## Not yet stable

Anything not named above, including but not limited to:

- Per-load forecast sensors' own attribute shape beyond the four fields
  RAW-01/RAW-02 already cover (`import_price_raw`, `export_price_raw`,
  `load_kw`, `solar_kw`) — the rest of a per-load `forecast[]` entry's shape
  is still settling.
- `sensor.nimbus_topology_config` and the nimbus-topology-card's own
  data contract — actively changing as topology rendering matures.
- Diagnostic-only fields (`solar_delivery_ratio`, `p2p_recent_avg_volume_kwh`,
  `price_blend_algorithm`, and similar) — genuinely useful today, not yet
  promoted because they haven't had a full release cycle of real-world use
  to confirm their final shape.
- `detailedForecast` on the two price entities (#1657 gate 1, #1671) — schema
  below. Live only: excluded from Recorder by design.
- `binding_constraints_now` on `sensor.nimbus_solver_battery_forecast` (#2684):
  the current period's binding constraints as a list, largest shadow price
  first, at most 12 rows, each `{constraint, resource, participant,
  shadow_price}` ($/kWh). Beside the existing `energy_shadow_price_now`,
  `reserve_shadow_price_now`, `p2p_volume_cap_shadow_price`,
  `binding_constraint_now` and `binding_constraint_shadow_price`, which are
  unchanged. Live only: excluded from Recorder. The diagnostics download
  carries the full list and `battery_stored_energy_value`, each battery's
  value of stored energy per period (`{battery name: [$/kWh, ...]}`). The
  `constraint` wording may still change; see the setup guide, *What is
  limiting the plan, and what each limit is worth*.

### `detailedForecast` (not yet stable)

Carried by `sensor.nimbus_solver_current_import_price` and
`sensor.nimbus_solver_current_export_price`, beside their compact `forecast`.
It is the resolved price series the LP used, one row per plan period, taken
from the same `sensor.nimbus_solver_battery_forecast` publish as the entity's
state, so the two cannot come from different solves. Pattern: Amber Express
#82.

| Field | Type | Notes |
|---|---|---|
| `start` | ISO 8601 datetime, with offset | Period start: the plan row's own `time`, offset preserved. |
| `end` | ISO 8601 datetime, with offset | `start + hours` as an instant, written in `start`'s offset. Across a DST change that is the same instant as the next row's `start`, but the wall-clock text differs (e.g. `02:00+10:00` then `03:00+11:00`). Compare as instants, not strings. Rows are half-open `[start, end)` and contiguous. |
| `value` | float or `null`, $/kWh | The landed price the LP optimised against (`import_price`/`export_price`). `null` means no price for that period; it is never zero-filled and the row is never dropped. Negative prices are passed through. |
| `value_raw` | float or `null`, $/kWh | The source sensor's own value before blending, as `*_price_raw` above. |
| `source` | string or `null` | Which configured input supplied it (`*_price_source`, e.g. `primary`). |

The horizon is tiered (see `hours` above), so rows are not equal length. `detailed_forecast_meta` is recorded and small: `direction`
(`import`/`export`), `periods`, `period_0_start`, `horizon_end`,
`solve_status`, `resolved_by` (`nimbus_solver_plan`). A publish with no plan
rows leaves the previous series in place, the same as the scalar state.

Tested: `tests/test_1657_detailed_forecast.py`;
`tests/test_1657_detailed_forecast_offsets.py` (spring-forward, the repeated
fall-back hour, and mixed period lengths across the change); and
`tests/hass_integration/test_1657_detailed_forecast_unrecorded.py`, which
reads back through the real Recorder.

A field moving from this list into the stable subset above is a MINOR bump,
announced in `CHANGELOG.md`.

## Experimental switches

Released, off by default, and **not** covered by the 1.0 promise until each
has a measured verdict (Mark Purcell, #1930). Their entities and settings are
stable (they won't be renamed or reset), but what they do when switched on
may still change in a MINOR release.

| Switch | What it does when on | Leaves experimental when |
|---|---|---|
| `switch.nimbus_solver_stochastic_dispatch` (*Drive the battery (experimental)*, Stochastic) | The two-stage stochastic plan drives the battery instead of the main plan, unless it can't be trusted. | `scripts/stochastic_replay.py` shows, over real recorded days, that it earns at least as much as the main plan, and the reference household has run it for two weeks without a fallback it couldn't explain (#1797). |
| `switch.nimbus_solver_price_consolidation_live` (*Blend drives plan (experimental)*, Solver tab) | The plan's future periods are priced from every price source combined, not the provider alone. | The shadow scores show the blend closer to the settled price than the provider at every lead, the spike dry run keeps every real spike (`scripts/price_consolidation_dryrun.py`), and the household has run it for a few days and switched it on themselves (#1786). |

Each switch's dashboard card says *experimental* while it is listed here.
Promotion out of this table is a MINOR bump, announced in `CHANGELOG.md`.

## Deprecation rule

From 1.0.0, nothing a household configured or automates against changes
without notice (#1930):

1. **A stable entity, attribute, service or setting is never renamed or
   removed in a PATCH or MINOR release.** A rename or removal is a MAJOR.
2. **Notice comes first.** The release before the change ships the
   replacement beside the old one, lists the old one under `### Deprecated`
   in `CHANGELOG.md`, and raises a Repair naming exactly what to change
   (the entity ID, the attribute, the automation field).
3. **The old one stays for at least one further release, and at least two
   weeks**, still working, before it is removed.
4. **Settings are migrated, never reset.** A setting that moves is carried
   across by a config entry migration with its value; a household never has
   to re-enter one, and a migration that can't carry a value says so in a
   Repair instead of falling back to a default.
5. **Fixing a wrong value is not a deprecation.** A stable field computing
   the wrong number is fixed in a PATCH, as above.

## How to propose a promotion

Open an issue naming the field, how long it's been stable in practice (a
release count, not a calendar duration — a field re-verified every release
across several is a much stronger case than the same wall-clock time with
no re-checks), and ideally a `tests/regression/` invariant that would catch
a future regression on it. This is exactly the same evidence bar issue #216
and #220 met organically — codifying it here just makes the ask explicit
rather than something a tester has to infer.
