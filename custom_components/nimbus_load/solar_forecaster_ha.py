"""Nimbus's own solar forecaster, running inside Home Assistant (the pure engine is solar_forecaster/).

Started when the hub's Configure -> Solar forecaster switch is on. Arrays are the hub's PV String
subentries (each a per-string or per-MPPT power sensor, with the owner's tilt and direction when
given). Three timers, all work in executors:

- weather, hourly: the newest run of each model once it is published (once a day), and the
  evening-before runs of the history it trains on, a few days per call until complete;
- training, daily at 03:30 local (and as soon as there is enough history): the arrays' recorded
  output (raw history where the recorder still has it, long-term hourly statistics before) against
  the day-ahead weather; the honest score comes with it;
- forecast, every 5 minutes: p10 / p50 / p90 for the next four days, corrected by the last 30
  minutes measured, published on sensor.nimbus_solar_forecast in the generic `forecast` shape every
  Solver reader already understands.

Files live in <config>/nimbus_solar_forecaster/ (weather CSVs, the model, the last report).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import datetime as dt
import functools
import json
import logging
import math
import multiprocessing
import pickle
import sys
import zoneinfo
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from . import backup_pause, recording
from .const import (
    CONF_PV_STRING_AZIMUTH,
    CONF_PV_STRING_ENTITY,
    CONF_PV_STRING_LABEL,
    CONF_PV_STRING_TILT,
    CONF_SOLAR_CURTAILMENT_SENSOR,
    CONF_SOLAR_FORECASTER_ENABLED,
    CONF_SOLAR_FORECASTER_ENERGY_SOURCE,
    CONF_SOLAR_FORECASTER_HISTORY_DAYS,
    DEFAULT_SOLAR_FORECASTER_ENABLED,
    DEFAULT_SOLAR_FORECASTER_HISTORY_DAYS,
    DOMAIN,
    SOLAR_FORECASTER_ENERGY_NONE,
    SOLAR_FORECASTER_MIN_TRAINING_DAYS,
    SUBENTRY_TYPE_PV_STRING,
)
from .coordinator import MAX_SANE_POWER_KW
from .power_units import is_power_unit, power_to_kw
from .solar_forecaster import runner, sources
from .solar_forecaster.model import TIERS, Trained
from .solar_forecaster.site import Array, Site
from .solar_forecaster.store import WeatherStore

# Other solar forecasts already installed, found by integration and by the translation keys of their
# daily totals (never by entity name), so they appear with no configuration. Yardsticks only: shown
# beside Nimbus's own forecast and score on the Solar Lab card, never an input to the forecast. A
# forecaster with one config entry per panel plane (Forecast.Solar, Open-Meteo Solar Forecast) is the
# sum of its entries. {platform: (name, {translation key: days ahead})}
YARDSTICKS: dict[str, tuple[str, dict[str, int]]] = {
    "forecast_solar": (
        "Forecast.Solar",
        {"energy_production_today": 0, "energy_production_tomorrow": 1},
    ),
    "open_meteo_solar_forecast": (
        "Open-Meteo",
        {
            "energy_production_today": 0,
            "energy_production_tomorrow": 1,
            **{f"energy_production_d{n}": n for n in range(2, 8)},
        },
    ),
    "solcast_solar": (
        "Solcast",
        {
            "total_kwh_forecast_today": 0,
            "total_kwh_forecast_tomorrow": 1,
            **{f"total_kwh_forecast_d{n}": n - 1 for n in range(3, 8)},
        },
    ),
}
#: The weather decode (pure-Python CCSDS unpacking) and the nightly training are CPU-heavy. Run in
#: Home Assistant's own process they share one interpreter lock with the Solver and slowed its
#: cycles past their limit on a production install (28 Nov 2026: one cycle 165 s, then skipped
#: ticks). They run in one long-lived worker process instead, at the lowest CPU priority, so the
#: Solver and Home Assistant always come first. False runs them in-process (tests).
USE_PROCESS = True
_POOL: concurrent.futures.ProcessPoolExecutor | None = None


def _pool(config_dir: str | None = None) -> concurrent.futures.ProcessPoolExecutor:
    """The worker (started on first use). A spawned process imports Nimbus afresh with the import
    path it inherits, and Home Assistant does not leave its config folder (where custom_components
    lives) on that path, so it is added at the end first (shadowing nothing)."""
    global _POOL
    if _POOL is None:
        if config_dir and config_dir not in sys.path:
            sys.path.append(config_dir)
        _POOL = concurrent.futures.ProcessPoolExecutor(
            max_workers=1,
            # spawn, never fork: forking a threaded Home Assistant process is unsafe
            mp_context=multiprocessing.get_context("spawn"),
            initializer=runner.low_priority,
        )
    return _POOL


#: (Home Assistant, unsubscribe) for the stop event listener (#2695), registered once per instance.
_STOP_LISTENER: Any = None


def shutdown_pool() -> None:
    """Stop the worker without waiting for it. `shutdown(wait=False)` alone leaves a running job
    going, and Python's exit handler for a process pool waits for running work: a weather decode or
    training job in progress held Home Assistant's restart for minutes (#2695). So the worker is
    terminated too (`terminate_workers`, Python 3.14+; else each worker process directly)."""
    global _POOL
    pool, _POOL = _POOL, None
    if pool is None:
        return
    pool.shutdown(wait=False, cancel_futures=True)
    terminate = getattr(pool, "terminate_workers", None)
    if terminate is not None:
        terminate()
        return
    for proc in list((getattr(pool, "_processes", None) or {}).values()):
        try:
            proc.terminate()
        except Exception as err:  # noqa: BLE001 -- already gone
            _LOGGER.debug("Nimbus solar forecaster: worker already gone (%s)", err)


@callback
def _listen_for_stop(hass: HomeAssistant) -> None:
    """Terminate the worker when Home Assistant stops: a restart does not unload integrations,
    so without this the worker outlived Home Assistant's own shutdown (#2695)."""
    global _STOP_LISTENER
    if _STOP_LISTENER is not None and _STOP_LISTENER[0] is hass:
        return

    @callback
    def _on_stop(_event) -> None:
        global _STOP_LISTENER
        _STOP_LISTENER = None
        shutdown_pool()

    _STOP_LISTENER = (
        hass,
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop),
    )


class NoWorkerProcess(RuntimeError):
    """The low-priority worker process could not run here."""


async def run_heavy(hass: HomeAssistant, fn, *args):
    """`fn(*args)` in the low-priority worker process. If that process cannot run here, the
    forecaster stops with NoWorkerProcess rather than run the work inside Home Assistant, where it
    would slow the Solver. An error raised by `fn` itself is passed on as it is."""
    if not USE_PROCESS:  # tests: in-process, so patched functions apply
        return await hass.async_add_executor_job(fn, *args)

    def submit() -> concurrent.futures.Future:
        # starting the worker opens files and pipes: never on the event loop
        return _pool(hass.config.config_dir).submit(fn, *args)

    try:
        future = await hass.async_add_executor_job(submit)
        return await asyncio.wrap_future(future)
    except (
        BrokenProcessPool,
        pickle.PicklingError,
        OSError,
    ) as err:
        shutdown_pool()  # a fresh worker is tried next time
        raise NoWorkerProcess(
            f"its worker process could not run ({err}); it does not run inside Home Assistant, "
            "to keep the Solver fast"
        ) from err


#: The evening-before value: a yardstick's "tomorrow" total as it stood at this local hour the day
#: before (by then each has taken in the evening's weather, as Nimbus's own day-ahead has).
YARDSTICK_HOUR = 21
#: Nimbus's own entries in the 21:00 log, beside the other forecasts' totals (names that no
#: integration's title can take): its "tomorrow" p10/p50/p90, and the day's measured total
OWN, MEASURED = "_nimbus", "_measured"


def live_rows(logged: dict[str, dict]) -> list[dict]:
    """Scoreboard rows for each day with Nimbus's own evening-before forecast and the measured total."""
    rows = []
    for day, snap in sorted(logged.items()):
        own, made = snap.get(OWN), snap.get(MEASURED)
        if isinstance(own, dict) and made is not None:
            rows.append(
                {
                    "date": day,
                    "actual_kwh": round(float(made), 1),
                    "forecast_kwh": own["p50"],
                    "p10_kwh": own["p10"],
                    "p90_kwh": own["p90"],
                    "live": True,  # forecast the evening before, not a cross-validated backtest
                }
            )
    return rows


def find_yardsticks(hass: HomeAssistant) -> dict[str, dict[int, list[str]]]:
    """{name: {days ahead: [entity ids]}} of the other solar forecasts installed (enabled only)."""
    from homeassistant.helpers import entity_registry as er

    found: dict[str, dict[int, list[str]]] = {}
    for e in er.async_get(hass).entities.values():
        spec = YARDSTICKS.get(e.platform)
        if spec is None or e.disabled_by is not None:
            continue
        ahead = spec[1].get(e.translation_key or "")
        if ahead is not None:
            found.setdefault(spec[0], {}).setdefault(ahead, []).append(e.entity_id)
    return {
        name: {k: sorted(v) for k, v in sorted(days.items())}
        for name, days in sorted(found.items())
    }


def value_at(points: list[tuple[float, float]], when: float) -> float | None:
    """The last finite value at or before `when` (UTC seconds), from (time, value) points."""
    before = [(ts, v) for ts, v in points if ts <= when and math.isfinite(v)]
    return max(before)[1] if before else None


_LOGGER = logging.getLogger(__name__)

SIGNAL_UPDATED = "nimbus_solar_forecast_updated_{}"
DIR_NAME = "nimbus_solar_forecaster"
RAW_HISTORY_DAYS = (
    10  # the recorder's default keep; older days come from long-term statistics
)
FAILING_REPAIR_AFTER = dt.timedelta(hours=26)
ISSUE_NO_ARRAYS = "solar_forecaster_no_arrays"
ISSUE_WEATHER_FAILING = "solar_forecaster_weather_failing"
ISSUE_ENERGY_SOURCE_GONE = "solar_forecaster_energy_source_gone"

_RUNTIMES: dict[str, SolarForecasterRuntime] = {}


def enabled(options: dict[str, Any]) -> bool:
    return bool(
        options.get(CONF_SOLAR_FORECASTER_ENABLED, DEFAULT_SOLAR_FORECASTER_ENABLED)
    )


def runtime_for(entry_id: str) -> SolarForecasterRuntime | None:
    return _RUNTIMES.get(entry_id)


@dataclass
class Status:
    """What the sensor publishes about the forecaster itself (beside the forecast)."""

    state: str = (
        "starting"  # starting | fetching_history | learning | ready | no_arrays | error
    )
    detail: str = ""
    history_days: int = 0
    # PV sensors with no long-term statistics: only the recorder's last days of them can be used
    no_statistics: list[str] = field(default_factory=list)
    weather_runs: dict[str, str] = field(default_factory=dict)
    weather_failing_since: dict[str, str] = field(default_factory=dict)
    trained_at: str | None = None
    score: dict[str, Any] = field(default_factory=dict)
    arrays: list[dict[str, Any]] = field(default_factory=list)
    # the curtailment entity: "" when none is set, "used", or "ignored: <why>" when it is not
    # a live signal (runner.curtailment_not_live)
    curtailment: str = ""


class SolarForecasterRuntime:
    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.dir = Path(hass.config.path(DIR_NAME))
        self.store = WeatherStore(self.dir / "weather")
        self.site = Site(
            lat=float(hass.config.latitude),
            lon=float(hass.config.longitude),
            altitude_m=float(hass.config.elevation or 0),
        )
        self.tz = zoneinfo.ZoneInfo(hass.config.time_zone)
        self.history_days = int(
            entry.options.get(
                CONF_SOLAR_FORECASTER_HISTORY_DAYS,
                DEFAULT_SOLAR_FORECASTER_HISTORY_DAYS,
            )
        )
        self.arrays = self._arrays_from_subentries()
        self.trained: Trained | None = None
        # the last scoreboard from before a PV-string change ({"rows", "trained_at"}): shown,
        # labelled, until the retrained model has rows of its own (the old model is never used)
        self.previous_scoreboard: dict | None = None
        self.forecast: runner.Forecast | None = None
        # the weather strip (runner.weather_strip): from the downloaded weather alone
        self.weather: list[dict] = []
        # expected Wh per hour for Home Assistant's Energy dashboard (energy.py)
        self.wh_hours: dict[str, float] = {}
        self.today: dict[str, Any] = {}
        self.measured_today: list[dict[str, Any]] = []
        self.made_at: str | None = None
        self.yardsticks: dict[str, dict[str, float]] = {}  # {name: {date: kWh}}
        # its own forecast scored live: each day with its 21:00 "tomorrow" figure (kept the
        # evening before) and what the panels made, from the first night on
        self.live_rows: list[dict] = []
        # {name: {days ahead: [entity ids]}}: the card reads their live totals for the days table
        self.yardstick_entities: dict[str, dict[str, list[str]]] = {}
        self.status = Status(arrays=[self._array_view(a) for a in self.arrays])
        # whether the curtailment entity is a live signal: None until judged
        self._curtailment_live: bool | None = None
        self._unsubs: list = []
        self._busy = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # --- arrays -------------------------------------------------------------------------------
    def _arrays_from_subentries(self) -> list[Array]:
        out = []
        for sub in self.entry.subentries.values():
            if sub.subentry_type != SUBENTRY_TYPE_PV_STRING:
                continue
            entity = sub.data.get(CONF_PV_STRING_ENTITY)
            if not entity:
                continue
            tilt, azim = (
                sub.data.get(CONF_PV_STRING_TILT),
                sub.data.get(CONF_PV_STRING_AZIMUTH),
            )
            a = Array(
                key=entity,
                tilt=None if tilt in (None, "") else float(tilt),
                azimuth=None if azim in (None, "") else float(azim),
            )
            a.learned = {
                "label": sub.data.get(CONF_PV_STRING_LABEL) or sub.title,
                "owner_set": a.owner_set,
            }
            out.append(a)
        return out

    @staticmethod
    def _array_view(a: Array) -> dict[str, Any]:
        return {
            "entity_id": a.key,
            "label": a.learned.get("label"),
            "active": a.active,
            "kwp": a.kwp,
            "tilt": a.tilt,
            "azimuth": a.azimuth,
            "orientation": "set by you"
            if a.learned.get("owner_set")
            else ("learned" if a.kwp else "not learned yet"),
            "scattered_light_gain": a.diffuse_gain,
            # its inverter's output limit, learned from flat clear middays; None: never clips
            "inverter_limit_kw": a.learned.get("limit_kw"),
        }

    # --- lifecycle ----------------------------------------------------------------------------
    async def async_start(self) -> None:
        if not self.arrays:
            self.status.state, self.status.detail = (
                "no_arrays",
                "add a PV String for each array",
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_NO_ARRAYS,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_ARRAYS,
            )
            self._publish()
            return
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_NO_ARRAYS)
        await self._async_energy_watch()
        await self.hass.async_add_executor_job(self._load_saved)
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._tick_weather, dt.timedelta(hours=1)
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._tick_forecast, dt.timedelta(minutes=5)
            )
        )
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._tick_train, hour=3, minute=30, second=0
            )
        )
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._tick_snapshot, hour=YARDSTICK_HOUR, minute=0, second=0
            )
        )
        self._task = self.hass.async_create_background_task(
            self._async_bootstrap(), "nimbus solar forecaster start"
        )

    # --- the Energy dashboard -----------------------------------------------------------------
    async def _async_energy_watch(self) -> None:
        """Keep Nimbus on the chosen Energy solar source, now and whenever the Energy settings
        change (their screen lists only service-type integrations, so saving it drops Nimbus)."""
        try:
            from homeassistant.components.energy.data import async_get_manager

            manager = await async_get_manager(self.hass)
        except Exception as err:  # noqa: BLE001 -- no Energy integration: nothing to link
            _LOGGER.debug("Nimbus solar forecaster: no Energy settings (%s)", err)
            return
        if self._energy_wanted() is None:
            # #2737: "Not in the Energy dashboard" takes Nimbus off any source it was on; the
            # Energy screen never lists Nimbus, so nobody else can
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ENERGY_SOURCE_GONE)
            await self._async_energy_unlink(manager, keep=None)
            return
        manager.async_listen_updates(self._async_energy_link)

        def _forget() -> None:
            # Deliberate use of a private attribute. EnergyManager.async_listen_updates returns
            # no unsubscribe, and there is no public way to stop listening, so on unload we
            # remove our own callback from its list. If a future Home Assistant renames or
            # reshapes _update_listeners, this does not crash: the guard skips and one listener
            # stays behind until the next restart. Do not swap this for a "safer" call that
            # leaves the listener registered on every reload.
            listeners = getattr(manager, "_update_listeners", None)
            if isinstance(listeners, list) and self._async_energy_link in listeners:
                listeners.remove(self._async_energy_link)

        self._unsubs.append(_forget)
        await self._async_energy_link()

    def _energy_wanted(self) -> str | None:
        want = self.entry.options.get(CONF_SOLAR_FORECASTER_ENERGY_SOURCE)
        return None if not want or want == SOLAR_FORECASTER_ENERGY_NONE else want

    async def _async_energy_link(self) -> None:
        want = self._energy_wanted()
        if want is None:
            return
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(self.hass)
        sources = list((manager.data or {}).get("energy_sources", []))
        hit = next(
            (
                i
                for i, s in enumerate(sources)
                if s.get("type") == "solar" and s.get("stat_energy_from") == want
            ),
            None,
        )
        if hit is None:  # the source was removed from the Energy dashboard: say so
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_ENERGY_SOURCE_GONE,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_ENERGY_SOURCE_GONE,
                translation_placeholders={"source": want},
            )
            return
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ENERGY_SOURCE_GONE)
        ids = list(sources[hit].get("config_entry_solar_forecast") or [])
        if self.entry.entry_id not in ids:
            sources[hit] = {
                **sources[hit],
                "config_entry_solar_forecast": [*ids, self.entry.entry_id],
            }
            await manager.async_update({"energy_sources": sources})
        # #2737: a source chosen before keeps no stale Nimbus entry (the forecast would count twice)
        await self._async_energy_unlink(manager, keep=want)

    async def _async_energy_unlink(self, manager: Any, keep: str | None) -> None:
        """Take this entry off every solar source but `keep` (all of them when None). Another
        integration's forecast on the same source is left as it is."""
        sources = list((manager.data or {}).get("energy_sources", []))
        changed = False
        for i, src in enumerate(sources):
            if src.get("type") != "solar" or (
                keep is not None and src.get("stat_energy_from") == keep
            ):
                continue
            ids = list(src.get("config_entry_solar_forecast") or [])
            if self.entry.entry_id in ids:
                sources[i] = {
                    **src,
                    "config_entry_solar_forecast": [
                        x for x in ids if x != self.entry.entry_id
                    ],
                }
                changed = True
        if changed:
            await manager.async_update({"energy_sources": sources})

    @callback
    def async_stop(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def _wh_path(self) -> Path:
        return self.dir / "energy_hours.json"

    def _save_wh_hours(self, wh: dict[str, float]) -> None:
        """Today's hours as forecast, so the Energy dashboard keeps them through a restart."""
        if backup_pause.paused():
            return  # the next forecast saves them
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._wh_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(wh))
        tmp.replace(self._wh_path())

    def _load_saved(self) -> None:
        # the weather runs on hand, known from the store now rather than after the first weather
        # pass, which can take a while after a restart (Solar Lab read "weather: -" meanwhile)
        for source in sources.SPECS:
            runs = self.store.runs(source)
            if runs:
                self.status.weather_runs[source] = f"{runs[-1]:%Y-%m-%d %H}Z"
        try:
            self.wh_hours = json.loads(self._wh_path().read_text())
        except (OSError, ValueError):
            self.wh_hours = {}
        path = self.dir / "model.pkl"
        if not path.exists():
            return
        try:
            saved = pickle.loads(path.read_bytes())
        except Exception:  # noqa: BLE001 -- an unreadable model is retrained, never fatal
            _LOGGER.warning(
                "Nimbus solar forecaster: the saved model could not be read; it will retrain"
            )
            return
        if saved.get("arrays_key") != self._arrays_key():
            # the PV strings changed since: retrain from scratch, but keep the old scoreboard
            # on show until the new one is ready (blank looked broken to a tester, 1 Dec 2026)
            old = saved.get("trained")
            rows = (getattr(old, "report", None) or {}).get("rows", [])
            if rows:
                self.previous_scoreboard = {
                    "rows": rows,
                    "trained_at": saved.get("trained_at"),
                }
            return
        self.trained = saved["trained"]
        self.site.linke = saved.get("linke", self.site.linke)
        for a, learned in zip(self.arrays, saved.get("arrays", []), strict=False):
            a.kwp, a.diffuse_gain, a.active = (
                learned["kwp"],
                learned["diffuse_gain"],
                learned["active"],
            )
            if a.tilt is None:
                a.tilt, a.azimuth = learned["tilt"], learned["azimuth"]
            a.learned.update(
                {
                    k: v
                    for k, v in learned.get("learned", {}).items()
                    if k not in ("label", "owner_set")
                }
            )
        self.status.trained_at = saved.get("trained_at")
        self.status.score = saved.get("score", {})
        self.status.arrays = [self._array_view(a) for a in self.arrays]

    def _arrays_key(self) -> str:
        """The PV strings as configured (entity, and the owner's tilt and direction): a change retrains."""
        return json.dumps(
            [
                (
                    a.key,
                    a.tilt if a.learned.get("owner_set") else None,
                    a.azimuth if a.learned.get("owner_set") else None,
                )
                for a in self.arrays
            ]
        )

    def _save(self, trained: Trained) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "arrays_key": self._arrays_key(),
            "trained": trained,
            "linke": self.site.linke,
            "arrays": [
                {
                    "kwp": a.kwp,
                    "diffuse_gain": a.diffuse_gain,
                    "active": a.active,
                    "tilt": a.tilt,
                    "azimuth": a.azimuth,
                    "learned": a.learned,
                }
                for a in self.arrays
            ],
            "trained_at": self.status.trained_at,
            "score": self.status.score,
        }
        tmp = self.dir / "model.pkl.tmp"
        tmp.write_bytes(pickle.dumps(payload))
        tmp.replace(self.dir / "model.pkl")
        (self.dir / "report.json").write_text(
            json.dumps(trained.report, default=float, indent=1)
        )

    # --- the three jobs -----------------------------------------------------------------------
    async def _async_bootstrap(self) -> None:
        """At start: forecast with the saved model at once, then fetch until the history is in.
        With no model yet, it trains as soon as a week of history is in (so the first forecast
        comes in minutes, not after the whole history), keeps fetching, and trains again on the
        full history at the end."""
        await self._async_forecast()
        early = False
        for _ in range(self.history_days // 3 + 3):
            more = await self._async_weather()
            if (
                self.trained is None
                and self.status.history_days >= SOLAR_FORECASTER_MIN_TRAINING_DAYS
            ):
                await self._async_train()  # the first forecast, on the first week
                await self._async_yardsticks()
                await self._async_forecast()
                early = self.trained is not None
            if not more:
                break
            await asyncio.sleep(20)
        if (
            early  # trained on part of the history: again on all of it
            or self.trained is None
            or self._model_age() > dt.timedelta(days=1)
            # saved by an older release without a tier this one has (days 3-5's GFS-only tier):
            # learn it now rather than leave those days empty until the night's training
            or set(TIERS) - set(self.trained.tiers)
        ):
            await self._async_train()
        await self._async_yardsticks()
        await self._async_forecast()

    async def _async_yardsticks(self) -> None:
        """Each scored day's evening-before "tomorrow" total of every other solar forecast
        installed, from the recorder (a forecast the recorder does not keep stays empty)."""
        logged = await self.hass.async_add_executor_job(self._load_snapshots)
        self.live_rows = live_rows(logged)
        rows, _ = self._scoreboard_rows()
        everything = find_yardsticks(self.hass)
        self.yardstick_entities = {
            name: {str(k): v for k, v in days.items()}
            for name, days in everything.items()
        }
        found = {name: days[1] for name, days in everything.items() if 1 in days}
        if not rows or not found:
            self.yardsticks = {name: {} for name in everything}
            return
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states

        dates = [dt.date.fromisoformat(r["date"]) for r in rows]
        cut = {
            d: dt.datetime.combine(
                d - dt.timedelta(days=1), dt.time(YARDSTICK_HOUR), self.tz
            ).timestamp()
            for d in dates
        }
        start = dt_util.utc_from_timestamp(min(cut.values()) - 2 * 86400)
        end = dt_util.utc_from_timestamp(max(cut.values()) + 60)
        ids = [i for v in found.values() for i in v]

        def _read() -> dict[str, list[tuple[float, float]]]:
            states = get_significant_states(
                self.hass,
                start,
                end,
                ids,
                minimal_response=True,
                significant_changes_only=False,
            )
            out: dict[str, list[tuple[float, float]]] = {}
            for eid in ids:
                unit = (self.hass.states.get(eid) or None) and self.hass.states.get(
                    eid
                ).attributes.get("unit_of_measurement")
                scale = 0.001 if unit == "Wh" else 1.0
                pts = []
                for s in states.get(eid, []):
                    raw = s["state"] if isinstance(s, dict) else s.state
                    when = (
                        dt_util.parse_datetime(s["last_changed"]).timestamp()
                        if isinstance(s, dict)
                        else s.last_changed.timestamp()
                    )
                    try:
                        pts.append((when, float(raw) * scale))
                    except (TypeError, ValueError):
                        continue
                out[eid] = pts
            return out

        try:
            hist = await get_instance(self.hass).async_add_executor_job(_read)
        except Exception as err:  # noqa: BLE001 -- yardsticks are optional; the card shows dashes
            _LOGGER.debug("Nimbus solar forecaster: yardsticks not read (%s)", err)
            hist = {}
        out: dict[str, dict[str, float]] = {}
        for name, eids in found.items():
            per_day: dict[str, float] = {}
            for d in dates:
                vals = [value_at(hist.get(e, []), cut[d]) for e in eids]
                if vals and all(v is not None for v in vals):
                    per_day[d.isoformat()] = round(sum(vals), 1)
                elif name in logged.get(d.isoformat(), {}):  # its own 21:00 snapshot
                    per_day[d.isoformat()] = logged[d.isoformat()][name]
            out[name] = per_day
        self.yardsticks = out

    async def _tick_snapshot(self, _now) -> None:
        """At YARDSTICK_HOUR: each other solar forecast's "tomorrow" total, kept in the forecaster's
        own file, so the scoreboard can judge it even where the recorder does not keep its sensors
        (a recorder that excludes Solcast, say)."""
        await backup_pause.async_wait()
        found = find_yardsticks(self.hass)
        tomorrow = (dt_util.now(self.tz).date() + dt.timedelta(days=1)).isoformat()
        snap: dict[str, float] = {}
        for name, days in found.items():
            ids = days.get(1, [])
            vals = []
            for eid in ids:
                st = self.hass.states.get(eid)
                try:
                    unit = st.attributes.get("unit_of_measurement") if st else None
                    vals.append(float(st.state) * (0.001 if unit == "Wh" else 1.0))
                except (AttributeError, TypeError, ValueError):
                    vals.append(None)
            if ids and all(v is not None for v in vals):
                snap[name] = round(sum(vals), 1)
        own = next(
            (
                d
                for d in (self.forecast.days if self.forecast else [])
                if d["date"] == tomorrow
            ),
            None,
        )
        if own is not None:
            snap[OWN] = {k: own[k] for k in ("p10", "p50", "p90")}
        if snap:
            await self.hass.async_add_executor_job(self._save_snapshot, tomorrow, snap)
        today = dt_util.now(self.tz).date().isoformat()
        made = (
            self.today.get("made_so_far_kwh")
            if self.today.get("date") == today
            else None
        )
        if made is not None:  # by 21:00 the panels are done for the day
            await self.hass.async_add_executor_job(
                self._save_snapshot, today, {MEASURED: made}
            )
        await self._async_yardsticks()
        self._publish()

    def _snapshot_path(self) -> Path:
        return self.dir / "yardsticks.json"

    def _load_snapshots(self) -> dict[str, dict[str, float]]:
        try:
            return json.loads(self._snapshot_path().read_text())
        except (OSError, ValueError):
            return {}

    def _save_snapshot(self, day: str, snap: dict[str, float]) -> None:
        log = self._load_snapshots()
        log[day] = {
            **log.get(day, {}),
            **snap,
        }  # a later save adds to the day, never replaces it
        keep = sorted(log)[-90:]  # about three months
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._snapshot_path().with_suffix(".tmp")
        tmp.write_text(json.dumps({d: log[d] for d in keep}))
        tmp.replace(self._snapshot_path())

    async def _tick_weather(self, _now) -> None:
        await backup_pause.async_wait()
        await self._async_weather()

    async def _tick_forecast(self, _now) -> None:
        await self._async_forecast()

    async def _tick_train(self, _now) -> None:
        await backup_pause.async_wait()
        await self._async_train()
        await self._async_yardsticks()  # also picks up a forecaster installed since
        await self._async_forecast()

    def _model_age(self) -> dt.timedelta:
        if not self.status.trained_at:
            return dt.timedelta(days=365)
        return dt_util.utcnow() - dt.datetime.fromisoformat(self.status.trained_at)

    async def _async_weather(self) -> bool:
        """One weather pass. True while history is still being filled in."""
        async with self._busy:
            if (
                self.status.state in ("starting", "fetching_history")
                and self.trained is None
            ):
                self.status.state = "fetching_history"
            now = dt_util.utcnow()
            try:
                rep = await run_heavy(
                    self.hass,
                    runner.fetch_weather,
                    self.store,
                    self.site.lat,
                    self.site.lon,
                    now,
                    self.tz,
                    self.history_days,
                )
                if self.status.detail.startswith("weather not fetched"):
                    self.status.detail = ""  # the worker runs again
            except Exception as err:  # noqa: BLE001 -- the network is allowed to fail; the next pass retries
                _LOGGER.warning(
                    "Nimbus solar forecaster: weather fetch failed (%s); retrying next hour",
                    err,
                )
                rep = runner.FetchReport(failed={s: str(err) for s in sources.SPECS})
                if isinstance(
                    err, NoWorkerProcess
                ):  # said on the sensor and the card too
                    self.status.detail = f"weather not fetched: {err}"
            for s in sources.SPECS:
                runs = await self.hass.async_add_executor_job(self.store.runs, s)
                if runs:
                    self.status.weather_runs[s] = f"{runs[-1]:%Y-%m-%d %H}Z"
                if s in rep.failed:
                    self.status.weather_failing_since.setdefault(s, now.isoformat())
                else:
                    self.status.weather_failing_since.pop(s, None)
            failing = [
                s
                for s, since in self.status.weather_failing_since.items()
                if now - dt.datetime.fromisoformat(since) > FAILING_REPAIR_AFTER
            ]
            if len(failing) == len(sources.SPECS):
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    ISSUE_WEATHER_FAILING,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_WEATHER_FAILING,
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, ISSUE_WEATHER_FAILING)
            self.status.history_days = await self.hass.async_add_executor_job(
                self._history_days_in_store
            )
            self._publish()
            return rep.backfilled_days > 0

    def _history_days_in_store(self) -> int:
        today = dt_util.now(self.tz).date()
        return sum(
            1
            for back in range(1, self.history_days + 1)
            if all(
                self.store.has(
                    s, sources.evening_before_run(s, today - dt.timedelta(days=back))
                )
                for s in sources.SPECS
            )
        )

    async def _async_measured(
        self, start: dt.datetime, end: dt.datetime
    ) -> tuple[np.ndarray, dict]:
        """5-minute means (kW) per array on one grid: raw history for the recorder's last days,
        long-term hourly statistics spread by the clear-sky shape before that."""
        # recorder imports here, not at module level: the module stays importable where the recorder
        # is not (the stub test harness), and only a running forecaster needs them
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        t0, t1 = start.timestamp(), end.timestamp()
        raw_from = max(t0, (end - dt.timedelta(days=RAW_HISTORY_DAYS)).timestamp())
        grid = np.arange(np.floor(t0 / 300) * 300, t1, 300.0)
        ids = [a.key for a in self.arrays]
        for eid in ids:
            recording.note_read(self.hass, eid)

        def _raw() -> dict[str, list[tuple[float, float]]]:
            states = get_significant_states(
                self.hass,
                dt_util.utc_from_timestamp(raw_from),
                end,
                ids,
                minimal_response=False,
                significant_changes_only=False,
            )
            out: dict[str, list[tuple[float, float]]] = {}
            for eid in ids:
                pts = []
                for s in states.get(eid, []):
                    try:
                        v = float(s.state)
                    except (TypeError, ValueError):
                        pts.append((s.last_changed.timestamp(), math.nan))
                        continue
                    unit = s.attributes.get("unit_of_measurement")
                    if unit and is_power_unit(unit):
                        v = power_to_kw(v, unit)
                    if not math.isfinite(v) or abs(v) > MAX_SANE_POWER_KW:
                        continue
                    pts.append((s.last_changed.timestamp(), max(v, 0.0)))
                # nimbus-issues #63: a gap while the string was not recorded
                off = [
                    (a.timestamp(), b and b.timestamp())
                    for a, b in recording.spans(self.hass, eid)
                ]
                out[eid] = recording.leave_out(pts, off, raw_from, t1, mark=True)
            return out

        def _lts() -> dict[str, list[tuple[float, float]]]:
            if raw_from <= t0:
                return {}
            rows = statistics_during_period(
                self.hass,
                start,
                dt_util.utc_from_timestamp(raw_from),
                set(ids),
                "hour",
                None,
                {"mean"},
            )
            out: dict[str, list[tuple[float, float]]] = {}
            for eid, rs in rows.items():
                unit = (
                    self.hass.states.get(eid).attributes.get("unit_of_measurement")
                    if self.hass.states.get(eid)
                    else None
                )
                pts = []
                for r in rs:
                    m = r.get("mean")
                    if m is None or not math.isfinite(float(m)):
                        continue
                    v = (
                        power_to_kw(float(m), unit)
                        if unit and is_power_unit(unit)
                        else float(m)
                    )
                    st = r.get("start")
                    ts = (
                        st
                        if isinstance(st, int | float)
                        else (st.timestamp() if st is not None else None)
                    )
                    if ts is not None and abs(v) <= MAX_SANE_POWER_KW:
                        pts.append((float(ts), max(v, 0.0)))
                out[eid] = pts
            return out

        rec = get_instance(self.hass)
        raw = await rec.async_add_executor_job(_raw)
        lts = await rec.async_add_executor_job(_lts)
        # older than the recorder's days, a sensor without statistics has nothing to give: say which
        # (a tester's scoreboard stayed empty with five strings and ten days of raw history, 3 Dec 2026)
        self.status.no_statistics = runner.without_statistics(ids, lts, raw_from, t0)

        def _assemble() -> dict:
            out = {}
            for a in self.arrays:
                _, r5 = runner.measured_5min(raw.get(a.key, []), grid[0], t1)
                h5 = runner.hourly_to_5min(self.site, a, lts.get(a.key, []), grid)
                out[a.key] = np.where(np.isnan(r5), h5, r5)
            return out

        return grid, await self.hass.async_add_executor_job(_assemble)

    async def _async_curtailed(
        self, start: dt.datetime, end: dt.datetime
    ) -> list[tuple[float, bool]]:
        """The solar forecaster's measured curtailment signal (Settings, "Measured curtailment
        signal"), as its state changes
        [(utc seconds, on)] over [start, end): empty when none is set. Raw history only, so the
        recorder's last days; older training days are used as they are."""
        eid = self.entry.options.get(CONF_SOLAR_CURTAILMENT_SENSOR)
        if not eid:
            return []
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states

        recording.note_read(self.hass, eid)
        raw_from = max(start, end - dt.timedelta(days=RAW_HISTORY_DAYS))
        # Every raw row over up to 10 days (significant_changes_only=False): a limit sensor
        # changes every ~10 s while curtailing, so thousands of rows a day. Fine for the
        # nightly retrain; at start-up it is read once, in the recorder's executor (Mark).

        def _read() -> list[tuple[float, bool]]:
            states = get_significant_states(
                self.hass,
                raw_from,
                end,
                [eid],
                minimal_response=False,
                significant_changes_only=False,
            )
            # runner.curtailing: "on", or a numeric limit under 100 %; "off", "unavailable"
            # and "unknown" count as not curtailing (the output is then used as it is)
            return [
                (s.last_changed.timestamp(), runner.curtailing(s.state))
                for s in states.get(eid, [])
            ]

        try:
            return await get_instance(self.hass).async_add_executor_job(_read)
        except Exception as err:  # noqa: BLE001 -- without it, the output is used as it is
            _LOGGER.debug("Nimbus solar forecaster: curtailment not read (%s)", err)
            return []

    async def _async_live_curtailment(
        self, start: dt.datetime, end: dt.datetime, grid
    ) -> list[tuple[float, bool]]:
        """The curtailment changes over [start, end) when the entity is a live signal over
        `grid`, else none. The verdict is kept (the live correction uses it) and shown on the
        sensor as `curtailment`."""
        if not self.entry.options.get(CONF_SOLAR_CURTAILMENT_SENSOR):
            self._curtailment_live = False
            self.status.curtailment = ""
            return []
        points = await self._async_curtailed(start, end)
        why = await self.hass.async_add_executor_job(
            runner.curtailment_not_live, points, grid, self.site.lat, self.site.lon
        )
        self._curtailment_live = why is None
        if why is None:
            self.status.curtailment = "used"
            return points
        self.status.curtailment = f"ignored: {why}, so it is not a live signal"
        _LOGGER.info(
            "Nimbus solar forecaster: curtailment entity %s ignored (%s)",
            self.entry.options.get(CONF_SOLAR_CURTAILMENT_SENSOR),
            why,
        )
        return []

    async def _async_train(self) -> None:
        async with self._busy:
            if self.status.history_days < SOLAR_FORECASTER_MIN_TRAINING_DAYS:
                self.status.state = "learning"
                self.status.detail = f"{self.status.history_days} of {SOLAR_FORECASTER_MIN_TRAINING_DAYS} days of weather history so far"
                self._publish()
                return
            end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            start = end - dt.timedelta(days=self.history_days)
            # learn on copies: the 5-minute forecast keeps using the current ones meanwhile, and
            # a failed night leaves them untouched
            site_new, arrays_new = copy.deepcopy(self.site), copy.deepcopy(self.arrays)
            for a in arrays_new:  # a direction it learned is learned again each night
                if not a.learned.get("owner_set"):
                    a.tilt = a.azimuth = None
            try:
                grid, measured = await self._async_measured(start, end)
                curtailed = await self._async_live_curtailment(start, end, grid)
                trained, site_new, arrays_new = await run_heavy(
                    self.hass,
                    runner.train_job,
                    self.store,
                    site_new,
                    arrays_new,
                    grid,
                    measured,
                    self.tz,
                    curtailed,
                )
            except Exception as err:  # noqa: BLE001 -- keep the last model; say why on the sensor
                _LOGGER.warning(
                    "Nimbus solar forecaster: training failed (%s); keeping the last model",
                    err,
                )
                self.status.state = "error" if self.trained is None else "ready"
                self.status.detail = f"training failed: {err}"
                self._publish()
                return
            self.site, self.arrays, self.trained = site_new, arrays_new, trained
            if trained.report.get("rows"):
                self.previous_scoreboard = (
                    None  # the new scoreboard replaces the old one
                )
            self.status.trained_at = dt_util.utcnow().isoformat()
            rep = trained.report
            self.status.score = {
                k: rep.get(k)
                for k in (
                    "scored_days",
                    "daily_error_pct",
                    "p10_p90_cover",
                    "band_scale",
                    "day_p10_p90_cover",  # share of scored days whose total fell in its range
                    "day_band_scale",
                    "lead",  # what it learned 2-4 days ahead (factor, days scored, error)
                    "days",  # days with weather and measured output; the scoreboard needs:
                    "needed_days",
                )
            }
            self.status.arrays = [self._array_view(a) for a in self.arrays]
            await self.hass.async_add_executor_job(self._save, trained)
            self.status.state, self.status.detail = "ready", ""
            self._publish()

    async def _async_forecast(self) -> None:
        try:
            self.weather = await self.hass.async_add_executor_job(
                runner.weather_strip, self.store, self.site, dt_util.utcnow()
            )
        except Exception as err:  # noqa: BLE001 -- the last weather stays published
            _LOGGER.debug("Nimbus solar forecaster: weather strip not made (%s)", err)
        if self.trained is None:
            self._publish()
            return
        now = dt_util.utcnow()
        midnight = dt_util.start_of_local_day(dt_util.now(self.tz))
        try:
            # since local midnight: today's output so far for the card, and its last 30
            # minutes for the live correction
            t, measured = await self._async_measured(
                min(now - dt.timedelta(minutes=40), midnight), now
            )
            keys = [a.key for a in self.arrays if a.active]
            recent = None
            if keys:
                stack = np.array([measured[k] for k in keys])
                total = np.where(
                    np.isnan(stack).all(axis=0), np.nan, np.nansum(stack, axis=0)
                )
                if not np.isnan(total).all():
                    recent = (t, total)
            # minutes the inverters were held back show the limit, not the sky: they don't
            # correct the forecast (today's output so far still counts them)
            if (
                self._curtailment_live is None
            ):  # not judged yet: the recorder's last days
                since = now - dt.timedelta(days=RAW_HISTORY_DAYS)
                await self._async_live_curtailment(
                    since,
                    now,
                    np.arange(since.timestamp(), now.timestamp(), runner.SLOT_S),
                )
            curtailed = (
                await self._async_curtailed(now - dt.timedelta(minutes=40), now)
                if self._curtailment_live
                else []
            )
            fc = await self.hass.async_add_executor_job(
                functools.partial(
                    runner.forecast,
                    self.trained,
                    self.store,
                    self.site,
                    self.arrays,
                    now,
                    self.tz,
                    recent,
                    curtailed=curtailed,
                )
            )
        except Exception as err:  # noqa: BLE001 -- the last forecast stays published
            _LOGGER.warning("Nimbus solar forecaster: forecast failed (%s)", err)
            return
        self.forecast = fc
        self.made_at = now.isoformat()
        self.wh_hours = runner.wh_hours(fc.rows, self.wh_hours, midnight.timestamp())
        try:
            await self.hass.async_add_executor_job(self._save_wh_hours, self.wh_hours)
        except OSError as err:
            _LOGGER.debug("Nimbus solar forecaster: energy hours not saved (%s)", err)
        self._today(fc, recent, midnight.timestamp())
        if self.status.state not in ("error",):
            self.status.state = "ready" if fc.rows else "learning"
        uncovered = "no weather covers this hour yet: the power now is unknown"
        if fc.now_kw is None and fc.rows:
            self.status.detail = uncovered
        elif self.status.detail == uncovered:
            self.status.detail = ""
        self._publish()

    def _today(self, fc, recent, t_midnight: float) -> None:
        """Today on the card: what the panels made since midnight (15-minute means) and the
        day's total so far plus the forecast for the rest of it."""
        self.measured_today, made = [], None
        if recent is not None:
            t, kw = recent
            k = t >= t_midnight
            if k.any():
                made = float(np.nansum(kw[k]) / 12)
                q = np.floor(t[k] / 900) * 900
                for slot in np.unique(q):
                    v = kw[k][q == slot]
                    if np.isfinite(v).any():
                        self.measured_today.append(
                            {
                                "time": dt_util.utc_from_timestamp(slot).isoformat(),
                                "value": round(float(np.nanmean(v)), 3),
                            }
                        )
        rest = next((d for d in fc.days if d.get("partial")), None)
        if rest is None:
            self.today = {}
            return
        base = made or 0.0
        self.today = {
            "date": rest["date"],
            "made_so_far_kwh": None if made is None else round(made, 1),
            "rest_kwh": rest["p50"],
            # when the rest of today was worked out (this forecast run): the card shows it
            "worked_out_at": self.made_at,
            "p10": round(base + rest["p10"], 1),
            "p50": round(base + rest["p50"], 1),
            "p90": round(base + rest["p90"], 1),
            "clear": rest["clear"],
            # of the rest of today: p50 above adds what was made, clear does not
            "kt": rest.get("kt", 0.0),
            "model": rest["model"],
        }

    @callback
    def _publish(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATED.format(self.entry.entry_id))

    # --- what the sensor shows ----------------------------------------------------------------
    def _scoreboard_rows(self) -> tuple[list[dict], str | None]:
        """The scoreboard to show, and when it was trained if it is from before a PV-string change."""
        rows = self.trained.report.get("rows", []) if self.trained else []
        from_before = None
        if not rows and self.previous_scoreboard:
            rows = self.previous_scoreboard["rows"]
            from_before = self.previous_scoreboard.get("trained_at")
        scored = {r["date"] for r in rows}
        live = [r for r in self.live_rows if r["date"] not in scored]
        return sorted([*rows, *live], key=lambda r: r["date"]), from_before

    def attributes(self) -> dict[str, Any]:
        fc = self.forecast
        board, board_from_before = self._scoreboard_rows()
        return {
            "forecast": fc.rows if fc else [],
            "days": [d for d in fc.days if not d.get("partial")] if fc else [],
            "made_at": self.made_at,
            # the weather strip under the chart (sky picture, cloud %, rain mm/h, CAPE per 3 h)
            "weather": self.weather,
            # how far ahead the plan may use it (the rest is shown, not planned on)
            "plan_until": (
                dt_util.utc_from_timestamp(fc.plan_until).isoformat()
                if fc and fc.plan_until is not None
                else None
            ),
            "haze": round(
                float(self.site.linke), 2
            ),  # learned Linke turbidity of the sky
            "today": self.today,
            "measured_today": self.measured_today,
            # its own daily score: each scored day's forecast (made from the evening-before
            # weather, on weeks it was not trained on) against what the panels made
            "scoreboard": [
                {
                    **r,
                    "others": {
                        name: days.get(r["date"])
                        for name, days in self.yardsticks.items()
                    },
                }
                for r in board
            ],
            # set while the scoreboard shown is the one from before a PV-string change: when that
            # model was trained (the card labels it; the new model is still retraining)
            "scoreboard_from_before": board_from_before,
            # the other solar forecasts installed (yardsticks only, never inputs): their evening-
            # before totals are in the scoreboard rows, their live daily totals are these entities
            "yardsticks": self.yardstick_entities,
            "model": fc.tier if fc else None,
            "live_correction": fc.live_ratio if fc else None,
            "status": self.status.state,
            "status_detail": self.status.detail,
            "history_days": self.status.history_days,
            # PV sensors without long-term statistics (the card names them when the scoreboard is empty)
            "pv_without_statistics": self.status.no_statistics,
            "trained_at": self.status.trained_at,
            "score": self.status.score,
            "arrays": self.status.arrays,
            "weather_runs": self.status.weather_runs,
            "weather_failing_since": self.status.weather_failing_since,
            # the curtailment entity: "" (none set), "used", or "ignored: <why>"
            "curtailment": self.status.curtailment,
            "attribution": "; ".join(sp.attribution for sp in sources.SPECS.values()),
        }

    def state_kw(self) -> float | None:
        return None if self.forecast is None else self.forecast.now_kw


async def async_start(hass: HomeAssistant, entry) -> None:
    """Start the forecaster for this hub if it is switched on (and stop an old one)."""
    async_stop(entry.entry_id)
    if not enabled(dict(entry.options)):
        ir.async_delete_issue(hass, DOMAIN, ISSUE_NO_ARRAYS)
        ir.async_delete_issue(hass, DOMAIN, ISSUE_WEATHER_FAILING)
        return
    _listen_for_stop(hass)
    rt = SolarForecasterRuntime(hass, entry)
    _RUNTIMES[entry.entry_id] = rt
    await rt.async_start()


@callback
def async_stop(entry_id: str) -> None:
    rt = _RUNTIMES.pop(entry_id, None)
    if rt is not None:
        rt.async_stop()
    if not _RUNTIMES:
        shutdown_pool()  # the worker process goes with the last forecaster


def status_dict(entry_id: str) -> dict[str, Any] | None:
    rt = _RUNTIMES.get(entry_id)
    return None if rt is None else asdict(rt.status)
