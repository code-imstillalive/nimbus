"""Change one key of a Store that several entities share (26 Dec 2026).

Each writer reads the file, changes its own key and saves the whole file, so
two at the same moment lost one of the changes: two block times edited one
after the other, or a car's departure time and required charge, which both
save when Home Assistant starts. One lock per file, whichever platform's
`Store` object writes it, makes them take turns.
"""

from __future__ import annotations

import asyncio
from typing import Any

_LOCKS: dict[str, asyncio.Lock] = {}


async def async_put(store: Any, key: str, value: Any) -> Any:
    """Set `key` to `value` in `store` and save; returns what was there before
    (None when nothing was, or the file could not be read)."""
    lock = _LOCKS.setdefault(str(getattr(store, "key", id(store))), asyncio.Lock())
    async with lock:
        try:
            data = await store.async_load() or {}
        except Exception:  # noqa: BLE001 -- a durability backstop: write anyway
            data = {}
        before = data.get(key)
        data[key] = value
        await store.async_save(data)
    return before
