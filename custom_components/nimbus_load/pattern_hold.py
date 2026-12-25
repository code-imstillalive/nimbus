"""The pattern learner's last adjustment per load, kept so a restart, a reload
or one failed calculation doesn't drop it.

The learner (`ml/pattern.py`) needs its 60 days of history before it can adjust
a forecast, and reads them in the background after every start. For those few
minutes the model's own forecast was planned on instead, so after a restart the
night's house forecast could fall by 40 % and come back minutes later.

So the last adjustment is held until the learner is ready again:

* **By clock time, not by position.** Each step's change belongs to a quarter
  hour of the day, and the forecast has moved on since it was worked out.
* **For six hours at most.** Past that the model's own forecast is used.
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

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP = timedelta(minutes=15)
#: How long an adjustment is held.
MAX_AGE = timedelta(hours=6)

_STORE_VERSION = 1
_STORE_KEY = f"{DOMAIN}_pattern_hold"
# Seconds a write waits, so every load's adjustment lands in the same save.
_SAVE_DELAY_SECONDS = 60
_HELD = "pattern_hold"
_LOADED = "pattern_hold_loaded"
_STORE = "pattern_hold_store"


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


def keep(
    hass: HomeAssistant,
    load_id: str,
    sensor: str,
    made: datetime,
    first: datetime,
    deltas: list[float],
) -> None:
    """Remember an adjustment: made at `made`, `deltas[i]` for the quarter hour
    `first + i * 15 min`."""
    try:
        domain_data = _domain_data(hass)
        if domain_data is None or not deltas:
            return
        held = domain_data.setdefault(_HELD, {})
        held[load_id] = {
            "sensor": sensor,
            "made": made.isoformat(),
            "first": first.isoformat(),
            "deltas": [round(float(d), 3) for d in deltas],
        }
        _store(hass, domain_data).async_delay_save(
            lambda: dict(held), _SAVE_DELAY_SECONDS
        )
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: learner adjustment not kept", exc_info=True)


async def async_held(
    hass: HomeAssistant,
    load_id: str,
    sensor: str,
    timestamps: list[datetime],
    now: datetime,
) -> tuple[list[float], datetime] | None:
    """The held change for each of `timestamps` and when it was made, or None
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
        deltas = [float(d) for d in row["deltas"]]
        if not deltas:
            return None
        if not all(math.isfinite(d) for d in deltas):
            return None
        if not timedelta(0) <= now - made <= MAX_AGE:
            return None
        last = len(deltas) - 1
        return [
            deltas[min(max((t - first) // STEP, 0), last)] for t in timestamps
        ], made
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: held learner adjustment not usable", exc_info=True)
        return None
