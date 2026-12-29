"""When a Battery Participant (a car) was at the house, from the recorded
states of its Availability sensor (nimbus-issues #43)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.core import HomeAssistant

from . import availability
from .const import (
    CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY,
    CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES,
)


async def async_spans(
    hass: HomeAssistant, data: Mapping[str, Any], start: datetime, end: datetime
) -> list[tuple[datetime, bool]]:
    """(from when, whether it was here), change-only. Empty when the
    participant has no Availability sensor, or nothing is recorded."""
    entity = data.get(CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY)
    if not entity:
        return []
    states = availability.available_states(
        entity, data.get(CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES)
    )

    def _fetch() -> list[tuple[datetime, bool]]:
        rows = get_significant_states(
            hass,
            start,
            end,
            [entity],
            minimal_response=False,
            significant_changes_only=False,
        ).get(entity, [])
        out: list[tuple[datetime, bool]] = []
        for row in rows:
            here = availability.is_available(row.state, states)
            if not out or out[-1][1] != here:
                out.append((row.last_changed, here))
        return out

    return await get_instance(hass).async_add_executor_job(_fetch)


def was_here(spans: list[tuple[datetime, bool]], when: datetime) -> bool:
    """Whether it was here at `when`. Before the first record: yes, as it
    counts with no sensor at all."""
    here = True
    for since, state in spans:
        if since > when:
            break
        here = state
    return here
