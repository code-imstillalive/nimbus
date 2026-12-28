"""Whether Home Assistant is packing a backup now (set by backup.py).

While it is, Nimbus neither deletes a file nor writes one through a temporary
name: a file that is listed and then gone fails the whole backup.
"""

from __future__ import annotations

import asyncio
import time

#: For a backup whose end was never announced.
PAUSE_MAX_S = 3 * 3600.0
_paused_at: float | None = None


def pause() -> None:
    global _paused_at
    _paused_at = time.monotonic()


def resume() -> None:
    global _paused_at
    _paused_at = None


def paused() -> bool:
    return _paused_at is not None and time.monotonic() - _paused_at < PAUSE_MAX_S


async def async_wait() -> None:
    """Until no backup is being packed."""
    while paused():
        await asyncio.sleep(15)
