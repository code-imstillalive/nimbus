"""Flattened per-attribute SensorEntity fan-out for
sensor.nimbus_solver_battery_forecast (Family A: top-level scalars).

The parent sensor.nimbus_solver_battery_forecast (see
NimbusSolverBatteryForecastSensor in sensor.py) already publishes a rich
~40-key attribute dict on every solve. That's great as a single blob for
Lovelace's own attribute picker, but it means every downstream
consumer -- a Lovelace card, a downstream automation, an HA template
sensor, another integration reading via WebSocket -- has to reach into
`state_attr('sensor.nimbus_solver_battery_forecast', '<key>')` for
anything but the primary state (battery_kw), which:

- Doesn't participate in HA's history graphs or long-term statistics
  (LTS records the state, not each individual attribute -- so
  total_cost, equivalent_full_cycles, solve_seconds, and everything
  else Nimbus computes get thrown away on every recorder purge cycle
  despite being genuinely worth trending over weeks/months).
- Can't have a device_class or unit set (the parent's contract is that
  the WHOLE sensor is POWER/kW; individual attributes have to be
  reinterpreted at every read site).
- Doesn't get its own entity page, so a user can't just say "graph
  total_cost over the last 30 days" without building a template sensor
  first.

This module solves that with a purely-additive fan-out:

1. FLATTENED_ATTRS below declares each attribute that deserves its own
   entity, with its category (primary/diagnostic), device_class, unit,
   state_class, and display precision.
2. `create_flattened_entities()` returns one SensorEntity per row.
3. `dispatch_to_flattened()` is called from
   NimbusSolverBatteryForecastSensor.update_from_solver() after that
   entity has published its own state -- it iterates the registered
   flattened entities and updates each with the appropriate slice of
   `attributes`. Same solve cycle, same push, same worker thread; the
   fan-out is on the HA event loop (all update_from_solver calls are
   already @callback), so it's fast and lock-free.

Every flattened entity:
- Attaches to the SAME Nimbus hub device as the parent (same DeviceInfo
  identifiers), so they all live under the one "Nimbus" device page.
- Preserves a fixed, well-known entity_id (sensor.nimbus_solver_<key>)
  so a future move to a different fan-out mechanism keeps LTS attached.
- Derives its unique_id from entry.entry_id + the attribute key, so a
  reinstall on the same hub re-attaches to the same entity registry
  row.
- Sets device_class / state_class / unit_of_measurement at
  class-attribute time (same reasoning as issue #61 / #263: unit must
  come from the SensorEntity contract, not from an attrs dict).

Family A (this module): top-level scalar attributes only. The 40
per-row forecast fields (grid_import_kw, flow_pv_to_battery_kw, ...)
are a separate concern -- their state is time-shifted (row matching
"now") and their forecast attribute is a projection of the parent's
own forecast array. Deferred to a follow-up PR so this one stays
reviewable.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval

# HA core exposes PERCENTAGE / UnitOfEnergy / UnitOfTime as constants,
# but the rest of this integration (see sensor.py: only UnitOfPower is
# imported) has been consistent in importing units on demand. Keep this
# module's imports as narrow as sensor.py's own so it stays compatible
# with the test-suite HA stubs (tests/_ha_stubs.py only stubs the four
# names above from homeassistant.const). All other unit strings are
# hardcoded to the real HA core values -- what statistics recorders and
# the frontend actually see on the wire.
_PERCENT = "%"
_KWH = "kWh"
_HOURS = "h"
_SECONDS = "s"

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


# nimbus issue #1253. These were literal "AUD"/"AUD/kWh" with a documented
# justification: a plain SensorEntity wants a fixed unit, and "Australian
# residential Nimbus installs are the only real-world deployment target
# today". Two of those clauses have since moved -- the repo is public and
# HACS-installable, and portability is a stated goal -- so the constant now
# encodes an assumption rather than a fact.
#
# They are SENTINELS, not units: `_FlattenedAttributeSensor.
# native_unit_of_measurement` resolves them against `hass.config.currency` at
# read time. The values are deliberately not valid currency strings, so a
# sentinel that ever escaped resolution would be conspicuous in the UI rather
# than silently plausible.
#
# MEASURED before changing anything (the issue asks for exactly this):
# production carries 38 nimbus entities on these units, ALL 38 with
# state_class -- so every one has long-term statistics and none was free to
# change. But `hass.config.currency` there reads 'AUD', so the resolved value
# equals the old constant and HA sees no unit change at all: no statistics
# repair, no broken series. A non-AUD install does see its 38 units change,
# which is the correct one-time cost of fixing a label that was wrong.
_CURRENCY = "__nimbus_currency__"
_CURRENCY_PER_KWH = "__nimbus_currency_per_kwh__"


@dataclass(frozen=True)
class FlattenedAttrSpec:
    """One row of the declarative table below.

    Every field maps directly to a SensorEntity class attribute (or
    __init__ argument in the case of the source-attribute key). The
    factory `_make_flattened_entity()` below builds one dynamic class
    per row so each entity has correct static class attributes visible
    to HA's own entity registry, device-info discovery, and Recorder.
    """

    # Source attribute key on sensor.nimbus_solver_battery_forecast.
    # This is the field the flattened entity pulls its native_value
    # from every solve.
    source_key: str
    # Human-friendly entity name (appended after "Nimbus" from
    # DeviceInfo when _attr_has_entity_name is True). Matches the
    # existing "Solver Battery Forecast" / "Household Load Total
    # Forecast" / "Solver Dispatch (Dry Run)" naming.
    name: str
    # Entity ID suffix -- final entity_id is f"sensor.nimbus_solver_{suffix}".
    entity_id_suffix: str
    # None = primary user-facing sensor; DIAGNOSTIC = LP internals,
    # solver runtime, config echoes. See the module docstring's
    # category-by-what-they-measure rule.
    entity_category: EntityCategory | None
    device_class: SensorDeviceClass | None
    state_class: SensorStateClass | None
    unit_of_measurement: str | None
    # 3 for kW / kWh / AUD (matches parent), fewer for percentages,
    # None for enums / string states.
    suggested_display_precision: int | None
    # Optional second lookup key on the parent attribute dict, whose
    # value (a dict) becomes this sensor's extra_state_attributes
    # (2026-08-31, direct ask: expand quality_j_* sensors with the
    # 24-hour reconstruction dicts as attributes). None means "no extra
    # attributes, scalar-only" -- the pre-existing default for every
    # FLATTENED_ATTRS row before this addition. The value pulled from
    # the parent MUST be a dict (a per-hour reconstruction dict);
    # anything else is silently dropped rather than crashing the fan-
    # out, matching update_from_parent()'s existing missing-key contract.
    # The whole dict is treated as unrecorded (see _unrecorded_attributes
    # on the base class) -- the 7 keys x 24 hourly means per publish
    # are a live reconstruction view, not a metric to graph from HA
    # history (the parent's own scalars already are, and the LP grid
    # data lives on sensor.nimbus_solver_battery_forecast for forensic
    # audit).
    attrs_source_key: str | None = None
    # nimbus #1657 (Mark Purcell): when set, the per-period price key on the
    # parent's `forecast` rows ("import_price" / "export_price") this entity
    # also publishes in full as `detailedForecast` -- the resolved series the
    # solve used, live, and excluded from Recorder. See
    # _detailed_price_forecast().
    detailed_forecast_of: str | None = None
    # nimbus #2295 (Mark Purcell): publish the parent's `generated_at` as a
    # `solved_at` attribute, so "when did this last solve" reads off the
    # entity. Home Assistant moves no timestamp for an unchanged state, and
    # `last_reported` stopped after the first write following a reload.
    # Excluded from Recorder (_unrecorded_attributes): one row per solve
    # would buy nothing.
    solved_at: bool = False
    # More keys of the same parent publish, given as attributes and recorded:
    # for a chart that needs them beside this figure's own history. Only for
    # values that rarely change.
    also: tuple[str, ...] = ()


#: #2392 entity-disabled-by-default (Mark Purcell, 8 Nov 2026): a
#: DIAGNOSTIC entity starts disabled on a new install, except these,
#: which Nimbus's own tabs and cards display. Existing installs keep
#: what their entity registry already has.
#: tests/v2/entities/test_diagnostic_disabled_by_default.py checks this
#: set against the tab and card sources.
SHOWN_ON_DASHBOARD: frozenset[str] = frozenset(
    {
        "achieved_energy_in_kwh",
        "achieved_energy_out_kwh",
        "binding_constraint_now",
        "cost_band_lower",
        "cost_band_upper",
        "cost_breakdown_charge_fee",
        "cost_breakdown_degradation",
        "cost_breakdown_discharge_fee",
        "cost_breakdown_grid_net",
        "cost_breakdown_terminal_value_credit",
        "discharge_efficiency",
        "epr_reliable",
        "export_price_risk_aversion",
        "export_price_risk_effect_now",
        "import_price_risk_aversion",
        "import_price_risk_effect_now",
        "lp_status",
        "nimbus_only_soc_close_pct",
        "real_soc_close_pct",
        "regret_dollars",
        "risk_aversion",
        "salvage_value",
        "soc_discrepancy_max_pct",
        "soc_discrepancy_mean_pct",
        "soc_discrepancy_reliable",
        "solar_risk_effect_now_kw",
        "solve_seconds",
        "theoretical_maximum_yield",
        "value_captured",
    }
)


def enabled_by_default(spec: FlattenedAttrSpec) -> bool:
    """False for a DIAGNOSTIC entity no tab or card displays."""
    return (
        spec.entity_category != EntityCategory.DIAGNOSTIC
        or spec.entity_id_suffix in SHOWN_ON_DASHBOARD
    )


# ---------------------------------------------------------------------------
# Family A: top-level scalar attributes
# ---------------------------------------------------------------------------
#
# Ordered by concept-group for readability, not by importance:
#   - Costs & savings (primary, monetary)
#   - Energy totals (primary, energy)
#   - Battery health signals (primary)
#   - Load-side signals (primary)
#   - Solve runtime & LP state (diagnostic)
#   - Efficiency & config echoes (diagnostic)
#   - Shadow prices (diagnostic, monetary)
#
# Deliberately excluded (see module docstring):
#   - forecast (array, not a scalar; belongs to Family B)
#   - friendly_name / device_class / state_class / unit_of_measurement (HA metadata)
#   - source_sensor / signal_role / battery_kw_side / battery_kw_sign_convention
#     / efficiency_convention / price_blend_algorithm (string constants; better
#     as parent attributes than as their own sensors)
#   - failed_load_entities / load_forecast_warnings / load_forecast_source_*
#     Corrected 2026-09-16: this previously read "surfaced via
#     NimbusHealthReportSensor instead", which is not true and was the
#     stated justification for excluding them. That sensor's
#     extra_state_attributes() returns exactly recent_errors,
#     recent_warnings, never_trained, subentry_status and generated_at --
#     none of these three, and verified against a real install's own
#     published key set as well as the source.
#
#     The real reasons they are not flattened: failed_load_entities and
#     load_forecast_warnings are list/dict-valued, and an entity state
#     must be a scalar; load_forecast_source_used is a single string
#     naming every summed circuit, which on the reference household's
#     18-circuit install runs well past HA's own 255-character state
#     limit.
#
#     Where to read them instead, which is what the old comment was
#     reaching for: all three are dual-published onto sensor.nimbus_
#     solver_battery_forecast (see solver_writer.py's own "same dual-
#     publication convention" comments), and that sensor's
#     _unrecorded_attributes excludes only `forecast` and `batteries` --
#     so unlike the household-load sensor these ARE kept in recorder
#     history and a real "how often did a circuit fail" question
#     (nimbus issue #933) is answerable from there.
#   - generated_at (already reflected in each child's own last_updated
#     stamp)
#   - cost_band, cost_breakdown (dict-valued; flattened here into
#     component scalars below)

FLATTENED_ATTRS: tuple[FlattenedAttrSpec, ...] = (
    FlattenedAttrSpec(
        # A tester, 5 Dec 2026: how many kWh the plan falls short of the
        # P2P block under way (or the next one it cannot deliver in full).
        # 0 when every block is met.
        source_key="p2p_block_short_kwh",
        name="Solver P2P Block Short",
        entity_id_suffix="p2p_block_short_kwh",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement="kWh",
        suggested_display_precision=2,
    ),
    FlattenedAttrSpec(
        # Curtailment in the plan (6 Dec 2026): the kW of solar it holds back in
        # its present period (solver_inputs/curtailment.py). 0 when none.
        source_key="planned_curtailment_kw",
        name="Solver Planned Curtailment",
        # Whether Nimbus asks for it to be held back now, for the plan chart.
        also=("curtail_now",),
        entity_id_suffix="planned_curtailment_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
    ),
    FlattenedAttrSpec(
        # The kWh the plan expects to hold back today: what it has expected
        # so far, plus the rest of today in this plan.
        source_key="expected_curtailment_kwh_today",
        name="Solver Expected Curtailment Today",
        entity_id_suffix="expected_curtailment_kwh_today",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement="kWh",
        suggested_display_precision=1,
    ),
    # --- Costs & savings (primary, monetary) --------------------------------
    FlattenedAttrSpec(
        source_key="total_cost",
        name="Solver Total Cost",
        entity_id_suffix="total_cost",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="total_cost_with_fixed_costs",
        name="Solver Total Cost (with fixed costs)",
        entity_id_suffix="total_cost_with_fixed_costs",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    # cost_band and cost_breakdown are dict-valued on the parent -- decomposed
    # into scalar sensors so each component can be graphed and trended
    # independently.
    FlattenedAttrSpec(
        source_key="cost_band.lower",
        name="Solver Cost Band Lower",
        entity_id_suffix="cost_band_lower",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_band.upper",
        name="Solver Cost Band Upper",
        entity_id_suffix="cost_band_upper",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_band.width",
        name="Solver Cost Band Width",
        entity_id_suffix="cost_band_width",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_breakdown.grid_net",
        name="Solver Cost Breakdown Grid Net",
        entity_id_suffix="cost_breakdown_grid_net",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_breakdown.degradation",
        name="Solver Cost Breakdown Degradation",
        entity_id_suffix="cost_breakdown_degradation",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_breakdown.charge_fee",
        name="Solver Cost Breakdown Charge Fee",
        entity_id_suffix="cost_breakdown_charge_fee",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_breakdown.discharge_fee",
        name="Solver Cost Breakdown Discharge Fee",
        entity_id_suffix="cost_breakdown_discharge_fee",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="cost_breakdown.terminal_value_credit",
        name="Solver Cost Breakdown Terminal Value Credit",
        entity_id_suffix="cost_breakdown_terminal_value_credit",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    # --- Energy totals (primary) --------------------------------------------
    FlattenedAttrSpec(
        source_key="total_charge_kwh",
        name="Solver Total Charge Energy",
        entity_id_suffix="total_charge_kwh",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        # MEASUREMENT rather than TOTAL_INCREASING -- this is a
        # per-plan total (recomputed every solve, overwritten), not a
        # cumulative meter. TOTAL_INCREASING would break the recorder's
        # own monotonicity assumption on every re-solve.
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="total_discharge_kwh",
        name="Solver Total Discharge Energy",
        entity_id_suffix="total_discharge_kwh",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="total_throughput_kwh",
        name="Solver Total Throughput Energy",
        entity_id_suffix="total_throughput_kwh",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="ac_bus_losses_kwh",
        name="Solver AC Bus Losses",
        entity_id_suffix="ac_bus_losses_kwh",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    # --- Battery health (primary) -------------------------------------------
    FlattenedAttrSpec(
        source_key="equivalent_full_cycles",
        name="Solver Equivalent Full Cycles",
        entity_id_suffix="equivalent_full_cycles",
        entity_category=None,
        device_class=None,  # no HA-native device_class for "cycles"
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement="cycles",
        suggested_display_precision=3,
    ),
    # --- Load-side signals (primary) ----------------------------------------
    FlattenedAttrSpec(
        source_key="load_summed_18_now_kw",
        name="Solver Load Summed (Now)",
        entity_id_suffix="load_summed_now_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="load_whole_house_cross_check_now_kw",
        name="Solver Load Whole-House Cross-Check (Now)",
        entity_id_suffix="load_whole_house_cross_check_now_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    # --- Solve runtime (diagnostic) ------------------------------------------
    FlattenedAttrSpec(
        source_key="solve_seconds",
        name="Solver Solve Duration",
        entity_id_suffix="solve_seconds",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_SECONDS,
        suggested_display_precision=3,
        # nimbus issue #652 (Mark Purcell): n_batteries/n_periods/
        # n_controllable_loads as attributes here, so a future solve-
        # time jump can be attributed to "the problem got bigger" (a
        # real reconfiguration) vs. "something regressed" on sight,
        # instead of requiring a manual recorder-history + config-
        # reload-timestamp investigation like this issue's own.
        attrs_source_key="solve_diagnostics",
    ),
    FlattenedAttrSpec(
        source_key="horizon_hours",
        name="Solver Horizon",
        entity_id_suffix="horizon_hours",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_HOURS,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="load_forecast_coverage_hours",
        name="Solver Load Forecast Coverage",
        entity_id_suffix="load_forecast_coverage_hours",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_HOURS,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="n_periods",
        name="Solver Plan Periods",
        entity_id_suffix="n_periods",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=0,
    ),
    FlattenedAttrSpec(
        source_key="n_clamped_periods",
        name="Solver Clamped Periods",
        entity_id_suffix="n_clamped_periods",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=0,
    ),
    # --- LP state (diagnostic) ----------------------------------------------
    FlattenedAttrSpec(
        source_key="status",
        name="Solver LP Status",
        entity_id_suffix="lp_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        solved_at=True,
        # ENUM would be strictly correct here but requires declaring
        # options up-front and the exact string set from highspy is a
        # library-internals detail we don't want to lock in. Plain
        # string state is the honest fit.
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    FlattenedAttrSpec(
        source_key="binding_constraint_now",
        name="Solver Binding Constraint",
        entity_id_suffix="binding_constraint_now",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # --- Shadow prices (diagnostic, monetary/kWh) ---------------------------
    FlattenedAttrSpec(
        source_key="binding_constraint_shadow_price",
        name="Solver Binding Constraint Shadow Price",
        entity_id_suffix="binding_constraint_shadow_price",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="energy_shadow_price_now",
        name="Solver Energy Shadow Price (Now)",
        entity_id_suffix="energy_shadow_price_now",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    # --- Efficiency & config echoes (diagnostic) ----------------------------
    FlattenedAttrSpec(
        source_key="charge_efficiency",
        name="Solver Charge Efficiency",
        entity_id_suffix="charge_efficiency",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,  # ratio 0-1, no unit
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="discharge_efficiency",
        name="Solver Discharge Efficiency",
        entity_id_suffix="discharge_efficiency",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="degradation_cost_per_kwh",
        name="Solver Degradation Cost",
        entity_id_suffix="degradation_cost_per_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="risk_aversion",
        name="Solver Risk Aversion",
        entity_id_suffix="risk_aversion",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="salvage_value",
        name="Solver Salvage Value",
        entity_id_suffix="salvage_value",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="import_price_risk_aversion",
        name="Solver Import Price Risk Aversion",
        entity_id_suffix="import_price_risk_aversion",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="export_price_risk_aversion",
        name="Solver Export Price Risk Aversion",
        entity_id_suffix="export_price_risk_aversion",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=3,
    ),
    # --- #849: numeric plan attributes that had NO child at all --------------
    # The parent sensor stores NO attribute history (HA's 16 KB recorder
    # gate evaluates the full payload BEFORE _unrecorded_attributes drops
    # `forecast`/`batteries`, so the ~3 KB remainder is condemned with
    # them). #849 originally asserted that only non-numeric fields were
    # affected because "the #465 fan-out already publishes everything
    # numeric". Diffing the parent's live attribute keys against every
    # source_key here -- including the dotted cost_band.*/cost_breakdown.*
    # children -- showed that was wrong: these six are numeric, genuinely
    # variable, and had no child, so they had no history anywhere.
    #
    # The RISK_AVERSION/AVERSION pairs above are the configured knobs; the
    # three *_effect_now values below are what that aversion actually DID
    # to this particular solve, which is the half you need when asking
    # retrospectively why a plan looked conservative.
    #
    # Deliberately excluded, having measured rather than assumed: the
    # near-constant strings (battery_kw_side, battery_kw_sign_convention,
    # efficiency_convention, price_blend_algorithm -- a value that never
    # changes gains nothing from history), the dict-valued fields
    # (solve_diagnostics, load_forecast_warnings, cost_band_24h -- not
    # scalar states), and load_forecast_source_used, which measured 762
    # characters on the reference household against HA's own 255-char
    # MAX_LENGTH_STATE_STATE and therefore cannot be a sensor state at
    # all. Those need the documentation route, not a child entity.
    FlattenedAttrSpec(
        source_key="envelope_import_limit_kw",
        name="Solver Envelope Import Limit",
        entity_id_suffix="envelope_import_limit_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
    ),
    FlattenedAttrSpec(
        source_key="envelope_export_limit_kw",
        name="Solver Envelope Export Limit",
        entity_id_suffix="envelope_export_limit_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
    ),
    FlattenedAttrSpec(
        source_key="solar_risk_effect_now_kw",
        name="Solver Solar Risk Effect (Now)",
        entity_id_suffix="solar_risk_effect_now_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="import_price_risk_effect_now",
        name="Solver Import Price Risk Effect (Now)",
        entity_id_suffix="import_price_risk_effect_now",
        entity_category=EntityCategory.DIAGNOSTIC,
        # Same #283 reasoning as the shadow prices above: a point-in-time
        # AUD/kWh value that can go up or down is MEASUREMENT, and HA core
        # refuses MONETARY+MEASUREMENT, so device_class is dropped.
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="export_price_risk_effect_now",
        name="Solver Export Price Risk Effect (Now)",
        entity_id_suffix="export_price_risk_effect_now",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="load_whole_house_live_now_kw",
        name="Solver Load Whole House Live (Now)",
        entity_id_suffix="load_whole_house_live_now_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="solar_delivery_ratio",
        name="Solver Solar Delivery Ratio",
        entity_id_suffix="solar_delivery_ratio",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="solar_delivery_sample_count",
        name="Solver Solar Delivery Sample Count",
        entity_id_suffix="solar_delivery_sample_count",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=0,
    ),
)


# nimbus issue #465: the 3 P2P signals, moved out of FLATTENED_ATTRS above
# onto their own dedicated "Nimbus P2P" sub-device -- same "group a
# concern's own entities off the 40+-entity hub" reasoning that already
# moved Quality/Backtest/Counterfactual, plus the 11 P2P number.* entities
# (see number.py's own _SolverNumberDescription.sub_device field). Same
# source data (still fanned out from NimbusSolverBatteryForecastSensor's
# own update_from_solver(), see create_flattened_entities_p2p()'s own
# docstring below for the dispatch-wiring detail), only the DEVICE
# changes -- unique_id/entity_id stay EXACTLY what they were on the hub
# (no entity_id_prefix rename, unlike Quality/Backtest/Counterfactual's
# own sub-device children), since these three are pre-existing, already-
# deployed entities and a rename would orphan real history/dashboards/
# automations. See _FlattenedAttributeSensorP2PSubDevice below for how
# that's achieved (device_info override only, base __init__ untouched).
FLATTENED_ATTRS_P2P: tuple[FlattenedAttrSpec, ...] = (
    FlattenedAttrSpec(
        source_key="p2p_match_fraction",
        name="Solver P2P Match Fraction",
        entity_id_suffix="p2p_match_fraction",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        # A 0-1 fraction (0.51 = 51% matched), so no "%": it read "0.5%"
        # on the Solver tab (household, 11 Oct 2026). Unit dropped rather
        # than the value rescaled, as tracking_fidelity (#283).
        unit_of_measurement=None,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="p2p_recent_avg_volume_kwh",
        name="Solver P2P Recent Average Volume",
        entity_id_suffix="p2p_recent_avg_volume_kwh",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="p2p_volume_cap_shadow_price",
        name="Solver P2P Volume Cap Shadow Price",
        entity_id_suffix="p2p_volume_cap_shadow_price",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
)


# ---------------------------------------------------------------------------
# Base entity class
# ---------------------------------------------------------------------------


def _detailed_price_forecast(attributes: dict, price_key: str) -> dict | None:
    """`detailedForecast` + `detailed_forecast_meta` for one price direction,
    from the plan's own `forecast` rows (nimbus #1657, Mark Purcell, the
    Amber Express #82 pattern).

    Each row is one plan period, half-open `[start, end)` in local time:
    `value` is the resolved price the LP used, `value_raw` the provider's
    price before Nimbus's blending/fees where the plan recorded it, and
    `source` which input it came from. A period with no price is kept with
    `value: None` -- never dropped, never zero. None when the parent carried
    no rows (the previous attributes stay, like the scalar contract above).
    """
    rows = attributes.get("forecast")
    if not isinstance(rows, list) or not rows:
        return None
    detailed = []
    for row in rows:
        if not isinstance(row, dict) or "time" not in row:
            continue
        try:
            start = datetime.fromisoformat(row["time"])
            end = start + timedelta(hours=float(row["hours"]))
        except (KeyError, TypeError, ValueError):
            continue
        detailed.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "value": row.get(price_key),
                "value_raw": row.get(f"{price_key}_raw"),
                "source": row.get(f"{price_key}_source"),
            }
        )
    if not detailed:
        return None
    return {
        "detailedForecast": detailed,
        # Small and recorded: what the rows are, so a reader of history can
        # tell which plan a recorded state belonged to.
        "detailed_forecast_meta": {
            "direction": price_key.removesuffix("_price"),
            "periods": len(detailed),
            "period_0_start": detailed[0]["start"],
            "horizon_end": detailed[-1]["end"],
            "solve_status": attributes.get("status"),
            "resolved_by": "nimbus_solver_plan",
        },
    }


class _FlattenedAttributeSensor(SensorEntity):
    """One SensorEntity per FLATTENED_ATTRS row -- a filtered projection
    of sensor.nimbus_solver_battery_forecast's own attribute dict.

    Shares the same staleness/availability pattern as
    _NimbusSolverPushSensor (see sensor.py) -- becomes `unavailable`
    when no fresh solve has landed in _STALE_AFTER_SECONDS. That's the
    honest behaviour: if the parent stopped publishing (solver import
    failure, an unhandled exception, the periodic timer somehow getting
    cancelled), every child should stop reporting a stale value too.

    Not a subclass of _NimbusSolverPushSensor because these entities
    are NOT independent push targets in solver_writer.py's dispatch
    table -- they're driven synchronously by the parent's own
    update_from_solver(), which fans out via `dispatch_to_flattened()`
    below. That keeps the whole scheme purely additive: one dispatch-
    table entry (the parent's), N children fanning out from that single
    push.
    """

    _attr_has_entity_name = True
    # nimbus issue #362 (Mark Purcell, codebase review), finding 3: this
    # class's own docstring above promises "becomes unavailable when no
    # fresh solve has landed", but `available` only ever reaches the
    # state machine when something calls async_write_ha_state() -- the
    # only call site was update_from_parent(), which by definition stops
    # right along with the parent. It worked before this fix only
    # because SensorEntity.should_poll defaults to True, so HA's own 30s
    # platform poll incidentally re-evaluated `available` -- at the cost
    # of a needless state write every 30s for all ~77 of these entities
    # (a real, measured recorder-churn cost this same issue's findings
    # 1/2 already fixed for the health-report/quality-report sensors).
    # _attr_should_poll = False alone, with no replacement mechanism,
    # would have silently frozen every child's staleness detection
    # forever -- fixed together with the same self-driven periodic
    # recheck _NimbusSolverPushSensor already uses (see sensor.py's own
    # async_added_to_hass()/_async_recheck_availability() for the full
    # "why a recheck, not just the property" reasoning, identical here).
    _attr_should_poll = False
    _STALE_AFTER_SECONDS = 5 * 60  # matches _NimbusSolverPushSensor
    # Every 24-hour reconstruction dict published by any spec with a
    # non-None attrs_source_key is treated as unrecorded, so Recorder
    # never persists the 7 x 24 = 168 hourly values per publish (they
    # live in the HA state cache for the Lovelace card and automations,
    # not the recorder DB). Rows that don't set attrs_source_key never
    # populate _extra_attrs in the first place, so this frozenset is a
    # no-op for them -- honest default, one place to add more attribute
    # names later without touching the recorder plumbing.
    _unrecorded_attributes = frozenset(
        {
            "j_ref_hourly",
            "j_ach_hourly",
            "j_star_hourly",
            "hourly_regret",
            # nimbus #1657: the full resolved price series, live only.
            "detailedForecast",
            # nimbus #2295: moves every solve; no history needed.
            "solved_at",
        }
    )

    def __init__(self, entry, sw_version: str | None, spec: FlattenedAttrSpec) -> None:
        self._entry = entry
        self._spec = spec
        # nimbus issue #972, gap found by Mark Purcell's IV&V of PR #973:
        # kept as an instance field, not only folded into device_info
        # below, because the device-registry sw_version is a human-facing
        # field on the device page and #972 is about a MACHINE-readable
        # check -- see extra_state_attributes().
        self._sw_version = sw_version
        self._attr_unique_id = f"{entry.entry_id}_nimbus_solver_{spec.entity_id_suffix}"
        self.entity_id = f"sensor.nimbus_solver_{spec.entity_id_suffix}"
        self._attr_translation_key = spec.entity_id_suffix
        self._attr_entity_category = spec.entity_category
        self._attr_entity_registry_enabled_default = enabled_by_default(spec)
        self._attr_device_class = spec.device_class
        self._attr_state_class = spec.state_class
        # nimbus #1253: NOT set for the currency sentinels -- the property
        # below resolves those against hass.config.currency. Setting the
        # _attr_ here as well would win over the property for every row and
        # silently republish the sentinel as the unit.
        if spec.unit_of_measurement not in (_CURRENCY, _CURRENCY_PER_KWH):
            self._attr_native_unit_of_measurement = spec.unit_of_measurement
        if spec.suggested_display_precision is not None:
            self._attr_suggested_display_precision = spec.suggested_display_precision
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        self._state: Any = None
        self._last_updated: float | None = None
        # Extra state attributes, populated only when spec.attrs_source_key
        # is set and the parent payload carries a dict at that key. None
        # (not {}) means "no extra attributes have ever landed" -- HA core
        # then simply doesn't render the attributes block, same as any
        # other bare scalar sensor. Empty dict would technically work too
        # but None keeps the pre-existing scalar-only behaviour exactly
        # unchanged for the 39 pre-existing FLATTENED_ATTRS_* rows that
        # don't set attrs_source_key.
        self._extra_attrs: dict[str, Any] | None = None
        self._solved_at: str | None = None
        # Same reasoning as _NimbusSolverPushSensor's own `_was_available`
        # (sensor.py) -- True, not None, since `available` is already,
        # definitionally, True right here (both of its own early-return
        # conditions are true at this exact point). A None sentinel would
        # silently swallow a staleness transition that had ALREADY
        # happened by the time the very first recheck tick fires.
        self._was_available: bool = True

    @property
    def available(self) -> bool:
        """Same staleness contract as _NimbusSolverPushSensor: True
        before the first solve (plain "unknown" state); False once
        _STALE_AFTER_SECONDS has passed since the last successful
        parent push."""
        if self._state is None:
            return True
        if self._last_updated is None:
            return True
        return (time.monotonic() - self._last_updated) < self._STALE_AFTER_SECONDS

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Resolve the currency sentinels against HA's own configured
        currency (nimbus issue #1253).

        These rows used to hardcode "AUD"/"AUD/kWh". That was documented as
        honest at the time -- "Australian residential Nimbus installs are the
        only real-world deployment target today" -- and stopped being true when
        the repo went public and HACS-installable. `hass.config.currency` is
        the answer HA already has, and reading it is this project's own
        standing convention (sensor.py resolves currency the same way at three
        call sites, with no fallback).

        **Returned as-is when falsy**, so `None` stays `None`. Substituting a
        default would re-introduce exactly the hardcode this removes, only with
        a different string.

        `getattr(self, "hass", None)` covers the window before HA registers the
        entity, where there is no `hass` to ask. The sentinel is returned
        rather than a guess -- it is deliberately not a plausible currency, so
        if it ever surfaced it would be obvious rather than quietly wrong.
        """
        unit = self._spec.unit_of_measurement
        if unit not in (_CURRENCY, _CURRENCY_PER_KWH):
            return unit
        hass = getattr(self, "hass", None)
        if hass is None:
            return unit
        currency = hass.config.currency
        if unit is _CURRENCY or unit == _CURRENCY:
            return currency
        return f"{currency}/kWh" if currency else None

    @property
    def native_value(self) -> Any:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Optional per-child attribute payload, plus `nimbus_version`.

        The payload half is only populated when the spec's
        attrs_source_key is set AND the parent publish carried a dict at
        that key.

        **`nimbus_version` is always present** (nimbus issue #972, gap
        found by Mark Purcell reviewing PR #973). That PR's stated goal
        was every push sensor, and `_NimbusSolverPushSensor` got it while
        these ~77 flattened children did not. The version did reach the
        HA *device registry* via `device_info.sw_version` -- which a human
        can read off the device page -- but not the entity's own state
        attributes, which is what `states.get(entity_id).attributes`
        returns and therefore the only form an automation, script, or API
        caller can act on. #972 exists specifically so "which install am I
        reading?" is a one-line check, and a check that covers some
        entities and not others is the failure mode that issue is about.

        This is a deliberate behaviour change for the scalar-only
        children: they used to return None so HA rendered no attributes
        block at all, and now render one carrying a single key. That is
        the point rather than a side effect -- a version stamp nothing can
        read is not a version stamp.
        """
        out = {**(self._extra_attrs or {}), "nimbus_version": self._sw_version}
        if self._solved_at is not None:
            out["solved_at"] = self._solved_at
        return out

    @callback
    def update_from_parent(
        self, attributes: dict, parent_attributes: dict | None = None
    ) -> None:
        """Called by dispatch_to_flattened() below on every parent push.

        Pulls this entity's own slice out of `attributes` -- either a
        direct key lookup (source_key without a dot) or a nested lookup
        (dotted path, one level deep, for cost_band.* and
        cost_breakdown.*). Silently drops the update if the parent
        payload doesn't carry this key (a partial solve, a config
        change disabling a code path) -- leaves the previous value in
        place, which the staleness contract above will eventually flip
        to `unavailable` if it stops flowing entirely.

        @callback is the actual fix, not decoration -- see the same
        note on _NimbusSolverPushSensor.update_from_solver() in
        sensor.py (issue #82 root cause).
        """
        value = self._extract(attributes)
        if value is _SENTINEL_MISSING:
            return
        self._state = _clamp_state_length(value, self.entity_id or self._spec.name)
        self._last_updated = time.monotonic()
        if self._spec.solved_at and attributes.get("generated_at") is not None:
            self._solved_at = str(attributes["generated_at"])
        # Optional second lookup for extra_state_attributes -- silently
        # skipped when either attrs_source_key isn't set or the value at
        # that key isn't a dict, matching the scalar-side missing-key
        # contract above (leaves the previous value in place; staleness
        # eventually flips the whole entity to unavailable).
        attrs_key = self._spec.attrs_source_key
        if attrs_key is not None:
            extra = attributes.get(attrs_key)
            if isinstance(extra, dict):
                self._extra_attrs = extra
        if self._spec.also:
            self._extra_attrs = {
                **(self._extra_attrs or {}),
                **{k: attributes[k] for k in self._spec.also if k in attributes},
            }
        # nimbus #1657: from the SAME parent publish as the state above, so
        # the state and the detailed rows cannot come from different solves.
        price_key = self._spec.detailed_forecast_of
        if price_key is not None:
            # A Family-B child receives forecast[0] as `attributes`; the
            # whole plan arrives as `parent_attributes` (real HA path).
            source = parent_attributes if parent_attributes is not None else attributes
            detailed = _detailed_price_forecast(source, price_key)
            if detailed is not None:
                self._extra_attrs = {**(self._extra_attrs or {}), **detailed}
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Registers the same self-driven periodic staleness recheck as
        _NimbusSolverPushSensor (sensor.py) -- see that class's own
        async_added_to_hass() docstring for the full "why a recheck, not
        just the property" reasoning, identical here: `available`'s
        return value only reaches the state machine when something calls
        async_write_ha_state(), and update_from_parent() only ever gets
        called while the parent keeps publishing. Without this, a
        genuinely stopped Solver would leave every child confidently
        showing its last value forever, with `_attr_should_poll = False`
        removing the only thing that was incidentally re-evaluating it.
        """
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_recheck_availability,
                timedelta(seconds=self._STALE_AFTER_SECONDS / 5),
            )
        )

    @callback
    def _async_recheck_availability(self, now) -> None:
        """Same contract as _NimbusSolverPushSensor's own recheck
        (sensor.py) -- exits early, no write at all, unless `available`
        has genuinely flipped since the last check. Publishing on every
        tick regardless would reintroduce exactly the kind of needless-
        churn/flap risk this issue's other findings already fixed
        elsewhere; native_value/extra_state_attributes are untouched
        either way, only ever set by update_from_parent().
        """
        now_available = self.available
        if now_available == self._was_available:
            return
        self._was_available = now_available
        if now_available:
            _LOGGER.info("Nimbus: %s is available again", self.entity_id)
        else:
            _LOGGER.warning(
                "Nimbus: %s has not received a fresh Solver plan in over "
                "%d seconds -- marking unavailable rather than continue "
                "showing a stale value",
                self.entity_id,
                self._STALE_AFTER_SECONDS,
            )
        self.async_write_ha_state()

    def _extract(self, attributes: dict) -> Any:
        """Support dotted source_keys like `cost_band.lower` for one
        level of nesting -- deeper nesting isn't needed by any current
        FLATTENED_ATTRS row and adding it would just be dead code.
        Returns _SENTINEL_MISSING (module-private) when the key path
        isn't present so `update_from_parent` can distinguish "missing"
        from "present-but-None" (which would be a real value published
        by the parent -- e.g. load_forecast_source_error can legitimately
        be None on a healthy solve).
        """
        key = self._spec.source_key
        if "." not in key:
            return attributes.get(key, _SENTINEL_MISSING)
        top, sub = key.split(".", 1)
        parent = attributes.get(top)
        if not isinstance(parent, dict):
            return _SENTINEL_MISSING
        return parent.get(sub, _SENTINEL_MISSING)


# Module-private sentinel -- distinguishes "key not present in parent
# payload" from "key is present and its value is None". _extract()
# above and update_from_parent() both need that distinction.
_SENTINEL_MISSING: Any = object()

# nimbus issue #849: every flattened child before this change carried a
# NUMBER, so nothing here could ever approach Home Assistant's own
# 255-character state-length ceiling. #849 adds string-valued children
# (the solver's diagnostic strings, which have no history anywhere else
# because the recorder's 16 KB attribute gate evaluates the parent's
# FULL payload before _unrecorded_attributes filtering drops the big
# arrays), and a string CAN grow past it.
#
# HA rejects an over-long state outright and logs an error, which would
# leave the entity stuck at its previous value with no visible reason --
# the exact "silently stops working" shape this project keeps getting
# bitten by. Truncating keeps the sensor live and the first 252
# characters are what a human reads anyway.
#
# Measured before choosing which attributes to publish, not assumed:
# status 7 chars, binding_constraint_now 46, price_blend_algorithm 45 --
# all far under. load_forecast_source_used measured 762 on the reference
# household and is deliberately NOT published as a child for that reason
# (see #849). This guard exists for the growth case (more batteries,
# more circuits, a longer binding-constraint description), not for
# today's values.
#
# Deliberately applied to EVERY child, not just the string ones: a
# numeric child is unaffected (the isinstance check skips it), and a
# future spec added without reading this comment gets the protection
# automatically.
# Mirrors homeassistant.const.MAX_LENGTH_STATE_STATE (255), defined
# locally rather than imported on purpose: this project's own test
# harness stubs `homeassistant.const` with only the names it needs, so
# importing a new one from it breaks collection for every test that
# touches sensor_flattened. Verified against the real installed HA
# (MAX_LENGTH_STATE_STATE == 255) rather than copied from memory, and
# tests/v2/entities/test_flattened_sensors.py re-asserts that equality against
# the real constant whenever a real homeassistant is importable, so this
# cannot silently drift if HA ever changes it.
_MAX_STATE_LENGTH = 255
_STATE_TRUNCATION_SUFFIX = "..."
_LOGGED_TRUNCATION: set[str] = set()


def _clamp_state_length(value: Any, entity_label: str | None) -> Any:
    """Truncate an over-long STRING state to HA's own limit, warning
    once per entity. Non-string values pass through untouched."""
    if not isinstance(value, str) or len(value) <= _MAX_STATE_LENGTH:
        return value
    label = entity_label or "<unknown flattened entity>"
    if label not in _LOGGED_TRUNCATION:
        _LOGGED_TRUNCATION.add(label)
        _LOGGER.warning(
            "Nimbus: flattened sensor %s produced a %d-character state, over "
            "Home Assistant's %d-character limit -- truncating so the entity "
            "keeps updating instead of being rejected outright. Logged once "
            "per entity per restart (nimbus issue #849).",
            label,
            len(value),
            _MAX_STATE_LENGTH,
        )
    keep = _MAX_STATE_LENGTH - len(_STATE_TRUNCATION_SUFFIX)
    return value[:keep] + _STATE_TRUNCATION_SUFFIX


# ---------------------------------------------------------------------------
# Factory + fan-out
# ---------------------------------------------------------------------------


def create_flattened_entities(
    entry, sw_version: str | None
) -> list[_FlattenedAttributeSensor]:
    """Instantiate one entity per FLATTENED_ATTRS row.

    Called once by sensor.py's async_setup_entry, in the same "one per
    hub" position as the existing NimbusSolverBatteryForecastSensor /
    NimbusHouseholdLoadTotalForecastSensor / NimbusDispatchDryRunSensor
    creation lines.
    """
    return [
        _FlattenedAttributeSensor(entry, sw_version, spec) for spec in FLATTENED_ATTRS
    ]


class _FlattenedAttributeSensorP2PSubDevice(_FlattenedAttributeSensor):
    """nimbus issue #465: the 3 P2P flattened children (FLATTENED_ATTRS_P2P
    above), grouped onto their own "Nimbus P2P" sub-device instead of the
    hub -- same real motivation as the Quality/Backtest/Counterfactual
    sub-devices further below (the hub has 40+ entities, a dedicated
    device page per real concern is the honest fit).

    Deliberately NOT built on `_FlattenedAttributeSensorSubDevice` (the
    Quality/Backtest/Counterfactual base further below): that class ALSO
    re-derives unique_id/entity_id with a new `entity_id_prefix`, correct
    for those three (brand new entities when Family-A completion shipped,
    2026-08-29, no prior existence to preserve) but wrong here -- these
    three P2P entities are pre-existing, already-deployed on real
    installs. Overriding ONLY `_attr_device_info` (unique_id/entity_id
    stay exactly what the base `_FlattenedAttributeSensor.__init__`
    already derives, unchanged) keeps this a non-breaking move: the
    entity_id a household's dashboard/automation already references, and
    the Recorder/LTS history already attached to it, both carry over
    untouched -- only the device grouping changes.
    """

    def __init__(
        self,
        entry,
        sw_version: str | None,
        spec: FlattenedAttrSpec,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version, spec)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_p2p")},
            name="Nimbus P2P",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )


def create_flattened_entities_p2p(
    entry, sw_version: str | None, hub_device_id: str | None = None
) -> list[_FlattenedAttributeSensorP2PSubDevice]:
    """One SensorEntity per FLATTENED_ATTRS_P2P row, all attached to the
    "Nimbus P2P" sub-device (via_device/via_device_id -> hub). Same "one
    per hub" call site in sensor.py's async_setup_entry as create_
    flattened_entities() above -- sensor.py concatenates this factory's
    own return value onto the base list it passes to `battery_forecast.
    _flattened_entities`, so `dispatch_to_flattened()` fans out to both
    groups identically; no separate dispatch function needed since these
    three still come from the exact same parent (NimbusSolverBattery-
    ForecastSensor's own update_from_solver()) as every other Family-A
    child, only the DEVICE they render under changes.
    """
    return [
        _FlattenedAttributeSensorP2PSubDevice(entry, sw_version, spec, hub_device_id)
        for spec in FLATTENED_ATTRS_P2P
    ]


def dispatch_to_flattened(
    entities: list[_FlattenedAttributeSensor], attributes: dict
) -> None:
    """Fan out the parent's own attribute dict to every flattened child.

    Called by NimbusSolverBatteryForecastSensor.update_from_solver()
    AFTER it publishes its own state -- same event-loop cycle, same
    solve tick, no queueing, no locking (all update_from_parent calls
    are @callback and run synchronously).

    Missing keys are handled silently by each child's own _extract().
    """
    for entity in entities:
        entity.update_from_parent(attributes)


# ===========================================================================
# Family-A completion (2026-08-29, issue #55 follow-up): the three remaining
# raw-REST-fallback parent sensors -- sensor.nimbus_solver_quality_report,
# sensor.nimbus_efficiency_backtest, sensor.nimbus_counterfactual_soc --
# were still on solver_writer.ha_post_state()'s raw states.async_set()
# path when the first pass of #55 shipped (that pass only migrated the two
# forecast sensors and the dry-run one, all three of which the LP recomputes
# every solve tick; the three below run on a slower cadence -- the quality
# and counterfactual daily, the backtest weekly -- and were left behind
# specifically because the migration budget for that PR was already at its
# reviewable limit).
#
# Same purely-additive fan-out shape as FLATTENED_ATTRS above, one tuple per
# parent so the three concerns stay independently readable. Sub-device
# DeviceInfo (identifiers=(DOMAIN, f"{entry.entry_id}_quality") etc.) is set
# by the _FlattenedAttributeSensorSubDevice base further below -- unlike the
# Family-A children above (which attach directly to the hub device), these
# children attach to the same sub-device as their parent so a user landing
# on e.g. the "Nimbus Quality" device page sees the parent + its 10 scalars
# in one place instead of scattered across a 40+ entity hub page.
#
# Deliberately excluded from FLATTENED_ATTRS_QUALITY below (called out in the
# PR body so they can be added later without another round of design):
# real_p2p_dollars, real_p2p_volume_kwh, latest_date, generated_at. No
# downstream user need identified yet for these four; keeping them as parent
# attributes only for now.
# ---------------------------------------------------------------------------


FLATTENED_ATTRS_QUALITY: tuple[FlattenedAttrSpec, ...] = (
    # --- Primary: Effective Performance Ratio (mirrors the parent's own state) ---
    # Reads the percent-scaled sibling field (0..100) rather than the raw
    # "epr" fraction (0..1) so unit_of_measurement="%" is honest. The 0..1
    # fraction stays available as the "epr" attribute on the parent for
    # any consumer that still wants the raw ratio.
    FlattenedAttrSpec(
        source_key="epr_pct",
        name="Quality EPR",
        entity_id_suffix="epr",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    # nimbus issue #533 (Mark Purcell, real household finding): the EPR
    # headline used to publish a clean-looking percentage even when
    # soc_discrepancy_reliable said the underlying SoC integration was
    # out of the physically real [0, 100] range for part of the window
    # -- the flag lived only as a parent attribute, invisible to any
    # consumer reading the flattened EPR sensor alone. Flattened right
    # next to Quality EPR itself (not buried in the diagnostic section
    # below) so the qualifier is visible wherever the EPR is, matching
    # the issue's own explicit ask. The parent's own value is a plain
    # Python bool (True/False) or None ("no scored day yet" -- neither
    # J_ach nor a real SoC sensor available) -- passed straight through
    # to native_value the same as every other row here; HA's SensorEntity
    # base class publishes None as its own "unknown" state and str()s a
    # bool ("True"/"False") when writing state, so this needs no extra
    # coercion, just a plain scalar row like any other.
    FlattenedAttrSpec(
        source_key="epr_reliable",
        name="Quality EPR Reliable",
        entity_id_suffix="epr_reliable",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # nimbus issue #956: the second EPR-reliability signal #533 left
    # room for. `epr_reliable` above now folds both in, so a household
    # watching only that row still sees a negative-regret day go False --
    # but "which of the two conditions fired" is the part that decides
    # what to do about it, and that needs its own row to be readable
    # from a dashboard or an automation rather than only from the
    # attribute blob.
    FlattenedAttrSpec(
        source_key="epr_reason",
        name="Quality EPR Reason",
        entity_id_suffix="epr_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # nimbus issue #1089: the third signal, and the one a household most
    # needs surfaced, because it is the only one whose failure mode makes
    # the headline look BETTER than the truth. `epr_reason` above answers
    # "was the oracle beaten"; this answers "was there any value
    # available to capture at all", and a day that publishes 242.7%
    # answers the first cleanly and the second not at all.
    FlattenedAttrSpec(
        source_key="epr_denominator_reason",
        name="Quality EPR Denominator Reason",
        entity_id_suffix="epr_denominator_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # Energy, not percent, deliberately: a percentage below a floor is
    # abstract, while "the achieved trajectory sold 1.9 kWh the oracle
    # could not touch" is the sentence that explains the cost effect.
    FlattenedAttrSpec(
        source_key="achieved_below_floor_kwh",
        name="Quality Achieved Below SoC Floor",
        entity_id_suffix="achieved_below_floor_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement="kWh",
        suggested_display_precision=3,
    ),
    # --- Yield / value captured / uplift available (diagnostic, monetary) ------
    FlattenedAttrSpec(
        source_key="theoretical_maximum_yield",
        name="Quality Theoretical Maximum Yield",
        entity_id_suffix="theoretical_maximum_yield",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="value_captured",
        name="Quality Value Captured",
        entity_id_suffix="value_captured",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    # uplift_available (epr.py) was removed here (issue #283, defect 2): it was
    # byte-identical to regret_dollars (both j_ach - j_star), a real duplicate-
    # valued sensor pair. regret_dollars is the canonical entity going forward.
    # --- J_ref / J_ach / J_star -- the EPR building blocks (diagnostic) --------
    FlattenedAttrSpec(
        source_key="j_ref",
        name="Quality J_ref (reference cost)",
        entity_id_suffix="j_ref",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
        # 2026-08-31 direct ask: expand attributes with 24-hour
        # reconstruction (import/export prices, load/solar/battery/grid
        # kW, SoC %) so consumers can render/diff the trajectories.
        # This is the IDLE (battery does nothing) trajectory -- battery_kw
        # is zero, SoC stays flat, grid = load - solar every hour.
        attrs_source_key="j_ref_hourly",
    ),
    FlattenedAttrSpec(
        source_key="j_ach",
        name="Quality J_ach (achieved cost)",
        entity_id_suffix="j_ach",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
        # 2026-08-31 direct ask: expand attributes with 24-hour
        # reconstruction (import/export prices, load/solar/battery/grid
        # kW, SoC %) so consumers can render/diff the trajectories.
        # This is the MEASURED (real) trajectory -- battery_kw is the
        # actual measured net, SoC is integrated from initial via the
        # sqrt-split efficiencies, grid derived from the reconstruction
        # identity so it's exact by construction.
        attrs_source_key="j_ach_hourly",
    ),
    FlattenedAttrSpec(
        source_key="j_star",
        name="Quality J_star (oracle cost)",
        entity_id_suffix="j_star",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
        # 2026-08-31 direct ask: expand attributes with 24-hour
        # reconstruction (import/export prices, load/solar/battery/grid
        # kW, SoC %) so consumers can render/diff the trajectories.
        # This is the ORACLE (perfect-foresight LP) trajectory --
        # battery_kw and SoC come from oracle_plan directly, prices are
        # the same real settled prices (identical to j_ach/j_ref),
        # load/solar are what the LP was solved AGAINST (in the
        # compute_daily_quality_report caller this happens to also be
        # the measured history, so the diff column that matters is
        # battery_kw / grid_kw / soc_pct).
        attrs_source_key="j_star_hourly",
    ),
    FlattenedAttrSpec(
        source_key="regret_dollars",
        name="Quality Regret",
        entity_id_suffix="regret_dollars",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
        # 2026-08-31 direct ask ("similar for the other quality_j
        # entities"): the pre-existing hourly_regret dict (per-hour
        # actual-minus-oracle cost) is the natural companion attribute
        # for the regret_dollars scalar -- lets a card show "which hours
        # cost me the most" without a separate template sensor.
        attrs_source_key="hourly_regret",
    ),
    # --- Tracking (diagnostic) --------------------------------------------------
    FlattenedAttrSpec(
        source_key="tracking_fidelity",
        name="Quality Tracking Fidelity",
        entity_id_suffix="tracking_fidelity",
        entity_category=EntityCategory.DIAGNOSTIC,
        # tracking.py's tracking_fidelity = 1.0 - gap_energy/commanded_activity
        # is a genuine 0-1 fraction, not a percentage (issue #283, defect 3) --
        # unit_of_measurement dropped rather than rescaling the value.
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=None,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="tracking_cost",
        name="Quality Tracking Cost",
        entity_id_suffix="tracking_cost",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    # --- SoC discrepancy (diagnostic) -- nimbus issue #533 -----------------------
    # Real household finding (#532/#533, Mark Purcell, 7 Sep 2026): none
    # of these three existed anywhere but the parent sensor's own
    # attributes -- a dashboard or LTS graph reading the flattened EPR
    # sensor alone had no way to know its own reliability without
    # opening the parent's attribute dict. Flattened here so they're
    # real, independently-graphable diagnostic entities on the Quality
    # sub-device, matching this file's own established pattern for every
    # other quality-report scalar.
    FlattenedAttrSpec(
        source_key="soc_discrepancy_max_pct",
        name="Quality SoC Discrepancy Max",
        entity_id_suffix="soc_discrepancy_max_pct",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="soc_discrepancy_mean_pct",
        name="Quality SoC Discrepancy Mean",
        entity_id_suffix="soc_discrepancy_mean_pct",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    # Same bool-or-None passthrough as Quality EPR Reliable above -- this
    # IS that same underlying value (epr_reliable is a named alias of
    # it), flattened separately too since #533's own ask was specific
    # about it appearing here, not just next to EPR.
    FlattenedAttrSpec(
        source_key="soc_discrepancy_reliable",
        name="Quality SoC Discrepancy Reliable",
        entity_id_suffix="soc_discrepancy_reliable",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # nimbus issue #538 (Mark Purcell, item 3): a string-or-None
    # passthrough naming WHICH test failed when soc_discrepancy_reliable
    # is False -- "out_of_range" or "disagreement" -- so this flattened
    # sensor is self-explanatory without a household having to open the
    # parent entity's attributes or read the HA log. None (native_value's
    # own "unknown" state, same as every other None-valued row on this
    # sub-device) when reliable or when there's no data for the window.
    FlattenedAttrSpec(
        source_key="soc_discrepancy_reason",
        name="Quality SoC Discrepancy Reason",
        entity_id_suffix="soc_discrepancy_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=None,
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # nimbus issue #532: the real energy the achieved trajectory moved
    # through the configured battery_power sensor over the whole scored
    # window -- lets a household compare against their own configured
    # solver_battery_capacity_kwh and see for themselves whether an
    # unreliable SoC discrepancy is a history gap (#445) or a sensor
    # covering more physical storage than the capacity figure describes
    # (#532's own real case: a combined sensor summing the home pack and
    # a shared EV DC charger into a 100 kWh single-battery model).
    # Deliberately two raw numbers, not an automatic cause classifier --
    # see solver_writer.py's own comment at the achieved_energy_in_kwh/
    # achieved_energy_out_kwh construction for why that's out of scope
    # this pass.
    FlattenedAttrSpec(
        source_key="achieved_energy_in_kwh",
        name="Quality Achieved Energy In",
        entity_id_suffix="achieved_energy_in_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=2,
    ),
    FlattenedAttrSpec(
        source_key="achieved_energy_out_kwh",
        name="Quality Achieved Energy Out",
        entity_id_suffix="achieved_energy_out_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=2,
    ),
    # nimbus issue #858: the same two figures across the WHOLE scored
    # fleet (home battery + every battery_participant), which is the
    # scope EPR, regret and the SoC discrepancy on this same device
    # already use. The two above are deliberately home-battery-only --
    # correct for #532's own diagnostic, but written when the scorer was
    # effectively single-battery, so they silently omitted participants
    # once #563/#768 landed. Both scopes are now published side by side
    # rather than one being quietly redefined; on an install with no
    # participants they are equal by construction.
    FlattenedAttrSpec(
        source_key="fleet_achieved_energy_in_kwh",
        name="Quality Fleet Achieved Energy In",
        entity_id_suffix="fleet_achieved_energy_in_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=2,
    ),
    FlattenedAttrSpec(
        source_key="fleet_achieved_energy_out_kwh",
        name="Quality Fleet Achieved Energy Out",
        entity_id_suffix="fleet_achieved_energy_out_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=2,
    ),
)


FLATTENED_ATTRS_BACKTEST: tuple[FlattenedAttrSpec, ...] = (
    # --- Primary: configured efficiency vs the swept candidates ---------------
    FlattenedAttrSpec(
        source_key="configured_efficiency_percent",
        name="Backtest Configured Efficiency",
        entity_id_suffix="configured_efficiency_percent",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    # --- Best/worst candidate costs (diagnostic, monetary) --------------------
    FlattenedAttrSpec(
        source_key="best_candidate_cost",
        name="Backtest Best Candidate Cost",
        entity_id_suffix="best_candidate_cost",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="worst_candidate_cost",
        name="Backtest Worst Candidate Cost",
        entity_id_suffix="worst_candidate_cost",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY, 'total'/
        # 'total_increasing' for ENERGY -- none allow MEASUREMENT. These are
        # per-solve or per-day POINT-IN-TIME values (recomputed fresh each
        # cycle, can legitimately go up or down), never a cumulative meter --
        # MEASUREMENT is the semantically correct state_class here, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=3,
    ),
)


FLATTENED_ATTRS_COUNTERFACTUAL: tuple[FlattenedAttrSpec, ...] = (
    # All three are SoC-close percentages -- BATTERY device_class so HA's own
    # device-class-specific formatters (e.g. the battery-tile card) work
    # natively. All diagnostic because the parent's own state is the primary
    # user-facing scalar; these are the anchor/close pair that produced it.
    FlattenedAttrSpec(
        source_key="real_soc_anchor_pct",
        name="Counterfactual Real SoC Anchor",
        entity_id_suffix="real_soc_anchor_pct",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="nimbus_only_soc_close_pct",
        name="Counterfactual Nimbus-only SoC Close",
        entity_id_suffix="nimbus_only_soc_close_pct",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="real_soc_close_pct",
        name="Counterfactual Real SoC Close",
        entity_id_suffix="real_soc_close_pct",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
)


# ---------------------------------------------------------------------------
# Sub-device variant of the flattened base
# ---------------------------------------------------------------------------


def resolve_hub_device_id(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """nimbus issue #335: resolve the hub's own device-registry row id once,
    defensively -- dr.async_get_device_id_by_identifier only exists on HA
    2026.9+, so this stays None (falls back to via_device) on any older
    or stubbed-out HA. See resolve_via_device_field's own docstring.

    Moved here from sensor.py (2026-09-08, nimbus issue #465) -- number.py
    needs this same resolution for the new "Nimbus P2P" sub-device (its
    own 11 P2P number entities), and this module is the existing shared
    home for cross-platform device-info helpers (see resolve_via_device_
    field's own docstring for why THAT one lives here too, same reasoning
    applies). sensor.py keeps calling this as sensor_flattened.resolve_
    hub_device_id(...) -- pure move, zero behaviour change, guarded by the
    same regression tests (relocated to test the new call site).

    Extracted as its own function (2026-09-03, live bug found on devhub
    immediately after v0.94.53 shipped) specifically so this exact call is
    directly unit-testable in isolation. Got the real HA signature wrong
    THREE times, live on devhub, across three successive same-night
    releases, before actually reading HA core's own source instead of
    guessing:
      - v0.94.53: called with an extra positional `entry.entry_id` arg
        (`TypeError: ... takes 2 positional arguments but 3 were given`).
      - v0.94.55: dropped that extra arg but omitted the (genuinely
        unusual) REQUIRED KEYWORD-ONLY `config_entry_id` argument entirely
        (`TypeError: ... missing 1 required keyword-only argument:
        'config_entry_id'`).
      - v0.94.56: added `config_entry_id`, but passed an already-resolved
        `DeviceRegistry` object (`dr.async_get(hass)`) as the first
        positional argument -- the REAL signature takes `hass` itself as
        that argument and resolves the registry internally
        (`AttributeError: 'DeviceRegistry' object has no attribute
        'data'`, since the function tried to treat our registry object AS
        the hass it expected).
    The real, confirmed-against-source (github.com/home-assistant/core,
    homeassistant/helpers/device_registry.py, tag 2026.9.0) signature is
    `async_get_device_id_by_identifier(hass, identifier_tuple, *,
    config_entry_id)`, and it RAISES `ValueError` (not None) when the
    device doesn't exist yet -- handled below as the normal, expected
    condition on a hub's first-ever setup. All three mistakes shipped
    undetected for the same reason: the stub environment deliberately
    doesn't define this attribute at all (hasattr is False there, see
    tests/_ha_stubs.py's own comment), so the buggy call was never
    actually invoked by anything before reaching a real HA 2026.9 install.
    The regression tests now mimic the REAL signature exactly (hass +
    identifier positional, config_entry_id required keyword-only, plus a
    ValueError-raising case), so a caller passing the wrong shape or wrong
    argument type raises here, in CI, the same way it would against the
    real function.
    """
    if not hasattr(dr, "async_get_device_id_by_identifier"):
        return None
    try:
        # Takes `hass` directly, NOT a DeviceRegistry object -- confirmed
        # 2026-09-03 against HA core's own real source (github.com/home-
        # assistant/core, homeassistant/helpers/device_registry.py, tag
        # 2026.9.0) after a THIRD live failure on devhub following two
        # earlier wrong-signature guesses. It resolves the registry
        # internally (`async_get(hass)`) -- passing our own already-
        # resolved DeviceRegistry object here instead raised
        # `AttributeError: 'DeviceRegistry' object has no attribute
        # 'data'` (it tried to treat that object AS the hass it expected).
        return dr.async_get_device_id_by_identifier(
            hass,
            (DOMAIN, entry.entry_id),
            config_entry_id=entry.entry_id,
        )
    except ValueError:
        # Real HA source: "Raises ValueError if no such device exists" --
        # the normal, expected condition on this hub's very first-ever
        # setup, before its own device row has been created at all. Not
        # an error worth an ERROR-level traceback; DEBUG is enough since
        # the via_device fallback handles this identically either way.
        _LOGGER.debug(
            "Nimbus: hub device not found yet (first-ever setup) -- "
            "sub-devices will fall back to via_device this cycle"
        )
        return None
    except Exception:  # never let this resolution block real entity setup
        _LOGGER.exception(
            "Nimbus: hub device_id resolution failed -- sub-devices will "
            "fall back to via_device, harmless"
        )
        return None


def resolve_via_device_field(
    hub_device_id: str | None, entry_id: str
) -> dict[str, object]:
    """Shared with sensor.py's own three sub-device parents (Quality/
    Backtest/Counterfactual) -- this is the SAME helper, moved here (not
    duplicated) specifically so both this module's 16 flattened-child
    sub-devices and sensor.py's 3 parent sub-devices resolve via_device/
    via_device_id identically. sensor.py already imports this module
    (`from . import health, sensor_flattened`), so importing the helper
    back from here carries zero circular-import risk.

    nimbus issue #335 (Mark Purcell), follow-up 2026-09-03: the original
    fix only touched the 3 PARENT sensors in sensor.py -- this module's
    own 16 flattened CHILDREN each built their own DeviceInfo with a bare
    `via_device=(DOMAIN, entry.entry_id)` and were never covered, so the
    same HA 2026.9 deprecation warning kept firing from a different call
    site (`async_add_entities`, sensor.py:712) the moment a real install
    upgraded past 2026.8.x -- confirmed live on a real devhub running
    2026.9.0 the same day this was found. See sensor.py's own copy of
    this docstring (now just a re-export) for the full via_device_id
    background and the "never return both keys" HomeAssistantError note.
    """
    if hub_device_id is not None:
        return {"via_device_id": hub_device_id}
    return {"via_device": (DOMAIN, entry_id)}


class _FlattenedAttributeSensorSubDevice(_FlattenedAttributeSensor):
    """Same fan-out contract as _FlattenedAttributeSensor above, with one
    difference: DeviceInfo is set to a sub-device linked to the Nimbus hub
    via `via_device` instead of using the hub's own identifier directly.

    Purpose (Family-A completion, 2026-08-29): the three parent sensors this
    round of #55 migrates (quality_report, efficiency_backtest, counter-
    factual_soc) each produce 3-10 scalar children of their own -- adding
    those 16 straight to the hub device would push it past 50+ entities and
    make it genuinely harder for a user to find anything on that page. HA's
    own `via_device` mechanism handles the "child device linked to a parent"
    case natively (the frontend puts a "part of Nimbus" line on each sub-
    device page and includes them in the hub's own device tree), so this is
    the honest fit -- one sub-device per parent, its parent + N scalars
    grouped together, hub kept clean.

    Deliberately a subclass rather than adding keyword args to the base
    class's __init__: the existing 36 Family-A children stay on the hub
    device unchanged (backward compatible, zero risk of a stray identifier
    change orphaning an entity registry row), and the diff here is fully
    localised to the three new tables above.

    entity_id namespace: passes an `entity_id_prefix` too so each family gets
    its own sensor.nimbus_quality_*, sensor.nimbus_backtest_*, sensor.nimbus_
    counterfactual_* prefix -- avoids sensor.nimbus_solver_* collisions with
    the Family-A children on the hub. unique_id gets the same prefix baked
    in for the same reason (a bare "epr" or "real_soc_close_pct" could in
    principle appear on more than one parent later; the prefix keeps them
    globally unique from day one).
    """

    def __init__(
        self,
        entry,
        sw_version: str | None,
        spec: FlattenedAttrSpec,
        device_identifier: tuple[str, str],
        device_name: str,
        entity_id_prefix: str,
        hub_device_id: str | None = None,
    ) -> None:
        # Drive the base __init__ first so all the class-attribute plumbing
        # (unique_id format, entity_category, device_class, state_class,
        # unit, precision, staleness state) is set exactly the same way as
        # for a hub-device flattened child. Then override the two fields
        # that make this a sub-device: entity_id namespace and DeviceInfo.
        super().__init__(entry, sw_version, spec)
        # Re-derive unique_id and entity_id with the family-specific prefix
        # so a bare source_key like "epr" doesn't collide across parents
        # (the whole reason these are grouped under sub-devices anyway).
        self._attr_unique_id = (
            f"{entry.entry_id}_{entity_id_prefix}_{spec.entity_id_suffix}"
        )
        self.entity_id = f"sensor.{entity_id_prefix}_{spec.entity_id_suffix}"
        # DeviceInfo replacement: sub-device identifier + via_device/
        # via_device_id pinning it as a child of the Nimbus hub. See
        # resolve_via_device_field's own docstring (nimbus issue #335)
        # for why this is a runtime feature-detect, not a hardcoded key.
        self._attr_device_info = DeviceInfo(
            identifiers={device_identifier},
            name=device_name,
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )


# ---------------------------------------------------------------------------
# Factories + fan-out (one pair per Family-A-completion parent)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Flex signals (nimbus issue #496, Signals 7/7 of #489): #491/#492's own
# already-shipped GridSignals fields, period-0 only -- see NimbusFlexSignals
# Sensor's own docstring in sensor.py for why battery_signals/load_signals
# stay parent-only JSON-list attributes rather than their own rows here.
# ---------------------------------------------------------------------------


FLATTENED_ATTRS_FLEX: tuple[FlattenedAttrSpec, ...] = (
    # Mirrors the parent's own state (same convention as Quality's own
    # "epr_pct" row above) -- a real, independently-graphable entity
    # even though it's byte-identical to the parent's native_value.
    FlattenedAttrSpec(
        source_key="flex_available_up_kw",
        name="Flex Available Up",
        entity_id_suffix="flex_available_up_kw",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flex_available_down_kw",
        name="Flex Available Down",
        entity_id_suffix="flex_available_down_kw",
        entity_category=None,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="grid_import_headroom_kw",
        name="Flex Grid Import Headroom",
        entity_id_suffix="grid_import_headroom_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="grid_import_headroom_kwh",
        name="Flex Grid Import Headroom",
        entity_id_suffix="grid_import_headroom_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="grid_export_headroom_kw",
        name="Flex Grid Export Headroom",
        entity_id_suffix="grid_export_headroom_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="grid_export_headroom_kwh",
        name="Flex Grid Export Headroom",
        entity_id_suffix="grid_export_headroom_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="forced_import_cost",
        name="Flex Forced Import Cost",
        entity_id_suffix="forced_import_cost",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="forced_export_cost",
        name="Flex Forced Export Cost",
        entity_id_suffix="forced_export_cost",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="load_headroom_up_kwh",
        name="Flex Load Headroom Up",
        entity_id_suffix="load_headroom_up_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="load_headroom_down_kwh",
        name="Flex Load Headroom Down",
        entity_id_suffix="load_headroom_down_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
)


def create_flattened_entities_quality(
    entry, sw_version: str | None, hub_device_id: str | None = None
) -> list[_FlattenedAttributeSensorSubDevice]:
    """One SensorEntity per FLATTENED_ATTRS_QUALITY row, all attached to
    the "Nimbus Quality" sub-device (via_device/via_device_id -> hub).
    Same "one per hub" call site in sensor.py's async_setup_entry as the
    existing create_flattened_entities() above.
    """
    device_identifier = (DOMAIN, f"{entry.entry_id}_quality")
    return [
        _FlattenedAttributeSensorSubDevice(
            entry,
            sw_version,
            spec,
            device_identifier=device_identifier,
            device_name="Nimbus Quality",
            entity_id_prefix="nimbus_quality",
            hub_device_id=hub_device_id,
        )
        for spec in FLATTENED_ATTRS_QUALITY
    ]


def create_flattened_entities_backtest(
    entry, sw_version: str | None, hub_device_id: str | None = None
) -> list[_FlattenedAttributeSensorSubDevice]:
    """One SensorEntity per FLATTENED_ATTRS_BACKTEST row, all attached to
    the "Nimbus Backtest" sub-device (via_device/via_device_id -> hub).
    """
    device_identifier = (DOMAIN, f"{entry.entry_id}_backtest")
    return [
        _FlattenedAttributeSensorSubDevice(
            entry,
            sw_version,
            spec,
            device_identifier=device_identifier,
            device_name="Nimbus Backtest",
            entity_id_prefix="nimbus_backtest",
            hub_device_id=hub_device_id,
        )
        for spec in FLATTENED_ATTRS_BACKTEST
    ]


def create_flattened_entities_counterfactual(
    entry, sw_version: str | None, hub_device_id: str | None = None
) -> list[_FlattenedAttributeSensorSubDevice]:
    """One SensorEntity per FLATTENED_ATTRS_COUNTERFACTUAL row, all
    attached to the "Nimbus Counterfactual" sub-device (via_device/
    via_device_id -> hub).
    """
    device_identifier = (DOMAIN, f"{entry.entry_id}_counterfactual")
    return [
        _FlattenedAttributeSensorSubDevice(
            entry,
            sw_version,
            spec,
            device_identifier=device_identifier,
            device_name="Nimbus Counterfactual",
            entity_id_prefix="nimbus_counterfactual",
            hub_device_id=hub_device_id,
        )
        for spec in FLATTENED_ATTRS_COUNTERFACTUAL
    ]


def create_flattened_entities_flex(
    entry, sw_version: str | None, hub_device_id: str | None = None
) -> list[_FlattenedAttributeSensorSubDevice]:
    """One SensorEntity per FLATTENED_ATTRS_FLEX row, all attached to
    the "Nimbus Flex" sub-device (via_device/via_device_id -> hub).
    """
    device_identifier = (DOMAIN, f"{entry.entry_id}_flex")
    return [
        _FlattenedAttributeSensorSubDevice(
            entry,
            sw_version,
            spec,
            device_identifier=device_identifier,
            device_name="Nimbus Flex",
            entity_id_prefix="nimbus_flex",
            hub_device_id=hub_device_id,
        )
        for spec in FLATTENED_ATTRS_FLEX
    ]


def dispatch_to_flattened_flex(
    entities: list[_FlattenedAttributeSensorSubDevice], attributes: dict
) -> None:
    """Fan out the Flex parent's attribute dict to every child. See
    dispatch_to_flattened_quality() above for the full contract."""
    for entity in entities:
        entity.update_from_parent(attributes)


# ---------------------------------------------------------------------------
# Flex report (nimbus issue #496, Signals 7/7 of #489 -- the compute_daily_
# flex_report() half Mark Purcell authorized 2026-09-09, shipped separately
# from FLATTENED_ATTRS_FLEX above). price_response_curve stays a parent-only
# JSON list, same reasoning FLATTENED_ATTRS_FLEX's own battery_signals/
# load_signals already established (a variable-length list, not one fixed
# scalar per row).
# ---------------------------------------------------------------------------


FLATTENED_ATTRS_FLEX_REPORT: tuple[FlattenedAttrSpec, ...] = (
    FlattenedAttrSpec(
        source_key="offered_up_kwh",
        name="Flex Offered Up",
        entity_id_suffix="offered_up_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="offered_down_kwh",
        name="Flex Offered Down",
        entity_id_suffix="offered_down_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="realised_up_kwh",
        name="Flex Realised Up",
        entity_id_suffix="realised_up_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="realised_down_kwh",
        name="Flex Realised Down",
        entity_id_suffix="realised_down_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="envelope_curtailment_kwh",
        name="Flex Envelope Curtailment",
        entity_id_suffix="envelope_curtailment_kwh",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_KWH,
        suggested_display_precision=3,
    ),
)


def create_flattened_entities_flex_report(
    entry, sw_version: str | None, hub_device_id: str | None = None
) -> list[_FlattenedAttributeSensorSubDevice]:
    """One SensorEntity per FLATTENED_ATTRS_FLEX_REPORT row, attached to
    the SAME "Nimbus Flex" sub-device as create_flattened_entities_flex()
    above -- a genuine sibling grouping, not a second device."""
    device_identifier = (DOMAIN, f"{entry.entry_id}_flex")
    return [
        _FlattenedAttributeSensorSubDevice(
            entry,
            sw_version,
            spec,
            device_identifier=device_identifier,
            device_name="Nimbus Flex",
            entity_id_prefix="nimbus_flex",
            hub_device_id=hub_device_id,
        )
        for spec in FLATTENED_ATTRS_FLEX_REPORT
    ]


def dispatch_to_flattened_flex_report(
    entities: list[_FlattenedAttributeSensorSubDevice], attributes: dict
) -> None:
    """Fan out the Flex Report parent's attribute dict to every child.
    See dispatch_to_flattened_quality() above for the full contract."""
    for entity in entities:
        entity.update_from_parent(attributes)


def dispatch_to_flattened_quality(
    entities: list[_FlattenedAttributeSensorSubDevice], attributes: dict
) -> None:
    """Fan out the Quality parent's attribute dict to every child.

    Called by NimbusSolverQualityReportSensor.update_from_solver() AFTER
    it publishes its own state -- same event-loop cycle, same push, no
    queueing or locking (all update_from_parent calls are @callback and
    run synchronously). Missing keys are handled silently by each child's
    own _extract().
    """
    for entity in entities:
        entity.update_from_parent(attributes)


def dispatch_to_flattened_backtest(
    entities: list[_FlattenedAttributeSensorSubDevice], attributes: dict
) -> None:
    """Fan out the Backtest parent's attribute dict to every child. See
    dispatch_to_flattened_quality() above for the full contract."""
    for entity in entities:
        entity.update_from_parent(attributes)


def dispatch_to_flattened_counterfactual(
    entities: list[_FlattenedAttributeSensorSubDevice], attributes: dict
) -> None:
    """Fan out the Counterfactual parent's attribute dict to every
    child. See dispatch_to_flattened_quality() above for the full
    contract."""
    for entity in entities:
        entity.update_from_parent(attributes)


# ===========================================================================
# Family B (2026-08-29, issue #55 follow-up, v0.94.20 CHANGELOG deferred item):
# per-row forecast fields on sensor.nimbus_solver_battery_forecast's `forecast`
# list, restricted to the CURRENT-period row (forecast[0]).
#
# Fanning out the full horizon (361 rows x ~40 fields at 5-min resolution) is
# clearly the wrong shape -- 14,000+ entities per install. The right shape is
# one scalar per column of forecast[0], updated every solve, so a dashboard or
# automation can read "what does the plan say for right now?" as a first-class
# entity without templating into the array.
#
# Same purely-additive fan-out contract as Family A: one FlattenedAttrSpec per
# column, one _FlattenedAttributeSensor per spec, one dispatch call at the end
# of NimbusSolverBatteryForecastSensor.update_from_solver() that slices
# forecast[0] out of the parent's attributes and hands it to
# dispatch_to_flattened_current().
#
# Deliberately excluded from FLATTENED_ATTRS_CURRENT below (readers who want
# these still find them on the parent's `forecast[0]` attribute; adding scalar
# sensors is a follow-up when downstream demand is clear):
#   - time              (reflected by each child's own last_updated stamp)
#   - hours             (period-duration config echo, always 0.0833)
#   - battery_kw_after_efficiency (derived echo of battery_kw)
#   - import_price_raw / export_price_raw (redundant with the risk-adjusted
#     import_price/export_price; parent keeps the raw copies)
#   - dispatch_source_a_label / _pct / _b_label / _b_pct (structural pair-of-
#     pairs; better read together as attributes than flattened into 4 separate
#     sensors)
#   - flow_price_* (7 dual/shadow price columns; already available on the
#     parent for anyone building an economic-analysis dashboard)
# ---------------------------------------------------------------------------


FLATTENED_ATTRS_CURRENT: tuple[FlattenedAttrSpec, ...] = (
    # --- Battery + SoC (primary) --------------------------------------------
    FlattenedAttrSpec(
        source_key="battery_kw",
        name="Solver Current Battery Power",
        entity_id_suffix="current_battery_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="soc_pct",
        name="Solver Current SoC",
        entity_id_suffix="current_soc_pct",
        entity_category=None,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_PERCENT,
        suggested_display_precision=1,
    ),
    FlattenedAttrSpec(
        source_key="dispatch_direction",
        name="Solver Current Dispatch Direction",
        entity_id_suffix="current_dispatch_direction",
        entity_category=None,
        device_class=None,
        state_class=None,  # string state (charge/discharge/idle)
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    FlattenedAttrSpec(
        # nimbus #1654: period 0's "hold" flag (battery idle, grid flowing),
        # for a dispatcher to choose preserve over self-consume.
        source_key="dispatch_hold",
        name="Solver Current Dispatch Hold",
        entity_id_suffix="current_dispatch_hold",
        entity_category=None,
        device_class=None,
        state_class=None,  # string state (True/False)
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    FlattenedAttrSpec(
        # nimbus #2066: period 0's "charge from solar only" flag, for a
        # dispatcher to self-consume rather than force the charge.
        source_key="dispatch_solar_charge",
        name="Solver Current Dispatch Solar Charge",
        entity_id_suffix="current_dispatch_solar_charge",
        entity_category=None,
        device_class=None,
        state_class=None,  # string state (True/False)
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    FlattenedAttrSpec(
        # Mark Purcell, 6 Dec 2026: period 0's site mode, export / import /
        # hold / self_consume (solver_shared.dispatch_mode()).
        source_key="dispatch_mode",
        name="Solver Current Dispatch Mode",
        entity_id_suffix="current_dispatch_mode",
        entity_category=None,
        device_class=None,
        state_class=None,  # string state
        unit_of_measurement=None,
        suggested_display_precision=None,
    ),
    # --- Grid flows (primary) -----------------------------------------------
    FlattenedAttrSpec(
        source_key="grid_import_kw",
        name="Solver Current Grid Import",
        entity_id_suffix="current_grid_import_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="grid_export_kw",
        name="Solver Current Grid Export",
        entity_id_suffix="current_grid_export_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="export_bonus_kw",
        name="Solver Current Export Bonus Flow",
        entity_id_suffix="current_export_bonus_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    # --- Prices (primary) ---------------------------------------------------
    FlattenedAttrSpec(
        source_key="import_price",
        name="Solver Current Import Price",
        entity_id_suffix="current_import_price",
        detailed_forecast_of="import_price",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="export_price",
        name="Solver Current Export Price",
        entity_id_suffix="current_export_price",
        detailed_forecast_of="export_price",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="bonus_price",
        name="Solver Current Bonus Price",
        entity_id_suffix="current_bonus_price",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    # --- House context (primary) --------------------------------------------
    FlattenedAttrSpec(
        source_key="load_kw",
        name="Solver Current Load",
        entity_id_suffix="current_load_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="solar_kw",
        name="Solver Current Solar",
        entity_id_suffix="current_solar_kw",
        entity_category=None,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    # --- Net cost (primary) -------------------------------------------------
    FlattenedAttrSpec(
        source_key="net_cost",
        name="Solver Current Net Cost",
        entity_id_suffix="current_net_cost",
        entity_category=None,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=4,
    ),
    # --- Flow decomposition (diagnostic) -- from v0.94.15/17 (issue #264) ---
    FlattenedAttrSpec(
        source_key="flow_pv_to_load_kw",
        name="Solver Current Flow PV to Load",
        entity_id_suffix="current_flow_pv_to_load_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_pv_to_battery_kw",
        name="Solver Current Flow PV to Battery",
        entity_id_suffix="current_flow_pv_to_battery_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_pv_to_grid_kw",
        name="Solver Current Flow PV to Grid",
        entity_id_suffix="current_flow_pv_to_grid_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_battery_to_load_kw",
        name="Solver Current Flow Battery to Load",
        entity_id_suffix="current_flow_battery_to_load_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_battery_to_grid_kw",
        name="Solver Current Flow Battery to Grid",
        entity_id_suffix="current_flow_battery_to_grid_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_grid_to_load_kw",
        name="Solver Current Flow Grid to Load",
        entity_id_suffix="current_flow_grid_to_load_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_grid_to_battery_kw",
        name="Solver Current Flow Grid to Battery",
        entity_id_suffix="current_flow_grid_to_battery_kw",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=3,
    ),
    FlattenedAttrSpec(
        source_key="flow_battery_cost_basis",
        name="Solver Current Battery Cost Basis",
        entity_id_suffix="current_flow_battery_cost_basis",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY_PER_KWH,
        suggested_display_precision=4,
    ),
    # --- Savings decomposition (diagnostic) -- from v0.94.17 (issue #264) ---
    FlattenedAttrSpec(
        source_key="savings_pv",
        name="Solver Current Savings PV",
        entity_id_suffix="current_savings_pv",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="savings_battery",
        name="Solver Current Savings Battery",
        entity_id_suffix="current_savings_battery",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="savings_combined",
        name="Solver Current Savings Combined",
        entity_id_suffix="current_savings_combined",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=4,
    ),
    FlattenedAttrSpec(
        source_key="savings_interaction",
        name="Solver Current Savings Interaction",
        entity_id_suffix="current_savings_interaction",
        entity_category=EntityCategory.DIAGNOSTIC,
        # HA core requires state_class='total' for MONETARY -- MEASUREMENT
        # is invalid. This is a per-current-period point-in-time value
        # (re-read from the live forecast row every dispatch tick, not a
        # cumulative meter) -- MEASUREMENT is semantically correct, so
        # device_class is dropped instead (issue #283).
        device_class=None,
        state_class=SensorStateClass.MEASUREMENT,
        unit_of_measurement=_CURRENCY,
        suggested_display_precision=4,
    ),
)


def create_flattened_entities_current(
    entry, sw_version: str | None
) -> list[_FlattenedAttributeSensor]:
    """One SensorEntity per FLATTENED_ATTRS_CURRENT row, all attached to
    the Nimbus hub device (matching Family A's own hub-device attachment).

    Called once by sensor.py's async_setup_entry, in the same "one per
    hub" position as create_flattened_entities() above.
    """
    return [
        _FlattenedAttributeSensor(entry, sw_version, spec)
        for spec in FLATTENED_ATTRS_CURRENT
    ]


def dispatch_to_flattened_current(
    entities: list[_FlattenedAttributeSensor], attributes: dict
) -> None:
    """Fan out the CURRENT-period forecast row (forecast[0]) to every
    Family-B flattened child.

    Called by NimbusSolverBatteryForecastSensor.update_from_solver() AFTER
    dispatch_to_flattened() has fanned out the top-level scalars. Slices
    forecast[0] out of the parent's own attributes and hands that single
    row's dict to each child's update_from_parent().

    Silently no-ops when the parent hasn't published a forecast list yet
    or the list is empty -- e.g. a solve that failed with `status !=
    OPTIMAL` and returned an empty plan. Each child then keeps its
    previous value; the same 5-minute staleness contract on
    _FlattenedAttributeSensor takes them to `unavailable` if the parent
    stops publishing entirely.
    """
    forecast = attributes.get("forecast")
    if not isinstance(forecast, list) or not forecast:
        return
    current_row = forecast[0]
    if not isinstance(current_row, dict):
        return
    for entity in entities:
        # nimbus #1657: the whole plan too, for detailedForecast.
        entity.update_from_parent(current_row, parent_attributes=attributes)
