"""The last finished forecast per load, kept so a restart, a reload or one
failed calculation doesn't drop what Nimbus has learned.

A load's forecast is the model's, adjusted twice: by the pattern learner
(`ml/pattern.py`) and by the away profile (`ml/occupancy.py`). Both are built
from weeks of history, read in the background after every start. For those few
minutes the model's bare forecast was planned on, so a restart could take 40 %
off a busy house's night, or forget a trip, and put it back minutes later.

So the last finished forecast is held until both are there again:

* **The finished forecast, not the changes made to it,** so it covers every
  step after the model with one mechanism.
* **By clock time, not by position.** Each value belongs to a quarter hour of
  the day, and time has moved on since it was worked out. A step past its end
  takes the value a day earlier.
* **For as long as the household chose** (`select.nimbus_forecast_hold_time`, 10
  minutes to 6 hours). Past that the model's own forecast is used.
* **For the same sensor only.** A load given another sensor starts clean.
* **In memory** (`hass.data`, which outlives a reload) **and on disk** (one Home
  Assistant `Store` for all loads, written once after each round).
* **Never raises.** A record-keeper must not cost a forecast.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    CONF_FORECAST_HOLD_TIME,
    DEFAULT_FORECAST_HOLD_TIME,
    DOMAIN,
    FORECAST_HOLD_TIMES,
)

_LOGGER = logging.getLogger(__name__)

STEP = timedelta(minutes=15)
_DAY = 96  # steps

_STORE_VERSION = 1
_STORE_KEY = f"{DOMAIN}_forecast_hold"
# Seconds a write waits, so every load's forecast lands in the same save.
_SAVE_DELAY_SECONDS = 60
_HELD = "forecast_hold"
_LOADED = "forecast_hold_loaded"
_STORE = "forecast_hold_store"


def _domain_data(hass: HomeAssistant) -> dict[str, Any] | None:
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return None
    return data.setdefault(DOMAIN, {})


def _store(hass: HomeAssistant, domain_data: dict[str, Any]) -> Any:
    store = domain_data.get(_STORE)
    if store is None:
        from homeassistant.helpers.storage import Store

        store = Store(hass, _STORE_VERSION, _STORE_KEY)
        domain_data[_STORE] = store
    return store


def limit(hass: HomeAssistant) -> timedelta:
    """How long the household lets a forecast be held. The default until its
    setting is there, which just after a start it may not be."""
    states = getattr(hass, "states", None)
    state = states.get(f"select.nimbus_{CONF_FORECAST_HOLD_TIME}") if states else None
    minutes = FORECAST_HOLD_TIMES.get(getattr(state, "state", None) or "")
    return timedelta(minutes=minutes or FORECAST_HOLD_TIMES[DEFAULT_FORECAST_HOLD_TIME])


def keep(
    hass: HomeAssistant,
    load_id: str,
    sensor: str,
    made: datetime,
    first: datetime,
    values: list[float],
) -> None:
    """Remember a finished forecast: made at `made`, `values[i]` (kW) for the
    quarter hour `first + i * 15 min`."""
    try:
        domain_data = _domain_data(hass)
        if domain_data is None or not values:
            return
        held = domain_data.setdefault(_HELD, {})
        held[load_id] = {
            "sensor": sensor,
            "made": made.isoformat(),
            "first": first.isoformat(),
            "values": [round(float(v), 3) for v in values],
        }
        _store(hass, domain_data).async_delay_save(
            lambda: dict(held), _SAVE_DELAY_SECONDS
        )
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: forecast not kept", exc_info=True)


async def async_held(
    hass: HomeAssistant,
    load_id: str,
    sensor: str,
    timestamps: list[datetime],
    now: datetime,
) -> tuple[list[float], datetime] | None:
    """The held forecast at each of `timestamps` and when it was made, or None
    when there is nothing usable."""
    try:
        domain_data = _domain_data(hass)
        if domain_data is None:
            return None
        held = domain_data.setdefault(_HELD, {})
        if load_id not in held and not domain_data.get(_LOADED):
            domain_data[_LOADED] = True
            stored = await _store(hass, domain_data).async_load()
            if isinstance(stored, dict):
                # One made since the start is newer than the file's.
                for key, value in stored.items():
                    held.setdefault(key, value)
        row = held.get(load_id)
        if row is None or row["sensor"] != sensor:
            return None
        made = datetime.fromisoformat(row["made"])
        first = datetime.fromisoformat(row["first"])
        values = [float(v) for v in row["values"]]
        if not values:
            return None
        if not all(math.isfinite(v) for v in values):
            return None
        # Kept once a quarter hour, so the time runs from that quarter's end.
        if not timedelta(0) <= now - made < limit(hass) + STEP:
            return None
        last = len(values) - 1

        def at(t: datetime) -> float:
            i = (t - first) // STEP
            while i > last and i >= _DAY:
                i -= _DAY
            return values[min(max(i, 0), last)]

        return [at(t) for t in timestamps], made
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: held forecast not usable", exc_info=True)
        return None
