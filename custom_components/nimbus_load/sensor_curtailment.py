"""`sensor.nimbus_solver_curtailment`: the curtailment target on its own entity.

Fed from the plan's own publish (`dispatch_to_flattened`, like the stochastic
and per-battery sensors), so it follows every solve and goes `unavailable`
with a stale plan, which is the dispatcher's cue to release the limit.

- **State:** `limit` (hold solar back now), `release` (no limit),
  `no_control` (nothing plugged in) or `control_unavailable` (the control
  cannot take a limit now; `note` says why). Home Assistant's own
  `last_changed` is "since when".
- **Attributes:** the plan's `curtailment` block (`curtailment.target`): the
  control, its kind, `control_value` in the control's own unit,
  `control_release_value`, `planned_export_limit_kw` (None = unlimited),
  `planned_curtailment_kw`, `reason`; plus `held_back_today_kwh`.

`held_back_today_kwh` adds up the planned curtailment over the solves where
the state was `limit`, from local midnight. It is what the plan asked for,
not a measurement, and it restarts from zero when Home Assistant restarts.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.util import dt as dt_util

from . import curtailment
from .sensor_flattened import FlattenedAttrSpec, _FlattenedAttributeSensor

#: A gap between two solves longer than this is not counted (a restart, a
#: stopped solver): nobody knows what was held back across it.
_MAX_STEP_SECONDS = 300.0


def held_back_step_kwh(prev_kw: float, seconds: float) -> float:
    """Energy held back over one step between solves: the previous solve's
    planned curtailment for the time until this one, nothing across a gap."""
    if prev_kw <= 0.0 or seconds <= 0.0 or seconds > _MAX_STEP_SECONDS:
        return 0.0
    return prev_kw * seconds / 3600.0


class NimbusCurtailmentSensor(_FlattenedAttributeSensor):
    """This install's curtailment target: state, control value, today's kWh."""

    _unrecorded_attributes = _FlattenedAttributeSensor._unrecorded_attributes | {
        "reason",
        "note",
    }

    def __init__(self, entry: Any, sw_version: str | None) -> None:
        super().__init__(
            entry,
            sw_version,
            FlattenedAttrSpec(
                source_key="curtailment_state",
                name="Solver Curtailment",
                entity_id_suffix="curtailment",
                entity_category=None,
                device_class=None,
                state_class=None,
                unit_of_measurement=None,
                suggested_display_precision=None,
                solved_at=True,
            ),
        )
        self._today: Any = None
        self._today_kwh = 0.0
        self._prev_kw = 0.0
        self._prev_at: float | None = None

    def update_from_parent(
        self, attributes: dict, parent_attributes: dict | None = None
    ) -> None:
        source = parent_attributes if parent_attributes is not None else attributes
        block = source.get("curtailment")
        if not isinstance(block, dict):
            return
        now = time.monotonic()
        today = dt_util.now().date()
        if today != self._today:
            self._today, self._today_kwh = today, 0.0
        elif self._prev_at is not None:
            self._today_kwh += held_back_step_kwh(self._prev_kw, now - self._prev_at)
        limiting = block.get("state") == curtailment.STATE_LIMIT
        self._prev_kw = (
            float(block.get("planned_curtailment_kw") or 0.0) if limiting else 0.0
        )
        self._prev_at = now
        self._extra_attrs = {
            **{k: v for k, v in block.items() if k != "state"},
            "held_back_today_kwh": round(self._today_kwh, 3),
        }
        super().update_from_parent(
            {
                "curtailment_state": block.get("state"),
                "generated_at": source.get("generated_at"),
            }
        )


def create(entry: Any, sw_version: str | None) -> list[NimbusCurtailmentSensor]:
    return [NimbusCurtailmentSensor(entry, sw_version)]
