"""Re-plan when a battery participant's availability changes (#2659).

A car plugging in or out changes what the plan may use, but until now the
plan learned of it only at the next regular solve, up to five minutes later.
This watches every Battery Participant's own availability entity (and, since
#2652, its session, second-charger and return-time entities) and runs one
solve shortly after one changes.

What counts as a change is the entity's meaning, not its text: a charger
status going from "Connected" to "Charging", both listed as available,
changes nothing the plan reads, so it triggers nothing. A burst that ends
where it began (a car's integration dropping out for a second) triggers
nothing either.

Two bounds keep a restless entity from starting a run of solves: changes
within `DEBOUNCE_S` of each other make one solve, and two of these solves
start at least `MIN_GAP_S` apart. A solve already running is not doubled: it
is asked for one follow-up, as any other trigger does.

Nothing to set: a participant with no availability entity is not watched, and
an install with no participants registers no listener.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event

from . import availability, solver_runtime
from .const import SUBENTRY_TYPE_BATTERY_PARTICIPANT
from .solver_inputs.ev_availability import WATCHED_ENTITY_KEYS

_LOGGER = logging.getLogger(__name__)

#: Changes this close together make one solve. A plug-in is several state
#: changes over a few seconds (cable, handshake, status).
DEBOUNCE_S: float = 10.0

#: The least time between the starts of two solves this watcher runs.
MIN_GAP_S: float = 60.0

TRIGGER_SOURCE = "participant_availability"

#: What a watched entity's state means to the plan: one reader per use of the
#: entity. Equal meanings before and after a burst mean nothing changed.
Readers = Mapping[str, tuple[Callable[[object], object], ...]]

# Listener unsub by entry_id; popped before it is called, as the unsub Home
# Assistant returns raises when called twice (#337).
_unsub: dict[str, Callable[[], None]] = {}
_unload_hooked: set[str] = set()


def _availability_reader(states: frozenset[str]) -> Callable[[object], object]:
    return lambda state: availability.is_available(state, states)


def _as_is(state: object) -> object:
    return state


def watched(entry: Any) -> dict[str, tuple[Callable[[object], object], ...]]:
    """Each participant's entities that decide when the plan may use it, with
    how each one's state is read: its availability entity and, since #2652,
    its session and second-charger entities (read against their own listed
    states) and its "return by" and "stays until" times (any new value
    counts). Two participants may share one entity and list different
    states."""
    readers: dict[str, list[Callable[[object], object]]] = {}
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_TYPE_BATTERY_PARTICIPANT:
            continue
        data = subentry.data
        for entity_key, states_key in WATCHED_ENTITY_KEYS:
            entity_id = data.get(entity_key)
            if not isinstance(entity_id, str) or not entity_id:
                continue
            reader: Callable[[object], object] = _as_is
            if states_key is not None:
                reader = _availability_reader(
                    availability.available_states(entity_id, data.get(states_key))
                )
            readers.setdefault(entity_id, []).append(reader)
    return {entity_id: tuple(found) for entity_id, found in readers.items()}


def _meaning(readers: Readers, entity_id: str, state: object) -> tuple[object, ...]:
    text = getattr(state, "state", None)
    return tuple(read(text) for read in readers.get(entity_id, ()))


def _stop(entry_id: str) -> None:
    unsub = _unsub.pop(entry_id, None)
    if unsub is not None:
        unsub()


def cancel(entry_id: str) -> None:
    """Stop watching for one entry, and drop a solve still waiting to run.
    Safe to call twice."""
    _unload_hooked.discard(entry_id)
    _stop(entry_id)


def configure(
    hass: HomeAssistant,
    entry: Any,
    *,
    debounce_s: float = DEBOUNCE_S,
    min_gap_s: float = MIN_GAP_S,
) -> None:
    """(Re)register the listener for this entry's participants. Run at
    setup: adding, editing or removing a participant reloads the hub, so the
    watched set is always the configured one."""
    _stop(entry.entry_id)
    readers = watched(entry)
    if not readers:
        return

    # One burst: each changed entity's meaning before its first change, the
    # last entity to change, and the timer that ends the burst.
    before: dict[str, tuple[object, ...]] = {}
    pending: dict[str, Any] = {"handle": None, "entity_id": None, "last_start": None}

    async def _run_solve(entity_id: str | None) -> None:
        if await solver_runtime.async_run_solve(hass):
            solver_runtime.record_solve_completed(
                trigger_source=TRIGGER_SOURCE, triggering_entity=entity_id
            )
        # Otherwise a cycle was running: it runs one follow-up when it
        # finishes, and that follow-up reads the new state.

    def _fire() -> None:
        pending["handle"] = None
        last_start = pending["last_start"]
        if last_start is not None:
            wait = min_gap_s - (monotonic() - last_start)
            if wait > 0:
                pending["handle"] = hass.loop.call_later(wait, _fire)
                return
        changed = [
            entity_id
            for entity_id, was in before.items()
            if _meaning(readers, entity_id, hass.states.get(entity_id)) != was
        ]
        before.clear()
        if not changed:
            return
        entity_id = pending["entity_id"]
        if entity_id not in changed:
            entity_id = changed[-1]
        _LOGGER.debug(
            "Nimbus Solver: participant availability changed (%s), solving now",
            ", ".join(changed),
        )
        pending["last_start"] = monotonic()
        hass.async_create_task(_run_solve(entity_id))

    @callback
    def _on_change(event: Any) -> None:
        entity_id = event.data.get("entity_id")
        if not isinstance(entity_id, str) or entity_id not in readers:
            return
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if getattr(old_state, "state", None) == getattr(new_state, "state", None):
            return  # attributes only
        before.setdefault(entity_id, _meaning(readers, entity_id, old_state))
        pending["entity_id"] = entity_id
        handle = pending["handle"]
        if handle is not None:
            handle.cancel()
        pending["handle"] = hass.loop.call_later(debounce_s, _fire)

    listener_unsub = async_track_state_change_event(hass, list(readers), _on_change)

    def _combined_unsub() -> None:
        handle = pending["handle"]
        if handle is not None:
            handle.cancel()
            pending["handle"] = None
        listener_unsub()

    _unsub[entry.entry_id] = _combined_unsub
    # One hook per load of the entry, for the path where Home Assistant runs
    # the entry's unload hooks without calling async_unload_entry() (a setup
    # that fails after this point).
    if entry.entry_id not in _unload_hooked:
        _unload_hooked.add(entry.entry_id)
        entry_id = entry.entry_id
        entry.async_on_unload(lambda: cancel(entry_id))
