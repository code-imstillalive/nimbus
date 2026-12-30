"""History switched off for a sensor is a gap, not a held reading.

Home Assistant's recorder can leave a sensor out (its `include` / `exclude`
settings). Nimbus reads a value held between two recorder rows as real, which is
right for a sensor that only reports its changes (#1556), so a sensor left out for
three days was learned as three flat days, and nothing said so (Forgejo
nimbus-issues #63; option 2 chosen by Mark Purcell).

This keeps two things:

* `not_recorded()`: the sensors whose history Nimbus has read since it started and
  that are not being recorded now, for a Repair. Each reader calls `note_read()`,
  so there is no list of settings to keep by hand, and a sensor Nimbus only reads
  live is never reported.
* `spans()`: when each such sensor was not recorded, kept on disk, so the time is
  still left out of learning after recording is switched back on.

The recorder reads its settings only when Home Assistant starts, so a sensor is
recorded, or not, for a whole run: a span starts and ends at the start of a run.
Time from before this was installed is not known and not guessed at.

Nothing here raises: a sensor whose recording can't be told counts as recorded.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Any

try:
    from .const import DOMAIN
except ImportError:  # pragma: no cover - standalone/cron path
    from const import DOMAIN  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = "nimbus_load.not_recorded"
_KEY = "recording"
# Longer than the longest training window (365 days): older spans say nothing.
KEEP = timedelta(days=400)

Span = tuple[datetime, datetime | None]  # (from, until); until None = still off


def _state(hass: Any) -> dict[str, Any] | None:
    data = getattr(hass, "data", None)
    domain = data.get(DOMAIN) if isinstance(data, dict) else None
    state = domain.get(_KEY) if isinstance(domain, dict) else None
    return state if isinstance(state, dict) else None


def is_recorded(hass: Any, entity_id: str) -> bool:
    """Whether Home Assistant's recorder keeps this entity. True when unsure."""
    try:
        from homeassistant.components.recorder import get_instance

        keep = getattr(get_instance(hass), "entity_filter", None)
        return keep is None or bool(keep(entity_id))
    except Exception:  # noqa: BLE001 -- unsure: say nothing, mark nothing
        return True


def _run_started(hass: Any) -> datetime:
    """When this run of the recorder started, else now."""
    now = datetime.now(UTC)
    try:
        from homeassistant.components.recorder import get_instance

        start = get_instance(hass).recorder_runs_manager.recording_start
        return min(start.astimezone(UTC), now)
    except Exception:  # noqa: BLE001
        return now


def _store(hass: Any) -> Any:
    from homeassistant.helpers.storage import Store

    return Store(hass, STORAGE_VERSION, STORAGE_KEY)


def _dump(off: dict[str, list[Span]]) -> dict[str, Any]:
    return {
        "off": {
            entity_id: [[a.isoformat(), b.isoformat() if b else None] for a, b in rows]
            for entity_id, rows in sorted(off.items())
        }
    }


def _load(data: Any) -> dict[str, list[Span]]:
    out: dict[str, list[Span]] = {}
    for entity_id, rows in ((data or {}).get("off") or {}).items():
        for a, b in rows:
            out.setdefault(entity_id, []).append(
                (
                    datetime.fromisoformat(a),
                    datetime.fromisoformat(b) if b else None,
                )
            )
    return out


def _closed(
    off: dict[str, list[Span]], recorded: Any, run_started: datetime, now: datetime
) -> dict[str, list[Span]]:
    """`off` with every open span ended at this run's start when its sensor is
    recorded again, and spans too old to matter dropped. Pure."""
    out: dict[str, list[Span]] = {}
    for entity_id, rows in off.items():
        kept = []
        for a, b in rows:
            if b is None and recorded(entity_id):
                b = run_started
            if b is None or (b > a and b > now - KEEP):
                kept.append((a, b))
        if kept:
            out[entity_id] = kept
    return out


async def async_setup(hass: Any) -> None:
    """Read the kept spans, end those that are over. Before any history is read.
    A settings change sets the hub up again: the sensors read start from none, so
    one no longer chosen is no longer reported."""
    try:
        domain = hass.data.setdefault(DOMAIN, {})
        known = _state(hass)
        store = known["store"] if known else _store(hass)
        before = known["off"] if known else _load(await store.async_load())
        off = _closed(
            before,
            lambda entity_id: is_recorded(hass, entity_id),
            _run_started(hass),
            datetime.now(UTC),
        )
        domain[_KEY] = {"off": off, "read": {}, "store": store}
        if off != before:
            store.async_delay_save(lambda: _dump(off), 1)
    except Exception:  # never stops setup
        _LOGGER.exception("Nimbus: could not read when sensors were not recorded")


def note_read(hass: Any, entity_id: str) -> None:
    """Nimbus is about to read this sensor's history. Any thread."""
    state = _state(hass)
    if state is None or entity_id in state["read"]:
        return
    recorded = is_recorded(hass, entity_id)
    state["read"][entity_id] = recorded
    if recorded:
        return
    off = state["off"]
    rows = off.get(entity_id, [])
    if rows and rows[-1][1] is None:
        return
    # A new list, so a reader on another thread never sees one change under it.
    off[entity_id] = [*rows, (_run_started(hass), None)]
    try:
        hass.loop.call_soon_threadsafe(
            state["store"].async_delay_save, lambda: _dump(off), 1
        )
    except Exception:
        _LOGGER.debug("Nimbus: %s not kept as not recorded", entity_id, exc_info=True)


def not_recorded(hass: Any) -> list[str]:
    """The sensors read since the hub was set up that are not being recorded and
    exist: one that is gone has its own Repair."""
    state = _state(hass)
    if state is None:
        return []
    return sorted(
        entity_id
        for entity_id, recorded in list(state["read"].items())
        if not recorded and hass.states.get(entity_id) is not None
    )


def spans(hass: Any, entity_id: str) -> list[Span]:
    """When this sensor was not recorded, oldest first."""
    state = _state(hass)
    return list(state["off"].get(entity_id, ())) if state else []


def leave_out(
    events: list[tuple[datetime, float]],
    off: list[Span],
    start: datetime,
    end: datetime,
    *,
    mark: bool,
) -> list[tuple[datetime, float]]:
    """`events` without the time in `off`. A reading there is only the last one
    held. With `mark` each span starts with a NaN, the gap marker training and the
    pattern learner leave out. Pure."""
    for a, b in off:
        if a >= end or (b is not None and b <= start):
            continue
        events = [e for e in events if e[0] < a or (b is not None and e[0] >= b)]
        if mark:
            events.append((max(a, start), math.nan))
            events.sort(key=lambda e: e[0])
    return events
