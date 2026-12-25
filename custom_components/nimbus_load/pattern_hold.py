"""The pattern learner's last forecast per load, kept so a restart, a reload
or one failed calculation doesn't drop it.

The learner (`ml/pattern.py`) needs its 60 days of history before it can adjust
a forecast, and reads them in the background after every start. For those few
minutes the model's own forecast was planned on instead, so after a restart the
night's house forecast could fall by 40 % and come back minutes later.

So the last adjusted forecast is held until the learner is ready again:

* **The forecast itself, not the change it made.** Right after a start the
  model's own forecast can be well off too (seen on a test box: 78 kWh for the
  day, 55 two minutes later), so the same change on top of it is just as wrong.
* **By clock time, not by position.** Each value belongs to a quarter hour of
  the day, and time has moved on since it was worked out. A step past its end
  takes the value a day earlier.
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
_DAY = 96  # steps
#: How long a forecast is held.
MAX_AGE = timedelta(hours=6)

_STORE_VERSION = 1
_STORE_KEY = f"{DOMAIN}_pattern_hold"
# Seconds a write waits, so every load's forecast lands in the same save.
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
    values: list[float],
) -> None:
    """Remember an adjusted forecast: made at `made`, `values[i]` (kW) for the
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
        _LOGGER.debug("Nimbus: learner forecast not kept", exc_info=True)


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
        if not timedelta(0) <= now - made <= MAX_AGE:
            return None
        last = len(values) - 1

        def at(t: datetime) -> float:
            i = (t - first) // STEP
            while i > last and i >= _DAY:
                i -= _DAY
            return values[min(max(i, 0), last)]

        return [at(t) for t in timestamps], made
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: held learner forecast not usable", exc_info=True)
        return None
