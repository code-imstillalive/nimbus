"""The last good temperature forecast per weather entity, kept on disk so it
outlives a Home Assistant restart (Forgejo nimbus-issues #33, Mark Purcell).

#269 and #2442 keep the last good forecast in `hass.data`, which outlives an
entry reload but not a restart. On 11 Dec 2026 a weather provider was down for
about 50 hours; a restart in the middle emptied the cache, though roughly four
days of the provider's last forecast were still ahead. From then on the
temperature feature trained as dead weight until the provider came back.

This keeps the same per-entity forecast in one Home Assistant `Store`:

* **Written only after a non-empty fetch,** coalesced (`async_delay_save`), so
  every load reading the same entity costs one small write, not one each.
* **Read once, when a fetch comes back empty and memory has nothing for that
  entity.** The caller's future-only trim still applies, so stale hours are
  never served.
* **Never raises.** A record-keeper must not cost a forecast.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION = 1
_STORE_KEY = f"{DOMAIN}_temp_forecast_cache"
# Seconds a write waits for other loads' fetches to land in the same save.
_SAVE_DELAY_SECONDS = 60
_LOADED = "temp_forecast_cache_loaded"
_STORE = "temp_forecast_cache_store"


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


def _serialise(cache: dict[str, list[tuple[datetime, float]]]) -> dict[str, Any]:
    return {
        entity_id: [[ts.isoformat(), temp] for ts, temp in pairs]
        for entity_id, pairs in cache.items()
        if pairs
    }


def schedule_save(
    hass: HomeAssistant, cache: dict[str, list[tuple[datetime, float]]]
) -> None:
    """Ask for the cache to be written, coalesced with other loads' fetches."""
    try:
        domain_data = _domain_data(hass)
        if domain_data is None:
            return
        _store(hass, domain_data).async_delay_save(
            lambda: _serialise(cache), _SAVE_DELAY_SECONDS
        )
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: temperature forecast cache save skipped", exc_info=True)


async def async_load_into(
    hass: HomeAssistant, cache: dict[str, list[tuple[datetime, float]]]
) -> None:
    """Fill the in-memory cache from disk, once per Home Assistant start.
    Entities already in memory are left alone."""
    try:
        domain_data = _domain_data(hass)
        if domain_data is None or domain_data.get(_LOADED):
            return
        domain_data[_LOADED] = True
        stored = await _store(hass, domain_data).async_load()
        if not isinstance(stored, dict):
            return
        for entity_id, rows in stored.items():
            if entity_id in cache or not isinstance(rows, list):
                continue
            pairs: list[tuple[datetime, float]] = []
            for row in rows:
                try:
                    ts = dt_util.parse_datetime(row[0])
                    temp = float(row[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if isinstance(ts, datetime):
                    pairs.append((ts, temp))
            if pairs:
                cache[entity_id] = sorted(pairs, key=lambda p: p[0])
    except Exception:  # a record-keeper must not cost a forecast
        _LOGGER.debug("Nimbus: temperature forecast cache load skipped", exc_info=True)
