"""Coordinator for Nimbus -- owns the trained model, the daily retrain
schedule, and the periodic (cheap, inference-only) forecast-publish cycle.

Two independent timers, deliberately kept separate:
  - Retrain (expensive, once a day, via async_track_time_change at a
    configured local hour): re-fits the model from real recorder history.
  - Update (cheap, every UPDATE_INTERVAL_MINUTES, the normal
    DataUpdateCoordinator tick): re-runs inference with whatever model is
    currently loaded and republishes the forecast. Never retrains.

Every call into scikit-learn or disk I/O goes through an executor
(hass.async_add_executor_job / the recorder's own executor for DB reads) --
never directly on the event loop.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import math
import pickle
from bisect import bisect_right
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import numpy as np
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import (
    device_observation,
    forecast_hold,
    household_members,
    recording,
    temp_forecast_store,
    temperature_history,
)
from .anomaly import (
    SKILL_LEAD,
    SKILL_PENDING_MAX,
    ResidualDriftStatus,
    SkillHour,
    add_skill,
    detect_skill_loss,
    residual_drift_status,
    skill_status,
)
from .const import (
    CONF_BATTERY_PARTICIPANT_CHARGER_METERING,
    CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE,
    CONF_BATTERY_PARTICIPANT_POWER_SENSOR,
    CONF_BATTERY_SENSOR,
    CONF_CONTROLLABLE_LOAD_POWER_SENSOR,
    CONF_CURTAILMENT_SENSOR,
    CONF_EXPECTED_LOAD_KW,
    CONF_FORECAST_HORIZON_HOURS,
    CONF_GRID_SENSOR,
    CONF_HUMIDITY_SENSOR,
    CONF_HYBRID_RECENT_DAYS,
    CONF_LOAD_SENSOR,
    CONF_LOAD_WEATHER_ENABLED,
    CONF_OCCUPANCY_DEPARTURE,
    CONF_OCCUPANCY_ENTITY,
    CONF_OCCUPANCY_ON_MEANS_AWAY,
    CONF_OCCUPANCY_RETURN,
    CONF_PART_OF,
    CONF_RETRAIN_HOUR_LOCAL,
    CONF_RUN_HOLD_HOURS,
    CONF_RUN_HOLD_LEARNED_WHEN_OFF,
    CONF_RUNNING_THRESHOLD_KW,
    CONF_SCHEDULE_END_HOUR,
    CONF_SCHEDULE_START_HOUR,
    CONF_SIGNAL_ROLE,
    CONF_SOLAR_SENSOR,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_TEMPERATURE_FORECAST_SENSOR,
    CONF_TEMPERATURE_SENSOR,
    CONF_TRAIN_DAYS,
    CONF_TRAINING_SOURCE,
    DEFAULT_FALLBACK_HUMIDITY_PCT,
    DEFAULT_FALLBACK_TEMPERATURE_C,
    DEFAULT_FORECAST_HORIZON_HOURS,
    DEFAULT_HYBRID_RECENT_DAYS,
    DEFAULT_RETRAIN_HOUR_LOCAL,
    DEFAULT_RUN_HOLD_HOURS,
    DEFAULT_TRAIN_DAYS,
    DEFAULT_TRAINING_SOURCE,
    DOMAIN,
    FORECAST_INCOMPLETE_RULE,
    FORECAST_NOT_TRAINED,
    FORECAST_ORIGIN_LEARNED,
    FORECAST_ORIGIN_RULE,
    FORECAST_READY,
    LAG_LONG_STEPS,
    MIN_FORECAST_HORIZON_HOURS,
    MIN_TRAINING_POINTS,
    PARTICIPANT_CHARGER_METERING_OUTSIDE,
    RESAMPLE_MINUTES,
    SIGNAL_ROLE_HUMIDITY,
    SIGNAL_ROLE_OTHER,
    SIGNAL_ROLE_TEMPERATURE,
    STALE_MODEL_WARN_DAYS,
    SUBENTRY_TYPE_BATTERY_PARTICIPANT,
    SUBENTRY_TYPE_CONTROLLABLE_LOAD,
    SUBENTRY_TYPE_SIGNAL,
    TRAINING_SOURCE_HYBRID,
    TRAINING_SOURCE_LTS,
    TRAINING_SOURCE_RECORDER,
    UPDATE_INTERVAL_MINUTES,
)
from .house_meter import without_charging
from .ml import occupancy as occupancy_model
from .ml import pattern as load_pattern
from .ml.features import FEATURE_NAMES
from .ml.model import (
    DEFAULT_RUN_HOURS,
    MAX_RESIDUALS_STORED,
    TRAINED_MODEL_SCHEMA_VERSION,
    PredictionResult,
    TrainedModel,
    _build_grid,
    calibrated_band,
    calibration_half_width,
    deterministic_values,
    predict,
    resample_last_value,
    run_started_at,
    thin_to_grid,
    train_model,
)
from .power_input_check import energy_unit_of, is_energy_unit, warn_ignored_once
from .power_units import is_power_unit, power_to_kw
from .solar_forecaster.runner import curtailing

# nimbus issue #375 (Mark Purcell, codebase review): matches
# _async_fetch_lts_history()'s own hardcoded period="hour" argument to
# statistics_during_period() below -- named here (not just inline) so
# the lag-staleness-cap override in _async_retrain() stays obviously in
# sync with the real LTS bucket width if that literal ever changes.
_LTS_PERIOD_MINUTES = 60
# Household, 3 Dec 2026: a retrain reads its recorder history this many hours at a
# time, so a fast sensor's 30 days are never all in memory as full states at once.
HISTORY_CHUNK = timedelta(hours=6)

_LOGGER = logging.getLogger(__name__)


def _unconvertible_unit_message(unit: object, *, lts: bool = False) -> str:
    """Log format for a unit the power converter cannot convert. nimbus issue
    #1562: an energy unit gets a message that says what is wrong, instead
    of the generic one, which read as if 'treating as kW' were harmless."""
    source = "%s LTS reports" if lts else "%s reported"
    if is_energy_unit(unit):
        return (
            source + " '%s', an energy unit: this is an energy counter, not a "
            "power sensor, and its values cannot be read as kW. Configure a "
            "power sensor (W or kW) instead."
        )
    return source + " unconvertible unit '%s' -- treating as kW as-is"


# Cold-start retrain tasks by subentry_id, module-level (#211): a re-entrant
# async_setup_entry() builds a second coordinator for the same subentry, and its retrain
# must cancel the first one's rather than run beside it (#210/#213).
_retrain_tasks: dict[str, Any] = {}


# Real, confirmed live 2026-08-17 -- see _async_fetch_recorder_history()'s
# own comment at the point this is used for the full incident. A generous
def _stored_statistics_unit(hass: HomeAssistant, entity_id: str) -> str | None:
    """The unit the recorder stores with `entity_id`'s long-term statistics,
    or None. Runs on the recorder's executor (callers are inside `_fetch`)."""
    try:
        from homeassistant.components.recorder.statistics import get_metadata

        entry = (get_metadata(hass, statistic_ids={entity_id}) or {}).get(entity_id)
    except Exception:  # noqa: BLE001 -- a unit lookup must never stop training
        return None
    if not entry:
        return None
    return (entry[1] or {}).get("unit_of_measurement") or None


# Sanity ceiling for convert_power history points: far above any real household sensor
# (~50 kW), far below overflow/unit glitches (thousands+).
MAX_SANE_POWER_KW = 1000.0

# (entity_id, timestamp) pairs already reported as implausible. The same
# recorded point is re-read on every retrain; it is dropped every time, but
# the WARNING is for the first time only (later reads log at debug).
_IMPLAUSIBLE_POINTS_WARNED: set[tuple[str, str]] = set()


def _implausible_log(entity_id: str, when) -> Callable[..., None]:
    key = (entity_id, str(when))
    if key in _IMPLAUSIBLE_POINTS_WARNED:
        return _LOGGER.debug
    _IMPLAUSIBLE_POINTS_WARNED.add(key)
    return _LOGGER.warning


# runtime-data (Bronze): entry.runtime_data type, defined here to avoid an import cycle;
# the forward reference is safe because `type` is lazy.
type NimbusConfigEntry = ConfigEntry[dict[str, NimbusCoordinator]]


def band_limits(y_train: Any, *, allow_negative: bool) -> tuple[float, float]:
    """The floor and ceiling a forecast's confidence band is clamped to: the
    signal's own observed range plus a 20% margin (see the band code in
    `_async_update_data` for why).

    nimbus #1835 (TD944, 17 Oct 2026): a load whose history touches 0 got a
    floor 20% of its range BELOW zero, so its band's lower bound read -0.2 kW,
    which a load cannot draw. The floor is never below 0 for a signal that
    cannot be negative (a Load), nor for one whose own history has never been
    negative (a solar or whole-house Power Signal). Battery and grid, whose
    history does go negative, keep the margin below their minimum."""
    y_min = float(np.min(y_train))
    y_max = float(np.max(y_train))
    y_range = y_max - y_min
    margin = y_range * 0.2 if y_range > 1e-9 else max(abs(y_max), 1.0) * 0.2
    floor = y_min - margin
    if not allow_negative or y_min >= 0.0:
        floor = max(floor, 0.0)
    return floor, y_max + margin


class NimbusCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Owns one load's model lifecycle and produces its published forecast
    payload. One instance per "load" subentry -- e.g. HWS L1, HWS L3, and
    Pool each get their own coordinator (and own device, own model, own
    forecast sensor) even though they all live under the same Nimbus hub
    config entry.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{subentry.subentry_id}",
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )
        self.entry = entry
        self.subentry = subentry
        self._trained: TrainedModel | None = None
        self._model_path = Path(
            hass.config.path(".storage", f"nimbus_load_{subentry.subentry_id}.pkl")
        )
        self._unsub_retrain: Any = None
        self._retraining = False
        # DC-006 slice 2 (nimbus #1574): the device setup's mode and
        # document, read at most once a minute, and the last good reading
        # of each observation input for `active` (device_observation).
        self._observation_hold = device_observation.ObservationHold()
        self._contract_state: tuple[str, dict[str, Any] | None] = ("legacy", None)
        self._contract_read_at: datetime | None = None
        #: The observation inputs of the last cycle, for diagnostics.
        self._observation_inputs: dict[str, dict[str, Any]] = {}
        # #373 (Mark): last retrain failure, published as a diagnostic attribute so a
        # broken retrain shows without the log. None after a success.
        self._last_retrain_error: str | None = None
        # nimbus issue #1556: when retraining started returning no model
        # (too few usable points), and whether this failure episode has
        # already been warned about. Both reset when a retrain succeeds.
        self._retrain_failing_since: datetime | None = None
        self._stale_model_warned = False
        # Home Assistant's own downtime inside the current training
        # window, read once per retrain (_async_fetch_recorder_downtime).
        self._retrain_downtime: list[tuple[datetime, datetime]] = []
        # nimbus #1847: the away profile and whether this load keeps it,
        # built at each retrain (and once at start-up) when an occupancy
        # entity is configured. None until then.
        self._occupancy: dict[str, Any] | None = None
        self._occupancy_bootstrapping = False

        # Confidence-band calibration buffer, persisted apart from the model so it
        # survives retrains (see ml/model.py calibrated_band()).
        self._residual_path = Path(
            hass.config.path(
                ".storage", f"nimbus_load_{subentry.subentry_id}_residuals.json"
            )
        )
        self._residuals: list[float] = []
        # The pattern learner's own history (ml/pattern.py): the load's
        # 15-minute means up to _pattern_grid_end (UTC quarter hours), the
        # last raw reading before it (it carries into the next quarter),
        # whether the first fill has run, and the last adjustment, reused
        # until the next quarter hour.
        self._pattern_grids: dict[str, dict[datetime, float]] = {}
        self._pattern_grid_end: datetime | None = None
        self._pattern_older: dict[datetime, float] = {}
        self._pattern_tails: dict[str, tuple[datetime, float] | None] = {}
        self._pattern_state = "empty"  # empty / filling / ready
        self._pattern_home: tuple[bool, ...] = ()
        # (quarter hour, forecast, summary, (big loads' power, level) it saw)
        self._pattern_cache: tuple[datetime, list[float], dict, tuple] | None = None
        # The quarter hour whose finished forecast is kept, and when the one in
        # use was made while an earlier one is held (forecast_hold.py).
        self._hold_quarter: datetime | None = None
        self._held_from: datetime | None = None
        # Alert-fatigue guardrail for the anomaly layer's residual-drift
        # check (2026-08-25) -- log once when drift STARTS, not every
        # single tick while it remains ongoing. Reset to False the
        # moment the drift clears, so a genuinely new/repeat episode
        # still logs again rather than being silenced forever by one
        # earlier warning.
        self._residual_drift_flagged = False
        # #187 (Mark): drift telemetry read every cycle, even when nothing fired;
        # "watching: False" during cold start is a real answer.
        self._residual_drift_status: ResidualDriftStatus = ResidualDriftStatus(
            watching=False, sample_count=0
        )
        # In-memory only, not persisted -- (timestamp, predicted value)
        # for the nearest-term point of the LAST published forecast, so
        # the NEXT update cycle can compare it against what actually
        # happened. Lost on restart; self-heals within one cycle (~15
        # min), not worth the complexity of persisting a timestamp
        # that's stale the moment HA restarts anyway.
        self._last_step_prediction: tuple[datetime, float] | None = None
        # Skill check (13 Dec 2026): forecasts made SKILL_LEAD ahead, each
        # with the reading at the moment it was made, judged against the
        # reading at their target time.
        self._skill_pending: list[tuple[datetime, float, float]] = []
        # The judged forecasts summed by hour, eight days of them, kept across
        # restarts: the drift warning weighs the last day against the days
        # before it.
        self._skill_hours: list[SkillHour] = []
        self._skill_path = Path(
            hass.config.path(
                ".storage", f"nimbus_load_{subentry.subentry_id}_skill_hours.json"
            )
        )
        # #269 (Mark): a failed weather.get_forecasts (often the restart race) no longer
        # trains on zero temperature.
        # Mitigation A: serve the last good forecast, keyed by entity_id so a
        # reconfigured sensor never inherits the old one's values. Kept in
        # hass.data (`_temp_forecast_cache_store`), so it outlives an entry
        # reload (#2442).
        # Mitigation B: warn on every success->failure, INFO on recovery, so a chronic
        # failure days later is still loud. None = never fetched.
        self._last_temp_forecast_ok: bool | None = None
        # #2442: a first fetch that comes back empty is asked again before it
        # warns; True once one has.
        self._temp_forecast_empty_once = False

    # -- config accessors -- only the load sensor is per-subentry (the one
    # thing that's genuinely different for each load). Everything else
    # (temperature sensors, horizon, retrain hour, training window) is a
    # *shared* setting, set once on the hub's own "Configure" and read from
    # entry.options -- moved here 2026-08-14 after re-entering the same
    # values on every one of 18 planned loads was real, unnecessary
    # friction. -----------------------------------------------------------

    @property
    def _load_sensor(self) -> str:
        return self.subentry.data[CONF_LOAD_SENSOR]

    def _feature_or_none(self, sensor: str | None) -> str | None:
        """A shared feature sensor, or None when it is this subentry's own
        target. A model given its own target as an input learns to copy it
        through, so its validation error is meaningless (nimbus issue
        #1540: a temperature signal on the hub's own temperature sensor
        validated at 0.03 degC four hours out). Every feature accessor goes
        through this, so a feature is absent from training and prediction
        alike, exactly as if it were not configured.
        """
        if sensor is None or sensor == self._load_sensor:
            return None
        return sensor

    def _trained_on_own_source(self) -> bool:
        """True when the loaded model learned from a feature that is this
        subentry's own source (nimbus issue #1540).

        A model persisted before the guard above was trained with that
        feature, and is now fed its untrained default instead, so it is
        replaced at once rather than at the next nightly retrain. Read from
        the model's own training rows: a column the guard dropped is a
        constant there, one it learned from is not. A model retrained since
        has the constant column, so this fires once.
        """
        x_train = getattr(self._trained, "x_train", None)
        if not isinstance(x_train, np.ndarray) or x_train.ndim != 2:
            return False
        if x_train.shape[0] == 0:
            return False
        for key, feature in (
            (CONF_TEMPERATURE_SENSOR, "temp_c"),
            (CONF_HUMIDITY_SENSOR, "humidity_pct"),
            (CONF_CURTAILMENT_SENSOR, "curtailment"),
        ):
            if self.entry.options.get(key) != self._load_sensor:
                continue
            idx = FEATURE_NAMES.index(feature)
            if idx < x_train.shape[1] and np.ptp(x_train[:, idx]) > 1e-9:
                return True
        return False

    @property
    def _temp_sensor(self) -> str | None:
        return self._feature_or_none(self.entry.options.get(CONF_TEMPERATURE_SENSOR))

    @property
    def _temp_forecast_sensor(self) -> str | None:
        # The forecast stands in for the temperature feature at predict
        # time, so it goes wherever that feature goes: a subentry that
        # trained without temperature (its source IS the temperature
        # sensor) must not be fed a temperature forecast either (#1540).
        if self._temp_sensor is None and self.entry.options.get(
            CONF_TEMPERATURE_SENSOR
        ):
            return None
        return self._feature_or_none(
            self.entry.options.get(CONF_TEMPERATURE_FORECAST_SENSOR)
        )

    @property
    def _humidity_sensor(self) -> str | None:
        return self._feature_or_none(self.entry.options.get(CONF_HUMIDITY_SENSOR))

    @property
    def _curtailment_sensor(self) -> str | None:
        return self._feature_or_none(self.entry.options.get(CONF_CURTAILMENT_SENSOR))

    @property
    def _occupancy_entity(self) -> str | None:
        """nimbus #1847: the hub's home / away entity, if configured."""
        return self._feature_or_none(self.entry.options.get(CONF_OCCUPANCY_ENTITY))

    @property
    def _occupancy_on_means_away(self) -> bool:
        return bool(self.entry.options.get(CONF_OCCUPANCY_ON_MEANS_AWAY, False))

    # Real measured power sensors only, never a plan/forecast entity. All three return
    # None for any power-signal subentry (2026-08-15): a feature held flat across the
    # horizon anchors a recursive forecast (a stale feature flipped a +13 kW evening to
    # -26 kW in tests); lags already carry the signal's own behaviour. Loads keep them
    # as a coarse "what is the system doing" hint.
    def _power_feature_or_none(self, sensor: str | None, role: str) -> str | None:
        """The shared Battery/Grid/Solar feature sensor, or None when it
        must not be used: it is this subentry's own target (see the comment
        above), or -- nimbus issue #1562 -- it reports an energy unit. An
        energy counter is not a power reading, and before #1562 it was read
        as kW regardless. Ignoring it here, in the one accessor both
        training and prediction go through, keeps the two consistent: the
        feature is absent from both, exactly as if it were not configured.
        """
        if sensor is None or self._feature_or_none(sensor) is None:
            return None
        unit = energy_unit_of(self.hass, sensor)
        if unit is not None:
            warn_ignored_once(sensor, unit, role)
            return None
        return sensor

    @property
    def _battery_sensor(self) -> str | None:
        if self.subentry.subentry_type == SUBENTRY_TYPE_SIGNAL:
            return None
        sensor = self.entry.options.get(CONF_BATTERY_SENSOR)
        return self._power_feature_or_none(sensor, "battery")

    @property
    def _grid_sensor(self) -> str | None:
        if self.subentry.subentry_type == SUBENTRY_TYPE_SIGNAL:
            return None
        sensor = self.entry.options.get(CONF_GRID_SENSOR)
        return self._power_feature_or_none(sensor, "grid")

    @property
    def _solar_sensor(self) -> str | None:
        if self.subentry.subentry_type == SUBENTRY_TYPE_SIGNAL:
            return None
        sensor = self.entry.options.get(CONF_SOLAR_SENSOR)
        return self._power_feature_or_none(sensor, "solar")

    # Per-load schedule window, stored as HH:MM(:SS) from the TimeSelector and converted
    # here to the decimal hour ml/features.py expects.
    @property
    def _schedule_start_hour(self) -> float | None:
        return _parse_time_to_hour(self.subentry.data.get(CONF_SCHEDULE_START_HOUR))

    @property
    def _schedule_end_hour(self) -> float | None:
        return _parse_time_to_hour(self.subentry.data.get(CONF_SCHEDULE_END_HOUR))

    # Third, separate opt-in -- see const.py's CONF_EXPECTED_LOAD_KW
    # comment for the full three-mode explanation. Only takes effect in
    # predict() when both schedule bounds above are also set.
    @property
    def _expected_load_kw(self) -> float | None:
        return self.subentry.data.get(CONF_EXPECTED_LOAD_KW)

    def _burst_eligible(self) -> bool:
        """nimbus #2129/#2137: a load learned as running in bursts, with no
        threshold of its own, that is neither a power signal nor the whole
        house -- the loads whose runs are forecast by their usual length."""
        return (
            getattr(self._trained, "run_threshold_kw", None) is not None
            and self._running_threshold_kw is None
            and not self._seasonal_anchor
            and not self._allow_negative
        )

    async def _async_run_started(
        self, recent: list[tuple[datetime, float]], now_utc: datetime
    ) -> datetime | None:
        """nimbus #2129: when a bursty load's current run started, for
        predict()'s learned run length; None when it isn't running, has a
        threshold of its own (#1703), was never learned as bursty, or is a
        power signal or the whole house. The
        lag window is too short to see a long run's start, so while it runs
        the recorder is read back as far as its longest past run, up to a
        day."""
        trained = self._trained
        threshold = getattr(trained, "run_threshold_kw", None)
        # An appliance or circuit only: never a power signal or the whole
        # house (the seasonal-anchored ones), whose forecast the Solver reads.
        if threshold is None or not self._burst_eligible():
            return None
        if run_started_at(recent, threshold, now_utc) is None:
            return None
        longest = max((*getattr(trained, "run_hours", ()), DEFAULT_RUN_HOURS))
        back = timedelta(hours=min(24.0, longest + 1.0))
        try:
            readings = await self._async_fetch_recorder_history(
                self._load_sensor,
                now_utc - back,
                now_utc,
                convert_power=self._convert_power_for_target,
            )
        except Exception:  # the short window still answers
            _LOGGER.debug("Nimbus #2129: run-start read failed", exc_info=True)
            readings = []
        return run_started_at(readings or recent, threshold, now_utc)

    # nimbus #1703: the per-load "running" hold -- see const.py.
    @property
    def _running_threshold_kw(self) -> float | None:
        value = self.subentry.data.get(CONF_RUNNING_THRESHOLD_KW)
        return float(value) if value not in (None, "") else None

    @property
    def _run_hold_hours(self) -> float:
        value = self.subentry.data.get(CONF_RUN_HOLD_HOURS)
        try:
            hours = float(value)
        except (TypeError, ValueError):
            return DEFAULT_RUN_HOLD_HOURS
        return hours if hours > 0 else DEFAULT_RUN_HOLD_HOURS

    @property
    def _run_hold_learned_when_off(self) -> bool:
        return bool(self.subentry.data.get(CONF_RUN_HOLD_LEARNED_WHEN_OFF))

    @property
    def _signal_role(self) -> str:
        return self.subentry.data.get(CONF_SIGNAL_ROLE, SIGNAL_ROLE_OTHER)

    @property
    def _convert_power_for_target(self) -> bool:
        """False for Temperature/Humidity power-signal subentries -- their
        own forecast target is never a power quantity, so attempting a
        power-unit conversion against a real °C/% unit always fails
        and only ever produces a spurious "unconvertible unit -- treating
        as kW as-is" WARNING every coordinator cycle. Real bug found live
        2026-09-03: a household was guided to add Temperature/Humidity
        signals with SIGNAL_ROLE_OTHER (the only option that existed at
        the time), which left this True unconditionally. True for every
        other role (Battery/Solar/Grid/other) and for every load
        subentry, unchanged -- those genuinely are power quantities.
        """
        return self._signal_role not in (SIGNAL_ROLE_TEMPERATURE, SIGNAL_ROLE_HUMIDITY)

    @property
    def _allow_negative(self) -> bool:
        """True only for a "power signal" subentry (Battery/Grid/etc) --
        real, genuinely signed targets (negative = charging/exporting),
        unlike a load (physically can never draw negative power). Fixes
        a real bug found live 2026-08-15: predict()'s own clamp-to-zero,
        correct for loads, was silently zeroing every negative Battery
        prediction (i.e. every "it's charging" prediction) into a wrong
        0.0 -- see ml/model.py's own predict() docstring for the full
        story.
        """
        return self.subentry.subentry_type == SUBENTRY_TYPE_SIGNAL

    @property
    def _seasonal_anchor(self) -> bool:
        """True for power-signal subentries (unchanged, existing
        behaviour) AND for the Whole House load specifically -- confirmed
        live 2026-08-15: Whole House's own recursive forecast showed a
        real, repeating ~1-1.5kW isolated spike at exactly 00:05 every
        single simulated day (1.50->3.40->2.78, 2.82->4.27->3.14, ...),
        the same recursive-lag-chain exposure-bias signature already
        root-caused and fixed for Battery/Grid/Solar earlier the same
        day -- Whole House genuinely shares a real midnight-boundary step
        (the same P2P-sell-to-self-consume automation transition that
        broke Battery's own forecast) even though it's registered as a
        "load" subentry, not a "power signal" one. Every OTHER load
        (a pool pump, an AC zone) keeps the original self-feeding lag
        behaviour unchanged -- those genuinely benefit from real near-
        term momentum carry-over in a way a system-level aggregate does
        not. Deliberately a SEPARATE flag from _allow_negative (Whole
        House still physically can't draw negative power, so its own
        predict() clamp-to-zero must stay active) -- these two properties
        answer two genuinely different questions and must never be
        conflated into one.

        Which load is the Whole House is the wizard-configured whole-house
        sensor (CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR), and nothing
        else: an entity_id literal stopped matching the moment a household
        renamed its meter (2026-09-02, the #6/#7 fixes silently off), and
        nimbus #1994 removed the last one. Blank means no load is treated
        as the Whole House.
        """
        return (
            self.subentry.subentry_type == SUBENTRY_TYPE_SIGNAL or self._is_whole_house
        )

    @property
    def _is_whole_house(self) -> bool:
        """Whether this forecasts the wizard's whole-house meter."""
        sensor = self.entry.options.get(CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR)
        return bool(sensor and self._load_sensor == sensor)

    def _charging_in_meter(self) -> list[tuple[str, bool, str | None]]:
        """The Battery Participants whose charging is taken off this load's
        history (house_meter.py): (power sensor, positive is charge, metering
        setting). Only for the whole-house meter; they are planned on their
        own, so the forecast must not carry them too."""
        if not self._is_whole_house:
            return []
        out = []
        for sub in (getattr(self.entry, "subentries", None) or {}).values():
            if sub.subentry_type != SUBENTRY_TYPE_BATTERY_PARTICIPANT:
                continue
            sensor = sub.data.get(CONF_BATTERY_PARTICIPANT_POWER_SENSOR)
            metering = sub.data.get(CONF_BATTERY_PARTICIPANT_CHARGER_METERING)
            if (
                not sensor
                or sensor == self._load_sensor
                or metering == PARTICIPANT_CHARGER_METERING_OUTSIDE
            ):
                continue
            unit = energy_unit_of(self.hass, sensor)
            if unit is not None:
                warn_ignored_once(sensor, unit, "battery participant power")
                continue
            positive = bool(
                sub.data.get(CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE)
            )
            out.append((sensor, positive, metering))
        return out

    async def _async_without_charging(
        self,
        events: list[tuple[datetime, float]],
        fetch: Callable[[str], Awaitable[list[tuple[datetime, float]]]],
        hourly_before: datetime | None = None,
    ) -> list[tuple[datetime, float]]:
        """This load's history with the charging inside its meter taken off.
        Points before `hourly_before` are hourly means, not changes.
        `fetch` reads one participant's power (kW) over the same time, the same
        way. One that cannot be read is left in, with a warning."""
        cars = []
        for sensor, positive, metering in self._charging_in_meter():
            try:
                power = await fetch(sensor)
            except Exception:
                _LOGGER.warning(
                    "%s: %s could not be read, so its charging stays in this "
                    "load's history",
                    self.subentry.title,
                    sensor,
                    exc_info=True,
                )
                continue
            sign = 1.0 if positive else -1.0
            cars.append(([(t, sign * v) for t, v in power], metering))
        if not cars:
            return events
        return await self.hass.async_add_executor_job(
            without_charging, events, cars, hourly_before
        )

    @property
    def _mode(self) -> str:
        """Which of the three real modes this load is actually in right
        now, purely from its own live config -- computed in exactly one
        place so both _async_update_data() return paths (trained and
        not-yet-trained) report the identical answer, rather than two
        copies of the same if/elif drifting apart over time.
        """
        has_schedule = (
            self._schedule_start_hour is not None
            and self._schedule_end_hour is not None
        )
        if has_schedule and self._expected_load_kw is not None:
            return "deterministic"
        if has_schedule:
            return "scheduled_ml"
        return "unscheduled"

    @property
    def _horizon_hours(self) -> int:
        """Never shorter than the Solver's plan (nimbus issue #1566): a
        saved value from before the minimum existed is raised to it."""
        configured = self.entry.options.get(
            CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS
        )
        try:
            configured = int(configured)
        except (TypeError, ValueError):
            configured = DEFAULT_FORECAST_HORIZON_HOURS
        return max(configured, MIN_FORECAST_HORIZON_HOURS)

    @property
    def _retrain_hour(self) -> int:
        return self.entry.options.get(
            CONF_RETRAIN_HOUR_LOCAL, DEFAULT_RETRAIN_HOUR_LOCAL
        )

    @property
    def _retrain_minute(self) -> int:
        """Which minute of `_retrain_hour` THIS subentry retrains at
        (nimbus issue #1217).

        **The defect this spreads.** Every subentry scheduled at
        `minute=0, second=0`, so all of them fired at the same instant
        and trained back to back on one executor pool. Measured on the
        reference household, 2026-09-25: five models retrained between
        06:00:45 and 06:01:23 on 3,360-4,205 points each, and **21 of
        that day's 21 "previous cycle still in progress" skips fell in
        hour 06 -- zero in the other 23.**

        That burst is not only its own noise. A recorder read waits
        `future.result(timeout=30)` and degrades to `[]` on failure,
        logging at DEBUG; inside this window the quality rescore's SoC
        read timed out at **exactly 30.121 s** (started 06:00:03.517,
        first contention warning 06:00:33.638) and the day was scored
        against a hardcoded 50% opening state of charge -- #1214, which
        published EPR 21.11% for a day that scores 68.86%.

        **Deterministic, not random.** Derived from the subentry id via
        a stable digest, so a given subentry lands on the same minute
        across restarts and across processes. `hash()` would not do:
        Python randomises string hashing per process, so the schedule
        would move on every restart and a household could never predict
        when its own signal retrains.

        **Spread over the hour, not beyond it.** The configured retrain
        hour stays the retrain hour -- this only decides where inside it
        a given subentry lands, so an install with one subentry is
        unchanged in spirit and an install with twenty-five stops
        stacking them on one second.
        """
        digest = hashlib.sha256(
            str(self.subentry.subentry_id).encode("utf-8")
        ).hexdigest()
        return int(digest[:8], 16) % 60

    @property
    def _train_days(self) -> int:
        return self.entry.options.get(CONF_TRAIN_DAYS, DEFAULT_TRAIN_DAYS)

    @property
    def _training_source(self) -> str:
        # Deliberately a get-with-default (never assumed present) -- existing installs
        # that upgrade into this build will not have this option key at all until they
        # re-open the Forecaster options form, and the default must resolve to the
        # exact prior recorder-only behaviour so a silent upgrade never changes an
        # install's own training path.
        return self.entry.options.get(CONF_TRAINING_SOURCE, DEFAULT_TRAINING_SOURCE)

    @property
    def _hybrid_recent_days(self) -> int:
        return self.entry.options.get(
            CONF_HYBRID_RECENT_DAYS, DEFAULT_HYBRID_RECENT_DAYS
        )

    # -- lifecycle ----------------------------------------------------------

    async def async_setup(self) -> None:
        """Load a persisted model if present, then wire up the nightly retrain."""
        self._trained = await self.hass.async_add_executor_job(
            self._load_model_from_disk
        )
        self._residuals = await self.hass.async_add_executor_job(
            self._load_residuals_from_disk
        )
        self._skill_hours = await self.hass.async_add_executor_job(
            self._load_skill_hours_from_disk
        )

        self._unsub_retrain = async_track_time_change(
            self.hass,
            self._handle_retrain_trigger,
            hour=self._retrain_hour,
            # nimbus issue #1217: spread the fleet across the hour rather
            # than stacking every subentry on the same second. See
            # `_retrain_minute` for the measurement behind this.
            minute=self._retrain_minute,
            second=0,
        )
        # #344 (Mark): async_on_unload covers a setup that fails in gather() before
        # runtime_data exists, which async_unload_entry() can't reach. Register the
        # idempotent async_unload, not the raw unsub, or the normal path unsubscribes
        # twice (#337).
        self.entry.async_on_unload(self.async_unload)

        # #373: a schema-stale model is served as a fallback but retrained at once; a
        # missing schema_version counts as current (skip, don't crash).
        needs_immediate_retrain = (
            self._trained is None
            or (
                getattr(self._trained, "schema_version", TRAINED_MODEL_SCHEMA_VERSION)
                != TRAINED_MODEL_SCHEMA_VERSION
            )
            or self._trained_on_own_source()
        )
        if needs_immediate_retrain:
            # No model (or a schema-stale one): retrain in the background, never
            # awaited. An inline await (2026-08-26) let several untrained subentries run
            # past HA's slow-setup timeout, causing duplicate-entity registration; the
            # untrained state is already well defined. #211: cancel any tracked retrain
            # for this subentry first (see _retrain_tasks).
            old_task = _retrain_tasks.pop(self.subentry.subentry_id, None)
            if old_task is not None and not old_task.done():
                old_task.cancel()
            _retrain_tasks[self.subentry.subentry_id] = self.hass.async_create_task(
                self._async_retrain()
            )

    def async_unload(self) -> None:
        if self._unsub_retrain is not None:
            self._unsub_retrain()
            self._unsub_retrain = None
        old_task = _retrain_tasks.pop(self.subentry.subentry_id, None)
        if old_task is not None and not old_task.done():
            old_task.cancel()

    async def _handle_retrain_trigger(self, _now: datetime) -> None:
        await self._async_retrain()

    async def _async_retrain(self) -> None:
        if self._retraining:
            _LOGGER.debug("Retrain already in progress, skipping overlapping trigger.")
            return
        self._retraining = True
        try:
            end = dt_util.utcnow()
            start = end - timedelta(days=self._train_days)
            self._retrain_downtime = await self._async_fetch_recorder_downtime(
                start, end
            )

            load_events = await self._async_fetch_load_history(start, end)
            # nimbus #1847: with occupancy, the away periods are left out of
            # training (so the home pattern isn't flattened by them) when
            # this load keeps the away profile.
            spans = await self._async_refresh_occupancy(load_events, start, end)
            if spans and self._occupancy is not None and self._occupancy["kept"]:
                load_events = occupancy_model.mask_away(load_events, spans)
            # These calls must use _async_fetch_recorder_history's wrapper: six still
            # named the removed _async_fetch_history (2026-08-31), silently killing
            # training on every subentry with temp/humidity/etc.
            temp_events = (
                await self._async_fetch_training_history(
                    self._temp_sensor, start, end, thin=True
                )
                if self._temp_sensor
                else []
            )
            humidity_events = (
                await self._async_fetch_training_history(
                    self._humidity_sensor, start, end, thin=True
                )
                if self._humidity_sensor
                else []
            )
            curtailment_events = (
                await self._async_fetch_training_history(
                    self._curtailment_sensor, start, end, binary=True, thin=True
                )
                if self._curtailment_sensor
                else []
            )
            # Real measured power history only -- convert_power=True since
            # a real inverter/meter sensor can report W (this household's
            # own solar sensor does) while a sibling reports kW; never an
            # optimizer's own plan/forecast entity.
            battery_events = (
                await self._async_fetch_training_history(
                    self._battery_sensor, start, end, convert_power=True, thin=True
                )
                if self._battery_sensor
                else []
            )
            grid_events = (
                await self._async_fetch_training_history(
                    self._grid_sensor, start, end, convert_power=True, thin=True
                )
                if self._grid_sensor
                else []
            )
            solar_events = (
                await self._async_fetch_training_history(
                    self._solar_sensor, start, end, convert_power=True, thin=True
                )
                if self._solar_sensor
                else []
            )

            # #375 (Mark): LTS/hybrid rows come from hourly buckets, so the lag cap
            # widens to one bucket plus a grid step (75 min); recorder-only keeps 45
            # min. See train_model()'s max_staleness_minutes.
            max_staleness_minutes = (
                _LTS_PERIOD_MINUTES + RESAMPLE_MINUTES
                if self._training_source
                in (TRAINING_SOURCE_LTS, TRAINING_SOURCE_HYBRID)
                else None
            )
            # DC-006 slice 2 (nimbus #1574): a model trained while the device
            # setup is `active` learns the contract's canonical sign; in
            # `legacy` nothing changes and the model is stamped "native".
            mode, document = await self._async_contract_state()
            trained_sign = device_observation.TRAINED_NATIVE
            if mode == "active" and document is not None:
                trained_sign = device_observation.TRAINED_CANONICAL
                battery_events = _signed(
                    battery_events,
                    device_observation.sign_flip(document, "battery_power"),
                )
                grid_events = _signed(
                    grid_events, device_observation.sign_flip(document, "grid_power")
                )
                solar_events = _signed(
                    solar_events, device_observation.sign_flip(document, "solar_power")
                )
            trained = await self.hass.async_add_executor_job(
                _train_model_job,
                load_events,
                temp_events,
                humidity_events,
                curtailment_events,
                start,
                end,
                self._schedule_start_hour,
                self._schedule_end_hour,
                battery_events,
                grid_events,
                solar_events,
                max_staleness_minutes,
                # nimbus issue #1206: name the signal in the training
                # logs. `subentry.title` is already this file's own
                # established identifier for exactly this -- the
                # residual-drift WARNING below uses it, and that line is
                # readable precisely because it is attributed.
                self.subentry.title,
                self._change_only_from(start, end),
            )
            if trained is None:
                self._note_retrain_without_model()
            if trained is not None:
                trained.power_feature_sign = trained_sign
                self._trained = trained
                # nimbus issue #1556: a model again, so the failure episode ends.
                self._retrain_failing_since = None
                self._stale_model_warned = False
                # nimbus issue #373: a genuine success clears any prior
                # failure -- a stale error attribute lingering after the
                # problem is actually fixed would be its own false alarm.
                self._last_retrain_error = None
                await self.hass.async_add_executor_job(
                    self._save_model_to_disk, trained
                )
                await self.async_request_refresh()
        except Exception as e:
            # #365 (Mark): log retrain failures through _LOGGER.exception so they reach
            # the health ring buffer; a bare task exception stayed silent for days.
            _LOGGER.exception(
                "Nimbus: retrain failed for subentry %s -- will retry on "
                "the next scheduled cycle",
                self.subentry.subentry_id,
            )
            self._last_retrain_error = f"{type(e).__name__}: {e}"
        finally:
            self._retraining = False

    # -- occupancy (nimbus #1847) --------------------------------------------

    async def _async_fetch_occupancy_history(
        self, entity_id: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, float]]:
        """The occupancy entity's history as (local time, 1.0 home / 0.0 away
        / NaN unknown), from the recorder."""

        on_means_away = self._occupancy_on_means_away

        def _fetch() -> list[tuple[datetime, float]]:
            states = get_significant_states(
                self.hass,
                start,
                end,
                [entity_id],
                minimal_response=False,
                significant_changes_only=False,
            ).get(entity_id, [])
            return [
                (
                    dt_util.as_local(s.last_changed),
                    occupancy_value(s.state, on_means_away=on_means_away),
                )
                for s in states
            ]

        return await get_instance(self.hass).async_add_executor_job(_fetch)

    async def _async_refresh_occupancy(
        self,
        load_events: list[tuple[datetime, float]],
        start: datetime,
        end: datetime,
    ) -> list[tuple[datetime, datetime]]:
        """Build the away profile and decide whether this load keeps it.
        Returns the away spans in the history (empty without occupancy)."""
        entity_id = self._occupancy_entity
        if entity_id is None:
            self._occupancy = None
            return []
        events = await self._async_fetch_occupancy_history(entity_id, start, end)
        start_l, end_l = dt_util.as_local(start), dt_util.as_local(end)

        def _build():
            # CPU-heavy over the whole training window: run in the executor,
            # never on the event loop (HACS review, hacs/default#12099).
            t = start_l.replace(
                minute=(start_l.minute // RESAMPLE_MINUTES) * RESAMPLE_MINUTES,
                second=0,
                microsecond=0,
            ) + timedelta(minutes=RESAMPLE_MINUTES)
            grid: list[datetime] = []
            while t < end_l:
                grid.append(t)
                t += timedelta(minutes=RESAMPLE_MINUTES)
            values = resample_last_value(
                load_events,
                grid,
                max_staleness=timedelta(minutes=3 * RESAMPLE_MINUTES),
            )
            profile = occupancy_model.build_profile(
                grid, values, events, now=end_l, slot_minutes=RESAMPLE_MINUTES
            )
            kept, test = occupancy_model.holds_up(
                grid, values, events, slot_minutes=RESAMPLE_MINUTES
            )
            return profile, kept, test, occupancy_model.away_periods(events, end_l)

        profile, kept, test, spans = await self.hass.async_add_executor_job(_build)
        self._occupancy = {
            "entity_id": entity_id,
            "events": events,
            "profile": profile,
            "kept": bool(kept and profile is not None),
            "test": test,
        }
        return spans

    async def _async_occupancy_bootstrap(self) -> None:
        """A model loaded from disk at start-up has no away profile until the
        next retrain; build it once from the same history."""
        try:
            end = dt_util.utcnow()
            start = end - timedelta(days=self._train_days)
            load_events = await self._async_fetch_load_history(start, end)
            await self._async_refresh_occupancy(load_events, start, end)
        except Exception:
            _LOGGER.warning(
                "Nimbus: occupancy profile for %s could not be built; the "
                "forecast runs without it until the next retrain",
                self.subentry.title,
                exc_info=True,
            )
        finally:
            self._occupancy_bootstrapping = False

    def _datetime_state(self, key: str) -> datetime | None:
        """The local datetime an input_datetime / datetime / timestamp sensor
        holds, or None when unset, unknown or unparseable."""
        entity_id = self.entry.options.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        return parse_occupancy_datetime(state.state, state.attributes)

    def _occupancy_adjust(
        self, timestamps: list[datetime], preds: list[float]
    ) -> tuple[list[float], np.ndarray]:
        """`preds` with away times replaced by the away profile, and the away
        mask. Unchanged (and an all-home mask) without occupancy, before its
        profile exists, or for a load that doesn't keep it."""
        home = np.zeros(len(timestamps), dtype=bool)
        if self._occupancy_entity is not None and self._occupancy is None:
            if not self._occupancy_bootstrapping:
                self._occupancy_bootstrapping = True
                self.hass.async_create_task(self._async_occupancy_bootstrap())
            return preds, home
        occ = self._occupancy
        if occ is None or not occ["kept"] or occ["profile"] is None or not timestamps:
            return preds, home
        state = self.hass.states.get(occ["entity_id"])
        away_now = (
            state is not None
            and occupancy_value(
                state.state, on_means_away=self._occupancy_on_means_away
            )
            == 0.0
        )
        away = occupancy_model.forward_away(
            timestamps,
            away_now=away_now,
            departure=self._datetime_state(CONF_OCCUPANCY_DEPARTURE),
            return_at=self._datetime_state(CONF_OCCUPANCY_RETURN),
        )
        if not away.any():
            return preds, away
        out = occupancy_model.apply(timestamps, preds, away, occ["profile"])
        return [float(v) for v in out], away

    def _occupancy_summary(
        self, timestamps: list[datetime], away: np.ndarray
    ) -> dict[str, Any] | None:
        """What the forecast did with occupancy, for the load's attributes."""
        if self._occupancy_entity is None:
            return None
        occ = self._occupancy
        if occ is None:
            return {"status": "building"}
        profile = occ["profile"]
        idx = np.flatnonzero(away)
        return {
            "status": "used" if occ["kept"] else "not_kept",
            "profile": None if profile is None else profile.kind,
            "away_days_in_history": None if profile is None else profile.away_days,
            "test": occ["test"],
            "away_from": timestamps[idx[0]].isoformat() if idx.size else None,
            "away_until": timestamps[idx[-1]].isoformat() if idx.size else None,
        }

    # -- data access ----------------------------------------------------------

    async def _async_fetch_load_history(
        self, start: datetime, end: datetime
    ) -> list[tuple[datetime, float]]:
        """This load's own training history, less the charging inside its meter."""
        events = await self._async_fetch_training_history(
            self._load_sensor,
            start,
            end,
            convert_power=self._convert_power_for_target,
        )
        return await self._async_without_charging(
            events,
            lambda sensor: self._async_fetch_training_history(
                sensor, start, end, convert_power=True
            ),
            # None: hourly statistics only (the training source "lts").
            self._change_only_from(start, end) or end + timedelta(days=1),
        )

    async def _async_fetch_training_history(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        *,
        convert_power: bool = False,
        binary: bool = False,
        thin: bool = False,
    ) -> list[tuple[datetime, float]]:
        """Fetch training-window history for one entity, honouring the configured
        training_source (recorder / lts / hybrid).

        binary=True forces recorder-only regardless of setting -- the LTS path returns
        hourly means (0.0-1.0), which is meaningless for a switch state ("was the
        curtailment sensor on 27% of this hour?" is not what the training grid asks
        for). recorder still purges the same way for a binary sensor as for a numeric
        one, so this is a real limitation, not a design choice -- documented rather
        than silently degraded.

        The recorder-only path is unchanged and is the safe default: existing
        installs that upgrade into this build see identical behaviour until they
        opt into lts or hybrid via the options form.
        """
        source = self._training_source
        # `thin` (household, 3 Dec 2026): a series training only resamples onto its
        # grid keeps only what that resample reads (ml/model.py thin_to_grid()).
        grid = (
            _build_grid(
                dt_util.as_local(start), dt_util.as_local(end), RESAMPLE_MINUTES
            )
            if thin
            else None
        )
        if binary:
            return await self._async_fetch_recorder_history(
                entity_id,
                start,
                end,
                convert_power=convert_power,
                binary=True,
                thin_to=grid,
            )
        if source == TRAINING_SOURCE_RECORDER:
            return await self._async_fetch_change_only_history(
                entity_id, start, end, convert_power=convert_power, thin_to=grid
            )
        if source == TRAINING_SOURCE_LTS:
            return await self._async_fetch_lts_history(
                entity_id, start, end, convert_power=convert_power
            )
        if source == TRAINING_SOURCE_HYBRID:
            # Recent slice from recorder (full resolution), older slice from LTS
            # (hourly aggregates), joined at recent_start with the recorder points
            # winning any overlap in the interior of the recent window.
            recent_days = self._hybrid_recent_days
            recent_start = end - timedelta(days=recent_days)
            # Guard against a config with recent_days >= train_days -- degrades
            # gracefully to pure recorder rather than fetching an empty LTS range.
            if recent_start <= start:
                return await self._async_fetch_change_only_history(
                    entity_id, start, end, convert_power=convert_power
                )
            recent = await self._async_fetch_change_only_history(
                entity_id, recent_start, end, convert_power=convert_power
            )
            older = await self._async_fetch_lts_history(
                entity_id, start, recent_start, convert_power=convert_power
            )
            # Older-then-recent, both already tz-aware local. resample_last_value()
            # in ml/model.py assumes monotonic timestamps -- both lists individually
            # are, and older's last timestamp is strictly < recent's first (the
            # recent_start boundary is exclusive on the LTS side by construction:
            # statistics_during_period's `end_time` is exclusive).
            return older + recent
        _LOGGER.warning(
            "Unknown training_source %r for %s -- falling back to recorder",
            source,
            entity_id,
        )
        return await self._async_fetch_change_only_history(
            entity_id, start, end, convert_power=convert_power
        )

    def _change_only_from(self, start: datetime, end: datetime) -> datetime | None:
        """Where this retrain's history becomes change-only recorder data
        (nimbus issue #1556) -- see ml/model.py train_model()'s own
        `change_only_from`. The window start for the recorder source, the
        start of the recent recorder segment for hybrid, None for LTS,
        whose hourly buckets keep #350's one-observation-per-bucket rule.
        Mirrors _async_fetch_training_history()'s own source routing.
        """
        source = self._training_source
        if source == TRAINING_SOURCE_LTS:
            return None
        if source == TRAINING_SOURCE_HYBRID:
            recent_start = end - timedelta(days=self._hybrid_recent_days)
            return max(start, recent_start)
        return start

    async def _async_fetch_change_only_history(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        *,
        convert_power: bool = False,
        thin_to: list[datetime] | None = None,
    ) -> list[tuple[datetime, float]]:
        """Recorder history for TRAINING, with every outage marked
        explicitly (nimbus issue #1556): an `unavailable`/`unknown` state
        becomes a NaN gap marker instead of being dropped, and so does the
        end of every Home Assistant run that this window spans
        (self._retrain_downtime). With outages explicit, ml/model.py can
        treat a value held between recorder rows as a real observation --
        which is what a change-only source means -- instead of guessing an
        outage from the length of a gap.

        The forecast path (recent lag values) still uses
        _async_fetch_recorder_history() without markers: predict() wants
        real readings only, and has no training grid to mark gaps on.
        """
        events = await self._async_fetch_recorder_history(
            entity_id,
            start,
            end,
            convert_power=convert_power,
            gap_markers=True,
            thin_to=thin_to,
        )
        markers = [
            (dt_util.as_local(gap_start), math.nan)
            for gap_start, _gap_end in getattr(self, "_retrain_downtime", [])
            if start <= gap_start < end
        ]
        if not markers:
            return events
        return sorted(events + markers, key=lambda e: e[0])

    async def _async_fetch_recorder_downtime(
        self, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime]]:
        """Home Assistant's own downtime inside [start, end): the gaps
        between consecutive recorder runs (nimbus issue #1556). The recorder
        ends every run with a timestamp, including after a crash (it closes
        an incomplete run at the next start), so a gap between one run's end
        and the next run's start is a period nothing was recorded, which
        training must not treat as a held value.

        One read-only query per retrain, shared by every series. Any failure
        degrades to "no downtime known", logged at debug, never a crash:
        `unavailable`/`unknown` states are still marked either way.
        """

        def _fetch() -> list[tuple[datetime, datetime]]:
            # Deferred imports, same reasoning as the rest of this module's
            # recorder access: keeps unit tests free of recorder internals.
            from homeassistant.components.recorder.db_schema import RecorderRuns
            from homeassistant.components.recorder.util import session_scope

            with session_scope(hass=self.hass, read_only=True) as session:
                runs = (
                    session.query(RecorderRuns.start, RecorderRuns.end)
                    .filter(RecorderRuns.start < end)
                    .order_by(RecorderRuns.start.asc())
                    .all()
                )
            gaps: list[tuple[datetime, datetime]] = []
            for (_s1, e1), (s2, _e2) in pairwise(runs):
                if e1 is None or s2 is None:
                    continue
                e1 = dt_util.as_utc(e1)
                s2 = dt_util.as_utc(s2)
                if s2 > e1 and s2 > start and e1 < end:
                    gaps.append((e1, s2))
            return gaps

        try:
            return await get_instance(self.hass).async_add_executor_job(_fetch)
        except Exception:
            _LOGGER.debug(
                "Nimbus: could not read recorder runs; training without "
                "downtime markers",
                exc_info=True,
            )
            return []

    def _note_retrain_without_model(self) -> None:
        """A retrain returned no model (nimbus issue #1556): record since
        when, and warn once per episode if the model still being served is
        older than STALE_MODEL_WARN_DAYS. Before this, a load whose retrain
        kept failing was served its last model indefinitely and silently --
        on the reference household, a 4 Sep winter heater model, still
        forecasting 3.3 kW a month later.
        """
        if getattr(self, "_retrain_failing_since", None) is None:
            self._retrain_failing_since = datetime.now(UTC)
        trained = getattr(self, "_trained", None)
        if trained is None or getattr(self, "_stale_model_warned", False):
            return
        age_days = _model_age_days(trained.trained_at)
        if age_days is None or age_days < STALE_MODEL_WARN_DAYS:
            return
        self._stale_model_warned = True
        _LOGGER.warning(
            "%s: retraining has produced no model since %s; still serving the "
            "model trained %.0f days ago, which may no longer reflect this "
            "load. See the log for why training was skipped.",
            self.subentry.title,
            dt_util.as_local(self._retrain_failing_since).isoformat(timespec="minutes"),
            age_days,
        )

    async def _async_fetch_recorder_history(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        *,
        convert_power: bool = False,
        binary: bool = False,
        gap_markers: bool = False,
        thin_to: list[datetime] | None = None,
    ) -> list[tuple[datetime, float]]:
        """Fetch recorder history for one entity, in-process -- no REST call,
        no token, identical on HAOS/Supervised/Docker. Goes through the
        recorder's own executor (not hass.async_add_executor_job) per Home
        Assistant convention for recorder DB access.

        `convert_power=True` (used for the load sensor, never temperature)
        reads each history point's own recorded `unit_of_measurement` and
        converts it to kW via power_units.py (nimbus #1570), rather
        than assuming the source is already in kW. Confirmed live
        2026-08-14: a real source sensor can report W while a visually
        similar sibling reports kW -- silently assuming kW on a W-unit
        sensor would train (and later publish) numbers 1000x too small.
        Falls back to treating an unrecognized/missing unit as already-kW
        (logged once) rather than dropping the point entirely.

        `binary=True` (used for the curtailment switch, which reports
        "on"/"off", not a number -- a plain `float(s.state)` would raise
        and silently drop every single point) maps "on" -> 1.0, anything
        else -> 0.0.
        """
        warned_missing_unit = False

        def _chunks() -> Iterator[list[Any]]:
            """The window's states, read HISTORY_CHUNK at a time (household, 3 Dec 2026:
            one read of 30 days held about 2.3 million full states of the grid, battery
            and solar sensors in Home Assistant's memory at once, a 1-2 GB spike per
            retrain). Each state is kept in the one chunk its time falls in, so every
            state is yielded once, in order, exactly as one read of the whole window."""
            t0, t1 = start.timestamp(), end.timestamp()
            edges = [t0]
            while edges[-1] + HISTORY_CHUNK.total_seconds() < t1:
                edges.append(edges[-1] + HISTORY_CHUNK.total_seconds())
            edges.append(t1)
            last = len(edges) - 2
            for i in range(last + 1):
                lo, hi = edges[i], edges[i + 1]
                rows = get_significant_states(
                    self.hass,
                    start if i == 0 else datetime.fromtimestamp(lo - 1, tz=UTC),
                    end if i == last else datetime.fromtimestamp(hi + 1, tz=UTC),
                    [entity_id],
                    include_start_time_state=i == 0,
                    minimal_response=False,
                    significant_changes_only=False,
                ).get(entity_id, [])
                kept = []
                for row in rows:
                    t = getattr(row, "last_updated", None) or row.last_changed
                    ts = t.timestamp()
                    if (i == 0 or ts >= lo) and (i == last or ts < hi):
                        kept.append(row)
                yield kept

        def _fetch() -> list[tuple[datetime, float]]:
            nonlocal warned_missing_unit
            out: list[tuple[datetime, float]] = []
            for chunk in _chunks():
                _parse(chunk, out)
                if thin_to is not None:
                    out[:] = thin_to_grid(out, thin_to)
            return out

        def _parse(states: list[Any], out: list[tuple[datetime, float]]) -> None:
            nonlocal warned_missing_unit
            for s in states:
                if binary:
                    out.append(
                        (
                            dt_util.as_local(s.last_changed),
                            # the solar forecaster's reading: "on", or a numeric limit
                            # under 100 %; off / unavailable / unknown are 0
                            1.0 if curtailing(s.state) else 0.0,
                        )
                    )
                    continue
                try:
                    value = float(s.state)
                except (TypeError, ValueError):
                    # nimbus issue #1556: for training, an unavailable /
                    # unknown state is an explicit gap marker, not a
                    # silent hole -- see _async_fetch_change_only_history().
                    if gap_markers:
                        out.append((dt_util.as_local(s.last_changed), math.nan))
                    continue
                # #353 (Mark): drop NaN; it passes the sanity ceiling and poisons the
                # whole retrain to all-zero forecasts. (#1556: a gap marker when asked
                # for.)
                if not math.isfinite(value):
                    if gap_markers:
                        out.append((dt_util.as_local(s.last_changed), math.nan))
                    continue
                if convert_power:
                    unit = s.attributes.get("unit_of_measurement")
                    if unit and unit != UnitOfPower.KILO_WATT:
                        # nimbus #1570: the one converter the Solver and
                        # the cards share; an unknown unit degrades to
                        # "treat as kW", never a crash.
                        if is_power_unit(unit):
                            value = power_to_kw(value, unit)
                        else:
                            if not warned_missing_unit:
                                _LOGGER.warning(
                                    _unconvertible_unit_message(unit),
                                    entity_id,
                                    unit,
                                )
                                warned_missing_unit = True
                    # Drop impossible values (2026-08-17: a 21474836.5 Modbus overflow
                    # trained k-NN into forecasting ~21 million kW). See
                    # MAX_SANE_POWER_KW.
                    if abs(value) > MAX_SANE_POWER_KW:
                        _implausible_log(entity_id, s.last_changed)(
                            "%s reported a physically implausible power reading (%.1f kW, "
                            "exceeds the %.0f kW sanity ceiling) at %s -- dropping this one "
                            "point rather than training on it",
                            entity_id,
                            value,
                            MAX_SANE_POWER_KW,
                            s.last_changed,
                        )
                        continue
                out.append((dt_util.as_local(s.last_changed), value))

        recording.note_read(self.hass, entity_id)
        events = await get_instance(self.hass).async_add_executor_job(_fetch)
        if binary:
            return events
        # nimbus-issues #63: time this sensor was not recorded is a gap, like
        # `unavailable`, not its last reading held.
        off = [
            (dt_util.as_local(a), b and dt_util.as_local(b))
            for a, b in recording.spans(self.hass, entity_id)
        ]
        return recording.leave_out(events, off, start, end, mark=gap_markers)

    async def _async_fetch_lts_history(
        self,
        entity_id: str,
        start: datetime,
        end: datetime,
        *,
        convert_power: bool = False,
    ) -> list[tuple[datetime, float]]:
        """Fetch hourly long-term-statistics for one entity, in-process, via the
        recorder's own executor -- same convention as _async_fetch_recorder_history.

        LTS is populated by the recorder daemon for any sensor with
        state_class=measurement (or total/total_increasing) and a unit -- which
        includes every power sensor Nimbus already trains on -- and survives
        recorder's own purge, so 30/90/365-day retrains are possible on an install
        whose raw states table only retains a few days. Confirmed live 2026-08-28
        on Mark Purcell's install: 30 days / 720 hourly rows for
        sensor.sigen_plant_consumed_power against a recorder that had only retained
        the last 5.9 days of raw states.

        Returns one (timestamp, mean_kW) tuple per hour bucket, timestamped at the
        bucket START in local time -- matching the tz-aware-local convention of the
        recorder path so ml/model.py's resample_last_value() and the seasonal-lookup
        bucketing can treat both origins identically.

        convert_power converts the returned mean to kW via power_units.py, reading
        the entity's own configured unit_of_measurement (LTS doesn't store per-row
        units -- statistics.statistics_meta records one unit per statistic_id,
        recorded once when the statistic was first created). Falls back to
        already-kW if the unit is missing or unconvertible, same as the recorder
        path already does.

        Returns [] on a genuine LTS-empty result (a fresh install where recorder has
        never rolled up a statistic for this entity yet, or an entity that isn't
        eligible for LTS at all) -- lets the caller treat it the same as the
        recorder path's own "no history yet" case.
        """
        # Read the recorded unit ONCE, from the current state's own attributes --
        # LTS stores metadata separately but that's a private API; the current
        # state's unit is the same unit the LTS rows were recorded against for any
        # sensor whose unit hasn't changed mid-history, which is the overwhelming
        # common case. If the unit HAS changed (e.g. a sensor swapped from W to kW
        # partway through), the same limitation applies to the recorder path today
        # -- documented as a known edge case rather than silently mis-scaled here.
        unit: str | None = None
        if convert_power:
            state = self.hass.states.get(entity_id)
            if state is not None:
                unit = state.attributes.get("unit_of_measurement")

        warned_missing_unit = False

        def _fetch() -> list[tuple[datetime, float]]:
            nonlocal warned_missing_unit, unit
            # A sensor with no state yet (an MQTT-fed copy in the first seconds
            # after a restart) has no unit to read; the statistics' own stored
            # unit is the one its rows were recorded in. Without it, watts were
            # taken as kW and good rows dropped as implausible (859 on the test
            # box, 1 Nov 2026).
            if convert_power and not unit:
                unit = _stored_statistics_unit(self.hass, entity_id)
            # period="hour" is the LTS bucket kept indefinitely by recorder.
            # types={"mean"} is what a load/power sensor's training grid actually
            # consumes -- min/max/change/sum are useful for a diagnostic view but
            # unused by ml/model.py's own resample.
            recording.note_read(self.hass, entity_id)
            raw = statistics_during_period(
                self.hass,
                start,
                end,
                {entity_id},
                "hour",
                None,  # units -- None = raw, we convert ourselves for parity with the recorder path
                {"mean"},
            )
            rows = raw.get(entity_id, [])
            out: list[tuple[datetime, float]] = []
            for r in rows:
                mean = r.get("mean")
                if mean is None:
                    continue
                value = float(mean)
                # nimbus issue #353 -- same NaN-poisoning risk as the
                # recorder path (see its own comment): an hourly mean built
                # from a NaN-containing bucket is itself NaN, and the
                # abs(value) > MAX_SANE_POWER_KW check below can't catch
                # it either. Dropped, same as the recorder path.
                if not math.isfinite(value):
                    continue
                if convert_power and unit and unit != UnitOfPower.KILO_WATT:
                    if is_power_unit(unit):  # nimbus #1570: shared converter
                        value = power_to_kw(value, unit)
                    else:
                        if not warned_missing_unit:
                            _LOGGER.warning(
                                _unconvertible_unit_message(unit, lts=True),
                                entity_id,
                                unit,
                            )
                            warned_missing_unit = True
                if abs(value) > MAX_SANE_POWER_KW:
                    # Same sanity guard as the recorder path -- a poisoned raw
                    # state can propagate into an LTS row's mean the same way it
                    # can into a raw state read (an hourly mean of 21 million kW
                    # is just as physically implausible as an individual sample
                    # at 21 million kW). Drop the point rather than train on it.
                    _implausible_log(entity_id, r.get("start"))(
                        "%s LTS reports a physically implausible mean (%.1f kW, "
                        "exceeds the %.0f kW sanity ceiling) at %s -- dropping this one "
                        "row rather than training on it",
                        entity_id,
                        value,
                        MAX_SANE_POWER_KW,
                        r.get("start"),
                    )
                    continue
                # #372 (Mark): statistics_during_period() returns "start" as epoch
                # seconds since HA 2023.4; str/datetime branches stay for older cores
                # and fixtures.
                ts_raw = r.get("start")
                if isinstance(ts_raw, str):
                    ts_utc = datetime.fromisoformat(ts_raw)
                elif isinstance(ts_raw, int | float):
                    ts_utc = dt_util.utc_from_timestamp(ts_raw)
                else:
                    ts_utc = ts_raw
                if ts_utc is None:
                    continue
                out.append((dt_util.as_local(ts_utc), value))
            return out

        return await get_instance(self.hass).async_add_executor_job(_fetch)

    def _current_humidity(self) -> float:
        """No humidity-forecast integration exists (unlike temperature) to
        source a horizon-length forecast from, so the current reading is
        held constant across the whole forecast horizon -- a reasonable
        approximation for humidity, which typically moves far more slowly
        over a 48h horizon than the diurnal temperature swing does.
        """
        if self._humidity_sensor is None:
            return DEFAULT_FALLBACK_HUMIDITY_PCT
        state = self.hass.states.get(self._humidity_sensor)
        if state is None:
            return DEFAULT_FALLBACK_HUMIDITY_PCT
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return DEFAULT_FALLBACK_HUMIDITY_PCT

    async def _async_contract_state(self) -> tuple[str, dict[str, Any] | None]:
        """(mode, document) of this entry's device setup, read at most once
        a minute; `legacy` and no document when it cannot be read."""
        now = dt_util.utcnow()
        read_at = getattr(self, "_contract_read_at", None)
        if read_at is not None and (now - read_at).total_seconds() < 60:
            return self._contract_state
        self._contract_read_at = now
        try:
            from . import device_storage

            state = await device_storage.ContractStore(
                device_storage.ha_backend(self.hass, self.entry.entry_id)
            ).async_read()
            self._contract_state = (
                str(state.get("mode") or "legacy"),
                state.get("document"),
            )
        except Exception:  # never block a forecast on the device setup
            _LOGGER.debug("Device setup unreadable; legacy inputs", exc_info=True)
            self._contract_state = ("legacy", None)
        return self._contract_state

    def _contract_observation(
        self,
        document: dict[str, Any],
        now_utc: datetime,
        legacy_reads: dict[str, tuple[str | None, float]],
    ) -> tuple[float, float, float]:
        """Battery, grid and solar feature values in `active`."""
        legacy = {
            name: {"entity_id": entity, "value": value}
            for name, (entity, value) in legacy_reads.items()
        }

        from . import device_contract_ha

        read_state = device_contract_ha._state_reader(self.hass)

        trained = self._trained
        means: dict[str, float] = {}
        if trained is not None:
            for feature in device_observation.FEATURE_OF.values():
                idx = FEATURE_NAMES.index(feature)
                if len(trained.x_mean) > idx:
                    means[feature] = float(trained.x_mean[idx])
        rows = device_observation.forecaster_inputs(
            "active",
            document,
            legacy,
            read_state,
            now_utc,
            self.__dict__.setdefault(
                "_observation_hold", device_observation.ObservationHold()
            ),
            getattr(trained, "power_feature_sign", device_observation.TRAINED_NATIVE),
            means,
        )
        self._observation_inputs = rows
        return (
            rows["battery_power"]["value"],
            rows["grid_power"]["value"],
            rows["solar_power"]["value"],
        )

    def _current_measured_power(self, entity_id: str | None) -> float:
        """Real measured battery/grid/solar power (kW), held flat across
        the whole forecast horizon. Unlike temperature (has a real
        forecast source) or curtailment (sometimes does), none of these
        three have any forward-looking source at all without borrowing an
        optimizer's own plan -- which this integration never does (see
        this repo's own CLAUDE.md PRIME DIRECTIVE). Holding the current
        real reading flat is an honest, explicitly-scoped approximation,
        not a claim of future accuracy -- genuinely wrong the moment the
        real value changes materially within the horizon, same trade-off
        this integration already accepts for humidity.

        Converts unit via power_units.py, same as history fetches
        (convert_power=True) -- confirmed live 2026-08-15 that a real
        solar sensor on this system reports W while battery/grid sensors
        report kW, so this can't assume kW unconditionally.
        """
        if entity_id is None:
            return 0.0
        state = self.hass.states.get(entity_id)
        if state is None:
            return 0.0
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return 0.0
        # nimbus issue #353 -- same NaN-poisoning risk as the history
        # fetch paths (see _async_fetch_recorder_history's own comment):
        # a template/REST/Modbus sensor without a numeric device_class/
        # state_class can publish "nan", which float() accepts without
        # raising. Feeding NaN into a live forecast's stale-flat-carry
        # feature would poison every recursive step, not just training.
        if not math.isfinite(value):
            return 0.0
        unit = state.attributes.get("unit_of_measurement")
        if unit and unit != UnitOfPower.KILO_WATT:
            if is_power_unit(unit):  # nimbus #1570: shared converter
                value = power_to_kw(value, unit)
            else:
                _LOGGER.warning(
                    _unconvertible_unit_message(unit),
                    entity_id,
                    unit,
                )
        return value

    async def _async_fetch_temperature_forecast(self) -> list[tuple[datetime, float]]:
        """Two real, independently-shaped sources feed this, per #123
        (Mark Purcell, real repro, 2026-08-24): a plain `sensor.*`
        template that already publishes its own `forecast` attribute
        (the original, still-supported path -- e.g. a household's own
        pre-built trigger-template sensor), or a `weather.*` entity
        directly -- confirmed live (HA core source,
        homeassistant/components/weather/__init__.py) that modern HA
        (2024.x+) no longer exposes a `forecast` state attribute on
        weather entities at all; the only way to reach one is the
        `weather.get_forecasts` service call
        (`supports_response=SupportsResponse.ONLY`). Both paths
        converge on the exact same downstream parsing loop below --
        confirmed via HA core's own `ATTR_FORECAST_TIME`/
        `ATTR_FORECAST_TEMP` constants ('datetime'/'temperature') that
        the service's own response entries use identical field names to
        what the sensor-attribute path already expected, so nothing
        past the "get me a raw list of {datetime, temperature} dicts"
        step needed to change."""
        if self._temp_forecast_sensor is None:
            return []
        entity_id = self._temp_forecast_sensor
        domain = entity_id.split(".", 1)[0]
        if domain == "weather":
            forecast = await self._async_fetch_weather_forecast_via_service(entity_id)
        else:
            state = self.hass.states.get(entity_id)
            forecast = state.attributes.get("forecast", []) if state else []
        out: list[tuple[datetime, float]] = []
        for entry in forecast:
            try:
                ts = dt_util.parse_datetime(entry["datetime"])
                temp = float(entry["temperature"])
            except (KeyError, TypeError, ValueError):
                continue
            if ts is not None:
                out.append((_normalize_forecast_timestamp(ts), temp))
        out.sort(key=lambda x: x[0])

        # #269 mitigation A -- cache the last real, non-empty forecast for
        # THIS specific entity_id, and fall back to a trimmed (future-only)
        # slice of it whenever a fetch comes back empty. A genuinely
        # non-empty result always refreshes the cache; an empty one only
        # ever reads from it -- never both in the same call, so a cached
        # value can't get overwritten with the empty result that's about
        # to be replaced by it.
        cache = self._temp_forecast_cache_store()
        if out:
            cache[entity_id] = out
            # Forgejo nimbus-issues #33: and on disk, so a restart during a
            # provider outage still has the forecast's remaining hours.
            temp_forecast_store.schedule_save(self.hass, cache)
        elif entity_id not in cache:
            await temp_forecast_store.async_load_into(self.hass, cache)
        cached: list[tuple[datetime, float]] = []
        if not out:
            now = dt_util.utcnow()
            cached = [pair for pair in cache.get(entity_id, []) if pair[0] >= now]
        effective = out or cached

        # #269 B: warn on success->failure, INFO on recovery. Unlike the sketch, a first
        # fetch that fails still warns, so a never-working sensor is visible.
        now_ok = bool(effective)
        # Forgejo nimbus-issues #33: the outage state is per weather entity,
        # shared by every load reading it, so one outage logs one warning and
        # one recovery line rather than one per load.
        state = self._temp_forecast_state(entity_id)
        was_ok = state["ok"]
        if was_ok is None and not now_ok and id(self) not in state["asked_again"]:
            # #2442 (Mark Purcell): the first fetch of a new coordinator (a
            # restart or any entry reload) can meet a weather integration that
            # has not answered yet. Ask once more before calling it dead weight.
            state["asked_again"].add(id(self))
            self._temp_forecast_empty_once = True
            _LOGGER.debug(
                "temperature_forecast_sensor '%s' gave no forecast on its first "
                "fetch; asking again next cycle before warning",
                entity_id,
            )
            return effective
        if was_ok is None:
            if not now_ok:
                _LOGGER.warning(
                    "temperature_forecast_sensor '%s' is configured but yielded 0 "
                    "forecast entries -- the temperature feature will train as "
                    "dead weight this cycle. If this is a weather.* entity, "
                    "confirm it actually supports hourly forecasts (some "
                    "integrations only support daily); if it's a sensor.* "
                    "template, confirm its 'forecast' attribute is a real, "
                    "non-empty list shaped like [{'datetime': ..., "
                    "'temperature': ...}, ...].",
                    entity_id,
                )
        elif was_ok and not now_ok:
            _LOGGER.warning(
                "temperature_forecast_sensor '%s' stopped yielding forecast "
                "entries (previously successful) -- the temperature feature "
                "will train as dead weight until this recovers.",
                entity_id,
            )
        elif not was_ok and now_ok:
            _LOGGER.info(
                "temperature_forecast_sensor '%s' recovered and is yielding "
                "%d forecast entries again.",
                entity_id,
                len(effective),
            )
        state["ok"] = now_ok
        self._last_temp_forecast_ok = now_ok
        return effective

    def _temp_forecast_state(self, entity_id: str) -> dict[str, Any]:
        """Forgejo nimbus-issues #33: one outage record per weather entity,
        shared by every load reading it (`hass.data`, beside the forecast
        cache). `ok` is the last result (None: never fetched); `asked_again`
        holds the loads whose first fetch came back empty and were given one
        more cycle (#2442). A hass without a data dict keeps it on this
        coordinator, seeded from the coordinator's own flags."""
        data = getattr(self.hass, "data", None)
        if isinstance(data, dict):
            states = data.setdefault(DOMAIN, {}).setdefault("temp_forecast_state", {})
        else:
            states = self.__dict__.setdefault("_temp_forecast_state_local", {})
        state = states.get(entity_id)
        if state is None:
            state = {
                "ok": getattr(self, "_last_temp_forecast_ok", None),
                "asked_again": (
                    {id(self)}
                    if getattr(self, "_temp_forecast_empty_once", False)
                    else set()
                ),
            }
            states[entity_id] = state
        return state

    def _temp_forecast_cache_store(self) -> dict[str, list[tuple[datetime, float]]]:
        """#2442 (Mark Purcell): the last good forecast per entity_id, in
        hass.data so it outlives an entry reload (each reload builds new
        coordinators, and the first fetch after one met an empty cache) and is
        shared by every load reading the same entity. A hass without a data
        dict keeps it on this coordinator."""
        data = getattr(self.hass, "data", None)
        if isinstance(data, dict):
            return data.setdefault(DOMAIN, {}).setdefault("temp_forecast_cache", {})
        return self.__dict__.setdefault("_temp_forecast_cache_local", {})

    async def _async_fetch_weather_forecast_via_service(
        self, entity_id: str
    ) -> list[dict[str, Any]]:
        """Calls weather.get_forecasts (type='hourly') for one entity and
        unwraps its response. Confirmed live (HA core source,
        homeassistant/helpers/service.py's entity_service_call, line
        ~1032) that a single-entity target's result is keyed by its own
        entity_id in the aggregated response --
        {entity_id: {"forecast": [...]}} -- not returned flat, matching
        exactly what a real YAML `response_variable:` capture of this
        same service call looks like.

        Wrapped defensively (real, not theoretical, failure modes this
        service call can hit that a plain attribute read never could):
        the entity might not support hourly forecasts at all (some
        integrations only implement daily -- HomeAssistantError),
        might not exist / might not be a real weather entity
        (ServiceNotFound / vol.Invalid on the target), or the service
        call infrastructure itself might be transiently unavailable.
        None of these should ever crash a coordinator tick -- same
        honest-fallback-over-crash discipline as every other real
        external-data fetch in this file -- they degrade to "no
        temperature forecast this cycle" (caught by the empty-result
        warning in the caller) rather than taking the whole retrain/
        predict cycle down with them.

        **nimbus issue #1195 (Mark Purcell): the entity is checked before
        the service is called, not after it raises.** On every restart this
        fired three times within a second on his install, each time as a
        full traceback, because `weather.home` genuinely had no state yet
        when the first post-restart cycle reached here -- so HA core's own
        entity resolution raised `HomeAssistantError("Service call
        requested response data but did not match any entities")`. The call
        was already handled and already degraded correctly; what it left
        behind was three tracebacks per restart for a condition that is
        expected, transient and self-correcting.

        A pre-flight state read costs nothing and removes the traceback at
        source rather than formatting it more quietly. It is also this
        file's own established shape for the same question --
        `_async_fetch_curtailment_forecast()` directly below does
        `states.get(...)` then `if state is None: return []`, and
        `sensor.py`'s own source-state guard uses this exact
        `("unavailable", "unknown")` tuple -- so the idiom is reused rather
        than invented here.

        **Deliberately does NOT silence the caller's own warning.** The
        caller still reports `temperature_forecast_sensor '%s' is configured
        but yielded 0 forecast entries` on a first-tick failure, and that is
        load-bearing: it is the only signal a household gets when the
        configured entity_id is simply wrong, and #269's own comment records
        why a literal reading that skipped the first tick was a regression.
        This change removes a duplicate traceback, not the diagnostic --
        same discipline as #945, where a WARNING burying its own signal was
        quieted while the evidence it was the only source of was preserved.

        **The guard is strictly a narrowing, never a new failure path.** A
        state existing is necessary but not sufficient for HA's service
        resolution to find the entity (registry and platform readiness are
        separate), so anything that still fails after this check falls
        through to the same `except` as before and is reported exactly as it
        was."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            _LOGGER.debug(
                "weather.get_forecasts skipped for '%s': the entity has %s, so "
                "there is nothing for HA's service-entity resolution to target "
                "yet (nimbus issue #1195 -- expected for the first cycle or two "
                "after a restart, and self-correcting). Treating as no forecast "
                "data this cycle.",
                entity_id,
                "no state at all" if state is None else f"state '{state.state}'",
            )
            return []
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"type": "hourly"},
                target={"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )
        except Exception:
            # An external service failure must not take down a tick: degrade to no
            # forecast this cycle. exc_info=True keeps ruff's blind-except rule quiet.
            _LOGGER.warning(
                "weather.get_forecasts failed for '%s' -- treating as no "
                "forecast data this cycle.",
                entity_id,
                exc_info=True,
            )
            return []
        if not response:
            return []
        entity_result = response.get(entity_id, {})
        forecast = entity_result.get("forecast", [])
        if not isinstance(forecast, list):
            return []
        return forecast

    async def _async_fetch_curtailment_forecast(self) -> list[tuple[datetime, float]]:
        """The curtailment input's forward `forecast` attribute, when it has
        one ({"time": ..., "value": bool} entries), so the curtailment feature
        is forward-looking, unlike humidity's held-flat approximation. An
        input without one gives an empty list.
        """
        if self._curtailment_sensor is None:
            return []
        state = self.hass.states.get(self._curtailment_sensor)
        if state is None:
            return []
        forecast = state.attributes.get("forecast", [])
        out: list[tuple[datetime, float]] = []
        for entry in forecast:
            try:
                ts = dt_util.parse_datetime(entry["time"])
                value = 1.0 if entry["value"] else 0.0
            except (KeyError, TypeError, ValueError):
                continue
            if ts is not None:
                out.append((_normalize_forecast_timestamp(ts), value))
        out.sort(key=lambda x: x[0])
        return out

    # -- model persistence ----------------------------------------------------

    def _load_model_from_disk(self) -> TrainedModel | None:
        if not self._model_path.exists():
            return None
        try:
            trained = pickle.loads(self._model_path.read_bytes())
            # Discard a model whose feature count no longer matches FEATURE_NAMES
            # (2026-08-15: it crashed predict() into a "not ready" retry loop); one
            # retrain self-heals. #366 (Mark): inside the try, so any broken pickle
            # shape degrades to discard-and-retrain.
            if trained.x_mean.shape[0] != len(FEATURE_NAMES):
                _LOGGER.warning(
                    "Persisted model for %s has %d feature(s) but the current "
                    "code expects %d (trained under an older version) -- "
                    "discarding and retraining fresh instead of crashing.",
                    self.subentry.subentry_id,
                    trained.x_mean.shape[0],
                    len(FEATURE_NAMES),
                )
                return None
            # #373 (Mark): an older schema is kept as a fallback (__setstate__ backfills
            # it) while a retrain is scheduled, so a failed retrain can't leave a
            # subentry with nothing (the #372 crash caused a 20 h outage). A newer
            # schema (a downgrade) is still discarded.
            if trained.schema_version > TRAINED_MODEL_SCHEMA_VERSION:
                _LOGGER.warning(
                    "Persisted model for %s has schema_version=%s, newer "
                    "than this code's own %s -- discarding and retraining "
                    "fresh rather than trusting a pickle from a newer, "
                    "not-yet-understood version.",
                    self.subentry.subentry_id,
                    trained.schema_version,
                    TRAINED_MODEL_SCHEMA_VERSION,
                )
                return None
            if trained.schema_version < TRAINED_MODEL_SCHEMA_VERSION:
                _LOGGER.warning(
                    "Persisted model for %s has schema_version=%s but the "
                    "current code expects %s -- serving it as a stale-but-"
                    "compatible fallback (every field this version lacks "
                    "is already backfilled to a safe default) while a "
                    "fresh retrain runs in the background, rather than "
                    "leaving this subentry with nothing until that retrain "
                    "succeeds.",
                    self.subentry.subentry_id,
                    trained.schema_version,
                    TRAINED_MODEL_SCHEMA_VERSION,
                )
        except Exception:
            _LOGGER.warning(
                "Could not load persisted model, will retrain.", exc_info=True
            )
            return None
        return trained

    def _save_model_to_disk(self, trained: TrainedModel) -> None:
        self._model_path.parent.mkdir(parents=True, exist_ok=True)
        self._model_path.write_bytes(pickle.dumps(trained))

    def _load_residuals_from_disk(self) -> list[float]:
        if not self._residual_path.exists():
            return []
        try:
            data = json.loads(self._residual_path.read_text(encoding="utf-8"))
            if isinstance(data, list) and all(
                isinstance(v, (int, float)) for v in data
            ):
                return [float(v) for v in data]
        except Exception:
            _LOGGER.warning(
                "Could not load persisted residual buffer, starting fresh.",
                exc_info=True,
            )
        return []

    def _load_skill_hours_from_disk(self) -> list[SkillHour]:
        try:
            if not self._skill_path.exists():
                return []
            data = json.loads(self._skill_path.read_text(encoding="utf-8"))
            return sorted((int(h), float(e), float(m), int(n)) for h, e, m, n in data)
        except Exception:
            _LOGGER.debug(
                "Could not load the skill record, starting fresh", exc_info=True
            )
            return []

    def _save_skill_hours_to_disk(self, hours: list[SkillHour]) -> None:
        self._skill_path.parent.mkdir(parents=True, exist_ok=True)
        self._skill_path.write_text(json.dumps(hours), encoding="utf-8")

    def _save_residuals_to_disk(self) -> None:
        self._residual_path.parent.mkdir(parents=True, exist_ok=True)
        self._residual_path.write_text(json.dumps(self._residuals), encoding="utf-8")

    def _queue_skill_check(
        self,
        timestamps: list[datetime],
        preds: list[float],
        recent: list[tuple[datetime, float]],
        now_utc: datetime,
    ) -> None:
        """Keep this forecast's value SKILL_LEAD ahead, with the reading now,
        to judge once real time reaches it. Nothing is kept without a reading
        now."""
        latest = max(recent, key=lambda p: p[0], default=None)
        if latest is None:
            return
        target = now_utc + SKILL_LEAD
        i = bisect_right(timestamps, target) - 1
        if i < 1:
            return
        self._skill_pending.append((timestamps[i], float(preds[i]), float(latest[1])))
        del self._skill_pending[:-SKILL_PENDING_MAX]

    async def _async_resolve_skill(
        self, recent: list[tuple[datetime, float]], now_utc: datetime
    ) -> None:
        """Each kept forecast whose time has come: its error, and how much the
        reading moved meanwhile. Saved and checked once an hour, as an hour
        closes. Never raises into the forecast cycle."""
        try:
            due = [x for x in self._skill_pending if x[0] <= now_utc]
            if not due:
                return
            self._skill_pending = [x for x in self._skill_pending if x[0] > now_utc]
            ordered = sorted(recent, key=lambda p: p[0])
            times = [p[0] for p in ordered]
            for target, forecast, then in due:
                j = bisect_right(times, target) - 1
                if j < 0:
                    continue
                actual = ordered[j][1]
                hour = int(target.timestamp() // 3600)
                if self._skill_hours and hour > self._skill_hours[-1][0]:
                    closed = list(self._skill_hours)
                    await self.hass.async_add_executor_job(
                        self._save_skill_hours_to_disk, closed
                    )
                    self._check_residual_drift()
                self._skill_hours = add_skill(
                    self._skill_hours, hour, abs(forecast - actual), abs(then - actual)
                )
        except Exception:
            _LOGGER.debug("%s: skill check skipped", self.subentry.title, exc_info=True)

    def _check_residual_drift(self) -> None:
        """Anomaly layer (2026-08-25): analyzes the SAME rolling residual
        buffer already maintained for confidence-band calibration --
        no new data collection, just a second, cheap pass over data this
        coordinator already computes every cycle. See anomaly.py's own
        module docstring for the full "why this, grounded in real bug
        history" reasoning. Strictly observational: logs a WARNING
        (which the health report already surfaces via health.py's log
        buffer, zero new plumbing needed) and never raises, never
        touches self._trained or the published forecast.
        """
        try:
            self._residual_drift_status = residual_drift_status(self._residuals)
            anomaly = detect_skill_loss(self._skill_hours)
        except Exception:
            _LOGGER.warning(
                "%s: residual drift check itself failed -- skipping this cycle",
                self.subentry.title,
                exc_info=True,
            )
            return
        if anomaly is None:
            self._residual_drift_flagged = False
            return
        if not self._residual_drift_flagged:
            _LOGGER.warning(
                "%s: forecast has got worse -- over the last day its error 15 "
                "minutes ahead was %.3f, %.1fx the worst day of the week before "
                "(%.3f), and %.1fx for how much the reading moved. This does not affect "
                "the published forecast; the model may be slipping or its "
                "sensor changed.",
                self.subentry.title,
                anomaly.day_error,
                anomaly.times_error,
                anomaly.worst_before,
                anomaly.times_for_the_change,
            )
            self._residual_drift_flagged = True

    @property
    def _pattern_eligible(self) -> bool:
        """Whether the pattern learner adjusts this forecast: a learned
        forecast of household usage. Not a fixed rule, a weather signal, or
        the battery, grid or solar reading the hub uses as a feature."""
        if self._mode == "deterministic" or self._expected_load_kw is not None:
            return False
        if self._signal_role != SIGNAL_ROLE_OTHER:
            return False
        options = self.entry.options
        for key in (CONF_BATTERY_SENSOR, CONF_GRID_SENSOR, CONF_SOLAR_SENSOR):
            if options.get(key) and options.get(key) == self._load_sensor:
                return False
        return True

    @property
    def _pattern_sub_meters(self) -> list[str]:
        """The sensors of the loads marked "part of" this one (nimbus #2293),
        such as a car charger inside a whole-house total. The learner takes
        them out of the total and forecasts them as their own part."""
        own = self.subentry.subentry_id
        # Already taken off the total's own history (_async_without_charging).
        gone = {sensor for sensor, _positive, _metering in self._charging_in_meter()}
        subs = getattr(self.entry, "subentries", None) or {}
        out = []
        for sub in subs.values():
            data = getattr(sub, "data", None) or {}
            sensor = data.get(CONF_LOAD_SENSOR)
            if data.get(CONF_PART_OF) == own and sensor and sensor not in gone:
                out.append(sensor)
        return sorted(out)

    def _pattern_sensors(self) -> list[str]:
        return [self._load_sensor, *self._pattern_sub_meters]

    def _pattern_start_fill(self) -> None:
        """Start the first fill of the learner's history in the background,
        staggered by subentry, so a restart is never held up by it and the
        subentries don't all read the recorder at once."""
        if self._pattern_state != "empty":
            return
        self._pattern_state = "filling"
        delay = 30 + 7 * (self._retrain_minute % 20)

        async def fill() -> None:
            try:
                await asyncio.sleep(delay)
                end = dt_util.utcnow()
                end = end.replace(
                    minute=end.minute - end.minute % 15, second=0, microsecond=0
                )
                start = end - timedelta(days=load_pattern.HISTORY_DAYS)
                grids: dict[str, dict[datetime, float]] = {}
                tails: dict[str, tuple[datetime, float] | None] = {}
                for sensor in self._pattern_sensors():
                    events = await self._async_fetch_change_only_history(
                        sensor,
                        start,
                        end,
                        convert_power=self._convert_power_for_target,
                    )
                    if sensor == self._load_sensor:
                        events = await self._async_without_charging(
                            events,
                            lambda car: self._async_fetch_change_only_history(
                                car, start, end, convert_power=True
                            ),
                        )
                    grids[sensor] = await self.hass.async_add_executor_job(
                        load_pattern.grid_means, events, start, end
                    )
                    tails[sensor] = _last_before(events, end)
                await self._async_pattern_temperature(end)
                self._pattern_older = await self._async_pattern_older(
                    start, min(grids.get(self._load_sensor) or [end])
                )
                self._pattern_grids = grids
                self._pattern_tails = tails
                self._pattern_grid_end = end
                self._pattern_state = "ready"
                self._pattern_cache = None
            except Exception:
                _LOGGER.debug(
                    "%s: pattern history fill failed",
                    self.subentry.title,
                    exc_info=True,
                )
                self._pattern_state = "empty"

        coro = fill()
        try:
            self.entry.async_create_background_task(
                self.hass, coro, f"nimbus pattern fill {self.subentry.subentry_id}"
            )
        except Exception:
            coro.close()
            _LOGGER.debug(
                "%s: pattern history fill not started",
                self.subentry.title,
                exc_info=True,
            )
            self._pattern_state = "empty"

    async def _async_pattern_extend(self, quarter: datetime) -> None:
        """Add the quarter hours completed since the last call to each
        sensor's 15-minute means. The fetch overlaps the last one by two
        minutes, so a change the recorder committed late is not lost. A
        sub-meter added since the fill starts a new fill."""
        end0 = self._pattern_grid_end
        if end0 is None or quarter <= end0:
            return
        if set(self._pattern_sensors()) != set(self._pattern_grids):
            self._pattern_state = "empty"
            self._pattern_start_fill()
            return
        updates: dict[str, tuple[dict[datetime, float], tuple | None]] = {}
        for sensor in self._pattern_sensors():
            new = await self._async_fetch_recorder_history(
                sensor,
                end0 - timedelta(minutes=2),
                quarter,
                convert_power=self._convert_power_for_target,
                gap_markers=True,
            )
            if sensor == self._load_sensor:
                new = await self._async_without_charging(
                    new,
                    lambda car: self._async_fetch_recorder_history(
                        car,
                        end0 - timedelta(minutes=2),
                        quarter,
                        convert_power=True,
                        gap_markers=True,
                    ),
                )
            events = sorted({e[0]: e for e in new if e[0] >= end0}.values())
            # What it read as the last quarter ended. The two minutes before are
            # read again, so a change the recorder saved late counts.
            tail = _last_before(new, end0) or self._pattern_tails.get(sensor)
            if tail is not None:
                events.insert(0, (end0, tail[1]))
            grid = await self.hass.async_add_executor_job(
                load_pattern.grid_means, events, end0, quarter
            )
            updates[sensor] = (grid, _last_before(events, quarter))
        if self._pattern_grid_end != end0:
            return  # a fill replaced the history meanwhile
        cutoff = quarter - timedelta(days=load_pattern.HISTORY_DAYS + 1)
        for sensor, (grid, tail) in updates.items():
            store = self._pattern_grids.setdefault(sensor, {})
            store.update(grid)
            for k in [k for k in store if k < cutoff]:
                del store[k]
            if tail is not None:
                self._pattern_tails[sensor] = tail
        self._pattern_grid_end = quarter

    async def _async_pattern_people(
        self,
        series: dict[datetime, float],
        quarter: datetime,
        steps: int,
        temps: dict[datetime, float] | None,
        metered: list[dict[datetime, float]],
    ) -> household_members.People | None:
        """What the household members add to this load, or None when there are
        none or nothing was learned."""
        if not household_members.members(self.entry):
            return None
        try:
            return await household_members.async_people(
                self.hass, self.entry, series, quarter, steps, temps, metered
            )
        except Exception:
            _LOGGER.debug(
                "%s: household members skipped", self.subentry.title, exc_info=True
            )
            return None

    def _planned_elsewhere_now(self) -> float:
        """What the loads Nimbus switches itself draw of this load now, kW: the
        plan has them already. For the whole-house meter all of them, for any
        other load the one it is."""
        sensors = {
            sub.data.get(CONF_CONTROLLABLE_LOAD_POWER_SENSOR)
            for sub in (getattr(self.entry, "subentries", None) or {}).values()
            if sub.subentry_type == SUBENTRY_TYPE_CONTROLLABLE_LOAD
        } - {None, "", *self._pattern_sub_meters}
        if not self._is_whole_house:
            sensors &= {self._load_sensor}
        return sum(max(kw, 0.0) for kw in self._drawn_now(sensors).values())

    def _pattern_sub_now(self) -> dict[str, float]:
        """What each load marked part of this one draws now, kW."""
        return self._drawn_now(self._pattern_sub_meters)

    def _drawn_now(self, sensors: Iterable[str]) -> dict[str, float]:
        """The present reading of each sensor that has one, kW."""
        out = {}
        for sensor in sensors:
            state = self.hass.states.get(sensor)
            if state is None:
                continue
            try:
                kw = float(state.state)
            except (TypeError, ValueError):
                continue
            unit = state.attributes.get("unit_of_measurement")
            if self._convert_power_for_target:
                kw = power_to_kw(kw, unit)
            if kw is not None and math.isfinite(kw):
                out[sensor] = kw
        return out

    async def _async_pattern_older(
        self, start: datetime, end: datetime
    ) -> dict[datetime, float]:
        """The load's hourly means from before its readings begin, on the
        learner's quarter-hour grid, without what is taken off its readings
        (charging, loads marked part of it). Never raises."""
        if self._temp_sensor is None or end - start < timedelta(hours=1):
            return {}

        def _hourly(sensor: str) -> Awaitable[list[tuple[datetime, float]]]:
            return self._async_fetch_lts_history(
                sensor, start, end, convert_power=self._convert_power_for_target
            )

        try:
            means = dict(
                await self._async_without_charging(
                    await _hourly(self._load_sensor), _hourly
                )
            )
            for sensor in self._pattern_sub_meters:
                for t, v in await _hourly(sensor):
                    if t in means:
                        means[t] = max(0.0, means[t] - v)
        except Exception:
            _LOGGER.debug("%s: no hourly history", self.subentry.title, exc_info=True)
            return {}
        return {
            dt_util.as_utc(t) + timedelta(minutes=15 * i): v
            for t, v in means.items()
            for i in range(4)
        }

    async def _async_pattern_temperature(self, quarter: datetime) -> None:
        """Bring the temperature sensor's history, shared by every load, up to
        `quarter`. Never raises: without it the learner goes without weather."""
        sensor = self._temp_sensor
        if sensor is None:
            return

        history = temperature_history.history_for(self.hass, sensor)

        async def _read(start: datetime, end: datetime) -> list[tuple[datetime, float]]:
            events = await self._async_fetch_change_only_history(sensor, start, end)
            if history.end is None:
                # Hourly means for the days before the readings begin.
                first = min((t for t, _v in events), default=end)
                older = await self._async_fetch_lts_history(sensor, start, first)
                events = [e for e in older if e[0] < first] + events
            return temperature_history.celsius(self.hass, sensor, events)

        try:
            await history.async_extend(quarter, _read, self.hass.async_add_executor_job)
        except Exception:
            _LOGGER.debug("Temperature history not read", exc_info=True)

    async def _async_pattern_temps(
        self,
        quarter: datetime,
        until: datetime,
        forecast: list[tuple[datetime, float]],
    ) -> dict[datetime, float] | None:
        """The temperature so far and ahead for the pattern learner, or None
        when there is no temperature sensor or the household switched it off."""
        if self._temp_sensor is None or self.hass.states.is_state(
            f"switch.nimbus_{CONF_LOAD_WEATHER_ENABLED}", "off"
        ):
            return None
        history = temperature_history.history_for(self.hass, self._temp_sensor)
        if history.end is None:
            return None  # read in the background, with the learner's own history
        await self._async_pattern_temperature(quarter)
        ahead = [(dt_util.as_utc(t), v) for t, v in forecast]
        if self._temp_forecast_sensor is not None:
            ahead = temperature_history.celsius(
                self.hass, self._temp_forecast_sensor, ahead
            )
        return history.with_forecast(
            quarter, ahead, until, dt_util.as_local(quarter).hour
        )

    async def _async_pattern_adjust(
        self,
        timestamps: list[datetime],
        result: PredictionResult,
        now_utc: datetime,
        temp_forecast: list[tuple[datetime, float]] | None = None,
        recent: list[tuple[datetime, float]] | None = None,
    ) -> PredictionResult:
        """The forecast adjusted by the house's recent usage
        (ml/pattern.py), with the model's band moved by the same amount.
        Recomputed once per quarter hour, and at once when a big load starts or
        stops; between, the last forecast stands. Never raises: on any error the model's own
        forecast is returned."""
        preds = list(result.values)
        if self._pattern_state != "ready":
            self._pattern_start_fill()
            return result
        quarter = now_utc.replace(
            minute=now_utc.minute - now_utc.minute % 15, second=0, microsecond=0
        )
        cache = self._pattern_cache
        sub_now = self._pattern_sub_now()
        held = _held(recent or [], now_utc)
        planned = self._planned_elsewhere_now()
        seen = (sub_now, held)
        home = household_members.home_now(self.hass, self.entry)
        if home != self._pattern_home:  # someone was tapped home or away
            self._pattern_home, cache = home, None
        if cache is None or cache[0] != quarter or _big_change(cache, seen):
            try:
                await self._async_pattern_extend(quarter)
                lookup = getattr(self._trained, "seasonal_lookup", {}) or {}

                def profile(ts: datetime) -> float | None:
                    local = dt_util.as_local(ts)
                    return lookup.get(
                        (local.weekday(), local.hour, (local.minute // 15) * 15)
                    )

                series = dict(self._pattern_grids.get(self._load_sensor, {}))
                subs = {
                    sensor: dict(self._pattern_grids.get(sensor, {}))
                    for sensor in self._pattern_sub_meters
                }
                stamps = [dt_util.as_utc(t) for t in timestamps]
                older = self._pattern_older
                shift = dt_util.as_local(quarter).utcoffset() or timedelta()
                offset = round(shift.total_seconds() / 900)
                temps = await self._async_pattern_temps(
                    quarter, stamps[-1] + timedelta(minutes=15), temp_forecast or []
                )

                usual: Callable[[datetime], float | None] = profile
                model = preds
                people = await self._async_pattern_people(
                    series, quarter, len(stamps), temps, list(subs.values())
                )
                if people is not None:
                    # What each person adds is learned apart: out of the
                    # history, and back in for the hours they are expected.
                    series = people.without(series)
                    model = people.typical_off(preds, stamps)
                    usual = people.typical_off_profile(profile)
                    if held is not None:
                        held = (held[0] - people.now, held[1] - people.now)

                def job() -> tuple[list[float], dict]:
                    return load_pattern.adapt_forecast(
                        model,
                        stamps,
                        series,
                        usual,
                        sub_meters=subs or None,
                        temps=temps,
                        local_offset_steps=offset,
                        older=older,
                        sub_now=sub_now,
                        held_now=held,
                        planned_now=planned,
                    )

                adjusted, info = await self.hass.async_add_executor_job(job)
                if people is not None:
                    adjusted = people.back_in(adjusted, stamps)
                    info["members"] = people.summary
                # Only a short summary is published (the per-step lists would
                # pass the recorder's attribute limit).
                summary = {
                    k: info[k]
                    for k in (
                        "pattern",
                        "pattern_weights",
                        "sub_meters",
                        "temperature",
                        "weather",
                        "members",
                    )
                    if k in info
                }
                self._pattern_cache = (quarter, list(adjusted), summary, seen)
            except Exception:
                _LOGGER.debug(
                    "%s: pattern adjustment skipped", self.subentry.title, exc_info=True
                )
                self._pattern_cache = (quarter, [], {"pattern": "error"}, seen)
        cached = self._pattern_cache
        learned = cached[1] if cached is not None else []
        if not learned:
            return result
        # The learned forecast stands until the next one: the model's own moves
        # with every reading, and adding a kept change to a moved model swung
        # the forecast by the size of a car charger. Past its end the last
        # step's change is kept.
        deltas = [a - b for a, b in zip(learned, preds, strict=False)]

        def shifted(values: list[float]) -> list[float]:
            out = []
            for i, v in enumerate(values):
                w = v + deltas[min(i, len(deltas) - 1)]
                out.append(w if self._allow_negative else max(0.0, w))
            return out

        return dataclasses.replace(
            result,
            values=shifted(preds),
            model_lower=(
                None if result.model_lower is None else shifted(result.model_lower)
            ),
            model_upper=(
                None if result.model_upper is None else shifted(result.model_upper)
            ),
        )

    def _forecast_settled(self) -> bool:
        """Whether everything this load's forecast is adjusted by was there:
        the pattern learner's own calculation and the away profile. Both are
        built from history in the background after a start."""
        if self._pattern_eligible and not (
            self._pattern_state == "ready"
            and self._pattern_cache is not None
            and self._pattern_cache[1]
        ):
            return False
        return self._occupancy_entity is None or self._occupancy is not None

    async def _async_hold_forecast(
        self,
        timestamps: list[datetime],
        result: PredictionResult,
        preds: list[float],
        now_utc: datetime,
    ) -> tuple[PredictionResult, list[float]]:
        """The finished forecast, kept when settled; while it isn't, the last
        settled one (forecast_hold.py), with the model's band moved along."""
        self._held_from = None
        if not self._pattern_eligible and self._occupancy_entity is None:
            return result, preds  # nothing adjusts it: nothing to lose
        load_id, stamps = (
            self.subentry.subentry_id,
            [dt_util.as_utc(t) for t in timestamps],
        )
        if self._forecast_settled():
            quarter = now_utc.replace(
                minute=now_utc.minute - now_utc.minute % 15, second=0, microsecond=0
            )
            if quarter != self._hold_quarter and len(stamps) > 1:
                self._hold_quarter = quarter
                forecast_hold.keep(
                    self.hass, load_id, self._load_sensor, now_utc, stamps[1], preds[1:]
                )
            return result, preds
        held = await forecast_hold.async_held(
            self.hass, load_id, self._load_sensor, stamps, now_utc
        )
        if held is None:
            return result, preds
        values, self._held_from = held

        def moved(band: list[float] | None) -> list[float] | None:
            if band is None:
                return None
            out = [
                b + v - p for b, v, p in zip(band, values, result.values, strict=True)
            ]
            return out if self._allow_negative else [max(0.0, b) for b in out]

        return (
            dataclasses.replace(
                result,
                values=values,
                model_lower=moved(result.model_lower),
                model_upper=moved(result.model_upper),
            ),
            values,
        )

    def _pattern_attr(self) -> dict[str, Any] | None:
        """What the pattern learner did, for the forecast's attributes."""
        if self._held_from is not None:
            return {"pattern": "held", "held_from": self._held_from.isoformat()}
        if not self._pattern_eligible:
            return None
        if self._pattern_cache:
            return self._pattern_cache[2]
        return {"pattern": self._pattern_state}

    # -- coordinator tick (cheap: inference only) ------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        # nimbus issue #1475: a refresh that lands while Home Assistant is
        # stopping reaches the recorder after its DB executor has shut down
        # and raises "cannot schedule new futures after shutdown" -- logged as
        # an ERROR on an ordinary restart. Nothing useful can be computed
        # while HA stops, so keep the current data and skip the fetch.
        # `is True`, not truthiness: `is_stopping` is a bool on a real
        # instance, and a test double's auto-attribute must not trip this.
        if getattr(self.hass, "is_stopping", False) is True:
            return self.data
        if self._trained is None:
            state: float | None = None
            forecast: list[dict[str, Any]] = []
            # nimbus issue #1575: the deterministic mode never uses the
            # model (predict() returns the configured rule before reading
            # it), so it must not wait for one to train.
            expected_kw = self._expected_load_kw
            start_hour = self._schedule_start_hour
            end_hour = self._schedule_end_hour
            if (
                self._mode == "deterministic"
                and expected_kw is not None
                and start_hour is not None
                and end_hour is not None
            ):
                now_utc = dt_util.utcnow()
                grid_local = [
                    dt_util.as_local(t)
                    for t in _forecast_grid_utc(
                        now_utc, now_utc + timedelta(hours=self._horizon_hours)
                    )
                ]
                values = deterministic_values(
                    grid_local, expected_kw, start_hour, end_hour
                )
                # The configured rule is exact, so the band is the value.
                forecast = [
                    {
                        "time": ts.isoformat(),
                        "value": round(v, 3),
                        "lower": round(v, 3),
                        "upper": round(v, 3),
                    }
                    for ts, v in zip(grid_local, values, strict=True)
                ]
                state = round(values[0], 3) if values else 0.0
            origin, readiness = forecast_provenance(
                self._mode, False, self._expected_load_kw is not None
            )
            return {
                "state": state,
                "forecast": forecast,
                "mode": self._mode,
                "forecast_origin": origin,
                "forecast_readiness": readiness,
                "trained_at": None,
                "training_points": 0,
                "model_type": None,
                "near_model_type": None,
                "validation_mae": {},
                "validation_mase": {},
                "mase_scale_points": 0,
                "resample_minutes": 0,
                "training_span_days": 0.0,
                "residual_drift_status": asdict(self._residual_drift_status),
                "forecast_skill": skill_status(getattr(self, "_skill_hours", [])),
                "model_schema_stale": False,
                "last_retrain_error": self._last_retrain_error,
            }

        now_utc = dt_util.utcnow()
        horizon_end = now_utc + timedelta(hours=self._horizon_hours)

        temp_forecast = await self._async_fetch_temperature_forecast()
        fallback_temp = (
            temp_forecast[0][1] if temp_forecast else DEFAULT_FALLBACK_TEMPERATURE_C
        )
        current_humidity = self._current_humidity()
        curtailment_forecast = await self._async_fetch_curtailment_forecast()
        current_battery_kw = self._current_measured_power(self._battery_sensor)
        current_grid_kw = self._current_measured_power(self._grid_sensor)
        current_solar_kw = self._current_measured_power(self._solar_sensor)
        # DC-006 slice 2 (nimbus #1574): in `active`, the three come from
        # the device setup (device_observation.forecaster_inputs); in
        # `legacy` they are exactly the three readings above.
        mode, document = await self._async_contract_state()
        if mode == "active" and document is not None:
            current_battery_kw, current_grid_kw, current_solar_kw = (
                self._contract_observation(
                    document,
                    now_utc,
                    {
                        "battery_power": (self._battery_sensor, current_battery_kw),
                        "grid_power": (self._grid_sensor, current_grid_kw),
                        "solar_power": (self._solar_sensor, current_solar_kw),
                    },
                )
            )
        else:
            self._observation_inputs = {}

        # Real recent history, not just the model's own state -- this is
        # the lag-feature seed. Fetched with a comfortable multiple of
        # margin past LAG_LONG_STEPS so a real value is always available at
        # the very first forecast step even if the recorder's most recent
        # write is a few minutes stale.
        lag_lookback = timedelta(minutes=RESAMPLE_MINUTES * (LAG_LONG_STEPS + 4))
        # Lag features intentionally use the RAW recorder path, never LTS, regardless
        # of the training_source -- lag_short is "what was the load doing 15 minutes
        # ago" and an hourly LTS mean cannot answer that. The recent lag lookback
        # window is ~1 hour, always well inside any sane recorder retention.
        recent_load_values = await self._async_fetch_recorder_history(
            self._load_sensor,
            now_utc - lag_lookback,
            now_utc,
            convert_power=self._convert_power_for_target,
        )
        recent_load_values = await self._async_without_charging(
            recent_load_values,
            lambda sensor: self._async_fetch_recorder_history(
                sensor,
                now_utc - lag_lookback,
                now_utc,
                convert_power=True,
                gap_markers=True,
            ),
        )

        # Resolve the LAST cycle's near-term prediction against what
        # actually happened, now that real time has caught up to it --
        # this is the confidence-band calibration data (ml/model.py's
        # calibrated_band()). One-shot per cycle: whether or not a real
        # comparison point was found, don't carry a stale pending
        # prediction into a future cycle.
        if self._last_step_prediction is not None:
            pred_time, pred_value = self._last_step_prediction
            if pred_time <= now_utc:
                sorted_recent = sorted(recent_load_values, key=lambda p: p[0])
                recent_times = [p[0] for p in sorted_recent]
                idx = bisect_right(recent_times, pred_time) - 1
                if idx >= 0:
                    actual_value = sorted_recent[idx][1]
                    self._residuals.append(abs(pred_value - actual_value))
                    if len(self._residuals) > MAX_RESIDUALS_STORED:
                        del self._residuals[0]
                    await self.hass.async_add_executor_job(self._save_residuals_to_disk)
            self._last_step_prediction = None
        await self._async_resolve_skill(recent_load_values, now_utc)

        run_started = await self._async_run_started(recent_load_values, now_utc)
        burst_stopped = run_started is None and self._burst_eligible()

        timestamps: list[datetime] = []
        temps: list[float] = []
        humidities: list[float] = []
        curtailments: list[float] = []
        batteries_kw: list[float] = []
        grids_kw: list[float] = []
        solars_kw: list[float] = []
        for t in _forecast_grid_utc(now_utc, horizon_end):
            timestamps.append(dt_util.as_local(t))
            temps.append(_nearest_temp(temp_forecast, t, fallback_temp))
            humidities.append(current_humidity)
            curtailments.append(_step_lookup(curtailment_forecast, t, 0.0))
            # Held flat at the current real reading -- no forward-looking
            # source exists for any of these three without borrowing an
            # optimizer's own plan, which this integration never does.
            batteries_kw.append(current_battery_kw)
            grids_kw.append(current_grid_kw)
            solars_kw.append(current_solar_kw)

        # predict() needs evenly spaced timestamps (its lags step back by
        # RESAMPLE_MINUTES and it appends each step to its lag buffer in
        # time order), and the grid is "now" then the clock's quarter-hours.
        # So the on-clock run is predicted as one sequence and "now" on its
        # own; both read the same real history.
        def _predict(lo: int, hi: int | None) -> PredictionResult:
            return predict(
                cast(TrainedModel, self._trained),  # None returned early above
                timestamps[lo:hi],
                temps[lo:hi],
                humidities[lo:hi],
                recent_load_values,
                RESAMPLE_MINUTES,
                curtailments[lo:hi],
                self._schedule_start_hour,
                self._schedule_end_hour,
                self._expected_load_kw,
                batteries_kw[lo:hi],
                grids_kw[lo:hi],
                solars_kw[lo:hi],
                self._allow_negative,
                self._seasonal_anchor,
                self._running_threshold_kw,
                self._run_hold_hours,
                self._run_hold_learned_when_off,
                run_started,
                burst_stopped,
                now_utc,
            )

        result: PredictionResult = await self.hass.async_add_executor_job(
            _predict_now_then_clock, _predict, len(timestamps)
        )
        preds = result.values
        if self._pattern_eligible:
            result = await self._async_pattern_adjust(
                timestamps, result, now_utc, temp_forecast, recent_load_values
            )
            preds = result.values
        # nimbus #1847: away times take the away profile.
        preds, away = self._occupancy_adjust(timestamps, preds)
        result, preds = await self._async_hold_forecast(
            timestamps, result, preds, now_utc
        )
        has_model_bounds = (
            result.model_lower is not None and result.model_upper is not None
        )

        # Clamp both band sources to the signal's observed range +20%: the band grew
        # without limit (+/-100 kW at 96 h on Grid, 2026-08-15), and quantile models can
        # extrapolate too. Data-grounded, no per-entity tuning.
        bound_floor, bound_ceiling = band_limits(
            self._trained.y_train, allow_negative=self._allow_negative
        )

        # calibrated_band()'s np.percentile() call only depends on
        # self._residuals, not on any single horizon point -- computed
        # once here rather than once per horizon point (~385/tick,
        # nimbus issue #366 finding 2) and reused below. None when there
        # isn't enough residual history yet; calibrated_band() falls back
        # to its own cold-start path in that case regardless.
        half_width = (
            None
            if has_model_bounds and not away.any()
            else calibration_half_width(self._residuals)
        )

        points = []
        for i, (ts, v) in enumerate(zip(timestamps, preds, strict=True)):
            # An away time's value is the profile's, not the model's, so its
            # band is the residual one around it, not the model's quantiles.
            if has_model_bounds and not away[i]:
                # Genuine model-derived quantile bounds (GBRT winner, real
                # validation set to early-stop against) -- preferred over
                # the residual-based fallback below whenever available,
                # never blended with it for a single load's forecast.
                # has_model_bounds: both are lists here
                lower = cast(list[float], result.model_lower)[i]
                upper = cast(list[float], result.model_upper)[i]
            else:
                lead_hours = (ts - now_utc).total_seconds() / 3600
                band = calibrated_band(
                    self._residuals, v, lead_hours, near_term_half_width=half_width
                )
                lower = (v - band) if self._allow_negative else max(0.0, v - band)
                upper = v + band
            lower = max(lower, bound_floor)
            upper = min(upper, bound_ceiling)
            points.append(
                {
                    "time": ts.isoformat(),
                    "value": round(v, 3),
                    "lower": round(lower, 3),
                    "upper": round(upper, 3),
                }
            )
        current = preds[0] if preds else 0.0

        # Remember this cycle's near-term point so the NEXT cycle can
        # resolve it against reality once real time has caught up.
        if timestamps and preds:
            self._last_step_prediction = (timestamps[0], preds[0])
            self._queue_skill_check(timestamps, preds, recent_load_values, now_utc)

        origin, readiness = forecast_provenance(
            self._mode, True, self._expected_load_kw is not None
        )
        return {
            "state": round(current, 3),
            "forecast": points,
            "mode": self._mode,
            "forecast_origin": origin,
            "forecast_readiness": readiness,
            "occupancy": self._occupancy_summary(timestamps, away),
            "trained_at": self._trained.trained_at.isoformat(),
            "training_points": self._trained.training_points,
            # getattr-defensive, same reasoning as mase_scale_points/resample_minutes/
            # training_span_days below (nimbus issue #196): model_type has existed on
            # TrainedModel since before this field was ever surfaced here, so every
            # currently-persisted .pkl already has it -- but a future TrainedModel field
            # added the same way should follow this same defensive pattern from day one,
            # not direct attribute access, until proven safe against every deployed .pkl.
            "model_type": getattr(self._trained, "model_type", None),
            "near_model_type": getattr(self._trained, "near_model_type", None),
            "validation_mae": self._trained.validation_mae,
            "validation_mase": self._trained.validation_mase,
            # nimbus issue #351: the metric that actually decides
            # model_type. Stored on TrainedModel since that issue and
            # surfaced nowhere, so the one number explaining why an
            # install runs k-NN rather than GBRT was unreadable from
            # outside. getattr-defensive for the same reason as the
            # fields below.
            "validation_recursive_mae": getattr(
                self._trained, "validation_recursive_mae", {}
            ),
            # nimbus issue #937. The whole point of this metric is that
            # a human can read it back, so it has to leave the pickle --
            # and reach a published attribute, which the first version
            # of this change forgot, exactly the #1013 class.
            "validation_recursive_mae_by_horizon": getattr(
                self._trained, "validation_recursive_mae_by_horizon", {}
            ),
            # getattr-defensive (not direct attribute access) -- these
            # three fields are new (nimbus issue #113); a .pkl persisted
            # by a pre-fix version unpickles with them genuinely absent,
            # same documented class of bug seasonal_lookup already hit
            # (see model.py's own predict() for the full "why").
            "mase_scale_points": getattr(self._trained, "mase_scale_points", 0),
            "resample_minutes": getattr(self._trained, "resample_minutes", 0),
            "training_span_days": getattr(self._trained, "training_span_days", 0.0),
            # nimbus #2129: the runs a bursty load was learned to make.
            "run_profile": _run_profile_attr(self._trained),
            # What the pattern learner did (ml/pattern.py).
            "pattern": self._pattern_attr(),
            "residual_drift_status": asdict(self._residual_drift_status),
            "forecast_skill": skill_status(getattr(self, "_skill_hours", [])),
            # nimbus issue #373 (Mark Purcell, codebase review): operator-
            # visible signal that this is an older-schema model being
            # served as a fallback while a fresh retrain runs in the
            # background (see _load_model_from_disk()'s own comment) --
            # without this, "the forecast still works" looks identical
            # to "everything's fully up to date."
            "model_schema_stale": self._trained.schema_version
            != TRAINED_MODEL_SCHEMA_VERSION,
            "last_retrain_error": self._last_retrain_error,
            # nimbus issue #1556
            "model_age_days": (
                round(age, 1)
                if (age := _model_age_days(self._trained.trained_at)) is not None
                else None
            ),
            "retrain_failing_since": (
                dt_util.as_local(self._retrain_failing_since).isoformat()
                if getattr(self, "_retrain_failing_since", None)
                else None
            ),
        }


def forecast_provenance(
    mode: str | None, has_model: bool, rule_intended: bool
) -> tuple[str | None, str]:
    """(origin, readiness) of a subentry's published forecast (nimbus issue
    #1575, Mark's review of #1593).

    `mode == "deterministic"` means the rule is complete (expected power AND
    both schedule bounds), and predict() returns it before reading any model,
    so the forecast is the configured rule, ready at once. Its exact band
    (lower = upper) describes the rule, not certainty about the appliance,
    and its values are not learned accuracy. `rule_intended` (an expected
    power is set) without a complete rule falls back to the model; with no
    model that is `incomplete_rule` -- a configuration gap, not missing
    history (`not_trained`).
    """
    if mode == "deterministic":
        return FORECAST_ORIGIN_RULE, FORECAST_READY
    if has_model:
        return FORECAST_ORIGIN_LEARNED, FORECAST_READY
    if rule_intended:
        return None, FORECAST_INCOMPLETE_RULE
    return None, FORECAST_NOT_TRAINED


def occupancy_value(state: str | None, *, on_means_away: bool = False) -> float:
    """nimbus #1847: 1.0 home, 0.0 away, NaN unknown, from an occupancy
    entity's state. `home` / `on` is home; `not_home`, `off` or another
    zone's name is away; a zone's count is home above zero. With
    `on_means_away` (an "away" switch), `on` is away and `off` is home;
    person and zone states read the same either way."""
    if state is None or state in ("unavailable", "unknown", ""):
        return math.nan
    if state in ("on", "off"):
        return 0.0 if (state == "on") == on_means_away else 1.0
    if state == "home":
        return 1.0
    if state == "not_home":
        return 0.0
    try:
        return 1.0 if float(state) > 0 else 0.0
    except ValueError:
        return 0.0  # a person in another zone


def parse_occupancy_datetime(
    state: str | None, attributes: Mapping[str, Any]
) -> datetime | None:
    """A departure or return time from an input_datetime (its `timestamp`
    attribute, or a date-only state at local midnight), a datetime entity or
    a timestamp sensor (ISO). None when unset or unparseable."""
    ts = attributes.get("timestamp")
    if isinstance(ts, (int, float)) and math.isfinite(ts):
        return dt_util.as_local(dt_util.utc_from_timestamp(float(ts)))
    if not state or state in ("unavailable", "unknown"):
        return None
    parsed = dt_util.parse_datetime(state)
    if parsed is None:
        day = dt_util.parse_date(state)
        if day is None:
            return None
        parsed = datetime(
            day.year, day.month, day.day, tzinfo=dt_util.get_default_time_zone()
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_local(parsed)


def _forecast_grid_utc(start: datetime, end: datetime) -> list[datetime]:
    """The forecast's UTC timestamps: `start` (now), then every
    RESAMPLE_MINUTES boundary of the clock after it, up to and including
    `end`. Shared by the trained and the deterministic no-model paths so
    both publish the same grid (nimbus issue #1575).

    On the clock (household, 13 Oct 2026): the grid used to step from
    `start` itself, so every point after the first landed wherever that
    sensor last refreshed (14:28:30, 14:43:30, ... on one circuit and
    14:29:53, 14:44:53, ... on the next) while prices and the plan step on
    :00/:15/:30/:45. The first point stays at `start`, so the forecast's
    state and the next cycle's accuracy check still mean "now". Flooring
    in UTC is the local quarter-hour too: every UTC offset in use is a
    multiple of 15 minutes.
    """
    step = timedelta(minutes=RESAMPLE_MINUTES)
    grid: list[datetime] = [start] if start <= end else []
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    t = epoch + ((start - epoch) // step + 1) * step
    while t <= end:
        grid.append(t)
        t += step
    return grid


def _run_profile_attr(trained: Any) -> dict[str, Any] | None:
    """nimbus #2129: the learned running level, how many runs, and their
    median and longest length in hours; None for a load not learned as
    bursty."""
    threshold = getattr(trained, "run_threshold_kw", None)
    runs = getattr(trained, "run_hours", ())
    if threshold is None:
        return None
    return {
        "running_at_kw": threshold,
        "runs": len(runs),
        "median_hours": round(float(np.median(runs)), 2) if runs else None,
        "longest_hours": round(max(runs), 2) if runs else None,
    }


def _predict_now_then_clock(
    predict_slice: Callable[[int, int | None], PredictionResult], n: int
) -> PredictionResult:
    """`predict_slice(0, 1)` for "now" and `predict_slice(1, None)` for the
    evenly spaced on-clock run after it (see `_forecast_grid_utc`), joined
    into one result. Bounds are kept only when both parts carry them, so a
    forecast never mixes model quantiles with the residual band."""
    if n <= 1:
        return predict_slice(0, None)
    head = predict_slice(0, 1)
    tail = predict_slice(1, None)
    values = list(head.values) + list(tail.values)
    if (
        head.model_lower is not None
        and head.model_upper is not None
        and tail.model_lower is not None
        and tail.model_upper is not None
    ):
        return PredictionResult(
            values=values,
            model_lower=list(head.model_lower) + list(tail.model_lower),
            model_upper=list(head.model_upper) + list(tail.model_upper),
        )
    return PredictionResult(values=values)


def _held(
    recent: list[tuple[datetime, float]], now_utc: datetime
) -> tuple[float, float] | None:
    """The lowest and highest reading in force over the last few minutes
    (load_pattern.HELD_MINUTES), or None when the newest is too old to say."""
    good = sorted((t, v) for t, v in recent if math.isfinite(v))
    if not good or good[-1][0] < now_utc - 3 * timedelta(
        minutes=load_pattern.HELD_MINUTES
    ):
        return None
    since = now_utc - timedelta(minutes=load_pattern.HELD_MINUTES)
    before = [v for t, v in good if t <= since]
    values = before[-1:] + [v for t, v in good if t > since]
    return min(values), max(values)


def _big_change(cache: tuple, seen: tuple) -> bool:
    """Whether a big load started or stopped since the forecast in `cache` was
    made. Each change counts once: what that forecast had already seen and
    could not explain is not a reason to make it again."""
    _quarter, learned, _summary, (subs, band) = cache
    sub_now, held = seen
    if any(
        abs(kw - subs.get(sensor, 0.0)) > load_pattern.SUB_ON_KW
        for sensor, kw in sub_now.items()
    ):
        return True
    if not learned or held is None:
        return False
    jump = load_pattern.JUMP_KW
    if held[0] - jump <= learned[0] <= held[1] + jump:
        return False
    return band is None or any(
        abs(a - b) > jump for a, b in zip(held, band, strict=True)
    )


def _last_before(
    events: list[tuple[datetime, float]], t: datetime
) -> tuple[datetime, float] | None:
    """The last event before `t` (events sorted by time), or None."""
    last = None
    for e in events:
        if e[0] >= t:
            break
        last = e
    return last


def _model_age_days(trained_at: datetime | None) -> float | None:
    """Days since `trained_at` (nimbus issue #1556), or None if unknown.
    Plain datetime arithmetic: a model's age needs no timezone context."""
    if not isinstance(trained_at, datetime) or trained_at.tzinfo is None:
        return None
    return (datetime.now(UTC) - trained_at.astimezone(UTC)).total_seconds() / 86400


def _signed(
    events: list[tuple[datetime, float]], factor: float
) -> list[tuple[datetime, float]]:
    """`events` with every value multiplied by `factor` (1.0: unchanged)."""
    if factor == 1.0:
        return events
    return [(t, v * factor + 0.0) for t, v in events]


def _train_model_job(
    load_events: list[tuple[datetime, float]],
    temp_events: list[tuple[datetime, float]],
    humidity_events: list[tuple[datetime, float]],
    curtailment_events: list[tuple[datetime, float]],
    start: datetime,
    end: datetime,
    schedule_start_hour: float | None,
    schedule_end_hour: float | None,
    battery_events: list[tuple[datetime, float]],
    grid_events: list[tuple[datetime, float]],
    solar_events: list[tuple[datetime, float]],
    max_staleness_minutes: float | None = None,
    label: str | None = None,
    change_only_from: datetime | None = None,
) -> TrainedModel | None:
    """Plain function (not a bound method) so it's cleanly picklable/callable
    from hass.async_add_executor_job without capturing `self`.

    `label` (nimbus issue #1206) is the subentry title, passed straight
    through so `train_model()`'s own log lines can name the signal they
    describe. It is threaded rather than looked up here for the same
    reason this is a plain function: it must not capture `self`.
    """
    return train_model(
        load_events=load_events,
        temp_events=temp_events,
        humidity_events=humidity_events,
        curtailment_events=curtailment_events,
        start=dt_util.as_local(start),
        end=dt_util.as_local(end),
        resample_minutes=RESAMPLE_MINUTES,
        min_training_points=MIN_TRAINING_POINTS,
        schedule_start_hour=schedule_start_hour,
        schedule_end_hour=schedule_end_hour,
        battery_events=battery_events,
        grid_events=grid_events,
        solar_events=solar_events,
        max_staleness_minutes=max_staleness_minutes,
        label=label,
        change_only_from=(
            dt_util.as_local(change_only_from) if change_only_from else None
        ),
    )


def _parse_time_to_hour(value: str | float | None) -> float | None:
    """Convert a stored schedule value into a decimal hour, e.g.
    "12:30:00" -> 12.5 -- the form ml/features.py's in_schedule
    comparison expects. Returns None for an unset field.

    Handles two storage shapes: HA's TimeSelector "HH:MM:SS" string
    (current), and a bare decimal-hour float/int (the pre-2026-08-15
    NumberSelector-based flow's own format). Confirmed live: a load
    reconfigured under the old NumberSelector (Pool 1, saved as e.g.
    8.0) still has that raw float sitting in its subentry data --
    calling .split(':') on it unconditionally crashed every coordinator
    refresh with "'float' object has no attribute 'split'". A plain
    number is already the decimal hour, no parsing needed at all.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not value:
        return None
    try:
        parts = value.split(":")
        hour, minute = int(parts[0]), int(parts[1])
        return hour + minute / 60
    except (ValueError, IndexError, AttributeError):
        _LOGGER.warning(
            "Could not parse schedule time value %r -- treating as unset", value
        )
        return None


def _normalize_forecast_timestamp(ts: datetime) -> datetime:
    """Real bug (Mark Purcell, #137, real repro, 2026-08-24, direct
    follow-up to #123): `dt_util.parse_datetime()` on a genuinely naive
    ISO-8601 string (no `+HH:MM`/`Z` suffix) returns a naive datetime --
    confirmed live, `weather.noosa_heads_hourly` (a real, community
    OpenWeatherMap-derived HA integration) emits exactly this shape from
    `weather.get_forecasts`, in LOCAL wall-clock time (his own
    confirmation: "15:00" genuinely means 15:00 AEST on his install, not
    15:00 UTC -- matched against real live weather at the time). Every
    `target` this gets compared against (via `bisect_right` in
    `_nearest_temp`/`_step_lookup` below) is always tz-aware, and Python
    refuses to compare a naive and an aware datetime at all -- a hard
    `TypeError`, not a silently-wrong comparison, which is exactly what
    crashed his coordinator every tick once this path was reachable.

    Real, honest ambiguity, called out directly rather than assumed
    away: HA's own weather-platform contract says forecast datetimes
    SHOULD be UTC, but (per Mark's own finding) not every real
    integration honours that, and a genuinely naive value carries no
    signal either way about which convention its own author followed.
    "Assume local" is the pragmatic default shipped here (matching
    Mark's own reasoning: the alternative risks a real multi-hour
    misalignment on exactly the installs most likely to hit this path
    at all -- a community integration emitting naive datetimes in the
    first place).

    Deliberately NOT `dt_util.as_local(ts)` for the naive case, despite
    that being Mark's own first suggested fix -- a real, subtle bug in
    that suggestion, caught before shipping it: HA's real `as_local()`
    (confirmed via its own source/docstring, "Convert a UTC datetime
    object to local time zone") treats ANY naive input as already being
    UTC, converting it FORWARD to local wall-clock time -- which for a
    genuinely local-naive "15:00" input would shift it to "01:00 next
    day" in AEST (+10h), the exact class of misalignment this fix
    exists to prevent, just reproduced in a different form. The correct
    operation for "these numbers are already the right local wall-clock
    time, just missing the tag" is a pure relabel (`.replace(tzinfo=
    ...)`, no numeric conversion at all), not a timezone CONVERSION
    (`as_local()`/`as_utc()`, which do shift the numbers) -- confirmed
    by tracing HA's own real implementation, not assumed.

    `dt_util.DEFAULT_TIME_ZONE` is HA's own real, live-configured local
    timezone (set from `hass.config.time_zone` at startup) -- genuinely
    reflects THIS specific installation's own local time, not a
    hardcoded assumption. Already-aware timestamps (the common,
    correctly-behaving case -- confirmed via this repo's own existing
    tests, and per HA's documented platform contract) pass through
    completely unchanged.
    """
    if ts.tzinfo is None:
        return ts.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return ts


def _nearest_temp(
    forecast: list[tuple[datetime, float]], target: datetime, fallback: float
) -> float:
    if not forecast:
        return fallback
    times = [f[0] for f in forecast]
    idx = bisect_right(times, target)
    if idx == 0:
        return forecast[0][1]
    if idx >= len(forecast):
        return forecast[-1][1]
    before, after = forecast[idx - 1], forecast[idx]
    span = (after[0] - before[0]).total_seconds()
    if span <= 0:
        return before[1]
    frac = (target - before[0]).total_seconds() / span
    return before[1] + frac * (after[1] - before[1])


def _step_lookup(
    forecast: list[tuple[datetime, float]], target: datetime, fallback: float
) -> float:
    """Same idea as `_nearest_temp` but a step function, not interpolated --
    correct for a boolean-derived signal like curtailment (on/off), where
    blending toward "half curtailed" between two points would be meaningless.
    Returns whichever entry is most recently at-or-before `target`.
    """
    if not forecast:
        return fallback
    times = [f[0] for f in forecast]
    idx = bisect_right(times, target) - 1
    return forecast[idx][1] if idx >= 0 else forecast[0][1]
