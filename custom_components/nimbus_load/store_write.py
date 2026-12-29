"""Change one key of a Store that several entities share (26 Dec 2026).

Each writer reads the file, changes its own key and saves the whole file, so
two at the same moment lost one of the changes: two block times edited one
after the other, or a car's departure time and required charge, which both
save when Home Assistant starts. One lock per file, whichever platform's
`Store` object writes it, makes them take turns.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

_LOCKS: dict[str, asyncio.Lock] = {}


async def async_put(store: Any, key: str, value: Any) -> Any:
    """Set `key` to `value` in `store` and save; returns what was there before
    (None when nothing was).

    A file that can't be read just now is left alone, and None comes back:
    saving then would put this one key in place of every other saved setting.
    A corrupt file never gets here (Home Assistant sets it aside and loads
    nothing), so the error is a passing one. The value still applies; it is
    saved with the next change."""
    lock = _LOCKS.setdefault(str(getattr(store, "key", id(store))), asyncio.Lock())
    async with lock:
        try:
            data = await store.async_load() or {}
        except Exception:  # never break the setting itself
            _LOGGER.warning(
                "Nimbus could not read its saved settings, so the new value of "
                "%s applies but is not saved yet",
                key,
                exc_info=True,
            )
            return None
        before = data.get(key)
        data[key] = value
        await store.async_save(data)
    return before
