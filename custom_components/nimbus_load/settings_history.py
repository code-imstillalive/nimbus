"""A dated history of every change to this hub's settings (nimbus issue #2656).

Mark Purcell's golden rules keep every tuning value in reviewed, dated changes. In
Nimbus the household tunes the Solver tab, the hub options and each part (load,
battery participant, ...) live, and nothing recorded what changed or when. This
module keeps that record.

Every settings edit reloads the hub (`__init__._async_update_listener`), so one
comparison at setup catches every change, whichever form, service or Solver-tab
number made it, and also a change made while Home Assistant was stopped: the
hub's options and each part's settings are compared with the snapshot saved last
time, each difference is appended as one dated line, and the new snapshot is
saved. The first run only saves the snapshot (there is nothing to compare with).

Shown in the diagnostics download (all of it) and on `sensor.nimbus_status`
(`settings_changes`, the latest few, not recorded). Bounded to `MAX_ENTRIES`.
Never raises into setup.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_ENTRIES = 500  # about a year of everyday tuning
RECENT_ON_STATUS = 10
MAX_VALUE_CHARS = 200

# entry_id -> the latest entries, newest last (read by sensor.nimbus_status)
_RECENT: dict[str, list[dict[str, Any]]] = {}


def _short(value: Any) -> Any:
    """The value as stored: unchanged when small, else a cut-down string."""
    try:
        text = json.dumps(value, default=str, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) <= MAX_VALUE_CHARS:
        return value if isinstance(value, (int, float, str, bool, type(None))) else text
    return text[: MAX_VALUE_CHARS - 3] + "..."


def snapshot(options: dict, subentries: dict) -> dict:
    """What is compared: the hub options and each part's title and settings."""
    return {
        "options": dict(options),
        "subentries": {
            sid: {
                "title": sub.get("title"),
                "type": sub.get("type"),
                "data": dict(sub.get("data") or {}),
            }
            for sid, sub in subentries.items()
        },
    }


def diff(old: dict | None, new: dict, when: str) -> list[dict[str, Any]]:
    """One line per changed, added or removed setting. `old` None = first run: none."""
    if old is None:
        return []
    out: list[dict[str, Any]] = []
    o_opt, n_opt = old.get("options") or {}, new.get("options") or {}
    for key in sorted(set(o_opt) | set(n_opt)):
        if o_opt.get(key) != n_opt.get(key):
            out.append(
                {
                    "time": when,
                    "part": "hub",
                    "key": key,
                    "old": _short(o_opt.get(key)),
                    "new": _short(n_opt.get(key)),
                }
            )
    o_sub, n_sub = old.get("subentries") or {}, new.get("subentries") or {}
    for sid in sorted(set(o_sub) | set(n_sub)):
        before, after = o_sub.get(sid), n_sub.get(sid)
        name = (after or before or {}).get("title") or sid
        if before is None:
            out.append(
                {
                    "time": when,
                    "part": name,
                    "key": "(added)",
                    "old": None,
                    "new": (after or {}).get("type"),
                }
            )
            continue
        if after is None:
            out.append(
                {
                    "time": when,
                    "part": name,
                    "key": "(removed)",
                    "old": before.get("type"),
                    "new": None,
                }
            )
            continue
        if before.get("title") != after.get("title"):
            out.append(
                {
                    "time": when,
                    "part": name,
                    "key": "(name)",
                    "old": before.get("title"),
                    "new": after.get("title"),
                }
            )
        bd, ad = before.get("data") or {}, after.get("data") or {}
        for key in sorted(set(bd) | set(ad)):
            if bd.get(key) != ad.get(key):
                out.append(
                    {
                        "time": when,
                        "part": name,
                        "key": key,
                        "old": _short(bd.get(key)),
                        "new": _short(ad.get(key)),
                    }
                )
    return out


def recent(entry_id: str) -> list[dict[str, Any]]:
    """The latest changes for the status sensor, newest last."""
    return list(_RECENT.get(entry_id, []))


def _store(hass, entry_id: str):
    from homeassistant.helpers.storage import Store

    return Store(hass, STORAGE_VERSION, f"nimbus_load.settings_history.{entry_id}")


def _entry_snapshot(entry) -> dict:
    subs = {
        sid: {"title": sub.title, "type": sub.subentry_type, "data": dict(sub.data)}
        for sid, sub in (getattr(entry, "subentries", None) or {}).items()
    }
    return snapshot(dict(entry.options), subs)


async def async_load(hass, entry_id: str) -> list[dict[str, Any]]:
    """The whole history (for diagnostics), newest last. Empty on any fault."""
    try:
        data = await _store(hass, entry_id).async_load() or {}
        return list(data.get("history") or [])
    except Exception:  # noqa: BLE001 -- a diagnostics download must never fail on this
        return []


async def async_record(hass, entry) -> int:
    """Compare the settings with the last snapshot, append the differences, save.
    Returns how many lines were added. Never raises."""
    try:
        store = _store(hass, entry.entry_id)
        data = await store.async_load() or {}
        history = list(data.get("history") or [])
        new = _entry_snapshot(entry)
        when = datetime.now(UTC).isoformat(timespec="seconds")
        added = diff(data.get("snapshot"), new, when)
        history = (history + added)[-MAX_ENTRIES:]
        await store.async_save({"snapshot": new, "history": history})
        _RECENT[entry.entry_id] = history[-RECENT_ON_STATUS:]
        if added:
            _LOGGER.info("Nimbus: %d setting(s) changed (settings history)", len(added))
        return len(added)
    except Exception:  # the history must never stop setup
        _LOGGER.exception("Nimbus: the settings history was not updated")
        return 0


def _entry_id_from_store_key(store_key: str) -> str | None:
    """`nimbus_load_<entry_id>_<what>` (the Solver-tab stores' own naming)."""
    m = re.match(r"^nimbus_load_([A-Za-z0-9]+)_", store_key or "")
    return m.group(1) if m else None


async def async_note(hass, store_key: str, key: str, old: Any, new: Any) -> None:
    """One Solver-tab change, recorded when its value is saved (nimbus #2656).

    Solver-tab numbers, selects, switches and times save to their own stores
    without a reload, so the setup-time comparison above never sees them. Called
    from those stores' write paths with the value that was there before; only a
    real change of an existing value is recorded (a first value, or a restore that
    writes back the same value, is not). Never raises."""
    if old is None or old == new:
        return
    entry_id = _entry_id_from_store_key(store_key)
    if entry_id is None:
        return
    try:
        store = _store(hass, entry_id)
        data = await store.async_load() or {}
        history = list(data.get("history") or [])
        history.append(
            {
                "time": datetime.now(UTC).isoformat(timespec="seconds"),
                "part": "Solver tab",
                "key": key,
                "old": _short(old),
                "new": _short(new),
            }
        )
        history = history[-MAX_ENTRIES:]
        data["history"] = history
        await store.async_save(data)
        _RECENT[entry_id] = history[-RECENT_ON_STATUS:]
    except Exception:  # never let the history stop a setting being saved
        _LOGGER.exception(
            "Nimbus: a Solver-tab change was not added to the settings history"
        )
