"""Sensor platform for Nimbus.

One SensorEntity per "load" or "power_signal" subentry (not per config
entry -- the hub entry can own many of either): native_value is the
current predicted power (kW), and the `forecast` attribute is a list of
{"time": ..., "value": ...} points -- a generic, self-describing shape,
not tied to any specific downstream consumer.

Each entity is added with config_subentry_id set, which is what makes each
load/signal show up as its own separate device in the HA UI -- e.g. HWS L1,
HWS L3, Pool, and (2026-08-15) Battery/Solar/Grid all independently
visible (and independently able to show `unavailable` if that one's data
goes bad), not folded into one combined device.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from . import (
    done_condition,
    forecast_stats,
    health,
    help_tab,
    known_sources,
    load_run_state,
    nem_region,
    participant_live,
    sensor_battery_soc,
    sensor_discovery,
    sensor_flattened,
    sensor_stochastic,
    settings_history,
    site_limit,
)
from .const import (
    ATTR_FORECAST,
    ATTR_FORECAST_ORIGIN,
    ATTR_FORECAST_READINESS,
    ATTR_MASE_SCALE_POINTS,
    ATTR_MODE,
    ATTR_MODEL_AGE_DAYS,
    ATTR_MODEL_TRAINED_AT,
    ATTR_RESAMPLE_MINUTES,
    ATTR_RETRAIN_FAILING_SINCE,
    ATTR_SIGNAL_ROLE,
    ATTR_SOURCE_SENSOR,
    ATTR_SUBENTRY_TYPE,
    ATTR_TRAINING_POINTS,
    ATTR_TRAINING_SPAN_DAYS,
    ATTR_VALIDATION_MAE,
    ATTR_VALIDATION_MASE,
    ATTR_VALIDATION_RECURSIVE_MAE,
    ATTR_VALIDATION_RECURSIVE_MAE_BY_HORIZON,
    CONF_BATTERY_PARTICIPANT_CAPACITY_KWH,
    CONF_BATTERY_PARTICIPANT_CHARGER_METERING,
    CONF_BATTERY_PARTICIPANT_NAME,
    CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE,
    CONF_BATTERY_PARTICIPANT_POWER_SENSOR,
    CONF_BATTERY_PARTICIPANT_SHARED_CHARGER_GROUP,
    CONF_BATTERY_PARTICIPANT_SOC_SENSOR,
    CONF_BATTERY_SENSOR,
    CONF_BATTERY_TOWER_POWER_SOURCE,
    CONF_BATTERY_TOWER_SOC_SENSOR,
    CONF_BATTERY_TOWER_SOH_SENSOR,
    CONF_BATTERY_TOWER_TEMPERATURE_SENSOR,
    CONF_BATTERY_TOWER_VOLTAGE_SENSOR,
    CONF_CONTROLLABLE_LOAD_CLIMATE_ON_HVAC_MODE,
    CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY,
    CONF_CONTROLLABLE_LOAD_KIND,
    CONF_CONTROLLABLE_LOAD_MAX_ACTIVATIONS_PER_DAY,
    CONF_CONTROLLABLE_LOAD_MIN_HOLD_MINUTES,
    CONF_CONTROLLABLE_LOAD_NAME,
    CONF_CONTROLLABLE_LOAD_POWER_SENSOR,
    CONF_DEFERRABLE_DONE_ENTITY,
    CONF_DEFERRABLE_DONE_WHEN,
    CONF_DEFERRABLE_MAX_POWER_KW,
    CONF_GRID_SENSOR,
    CONF_HOUSEHOLD_MODE,
    CONF_LOAD_SENSOR,
    CONF_PART_OF,
    CONF_POWER_SOURCE_BATTERY_SENSOR,
    CONF_POWER_SOURCE_DC_SENSOR,
    CONF_POWER_SOURCE_NAME,
    CONF_PV_STRING_ENTITY,
    CONF_PV_STRING_LABEL,
    CONF_PV_STRING_POWER_SOURCE,
    CONF_SIGNAL_ROLE,
    CONF_SITE_POSTCODE,
    CONF_SOLAR_CURTAILMENT_SENSOR,
    CONF_SOLVE_ON_PRICE_CHANGE,
    CONF_SOLVE_ON_PRICE_CHANGE_DEBOUNCE_S,
    CONF_SOLVER_AEMO_FORECAST_SENSOR,
    CONF_SOLVER_AEMO_P5MIN_DISAGREEMENT_THRESHOLD_DOLLARS,
    CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
    CONF_SOLVER_BATTERY_CAPACITY_KWH,
    CONF_SOLVER_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    CONF_SOLVER_BATTERY_MAX_SOC_PERCENT,
    CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
    CONF_SOLVER_BATTERY_NEED_CONTINGENCY_PERCENT,
    CONF_SOLVER_BATTERY_NEED_PREMIUM,
    CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
    CONF_SOLVER_BATTERY_POWER_SENSOR,
    CONF_SOLVER_BATTERY_RESERVE_END_HOUR,
    CONF_SOLVER_BATTERY_RESERVE_HOURLY_COST,
    CONF_SOLVER_BATTERY_RESERVE_PERCENT,
    CONF_SOLVER_BATTERY_RESERVE_RELEASE_PRICE,
    CONF_SOLVER_BATTERY_RESERVE_START_HOUR,
    CONF_SOLVER_BATTERY_SELL_MARGIN,
    CONF_SOLVER_BATTERY_SOC_SENSOR,
    CONF_SOLVER_BATTERY_SOH_PERCENT,
    CONF_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
    CONF_SOLVER_CHARGE_BY_HOUR,
    CONF_SOLVER_CHARGE_BY_PERCENT,
    CONF_SOLVER_CHARGE_COST,
    CONF_SOLVER_CHARGE_POWER_AT_FULL_PERCENT,
    CONF_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
    CONF_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
    CONF_SOLVER_CHARGE_TAPER_START_PERCENT,
    CONF_SOLVER_CURTAILMENT_CONTROL,
    CONF_SOLVER_DEGRADATION_COST_PER_KWH,
    CONF_SOLVER_DISCHARGE_COST,
    CONF_SOLVER_DISPATCH_ARM_SWITCH,
    CONF_SOLVER_DISPATCH_MODE_SELECT,
    CONF_SOLVER_EFFICIENCY_PERCENT,
    CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY,
    CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY,
    CONF_SOLVER_EXPORT_FLOOR_PRICE,
    CONF_SOLVER_EXPORT_PRICE_RISK_AVERSION,
    CONF_SOLVER_EXPORT_PRICE_SENSOR,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_3,
    CONF_SOLVER_FIXED_DAILY_CHARGE,
    CONF_SOLVER_FLAT_FEE_RATE,
    CONF_SOLVER_FLEX_SIGNALS_ENABLED,
    CONF_SOLVER_GRID_MAX_EXPORT_KW,
    CONF_SOLVER_GRID_MAX_IMPORT_KW,
    CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    CONF_SOLVER_IMPORT_PRICE_RISK_AVERSION,
    CONF_SOLVER_IMPORT_PRICE_SENSOR,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_3,
    CONF_SOLVER_INTRAPLAN_SMOOTHNESS_WEIGHT_KW,
    CONF_SOLVER_INVERTER_SELF_CONSUMPTION_KW,
    CONF_SOLVER_LOAD_FORECAST_ENTITIES,
    CONF_SOLVER_LOAD_FORECAST_SENSOR,
    CONF_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
    CONF_SOLVER_MAX_CHARGE_KW,
    CONF_SOLVER_MAX_DISCHARGE_KW,
    CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY,
    CONF_SOLVER_NETWORK_FEE_1_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_1_RATE,
    CONF_SOLVER_NETWORK_FEE_1_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_2_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_2_RATE,
    CONF_SOLVER_NETWORK_FEE_2_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_3_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_3_RATE,
    CONF_SOLVER_NETWORK_FEE_3_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_DEFAULT_RATE,
    CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
    CONF_SOLVER_OFFER_CURVE_ENABLED,
    CONF_SOLVER_P2P_BLOCK_1_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_1_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_1_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_2_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_2_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_2_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_3_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_3_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_3_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_LEAD_TIME_MINUTES,
    CONF_SOLVER_P2P_BONUS_PRICE,
    CONF_SOLVER_P2P_BONUS_VOLUME_KWH,
    CONF_SOLVER_P2P_EXPORT_BIAS_KW,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
    CONF_SOLVER_P5MIN_FALSE_SPIKE_THRESHOLD_MWH,
    CONF_SOLVER_PERIOD0_HYSTERESIS,
    CONF_SOLVER_POST_WINDOW_SELF_CONSUME_HOURS,
    CONF_SOLVER_PRICE_COMPARISON_SENSORS,
    CONF_SOLVER_PRICE_CONSOLIDATION_LIVE,
    CONF_SOLVER_PRICE_EVENT_SENSOR,
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
    CONF_SOLVER_PRICE_LEARNING_DAYS,
    CONF_SOLVER_PRICE_LEARNING_ENABLED,
    CONF_SOLVER_PRICE_LEARNING_LIVE,
    CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY,
    CONF_SOLVER_PRICE_SPIKE_DISCHARGE_KW,
    CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
    CONF_SOLVER_PRICE_SPIKE_THRESHOLD,
    CONF_SOLVER_PROXIMAL_WEIGHT_KW,
    CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
    CONF_SOLVER_RISK_AVERSION,
    CONF_SOLVER_SALVAGE_VALUE,
    CONF_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
    CONF_SOLVER_SITE_IMPORT_LIMIT_KW,
    CONF_SOLVER_SOC_DISCREPANCY_MAX_THRESHOLD_PCT,
    CONF_SOLVER_SOC_DISCREPANCY_MEAN_THRESHOLD_PCT,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_2,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_3,
    CONF_SOLVER_SOLAR_POWER_SENSOR,
    CONF_SOLVER_SOLAR_RUNNING_LOW_CONFIRM_MINUTES,
    CONF_SOLVER_SOLAR_RUNNING_LOW_MIN_P50_KW,
    CONF_SOLVER_SOLAR_RUNNING_LOW_OFF_PERCENT,
    CONF_SOLVER_SOLAR_RUNNING_LOW_ON_PERCENT,
    CONF_SOLVER_STOCHASTIC_DISPATCH,
    CONF_SOLVER_STOCHASTIC_DRIVE_BUDGET_SECONDS,
    CONF_SOLVER_STOCHASTIC_SHADOW_INTERVAL_MINUTES,
    CONF_SOLVER_STOCHASTIC_STAGE1_MINUTES,
    CONF_SOLVER_STOCHASTIC_TAIL_WEIGHT,
    CONF_SOLVER_WEATHER_FORECAST_SENSOR,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_SWITCHBOARD_BATTERY_CHARGE_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_DISCHARGE_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_POWER_SENSOR,
    CONF_SWITCHBOARD_EXPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_EXPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_GRID_METER_SENSOR,
    CONF_SWITCHBOARD_HOUSE_LOAD_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_IMPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_IMPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_SOLAR_ENERGY_DAILY_SENSOR,
    DEFAULT_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    DOMAIN,
    PARTICIPANT_CHARGER_METERING_INSIDE,
    SIGNAL_ROLE_HUMIDITY,
    SIGNAL_ROLE_OTHER,
    SIGNAL_ROLE_TEMPERATURE,
    SUBENTRY_TYPE_BATTERY_PARTICIPANT,
    SUBENTRY_TYPE_BATTERY_TOWER,
    SUBENTRY_TYPE_CONTROLLABLE_LOAD,
    SUBENTRY_TYPE_LOAD,
    SUBENTRY_TYPE_POWER_SOURCE,
    SUBENTRY_TYPE_PV_STRING,
    SUBENTRY_TYPE_SIGNAL,
)
from .coordinator import NimbusConfigEntry, NimbusCoordinator
from .load_run_state_coordinator import NimbusLoadRunStateCoordinator
from .power_units import power_to_kw


def _is_vehicle(data: dict) -> bool:
    """#2140 (Mark Purcell: "do both"): a participant's explicit "Report as"
    wins either way; on `auto` it is a vehicle when a departure hour or a
    trip calendar is set (purcell-lab nimbus-issues#36: or a session or
    charger-car entity). One rule, participant_live.is_car()."""
    return participant_live.is_car(data)


# All real fields a topology-metadata subentry can carry, keyed by its
# own subentry_type -- see NimbusTopologyConfigSensor's own docstring
# for why these need bridging out to a plain sensor the same way the
# Solver's own hub-level options do (config_entries.subentries is not
# exposed via HA's plain REST API either, same root constraint).
_POWER_SOURCE_KEYS = (
    CONF_POWER_SOURCE_NAME,
    CONF_POWER_SOURCE_BATTERY_SENSOR,
    CONF_POWER_SOURCE_DC_SENSOR,
)
_PV_STRING_KEYS = (
    CONF_PV_STRING_ENTITY,
    CONF_PV_STRING_LABEL,
    CONF_PV_STRING_POWER_SOURCE,
)
_BATTERY_TOWER_KEYS = (
    CONF_BATTERY_TOWER_SOC_SENSOR,
    CONF_BATTERY_TOWER_SOH_SENSOR,
    CONF_BATTERY_TOWER_VOLTAGE_SENSOR,
    CONF_BATTERY_TOWER_TEMPERATURE_SENSOR,
    CONF_BATTERY_TOWER_POWER_SOURCE,
)
_SWITCHBOARD_KEYS = (
    CONF_SWITCHBOARD_GRID_METER_SENSOR,
    CONF_SWITCHBOARD_IMPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_EXPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_BATTERY_POWER_SENSOR,
    CONF_SWITCHBOARD_IMPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_EXPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_HOUSE_LOAD_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_SOLAR_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_CHARGE_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_DISCHARGE_DAILY_SENSOR,
)

# All real work (the retrain/inference cycle) happens once per coordinator,
# already serialized by its own async_track_time_change/interval scheduling
# -- entity updates here are just reading already-computed coordinator.data,
# so there's no hub call to protect by limiting concurrency.
PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

_FORECASTABLE_SUBENTRY_TYPES = (SUBENTRY_TYPE_LOAD, SUBENTRY_TYPE_SIGNAL)

# The full set of Solver settings NimbusSolverConfigSensor exposes, below.
# Required ones (state == "configured" needs every one of these to have a
# real value) vs. the full set (everything, required + optional, published
# as attributes either way).
_SOLVER_REQUIRED_KEYS = (
    CONF_SOLVER_BATTERY_CAPACITY_KWH,
    CONF_SOLVER_BATTERY_SOC_SENSOR,
    CONF_SOLVER_MAX_CHARGE_KW,
    CONF_SOLVER_MAX_DISCHARGE_KW,
    CONF_SOLVER_GRID_MAX_IMPORT_KW,
    CONF_SOLVER_GRID_MAX_EXPORT_KW,
    CONF_SOLVER_IMPORT_PRICE_SENSOR,
    CONF_SOLVER_EXPORT_PRICE_SENSOR,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR,
    CONF_SOLVER_LOAD_FORECAST_SENSOR,
)
_SOLVER_ALL_KEYS = _SOLVER_REQUIRED_KEYS + (
    # nimbus #2257: the site import limit and the grid meter's sign.
    CONF_SOLVER_SITE_IMPORT_LIMIT_KW,
    CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_2,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_3,
    # Same exact bug class as the SOLAR_FORECAST_SENSOR_2/_3 note directly
    # below this line (2026-08-25, direct household ask: "u also are
    # missing my blended price forecasts... in case we can feed it more
    # than one... e.g. aemo... and amber") -- added to
    # _SOLVER_WIZARD_SCHEMA_KEYS and genuinely saved into entry.options,
    # but this bridge sensor must ALSO expose them or
    # fetch_solver_config() never sees them. Caught immediately by this
    # file's own guard (now tests/v2/entities/test_solver_config_sensor.py)
    # before it ever shipped.
    CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_3,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_3,
    # Real bug found live (2026-08-23): both added to _SOLVER_WIZARD_
    # SCHEMA_KEYS (flows/hub_options.py) and genuinely saved into
    # entry.options by the wizard, but never added HERE -- meaning this
    # bridge sensor never exposed them at all, so
    # nimbus_solver_forecast_writer.py's fetch_solver_config() (which
    # reads config ONLY through this sensor's own attributes, never
    # entry.options directly -- see that function's own docstring for
    # why) could never see them regardless of how many times the wizard
    # was resubmitted. The real, saved value in entry.options was never
    # the problem; this sensor silently omitting it from what it exposes
    # was.
    CONF_SOLVER_LOAD_FORECAST_ENTITIES,
    # 2026-08-24, nimbus #125: same exact class of bug as the 2026-08-23
    # note directly above this block (SOLAR_FORECAST_SENSOR_2/_3) --
    # saved into entry.options by the wizard's own solver_battery step,
    # but not exposed here means fetch_solver_config() (this bridge
    # sensor's own only real consumer) can never see it either. Caught
    # by this file's own real guard (now tests/v2/entities/
    # test_solver_config_sensor.py), which
    # exists specifically to catch this exact class of mistake.
    CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY,
    # Household, 21 Nov 2026: the dispatch helpers the generated Control
    # Panel card adopts (nimbus-dispatch-card-v4.js, _adoptSolverSensors).
    CONF_SOLVER_DISPATCH_ARM_SWITCH,
    CONF_SOLVER_DISPATCH_MODE_SELECT,
    # The solar forecaster's measured curtailment signal, read by the solve
    # for the planned-against-measured curtailment record only
    # (solver_inputs/curtailment.py); never an input to the plan.
    CONF_SOLAR_CURTAILMENT_SENSOR,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_SOLVER_SOLAR_POWER_SENSOR,
    CONF_SOLVER_WEATHER_FORECAST_SENSOR,
    CONF_SOLVER_BATTERY_POWER_SENSOR,
    CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
    # Real hardcoded-foreign-entity audit (2026-09-02) -- see each
    # field's own comment in const.py. Same "wizard saves it, this
    # bridge sensor must also expose it or fetch_solver_config() can
    # never see it" mistake class this file's own comment right above
    # already warns about.
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
    CONF_SOLVER_AEMO_FORECAST_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
    # nimbus #1786: the site's loss-factor codes.
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
    # nimbus #2133: the site's postcode, for the flex telemetry record.
    CONF_SITE_POSTCODE,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
    # nimbus #1786: exposed like every wizard key; the solve never reads it.
    CONF_SOLVER_PRICE_COMPARISON_SENSORS,
    CONF_SOLVER_INVERTER_SELF_CONSUMPTION_KW,
    CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
    CONF_SOLVER_BATTERY_SOH_PERCENT,
    CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
    CONF_SOLVER_BATTERY_MAX_SOC_PERCENT,
    CONF_SOLVER_EFFICIENCY_PERCENT,
    CONF_SOLVER_CHARGE_COST,
    CONF_SOLVER_DISCHARGE_COST,
    CONF_SOLVER_SALVAGE_VALUE,
    CONF_SOLVER_DEGRADATION_COST_PER_KWH,
    CONF_SOLVER_P2P_BONUS_PRICE,
    CONF_SOLVER_P2P_BONUS_VOLUME_KWH,
    CONF_SOLVER_P2P_BLOCK_1_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_1_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_1_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_2_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_2_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_2_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_3_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_3_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_3_END_HOUR,
    # nimbus issue #565: same live-number-entity resolve path as every
    # other P2P block field above.
    CONF_SOLVER_P2P_BLOCK_LEAD_TIME_MINUTES,
    CONF_SOLVER_P2P_EXPORT_BIAS_KW,
    CONF_SOLVER_NETWORK_FEE_DEFAULT_RATE,
    CONF_SOLVER_NETWORK_FEE_1_RATE,
    CONF_SOLVER_NETWORK_FEE_1_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_1_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_2_RATE,
    CONF_SOLVER_NETWORK_FEE_2_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_2_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_3_RATE,
    CONF_SOLVER_NETWORK_FEE_3_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_3_END_HOUR,
    CONF_SOLVER_FLAT_FEE_RATE,
    CONF_SOLVER_RISK_AVERSION,
    CONF_SOLVER_IMPORT_PRICE_RISK_AVERSION,
    CONF_SOLVER_EXPORT_PRICE_RISK_AVERSION,
    # nimbus issue #538: same "wizard/number entity saves it, this bridge
    # sensor must also expose it" requirement as every field above --
    # caught here directly this time, not left for the next audit.
    CONF_SOLVER_SOC_DISCREPANCY_MAX_THRESHOLD_PCT,
    CONF_SOLVER_SOC_DISCREPANCY_MEAN_THRESHOLD_PCT,
    # nimbus issue #538's own new regression test (test_sensor_solver_
    # config_keys.py) caught these two as a REAL, PRE-EXISTING, live bug
    # while auditing this exact class of mistake for the fields directly
    # above: both are real number.nimbus_solver_* entities (number.py's
    # own _DESCRIPTIONS) but were missing from this tuple AND from
    # _SOLVER_NUMBER_ENTITY_KEYS below entirely -- fetch_solver_config()
    # (the writer's only channel to read config) could never see either
    # field's real value at all, live-edited or not. Concretely: any
    # household adjusting "Fixed Daily Charge" or "Post-Window Self-
    # Consume Hours" from the dashboard had ZERO effect on the actual
    # solve -- solver_writer.py's own _cfg_num() calls for both
    # (fixed_daily_charge default 1.95, post_window_self_consume_hours
    # default 4) silently fell back to their hardcoded defaults on every
    # single cycle, forever, regardless of what the entity showed.
    CONF_SOLVER_FIXED_DAILY_CHARGE,
    CONF_SOLVER_POST_WINDOW_SELF_CONSUME_HOURS,
    # Real household finding (2026-09-08, NUC1's own first day of live
    # dispatch): network.py's own intra-plan-smoothness/cross-solve-
    # proximal degeneracy guards existed already but were always passed
    # network.py's own hardcoded DEFAULT_SMOOTHNESS_WEIGHT_KW/
    # DEFAULT_PROXIMAL_WEIGHT_KW constants -- no household could ever see
    # or tune either one. See number.py's own comment on these two
    # fields for the full mechanism.
    CONF_SOLVER_INTRAPLAN_SMOOTHNESS_WEIGHT_KW,
    CONF_SOLVER_PROXIMAL_WEIGHT_KW,
    # nimbus issue #494: same "wizard/switch entity saves it, this bridge
    # sensor must also expose it" requirement as every field above --
    # resolved via _SOLVER_SWITCH_ENTITY_KEYS (see that tuple's own
    # comment) rather than entry.options directly.
    CONF_SOLVER_OFFER_CURVE_ENABLED,
    # nimbus issue #496 (Signals 7/7 of #489): the exact same "must be
    # exposed here too or fetch_solver_config() never sees it" gap this
    # tuple's own comments keep warning about -- found live, 2026-09-14,
    # right after devhub deployment: switch.nimbus_solver_flex_signals_
    # enabled flipped on, three solves completed, sensor.nimbus_flex_
    # signals stayed "unknown" the whole time. Confirmed via direct read:
    # sensor.nimbus_solver_config's own attributes had solver_offer_curve_
    # enabled and solver_calibrated_objective_enabled but NOT this key --
    # solver_writer.py's compute_signals=flex_signals_enabled was silently
    # always False regardless of the switch's real live state. Resolved
    # via _SOLVER_SWITCH_ENTITY_KEYS, same mechanism as every switch above.
    CONF_SOLVER_FLEX_SIGNALS_ENABLED,
    # nimbus issue #1259: the index-0-vs-index-1 solar disagreement
    # measurement switch -- exposed here for exactly the reason the
    # comment above records, so cfg.get("solver_nowcast_measurement_
    # enabled") can ever see a household's real toggle state.
    CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
    # Curtailment step 2: solver_plan reads it off cfg each solve.
    CONF_SOLVER_CURTAILMENT_CONTROL,
    # nimbus issue #1357: the daily quality report reads this off cfg each
    # time it scores a window, so it has to appear here for the same reason
    # the two comments above record -- without it the switch is a silent
    # no-op and the oracle never sees a Controllable Load.
    CONF_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
    # nimbus #1786: solver_writer reads this off cfg every solve to decide
    # whether the consolidated price replaces the scheduling prices.
    CONF_SOLVER_PRICE_CONSOLIDATION_LIVE,
    CONF_SOLVER_PRICE_LEARNING_ENABLED,
    CONF_SOLVER_PRICE_LEARNING_LIVE,
    # nimbus #1797: solver_plan reads this off cfg every solve to decide
    # whether the stochastic plan drives dispatch or runs in shadow.
    CONF_SOLVER_STOCHASTIC_DISPATCH,
    # nimbus issue #567: the two live number.py fields resolve via
    # _SOLVER_NUMBER_ENTITY_KEYS, the switch via _SOLVER_SWITCH_ENTITY_
    # KEYS (see each tuple's own comment) -- the alert-entity POINTER
    # stays wizard-only, resolved from entry.options directly like every
    # other entity-pointer field.
    CONF_SOLVER_PRICE_SPIKE_THRESHOLD,
    CONF_SOLVER_PRICE_SPIKE_DISCHARGE_KW,
    CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
    CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY,
    # nimbus issue #1213: the same bug class every comment in this
    # tuple already warns about, and it bit again. Saveable by the
    # wizard's own solver_grid step and NOT exposed here means
    # fetch_solver_config() -- the writer's only channel for reading
    # config -- can never see it, so the whole price-event feature
    # would have been inert on a real install however many times the
    # wizard was submitted. Caught by the key guard (now tests/v2/entities/test_solver_config_sensor.py)
    # before it shipped, exactly as the notes above say it was for the
    # price and envelope fields.
    CONF_SOLVER_PRICE_EVENT_SENSOR,
    # nimbus issue #493 (Signals 4/7 of #489, item 1): same exact bug
    # class every comment in this tuple already warns about -- saved into
    # entry.options by the wizard's own solver_grid step, but not exposed
    # here means fetch_solver_config() (this bridge sensor's own only
    # real consumer) can never see it. Caught by this file's own real
    # key guard (now tests/v2/entities/test_solver_config_sensor.py) before
    # it ever shipped.
    CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY,
    CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY,
    # nimbus issue #692: a genuine number.py entity from the start (see
    # this file's own _SOLVER_NUMBER_ENTITY_KEYS comment below), same
    # "must be exposed here too or fetch_solver_config() never sees it"
    # requirement as every field above.
    CONF_SOLVER_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    # nimbus issue #696: same real gap, same fix, for the new
    # CalibratedOptions default-on switch -- resolved via
    # _SOLVER_SWITCH_ENTITY_KEYS (see that tuple's own comment).
    CONF_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
    CONF_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
    CONF_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
    # nimbus issue #452: a genuine number.py entity from the start (see
    # this file's own _SOLVER_NUMBER_ENTITY_KEYS comment below), same
    # "must be exposed here too or fetch_solver_config() never sees it"
    # requirement as every field above -- caught by this file's own real
    # key guard (now tests/v2/entities/test_solver_config_sensor.py) before
    # it ever shipped.
    CONF_SOLVER_AEMO_P5MIN_DISAGREEMENT_THRESHOLD_DOLLARS,
    CONF_SOLVER_P5MIN_FALSE_SPIKE_THRESHOLD_MWH,
    CONF_SOLVER_STOCHASTIC_STAGE1_MINUTES,
    CONF_SOLVER_STOCHASTIC_TAIL_WEIGHT,
    CONF_SOLVER_STOCHASTIC_DRIVE_BUDGET_SECONDS,
    CONF_SOLVER_STOCHASTIC_SHADOW_INTERVAL_MINUTES,
    # nimbus #1654/#1695: the soft reserve. In _SOLVER_NUMBER_ENTITY_KEYS /
    # _SOLVER_TIME_ENTITY_KEYS but never added here, so fetch_solver_config()
    # never saw them and the reserve was off on every install whatever the
    # dashboard said (reference household, 11 Oct 2026: 5% from 00:00 to
    # 05:30 set, and the plan still sold to 2.8% at 05:00).
    CONF_SOLVER_BATTERY_RESERVE_PERCENT,
    CONF_SOLVER_BATTERY_RESERVE_RELEASE_PRICE,
    CONF_SOLVER_BATTERY_RESERVE_HOURLY_COST,
    CONF_SOLVER_PRICE_LEARNING_DAYS,
    # nimbus issue #2651: the overnight need's two numbers.
    CONF_SOLVER_BATTERY_NEED_PREMIUM,
    CONF_SOLVER_BATTERY_NEED_CONTINGENCY_PERCENT,
    CONF_SOLVER_PERIOD0_HYSTERESIS,
    CONF_SOLVER_EXPORT_FLOOR_PRICE,
    CONF_SOLVER_BATTERY_SELL_MARGIN,
    # Household, 12 Oct 2026: the charge taper (see const.py).
    CONF_SOLVER_CHARGE_TAPER_START_PERCENT,
    CONF_SOLVER_CHARGE_POWER_AT_FULL_PERCENT,
    CONF_SOLVER_BATTERY_RESERVE_START_HOUR,
    # Household, 14 Oct 2026: "Charge By" / "Charge To" (see const.py).
    CONF_SOLVER_CHARGE_BY_HOUR,
    CONF_SOLVER_CHARGE_BY_PERCENT,
    CONF_SOLVER_BATTERY_RESERVE_END_HOUR,
    # nimbus issue #1784: the solar running-low gate's four numbers.
    CONF_SOLVER_SOLAR_RUNNING_LOW_MIN_P50_KW,
    CONF_SOLVER_SOLAR_RUNNING_LOW_ON_PERCENT,
    CONF_SOLVER_SOLAR_RUNNING_LOW_OFF_PERCENT,
    CONF_SOLVER_SOLAR_RUNNING_LOW_CONFIRM_MINUTES,
    # nimbus issue #485: the household mode must be exposed here too,
    # or fetch_solver_config() never sees it and the solve-time resolver
    # has nothing to read -- the exact silent-no-op bug v0.94.283 shipped
    # (#837) when a new switch was added to switch.py but not to these
    # tables. Resolved live via _SOLVER_SELECT_ENTITY_KEYS below.
    CONF_HOUSEHOLD_MODE,
    # nimbus issue #937 item 4: the load-forecast-source policy, same exact
    # requirement -- a select entity that is not exposed here is one
    # fetch_solver_config() can never see, so build_load_arrays() would read
    # None and the whole feature would be inert however the household set the
    # entity. That is the #837 silent-no-op verbatim, and it is the reason this
    # tuple's own comments keep warning about it. Resolved live via
    # _SOLVER_SELECT_ENTITY_KEYS below.
    CONF_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
)
# 2026-08-20: these 14 plain-numeric fields moved off entry.options entirely
# -- they're now LIVE, dashboard-editable number.nimbus_solver_* entities
# (number.py), so a household can tune discharge cost/salvage/grid limits
# the same way they already tune everything else on a dashboard, instead of
# re-opening the config-flow wizard every time. See number.py's own module
# docstring for the full "why not just write these back into entry.options"
# reasoning (avoids a full hub reload on every dashboard tweak). The 5
# entity-pointer fields (SoC/price/forecast sensors) are genuinely one-time
# "which entity is this" setup choices, not something anyone would slide on
# a dashboard -- those stay wizard-only, sourced from entry.options exactly
# as before.
_SOLVER_NUMBER_ENTITY_KEYS = (
    # nimbus #2257: read at dispatch (sensor.nimbus_battery_allowed_charge_kw),
    # exposed here like every Solver number.
    CONF_SOLVER_SITE_IMPORT_LIMIT_KW,
    CONF_SOLVER_BATTERY_CAPACITY_KWH,
    CONF_SOLVER_BATTERY_SOH_PERCENT,
    CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
    CONF_SOLVER_BATTERY_MAX_SOC_PERCENT,
    CONF_SOLVER_MAX_CHARGE_KW,
    CONF_SOLVER_MAX_DISCHARGE_KW,
    CONF_SOLVER_EFFICIENCY_PERCENT,
    CONF_SOLVER_GRID_MAX_IMPORT_KW,
    CONF_SOLVER_GRID_MAX_EXPORT_KW,
    CONF_SOLVER_CHARGE_COST,
    CONF_SOLVER_DISCHARGE_COST,
    CONF_SOLVER_SALVAGE_VALUE,
    CONF_SOLVER_DEGRADATION_COST_PER_KWH,
    CONF_SOLVER_INVERTER_SELF_CONSUMPTION_KW,
    CONF_SOLVER_P2P_BONUS_PRICE,
    CONF_SOLVER_P2P_BONUS_VOLUME_KWH,
    CONF_SOLVER_P2P_BLOCK_1_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_2_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_3_RATE_KW,
    # nimbus issue #565: same live-number-entity resolve path as every
    # other P2P block field above.
    CONF_SOLVER_P2P_BLOCK_LEAD_TIME_MINUTES,
    CONF_SOLVER_P2P_EXPORT_BIAS_KW,
    CONF_SOLVER_NETWORK_FEE_DEFAULT_RATE,
    CONF_SOLVER_NETWORK_FEE_1_RATE,
    CONF_SOLVER_NETWORK_FEE_1_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_1_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_2_RATE,
    CONF_SOLVER_NETWORK_FEE_2_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_2_END_HOUR,
    CONF_SOLVER_NETWORK_FEE_3_RATE,
    CONF_SOLVER_NETWORK_FEE_3_START_HOUR,
    CONF_SOLVER_NETWORK_FEE_3_END_HOUR,
    CONF_SOLVER_FLAT_FEE_RATE,
    CONF_SOLVER_RISK_AVERSION,
    CONF_SOLVER_IMPORT_PRICE_RISK_AVERSION,
    CONF_SOLVER_EXPORT_PRICE_RISK_AVERSION,
    # Issue #232 follow-up: paired live number entity for the price-
    # change debounce window (see switch.py's own
    # NimbusSolverSwitch entry for the paired toggle).
    CONF_SOLVE_ON_PRICE_CHANGE_DEBOUNCE_S,
    # nimbus issue #538: the quality report's own SoC-discrepancy
    # agreement thresholds -- see number.py's own comment on these two
    # fields.
    CONF_SOLVER_SOC_DISCREPANCY_MAX_THRESHOLD_PCT,
    CONF_SOLVER_SOC_DISCREPANCY_MEAN_THRESHOLD_PCT,
    # nimbus issue #538's own regression test caught these two as a
    # real, pre-existing, live bug (see this file's own comment on
    # _SOLVER_ALL_KEYS above for the full "dashboard edits had zero
    # effect on the actual solve" story) -- genuine number.py entities,
    # just never added to this tuple, so _resolve() fell through to
    # entry.options (never written for either field) instead of ever
    # reading the live entity.
    CONF_SOLVER_FIXED_DAILY_CHARGE,
    CONF_SOLVER_POST_WINDOW_SELF_CONSUME_HOURS,
    # 2026-09-08: same real gap, same fix, for the intra-plan-smoothness/
    # cross-solve-proximal LP-degeneracy guards -- see this file's own
    # comment on _SOLVER_ALL_KEYS above.
    CONF_SOLVER_INTRAPLAN_SMOOTHNESS_WEIGHT_KW,
    CONF_SOLVER_PROXIMAL_WEIGHT_KW,
    # nimbus issue #692: same real gap, same fix, for the battery's own
    # new charge-earliness tie-break -- see this file's own comment on
    # _SOLVER_ALL_KEYS above.
    CONF_SOLVER_BATTERY_CHARGE_EARLINESS_BUDGET_KW,
    # nimbus issue #567: same live-number-entity resolve path as every
    # field above.
    CONF_SOLVER_PRICE_SPIKE_THRESHOLD,
    CONF_SOLVER_PRICE_SPIKE_DISCHARGE_KW,
    # nimbus issue #452: same live-number-entity resolve path as every
    # field above, for the AEMO P5MIN disagreement threshold.
    CONF_SOLVER_AEMO_P5MIN_DISAGREEMENT_THRESHOLD_DOLLARS,
    CONF_SOLVER_P5MIN_FALSE_SPIKE_THRESHOLD_MWH,
    CONF_SOLVER_STOCHASTIC_STAGE1_MINUTES,
    CONF_SOLVER_STOCHASTIC_TAIL_WEIGHT,
    CONF_SOLVER_STOCHASTIC_DRIVE_BUDGET_SECONDS,
    CONF_SOLVER_STOCHASTIC_SHADOW_INTERVAL_MINUTES,
    # nimbus #1654: the soft reserve's two dashboard numbers. Without these
    # the sliders would be read from entry.options and do nothing (#538/#837).
    CONF_SOLVER_BATTERY_RESERVE_PERCENT,
    CONF_SOLVER_BATTERY_RESERVE_RELEASE_PRICE,
    CONF_SOLVER_BATTERY_RESERVE_HOURLY_COST,
    CONF_SOLVER_PRICE_LEARNING_DAYS,
    # nimbus issue #2651: the overnight need's two numbers.
    CONF_SOLVER_BATTERY_NEED_PREMIUM,
    CONF_SOLVER_BATTERY_NEED_CONTINGENCY_PERCENT,
    CONF_SOLVER_PERIOD0_HYSTERESIS,
    CONF_SOLVER_EXPORT_FLOOR_PRICE,
    CONF_SOLVER_BATTERY_SELL_MARGIN,
    # Household, 12 Oct 2026: the charge taper (see const.py).
    # Household, 14 Oct 2026: "Charge To" (see const.py).
    CONF_SOLVER_CHARGE_BY_PERCENT,
    CONF_SOLVER_CHARGE_TAPER_START_PERCENT,
    CONF_SOLVER_CHARGE_POWER_AT_FULL_PERCENT,
    # nimbus issue #1784: the solar running-low gate (see const.py).
    CONF_SOLVER_SOLAR_RUNNING_LOW_MIN_P50_KW,
    CONF_SOLVER_SOLAR_RUNNING_LOW_ON_PERCENT,
    CONF_SOLVER_SOLAR_RUNNING_LOW_OFF_PERCENT,
    CONF_SOLVER_SOLAR_RUNNING_LOW_CONFIRM_MINUTES,
)
# Household, 11 Oct 2026: time-of-day settings live in time.py as clock
# times; resolved to hours (05:30 -> 5.5) so the Solver reads them as before.
_SOLVER_TIME_ENTITY_KEYS = (
    CONF_SOLVER_BATTERY_RESERVE_START_HOUR,
    CONF_SOLVER_CHARGE_BY_HOUR,
    CONF_SOLVER_BATTERY_RESERVE_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_1_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_1_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_2_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_2_END_HOUR,
    CONF_SOLVER_P2P_BLOCK_3_START_HOUR,
    CONF_SOLVER_P2P_BLOCK_3_END_HOUR,
)
# 2026-08-22: switch.py's own one live boolean toggle -- same
# "resolve from a live entity, not entry.options" mechanism as
# _SOLVER_NUMBER_ENTITY_KEYS above, just a different entity domain
# (switch.nimbus_{key}, "on"/"off" state -> bool) since HA has no
# combined number-or-boolean entity type. See switch.py's own module
# docstring for the full "why this exists" story.
_SOLVER_SWITCH_ENTITY_KEYS = (
    CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
    # Issue #232 follow-up: moved out of the wizard's solver_grid step
    # into switch.nimbus_solve_on_price_change (see switch.py's own
    # NimbusSolverSwitch registration for the full "why not the wizard"
    # story). The bridge sensor still exposes it via this same resolve
    # path, so diagnostics and any downstream reader that already reads
    # sensor.nimbus_solver_config's attributes keeps working with no
    # change on their side.
    CONF_SOLVE_ON_PRICE_CHANGE,
    # nimbus issue #494: same live-switch resolve path -- solver_writer.
    # py's main() reads this key off fetch_solver_config()'s own return
    # value, never entry.options directly, so it must be resolved here
    # too or the switch's live state would never actually reach main().
    CONF_SOLVER_OFFER_CURVE_ENABLED,
    # nimbus issue #567: same live-switch resolve path.
    CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
    # nimbus issue #696: same live-switch resolve path -- solver_writer.
    # py's main() reads this key off fetch_solver_config()'s own return
    # value to decide whether to pass solve_options=CalibratedOptions().
    CONF_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
    CONF_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
    CONF_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
    # nimbus issue #496 (Signals 7/7 of #489): same live-switch resolve
    # path -- solver_writer.py's main() reads this key off fetch_solver_
    # config()'s own return value to decide compute_signals=. Missing
    # from this tuple made the switch a real no-op live on devhub; see
    # this file's own CONF_SOLVER_FLEX_SIGNALS_ENABLED comment above.
    CONF_SOLVER_FLEX_SIGNALS_ENABLED,
    # nimbus issue #1259: same live-switch resolve path -- solver_writer.
    # py reads this key off fetch_solver_config()'s own return value to
    # decide whether to run the index-0-vs-index-1 solar disagreement
    # measurement at all. Without it the switch would be a silent no-op,
    # the exact bug the flex-signals entry above documents.
    CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
    # Curtailment step 2: the same live-switch path.
    CONF_SOLVER_CURTAILMENT_CONTROL,
    CONF_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
    # nimbus #1786: the live switch for the consolidated price.
    CONF_SOLVER_PRICE_CONSOLIDATION_LIVE,
    CONF_SOLVER_PRICE_LEARNING_ENABLED,
    CONF_SOLVER_PRICE_LEARNING_LIVE,
    # nimbus #1797: the stochastic dispatch switch.
    CONF_SOLVER_STOCHASTIC_DISPATCH,
)
# nimbus issue #485: select.py's own live string choices -- same
# "resolve from a live entity, not entry.options" mechanism as the two
# tuples above, a third entity domain (select.nimbus_{key}, plain string
# state). See select.py's own module docstring for why the household
# mode is an entity rather than a wizard field.
_SOLVER_SELECT_ENTITY_KEYS = (
    CONF_HOUSEHOLD_MODE,
    # nimbus issue #937 item 4 -- see const.py's own comment on this key.
    CONF_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
)

#: Each setting kept on its own entity, by that entity's domain.
_SOLVER_ENTITY_KEYS_BY_DOMAIN = (
    ("number", _SOLVER_NUMBER_ENTITY_KEYS),
    ("time", _SOLVER_TIME_ENTITY_KEYS),
    ("switch", _SOLVER_SWITCH_ENTITY_KEYS),
    ("select", _SOLVER_SELECT_ENTITY_KEYS),
)


def _slug_for_entity_id(title: str) -> str:
    """A plain, predictable slug for a human-typed title -- lowercase,
    non-alphanumeric runs collapsed to a single underscore, no leading/
    trailing underscore. Same hand-rolled-not-HA-util philosophy as
    object_id_from_source() below (a clean, predictable slug rather than
    letting Home Assistant auto-combine device/entity names), used where
    the source is a human title (a Controllable Load's own subentry.title)
    rather than an existing entity_id.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    return slug or "load"


def _migrate_stale_commanded_state_entity_id(
    hass: HomeAssistant, subentry: ConfigSubentry
) -> None:
    """nimbus issue #614 (Mark Purcell, real finding, re-filed from a
    comment on the closed #579): a Controllable Load created before
    #579's own fix (v0.94.185, entity_id built directly from the raw
    subentry_id) keeps its stale sensor.nimbus_<ulid>_commanded_state
    entity_id forever, even after upgrading past v0.94.186 -- self.
    entity_id is only a suggestion on an entity's FIRST-ever
    registration; once a registry row exists for a unique_id, HA's own
    entity_platform reuses that row's stored entity_id on every later
    add, so #579's fix never retroactively reaches a load that already
    existed. Confirmed live on Mark's install, still true on v0.94.196.

    Moves the registry row directly (same approach Mark's own issue
    comment suggested), guarded to the EXACT pre-#579 shape -- built the
    same way the old buggy code built it, `subentry.subentry_id` raw
    (HA's registry itself lowercases it on write, hence `.lower()` here)
    -- so a household's own later rename of this entity is never
    touched, and a desired entity_id already claimed by something else
    is left alone rather than forced into a collision."""
    unique_id = f"{subentry.subentry_id}_commanded_state"
    desired_entity_id = (
        f"sensor.nimbus_{_slug_for_entity_id(subentry.title)}_commanded_state"
    )
    stale_entity_id = f"sensor.nimbus_{subentry.subentry_id.lower()}_commanded_state"
    registry = er.async_get(hass)
    current_entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    if (
        current_entity_id is None
        or current_entity_id != stale_entity_id
        or current_entity_id == desired_entity_id
        or registry.async_get(desired_entity_id) is not None
    ):
        return
    registry.async_update_entity(current_entity_id, new_entity_id=desired_entity_id)
    _LOGGER.info(
        "Nimbus: migrated %s to %s (nimbus issue #614 -- stale pre-#579 "
        "entity_id from before this load's own registry row existed)",
        current_entity_id,
        desired_entity_id,
    )


def object_id_from_source(load_sensor_entity_id: str) -> str:
    """Turn 'sensor.logger_load_power' into
    'nimbus_logger_load_power_forecast' -- a clean, predictable,
    source-derived slug, rather than letting Home Assistant auto-combine
    the device title and entity name into whatever it lands on (confirmed
    live 2026-08-14: produced
    sensor.load_sensor_logger_load_power_load_forecast, an unusable mess).

    The "nimbus_" prefix is deliberate, not decorative: confirmed live the
    same day that a bare "<source>_forecast" pattern collides with a
    completely unrelated pre-existing forecast sensor from a different
    integration (sensor.logger_load_power_forecast already existed) --
    without the prefix, Home Assistant would have silently registered
    Nimbus's own sensor under a "_2" suffix instead of erroring, exactly
    the kind of quiet collision this project has been bitten by before.
    The prefix also makes it unambiguous which forecast sensor is
    Nimbus's, given this project already runs several other forecasters
    in parallel (Solcast, Open-Meteo, ha_power_predictor, etc.).

    Naturally unique across every load Nimbus itself creates, since each
    one's source sensor is already unique.
    """
    object_id = load_sensor_entity_id.split(".", 1)[-1]
    return f"nimbus_{object_id}_forecast"


async def _remediate_forecast_lts_unit(
    hass: HomeAssistant, entity_id: str, expected_unit: str
) -> None:
    """Silently correct a nimbus forecast entity's long-term-statistics
    metadata if it was seeded with an empty/missing unit (nimbus issue
    #263, Mark Purcell) -- so the user never sees HA's "unit has changed"
    repair dialog for an entity that has always reported a real unit.

    2026-08-28, verified against real HA recorder internals (installed
    homeassistant 2025.1.4) before writing this, not assumed from the
    issue's own sketch: the originally-proposed fix
    (`recorder.async_change_statistics_unit`) is NOT the right tool here
    -- it internally calls `can_convert_units(old_unit, new_unit)` first,
    and `can_convert_units("", "kW")` is confirmed `False` (empty string
    has no known unit family to convert FROM), so calling it with the
    exact `old_unit_of_measurement=""` this function is meant to fix
    would raise `HomeAssistantError` immediately, not repair anything.

    The real, correct mechanism (confirmed by reading
    `homeassistant/components/recorder/websocket_api.py`'s own
    `ws_update_statistics_metadata` handler -- the literal code behind
    the Statistics page's "change unit" fix button in HA's own UI) is
    `Recorder.async_update_statistics_metadata(new_unit_of_measurement=...)`.
    This is a raw metadata relabel with no `can_convert_units` gate at
    all -- the correct semantics for "this row's unit was never
    correctly recorded in the first place," as opposed to
    `async_change_statistics_unit`'s actual job (numerically RESCALING
    already-stored statistic values from one real unit to another,
    e.g. W history being reinterpreted as kW).

    Deliberately never touches a row that already holds any OTHER real
    unit -- only ever relabels a genuinely empty/`None` one. Wrapped in
    a broad try/except: this is a one-time cosmetic cleanup, and must
    never be capable of blocking or crashing real entity setup.
    """
    try:
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import get_metadata

        recorder = get_instance(hass)
        metadata = await recorder.async_add_executor_job(
            lambda: get_metadata(hass, statistic_ids={entity_id})
        )
        entry = metadata.get(entity_id)
        if entry is None:
            return  # no LTS row exists yet for this entity_id -- nothing to fix
        _metadata_id, meta = entry
        stored_unit = meta.get("unit_of_measurement")
        if stored_unit not in (None, ""):
            return  # already correct, or a genuinely different unit -- never touch that

        done = asyncio.Event()
        recorder.async_update_statistics_metadata(
            entity_id,
            new_unit_of_measurement=expected_unit,
            on_done=lambda: hass.loop.call_soon_threadsafe(done.set),
        )
        async with asyncio.timeout(10):
            await done.wait()
        _LOGGER.info(
            "Nimbus: corrected empty long-term-statistics unit for %s -> %s",
            entity_id,
            expected_unit,
        )
    except Exception:  # never let a cosmetic LTS fixup break real entity setup
        _LOGGER.exception(
            "Nimbus: LTS unit remediation failed for %s -- harmless, HA's own "
            "'unit has changed' repair dialog may still appear once",
            entity_id,
        )


# nimbus issue #335 follow-up (2026-09-03): this helper moved to
# sensor_flattened.py so it's shared, not duplicated -- a second,
# previously-unfixed via_device= call site was found there (the 16
# flattened-child sub-device sensors, sensor_flattened.py:1264), on a
# real install that had just upgraded to HA 2026.9.0. sensor.py already
# imports sensor_flattened (`from . import health, sensor_flattened`),
# so this re-export carries zero circular-import risk. See
# sensor_flattened.resolve_via_device_field's own docstring for the full
# via_device_id background and the "never return both keys"
# HomeAssistantError note. Kept under this original (private) name here
# purely so the three existing call sites below don't need to change.
_resolve_via_device_field = sensor_flattened.resolve_via_device_field


# nimbus issue #465: moved to sensor_flattened.resolve_hub_device_id()
# (2026-09-08) so number.py's own new "Nimbus P2P" sub-device can reuse
# the exact same, carefully-hardened resolution -- see that function's
# own docstring for the full three-live-bug history this carries.
_resolve_hub_device_id = sensor_flattened.resolve_hub_device_id


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NimbusConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinators = entry.runtime_data
    # Real, live version, read from this integration's own manifest.json --
    # single source of truth, no more hand-syncing a version string in a
    # second place (this exact staleness bit a downstream dashboard card,
    # nimbus-topology-card.js's own footer, showing "0.6.0" long after the
    # real running version had moved on to 0.29.0). Attached to each
    # device's own sw_version below so any consumer (HA's own device page,
    # or a card reading hass.devices directly) can read the real version
    # live instead of needing its own separately-maintained copy.
    integration = await async_get_integration(hass, DOMAIN)
    sw_version = str(integration.version) if integration.version else None

    hub_device_id = _resolve_hub_device_id(hass, entry)

    for subentry in entry.subentries.values():
        if subentry.subentry_type not in _FORECASTABLE_SUBENTRY_TYPES:
            continue
        coordinator = coordinators.get(subentry.subentry_id)
        if coordinator is None:
            continue
        forecast_entity = NimbusForecastSensor(coordinator, subentry, sw_version)
        async_add_entities(
            [forecast_entity],
            config_subentry_id=subentry.subentry_id,
        )
        # nimbus issue #263 (Mark Purcell): fire-and-forget, non-blocking --
        # a one-time LTS metadata cleanup must never delay real entity setup.
        # See _remediate_forecast_lts_unit's own docstring for the verified
        # mechanism and why the issue's own originally-sketched fix would
        # have raised instead of repairing anything.
        hass.async_create_task(
            _remediate_forecast_lts_unit(
                hass, forecast_entity.entity_id, UnitOfPower.KILO_WATT
            )
        )

    # nimbus issue #476/#484/#534/#828: one Commanded State sensor per
    # controllable_load subentry, own device. #828: all 13 per-load
    # sensor classes below now share ONE NimbusLoadRunStateCoordinator
    # per hub (created once here, not per load) instead of each doing
    # its own independent Store read -- see load_run_state_coordinator.py's
    # own module docstring for the full "13xN redundant reads" story
    # this replaces and the real devhub incident that surfaced it.
    controllable_load_subentries = [
        s
        for s in entry.subentries.values()
        if s.subentry_type == SUBENTRY_TYPE_CONTROLLABLE_LOAD
    ]
    if controllable_load_subentries:
        load_run_state_coordinator = NimbusLoadRunStateCoordinator(hass, entry)
        await load_run_state_coordinator.async_config_entry_first_refresh()
        for subentry in controllable_load_subentries:
            # nimbus issue #614: retroactively move a pre-#579 load's own
            # Commanded State entity_id off its stale raw-ULID form BEFORE
            # constructing the entity below -- self.entity_id in __init__
            # only takes effect on a genuinely first-ever registration, so
            # this has to happen here, not inside the sensor class itself.
            _migrate_stale_commanded_state_entity_id(hass, subentry)
            # nimbus issue #590: the seven schedule-view entities join
            # Commanded State on the SAME device (config_subentry_id groups
            # them all onto this one subentry's device page) -- real separate
            # entities per the issue's own stated preference, not folded into
            # attributes on one sensor the way plan_forecast/etc (#581) are.
            async_add_entities(
                [
                    NimbusControllableLoadStateSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadNextStartSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadNextEndSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadPlannedDurationSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadPlannedEnergySensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadPlannedTodaySensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadPlannedCostSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadDeliveredTodaySensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadCostTodaySensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadCostAvoidedTodaySensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadTargetTodaySensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadStatusSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                    NimbusControllableLoadTemperatureForecastSensor(
                        load_run_state_coordinator, hass, entry, subentry, sw_version
                    ),
                ],
                config_subentry_id=subentry.subentry_id,
            )

    # One per hub, NOT per subentry (added straight to the top-level
    # config entry, no config_subentry_id) -- the Solver's own config is
    # hub-wide, not per-load. Created fresh every time this function runs,
    # which itself re-runs on every options save (see __init__.py's own
    # _async_update_listener -> async_reload) -- so this sensor's own
    # attributes are always current with zero extra update-listener
    # plumbing needed here.
    async_add_entities([NimbusSolverConfigSensor(entry, sw_version)])

    # Same "one per hub" reasoning as NimbusSolverConfigSensor above --
    # nimbus-topology-card.js's own live discovery (_discoverLoads()) works
    # for Load subentries because every one of those publishes a real
    # sensor.nimbus_*_forecast entity to scan hass.states for. Power
    # Source / PV String / Battery Tower subentries publish NOTHING --
    # they're pure wiring metadata, no coordinator, no forecast, by
    # design (see const.py's own comment above SUBENTRY_TYPE_POWER_
    # SOURCE) -- so without this bridge the topology card would have no
    # way to see them at all.
    async_add_entities([NimbusTopologyConfigSensor(entry, sw_version)])

    # Always-on health report (2026-08-25) -- same "one per hub" pattern
    # as the two bridge sensors above. See NimbusHealthReportSensor's
    # own docstring.
    async_add_entities([NimbusHealthReportSensor(entry, sw_version)])
    # nimbus #1574, DC-006 slice 1b: readiness per function.
    from .readiness_sensor import NimbusDeviceReadinessSensor

    async_add_entities([NimbusDeviceReadinessSensor(entry, sw_version)])

    # nimbus issue #450: the plain-language status sensor added in front
    # of Health Report and every other jargon-carrying sensor -- same
    # "one per hub" pattern, registered after NimbusHealthReportSensor
    # above (and NimbusSolverConfigSensor further up) since its own
    # _evaluate() reads both of those sensors' live states via
    # self.hass.states.get() at read time, not at registration time, so
    # the exact ordering here doesn't matter for correctness -- kept
    # this way only for readability (config -> health -> status,
    # matching _evaluate()'s own priority order).
    async_add_entities([NimbusStatusSensor(entry, sw_version)])
    # Nimbus's own solar forecaster: its sensor exists while the forecaster is switched on
    # (Configure -> Solar forecaster; solar_forecaster_ha.py).
    from .const import CONF_SOLAR_FORECASTER_ENABLED

    if entry.options.get(CONF_SOLAR_FORECASTER_ENABLED):
        async_add_entities(
            [
                NimbusSolarForecastSensor(entry, sw_version),
                *(cls(entry, sw_version) for cls in SOLAR_ENERGY_SENSORS),
            ]
        )

    # nimbus #2257: the battery's live allowed charge under the site's import
    # limit, read by the going-live dispatch blueprint.
    async_add_entities([NimbusBatteryAllowedChargeSensor(entry, sw_version)])

    # What the last night's plan said against what the meters say.
    async_add_entities(
        [
            NimbusNightRecordSensor(entry, sw_version),
            NimbusBatteryLearnedSensor(entry, sw_version),
            NimbusPriceLearningSensor(entry, sw_version),
        ]
    )

    # Price-response-latency sensor (issue #294) -- same "one per hub"
    # pattern as the two entities above. Registered with solver_runtime
    # (not solver_writer's dispatch table -- this sensor's data never
    # comes from a solve's own output, it comes from __init__.py's price-
    # watcher/cron scheduling code, a different call path entirely) AFTER
    # async_add_entities, same reasoning as the register_entity_handler()
    # calls further down: the entity must be known to hass before the
    # first price-change solve can publish through it.
    price_latency_sensor = NimbusSolverPriceResponseLatencySensor(entry, sw_version)
    async_add_entities([price_latency_sensor])
    # Re-imports (cheap, already cached in sys.modules) the same module
    # the mirror/push-sensor registration further down this function
    # imports under this identical name -- no conflict, deliberately not
    # hoisted to module top, see that later import's own comment for why.
    from . import solver_runtime

    solver_runtime.register_price_latency_sensor(price_latency_sensor)

    # nimbus #1653: AEMO's 5-minute pre-dispatch, NEM installs only.
    from .sensor_p5min import NimbusP5MinForecastSensor, resolve_region

    if (p5_region := resolve_region(hass, entry)) is not None:
        async_add_entities([NimbusP5MinForecastSensor(entry, p5_region, sw_version)])

    # Hub-level Solver-output entities (2026-08-23, issue #55) --
    # migrated off solver_writer.ha_post_state()'s raw states.async_set()
    # fallback onto real SensorEntity classes. The dispatch table over
    # in solver_writer.py routes writes for these two entity_ids through
    # each entity's own update_from_solver() instead, so they get proper
    # unique_id / device_info / device_class / unrecorded_attributes
    # treatment (fixes #59, #61, #62 as a side effect). Register the
    # handlers AFTER async_add_entities so the entities are known to
    # hass by the time the first solve tick fires. Handlers persist for
    # the lifetime of this config-entry setup; a reload cleanly
    # re-registers replacement instances (see register_entity_handler()'s
    # own "idempotent" docstring in solver_writer.py).
    battery_forecast = NimbusSolverBatteryForecastSensor(entry, sw_version)
    household_load_forecast = NimbusHouseholdLoadTotalForecastSensor(entry, sw_version)
    # Dry-run dispatch evidence trail (2026-08-28) -- same registration
    # pattern as the two lines above, see NimbusDispatchDryRunSensor's
    # own docstring for why this needs to be a real recorded entity, not
    # a log line.
    dispatch_dry_run = NimbusDispatchDryRunSensor(entry, sw_version)
    # nimbus issue #494 (Signals 5/7 of #489): offer-curve push sensor,
    # same registration pattern as dispatch_dry_run directly above -- see
    # NimbusOfferCurveSensor's own docstring for what it publishes.
    offer_curve = NimbusOfferCurveSensor(entry, sw_version)
    # Flattened per-attribute fan-out (2026-08-29) -- every top-level
    # scalar attribute of sensor.nimbus_solver_battery_forecast becomes
    # its own SensorEntity so it participates in HA history, LTS, and
    # per-entity graphs on the same footing as the existing solver_
    # config bridge sensor. See sensor_flattened.py for the declarative
    # table (Family A: top-level scalars only) and the category rules.
    # Purely additive: the parent sensor keeps every attribute it
    # publishes today; the flattened children are updated by a
    # synchronous fan-out inside the parent's own update_from_solver()
    # override (see _flattened_entities slot on that class below).
    flattened_entities = sensor_flattened.create_flattened_entities(entry, sw_version)
    # nimbus issue #465: the 3 P2P signals move onto their own "Nimbus P2P"
    # sub-device instead of the hub -- see create_flattened_entities_p2p()'s
    # own docstring. Concatenated onto the same _flattened_entities list
    # (not a separate slot) so the existing dispatch_to_flattened() fan-out
    # inside update_from_solver() reaches these three unchanged -- only the
    # DEVICE they render under differs, they're still driven by the exact
    # same parent push as every other Family-A child.
    flattened_p2p_entities = sensor_flattened.create_flattened_entities_p2p(
        entry, sw_version, hub_device_id
    )
    battery_forecast._flattened_entities = flattened_entities + flattened_p2p_entities
    # Family B (2026-08-29, v0.94.20 CHANGELOG deferred item): the same
    # fan-out pattern applied to the current-period row of the parent's
    # `forecast` list. Attaches to the hub device alongside Family A --
    # both families share the parent sensor's update lifecycle and
    # neither needs a separate push registration. See FLATTENED_ATTRS_
    # CURRENT in sensor_flattened.py for the declarative table.
    flattened_current_entities = sensor_flattened.create_flattened_entities_current(
        entry, sw_version
    )
    # Household, 16 Oct 2026: one SoC per battery on a multi-battery site
    # (none on a single-battery one). Same forecast[0] fan-out; each takes
    # its own battery from the plan's `batteries` (sensor_battery_soc.py).
    flattened_current_entities = flattened_current_entities + list(
        sensor_battery_soc.create(entry, sw_version)
    )
    # nimbus #2573: and one planned-power sensor per battery, same slots.
    flattened_current_entities = flattened_current_entities + list(
        sensor_battery_soc.create_power(entry, sw_version)
    )
    # nimbus #1797: the stochastic solve on an entity of its own, fed from
    # this process's plan publish (sensor_stochastic.py).
    flattened_current_entities = flattened_current_entities + list(
        sensor_stochastic.create(entry, sw_version)
    )
    battery_forecast._flattened_current_entities = flattened_current_entities
    # Issue #290 fix (2026-08-30) -- the two weather-mirror dashboard
    # sensors, same registration treatment as the sensors above. See
    # NimbusMirrorTemperatureForecastSensor's own docstring for why
    # these were never migrated when the others were.
    mirror_temperature_forecast = NimbusMirrorTemperatureForecastSensor(
        entry, sw_version
    )
    mirror_humidity_forecast = NimbusMirrorHumidityForecastSensor(entry, sw_version)
    async_add_entities(
        [
            battery_forecast,
            household_load_forecast,
            dispatch_dry_run,
            offer_curve,
            mirror_temperature_forecast,
            mirror_humidity_forecast,
        ]
        + flattened_entities
        + flattened_p2p_entities
        + flattened_current_entities
    )
    # Deferred import, so unit tests of the classes above don't need
    # solver_writer's sys.path setup. set_default_env_vars() runs first:
    # this can be the first import of solver_writer in the process, before
    # solver_runtime._ensure_ready(), and without the env vars its
    # sys.path fallback broke every other install (nimbus #89). It calls
    # tempfile.gettempdir(), whose first call writes and deletes a probe
    # file, so it runs in the executor (HACS review, Frenck, 23 Nov 2026).
    from . import solver_runtime

    await hass.async_add_executor_job(solver_runtime.set_default_env_vars, hass)
    # nimbus #349: the first import of solver_writer runs its module body
    # (a file open, a sys.path change, numpy and highspy), so it goes
    # through hass.async_add_import_executor_job(), off the event loop. A
    # later import is a cache hit.
    import importlib

    await hass.async_add_import_executor_job(
        importlib.import_module, ".solver_writer", __package__
    )
    # The handler registry is in solver_shared (#2289 item 6); solver_writer's
    # import above has already loaded it, so this is a cache hit.
    from . import solver_shared

    # real_entity_id= (2026-08-31): the dispatch key stays the literal
    # string (unchanged, still correct for ha_post_state()'s own lookup)
    # -- passing entity.entity_id alongside it lets solver_writer.py's
    # own idempotency self-reads (ha_get(resolve_real_entity_id(...)))
    # find THIS entity even when the literal name is already claimed by
    # something else in this HA instance (e.g. a remote_homeassistant
    # mirror of another Nimbus install using the same sensor names --
    # confirmed live on devhub). See register_entity_handler()'s and
    # resolve_real_entity_id()'s own docstrings in solver_writer.py for
    # the full incident this fixes.
    solver_shared.register_entity_handler(
        "sensor.nimbus_solver_battery_forecast",
        battery_forecast.update_from_solver,
        battery_forecast.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_household_load_total_forecast",
        household_load_forecast.update_from_solver,
        household_load_forecast.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_solver_dispatch_dry_run",
        dispatch_dry_run.update_from_solver,
        dispatch_dry_run.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_offer_curve",
        offer_curve.update_from_solver,
        offer_curve.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_mirror_temperature_forecast",
        mirror_temperature_forecast.update_from_solver,
        mirror_temperature_forecast.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_mirror_humidity_forecast",
        mirror_humidity_forecast.update_from_solver,
        mirror_humidity_forecast.entity_id,
    )

    # Family-A completion (2026-08-29, issue #55 follow-up) -- the three
    # remaining raw-REST-fallback parent sensors: quality_report (daily),
    # efficiency_backtest (weekly), counterfactual_soc (daily). Same
    # dispatch-table seam as the three sensors above; each parent gets
    # its own sub-device (via_device -> hub) so the 16 new scalar
    # children fan out under a dedicated device page instead of piling
    # onto the hub. See NimbusSolverQualityReportSensor / Nimbus-
    # EfficiencyBacktestSensor / NimbusCounterfactualSocSensor below
    # and the FLATTENED_ATTRS_QUALITY / _BACKTEST / _COUNTERFACTUAL
    # tables in sensor_flattened.py for the declarative fan-out.
    quality_report = NimbusSolverQualityReportSensor(entry, sw_version, hub_device_id)
    efficiency_backtest = NimbusEfficiencyBacktestSensor(
        entry, sw_version, hub_device_id
    )
    counterfactual_soc = NimbusCounterfactualSocSensor(entry, sw_version, hub_device_id)
    # nimbus issue #496 (Signals 7/7 of #489): same sub-device/flattened-
    # fan-out pattern as the three parents above, see NimbusFlexSignals
    # Sensor's own docstring.
    flex_signals = NimbusFlexSignalsSensor(entry, sw_version, hub_device_id)
    # nimbus issue #496 (Signals 7/7 of #489): the daily flex report half,
    # own parent entity, same "Nimbus Flex" sub-device as flex_signals
    # above -- see NimbusFlexReportSensor's own docstring.
    flex_report = NimbusFlexReportSensor(entry, sw_version, hub_device_id)
    # nimbus issue #495 (Signals 6/7 of #489): the nem-flex-telemetry
    # record, same "Nimbus Flex" sub-device as the two above. No flattened
    # children -- every field it carries is already its own flex entity or
    # a member of the one nested `record` attribute.
    flex_telemetry = NimbusFlexTelemetrySensor(entry, sw_version, hub_device_id)

    flattened_quality = sensor_flattened.create_flattened_entities_quality(
        entry, sw_version, hub_device_id
    )
    flattened_backtest = sensor_flattened.create_flattened_entities_backtest(
        entry, sw_version, hub_device_id
    )
    flattened_counterfactual = (
        sensor_flattened.create_flattened_entities_counterfactual(
            entry, sw_version, hub_device_id
        )
    )
    flattened_flex = sensor_flattened.create_flattened_entities_flex(
        entry, sw_version, hub_device_id
    )
    flattened_flex_report = sensor_flattened.create_flattened_entities_flex_report(
        entry, sw_version, hub_device_id
    )

    quality_report._flattened_entities = flattened_quality
    efficiency_backtest._flattened_entities = flattened_backtest
    counterfactual_soc._flattened_entities = flattened_counterfactual
    flex_signals._flattened_entities = flattened_flex
    flex_report._flattened_entities = flattened_flex_report

    _family_a_batch = (
        [
            quality_report,
            efficiency_backtest,
            counterfactual_soc,
            flex_signals,
            flex_report,
            flex_telemetry,
        ]
        + flattened_quality
        + flattened_backtest
        + flattened_counterfactual
        + flattened_flex
        + flattened_flex_report
    )

    # Diagnostic only: before add_entities, log any entity in this batch
    # that HA already holds as a live ghost state (no `restored` flag) or
    # whose unique_id the registry maps to a different entity_id. That is
    # what would answer a recurrence of the "does not generate unique IDs"
    # collision seen once during a restart (2026-09-08, cause not found).
    # A restored `unavailable` state is normal between an unload and a
    # re-add, so it isn't reported (nimbus #570).
    _entity_registry = er.async_get(hass)
    for _candidate in _family_a_batch:
        _existing_state = hass.states.get(_candidate.entity_id)
        _existing_reg_entity_id = _entity_registry.async_get_entity_id(
            "sensor", DOMAIN, _candidate.unique_id
        )
        # Literal "restored" (== homeassistant.const.ATTR_RESTORED), not
        # imported: the stub-based unit-test harness's fake
        # homeassistant.const doesn't define every real HA constant, and
        # this module runs under both that stub AND the real HA package
        # -- see this repo's own CLAUDE.md "Testing" section for the
        # dual-mode story.
        _existing_state_is_real_ghost = _existing_state is not None and (
            not _existing_state.attributes.get("restored")
        )
        _registry_points_elsewhere = _existing_reg_entity_id is not None and (
            _existing_reg_entity_id != _candidate.entity_id
        )
        if _existing_state_is_real_ghost or _registry_points_elsewhere:
            _LOGGER.warning(
                "Nimbus: about to add %s (unique_id=%s) but HA already has "
                "a conflicting entry -- existing state: %s (restored=%s, "
                "last_updated=%s), existing registry entity_id for this "
                "unique_id: %s. This is the real pre-collision evidence "
                "for the 2026-09-08 duplicate-unique-id incident if it "
                "recurs.",
                _candidate.entity_id,
                _candidate.unique_id,
                _existing_state.state if _existing_state is not None else None,
                _existing_state.attributes.get("restored")
                if _existing_state is not None
                else None,
                _existing_state.last_updated if _existing_state is not None else None,
                _existing_reg_entity_id,
            )
        elif _existing_state is not None:
            # The routine, expected case (a `restored=True` leftover from
            # the unload a moment ago) -- not worth a WARNING, but kept
            # at DEBUG so a future deep-dive can still see it happened.
            _LOGGER.debug(
                "Nimbus: %s has a pre-existing restored state ahead of "
                "add_entities (routine reload artifact, not a collision)",
                _candidate.entity_id,
            )

    async_add_entities(_family_a_batch)

    # real_entity_id= -- see the matching comment on the five
    # register_entity_handler() calls above; same fix, same reason.
    solver_shared.register_entity_handler(
        "sensor.nimbus_solver_quality_report",
        quality_report.update_from_solver,
        quality_report.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_efficiency_backtest",
        efficiency_backtest.update_from_solver,
        efficiency_backtest.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_counterfactual_soc",
        counterfactual_soc.update_from_solver,
        counterfactual_soc.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_flex_signals",
        flex_signals.update_from_solver,
        flex_signals.entity_id,
    )
    solver_shared.register_entity_handler(
        "sensor.nimbus_flex_report",
        flex_report.update_from_solver,
        flex_report.entity_id,
    )
    # A literal entity_id, not solver_writer.FLEX_TELEMETRY_ENTITY_ID --
    # tests/v2/orchestration/test_native_managed_set.py derives the
    # required set by walking this file's AST and refuses a non-literal
    # first argument rather than letting its own invariant silently shrink.
    # It caught this exact call written the other way.
    solver_shared.register_entity_handler(
        "sensor.nimbus_flex_telemetry",
        flex_telemetry.update_from_solver,
        flex_telemetry.entity_id,
    )


class NimbusForecastSensor(CoordinatorEntity[NimbusCoordinator], SensorEntity):
    """The published forecast for one load or power-signal subentry."""

    _attr_has_entity_name = True
    _attr_translation_key = "forecast"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    # Confirmed live 2026-08-15: without this, HA's own history-graph
    # tooltips (and any UI that computes a rolling average across
    # several already-rounded points, e.g. "5-minute aggregated") show
    # raw binary floating-point noise -- "0.152000000000000020" instead
    # of "0.152". round(v, 3) in the coordinator only cleans up the
    # value AT THE MOMENT it's published; averaging several such values
    # together elsewhere reintroduces the noise, since 0.152 has no
    # exact binary representation to begin with. This tells every HA
    # frontend surface (not just this one) to always DISPLAY at most 3
    # decimal places, regardless of what the underlying float actually
    # is -- fixes the display everywhere at once instead of chasing
    # every individual UI that might recompute an average.
    _attr_suggested_display_precision = 3
    # Recorder's own 16 KB per-attribute limit (issue #59) -- real fix
    # #99: PR #77 added this to _NimbusSolverPushSensor (below) but
    # missed this class, so subentry-published load/signal forecasts
    # (the ones an installer actually configures -- a real household's
    # own 18 loads, or Mark's own confirmed-live #99 report showing
    # this warning firing hundreds of times for his signal forecasts)
    # kept hitting the same "exceeds maximum size of 16384 bytes"
    # warning #77 was meant to close everywhere. Same reasoning as the
    # sibling class: the forecast is a projection, not a historical
    # fact worth keeping in the long-term stats database.
    _unrecorded_attributes = frozenset({"forecast", "pattern"})
    # nimbus issue #740: see the matching comment on
    # _consecutive_unavailable_source_ticks in __init__ below for why
    # this exists and how the value was chosen.
    _SOURCE_UNAVAILABLE_DEBOUNCE_TICKS = 2

    def __init__(
        self,
        coordinator: NimbusCoordinator,
        subentry: ConfigSubentry,
        sw_version: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        # The signal's role (const.py CONF_SIGNAL_ROLE), published so the
        # cards can find the Grid / Battery / Solar signal from the state
        # machine. Read before the device class and unit below, which
        # depend on it: Temperature and Humidity get their own units, not
        # kW.
        self._signal_role = subentry.data.get(CONF_SIGNAL_ROLE, SIGNAL_ROLE_OTHER)
        self._subentry_data = dict(subentry.data)
        # Instance-level copies of the class's unit attributes, kept for a
        # subclass that might compute its own (nimbus #263; the actual
        # "unit has changed" fix is _remediate_forecast_lts_unit). Since
        # 2026-09-03 they're role-dependent: Temperature and Humidity get
        # their own device class and unit.
        if self._signal_role == SIGNAL_ROLE_TEMPERATURE:
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        elif self._signal_role == SIGNAL_ROLE_HUMIDITY:
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_native_unit_of_measurement = "%"
        else:
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
        self._attr_state_class = SensorStateClass.MEASUREMENT
        # Deliberately NOT changed to a generic suffix for existing load
        # subentries -- an already-deployed entity's unique_id must never
        # change, or Home Assistant treats it as a brand new entity and
        # orphans the old one (losing its history/registry entry). Signal
        # subentries are new as of this same change, so they get their
        # own distinct, accurate suffix from day one instead.
        suffix = (
            "_signal_forecast"
            if subentry.subentry_type == SUBENTRY_TYPE_SIGNAL
            else "_load_forecast"
        )
        self._attr_unique_id = f"{subentry.subentry_id}{suffix}"
        # Exposed as a live attribute (2026-08-15) so anything downstream
        # (e.g. a dashboard chart script) can tell a load forecast apart
        # from a power-signal forecast generically -- by reading this
        # attribute at runtime, not by hardcoding entity names. Same
        # design principle already applied to ATTR_MODE.
        self._subentry_type = subentry.subentry_type
        # Silver `entity-unavailable` (2026-08-22, real Mark Purcell audit
        # finding, confirmed correct against this module's own docstring
        # goal above -- "independently able to show unavailable if that
        # one's data goes bad" was always the intent, just never actually
        # wired up): stored so available() below can check the REAL,
        # LIVE source sensor, not just whether the coordinator's last
        # update technically succeeded.
        self._source_sensor = subentry.data[CONF_LOAD_SENSOR]
        # Same Silver finding's log-when-unavailable pairing -- tracks
        # whether the last _handle_coordinator_update() call found this
        # entity available, so a genuine state CHANGE logs exactly once
        # in each direction rather than either staying silent or
        # spamming a log line on every coordinator refresh regardless of
        # whether anything actually changed.
        self._was_available: bool | None = None
        # nimbus #740: the entity turns unavailable only when its source
        # reads unavailable/unknown for _SOURCE_UNAVAILABLE_DEBOUNCE_TICKS
        # consecutive ticks (about 4 minutes), not on a single blip. A blip
        # used to drop the whole forecast attribute for a tick, though the
        # coordinator's forecast doesn't depend on the source being live.
        self._consecutive_unavailable_source_ticks = 0
        # Setting entity_id directly, not _attr_suggested_object_id.
        # Confirmed live 2026-08-14, twice, that _attr_suggested_object_id
        # is NOT respected here: with _attr_has_entity_name = True, Home
        # Assistant derives the entity_id from the device-name + entity-
        # name combination FIRST, and only falls back to suggested_object_id
        # after that -- so the "fix" silently never took effect, on either
        # the whole-house load or a genuinely brand-new one, and both had
        # to be renamed by hand. Setting entity_id directly is the one
        # mechanism the entity platform never overrides -- if it's already
        # set when the entity is added, generation is skipped entirely.
        self.entity_id = (
            f"sensor.{object_id_from_source(subentry.data[CONF_LOAD_SENSOR])}"
        )
        model = (
            "Power Signal Forecaster"
            if subentry.subentry_type == SUBENTRY_TYPE_SIGNAL
            else "Load Forecaster"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Nimbus",
            model=model,
            sw_version=sw_version,
        )

    @property
    def available(self) -> bool:
        """Silver `entity-unavailable` fix (2026-08-22). Overrides
        CoordinatorEntity's own default (`coordinator.last_update_success`
        alone) -- that default only catches a coordinator update that
        actively FAILED, not the real, distinct case this was built to
        catch: the coordinator's last update genuinely succeeded (maybe
        hours ago, maybe just before a retrain), but the real, live
        SOURCE sensor has since gone unavailable. Without this, the
        forecast entity keeps confidently reporting its last-known value
        forever -- a silently wrong dashboard reading, worse than an
        honest "unavailable," which is exactly the real bug this closes.
        """
        if not self.coordinator.last_update_success:
            return False
        if self.coordinator.data is None:
            return False
        return (
            self._consecutive_unavailable_source_ticks
            < self._SOURCE_UNAVAILABLE_DEBOUNCE_TICKS
        )

    def _handle_coordinator_update(self) -> None:
        """Same Silver fix's log-when-unavailable pairing -- logs exactly
        once on a genuine transition in either direction, never per-tick.
        `available` above is a pure property reading only the debounce
        counter (no live HA calls of its own) -- this hook is the one
        place that only fires once per real coordinator refresh, so it's
        the correct place to both update that counter against the
        source's actual live state (nimbus issue #740) and detect/log a
        genuine availability CHANGE rather than a snapshot.
        """
        source_state = self.hass.states.get(self._source_sensor)
        if source_state is None or source_state.state in ("unavailable", "unknown"):
            self._consecutive_unavailable_source_ticks += 1
        else:
            self._consecutive_unavailable_source_ticks = 0
        now_available = self.available
        if self._was_available is not None and now_available != self._was_available:
            if now_available:
                _LOGGER.info("Nimbus: %s is available again", self.entity_id)
            else:
                _LOGGER.info(
                    "Nimbus: %s is now unavailable (source sensor %s unavailable, or "
                    "the last coordinator update failed)",
                    self.entity_id,
                    self._source_sensor,
                )
        self._was_available = now_available
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.get("state") if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {
            ATTR_FORECAST: data.get("forecast", []),
            ATTR_MODE: data.get("mode", "unscheduled"),
            # nimbus #1575: a configured rule, a learned model, or not ready
            # yet (and why) -- see coordinator.forecast_provenance().
            ATTR_FORECAST_ORIGIN: data.get("forecast_origin"),
            ATTR_FORECAST_READINESS: data.get("forecast_readiness"),
            # nimbus #1847: what the forecast did with home / away.
            "occupancy": data.get("occupancy"),
            ATTR_MODEL_TRAINED_AT: data.get("trained_at"),
            # nimbus issue #1556
            ATTR_MODEL_AGE_DAYS: data.get("model_age_days"),
            ATTR_RETRAIN_FAILING_SINCE: data.get("retrain_failing_since"),
            ATTR_TRAINING_POINTS: data.get("training_points", 0),
            ATTR_VALIDATION_MAE: data.get("validation_mae", {}),
            ATTR_VALIDATION_MASE: data.get("validation_mase", {}),
            # nimbus issues #351 / #937 -- the metric that decides
            # model_type, and the horizon curve that says whether it
            # is measuring the right horizon. Both were computed and
            # published nowhere until devhub's own deploy check
            # found the second one missing.
            ATTR_VALIDATION_RECURSIVE_MAE: data.get("validation_recursive_mae", {}),
            ATTR_VALIDATION_RECURSIVE_MAE_BY_HORIZON: data.get(
                "validation_recursive_mae_by_horizon", {}
            ),
            ATTR_MASE_SCALE_POINTS: data.get("mase_scale_points", 0),
            ATTR_RESAMPLE_MINUTES: data.get("resample_minutes", 0),
            ATTR_TRAINING_SPAN_DAYS: data.get("training_span_days", 0.0),
            # nimbus #2129: a bursty load's learned runs (None otherwise).
            "run_profile": data.get("run_profile"),
            # What the pattern learner did (ml/pattern.py, 13 Dec 2026).
            "pattern": data.get("pattern"),
            ATTR_SUBENTRY_TYPE: self._subentry_type,
            ATTR_SIGNAL_ROLE: self._signal_role,
            ATTR_SOURCE_SENSOR: self._source_sensor,
            # nimbus #2293: the sensor of the circuit this signal is part of
            # ("Pool pump" inside "Circuit 1"), for the Power Flow and
            # Topology cards; None when it is part of none.
            "part_of_source_sensor": self._part_of_source_sensor(),
            # What the forecast adds up to (kW forecasts only): energy over
            # the next 24 h and the whole forecast, and the next-24 h peak.
            **(
                {}
                if self._signal_role in (SIGNAL_ROLE_TEMPERATURE, SIGNAL_ROLE_HUMIDITY)
                else forecast_stats.energy_summary(
                    data.get("forecast", []), datetime.now(UTC)
                )
            ),
        }

    def _part_of_source_sensor(self) -> str | None:
        """The parent power signal's own sensor, when this signal is part of
        one that still exists (nimbus #2293). A removed parent counts as
        none, so removing a circuit unlinks its sub-devices."""
        parent = self._subentry_data.get(CONF_PART_OF)
        entry = getattr(self.coordinator, "entry", None)
        subentries = getattr(entry, "subentries", None) or {}
        sub = subentries.get(parent) if isinstance(parent, str) else None
        if sub is None or sub.subentry_type not in ("power_signal", "load"):
            return None
        return sub.data.get(CONF_LOAD_SENSOR)


class NimbusControllableLoadStateSensor(
    CoordinatorEntity[NimbusLoadRunStateCoordinator], SensorEntity
):
    """nimbus issue #476/#484/#534: the sensor #484's own docstring
    flagged as missing ("no consumer yet") -- exposes one Controllable
    Load's own persisted `load_run_state.LoadRunState` (currently_on,
    commanded_state, delivered_today_kwh, activations_today, and every
    other field that store carries) as a real HA entity, one per
    `controllable_load` subentry, on that subentry's own device (same
    per-subentry-device pattern NimbusForecastSensor uses for Load/
    Signal subentries -- `identifiers={(DOMAIN, subentry.subentry_id)}`).

    Reads the SAME Store apply_commanded_state_guard() in solver_writer.py
    writes to (`f"{DOMAIN}_{entry.entry_id}_load_run_state"`) -- this
    entity is a pure reader, it never writes.

    nimbus issue #828: reads the hub's own single shared
    NimbusLoadRunStateCoordinator instead of doing its own independent
    Store read -- see that coordinator's own module docstring for the
    full "13xN redundant reads" story this replaces. `native_value` is a
    plain "on"/"off" string (this project's own convention for a status/
    state sensor elsewhere, e.g. NimbusStatusSensor, rather than a
    dedicated binary_sensor platform this repo doesn't otherwise have)
    reflecting commanded_state; every other run-state field, plus this
    load's own configured device_entity/min_hold_minutes/max_activations_
    per_day (so a consumer can see WHY a value is what it is without
    cross-referencing the wizard), is an attribute.

    nimbus issue #581: also publishes each load's own full per-period
    plan (plan_forecast/plan_delivered_kwh_forecast/plan_target_kwh/
    plan_shortfall_kwh/plan_earliest_period/plan_deadline_period/plan_
    nominal_kw) -- these refresh every solve cycle regardless of whether
    commanded_state changed, so they're excluded from long-term recorder
    history the same way nimbus issue #362 already excluded NimbusHealth
    ReportSensor's own per-poll-churning attributes (generated_at/
    subentry_status/recent_errors/recent_warnings) -- real, current data
    worth reading live, not worth a non-dedupable recorder row every poll.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "commanded_state"
    _attr_entity_category = None  # a real, actively-read data source
    # nimbus issue #625 (Mark Purcell, real finding: the recorder logs
    # "State attributes... exceed maximum size of 16384 bytes" every
    # solve, dropping this ENTIRE state row's attributes -- not just the
    # big series, also delivered_today_kwh/activations_today/cost_today/
    # last_idle_temperature and everything else -- because plan_cost_
    # forecast (#591, v0.94.193) and temperature_forecast (#592,
    # v0.94.195) were never added here when they shipped, even though
    # the class docstring above already describes the #362/#581 posture
    # every per-cycle-churning series is supposed to follow). See
    # tests/v2/entities/test_controllable_load_sensors.py's own generic
    # guard -- it asserts every list-valued field LoadRunState.
    # to_dict() can produce is in this frozenset, specifically so the
    # next new series (there have been four this week alone) can't
    # regress this again the same way.
    _unrecorded_attributes = frozenset(
        {
            "plan_forecast",
            "plan_delivered_kwh_forecast",
            "plan_target_kwh",
            "plan_shortfall_kwh",
            "plan_earliest_period",
            "plan_deadline_period",
            "plan_nominal_kw",
            "plan_cost_forecast",
            "plan_shadow_price_forecast",
            "plan_status_reason",
            "temperature_forecast",
            "plan_temperature_forecast",
        }
    )

    def __init__(
        self,
        coordinator: NimbusLoadRunStateCoordinator,
        hass: HomeAssistant,
        entry: NimbusConfigEntry,
        subentry: ConfigSubentry,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._hass = hass
        self._entry = entry
        self._subentry = subentry
        # nimbus issue #579 (Mark Purcell, first live use): subentry_id
        # is a ULID (upper-case) -- using it raw in entity_id produced an
        # invalid entity_id HA only tolerates with a deprecation warning
        # today (removed in HA 2027.2.0) and an unreadable, unfindable
        # name. unique_id keeps the ULID (stable across a title rename);
        # entity_id is derived from the load's own title instead, same
        # "clean, predictable, source-derived slug" convention
        # object_id_from_source() already uses for the forecast sensors
        # -- a title collision gets HA's own standard "_2" suffix.
        self._attr_unique_id = f"{subentry.subentry_id}_commanded_state"
        self.entity_id = (
            f"sensor.nimbus_{_slug_for_entity_id(subentry.title)}_commanded_state"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Nimbus",
            model="Controllable Load",
            sw_version=sw_version,
        )

    @property
    def native_value(self) -> str | None:
        state = self.coordinator.get(self._subentry.subentry_id)
        return "on" if state.commanded_state else "off"

    @property
    def extra_state_attributes(self) -> dict:
        state = self.coordinator.get(self._subentry.subentry_id)
        data = self._subentry.data
        return {
            **state.to_dict(),
            # nimbus #2128: the plan's energy, cost, runtime and average
            # price over the next 24 hours and the whole plan.
            "plan_summary": forecast_stats.plan_summary(
                state.plan_forecast or (),
                state.plan_cost_forecast or (),
                datetime.now(UTC),
            ),
            "device_entity": data.get(CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY),
            "climate_on_hvac_mode": data.get(
                CONF_CONTROLLABLE_LOAD_CLIMATE_ON_HVAC_MODE
            ),
            "min_hold_minutes": data.get(CONF_CONTROLLABLE_LOAD_MIN_HOLD_MINUTES),
            "max_activations_per_day": data.get(
                CONF_CONTROLLABLE_LOAD_MAX_ACTIVATIONS_PER_DAY
            ),
            # nimbus issue #875: how long this load's real measured
            # on/off has disagreed with what Nimbus commanded. None when
            # the two agree.
            #
            # Dispatch is edge-triggered (#484's relay-chatter guard), so
            # a device that diverges AFTER the command lands is never
            # corrected -- and, until this, was never reported either.
            # The real case: an HWS sat at 5 W standby for 14+ hours
            # while commanded_state stayed true throughout.
            #
            # Purely derived from state already persisted here: no new
            # field, no Store schema change, and nothing on the dispatch
            # path changes. Deliberately observational -- it makes the
            # divergence legible so a real fix can be chosen against
            # data, rather than guessing whether a blind periodic
            # re-send would even help.
            "command_divergence_seconds": load_run_state.command_divergence_seconds(
                state, datetime.now(UTC).timestamp()
            ),
        }


def _today_mean_import_price(hass: HomeAssistant, now: datetime) -> float | None:
    """nimbus issue #591 (third ask): the mean of sensor.nimbus_solver_
    battery_forecast's own published `import_price` series across
    today's own periods -- the exact source Mark Purcell's own comment
    on #591 specified for cost_avoided_today's "day's price" reference
    point (the plan's own FORECAST mean, not a retrospective realized
    mean -- see that comment for the full reasoning). None whenever the
    forecast entity/attribute isn't available yet, or has no periods
    landing on today's own date (the install's time zone) -- an honest
    "unknown", never a fabricated number."""
    forecast_state = hass.states.get("sensor.nimbus_solver_battery_forecast")
    if forecast_state is None:
        return None
    forecast = forecast_state.attributes.get("forecast")
    if not isinstance(forecast, list) or not forecast:
        return None
    # The install's own day, not UTC's: in Brisbane a UTC date runs 10:00 to
    # 10:00, so the "day's price" averaged the wrong periods every morning.
    # HA's own cached zone: building a ZoneInfo here ran on the event loop
    # (HACS review, hacs/default#12099, 2 Nov 2026).
    zone = dt_util.get_default_time_zone()
    today = now.astimezone(zone).date()
    prices = []
    for entry in forecast:
        try:
            entry_time = datetime.fromisoformat(entry["time"])
            if entry_time.tzinfo is None:
                entry_time = entry_time.replace(tzinfo=zone)
            if entry_time.astimezone(zone).date() == today:
                prices.append(float(entry["import_price"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not prices:
        return None
    return sum(prices) / len(prices)


class _NimbusControllableLoadScheduleSensorBase(
    CoordinatorEntity[NimbusLoadRunStateCoordinator], SensorEntity
):
    """nimbus issue #590 (Mark Purcell, real household ask reading the
    #534 heat pump's own device page after #582 removed its error:
    "removed the error message, but I don't know if it is scheduled,
    what time and for how long. how much will it cost, what are the
    forecasts..."): shared wiring for the seven schedule-view sensors
    below. Same per-Controllable-Load device NimbusControllableLoadState
    Sensor already registers onto (`identifiers={(DOMAIN, subentry.
    subentry_id)}`) and the same title-derived entity_id convention
    (#579 -- subentry_id is a ULID, unsafe raw in an entity_id).

    Every one of the seven answers already exists inside the persisted
    LoadRunState (#479's run-state store, #581's own published plan
    series) -- nothing new is computed by the SOLVER for this issue, only
    derived by load_run_state.derive_schedule_view() (pure arithmetic,
    HA-import-free, fully unit-testable on its own) from what's already
    there. Each subclass sets _ENTITY_ID_SUFFIX/_UNIQUE_ID_SUFFIX/
    _attr_name and implements _extract_value(); the derive call itself
    is identical for all eleven subclasses and lives in native_value
    below, so there's exactly one place that logic lives.

    nimbus issue #828: reads the hub's own single shared
    NimbusLoadRunStateCoordinator instead of each subclass doing its own
    independent Store read in its own async_update() -- see that
    coordinator's own module docstring for the full "13xN redundant
    reads" story this replaces. derive_schedule_view() itself (and the
    done_condition/today_mean_import_price reads around it) is cheap,
    pure, in-memory work -- recomputed fresh on every native_value read
    rather than cached, the normal CoordinatorEntity idiom (see
    NimbusForecastSensor's own native_value for the same pattern).
    """

    _attr_has_entity_name = True
    # nimbus issue #774 (Mark's own objective-hierarchy/entity-design ask
    # on #774): DIAGNOSTIC by default -- ten of this base's eleven real
    # subclasses are supporting detail, not the direct answer to "what is
    # this load doing." NimbusControllableLoadStatusSensor (the one
    # subclass that IS the direct answer) overrides this back to None on
    # its own class body below, same override-the-base pattern
    # sensor_flattened.py's own Quality sub-device already established
    # for its one primary field (epr_pct) among many diagnostic ones.
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _ENTITY_ID_SUFFIX = ""  # overridden per subclass below
    _UNIQUE_ID_SUFFIX = ""  # overridden per subclass below

    def __init__(
        self,
        coordinator: NimbusLoadRunStateCoordinator,
        hass: HomeAssistant,
        entry: NimbusConfigEntry,
        subentry: ConfigSubentry,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._hass = hass
        self._entry = entry
        self._subentry = subentry
        self._attr_unique_id = f"{subentry.subentry_id}_{self._UNIQUE_ID_SUFFIX}"
        self.entity_id = (
            f"sensor.nimbus_{_slug_for_entity_id(subentry.title)}_"
            f"{self._ENTITY_ID_SUFFIX}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Nimbus",
            model="Controllable Load",
            sw_version=sw_version,
        )

    @property
    def native_value(self) -> object:
        state = self.coordinator.get(self._subentry.subentry_id)
        data = self._subentry.data
        load_kind = data.get(CONF_CONTROLLABLE_LOAD_KIND)
        done_entity = data.get(CONF_DEFERRABLE_DONE_ENTITY)
        # nimbus issue #590's own directive: reuse the EXACT SAME
        # current_temperature read solver_writer.py's own #534 done
        # condition uses (done_condition.py, factored out for exactly
        # this reason -- see that module's own top docstring) rather than
        # inventing a second way to interpret a water_heater/climate
        # done_entity here.
        tank_temperature = (
            done_condition.read_current_temperature(self._hass, done_entity)
            if done_entity
            else None
        )
        # nimbus issue #639: same setpoint-fallback convention
        # _evaluate_done_condition() uses for an unset done_when on a
        # water_heater/climate entity (#534) -- read directly here
        # rather than adding a second helper, since sensor.py already
        # has hass in scope and this is a single attribute read.
        done_when = data.get(CONF_DEFERRABLE_DONE_WHEN)
        setpoint_temperature = None
        if done_entity and tank_temperature is not None and done_when is None:
            done_state = self._hass.states.get(done_entity)
            if done_state is not None:
                setpoint_temperature = done_state.attributes.get("temperature")
        done_condition_met = done_condition.is_tank_done(
            tank_temperature, done_when, setpoint_temperature=setpoint_temperature
        )
        now = datetime.now(UTC)
        view = load_run_state.derive_schedule_view(
            state,
            load_kind=load_kind,
            now=now,
            max_activations_per_day=data.get(
                CONF_CONTROLLABLE_LOAD_MAX_ACTIVATIONS_PER_DAY
            ),
            tank_current_temperature=tank_temperature,
            done_condition_met=done_condition_met,
            today_mean_import_price=_today_mean_import_price(self._hass, now),
        )
        return self._extract_value(view)

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        raise NotImplementedError


class NimbusControllableLoadNextStartSensor(_NimbusControllableLoadScheduleSensorBase):
    """nimbus issue #590: when the load's current or next scheduled run
    starts -- the first period in its own published plan_forecast (#581)
    above the on-threshold, at or after now."""

    _attr_translation_key = "next_start"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _ENTITY_ID_SUFFIX = "next_start"
    _UNIQUE_ID_SUFFIX = "next_start"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.next_start


class NimbusControllableLoadNextEndSensor(_NimbusControllableLoadScheduleSensorBase):
    """nimbus issue #590: when that same run ends."""

    _attr_translation_key = "next_end"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _ENTITY_ID_SUFFIX = "next_end"
    _UNIQUE_ID_SUFFIX = "next_end"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.next_end


class NimbusControllableLoadPlannedDurationSensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #590: the run's own total scheduled duration, in
    hours -- summed over the tiered grid's own real (non-uniform) period
    lengths, not a flat period-count multiply."""

    _attr_translation_key = "planned_duration"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _ENTITY_ID_SUFFIX = "planned_duration"
    _UNIQUE_ID_SUFFIX = "planned_duration"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.planned_duration_h


class NimbusControllableLoadPlannedEnergySensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #590: the run's own total planned energy, in kWh --
    for a deferrable load, read from the same plan_delivered_kwh_forecast
    cumulative series #581 already publishes (the authoritative,
    tiered-grid-aware source); for a sheddable load (no cumulative
    deadline series to lean on), integrated directly from the plan's own
    per-period power values.

    Deliberately no device_class/state_class -- this is a FORECAST value
    that can legitimately jump around between solves as the plan
    re-optimizes, not a monotonically-accumulating real energy meter
    (delivered_today, below, is that; this isn't)."""

    _attr_translation_key = "planned_energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _ENTITY_ID_SUFFIX = "planned_energy"
    _UNIQUE_ID_SUFFIX = "planned_energy"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.planned_energy_kwh


class NimbusControllableLoadPlannedTodaySensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #615 (Mark Purcell, real household ask reading his
    own device page: Planned Energy is only the NEXT block, so read next
    to Target Today/Delivered Today it answers "it will only do 0.27 of
    2.0" rather than the question actually being asked, "will it get
    there today?"). Summed over EVERY remaining scheduled period still
    today, not just the next contiguous run -- delivered_today +
    planned_today vs target_today reads directly.

    Deliberately no device_class/state_class, same reasoning as Planned
    Energy above -- a forecast value that can legitimately jump around
    between solves, not a monotonically-accumulating real meter."""

    _attr_translation_key = "planned_today"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _ENTITY_ID_SUFFIX = "planned_today"
    # Read by the Topology card (#2392): stays enabled by default.
    _attr_entity_registry_enabled_default = True
    _UNIQUE_ID_SUFFIX = "planned_today"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.planned_today_kwh


class NimbusControllableLoadDeliveredTodaySensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #590: today's real delivered_today_kwh (#479's own
    run-state store field, already sampled from the load's own real
    power sensor every solve tick) as its own top-level entity, instead
    of only an attribute on Commanded State a person has to know to open.

    Deliberately no device_class/state_class: delivered_today_kwh
    already resets to 0 at local midnight (#479's own rollover, see
    apply_power_sample()) rather than accumulating forever, which is not
    what HA's own `total_increasing` energy statistics expect (a
    same-day reset without carrying to a `total`/`last_reset` pairing).
    Real, current data worth reading live -- the same posture #362/#581
    already established for this device's other churn-every-cycle
    fields."""

    _attr_translation_key = "delivered_today"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _ENTITY_ID_SUFFIX = "delivered_today"
    # Read by the Topology card (#2392): stays enabled by default.
    _attr_entity_registry_enabled_default = True
    _UNIQUE_ID_SUFFIX = "delivered_today"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return round(view.delivered_today_kwh, 3)


class NimbusControllableLoadTargetTodaySensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #590: today's real target, deferrable loads only
    (plan_target_kwh -- the LP's own deadline target for the load, #581).
    None for a sheddable load -- it has no daily kWh target concept in
    this project's data model today (#486 never gave it one), and
    inventing a number here would misrepresent what the load is actually
    being asked to do."""

    _attr_translation_key = "target_today"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _ENTITY_ID_SUFFIX = "target_today"
    # Read by the Topology card (#2392): stays enabled by default.
    _attr_entity_registry_enabled_default = True
    _UNIQUE_ID_SUFFIX = "target_today"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.target_today_kwh


class NimbusControllableLoadPlannedCostSensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #591 (Mark Purcell, part of #589 -- "how much will it
    cost?"): the current/next scheduled run's own planned cost, summed
    over the same window planned_energy/next_start/next_end already use
    -- power_kw (or served_kw) times each period's own real duration
    times that period's own blended import_price (load_run_state.
    derive_schedule_view()'s own plan_cost_forecast summation). Currency
    read from hass.config.currency -- never hardcoded, this project's own
    standing convention (no entity/retailer/value baked into code that a
    config-flow field or HA's own settings should supply instead). None
    (not $0.00) whenever plan_cost_forecast wasn't published this cycle,
    or the run's own window falls outside it -- an unpriced run is an
    honest "unknown," never a fabricated free run."""

    _attr_translation_key = "planned_cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _ENTITY_ID_SUFFIX = "planned_cost"
    _UNIQUE_ID_SUFFIX = "planned_cost"

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._hass.config.currency

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.planned_cost


class NimbusControllableLoadCostTodaySensor(_NimbusControllableLoadScheduleSensorBase):
    """nimbus issue #591: the load-level version of the household's own
    hand-written `hot_water_marginal_cost_daily` template (#534
    inventory) -- delivered_today_kwh's own real cost, accumulated live
    by apply_power_sample() from each sample's own power reading times
    the live import price at that instant (the SAME price the solve
    itself reads, solver_import_price_sensor), not a single day-average
    estimate. Resets to 0.0 on the same local-midnight rollover as
    delivered_today_kwh. Deliberately no state_class -- same posture as
    delivered_today (#590): a same-day reset without a `last_reset`
    pairing is not what HA's own `total_increasing` statistics expect."""

    _attr_translation_key = "cost_today"
    _attr_device_class = SensorDeviceClass.MONETARY
    _ENTITY_ID_SUFFIX = "cost_today"
    _UNIQUE_ID_SUFFIX = "cost_today"

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._hass.config.currency

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.cost_today


class NimbusControllableLoadCostAvoidedTodaySensor(
    _NimbusControllableLoadScheduleSensorBase
):
    """nimbus issue #591 (third ask, Mark Purcell's own design direction):
    what delivered_today_kwh would have cost at the plan's own forecast
    mean import price for today, minus what it actually cost (cost_today)
    -- positive means the deferral saved money against that reference
    point. See load_run_state.derive_schedule_view()'s own docstring for
    the exact formula and why the FORECAST mean (not a retrospective
    realized mean) is the right reference. None (not $0.00) whenever
    sensor.nimbus_solver_battery_forecast's own forecast series isn't
    available yet this cycle -- an honest "unknown," never a fabricated
    saving."""

    _attr_translation_key = "cost_avoided_today"
    _attr_device_class = SensorDeviceClass.MONETARY
    _ENTITY_ID_SUFFIX = "cost_avoided_today"
    _UNIQUE_ID_SUFFIX = "cost_avoided_today"

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._hass.config.currency

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.cost_avoided_today


class NimbusControllableLoadStatusSensor(_NimbusControllableLoadScheduleSensorBase):
    """nimbus issue #590: the one-line, plain-language answer to "what is
    this load doing" -- "running", "scheduled HH:MM-HH:MM", "will miss
    target by x kWh" (the #477 soft-shortfall decision made visible,
    deadline pressure), "capped (n/n)", "done" (with a real tank
    temperature suffix when a water_heater/climate done_entity is
    configured), "shed x kWh today" (sheddable), or "outside window"."""

    _attr_translation_key = "status"
    # nimbus issue #774: the one primary, undifferentiated answer on this
    # device page (alongside NimbusControllableLoadStateSensor's own
    # commanded_state) -- overrides the base class's own DIAGNOSTIC
    # default back to None.
    _attr_entity_category = None
    _ENTITY_ID_SUFFIX = "status"
    # Read by the Topology card (#2392): stays enabled by default.
    _attr_entity_registry_enabled_default = True
    _UNIQUE_ID_SUFFIX = "status"

    def _extract_value(self, view: load_run_state.ScheduleView) -> object:
        return view.status


class NimbusControllableLoadTemperatureForecastSensor(
    CoordinatorEntity[NimbusLoadRunStateCoordinator], SensorEntity
):
    """nimbus issue #819 (Mark Purcell): the key temperature answer for a
    water_heater/climate-commanded load -- native_value is the device's
    own REAL, LIVE current_temperature reading (the same read
    done_condition.read_current_temperature() already uses for #534's
    done condition and #774's thermal LP), not a projection. The LP's
    own real solved trajectory (LoadRunState.plan_temperature_forecast,
    #774) is published as this sensor's own {"forecast": [...]}
    attribute instead -- the actual answer to "what will the tank be
    doing", now attached to the entity a household would naturally look
    at for that, rather than left as an attribute buried on the
    Commanded State sensor.

    Un-diagnostic (nimbus issue #819, overriding #774's own original
    "diagnostic, supporting detail" call): a household's real, direct
    question is "what temperature is it right now, and where's it
    headed" -- primary, alongside Commanded State/Status, not a detail
    behind them.

    Superseded by this change: the pre-#774 thermal_forecast.py-projected
    display series this sensor used to publish (LoadRunState.
    temperature_forecast, #592) -- that projection only ever populated
    when BOTH a done_entity AND a power_sensor were configured, which
    #809's simplified wizard no longer asks for by default, leaving this
    sensor permanently "unknown" for any load configured since. Reading
    the device's own live state directly has no such dependency.

    Deliberately its own standalone entity, NOT built on top of
    _NimbusControllableLoadScheduleSensorBase like #590/#591's sensors
    -- this one genuinely needs BOTH a native_value AND a real
    extra_state_attributes (the {"forecast": [...]} series, this
    project's own ATTR_FORECAST convention, see NimbusForecastSensor's
    own use of it), which that shared base's single-value
    _extract_value() contract doesn't support. Duplicating its
    __init__/device_info wiring here rather than extending the shared
    base is the deliberately lower-risk choice: modifying that base
    touches all eight already-shipped #590/#591 sensors at once.

    nimbus issue #828: reads the hub's own single shared
    NimbusLoadRunStateCoordinator instead of its own independent Store
    read -- see that coordinator's own module docstring.

    None (never a fabricated flat line) whenever no device_entity is
    configured, the entity isn't a water_heater/climate domain, or its
    live current_temperature attribute isn't readable this cycle -- same
    fail-open contract done_condition.read_current_temperature() itself
    already guarantees."""

    _attr_has_entity_name = True
    _attr_translation_key = "temperature_forecast"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    # nimbus issue #819: the key temperature answer, not a diagnostic --
    # see this class's own docstring.
    _attr_entity_category = None
    # nimbus issue #581's own churns-every-cycle exclusion (same
    # reasoning as plan_forecast/plan_cost_forecast) -- a fresh
    # projection every solve is the whole point, never worth recording
    # long-term history for.
    _unrecorded_attributes = frozenset({ATTR_FORECAST})

    def __init__(
        self,
        coordinator: NimbusLoadRunStateCoordinator,
        hass: HomeAssistant,
        entry: NimbusConfigEntry,
        subentry: ConfigSubentry,
        sw_version: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._hass = hass
        self._entry = entry
        self._subentry = subentry
        self._attr_unique_id = f"{subentry.subentry_id}_temperature_forecast"
        self.entity_id = (
            f"sensor.nimbus_{_slug_for_entity_id(subentry.title)}_temperature_forecast"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Nimbus",
            model="Controllable Load",
            sw_version=sw_version,
        )

    @property
    def native_value(self) -> object:
        # nimbus issue #819: the device's own real, live reading --
        # never sourced from the coordinator/Store, no I/O involved,
        # so this stays a plain live hass.states.get() read regardless
        # of #828's own coordinator change below.
        device_entity = self._subentry.data.get(CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY)
        return (
            done_condition.read_current_temperature(self._hass, device_entity)
            if device_entity
            else None
        )

    @property
    def extra_state_attributes(self) -> dict:
        # nimbus issue #610 (Mark Purcell: "the published attributes do
        # not say which [a learned rate from a default]") -- honest
        # transparency on whether this cycle's own rates came from real
        # recorder history or the #592-cited fallback defaults, plus the
        # rates themselves so a household can sanity-check them directly
        # rather than only seeing their downstream effect on the curve.
        state = self.coordinator.get(self._subentry.subentry_id)
        return {
            # nimbus issue #819: the LP's own real solved trajectory, not
            # the old thermal_forecast.py-projected display series -- see
            # this class's own docstring for why the projection is
            # superseded.
            ATTR_FORECAST: state.plan_temperature_forecast or [],
            "thermal_rates_source": state.thermal_rates_source,
            "heating_rate_c_per_kwh": state.thermal_heating_rate_c_per_kwh,
            "idle_decay_c_per_hour": state.thermal_idle_decay_c_per_hour,
            # nimbus issue #481 (PR #864, purcell-lab): the ambient-scaled
            # loss coefficient was being learned, persisted to the Store
            # and applied by project_temperature_forecast() -- but never
            # published, so there was no way to tell from a live install
            # whether the ambient path was actually active or whether it
            # had silently fallen back to flat idle decay.
            #
            # That is exactly the gap #610 already closed for the other
            # two rates, in Mark's own words: "the published attributes do
            # not say which [a learned rate from a default]". Same
            # reasoning, same dict, one more field.
            #
            # None is meaningful here rather than missing data: it means
            # no ambient-scaled coefficient is in force (no weather
            # sensor configured, or not enough qualifying idle segments to
            # fit one), and the projection is using the flat
            # idle_decay_c_per_hour above instead. Published as-is rather
            # than coerced to 0.0, which would read as "no heat loss at
            # all" -- a different and wrong claim.
            "thermal_loss_coeff_per_h": state.thermal_loss_coeff_per_h,
        }


#: The longest a setting still being restored holds the first plan back (s).
SETTLE_S = 60.0


class NimbusSolverConfigSensor(SensorEntity):
    """Bridges the hub's own Solver settings (flows/hub_options.py's
    "Solver settings" wizard, entry.options) out to a plain sensor an
    EXTERNAL host script can read -- see this class's own module-level
    comment above _SOLVER_REQUIRED_KEYS for exactly why this bridge
    exists (config_entries.options is not exposed via HA's plain REST
    API, confirmed live 2026-08-20).

    2026-08-20, direct household ask: "close this gap [installability]
    ... or get rid of it totally - need its own installer and inputs
    period." Before this sensor existed, nimbus_solver_forecast_writer.py
    (the reference household's standalone Solver script) read its
    battery/grid config from a set of ad-hoc input_number.nimbus_solver_*
    helpers that had to be hand-created via a separate YAML package file
    -- a real installer for someone else (Mark Purcell, or anyone) would
    have needed to know that undocumented convention existed at all. This
    sensor is what lets the writer read the SAME config a normal HA user
    fills in through the config-flow UI, with no YAML, no hand-editing.

    One per hub, not per load/signal subentry -- there's exactly one real
    battery/grid/inverter per household, this isn't a per-load setting.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "solver_config"
    _attr_entity_category = None  # a real, actively-read data source, not a diagnostic

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        # Issue #85 instrumentation (Mark Purcell, 2026-08-23): track the
        # LAST computed native_value so a real transition (configured ->
        # unconfigured or back) can be logged at WARNING, and a no-op
        # re-read stays silent. Without this, ANY startup race where a
        # required number.nimbus_solver_* is briefly unknown during
        # RestoreEntity is invisible in logs -- it only appears as a
        # confusing "not configured yet" WARNING from solver_runtime.py,
        # with no direct signal that this sensor was the one that
        # temporarily said unconfigured. See #85 for the full trace.
        self._last_computed_state: str | None = None
        # When this entity was added (monotonic), for _settling_keys().
        self._added_at: float | None = None
        self._settle_unsub: Callable[[], None] | None = None
        self._attr_unique_id = f"{entry.entry_id}_solver_config"
        # Fixed entity_id (same technique/reasoning as NimbusForecastSensor's
        # own entity_id assignment above) -- there's only ever one of these
        # per hub, so a fixed, predictable name is correct here, not a
        # HA-derived one.
        self.entity_id = "sensor.nimbus_solver_config"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    def _entity_id_for(self, domain: str, key: str) -> str:
        """Resolve `key`'s REAL, HA-assigned entity_id for `domain`
        ("number"/"switch"), not a guessed literal string (nimbus issue
        #343, Mark Purcell). number.py/switch.py both derive `unique_id`
        as f"{entry.entry_id}_{key}" (entry-scoped, always unique) but
        pin `self.entity_id` to a NON-entry-scoped literal
        (f"{domain}.nimbus_{key}") -- if anything else in this HA
        instance claims that literal name first (a remote_homeassistant
        mirror of another Nimbus install using the identical convention,
        confirmed live on devhub; an orphaned registry row), HA's own
        dedup bumps NIMBUS's real entity to `_2`/`_3`, and reading the
        guessed literal here would silently return the FOREIGN entity's
        value -- the LP would then plan against another install's
        battery capacity or grid limits with no error at all. The entity
        registry's own unique_id lookup always finds the REAL current
        entity_id regardless of any such collision, since HA tracks that
        mapping directly rather than by name. Falls back to the guessed
        literal only if the registry has no match (a test double, or an
        entity that genuinely hasn't been registered yet) -- preserves
        every existing behaviour for that case.
        """
        unique_id = f"{self._entry.entry_id}_{key}"
        real_id = er.async_get(self.hass).async_get_entity_id(domain, DOMAIN, unique_id)
        return real_id if isinstance(real_id, str) else f"{domain}.nimbus_{key}"

    def _resolve(self, key: str):
        """One field's real current value, from whichever place is now
        authoritative for it -- see this class's own module-level comment
        above _SOLVER_NUMBER_ENTITY_KEYS for the full "two different
        sources, on purpose" reasoning.
        """
        if key in _SOLVER_NUMBER_ENTITY_KEYS:
            state = self.hass.states.get(self._entity_id_for("number", key))
            if state is None or state.state in (None, "unknown", "unavailable"):
                return None
            try:
                return float(state.state)
            except ValueError:
                return None
        if key in _SOLVER_TIME_ENTITY_KEYS:
            state = self.hass.states.get(self._entity_id_for("time", key))
            if state is None or state.state in (None, "unknown", "unavailable"):
                return None
            hours, minutes = (state.state.split(":") + ["0"])[:2]
            try:
                return int(hours) + int(minutes) / 60
            except ValueError:
                return None
        if key in _SOLVER_SWITCH_ENTITY_KEYS:
            state = self.hass.states.get(self._entity_id_for("switch", key))
            if state is None or state.state in (None, "unknown", "unavailable"):
                return None
            return state.state == "on"
        # nimbus issue #485: select.nimbus_{key} resolves to its plain
        # string option. Same live-entity mechanism as the number and
        # switch branches above -- and wired here deliberately, because
        # v0.94.283 shipped a switch that was a silent no-op for exactly
        # the opposite reason: it was added to switch.py but never to
        # these tables, so fetch_solver_config() never saw it and the
        # solve read False forever.
        if key in _SOLVER_SELECT_ENTITY_KEYS:
            state = self.hass.states.get(self._entity_id_for("select", key))
            if state is None or state.state in (None, "unknown", "unavailable"):
                return None
            return state.state
        return self._entry.options.get(key)

    def _unresolved_required_keys(self) -> list[str]:
        """The REQUIRED keys whose _resolve() currently returns None/"" --
        i.e. the specific fields that force native_value == "unconfigured"
        right now. Broken out from native_value so log messages and the
        extra_state_attributes `unresolved_required_keys` attribute both
        see the same, live-computed list, no drift. Real diagnostic
        value on issue #85: when this sensor flips to unconfigured
        during a startup race, this list tells you exactly which of the
        10 required fields lost -- almost always one of the
        _SOLVER_NUMBER_ENTITY_KEYS still restoring via RestoreEntity,
        never entry.options-backed (those are durable across restart).
        """
        return [k for k in _SOLVER_REQUIRED_KEYS if self._resolve(k) in (None, "")]

    def _settling_keys(self) -> list[str]:
        """Settings still being restored just after a start or reload. The
        required ones already hold a plan back; an optional one read as "not
        set" (a P2P block, the sell margin, a cost), and a first plan could be
        made without it. Only for SETTLE_S, so an entity that never gets a
        value can't stop planning, and never for one the user disabled."""
        if self._added_at is None or time.monotonic() - self._added_at > SETTLE_S:
            return []
        registry = er.async_get(self.hass)
        out = []
        for domain, keys in _SOLVER_ENTITY_KEYS_BY_DOMAIN:
            for key in keys:
                eid = registry.async_get_entity_id(
                    domain, DOMAIN, f"{self._entry.entry_id}_{key}"
                )
                if not isinstance(eid, str):
                    continue
                reg = registry.async_get(eid)
                if reg is not None and reg.disabled_by is not None:
                    continue
                state = self.hass.states.get(eid)
                if state is None or state.state in ("unknown", "unavailable"):
                    out.append(key)
        return sorted(out)

    async def async_added_to_hass(self) -> None:
        self._added_at = time.monotonic()
        self._settle_check()

    async def async_will_remove_from_hass(self) -> None:
        if self._settle_unsub is not None:
            self._settle_unsub()
            self._settle_unsub = None

    @callback
    def _settle_check(self, _now: Any = None) -> None:
        """Say "configured" as soon as the last setting is back, not at the
        next 30 s poll."""
        self._settle_unsub = None
        if self._settling_keys():
            self._settle_unsub = async_call_later(self.hass, 2.0, self._settle_check)
        elif _now is not None:
            self.async_write_ha_state()

    def _restoring_keys(self, unresolved: list[str]) -> bool:
        """True when every unresolved key is a setting entity that exists but
        has no value yet: Home Assistant is still restoring it after a start
        or reload, not a field the household has left blank (29 Oct 2026:
        the hub's status read "Not yet configured" for a minute after every
        reload)."""
        if not unresolved:
            return False
        registry = er.async_get(self.hass)
        for key in unresolved:
            domain = next(
                (d for d, keys in _SOLVER_ENTITY_KEYS_BY_DOMAIN if key in keys), None
            )
            if domain is None:
                return False
            unique_id = f"{self._entry.entry_id}_{key}"
            eid = registry.async_get_entity_id(domain, DOMAIN, unique_id)
            state = self.hass.states.get(eid) if isinstance(eid, str) else None
            if not isinstance(eid, str) or (
                state is not None and state.state not in ("unknown", "unavailable")
            ):
                return False
        return True

    async def async_update(self) -> None:
        """Detects and logs a REAL transition (configured <-> unconfigured)
        exactly once per HA poll cycle -- native_value used to do this
        directly inside its own property getter (issue #85
        instrumentation, 2026-08-23), which is a real correctness smell
        nimbus issue #362 finding 4b (Mark Purcell, codebase review)
        correctly flagged: a property getter is expected to be a pure,
        idempotent read, safe to call any number of times from anywhere
        (diagnostics, templates, a future second poll path) with no side
        effects -- mutating self._last_computed_state and logging from
        inside it meant the log message a caller saw depended on
        incidental READ ORDER, not on the real, HA-visible state
        transition. async_update() is HA's own guaranteed-once-per-poll
        lifecycle hook (called before properties are read, on
        should_poll=True's default cadence this class already relies
        on) -- the correct, idiomatic place for this side effect.
        native_value/extra_state_attributes are otherwise UNCHANGED --
        same required-keys check, same cadence, same log content and
        level, purely relocated.
        """
        # DC-006 slice 3: while the device setup is `active`, the Solver
        # reads its solar forecast through the committed document's binding.
        try:
            from . import device_contract_ha

            self._solar_forecast_binding = (
                await device_contract_ha.async_active_solar_forecast(
                    self.hass, self._entry
                )
            )
        except Exception:  # never block the Solver's config on the setup
            _LOGGER.debug("Device setup unreadable; legacy solar", exc_info=True)
            self._solar_forecast_binding = None
        # The same for the whole-house load forecast (the load total).
        try:
            from . import device_contract_ha

            self._load_forecast_binding = (
                await device_contract_ha.async_active_load_forecast(
                    self.hass, self._entry
                )
            )
        except Exception:  # never block the Solver's config on the setup
            _LOGGER.debug("Device setup unreadable; legacy load", exc_info=True)
            self._load_forecast_binding = None
        # DC-006 slice 4: a generic sensor's import and export price forecasts.
        try:
            from . import device_contract_ha

            self._price_forecast_bindings = (
                await device_contract_ha.async_active_price_forecasts(
                    self.hass, self._entry
                )
            )
        except Exception:  # never block the Solver's config on the setup
            _LOGGER.debug("Device setup unreadable; legacy prices", exc_info=True)
            self._price_forecast_bindings = {}

        unresolved = self._unresolved_required_keys()
        new_state = "configured" if not unresolved else "unconfigured"

        # Log ONLY on a real transition, not every poll -- a stable
        # "configured" or a stable "unconfigured" doesn't need per-poll
        # logging.
        if self._last_computed_state != new_state:
            if new_state == "unconfigured":
                _LOGGER.warning(
                    "nimbus_solver_config transitioned to unconfigured -- "
                    "unresolved required key(s): %s "
                    "(if this happened on HA startup, see nimbus issue #85 -- "
                    "these are almost always number.nimbus_solver_* entities "
                    "still restoring via RestoreEntity, and the sensor will "
                    "self-recover within a few seconds)",
                    unresolved,
                )
            else:
                _LOGGER.info(
                    "nimbus_solver_config transitioned to configured "
                    "(all %d required keys now resolved)",
                    len(_SOLVER_REQUIRED_KEYS),
                )
            self._last_computed_state = new_state

    @property
    def native_value(self) -> str:
        """ "configured" only once every REQUIRED Solver field has a real
        value -- lets an external caller check this ONE field before
        attempting to build a plan, instead of discovering a missing
        field halfway through a solve with a confusing KeyError.

        A pure, idempotent read -- see async_update() above for the
        transition-detection/logging side effect this used to also
        perform inline, moved out per nimbus issue #362 finding 4b.
        """
        if self._unresolved_required_keys() or self._settling_keys():
            return "unconfigured"
        return "configured"

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {key: self._resolve(key) for key in _SOLVER_ALL_KEYS}
        # nimbus #1465: the grid meter bindings the household already set
        # elsewhere (Topology's switchboard meter, the Forecaster's grid
        # sensor), so the quality report can check its reconstructed grid
        # exchange against a meter. Read-only here; nothing new to configure.
        for key in (CONF_SWITCHBOARD_GRID_METER_SENSOR, CONF_GRID_SENSOR):
            attrs[key] = self._entry.options.get(key)
        # Issue #85 diagnostic (2026-08-23): also expose which required
        # keys are unresolved RIGHT NOW, so a caller reading this sensor
        # over REST can see exactly why native_value is "unconfigured"
        # without needing HA logs. On the happy path this is [], and on
        # the startup-race path it lists the specific fields still
        # settling -- see this class's own docstring for the full flap
        # story.
        attrs["unresolved_required_keys"] = self._unresolved_required_keys()
        settling = self._settling_keys()
        attrs["restoring"] = bool(settling) or self._restoring_keys(
            attrs["unresolved_required_keys"]
        )
        attrs["settings_restoring"] = settling
        # nimbus issue #495 (Signals 6/7 of #489): `region` and
        # `postcode_prefix` are both in the telemetry schema's own
        # top-level `required` array and neither existed anywhere in
        # Nimbus. Mark Purcell's answer, after checking what was already
        # installed rather than proposing a new mechanism: "Use companion
        # app reverse geocode as a one time setup."
        #
        # Auto-discovered rather than added as a 27th wizard field --
        # his own earlier ask on that issue was "the easiest simplest
        # method for any user ... without scratching their heads how to
        # do that", and #449 separately tracks that wizard as too large
        # at 26. Same posture as #768's power-sensor discovery: use
        # exactly one match, refuse to guess between several.
        region, prefix = self._resolve_geocoded_region_and_prefix()
        attrs["region"] = region
        attrs["postcode_prefix"] = prefix
        # #2140: Battery Participants reported as vehicles, for flex
        # telemetry's `kind`: by their "Report as" setting, else by their own
        # departure settings (a departure hour or a trip calendar).
        attrs["flex_vehicle_participants"] = sorted(
            str(sub.data.get(CONF_BATTERY_PARTICIPANT_NAME) or sid)
            for sid, sub in self._entry.subentries.items()
            if sub.subentry_type == SUBENTRY_TYPE_BATTERY_PARTICIPANT
            and _is_vehicle(sub.data)
        )
        attrs["aemo_30min_forecast_sensor"] = (
            self._discover_aemo_30min_forecast_sensor()
        )
        # nimbus #1994: Solcast, Open-Meteo Solar Forecast and LocalVolts v2
        # as the entity registry finds them (integration + unique_id), the
        # only way any Solver reader finds these sources.
        try:
            attrs["known_sources"] = known_sources.resolve(self.hass)
        except Exception:
            _LOGGER.debug("Nimbus: known_sources lookup failed", exc_info=True)
            attrs["known_sources"] = known_sources.EMPTY
        # Nimbus's own solar forecaster: how the Solver uses it (forecast_only changes nothing),
        # and its sensor, only while it is switched on.
        from .const import (
            CONF_SOLAR_FORECASTER_ENABLED,
            CONF_SOLAR_FORECASTER_USE,
            DEFAULT_SOLAR_FORECASTER_USE,
        )

        if self._entry.options.get(CONF_SOLAR_FORECASTER_ENABLED):
            attrs["solar_forecaster_use"] = self._entry.options.get(
                CONF_SOLAR_FORECASTER_USE, DEFAULT_SOLAR_FORECASTER_USE
            )
            attrs["solar_forecaster_sensor"] = "sensor.nimbus_solar_forecast"
        else:
            attrs["solar_forecaster_use"] = None
            attrs["solar_forecaster_sensor"] = None
        # DC-006 slice 3: the solar forecast binding the Solver reads through
        # the device contract; None (today's reading) unless `active`.
        attrs["device_contract_solar_forecast"] = getattr(
            self, "_solar_forecast_binding", None
        )
        # ...and the whole-house load forecast binding, the same way.
        attrs["device_contract_load_forecast"] = getattr(
            self, "_load_forecast_binding", None
        )
        # ...and a generic sensor's price forecasts (DC-006 slice 4).
        attrs["device_contract_price_forecasts"] = getattr(
            self, "_price_forecast_bindings", {}
        )
        return attrs

    def _resolve_geocoded_region_and_prefix(self):
        """(region, postcode_prefix) from the Companion App's own
        `sensor.<device>_geocoded_location`, or (None, None).

        The rule itself lives in `sensor_discovery.py` so the tests can
        call the shipped code rather than a copy of it (nimbus issue
        #954) -- this method is now only the `hass.states` read.

        `_geocoded_location` is Home Assistant's own documented Companion
        App naming, not a third-party's arbitrary choice -- which is why
        matching on it here is not the same mistake as inferring a
        battery/solar/grid role from a sensor's name (the reason the
        Power Signal `signal_role` dropdown exists). It reads an
        already-installed integration's entity; Nimbus makes no outbound
        geocoding call of its own.

        More than one registered phone means more than one such sensor,
        and they can legitimately disagree (two people in two places).
        Refuses rather than picking one, same as #768's discovery.

        Mark's own caveat, worth keeping visible: this tracks wherever
        the phone currently is, not the fixed installation address. Fine
        as the coarse region/prefix the schema asks for, and the reason
        his instruction said *one time* setup -- a consumer should read
        this once and store it, not re-derive it per record.
        """
        # The home's own postcode, set once in Configure (nimbus #2133), before
        # any phone: a phone travels (Forgejo nimbus-issues 53).
        postcode = self._entry.options.get(CONF_SITE_POSTCODE)
        if postcode:
            return nem_region.resolve_from_postcode(str(postcode))
        return sensor_discovery.resolve_geocoded_region_and_prefix(
            self.hass.states.async_all("sensor"),
            (self.hass.config.latitude, self.hass.config.longitude),
        )

    def _discover_aemo_30min_forecast_sensor(self) -> str | None:
        """The `sensor.aemo_nem_<region>_current_30min_forecast` entity,
        or None when there is not exactly one usable candidate.

        nimbus issue #452. Mark Purcell asked for the 30-minute forecast
        to be compared against the relevant 6x 5-minute realised
        intervals, and then chose auto-discovery over a wizard field
        ("proceed with auto discovery") -- consistent with #495 and
        #768, and with #449 tracking that wizard as already too large.

        **Why matching this suffix is not the region-name hardcoding
        this project already fixed once.** `const.py` records that
        hardcoding one specific region's entity (`sensor.aemo_nem_qld1_
        ...`) was a real bug: a NSW household could never reach it.
        This matches the SUFFIX only, so every region resolves through
        the identical code path and nobody's region is privileged.

        Exactly one usable candidate, or nothing. A household running
        more than one AEMO integration genuinely has two answers, and
        picking whichever sorts first would tag every comparison with a
        silently-chosen source -- the same confidently-wrong shape
        #768's power-sensor discovery refuses, for the same reason.

        Unusable states are filtered out BEFORE the count, so "exactly
        one" means exactly one sensor that can actually answer -- the
        correction v0.94.300 had to make to the geocoded discovery
        above, applied here from the start rather than after a deploy
        surfaced it.

        The rule itself lives in `sensor_discovery.py` so the tests can
        call the shipped code rather than a copy of it (nimbus issue
        #954) -- this method is now only the `hass.states` read.
        """
        return sensor_discovery.discover_aemo_30min_forecast_sensor(
            self.hass.states.async_all("sensor")
        )


class NimbusTopologyConfigSensor(SensorEntity):
    """Bridges Power Source / PV String / Battery Tower subentries
    (config_entries.subentries) plus the hub-level switchboard fields
    (entry.options) out to a plain sensor -- same root reason
    NimbusSolverConfigSensor exists (2026-08-23): neither
    config_entries.subentries nor .options is exposed via HA's plain
    REST API, and nimbus-topology-card.js's own live-discovery mechanism
    (_discoverLoads()) only works for subentry types that publish a
    real forecast sensor to scan hass.states for -- these three
    genuinely don't (pure wiring metadata, no coordinator at all).

    One per hub, not per subentry -- unlike NimbusForecastSensor (one
    real entity per load, since each load genuinely has its own
    forecast to publish), there's nothing per-subentry worth its own
    HA entity here; the topology card needs the whole wiring picture
    in one read, not N separate small sensors it would have to
    reassemble itself.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "topology_config"
    _attr_entity_category = None  # a real, actively-read data source, not a diagnostic

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_topology_config"
        self.entity_id = "sensor.nimbus_topology_config"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    def _resolve_live_number(self, key: str) -> float | None:
        """Real current value of a live number.nimbus_solver_* entity,
        resolved via the entity registry's own unique_id lookup -- the
        same technique/reasoning as NimbusSolverConfigSensor._resolve()
        (nimbus issue #343): number.py pins its unique_id to
        f"{entry.entry_id}_{key}" but its own self.entity_id to a
        non-entry-scoped literal, so a name collision (a
        remote_homeassistant mirror, an orphaned registry row) can bump
        the real entity to a `_2`-suffixed name -- the registry lookup
        still finds it correctly; the guessed literal wouldn't.
        """
        unique_id = f"{self._entry.entry_id}_{key}"
        real_id = er.async_get(self.hass).async_get_entity_id(
            "number", DOMAIN, unique_id
        )
        entity_id = real_id if isinstance(real_id, str) else f"number.nimbus_{key}"
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (None, "unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except ValueError:
            return None

    def _derive_topology(self) -> tuple[list[dict], list[dict], list[dict]]:
        """Synthesize a topology directly from the Solver's own config
        and any `battery_participant` subentries when no real Topology
        subentry exists yet -- nimbus issue #575 (Mark Purcell): every
        entity this needs (battery power/SoC, solar, per-participant EV
        batteries) is already sitting in the hub's own Solver config, so
        a household shouldn't have to re-type all of it into the
        Topology wizard just to get the card to draw something. Every
        entry here carries `derived: true` (real entries never do) so a
        consumer can label it, and so a real Topology subentry added
        later for the same physical device is understood to replace the
        derived stand-in rather than draw alongside it -- enforced by
        this class only ever calling this method when there are zero
        real Power Source subentries in the first place (see
        extra_state_attributes below).

        Grid is deliberately NOT derived here -- the Solver has no grid-
        power input to derive from; #554 (Energy dashboard) or a real
        `power_signal` subentry with signal_role "grid" are the only
        legitimate future sources, per #575's own point 4.
        """
        options = self._entry.options
        battery_sensor = options.get(CONF_SOLVER_BATTERY_POWER_SENSOR)
        solar_sensor = options.get(CONF_SOLVER_SOLAR_POWER_SENSOR)
        soc_sensor = options.get(CONF_SOLVER_BATTERY_SOC_SENSOR)

        power_sources: list[dict] = []
        pv_strings: list[dict] = []
        battery_towers: list[dict] = []

        # The home inverter -- only if the Solver actually holds at
        # least one of the two power sensors this derives from; nothing
        # to draw at all from a genuinely unconfigured Solver.
        if battery_sensor or solar_sensor:
            home_id = "derived_home"
            power_sources.append(
                {
                    "subentry_id": home_id,
                    CONF_POWER_SOURCE_NAME: "Nimbus",
                    CONF_POWER_SOURCE_BATTERY_SENSOR: battery_sensor,
                    CONF_POWER_SOURCE_DC_SENSOR: solar_sensor,
                    "derived": True,
                }
            )
            if solar_sensor:
                pv_strings.append(
                    {
                        "subentry_id": "derived_home_pv",
                        CONF_PV_STRING_ENTITY: solar_sensor,
                        CONF_PV_STRING_LABEL: None,
                        CONF_PV_STRING_POWER_SOURCE: home_id,
                        "derived": True,
                    }
                )
            if soc_sensor:
                battery_towers.append(
                    {
                        "subentry_id": "derived_home_tower",
                        "title": "Nimbus",
                        CONF_BATTERY_TOWER_SOC_SENSOR: soc_sensor,
                        CONF_BATTERY_TOWER_SOH_SENSOR: None,
                        CONF_BATTERY_TOWER_VOLTAGE_SENSOR: None,
                        CONF_BATTERY_TOWER_TEMPERATURE_SENSOR: None,
                        CONF_BATTERY_TOWER_POWER_SOURCE: home_id,
                        # Real Battery Tower subentries have no capacity
                        # field of their own today (#575's own table) --
                        # the derived tower's capacity comes from the
                        # live solver number instead, per #575 point 1.
                        "capacity_kwh": self._resolve_live_number(
                            CONF_SOLVER_BATTERY_CAPACITY_KWH
                        ),
                        "derived": True,
                    }
                )

        participant_sources, participant_towers = self._participant_topology()
        power_sources.extend(participant_sources)
        battery_towers.extend(participant_towers)
        return power_sources, pv_strings, battery_towers

    def _participant_topology(self) -> tuple[list[dict], list[dict]]:
        """One additional Power Source + Battery Tower pair per EV/
        battery_participant subentry (#563) -- the shared-charger
        group name is used as the derived source's name when set,
        since that's the real physical inverter/charger the
        participant shares, not the participant's own identity.

        Drawn on every install, including one with real Topology
        subentries: a battery participant has no Topology subentry of its
        own to be drawn from, so leaving it to the derived path alone hid
        the EV from any household that had set up its inverters."""
        power_sources: list[dict] = []
        battery_towers: list[dict] = []
        for subentry in self._entry.subentries.values():
            if subentry.subentry_type != SUBENTRY_TYPE_BATTERY_PARTICIPANT:
                continue
            data = subentry.data
            participant_id = subentry.subentry_id
            participant_name = data.get(CONF_BATTERY_PARTICIPANT_NAME) or participant_id
            source_name = (
                data.get(CONF_BATTERY_PARTICIPANT_SHARED_CHARGER_GROUP)
                or participant_name
            )
            source_id = f"derived_{participant_id}"
            power_sources.append(
                {
                    "subentry_id": source_id,
                    CONF_POWER_SOURCE_NAME: source_name,
                    CONF_POWER_SOURCE_BATTERY_SENSOR: data.get(
                        CONF_BATTERY_PARTICIPANT_POWER_SENSOR
                    ),
                    CONF_POWER_SOURCE_DC_SENSOR: None,
                    "derived": True,
                    "participant": True,
                    "power_positive_is_charge": bool(
                        data.get(CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE)
                    ),
                }
            )
            battery_towers.append(
                {
                    "subentry_id": f"{source_id}_tower",
                    "title": participant_name,
                    CONF_BATTERY_TOWER_SOC_SENSOR: data.get(
                        CONF_BATTERY_PARTICIPANT_SOC_SENSOR
                    ),
                    CONF_BATTERY_TOWER_SOH_SENSOR: None,
                    CONF_BATTERY_TOWER_VOLTAGE_SENSOR: None,
                    CONF_BATTERY_TOWER_TEMPERATURE_SENSOR: None,
                    CONF_BATTERY_TOWER_POWER_SOURCE: source_id,
                    "capacity_kwh": data.get(CONF_BATTERY_PARTICIPANT_CAPACITY_KWH),
                    "derived": True,
                }
            )
        return power_sources, battery_towers

    def _real_topology_lists(self) -> tuple[list[dict], list[dict], list[dict]]:
        """The three real Topology-wizard-subentry lists, exactly as
        grouped before nimbus issue #575 -- broken out on its own so
        native_value and extra_state_attributes below share one real
        computation and one real/derived gating decision instead of
        two that could silently drift apart."""
        power_sources, pv_strings, battery_towers = [], [], []
        for subentry in self._entry.subentries.values():
            if subentry.subentry_type == SUBENTRY_TYPE_POWER_SOURCE:
                power_sources.append(
                    {
                        "subentry_id": subentry.subentry_id,
                        **{k: subentry.data.get(k) for k in _POWER_SOURCE_KEYS},
                    }
                )
            elif subentry.subentry_type == SUBENTRY_TYPE_PV_STRING:
                pv_strings.append(
                    {
                        "subentry_id": subentry.subentry_id,
                        **{k: subentry.data.get(k) for k in _PV_STRING_KEYS},
                    }
                )
            elif subentry.subentry_type == SUBENTRY_TYPE_BATTERY_TOWER:
                # A Battery Tower has no name field, so its title (derived
                # from the SoC sensor's name, e.g. "Battery Tower 2") is
                # published: without it the card numbered towers per
                # inverter and lost which physical tower was which.
                battery_towers.append(
                    {
                        "subentry_id": subentry.subentry_id,
                        "title": subentry.title,
                        **{k: subentry.data.get(k) for k in _BATTERY_TOWER_KEYS},
                    }
                )
        # By name, 2 before 10, not in the order they were added: a home that added
        # its towers as 2, 4, 1, 3 saw them drawn that way (household, 28 Dec 2026).
        battery_towers.sort(
            key=lambda t: [
                int(part) if i % 2 else part.casefold()
                for i, part in enumerate(re.split(r"(\d+)", str(t["title"] or "")))
            ]
        )
        return power_sources, pv_strings, battery_towers

    def _topology_lists(self) -> tuple[list[dict], list[dict], list[dict]]:
        """Real Topology-wizard lists, or a derived topology (#575) when
        NONE of the three real lists have anything at all -- a household
        with even one real Power Source, PV String, or Battery Tower
        keeps exactly today's behaviour, no mixing real + derived.
        Gating on power_sources alone would wipe out a real (if
        orphaned/wizard-in-progress) PV String or Battery Tower that
        exists with no Power Source alongside it -- confirmed by a
        pre-existing test in this file that has exactly that shape.

        Battery participants (an EV) are added to the real lists too:
        they have no Topology subentry of their own, so they are never a
        stand-in for one.
        """
        power_sources, pv_strings, battery_towers = self._real_topology_lists()
        if not (power_sources or pv_strings or battery_towers):
            return self._derive_topology()
        if not power_sources:
            # PV Strings or Battery Towers but no Power Source (Find my panels makes PV
            # Strings for the solar forecaster; or the Power Source they named was
            # deleted): the home stand-in is still derived and they are drawn under it, in
            # place of its own solar sensor or battery, so nothing is drawn twice and the
            # home system never vanishes. With no Power Source, every assignment they
            # carry points nowhere, so all of them go under the stand-in.
            derived, derived_pv, derived_towers = self._derive_topology()
            if any(p["subentry_id"] == "derived_home" for p in derived):
                strings = [
                    {**p, CONF_PV_STRING_POWER_SOURCE: "derived_home"}
                    for p in pv_strings
                ] or [p for p in derived_pv if p["subentry_id"] == "derived_home_pv"]
                towers = [
                    {**t, CONF_BATTERY_TOWER_POWER_SOURCE: "derived_home"}
                    for t in battery_towers
                ] or [
                    t
                    for t in derived_towers
                    if t["subentry_id"] == "derived_home_tower"
                ]
                rest = [
                    t
                    for t in derived_towers
                    if t["subentry_id"] != "derived_home_tower"
                ]
                return derived, strings, towers + rest
        participant_sources, participant_towers = self._participant_topology()
        return (
            power_sources + participant_sources,
            pv_strings,
            battery_towers + participant_towers,
        )

    @property
    def native_value(self) -> int:
        """Count of Power Source (inverter) entries currently presented
        -- real if any real Topology subentry exists, derived otherwise
        (#575) -- the one number that answers "is there anything here
        at all" without a caller needing to inspect the attribute lists
        first. Always matches extra_state_attributes' own power_sources
        list below (same _topology_lists() call), never computed
        separately."""
        return len(self._topology_lists()[0])

    def _controllable_loads(self) -> list[dict]:
        """One entry per controllable_load subentry, with the entity_ids of
        its own Commanded State / Status / today's planned, delivered and
        target sensors, resolved through the registry by unique_id.

        Household, 23 Oct 2026 (clean install): the Topology card lists
        every `load` subentry from its forecast sensor, but a controllable
        load publishes no forecast, so a heat pump, pool pump or HWS under
        Nimbus's control was missing from the diagram altogether."""
        hass = getattr(self, "hass", None)
        registry = er.async_get(hass) if hass is not None else None

        def entity(subentry_id: str, suffix: str) -> str | None:
            if registry is None:
                return None
            found = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{subentry_id}_{suffix}"
            )
            return found if isinstance(found, str) else None

        out: list[dict] = []
        for subentry in self._entry.subentries.values():
            if subentry.subentry_type != SUBENTRY_TYPE_CONTROLLABLE_LOAD:
                continue
            data = subentry.data
            sid = subentry.subentry_id
            out.append(
                {
                    "subentry_id": sid,
                    "name": data.get(CONF_CONTROLLABLE_LOAD_NAME) or subentry.title,
                    "device_entity": data.get(CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY),
                    "power_sensor": data.get(CONF_CONTROLLABLE_LOAD_POWER_SENSOR),
                    "max_power_kw": data.get(CONF_DEFERRABLE_MAX_POWER_KW),
                    "commanded_state": entity(sid, "commanded_state"),
                    "status": entity(sid, "status"),
                    "planned_today": entity(sid, "planned_today"),
                    "delivered_today": entity(sid, "delivered_today"),
                    "target_today": entity(sid, "target_today"),
                }
            )
        out.sort(key=lambda c: str(c["name"]))
        return out

    @property
    def extra_state_attributes(self) -> dict:
        power_sources, pv_strings, battery_towers = self._topology_lists()
        return {
            "power_sources": power_sources,
            "pv_strings": pv_strings,
            "battery_towers": battery_towers,
            "controllable_loads": self._controllable_loads(),
            "switchboard": {k: self._entry.options.get(k) for k in _SWITCHBOARD_KEYS},
            "forecaster_meters": self._forecaster_meters(),
        }

    def _forecaster_meters(self) -> dict:
        """The grid meter and battery power the Forecaster step already
        names, for the card to use where nothing else has.

        Household, 23 Oct 2026 (clean install): the Switchboard wizard no
        longer asks for a grid meter or battery power sensor (a Power
        Signal's role replaced them), so an install whose signals were left
        at role "other" drew an empty Grid box. Kept apart from
        `switchboard` on purpose: a filled switchboard field means the
        wizard holds the Topology settings and the card's own YAML
        switchboard is ignored (#1702); a fallback must not trigger that."""
        options = self._entry.options
        return {
            "grid_meter": options.get(CONF_GRID_SENSOR),
            "battery_power": options.get(CONF_BATTERY_SENSOR)
            or options.get(CONF_SOLVER_BATTERY_POWER_SENSOR),
        }


class NimbusHealthReportSensor(SensorEntity):
    """Always-on "what's failing, what's flatlined, what's not running"
    health report (2026-08-25, direct ask: "at all times log any errors
    from nimbus - in full and extra detailed diagnostics file... i wanna
    know what fails and what flatlines and what is not running").

    One per hub, same "pure wiring/status metadata, no coordinator of
    its own" pattern as NimbusTopologyConfigSensor above -- this reads
    the health.py log buffer (always populated, independent of whether
    this entity itself has ever been polled) plus every forecastable
    subentry's own already-published coordinator data, so its own
    attributes are current on every read with no separate update-
    listener plumbing needed here either.

    native_value is a plain ERROR-level count from the last WARNING+
    entries this process has captured -- a real household can eyeball
    "0" and move on, or see a nonzero count and know to look at
    recent_errors before digging into any one subentry's own forecast
    sensor.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "health_report"
    _attr_entity_category = None  # a real, actively-read data source, not a diagnostic
    # Kept out of the recorder: the recent error and warning lists and
    # per-subentry status are live diagnostics and pushed the row past the
    # 16 KB cap, and generated_at changes on every read, which made every
    # poll a new row (nimbus #362). never_trained stays recorded.
    _unrecorded_attributes = frozenset(
        {"recent_errors", "recent_warnings", "subentry_status", "generated_at"}
    )

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_health_report"
        self.entity_id = "sensor.nimbus_health_report"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    @property
    def native_value(self) -> int:
        return health.count_recent_log_entries(min_level=logging.ERROR)

    @property
    def extra_state_attributes(self) -> dict:
        coordinators = self._entry.runtime_data or {}
        # "Not running" -- a subentry whose model has NEVER trained at
        # all (cold-start still in progress, or genuinely stuck: e.g.
        # the solar-sensor 1000x-unit bug found live on devhub, which
        # keeps a signal at exactly 0 training points forever, not just
        # slowly). Deliberately a plain boolean fact (trained_at is
        # None), not a guessed time-based threshold -- this project has
        # already been burned once by a hardcoded staleness threshold
        # elsewhere; "has it EVER produced a real model" needs no
        # threshold to be a genuine, unambiguous signal.
        never_trained = []
        subentry_status = []
        for subentry in self._entry.subentries.values():
            if subentry.subentry_type not in _FORECASTABLE_SUBENTRY_TYPES:
                continue
            coordinator = coordinators.get(subentry.subentry_id)
            data = (coordinator.data if coordinator else None) or {}
            status = {
                "subentry_id": subentry.subentry_id,
                "title": subentry.title,
                "mode": data.get("mode", "unscheduled"),
                "training_points": data.get("training_points", 0),
                "model_trained_at": data.get("trained_at"),
                "forecast_origin": data.get("forecast_origin"),
                "forecast_readiness": data.get("forecast_readiness"),
                "forecast_point_count": len(data.get("forecast", [])),
                # 2026-08-25, nimbus issue #187 (Mark Purcell, real-
                # install ask): a positive "am I watching, what's my
                # current ratio" signal, not just a silent WARNING that
                # only appears once something is already wrong.
                "residual_drift_status": data.get("residual_drift_status"),
                "forecast_skill": data.get("forecast_skill"),
            }
            subentry_status.append(status)
            # nimbus #1575: a deterministic Load forecasts from its
            # configured rule with no model, so it is ready, not "never
            # trained" -- the status sensor would otherwise say "Learning"
            # about a Load that needs no learning at all.
            if (
                status["model_trained_at"] is None
                and status["forecast_readiness"] != "ready"
            ):
                never_trained.append(
                    {"subentry_id": subentry.subentry_id, "title": subentry.title}
                )
        return {
            "recent_errors": health.get_recent_log_entries(
                min_level=logging.ERROR, limit=20
            ),
            "recent_warnings": health.get_recent_log_entries(
                min_level=logging.WARNING, limit=20
            ),
            "never_trained": never_trained,
            "subentry_status": subentry_status,
            "generated_at": datetime.now(UTC).isoformat(),
        }


def _errors_in_the_last_hour(health_state: Any) -> int:
    """The Health Report's errors less than an hour old.

    The report keeps every error until a restart, and the status counted all
    of them: one failed step at 10:37 read "Needs attention" until the next
    restart, almost a day later, with every plan since a good one (household,
    28 Dec 2026). Now a quiet hour clears it; the report keeps the error.
    A report without the list counts as its number, as before."""
    errors = health_state.attributes.get("recent_errors")
    if errors is None:
        try:
            return int(health_state.state)
        except (TypeError, ValueError):
            return 0
    since = datetime.now(UTC) - timedelta(hours=1)
    fresh = 0
    for item in errors:
        try:
            fresh += datetime.fromisoformat(str(item["timestamp"])) >= since
        except (KeyError, TypeError, ValueError):
            fresh += 1  # an error of unknown age still counts
    return fresh


class NimbusStatusSensor(SensorEntity):
    """nimbus issue #450 (Mark Purcell, sub-issue of #448): a single,
    plain-language "is this working?" answer in front of the 13+ other
    sensors (each carrying its own jargon -- EPR, regret, tracking
    fidelity, theoretical maximum yield, salvage value, cost band width)
    that a household would otherwise have to already understand before
    they could tell whether Nimbus is doing what it should.

    Deliberately a PRESENTATION layer only, per #450's own explicit
    scope: reads the same "one per hub" sensors already registered in
    this module (sensor.nimbus_solver_config's own `state`, sensor.
    nimbus_health_report's own native_value/never_trained, sensor.
    nimbus_solver_battery_forecast's own `status` attribute) via
    self.hass.states.get() -- the same live entity states any dashboard
    card already reads -- rather than recomputing or duplicating any of
    those sensors' own scoring logic. Every existing sensor stays
    exactly as-is underneath; this adds one thing in front, it doesn't
    replace or simplify anything already exposed.

    Same "pure wiring/status metadata, no coordinator of its own"
    pattern as NimbusHealthReportSensor/NimbusTopologyConfigSensor
    above -- current on every read with no separate update-listener
    plumbing, and no coordinator of its own to keep in sync.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "status"
    _attr_entity_category = None  # the front-page answer, not a diagnostic
    # whats_new is the Help panel's release list (help_tab.WHATS_NEW): large
    # and fixed per release, so not recorded.
    _unrecorded_attributes = frozenset(
        {"generated_at", "whats_new", "settings_changes"}
    )

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_status"
        self.entity_id = "sensor.nimbus_status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    def _evaluate(self) -> tuple[str, str]:
        """Returns (state, reason). Checked in priority order -- the
        first real, currently-true condition wins, same "one honest
        answer, not a jargon dump" reasoning the issue itself asks for.
        Every branch here reads an EXISTING sensor's own already-
        published state/attributes; nothing here is a new scoring
        mechanism.
        """
        config_state = self.hass.states.get("sensor.nimbus_solver_config")
        if config_state is not None and (
            config_state.state in ("unknown", "unavailable")
            or config_state.attributes.get("restoring")
        ):
            return (
                "Starting",
                (
                    "Nimbus is starting and restoring its settings; this takes "
                    "up to a minute."
                ),
            )
        if config_state is None or config_state.state != "configured":
            return (
                "Not yet configured",
                (
                    "Run the Solver settings wizard (Configure -> Solver settings) "
                    "to finish setup."
                ),
            )

        health_state = self.hass.states.get("sensor.nimbus_health_report")
        if health_state is not None:
            never_trained = health_state.attributes.get("never_trained") or []
            if never_trained:
                names = ", ".join(
                    str(item.get("title", "?")) for item in never_trained[:3]
                )
                more = (
                    f" (+{len(never_trained) - 3} more)"
                    if len(never_trained) > 3
                    else ""
                )
                return (
                    "Learning",
                    (
                        f"Still building initial models for: {names}{more}. "
                        "This resolves on its own once enough real history "
                        "has been recorded."
                    ),
                )
            error_count = _errors_in_the_last_hour(health_state)
            if error_count > 0:
                return (
                    "Needs attention",
                    (
                        f"{error_count} error(s) logged in the last hour -- see "
                        "Health Report for detail."
                    ),
                )

        forecast_state = self.hass.states.get("sensor.nimbus_solver_battery_forecast")
        if forecast_state is not None:
            solver_status = forecast_state.attributes.get("status")
            if solver_status is not None and solver_status != "optimal":
                return (
                    "Needs attention",
                    (
                        f"Solver plan is '{solver_status}', not optimal -- "
                        "see Battery Forecast's own binding_constraint_now "
                        "attribute for detail."
                    ),
                )

        return ("Working well", "No known issues right now.")

    @property
    def native_value(self) -> str:
        state, _ = self._evaluate()
        return state

    @property
    def extra_state_attributes(self) -> dict:
        _, reason = self._evaluate()
        return {
            "reason": reason,
            "generated_at": datetime.now(UTC).isoformat(),
            "whats_new": _WHATS_NEW,
            # nimbus issue #2656: the latest setting changes (all of them are in
            # the diagnostics download), newest last.
            "settings_changes": settings_history.recent(self._entry.entry_id),
        }


# The Help tab's "What's new" panel reads this live (help_tab.whats_new_markdown).
_WHATS_NEW = help_tab.whats_new_attribute()


class NimbusSolverPriceResponseLatencySensor(SensorEntity):
    """Issue #294 (Mark Purcell, 2026-08-31): a first-class, continuously
    observable version of the "REST-poll two sensors and diff timestamps"
    measurement Mark had to do by hand to verify issue #232's
    `solve_on_price_change` fix. Without this, that latency is only ever
    knowable by manually correlating a price sensor's `last_changed`
    against `sensor.nimbus_solver_battery_forecast.last_updated` -- fine
    for a one-off verification, useless as an ongoing health signal or a
    regression-bisection tool after touching `_configure_price_watcher`,
    `solver_runtime.async_run_solve`, or the phase-locked cron scheduler.

    Updated ONLY on an event-driven (price_change) solve -- a cron- or
    startup-triggered solve leaves this sensor at its last event-driven
    value, per Mark's own explicit design in #294 ("the sensor sits at
    its last event-driven value"), since neither of those has a
    meaningful "time since the price actually changed" to report. See
    solver_runtime.record_solve_completed()'s own docstring for where
    that distinction is actually enforced -- this class just renders
    whatever it's handed.

    One per hub -- there is only ever one price-response pipeline per
    hub (issue #244's phase-locked cron + issue #256's optional price
    watcher both operate hub-wide, not per-subentry).

    `state_class: measurement` (Mark's own explicit "preferred" choice
    over a bare attribute on an existing sensor) is what makes this
    recordable into HA's long-term statistics, so a plain ApexCharts/
    history-graph card can chart it with zero Grafana/InfluxDB detour --
    see #294's own "Rejected for that reason" note on the attribute-only
    alternative.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "solver_price_response_latency"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_entity_category = None  # a real, actively-read health signal

    # ~4h of real history at the observed ~5-min event-driven-solve
    # cadence (one price tick per NEM boundary) -- enough for a
    # meaningful p50/p90/max without the deque growing unbounded across
    # a long-running process. Mark's own proposal only ever said "rolling
    # stats (optional)" with no specific window; this is a deliberately
    # conservative, small choice, easy to widen later if a real need for
    # a longer lookback ever surfaces.
    _ROLLING_WINDOW = 50

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_solver_price_response_latency"
        self.entity_id = "sensor.nimbus_solver_price_response_latency"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        self._latency_s: float | None = None
        self._last_price_change_at: str | None = None
        self._last_solve_at: str | None = None
        self._trigger_source: str | None = None
        self._triggering_entity: str | None = None
        self._debounce_s: float | None = None
        self._recent: deque[float] = deque(maxlen=self._ROLLING_WINDOW)

    @property
    def native_value(self) -> float | None:
        return self._latency_s

    @property
    def extra_state_attributes(self) -> dict:
        recent = sorted(self._recent)
        p50 = p90 = latency_max = None
        if recent:
            p50 = recent[len(recent) // 2]
            p90 = recent[min(len(recent) - 1, int(len(recent) * 0.9))]
            latency_max = recent[-1]
        return {
            "last_price_change_at": self._last_price_change_at,
            "last_solve_at": self._last_solve_at,
            "trigger_source": self._trigger_source,
            "triggering_entity": self._triggering_entity,
            "debounce_s": self._debounce_s,
            "p50_recent": p50,
            "p90_recent": p90,
            "max_recent": latency_max,
            "sample_count": len(recent),
        }

    @callback
    def record(
        self,
        *,
        latency_s: float | None,
        trigger_source: str,
        triggering_entity: str | None,
        price_change_at: datetime | None,
        solve_at: datetime | None,
        debounce_s: float | None,
    ) -> None:
        """Called by solver_runtime.record_solve_completed() -- always
        from the event loop (see that function's own docstring for why
        this needs no thread-hop, unlike _NimbusSolverPushSensor's own
        update_from_solver(), which is reached via hass.add_job() from a
        genuinely different call context)."""
        self._latency_s = round(latency_s, 3) if latency_s is not None else None
        self._last_price_change_at = (
            price_change_at.isoformat() if price_change_at is not None else None
        )
        self._last_solve_at = solve_at.isoformat() if solve_at is not None else None
        self._trigger_source = trigger_source
        self._triggering_entity = triggering_entity
        self._debounce_s = debounce_s
        if latency_s is not None:
            self._recent.append(latency_s)
        # Same "entity not added to hass yet" guard as _NimbusSolverPush
        # Sensor.update_from_solver() -- see that method's own docstring
        # for why this is a real, expected race, not a defensive
        # afterthought.
        if self.hass is not None:
            self.async_write_ha_state()


# nimbus #2891: a daily report is about yesterday, so one late plan does not
# make it old. Plans are normally 5 minutes apart, which is also the push
# sensors' own limit: two plans and one cycle, as flex telemetry (#2123).
_DAILY_REPORT_STALE_SECONDS = 2 * 5 * 60 + 60


class _NimbusSolverPushSensor(SensorEntity, RestoreEntity):
    """Shared base for the hub-level Solver-output sensors migrated in
    issue #55.

    Both subclasses are pushed into HA on each solve via
    solver_writer.ha_post_state() -> the dispatch table registered in
    async_setup_entry() below, which routes through update_from_solver()
    here instead of the raw states.async_set() fallback. This is the
    "PURE INTEGRATION seam" that solver_writer.py's module docstring
    already advertises -- see _ENTITY_UPDATE_HANDLERS over there for the
    full story.

    Held here (not folded into NimbusSolverConfigSensor) because Solver
    Config resolves its own value/attributes live from entry.options and
    a handful of number.*/switch.* helpers -- it is pull-based and does
    not need a push channel at all. The two entities below are pure
    solve outputs (the LP produces them fresh every cycle), so a push
    handler is the honest fit for them.

    _attr_device_class / _attr_state_class / _attr_native_unit_of_
    measurement are set at class-attribute time (subclass overrides
    below), so the unit comes from the SensorEntity contract rather than
    from a raw attribute the state machine happens to have been handed
    (issue #61).

    **How that interacts with the Recorder, because #890 got re-derived
    wrong twice in one session and this is the durable answer.**

    HA applies `_unrecorded_attributes` only through `state.state_info`
    (`recorder/db_schema.py::shared_attrs_bytes_from_event`): absent it,
    the exclusion set falls back to `ALL_DOMAIN_EXCLUDE_ATTRS` and, if
    the resulting payload exceeds 16 KB, the **entire** attribute row is
    dropped -- `unit_of_measurement` with it, which then suppresses
    long-term statistics against the previously-compiled unit.

    `state_info` is present only on states written **by the entity**. On
    the native path that is what happens: `ha_post_state()` routes
    through `update_from_solver()` -> `async_write_ha_state()`, so
    `forecast` (17.6 KB of the ~19.3 KB payload) is excluded and ~1.7 KB
    is recorded. Both of this class's big entity_ids are also in
    `_NATIVE_MANAGED_ENTITY_IDS`, so a missing handler SKIPS the push
    rather than raw-writing it.

    Which makes the oversize warning a useful signal rather than a
    defect: **if `recorder.db_schema` logs "State attributes for
    <one of these> exceed maximum size", the writer is not this entity.**
    Check `solve_diagnostics`' key count on the state -- current code
    emits **twenty-three**; fewer means stale or external code wrote it, which
    is a deployment problem, not this class's. That check has caught three
    wrong conclusions about live behaviour in a single session.

    nimbus issue #1179: this number is a fingerprint of the shipped code, so
    it moves whenever a key is added -- and it read "seven" while the code
    emitted ten. Three keys behind, silently, which would have read a
    CURRENT install as stale: the exact inversion of what the check is for.
    Measured against the live reference household 2026-09-27 (ten keys,
    v0.94.426) before being corrected here, and
    `tests/test_gates_source_and_docs.py` (its #1179 section) now pins this
    sentence to the source so the two cannot drift apart again in silence.
    """

    _attr_has_entity_name = True
    # A push entity with no update method, so it is never polled (nimbus
    # #302). Polling it made the quality report flap to "unknown".
    _attr_should_poll = False
    # Annotated `| None` rather than left to inference, matching what
    # `SensorEntity` itself declares. Inference from the assigned value
    # narrows each of these to the concrete enum/unit, so every subclass
    # that legitimately clears one -- NimbusSolverQualityReportSensor's
    # `device_class = None` (a percentage is not a device class), and
    # NimbusFlexTelemetrySensor, whose state is a timestamp string and
    # which clears all four -- reads as an incompatible override. Pure
    # typing: no assigned value changes, so no runtime behaviour does.
    _attr_device_class: SensorDeviceClass | None = SensorDeviceClass.POWER
    _attr_state_class: SensorStateClass | str | None = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement: str | None = UnitOfPower.KILO_WATT
    # Same finding as NimbusForecastSensor above: without this, HA's own
    # history-graph tooltips (and any UI computing a rolling average
    # across already-rounded points) show raw binary floating-point
    # noise ("0.152000000000000020" instead of "0.152").
    _attr_suggested_display_precision: int | None = 3
    # Recorder's own 16 KB per-attribute limit (see issue #59) -- the
    # 96h tiered-grid forecast list, at 15-minute resolution for the
    # first 24h and hourly after that, regularly exceeds that cap. The
    # forecast is a projection, not a historical fact worth keeping in
    # the long-term stats database, so unrecording it silences the real
    # bytes-truncated warning without losing anything a user actually
    # needs later. "batteries" (nimbus issue #563 item 5) joins it for
    # the identical reason -- a per-participant COPY of the same
    # per-period series, only present on sensor.nimbus_solver_battery_
    # forecast (harmless, unused key for sensor.nimbus_household_load_
    # total_forecast, the other _NimbusSolverPushSensor instance).
    # "stochastic_paths" (nimbus #1797): three scenarios' battery % ahead,
    # a projection like `forecast`. "price_consolidation" (nimbus #1786):
    # each source's running error and, for the Solver tab's Price sources
    # table, every source's next 24 prices -- a live display over 2 KB, not
    # history (caught by test_solver_push_attribute_size_budget, #625).
    # "rrp_crosscheck" (nimbus #2190): a live comparison, not history.
    _unrecorded_attributes = frozenset(
        {
            "forecast",
            "batteries",
            "stochastic_paths",
            "price_consolidation",
            "rrp_crosscheck",
            # nimbus #2289 item 2: recomputed every solve and read only from
            # the live state (Solver tab, Help), never from history. With
            # them, each recorder row was ~5 KB, written every 15-30 s.
            "solar_quantile_calibration",
            "cost_breakdown_by_day",
            # nimbus #2684: period 0's binding constraints, a list that
            # changes with every solve (at most 12 rows, about 2 KB). Read
            # from the live state; the single-figure shadow prices beside it
            # stay recorded.
            "binding_constraints_now",
            # The last days of the curtailment record
            # (solver_inputs/curtailment.py): kept in its own file, shown
            # from the live state.
            "curtailment_record",
        }
    )

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        # nimbus issue #972: the running version, published as an
        # ATTRIBUTE and not only inside DeviceInfo. DeviceInfo is not
        # readable from a state read, a template, or the REST API, so it
        # cannot answer "which install produced this reading".
        #
        # Found the hard way on a real install: a remote_homeassistant
        # mirror of ANOTHER Nimbus had claimed the canonical
        # `sensor.nimbus_household_load_total_forecast` /
        # `sensor.nimbus_solver_battery_forecast` entity_ids, so reading
        # them to validate a release read the OTHER install's output --
        # which was three versions behind. The tell was an attribute
        # missing that the local code unconditionally emits, which is a
        # coincidence, not a method. This makes it a one-line check:
        # compare `nimbus_version` against the version you just deployed.
        self._sw_version = sw_version
        self._attr_unique_id = f"{entry.entry_id}_{self._UNIQUE_ID_SUFFIX}"
        # Fixed entity_id (same technique/reasoning as NimbusSolverConfigSensor
        # and NimbusForecastSensor above) -- external readers depend on
        # the well-known name, and preserving the existing entity_id
        # here is the whole reason this migration is safe (long-term
        # stats and history keep flowing to the same entity_id).
        self.entity_id = f"sensor.{self._UNIQUE_ID_SUFFIX}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        # None until the first solve completes -- HA is fine with None
        # here (the entity shows as "unknown" until the first push, no
        # different from the raw state machine's behaviour on a fresh
        # HA restart before the first solve tick fires).
        self._state: float | None = None
        self._attrs: dict = {}
        # Silver entity-unavailable: a push sensor with no coordinator turns
        # unavailable when its last push is older than _STALE_AFTER_SECONDS,
        # so a Solver that has stopped doesn't leave its last plan looking
        # current. Monotonic time, so only elapsed time counts.
        self._last_updated: float | None = None
        # Starts True, the value `available` already has for a new
        # instance: a None baseline let a sensor that was stale before the
        # first recheck never turn unavailable (nimbus #302).
        self._was_available: bool = True

    # Sized off __init__.py's own _SOLVER_INTERVAL (1 minute, the native
    # in-process runtime's real cadence -- this entity class is only
    # ever reached via that path, see the class docstring's own "only
    # while _NATIVE_HASS is set" note). 5x gives real headroom for one
    # or two slow/transient cycles (a genuinely busy host, a brief
    # coordinator hiccup) without false-flagging, while still catching
    # a truly stopped Solver well within a user-relevant window.
    _STALE_AFTER_SECONDS = 5 * 60

    # nimbus issue #983: whether this sensor's last value should survive
    # a Home Assistant restart.
    #
    # OFF by default, deliberately. The solver push sensors are rewritten
    # every ~30s cycle, so a blank one after a restart self-heals within
    # seconds -- and restoring them would actively hurt: a value that
    # outlives the solver is exactly what _STALE_AFTER_SECONDS exists to
    # expose, and pre-filling one at startup would hide a solver that
    # never came back.
    #
    # ON for the DAILY sensors. Their value is computed once per scored
    # day, so a restart blanks them until the next daily run -- up to 24
    # hours of "unknown" for a figure that was perfectly valid a moment
    # earlier, reported from a real install as vanishing "way too much".
    # Restoring is honest there because the value is a property of
    # YESTERDAY, not of the last few seconds.
    _RESTORE_ACROSS_RESTART = False

    @property
    def available(self) -> bool:
        """True before the first solve (a plain, honest "unknown" state
        -- distinct from "unavailable", which specifically means "this
        entity's data source is broken", not "hasn't started yet").
        False once a real staleness threshold has passed since the last
        successful push -- see _STALE_AFTER_SECONDS above."""
        if self._state is None:
            return True
        if self._last_updated is None:
            return True
        return (time.monotonic() - self._last_updated) < self._STALE_AFTER_SECONDS

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict:
        # nimbus issue #972: added HERE rather than at the ha_post_state
        # call sites, for two reasons. It covers every push sensor at
        # once, including any added later; and it is contributed by the
        # ENTITY, so it describes the install this entity belongs to
        # even if the attribute dict came from somewhere unexpected.
        #
        # A mirrored copy of this sensor on another HA instance carries
        # the ORIGIN install's value, which is exactly the point: on the
        # instance doing the reading, `nimbus_version` disagreeing with
        # the version just deployed is proof the entity_id resolved to
        # somebody else's sensor.
        #
        # Deliberately not overwriting a `nimbus_version` already in
        # `_attrs`: if a future publish path sets one, that is a more
        # specific claim than this generic fallback, and silently
        # replacing it would hide the disagreement rather than show it.
        #
        # nimbus #2684: what the last publish set beside its payload
        # (solver_shared.set_publish_extras) joins the same way. A key the
        # payload itself carries wins, for the reason just given.
        from . import solver_shared

        extras = solver_shared.live_extras(f"sensor.{self._UNIQUE_ID_SUFFIX}")
        if "nimbus_version" in self._attrs:
            return {**extras, **self._attrs} if extras else self._attrs
        return {**extras, **self._attrs, "nimbus_version": self._sw_version}

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Called on the event loop by solver_writer.ha_post_state()'s
        dispatch table (via hass.add_job) after each solve. Stores the
        fresh state and attributes and asks HA to publish them.

        @callback is not decoration, it's the actual fix for a real,
        live-breaking bug (issue #82, found by Mark Purcell's own real
        v0.73.0 install -- both push sensors stuck at `unknown` forever,
        every single solve tick crashing). Root cause: hass.add_job()
        inspects its target's own HassJob type to decide how to run it --
        a coroutine gets scheduled as a task, something marked @callback
        runs directly via loop.call_soon(), but a PLAIN, undecorated sync
        method (what this was, the whole time since PR #77 first shipped
        it) gets treated as potentially-blocking and dispatched to HA's
        executor THREAD POOL instead. Once there, this method's own
        async_write_ha_state() call below -- which genuinely requires the
        event loop -- raised RuntimeError on every single call, silently
        (HA logs "Future exception was never retrieved," not a crash
        anyone would necessarily notice without watching the log). This
        method has always been fast, non-blocking, pure state-machine
        work (matching async_write_ha_state()'s own @callback contract
        on Entity) -- @callback is the textbook-correct fix, not new
        behaviour.

        Silently drops the update if the entity has not been added to
        hass yet -- the very-first solve after a config-entry setup can
        in principle beat async_setup_entry to the punch by microseconds,
        and there is no honest way to publish a state through an entity
        HA doesn't know exists yet. The next solve tick (30 seconds
        later) will find the entity properly added and publish normally.
        The dispatch table is only ever queried while solver_shared.NATIVE.hass is
        set, so hass is guaranteed available here.
        """
        # nimbus #85 diagnostic (not root-caused): logs every push to this
        # method, so a later state=None overwrite can be told apart from one
        # that bypasses it.
        _LOGGER.debug(
            "Nimbus #85 trace: update_from_solver id=%x entity_id=%s state=%r "
            "attrs_keys=%s has_forecast=%s",
            id(self),
            self.entity_id,
            state,
            sorted(attributes.keys()) if attributes else attributes,
            "forecast" in attributes if attributes else False,
        )
        self._state = state
        self._attrs = attributes
        self._last_updated = time.monotonic()
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData | None:
        """The report itself, saved while the sensor is unavailable.

        Home Assistant keeps only the last state across a restart, and an
        unavailable one is empty: a restart at that moment lost the day and
        scored it again (nimbus #2891).
        """
        if not self._RESTORE_ACROSS_RESTART or self._state is None or self.available:
            return None
        return RestoredExtraData({"state": self._state, "attributes": self._attrs})

    async def _async_restore_last_value(self) -> None:
        """Re-adopt the last state this entity published before the
        restart (nimbus issue #983).

        Restores the numeric value AND the attributes, because for these
        sensors the attributes carry the report itself -- an EPR with no
        `latest_date` or `regret_dollars` beside it is not much use to a
        dashboard that was showing all three a moment earlier.

        HA-managed keys are dropped rather than restored: unit,
        device/state class and friendly name come from the entity's own
        class definition, and restoring a stale copy of them is how a
        renamed or re-united sensor ends up advertising last week's
        metadata.

        `nimbus_version` is deliberately NOT in that list any more
        (nimbus issue #1256). It used to be, on the reasoning that it
        "describes the running install, not the stored value" -- true of
        #972's entity-level fallback, and exactly what made the stamp
        lie. Dropping it here left the restored figures with no stamp,
        so `extra_state_attributes` re-injected the RUNNING version onto
        them. Measured on production 2026-09-26: a deploy at 10:38 AEST
        left all four restoring sensors stamped `0.94.420` against
        `generated_at` values of 00:00 / 00:00 / 00:00:13 / 06:06, every
        figure computed by v0.94.417.

        The four publishers now stamp it with the computation (see
        solver_writer._version_stamp()), so what is restored here is a
        claim about the figures, and restoring it is the whole point --
        it is no more "HA-managed" than `generated_at`, which was never
        dropped. #972's fallback still fires for any push sensor whose
        publisher does not stamp, and mirror detection is unaffected: a
        mirrored sensor carries the ORIGIN install's stamp either way.

        Never raises: a failed restore leaves the sensor exactly as it
        would have been without this method, which is the pre-#983
        behaviour rather than a new failure mode.
        """
        try:
            last = await self.async_get_last_state()
            if last is None:
                return
            state, attributes = last.state, last.attributes
            if state in (None, "", "unknown", "unavailable"):
                saved = await self.async_get_last_extra_data()
                if saved is None:
                    return
                state = saved.as_dict()["state"]
                attributes = saved.as_dict()["attributes"]
            self._state = float(state)
        except Exception:  # noqa: BLE001 - a restore must never block setup
            return
        self._attrs = {
            k: v
            for k, v in attributes.items()
            if k
            not in (
                "unit_of_measurement",
                "device_class",
                "state_class",
                "friendly_name",
                "icon",
            )
        }

    async def async_added_to_hass(self) -> None:
        """Real, easy-to-miss correctness point behind the staleness
        check above: HA's state machine is a cache -- `available`'s
        return value only ever reaches `hass.states` (and Recorder
        history) when something calls `async_write_ha_state()`.
        `update_from_solver()` is the only such call site, and it's only
        ever invoked BY a successful solve. If the Solver genuinely stops
        solving (the exact failure this whole fix targets), nothing
        would ever call `async_write_ha_state()` again, `available`
        would never get a chance to be re-evaluated, and the entity
        would keep showing its last cached state forever regardless of
        what the property itself would now return -- the original bug,
        completely un-fixed by the property alone. This periodic,
        self-driven re-check (same interval as _STALE_AFTER_SECONDS'
        own margin, /5, so a genuine staleness transition is caught
        within roughly one fifth of its own threshold, not up to a
        whole extra threshold late) exists purely to force that
        re-evaluation on a schedule independent of whether the Solver is
        still alive at all.

        NimbusForecastSensor's own sibling fix doesn't need this because
        it's a CoordinatorEntity -- the coordinator keeps re-polling on
        its own schedule REGARDLESS of success/failure, and each attempt
        already triggers a state re-write via _handle_coordinator_update.
        This class has no coordinator, so it needs its own equivalent.
        """
        # #85 diagnostic (2026-08-23): if this fires more than once for
        # the same entity_id with a DIFFERENT id=, that's direct,
        # conclusive proof of a duplicate live instance (Mark's own
        # leading hypothesis) -- a genuinely different HA-core lifecycle
        # bug (an entity added twice, an old one never torn down)
        # rather than anything in this method's own logic.
        _LOGGER.debug(
            "Nimbus #85 trace: async_added_to_hass id=%x entity_id=%s",
            id(self),
            self.entity_id,
        )
        await super().async_added_to_hass()
        # nimbus issue #983: bring back the last published value for the
        # daily sensors, before anything else runs.
        #
        # Reported from a real install as these "vanishing way too
        # much". The cause is that a restart leaves _state None until the
        # next push -- fine for the ~30s solver sensors, but the daily
        # ones only recompute once per scored day, so a restart can blank
        # a perfectly valid figure for up to 24 hours.
        #
        # _last_updated is deliberately NOT set here. A restored value is
        # genuinely old, and stamping it as fresh would let it satisfy
        # the _STALE_AFTER_SECONDS check it has not earned -- hiding a
        # solver that never came back, which is the exact failure that
        # check exists to expose. `available` treats a None stamp as
        # "no push yet, show what we have", which is the honest reading.
        if self._RESTORE_ACROSS_RESTART and self._state is None:
            await self._async_restore_last_value()
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._async_recheck_availability,
                timedelta(seconds=self._STALE_AFTER_SECONDS / 5),
            )
        )

    @callback
    def _async_recheck_availability(self, now) -> None:
        """Issue #83 fix (2026-08-23, Mark Purcell): this used to call
        async_write_ha_state() unconditionally on every tick. That's
        exactly what caused the flap he found in v0.73.1 -- a periodic
        re-publish of `native_value` (== self._state) racing against
        update_from_solver()'s own real pushes has no reason to fire at
        all unless something has actually changed, and doing so purely
        to "catch a staleness transition" is a correctness bug wearing a
        watchdog's clothes: this recheck's ONLY job is to force
        `available`'s property getter to be re-evaluated on a schedule
        independent of solver activity (see async_added_to_hass's own
        docstring) -- publishing state on a tick where nothing changed
        was never needed for that, and publishing it before the first
        real push (self._state is None) actively clobbers whatever a
        concurrent/stale entity instance may have already written.

        Exit early, no write at all, unless `available` has genuinely
        flipped since the last check (both the "log the transition" and
        the "actually publish it" concerns collapse into the same guard,
        which is also just a more honest read of what this method is
        for). native_value/extra_state_attributes are completely
        unaffected either way -- self._state/self._attrs are never
        touched here, only ever by update_from_solver().

        Real fix (issue #302, 2026-08-31): there used to be a third
        branch here for "_was_available is None -- first tick, just
        record a baseline, don't write." That's now handled correctly
        by `_was_available` simply starting at `True` in __init__ (see
        that assignment's own comment) instead of a `None` sentinel --
        removing this branch closes a real gap where a staleness
        transition that had ALREADY happened by the time of the very
        first recheck tick (confirmed live, and in a CI regression test)
        was being silently swallowed as "just establishing a baseline"
        instead of correctly written.

        @callback for the same real reason as update_from_solver() above
        (see its own comment for the full issue #82 story) -- this
        method is registered directly as async_track_time_interval's own
        callback. Undecorated, HA's own job-type detection would have
        routed every single tick to the executor thread pool too.
        """
        now_available = self.available
        # #85 diagnostic (2026-08-23, Mark Purcell's own suggested trace
        # point, placed at the very top so it fires on EVERY tick, not
        # just a write): if two different id=s show up for the same
        # entity_id across consecutive ticks, that's direct proof of a
        # duplicate live instance. was_available/state/last_updated are
        # this INSTANCE's own values at tick time -- compare against the
        # id= to see whether a "stale" instance (state=None forever,
        # available always True per this property's own None-check) is
        # ticking alongside the real one.
        _LOGGER.debug(
            "Nimbus #85 trace: recheck tick id=%x entity_id=%s state=%r "
            "last_updated_age_s=%r was_avail=%r now_avail=%r",
            id(self),
            self.entity_id,
            self._state,
            None
            if self._last_updated is None
            else round(time.monotonic() - self._last_updated, 1),
            self._was_available,
            now_available,
        )
        if now_available == self._was_available:
            return  # nothing changed -- exactly the flap this exists to avoid
        self._was_available = now_available
        if now_available:
            _LOGGER.info("Nimbus: %s is available again", self.entity_id)
        else:
            _LOGGER.warning(
                "Nimbus: %s has not received a fresh Solver plan in over "
                "%d seconds -- marking unavailable rather than continue "
                "showing a stale plan",
                self.entity_id,
                self._STALE_AFTER_SECONDS,
            )
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Symmetric partner to async_setup_entry's own
        register_entity_handler() call for this entity -- HA calls this
        automatically on both a plain unload AND on a config-entry
        reload (which is really an unload-then-setup pair), so pulling
        the handler out of the dispatch table here keeps the seam clean
        without needing a second hook in __init__.py's async_unload_
        entry(). Without this, a reload would leave the OLD entity's
        bound method sitting in the dispatch table until the NEW entity's
        async_setup_entry replaces it -- which register_entity_handler()
        is deliberately idempotent about, so no visible bug, but this is
        the honest cleanup regardless.

        Same deferred-import reasoning as async_setup_entry above --
        this method only runs under real HA, where solver_writer's own
        `from solver import ...` sys.path setup has long since happened.
        The periodic re-check timer registered above is cancelled
        automatically via async_on_remove -- no explicit unsub needed
        here.
        """
        # #85 diagnostic (2026-08-23): if a "stale instance" is ever
        # created, this line NOT appearing for its own id= (while
        # async_added_to_hass's matching id= trace DID appear) is the
        # direct proof it was never properly torn down -- the whole
        # premise behind Mark's own leading hypothesis for this bug.
        _LOGGER.debug(
            "Nimbus #85 trace: async_will_remove_from_hass id=%x entity_id=%s",
            id(self),
            self.entity_id,
        )

        # nimbus issue #343 (Mark Purcell): register_entity_handler() in
        # async_setup_entry is ALWAYS called with the literal dispatch
        # key (f"sensor.{self._UNIQUE_ID_SUFFIX}"), regardless of what
        # HA actually assigns this entity live -- but self.entity_id
        # here reflects whatever HA ACTUALLY assigned, which can differ
        # from that literal on exactly the collision this project has
        # already hit live (a remote_homeassistant mirror, or an
        # orphaned registry row, winning the plain name first and
        # bumping Nimbus's own entity to `_2`; confirmed non-deterministic
        # across restarts in this project's own history). Unregistering
        # by self.entity_id in that case is a silent no-op -- the stale
        # handler is never removed from _ENTITY_UPDATE_HANDLERS, and the
        # next solve schedules a write on this now-removed entity.
        # Reconstructing the SAME literal key used at registration
        # (rather than storing it separately) guarantees the two calls
        # always agree regardless of what self.entity_id becomes.
        from . import solver_shared

        solver_shared.unregister_entity_handler(f"sensor.{self._UNIQUE_ID_SUFFIX}")
        await super().async_will_remove_from_hass()


class NimbusSolverBatteryForecastSensor(_NimbusSolverPushSensor):
    """The Solver's own proposed battery power for the current period,
    plus the full 96h tiered-horizon plan (in `forecast` attribute) and
    every LP diagnostic worth exposing (status, total_cost, binding
    constraint, shadow prices, ...).

    Before issue #55 this was written directly into HA's state machine
    as a raw dict by solver_writer.ha_post_state("sensor.nimbus_solver_
    battery_forecast", ...) -- no device, no unique_id, no device_class,
    no unit_of_measurement outside the attrs blob. This class is what
    finally makes it a first-class entity attached to the Nimbus hub
    device (fixes #55 point 1, #59 forecast-attribute size, #61 unit-
    change repair, #62 missing unique_id all in one).
    """

    _UNIQUE_ID_SUFFIX = "nimbus_solver_battery_forecast"
    _attr_translation_key = "solver_battery_forecast"

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        super().__init__(entry, sw_version)
        # Populated by async_setup_entry immediately after construction;
        # empty list until then. update_from_solver() below guards on
        # this so a very-first solve tick that races setup can't crash
        # even if the fan-out hasn't been wired in yet.
        self._flattened_entities: list = []
        # Family B (v0.94.20 CHANGELOG deferred item): per-column
        # fan-out of forecast[0]. Same lifecycle contract as
        # _flattened_entities above; empty list until async_setup_entry
        # wires it, guarded on non-empty before dispatching.
        self._flattened_current_entities: list = []

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Override to fan the same attribute dict out to every
        flattened child entity registered under this parent (see
        sensor_flattened.py). The parent's own publish happens FIRST
        via super() so that HA sees the canonical sensor.nimbus_solver_
        battery_forecast entity update before any fan-out -- any
        exception during fan-out therefore can't corrupt the parent's
        own state.
        """
        super().update_from_solver(state, attributes)
        if self._flattened_entities:
            sensor_flattened.dispatch_to_flattened(self._flattened_entities, attributes)
        if self._flattened_current_entities:
            # Family B: slice forecast[0] out of the same attributes and
            # fan out its ~24 columns to first-class scalars. Order after
            # Family A is deliberate -- if the parent ever grows a
            # top-level scalar that shadows a forecast[0] column, Family
            # A wins (its dispatch runs first) and this call is a no-op
            # for that shadowed name. Currently no such name collision
            # exists; the test suite proves it.
            sensor_flattened.dispatch_to_flattened_current(
                self._flattened_current_entities, attributes
            )


class NimbusHouseholdLoadTotalForecastSensor(_NimbusSolverPushSensor):
    """The per-solve reconciliation of all 18 per-circuit load forecasts
    into one whole-house total (native_value = summed_18_now_kw), plus
    the full 96h horizon (in `forecast` attribute) with the same tiered
    resolution as the battery-forecast sibling above.

    Before issue #55 this was written directly into HA's state machine
    as a raw dict by solver_writer.ha_post_state("sensor.nimbus_house
    hold_load_total_forecast", ...) -- see the sibling class above for
    the full "why migrate" story.

    Extra attributes carried alongside `forecast` include source_entities
    (the real list of 18 per-circuit forecast entities being summed) and
    failed_load_entities (any that were unavailable this run and safely
    defaulted to 0.0 kW, exposed so the topology card can cross-reference
    against its own per-load health dots -- see solver_writer.py's own
    comment above this write site for the full reasoning).
    """

    _UNIQUE_ID_SUFFIX = "nimbus_household_load_total_forecast"
    _attr_translation_key = "household_load_total_forecast"


class NimbusDispatchDryRunSensor(_NimbusSolverPushSensor):
    """Real-dispatch groundwork, phase 1 (2026-08-27/28) -- durable
    evidence trail for what solver_runtime.py's own dry-run observation
    (see that module's _log_dispatch_dry_run docstring) actually WAS,
    over time, via HA's own native recorder + long-term statistics.

    Before this class existed, the dry-run observation was a single
    _LOGGER.info() call and nothing else -- confirmed live on devhub
    2026-08-28 that this produced ZERO durable evidence: the switch was
    genuinely on, the Solver was genuinely solving on its normal
    schedule, but nimbus_load's effective logger level (WARNING by
    default on a fresh install) sits above INFO, so not one of those
    log lines had ever actually been emitted. A "dry run" with no
    reviewable history isn't testing anything -- this class is the
    fix: same _NimbusSolverPushSensor base as the two #55-migrated
    forecast sensors, so it gets a real unique_id, device link, and
    POWER/KILO_WATT/MEASUREMENT device/state class -- which means HA's
    own History graphs AND long-term statistics (kept indefinitely,
    survives the recorder's purge window) both work on this natively,
    with no bespoke rolling-JSON-buffer mechanism needed at all.

    Only ever updated while switch.nimbus_solver_dispatch_dry_run is
    on -- see _log_dispatch_dry_run's own guard in solver_runtime.py.
    Flipping the switch off simply stops new points from landing;
    already-recorded history is untouched either way, exactly like
    disabling any other sensor's own polling would be. The extra
    attributes (soc_pct, grid_import_kw, grid_export_kw, import_price,
    export_price) give full context for "what was true at this exact
    plan-decision" without needing to cross-reference the much larger
    battery_forecast sensor's own `forecast` array by timestamp.

    Still purely observational -- nothing about adding a recorded
    history changes _log_dispatch_dry_run's own contract that there is
    no hass.services.call() anywhere near this path.
    """

    _UNIQUE_ID_SUFFIX = "nimbus_solver_dispatch_dry_run"
    _attr_translation_key = "solver_dispatch_dry_run"


class NimbusOfferCurveSensor(_NimbusSolverPushSensor):
    """nimbus issue #494 (Signals 5/7 of #489): a period-0 demand-response
    offer ladder -- several real (price, kW) steps swept via `solver/
    lp.py`'s `LPResult.sweep_cost_with_ranging()`, not just one (band_min,
    band_max) at the current price the way `sensor.nimbus_solver_battery_
    forecast`'s own #491/#492 signals already give. Only published while
    `switch.nimbus_solver_offer_curve_enabled` is on (default off, see
    const.py's own comment) -- solver_writer.py's own publish_plan()
    guards the push on `plan.offer_curve_import is not None`, the same
    "None means it wasn't computed this cycle" convention `Plan.grid_
    signals` already uses for #491.

    Same _NimbusSolverPushSensor base as NimbusDispatchDryRunSensor
    above -- native_value is the import curve's own kW value AT the
    current retail price (period 0's own effective_import_price), which
    doubles as a real, dashboard-visible instance of #494's own "curve
    at the current retail price equals the main plan's period-0 import"
    consistency check (inherits the base class's POWER/kW device_class/
    unit, a legitimate physical reading here, not a repurposed field).
    `import_curve`/`export_curve` (each a list of [price, kW] pairs),
    `import_curve_ranging`/`export_curve_ranging` (nimbus issue #676 --
    same index/order, each entry the SAME-index kW value's own exact
    real $/kWh validity interval `[price_lower, price_upper]` straight
    from HiGHS's own per-step ranging, or `null` for a step where ranging
    itself came back invalid), and `sweep_seconds` are extra_state_
    attributes.
    """

    _UNIQUE_ID_SUFFIX = "nimbus_offer_curve"
    _attr_translation_key = "offer_curve"


class NimbusMirrorTemperatureForecastSensor(_NimbusSolverPushSensor):
    """Real fix for issue #290 (Mark Purcell, 2026-08-30): before this
    class existed, solver_writer.publish_weather_forecast_mirrors()
    wrote sensor.nimbus_mirror_temperature_forecast as a raw
    ha_post_state() with no registered SensorEntity handler at all --
    every single push (every 5-minute solve cycle) fell through to the
    #85-instrumented raw states.async_set() fallback, logging a
    WARNING every time (~288/day) purely from this one entity having
    never been migrated, unlike every other push sensor in this file.

    Same _NimbusSolverPushSensor base as the #55-migrated sensors
    above, overriding only device_class/unit/precision for a real
    temperature value instead of the base class's POWER/kW defaults.
    No dedicated sub-device (unlike the Family-A parents) -- this is a
    small, purely cosmetic dashboard mirror (see that publish
    function's own docstring: "never referenced by the actual LP
    solve"), so it stays on the shared hub device like its
    battery/household-load siblings.
    """

    _UNIQUE_ID_SUFFIX = "nimbus_mirror_temperature_forecast"
    _attr_translation_key = "mirror_temperature_forecast"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1


class NimbusMirrorHumidityForecastSensor(_NimbusSolverPushSensor):
    """Same #290 fix as NimbusMirrorTemperatureForecastSensor above, for
    sensor.nimbus_mirror_humidity_forecast -- see that class's own
    docstring for the full "why this class exists at all" story.
    """

    _UNIQUE_ID_SUFFIX = "nimbus_mirror_humidity_forecast"
    _attr_translation_key = "mirror_humidity_forecast"
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = "%"
    _attr_suggested_display_precision = 1


class NimbusSolverQualityReportSensor(_NimbusSolverPushSensor):
    """Family-A completion, parent 1 (2026-08-29, issue #55 follow-up):
    the daily EPR (Effective Performance Ratio) report -- primary
    user-facing signal for "how well is Nimbus actually doing against
    the theoretical oracle over the last full trading day".

    Before this class existed, solver_writer.publish_daily_quality_report()
    (~L3696 in that module) wrote sensor.nimbus_solver_quality_report as
    a raw ha_post_state() -- states.async_set() with a fixed unit_of_
    measurement of "%" pinned in the attrs dict. That works for a
    Lovelace card that only ever reads the current value, but fails the
    same three ways the pre-#55 forecast sensors failed: the Recorder's
    own "unit changed" repair fires every restart if any downstream
    template ever re-derives the sensor without carrying the unit
    forward (issue #61's exact shape); no unique_id means a reinstall
    creates a duplicate rather than re-attaching to the existing
    registry row (#62); and the 10 scalar attributes it carries alongside
    the state (theoretical_maximum_yield, value_captured, uplift_available,
    j_ref/j_ach/j_star, regret_dollars, tracking_fidelity, tracking_cost,
    plus the parent's own `epr` state) can't be graphed independently
    without a template sensor built for each -- the same "each attribute
    should be its own entity" argument that motivated Family-A in the
    first place.

    Native state is `epr` (%, 0-100, one decimal): the parent's
    canonical scalar. Sub-device DeviceInfo ((DOMAIN, entry.entry_id +
    "_quality") with via_device pointing at the hub) so this parent AND
    its 10 flattened children (see FLATTENED_ATTRS_QUALITY in
    sensor_flattened.py) group under a dedicated "Nimbus Quality"
    device page instead of piling onto the hub -- the hub already has
    40+ entities from Family-A alone, adding 11 more per parent would
    push it past 70 and genuinely hurt the UX.

    _flattened_entities is populated by async_setup_entry immediately
    after construction; empty list until then. update_from_solver()
    below guards on this so a very-first solve tick that races setup
    can't crash even if the fan-out hasn't been wired in yet -- same
    reasoning as NimbusSolverBatteryForecastSensor above.
    """

    # nimbus issue #983: computed once per scored day, so a restart
    # would otherwise blank the daily EPR / regret scorecard for up to 24 hours.
    _RESTORE_ACROSS_RESTART = True
    _STALE_AFTER_SECONDS = _DAILY_REPORT_STALE_SECONDS
    _UNIQUE_ID_SUFFIX = "nimbus_solver_quality_report"
    _attr_translation_key = "solver_quality_report"
    # EPR is a percentage, not one of HA's device-classed measurement types
    # (POWER/ENERGY/etc.), so device_class stays None -- same as the four
    # existing "% ratio without a matching device_class" flattened children
    # (e.g. Solver P2P Match Fraction).
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"
    _attr_suggested_display_precision = 1
    # The base class defaults _unrecorded_attributes to frozenset({"forecast"})
    # because it was built around the two forecast parents -- this parent
    # doesn't publish a `forecast` array (its attributes are all scalar), so
    # the default is harmless but also honestly not what this class needs.
    #
    # nimbus issue #362 (Mark Purcell): clearing it to frozenset() was
    # correct about `forecast` but wrong about everything else -- this
    # parent's payload (see solver_writer.py's publish_daily_quality_
    # report()) also carries j_ref_hourly/j_ach_hourly/j_star_hourly (24
    # ISO-keyed rows x 7 floats each) plus hourly_regret. A realistic
    # payload measured at 14,609 bytes against the recorder's 16,384-byte
    # MAX_STATE_ATTRS_BYTES cap -- 89% of the way there already, with zero
    # margin for one more trajectory or per-hour field before the recorder
    # silently drops the ENTIRE attribute dict (not just the offending
    # key) and logs a size warning. The flattened children already
    # exclude exactly these four keys (sensor_flattened.py's own
    # FLATTENED_ATTRS_QUALITY exclusion comment) since each one is its
    # own real entity there -- the parent just never matched that.
    # nimbus issue #681 (Mark Purcell): soc_discrepancy_hourly (24
    # per-hour {hour, real_pct, ach_pct, gap_pct, out_of_range,
    # boundary_exempted} rows) joins the same exclusion for the identical
    # reason -- another real per-hour array this payload's own size
    # budget has no margin for.
    _unrecorded_attributes = frozenset(
        {
            "j_ref_hourly",
            "j_ach_hourly",
            "j_star_hourly",
            "hourly_regret",
            "soc_discrepancy_hourly",
        }
    )

    def __init__(
        self,
        entry: NimbusConfigEntry,
        sw_version: str | None,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version)
        # Sub-device replacement -- see class docstring for why. The base
        # class already set self._attr_device_info to the hub identifier;
        # we override it here so this parent lives on its own device page.
        # via_device/via_device_id is the HA-native mechanism for "child
        # device linked to parent" -- the frontend renders "Part of Nimbus"
        # on the sub-device page and includes it in the hub's device tree.
        # See _resolve_via_device_field's own docstring (nimbus issue #335)
        # for why this is a runtime feature-detect, not a hardcoded key.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_quality")},
            name="Nimbus Quality",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **_resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )
        # Populated by async_setup_entry immediately after construction;
        # empty list until then. update_from_solver() below guards on
        # this so a very-first solve tick that races setup can't crash
        # even if the fan-out hasn't been wired in yet.
        self._flattened_entities: list = []

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Override to fan the same attribute dict out to every flattened
        Quality child registered under this parent (see
        FLATTENED_ATTRS_QUALITY in sensor_flattened.py). The parent's own
        publish happens FIRST via super() so HA sees the canonical
        sensor.nimbus_solver_quality_report update before any fan-out --
        any exception during fan-out therefore can't corrupt the parent's
        own state (same pattern as NimbusSolverBatteryForecastSensor
        above).
        """
        super().update_from_solver(state, attributes)
        if self._flattened_entities:
            sensor_flattened.dispatch_to_flattened_quality(
                self._flattened_entities, attributes
            )


class NimbusFlexSignalsSensor(_NimbusSolverPushSensor):
    """nimbus issue #496 (Signals 7/7 of #489): grid-operator/load-
    ranging flex signals -- #491/#492/#493/#494's own already-shipped
    HiGHS-ranging computation (`Plan.grid_signals`/`battery_signals`/
    `load_signals`), published as real entities for the first time.
    Deliberately opt-in (`switch.nimbus_solver_flex_signals_enabled`,
    off by default) -- see const.py's own comment on CONF_SOLVER_FLEX_
    SIGNALS_ENABLED for the real measured-overhead and live-capacity
    reasoning; `plan.grid_signals` stays `None` (this whole sensor's own
    push becomes a no-op, see publish_flex_signals()'s own docstring in
    solver_writer.py) whenever the switch is off.

    Native state is `flex_available_up_kw` -- the single household-level
    "how much MORE could an aggregator call on right now" figure, the
    closest existing Nimbus number to the parent's own kW/POWER contract
    already inherited from `_NimbusSolverPushSensor`. Sub-device
    "Nimbus Flex" (via_device -> hub) so this parent AND its flattened
    children (see FLATTENED_ATTRS_FLEX in sensor_flattened.py) group
    under a dedicated device page, same reasoning as NimbusSolverQuality
    ReportSensor above.

    `battery_signals`/`load_signals` stay parent-only JSON-list
    attributes, not their own flattened entities -- see publish_flex_
    signals()'s own docstring for why (the battery/load COUNT varies per
    install and can change live).
    """

    _UNIQUE_ID_SUFFIX = "nimbus_flex_signals"
    _attr_translation_key = "flex_signals"
    # Same "no per-attribute recorder overflow" posture as the offer-
    # curve sensor -- battery_signals/load_signals are small JSON lists
    # (one entry per real battery/load, not a per-period series), so no
    # unrecorded_attributes override is needed beyond the base class's
    # own "forecast"/"batteries" exclusion (neither key exists on this
    # sensor's own attribute dict at all).

    def __init__(
        self,
        entry: NimbusConfigEntry,
        sw_version: str | None,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version)
        # Sub-device replacement -- see class docstring for why.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_flex")},
            name="Nimbus Flex",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **_resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )
        # Populated by async_setup_entry immediately after construction;
        # empty list until then. update_from_solver() below guards on
        # this so a very-first solve tick that races setup can't crash
        # even if the fan-out hasn't been wired in yet.
        self._flattened_entities: list = []

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Override to fan the same attribute dict out to every flattened
        Flex child registered under this parent (see FLATTENED_ATTRS_
        FLEX in sensor_flattened.py). The parent's own publish happens
        FIRST via super() so HA sees the canonical sensor.nimbus_flex_
        signals update before any fan-out -- same pattern as
        NimbusSolverQualityReportSensor above.
        """
        super().update_from_solver(state, attributes)
        if self._flattened_entities:
            sensor_flattened.dispatch_to_flattened_flex(
                self._flattened_entities, attributes
            )


class NimbusFlexReportSensor(_NimbusSolverPushSensor):
    """nimbus issue #496 (Signals 7/7 of #489): the compute_daily_flex_
    report() half Mark Purcell explicitly authorized 2026-09-09, shipped
    separately from the sensor half (NimbusFlexSignalsSensor above,
    v0.94.282/v0.94.283). Same "own daily-report parent, own sub-device"
    pattern as NimbusSolverQualityReportSensor -- but attached to the
    SAME "Nimbus Flex" device_identifier as NimbusFlexSignalsSensor
    above (a genuine sibling on one device page, not a new device),
    since both are the same feature family per this issue's own text.

    Native state is realised_up_kwh + realised_down_kwh -- total real
    flex delivered yesterday, kWh, the single most legible "did this do
    anything" headline number. offered_up_kwh/offered_down_kwh are
    `None` (not 0) on a day switch.nimbus_solver_flex_signals_enabled
    was off -- see compute_daily_flex_report()'s own docstring in
    solver_reports/flex.py for the full reasoning behind every field.
    """

    # nimbus issue #983: computed once per scored day, so a restart
    # would otherwise blank the daily flex report for up to 24 hours.
    _RESTORE_ACROSS_RESTART = True
    _STALE_AFTER_SECONDS = _DAILY_REPORT_STALE_SECONDS
    _UNIQUE_ID_SUFFIX = "nimbus_flex_report"
    _attr_translation_key = "flex_report"
    # price_response_curve is a small per-price-band JSON list (typically
    # a handful of bands, not a per-period series) -- same "no unrecorded_
    # attributes override needed" posture as NimbusFlexSignalsSensor's own
    # battery_signals/load_signals, and same reasoning: this refreshes once
    # a day, not every solve cycle, so it was never the #59/#99/#625-class
    # recorder-overflow risk those existed to fix in the first place.

    def __init__(
        self,
        entry: NimbusConfigEntry,
        sw_version: str | None,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version)
        # Deliberately the SAME device_identifier as NimbusFlexSignals
        # Sensor -- HA merges entities sharing one identifier onto one
        # device page, which is exactly the sibling relationship this
        # issue's own text asks for ("next to the quality report" reads
        # as its own report, but flex-report and flex-signals are one
        # feature family, not two).
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_flex")},
            name="Nimbus Flex",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **_resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )
        self._flattened_entities: list = []

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Same fan-out contract as NimbusFlexSignalsSensor.update_from_
        solver() above -- see that method's own docstring."""
        super().update_from_solver(state, attributes)
        if self._flattened_entities:
            sensor_flattened.dispatch_to_flattened_flex_report(
                self._flattened_entities, attributes
            )


class NimbusFlexTelemetrySensor(_NimbusSolverPushSensor):
    """nimbus issue #495 (Signals 6/7 of #489): one `nem-flex-telemetry`
    schema-v2.0 record per NEM 5-minute boundary, built entirely from
    Nimbus's own entities and the last solve -- so the cohort feed can
    take a Nimbus source instead of needing HAEO.

    Native state is `interval_start_utc`, the interval the record covers,
    per #495's own text. That is a TIMESTAMP STRING, not a measurement,
    which is why this class clears all four of the parent's numeric
    contracts (`device_class`, `state_class`, unit, display precision) --
    left inherited, HA would reject a non-float state against
    POWER/KILO_WATT/MEASUREMENT on every push, and long-term statistics
    would try to compile an identifier as a series.

    `record` carries the whole record as ONE nested attribute rather than
    spread across the attribute dict -- see `solver_writer.publish_flex_
    telemetry_record()`'s own docstring for why (the schema's
    `additionalProperties: false`).

    Sub-device "Nimbus Flex", the same `device_identifier` as
    NimbusFlexSignalsSensor/NimbusFlexReportSensor above: one feature
    family, one device page, and this record is built from exactly the
    ranging signals that sensor publishes.

    `_RESTORE_ACROSS_RESTART` stays at the parent's default False,
    deliberately and unlike the daily reports: a restored record would
    claim a 5-minute interval that has long since passed, and #1256's own
    lesson is that restoring a figure whose validity is time-bounded is
    how a stale number gets relabelled as current.
    """

    # #2123 (Mark Purcell): the record is pushed once per completed 5-minute
    # interval (#1634 step 3), by the first solve after each boundary, so
    # pushes are about 5 minutes apart and a late solve stretches the gap
    # past the parent's 5 minutes. Stale here means an interval's record
    # never came: two intervals and one solve cycle.
    _STALE_AFTER_SECONDS = 2 * 5 * 60 + 60

    _UNIQUE_ID_SUFFIX = "nimbus_flex_telemetry"
    _attr_translation_key = "flex_telemetry"
    _attr_device_class = None
    _attr_state_class = None
    _attr_native_unit_of_measurement = None
    _attr_suggested_display_precision = None
    # nimbus issue #496 / #59 / #625: `record` is the only large attribute
    # here and it is a point-in-time snapshot, not a history worth keeping
    # -- one asset per battery participant plus 23 top-level fields is
    # ~1-2 KB on a single-battery install, but it grows with the fleet and
    # the recorder drops the ENTIRE attribute row (unit included) once the
    # total passes 16 KB. Excluded before it can get there rather than
    # after a live warning, which is the order this repo has had to learn
    # twice. The state itself -- the interval identifier -- is still
    # recorded, so "when did Nimbus last emit a record" stays answerable
    # from history.
    _unrecorded_attributes = frozenset({"record"})

    def __init__(
        self,
        entry: NimbusConfigEntry,
        sw_version: str | None,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_flex")},
            name="Nimbus Flex",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **_resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )


class NimbusEfficiencyBacktestSensor(_NimbusSolverPushSensor):
    """Family-A completion, parent 2 (2026-08-29, issue #55 follow-up):
    the weekly efficiency backtest -- diagnostic signal for "given last
    week's real prices and loads, what round-trip efficiency configuration
    would have minimised cost, and how far off is the currently configured
    value from that best candidate".

    Before this class existed, solver_writer.publish_efficiency_backtest_
    report() (~L3901 in that module) wrote sensor.nimbus_efficiency_
    backtest as a raw ha_post_state() -- same three shortcomings as the
    quality report above (see that class's docstring for the full "why
    migrate" story; #55, #59, #61, #62 all apply).

    Native state is `spread_dollars` -- a CURRENCY amount, not a
    percentage (nimbus issue #1232). It is the gap between the best and
    worst candidate's own total_cost for the scored day, i.e. how much
    the round-trip-efficiency setting was worth on that day.

    This docstring previously claimed the native state was
    `configured_efficiency_percent`. It never was: solver_writer.
    publish_efficiency_backtest_report() has always pushed
    `report["spread_dollars"]`. The claim, and the `%` unit that followed
    from it, were simply wrong -- see the unit declaration below.

    Sub-device "Nimbus Backtest" (via_device -> hub) so this parent AND
    its flattened children group under a dedicated device page.

    _attr_entity_category = DIAGNOSTIC because this is a retrospective
    validation of a config value, not a primary user-facing signal --
    a user should see it under the sub-device's Diagnostic section, not
    on the main sensor list. Same categorisation rule as every other
    DIAGNOSTIC flattened child (LP status, solve_seconds, shadow prices,
    etc.).
    """

    # nimbus issue #983: computed once per scored day, so a restart
    # would otherwise blank the daily efficiency backtest for up to 24 hours.
    _RESTORE_ACROSS_RESTART = True
    _STALE_AFTER_SECONDS = _DAILY_REPORT_STALE_SECONDS
    _UNIQUE_ID_SUFFIX = "nimbus_efficiency_backtest"
    _attr_translation_key = "efficiency_backtest"
    # nimbus issue #1232: the native state is `spread_dollars`, a CURRENCY
    # amount -- NOT a percentage.
    #
    # This read `_attr_native_unit_of_measurement = "%"`, with the comment
    # "Configured efficiency is a percentage", which is where the mistake
    # is visible: the author believed the state was the configured
    # efficiency. Live on the reference household it therefore published
    # `4.4211 %` for a value meaning $4.42, and -- because state_class is
    # MEASUREMENT -- HA recorded LONG-TERM STATISTICS in percent for a
    # currency value, on every install, accruing continuously.
    #
    # The standalone writer path has always posted `"$"` for this same
    # sensor, so the two deployment paths disagreed about the unit of one
    # entity and everyone on HACS (the pure-integration path) got the
    # wrong one.
    #
    # `"$"` is not the fix either -- Nimbus must not assume a currency.
    # HA already knows: `hass.config.currency`. See the property below.
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    # Explicitly None, NOT merely absent. Deleting the old `"%"` and
    # relying on the property below made this attribute INHERIT
    # `_NimbusSolverPushSensor`'s own `UnitOfPower.KILO_WATT`, so any
    # reader of the CLASS attribute saw "kW" for a currency sensor.
    # Caught by CI, and exactly the silent fallthrough a property alone
    # does not protect against.
    _attr_native_unit_of_measurement = None
    _attr_suggested_display_precision = 2
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    # Same "no forecast array on this parent" reasoning as
    # NimbusSolverQualityReportSensor above.
    _unrecorded_attributes = frozenset()

    def __init__(
        self,
        entry: NimbusConfigEntry,
        sw_version: str | None,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_backtest")},
            name="Nimbus Backtest",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **_resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )
        self._flattened_entities: list = []

    @property
    def native_unit_of_measurement(self) -> str | None:
        """This install's own currency (nimbus issue #1232).

        Read from `hass.config.currency` rather than hardcoded, so a
        euro/pound/yen household is not told its dispatch spread is in
        dollars. Returns None when hass or the currency is unavailable
        (an unset currency is genuinely unknown -- better a unitless
        number than a confidently wrong unit, which is the bug this
        replaces).

        Existing installs will see HA raise a one-time statistics
        unit-change repair on upgrade. That is unavoidable and correct:
        the recorded history is a currency amount labelled `%`, and it
        cannot be reinterpreted in place.
        """
        hass = getattr(self, "hass", None)
        cfg = getattr(hass, "config", None) if hass is not None else None
        return getattr(cfg, "currency", None) or None

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Override to fan out to every flattened Backtest child. See
        NimbusSolverQualityReportSensor.update_from_solver() above for
        the full reasoning."""
        super().update_from_solver(state, attributes)
        if self._flattened_entities:
            sensor_flattened.dispatch_to_flattened_backtest(
                self._flattened_entities, attributes
            )


class NimbusCounterfactualSocSensor(_NimbusSolverPushSensor):
    """Family-A completion, parent 3 (2026-08-29, issue #55 follow-up):
    the daily "Nimbus-only" state-of-charge counterfactual -- diagnostic
    signal for "what would the battery SoC have looked like at end of
    day if Nimbus alone were driving it, ignoring any external override
    or manual dispatch".

    Before this class existed, solver_writer.publish_nimbus_only_soc_
    counterfactual() (~L4205 in that module) wrote sensor.nimbus_
    counterfactual_soc as a raw ha_post_state() -- see NimbusSolver-
    QualityReportSensor above for the full "why migrate" story (#55,
    #59, #61, #62).

    Native state is `real_soc_close_pct` (%, 0-100, one decimal): the
    real battery's end-of-day SoC, the primary datum this counterfactual
    is scored against. device_class = BATTERY so HA's own battery-tile
    card and any device-class-specific formatter picks it up natively --
    a real state-of-charge percentage IS a battery reading, and HA's
    BATTERY device_class handles the 0-100 percent contract exactly.

    Sub-device "Nimbus Counterfactual" (via_device -> hub) so this
    parent AND its three flattened children (real_soc_anchor_pct /
    nimbus_only_soc_close_pct / real_soc_close_pct, all BATTERY-classed
    percentages) group under a dedicated device page.

    _attr_entity_category = DIAGNOSTIC for the same reason as the
    backtest parent above -- a retrospective counterfactual is analysis
    context, not a live user-facing signal.
    """

    # nimbus issue #983: computed once per scored day, so a restart
    # would otherwise blank the daily counterfactual SoC for up to 24 hours.
    _RESTORE_ACROSS_RESTART = True
    _STALE_AFTER_SECONDS = _DAILY_REPORT_STALE_SECONDS
    _UNIQUE_ID_SUFFIX = "nimbus_counterfactual_soc"
    _attr_translation_key = "counterfactual_soc"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset()

    def __init__(
        self,
        entry: NimbusConfigEntry,
        sw_version: str | None,
        hub_device_id: str | None = None,
    ) -> None:
        super().__init__(entry, sw_version)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_counterfactual")},
            name="Nimbus Counterfactual",
            manufacturer="Nimbus",
            model="Sub-device",
            sw_version=sw_version,
            **_resolve_via_device_field(hub_device_id, entry.entry_id),  # type: ignore[typeddict-item]
        )
        self._flattened_entities: list = []

    @callback
    def update_from_solver(self, state, attributes: dict) -> None:
        """Override to fan out to every flattened Counterfactual child.
        See NimbusSolverQualityReportSensor.update_from_solver() above
        for the full reasoning."""
        super().update_from_solver(state, attributes)
        if self._flattened_entities:
            sensor_flattened.dispatch_to_flattened_counterfactual(
                self._flattened_entities, attributes
            )


class NimbusBatteryAllowedChargeSensor(SensorEntity):
    """nimbus #2257: the most the battery may charge right now without grid
    import passing the site's import limit (site_limit.py).

    Read from the live meter, not the plan: the Forecaster's grid sensor and
    the Solver's battery power sensor, recomputed on every change of either.
    No number while the limit is 0 (off) or a reading is missing, so a
    dispatch automation never reads a guessed 0: `unknown` with status "off"
    when the limit is switched off, `unavailable` when a reading is missing
    (Forgejo #26). The readings it used are attributes, so a household can
    check the grid meter's sign; they are written with the figure they belong
    to, and at least every `_LIVE_READINGS_EVERY_S`."""

    #: The meters' own readings among the attributes. They change on every meter
    #: tick, and each write is a row in Home Assistant's database (a tester,
    #: 27 Dec 2026: 2 million rows), so one of these alone is not written.
    _LIVE_READINGS = frozenset(
        {
            "grid_kw",
            "battery_kw",
            "charging_kw",
            "house_kw",
            "cars_outside_house_meter_kw",
            "solar_counted_kw",
            "readings_paired_within_s",
        }
    )
    _LIVE_READINGS_EVERY_S = 300.0

    _attr_has_entity_name = True
    _attr_translation_key = "battery_allowed_charge"
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_battery_allowed_charge_kw"
        self._published: float | None = None
        self.entity_id = "sensor.nimbus_battery_allowed_charge_kw"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        self._attr_available = False
        self._unsub: Callable[[], None] | None = None
        # nimbus-issues #41: since when (monotonic) the grid and battery
        # readings have gone without a settled pair; None while paired.
        self._unsettled_since: float | None = None
        # Since when (monotonic) a reading the allowance needs is missing.
        self._missing_since: float | None = None
        self._missing_unsub: Callable[[], None] | None = None
        self._solar_room = site_limit.SolarRoom()
        self._written: tuple[Any, ...] | None = None
        self._written_at = 0.0

    def _cancel_missing(self) -> None:
        if self._missing_unsub is not None:
            self._missing_unsub()
            self._missing_unsub = None

    @callback
    def _on_missing_over(self, _now: Any) -> None:
        # Nothing may report again while every meter is down, so time this.
        self._missing_unsub = None
        self._recompute()
        self.async_write_ha_state()

    def _own(self, domain: str, key: str) -> str:
        # The registry's id for this hub's own number/switch (#343).
        real = er.async_get(self.hass).async_get_entity_id(
            domain, DOMAIN, f"{self._entry.entry_id}_{key}"
        )
        return real if isinstance(real, str) else f"{domain}.nimbus_{key}"

    def _sources(self) -> tuple[str | None, str | None, str, str]:
        options = self._entry.options
        return (
            options.get(CONF_GRID_SENSOR) or None,
            options.get(CONF_SOLVER_BATTERY_POWER_SENSOR) or None,
            self._own("number", CONF_SOLVER_SITE_IMPORT_LIMIT_KW),
            self._own("switch", CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT),
        )

    def _house_sensor(self) -> str | None:
        """nimbus-issues #41: the whole-house load meter, when it is a measured
        reading. Not used when it is the grid or battery sensor itself, or a
        template helper worked out from either (that brings the stale battery
        reading back). A YAML template can't be read from here; the setting's
        help says the meter must be measured."""
        house = self._entry.options.get(CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR)
        if not isinstance(house, str) or not house:
            return None
        grid_id, battery_id, _limit, _sign = self._sources()
        derived_from = [e for e in (grid_id, battery_id) if e]
        if house in derived_from:
            return None
        reg = er.async_get(self.hass).async_get(house)
        if reg is not None and reg.platform == "template" and reg.config_entry_id:
            helper = self.hass.config_entries.async_get_entry(reg.config_entry_id)
            text = str(dict(helper.options)) if helper is not None else ""
            if any(e in text for e in derived_from):
                return None
        return house

    def _outside_participants(self) -> list[tuple[str, bool]]:
        """nimbus-issues #41: the battery participants (cars) not marked as
        charging inside the whole-house meter, as (power sensor, positive is
        charge). Automatic counts as outside here: a wrong guess costs charge
        speed, not a trip (Mark Purcell)."""
        out = []
        for sub in self._entry.subentries.values():
            if sub.subentry_type != SUBENTRY_TYPE_BATTERY_PARTICIPANT:
                continue
            data = sub.data
            if (
                data.get(CONF_BATTERY_PARTICIPANT_CHARGER_METERING)
                == PARTICIPANT_CHARGER_METERING_INSIDE
            ):
                continue
            sensor = data.get(CONF_BATTERY_PARTICIPANT_POWER_SENSOR)
            if isinstance(sensor, str) and sensor:
                out.append(
                    (
                        sensor,
                        bool(
                            data.get(CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE)
                        ),
                    )
                )
        return out

    def _solar_now(self) -> float | None:
        """The solar power sensor's reading in kW; None when none is set, or it
        was last reported longer ago than the room may count on."""
        solar_id = self._entry.options.get(CONF_SOLVER_SOLAR_POWER_SENSOR) or None
        at = self._reported(solar_id)
        if at is None or dt_util.utcnow().timestamp() - at > site_limit.SOLAR_STALE_S:
            return None
        return self._reading(solar_id, power=True)

    def _reported(self, entity_id: str | None) -> float | None:
        """When a reading was last reported, as a timestamp. `last_reported`
        moves even when the value repeats; `last_updated` doesn't (#41)."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        when = getattr(state, "last_reported", None) or state.last_updated
        return when.timestamp() if when is not None else None

    def _reading(self, entity_id: str | None, *, power: bool) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in ("", "unknown", "unavailable"):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        if power:
            return power_to_kw(value, state.attributes.get("unit_of_measurement"))
        return value

    async def async_added_to_hass(self) -> None:
        watched = [e for e in self._sources() if e]
        house = self._house_sensor()
        if house:
            watched.append(house)
        watched.extend(sensor for sensor, _pos in self._outside_participants())
        self._unsub = async_track_state_change_event(
            self.hass, watched, self._on_change
        )
        self._recompute()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self._cancel_missing()

    @callback
    def _on_change(self, _event: Any) -> None:
        self._recompute()
        attributes: dict[str, Any] = self._attr_extra_state_attributes
        now = time.monotonic()
        said = (
            self._attr_available,
            self._attr_native_value,
            # The site import guard acts only while the battery charges.
            (attributes["charging_kw"] or 0.0) > 0.5,
            *(v for k, v in attributes.items() if k not in self._LIVE_READINGS),
        )
        if (
            said == self._written
            and now - self._written_at < self._LIVE_READINGS_EVERY_S
        ):
            return
        self._written, self._written_at = said, now
        self.async_write_ha_state()

    def _recompute(self) -> None:
        grid_id, battery_id, limit_id, sign_id = self._sources()
        sign = self.hass.states.get(sign_id)
        grid_positive_is_import = (
            sign.state != "off"
            if sign is not None and sign.state in ("on", "off")
            else DEFAULT_SOLVER_GRID_METER_POSITIVE_IS_IMPORT
        )
        limit = self._reading(limit_id, power=False)
        grid = self._reading(grid_id, power=True)
        battery = self._reading(battery_id, power=True)
        positive_is_charge = bool(
            self._entry.options.get(CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE)
        )
        # Signed: a battery discharging now stops feeding the house when it
        # turns to charge, so that counts against the room (Mark Purcell, #2258).
        charging = (
            None if battery is None else (battery if positive_is_charge else -battery)
        )
        importing = (
            None if grid is None else (grid if grid_positive_is_import else -grid)
        )
        # nimbus-issues #41: the house meter, and the cars charging outside it.
        house_id = self._house_sensor()
        house = self._reading(house_id, power=True)
        outside = 0.0
        silent: list[str] = []
        for sensor_id, car_positive_is_charge in self._outside_participants():
            car = self._reading(sensor_id, power=True)
            if car is None:
                silent.append(sensor_id)
            else:
                outside += max(0.0, car if car_positive_is_charge else -car)
        grid_at = self._reported(grid_id)
        battery_at = self._reported(battery_id)
        pair_gap = (
            None if grid_at is None or battery_at is None else abs(grid_at - battery_at)
        )
        now = time.monotonic()
        if pair_gap is not None and pair_gap <= site_limit.PAIR_SETTLED_S:
            self._unsettled_since = None
        elif self._unsettled_since is None:
            self._unsettled_since = now
        unsettled_for = (
            0.0 if self._unsettled_since is None else now - self._unsettled_since
        )
        solar = self._solar_now()
        if (
            solar is None
            and house is not None
            and charging is not None
            and importing is not None
            and pair_gap is not None
            and pair_gap <= site_limit.PAIR_SETTLED_S
        ):
            # No solar sensor, or a slow one: what the meters say is left over.
            solar = house + outside + charging - importing
        solar_counted = self._solar_room.kw(now, solar)
        allowed, source = site_limit.allowance_kw(
            limit_kw=limit,
            importing_kw=importing,
            charging_kw=charging,
            house_kw=house,
            outside_kw=outside,
            previous=self._published,
            pair_gap_s=pair_gap,
            unsettled_for_s=unsettled_for,
            solar_room_kw=solar_counted,
        )
        # Mark Purcell, Forgejo #26: a limit set to 0 is a feature switched
        # off, not a fault, so it reads `unknown` with a reason rather than
        # `unavailable`. A dispatch automation still sees no number and adds no
        # cap. `unavailable` stays for a real fault: the limit, the grid meter or
        # the battery reading missing while the limit is on.
        state = site_limit.limit_state(limit, allowed)
        off = state == "off"
        # 26 Dec 2026: a meter that drops out for a moment took the cap with
        # it, and a held-back charge went to full power. The last figure stands
        # for MISSING_HOLD_S; only then is there no number.
        held = False
        if state != "no reading":
            self._missing_since = None
            self._cancel_missing()
        elif self._published is not None:
            if self._missing_since is None:
                self._missing_since = now
                self._missing_unsub = async_call_later(
                    self.hass, site_limit.MISSING_HOLD_S + 1, self._on_missing_over
                )
            if now - self._missing_since < site_limit.MISSING_HOLD_S:
                held, allowed, state = True, self._published, "held"
        self._attr_available = state != "no reading"
        # The value moves only by a step, and is held while the grid and
        # battery readings aren't paired (site_limit.allowance_kw, #41).
        self._published = None if off else allowed
        self._attr_native_value = self._published
        self._attr_extra_state_attributes = {
            "status": {
                "off": "off: the Site Import Limit is 0, so there is no cap",
                "on": "on",
                "held": "a reading is missing: the last figure stands for a moment",
            }.get(state, "no reading: the grid meter or the battery power is missing"),
            "site_import_limit_kw": limit,
            "grid_kw": grid,
            "grid_positive_is_import": grid_positive_is_import,
            "battery_kw": battery,
            # Sign resolved: what the battery is charging at now, so a guard
            # needs no knowledge of the inverter's convention.
            "charging_kw": None if charging is None else round(max(0.0, charging), 2),
            "grid_sensor": grid_id,
            "battery_power_sensor": battery_id,
            # nimbus-issues #41: how the allowance was worked out.
            "worked_out_from": (
                None if off else "the last reading (held)" if held else source
            ),
            "house_sensor": house_id,
            "house_kw": None if house is None else round(house, 2),
            "cars_outside_house_meter_kw": round(outside, 2),
            # Counted as 0 kW above: a sleeping car, or one that charges unseen.
            "cars_outside_not_reading": silent,
            # Part of the room when it is worked out from the house meter.
            "solar_counted_kw": round(solar_counted, 2),
            "readings_paired_within_s": (
                None if pair_gap is None else round(pair_gap, 1)
            ),
        }


class NimbusSolarEnergySensor(SensorEntity):
    """Expected solar energy (kWh, p50) today, for the rest of today, and tomorrow, with the
    likely range (p10, p90) beside it. From the same forecast as sensor.nimbus_solar_forecast."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = "kWh"
    _attr_suggested_display_precision = 1
    _attr_should_poll = False

    _kind = "today"
    _entity_id = "sensor.nimbus_solar_forecast_today"

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_solar_forecast_{self._kind}"
        self.entity_id = self._entity_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    async def async_added_to_hass(self) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        from . import solar_forecaster_ha

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                solar_forecaster_ha.SIGNAL_UPDATED.format(self._entry.entry_id),
                self.async_write_ha_state,
            )
        )

    def _day(self) -> dict[str, Any]:
        from . import solar_forecaster_ha

        rt = solar_forecaster_ha.runtime_for(self._entry.entry_id)
        if rt is None or rt.forecast is None:
            return {}
        if self._kind == "tomorrow":
            ahead = [d for d in rt.forecast.days if not d.get("partial")]
            return ahead[0] if ahead else {}
        t = rt.today or {}
        if self._kind == "today_remaining":
            rest = next((d for d in rt.forecast.days if d.get("partial")), None)
            return {**rest, "p50": t.get("rest_kwh", rest["p50"])} if rest else {}
        return t

    @property
    def native_value(self) -> float | None:
        v = self._day().get("p50")
        return None if v is None else float(v)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self._day()
        return {k: d.get(k) for k in ("date", "p10", "p90") if k in d}


class NimbusSolarTodaySensor(NimbusSolarEnergySensor):
    _attr_translation_key = "solar_forecast_today"
    _kind = "today"
    _entity_id = "sensor.nimbus_solar_forecast_today"


class NimbusSolarTodayRemainingSensor(NimbusSolarEnergySensor):
    _attr_translation_key = "solar_forecast_today_remaining"
    _kind = "today_remaining"
    _entity_id = "sensor.nimbus_solar_forecast_today_remaining"


class NimbusSolarTomorrowSensor(NimbusSolarEnergySensor):
    _attr_translation_key = "solar_forecast_tomorrow"
    _kind = "tomorrow"
    _entity_id = "sensor.nimbus_solar_forecast_tomorrow"


#: Nimbus's own solar forecast as daily energy, as other solar forecast integrations offer it.
SOLAR_ENERGY_SENSORS = (
    NimbusSolarTodaySensor,
    NimbusSolarTodayRemainingSensor,
    NimbusSolarTomorrowSensor,
)


class NimbusNightRecordSensor(SensorEntity):
    """The last night, planned against measured (night_record.py): the state is
    how far the plan missed, in kWh (below zero: worse than planned); the
    attributes are the causes, the energy balance with what no reading accounts
    for, and the same for the nights before. `tonight`: how the coming night may
    really end (night_range.py)."""

    _attr_has_entity_name = True
    _attr_translation_key = "night_record"
    _attr_should_poll = False
    _attr_native_unit_of_measurement = "kWh"
    _attr_suggested_display_precision = 1
    # The table of past nights is kept in Nimbus's own store.
    _unrecorded_attributes = frozenset({"nights"})

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_night_record"
        self.entity_id = "sensor.nimbus_night_record"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    async def async_added_to_hass(self) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        from . import night_record

        await night_record.async_ensure_loaded(self.hass, self._entry.entry_id)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                night_record.SIGNAL_UPDATED.format(self._entry.entry_id),
                self.async_write_ha_state,
            )
        )

    def _nights(self) -> list[dict[str, Any]]:
        from . import night_record

        return night_record.nights(self._entry.entry_id)

    @property
    def native_value(self) -> float | None:
        nights = self._nights()
        return nights[-1].get("miss_kwh") if nights else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from . import night_record

        nights = self._nights()
        tonight = night_record.tonight(self._entry.entry_id)
        if not nights:
            return {"tonight": tonight} if tonight else {}
        return {
            **nights[-1],
            "tonight": tonight or None,
            "nights": [
                {
                    "night": n["night"],
                    "miss_kwh": n.get("miss_kwh"),
                    **(n.get("causes_kwh") or {}),
                    "remainder_kwh": (n.get("balance") or {}).get("remainder_kwh"),
                    "kwh_per_point": (n.get("battery") or {}).get("kwh_per_point"),
                }
                for n in nights[-14:]
            ],
        }


class NimbusBatteryLearnedSensor(SensorEntity):
    """What 1 % of the battery really gives, learned from its own nights
    (battery_learner.py), beside what the settings say and which came closer. In
    shadow: no plan reads it."""

    _attr_has_entity_name = True
    _attr_translation_key = "battery_learned"
    _attr_should_poll = False
    _attr_native_unit_of_measurement = "kWh"
    _attr_suggested_display_precision = 3
    _unrecorded_attributes = frozenset({"last_nights"})

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_battery_learned"
        self.entity_id = "sensor.nimbus_battery_learned"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    async def async_added_to_hass(self) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        from . import battery_learner

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                battery_learner.SIGNAL_UPDATED.format(self._entry.entry_id),
                self.async_write_ha_state,
            )
        )

    @property
    def native_value(self) -> float | None:
        from . import battery_learner

        return battery_learner.result(self._entry.entry_id).get("kwh_per_point")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from . import battery_learner

        return dict(battery_learner.result(self._entry.entry_id))


class NimbusPriceLearningSensor(SensorEntity):
    """What learned prices would have earned (solver_inputs/price_learning.py):
    the state is the mean a day over the last 14 counted days, in the home's own
    currency; the attributes are the verdict, the lessons and the days."""

    _attr_has_entity_name = True
    _attr_translation_key = "price_learning"
    _attr_should_poll = False
    _attr_suggested_display_precision = 2
    _unrecorded_attributes = frozenset({"daily", "lessons"})

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_price_learning"
        self.entity_id = "sensor.nimbus_price_learning"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    async def async_added_to_hass(self) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        from .solver_inputs import price_learning

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, price_learning.SIGNAL_UPDATED, self.async_write_ha_state
            )
        )

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self.hass.config.currency if self.hass else None

    @property
    def native_value(self) -> float | None:
        from .solver_inputs import price_learning

        return price_learning.view().get("per_day")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from .solver_inputs import price_learning

        return dict(price_learning.view())


class NimbusSolarForecastSensor(SensorEntity):
    """Nimbus's own solar forecast (solar_forecaster_ha.py): the expected PV power now, with the next
    four days as `forecast: [{time, value, lower, upper}]` (kW; p50, p10, p90), the generic shape
    every Solver reader already understands, plus what the forecaster learned and how it scores."""

    _attr_has_entity_name = True
    _attr_translation_key = "solar_forecast"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "kW"
    _attr_should_poll = False
    # The forecast rows and the per-day table are large and replaced every 5 minutes.
    _unrecorded_attributes = frozenset(
        {
            "forecast",
            "days",
            "today",
            "measured_today",
            "scoreboard",
            "scoreboard_from_before",
            "yardsticks",
            "made_at",
            "arrays",
            "score",
            "weather_runs",
            "weather",
            "attribution",
        }
    )

    def __init__(self, entry: NimbusConfigEntry, sw_version: str | None) -> None:
        from .const import SOLAR_FORECASTER_UNIQUE_ID_SUFFIX

        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{SOLAR_FORECASTER_UNIQUE_ID_SUFFIX}"
        self.entity_id = "sensor.nimbus_solar_forecast"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    async def async_added_to_hass(self) -> None:
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        from . import solar_forecaster_ha

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                solar_forecaster_ha.SIGNAL_UPDATED.format(self._entry.entry_id),
                self.async_write_ha_state,
            )
        )

    @property
    def native_value(self) -> float | None:
        from . import solar_forecaster_ha

        rt = solar_forecaster_ha.runtime_for(self._entry.entry_id)
        return None if rt is None else rt.state_kw()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from . import solar_forecaster_ha

        rt = solar_forecaster_ha.runtime_for(self._entry.entry_id)
        return {} if rt is None else rt.attributes()
