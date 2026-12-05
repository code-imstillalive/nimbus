"""Curtailment control: the one entity an install plugs in to hold solar back.

Until this module the plan assumed every site could curtail, for free, and
nothing ever carried a curtailment out. Now a site can curtail only when it
has plugged in a control, and the plan's period-0 curtailment is published as
a target a dispatcher (the battery dispatch blueprint) applies to it.

Nothing here names a brand, an inverter or an entity. A control is judged by
its domain and its unit alone:

- a number in **kW**: an export limit;
- a number in **W**: an export limit;
- a number in **%**: a power limit, in percent of the rated output;
- a **switch**: on stops export altogether ("zero export").

The target is an export limit, because export is what is priced and what the
meter sees, and it stays right when the house load moves within the minute.
A % control limits the inverter's output instead, so its target is the solar
the plan uses, as a share of the rated output the user entered.

Pure: no Home Assistant import, so the standalone writer, the tests and the
options flow all use the same rules.
"""

from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

KIND_EXPORT_KW = "export_limit_kw"
KIND_EXPORT_W = "export_limit_w"
KIND_POWER_PCT = "power_limit_pct"
KIND_SWITCH = "switch"

#: Sensor states (`sensor.nimbus_solver_curtailment`).
STATE_NO_CONTROL = "no_control"
STATE_UNAVAILABLE = "control_unavailable"
STATE_RELEASE = "release"
STATE_LIMIT = "limit"

#: Below this the plan is not curtailing (kW): the dispatch deadband, so plan
#: noise around zero never writes a limit.
CURTAILING_MIN_KW = 0.05

_NUMBER_DOMAINS = frozenset({"number", "input_number"})
_SWITCH_DOMAINS = frozenset({"switch", "input_boolean"})
CONTROL_DOMAINS = tuple(sorted(_NUMBER_DOMAINS | _SWITCH_DOMAINS))
ENABLE_DOMAINS = tuple(sorted(_SWITCH_DOMAINS))
_DOWN = frozenset({"unavailable", "unknown", "none", ""})


def control_kind(entity_id: str | None, unit: Any) -> str | None:
    """What kind of control an entity is, from its domain and unit alone;
    None when it is neither a limit number nor a switch."""
    if not entity_id or "." not in str(entity_id):
        return None
    domain = str(entity_id).split(".", 1)[0]
    if domain in _SWITCH_DOMAINS:
        return KIND_SWITCH
    if domain not in _NUMBER_DOMAINS:
        return None
    text = str(unit or "").strip()
    if text == "kW":
        return KIND_EXPORT_KW
    if text == "W":
        return KIND_EXPORT_W
    if text == "%":
        return KIND_POWER_PCT
    return None


@dataclass(frozen=True)
class Control:
    """The plugged-in control as read this solve."""

    entity_id: str
    kind: str | None
    available: bool
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    enable_entity: str | None = None
    rated_kw: float | None = None

    @property
    def usable(self) -> bool:
        """Whether a limit can be sent now. A % control needs the rated
        output; a number needs the range its release value comes from."""
        if not self.available or self.kind is None:
            return False
        if self.kind == KIND_SWITCH:
            return True
        if self.maximum is None:
            return False
        return self.kind != KIND_POWER_PCT or bool(self.rated_kw and self.rated_kw > 0)

    @property
    def why_not(self) -> str | None:
        """In plain words, why no limit can be sent (None when one can)."""
        if self.usable:
            return None
        if not self.available:
            return "the control is not available"
        if self.kind is None:
            return "the control is not a limit in kW, W or %, nor a switch"
        if self.kind == KIND_POWER_PCT and not (self.rated_kw and self.rated_kw > 0):
            return "a % control needs the inverter's rated output"
        return "the control reports no range"


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def read_control(cfg: Mapping[str, Any], ha_get) -> Control | None:
    """The control this install plugged in, read live; None with nothing
    plugged in. `ha_get(entity_id)` returns `{"state", "attributes"}` and may
    raise for a missing entity (the writer's own reader)."""
    entity_id = cfg.get("solver_curtailment_control_entity")
    if not entity_id:
        return None
    entity_id = str(entity_id)
    enable = cfg.get("solver_curtailment_enable_entity") or None
    rated = _num(cfg.get("solver_curtailment_rated_kw"))
    try:
        state = ha_get(entity_id)
    except Exception:  # noqa: BLE001 -- a missing control is an unavailable one
        state = None
    if not isinstance(state, Mapping):
        return Control(entity_id, None, False, enable_entity=enable, rated_kw=rated)
    attrs = state.get("attributes") or {}
    kind = control_kind(entity_id, attrs.get("unit_of_measurement"))
    available = str(state.get("state", "")).strip().lower() not in _DOWN
    return Control(
        entity_id=entity_id,
        kind=kind,
        available=available,
        minimum=_num(attrs.get("min")),
        maximum=_num(attrs.get("max")),
        step=_num(attrs.get("step")),
        enable_entity=str(enable) if enable else None,
        rated_kw=rated,
    )


#: Where the solve keeps this cycle's reading of the control inside its own
#: settings dict (a plain dict, so every dump of the settings still works).
CFG_KEY = "curtailment_control_now"


def attach(cfg: dict[str, Any], ha_get) -> Control | None:
    """Read the control once, at the start of a solve, and keep the reading
    with the solve's settings so the plan and its publication agree."""
    control = read_control(cfg, ha_get)
    cfg[CFG_KEY] = dataclasses.asdict(control) if control is not None else None
    return control


def from_cfg(cfg: Mapping[str, Any]) -> Control | None:
    """This solve's control. Without a reading (a caller that never went
    through `attach`: a report, a test), a configured control counts as an
    available one of unknown kind."""
    if CFG_KEY in cfg:
        raw = cfg[CFG_KEY]
        return Control(**raw) if isinstance(raw, Mapping) else None
    return None


def allowed(cfg: Mapping[str, Any]) -> bool:
    """Whether this solve's plan may curtail: only with a control that a
    limit can be sent to right now. Nothing plugged in, an unavailable
    control, or a % control with no rated output: the site cannot curtail."""
    if CFG_KEY in cfg:
        control = from_cfg(cfg)
        return control is not None and control.usable
    return bool(cfg.get("solver_curtailment_control_entity"))


def _on_step(control: Control, value: float, *, up: bool = False) -> float:
    """`value` inside the control's range, on its step (up: never below)."""
    lo = control.minimum if control.minimum is not None else 0.0
    hi = control.maximum if control.maximum is not None else value
    step = control.step if control.step and control.step > 0 else None
    if step:
        steps = (value - lo) / step
        steps = math.ceil(steps - 1e-9) if up else round(steps)
        value = lo + steps * step
    return round(min(max(value, lo), hi), 6)


def release_value(control: Control) -> float | str | None:
    """What the control is set to for "no limit": a switch off, a number at
    the top of its own range."""
    if control.kind == KIND_SWITCH:
        return "off"
    return control.maximum


def target(
    control: Control | None,
    *,
    curtailment_kw: float,
    grid_export_kw: float,
    solar_used_kw: float,
) -> dict[str, Any]:
    """Period 0's curtailment target, for `sensor.nimbus_solver_curtailment`.

    `planned_export_limit_kw` is None for "unlimited" (not curtailing, or no
    limit can be sent). `control_value` is that target in the control's own
    unit, and `control_release_value` what releases it."""
    held = max(0.0, float(curtailment_kw))
    out: dict[str, Any] = {
        "state": STATE_NO_CONTROL,
        "planned_curtailment_kw": round(held, 3),
        "planned_export_limit_kw": None,
        "control_entity": None,
        "control_kind": None,
        "control_value": None,
        "control_release_value": None,
        "enable_entity": None,
        "note": None,
    }
    if control is None:
        out["planned_curtailment_kw"] = 0.0
        return out
    out.update(
        control_entity=control.entity_id,
        control_kind=control.kind,
        enable_entity=control.enable_entity,
    )
    if not control.usable:
        out.update(state=STATE_UNAVAILABLE, planned_curtailment_kw=0.0)
        out["note"] = control.why_not
        return out
    out["control_release_value"] = release_value(control)
    out["control_value"] = out["control_release_value"]
    out["state"] = STATE_RELEASE
    if held < CURTAILING_MIN_KW:
        return out
    export = max(0.0, float(grid_export_kw))
    if control.kind == KIND_SWITCH:
        if export >= CURTAILING_MIN_KW:
            # A switch can only stop export. The plan holds some solar back
            # while still exporting (an export limit of its own), so there is
            # nothing for the switch to do.
            out["note"] = "the plan still exports; a switch can only stop export"
            return out
        value: float | str = "on"
    elif control.kind == KIND_EXPORT_KW:
        value = _on_step(control, export)
    elif control.kind == KIND_EXPORT_W:
        value = _on_step(control, export * 1000.0)
    else:  # KIND_POWER_PCT; usable guarantees rated_kw
        assert control.rated_kw
        pct = 100.0 * max(0.0, float(solar_used_kw)) / control.rated_kw
        value = _on_step(control, min(pct, 100.0), up=True)
    out.update(
        state=STATE_LIMIT,
        planned_export_limit_kw=round(export, 3),
        control_value=value,
    )
    return out


def reason(
    *,
    export_price: float | None,
    export_floor: float,
    soc_pct: float | None,
    max_soc_pct: float | None,
    battery_charge_kw: float,
    max_charge_kw: float | None,
) -> str:
    """Why the plan holds solar back now, in plain words."""
    parts: list[str] = []
    if soc_pct is not None and max_soc_pct is not None and soc_pct >= max_soc_pct - 0.5:
        parts.append("the battery is full")
    elif max_charge_kw and battery_charge_kw >= max_charge_kw - CURTAILING_MIN_KW:
        parts.append("the battery is charging as fast as it can")
    if export_price is not None:
        cents = f"{export_price * 100:.1f} c/kWh"
        if export_price < 0:
            parts.append(f"exporting would cost {cents.lstrip('-')}")
        elif export_floor > 0 and export_price < export_floor:
            parts.append(
                f"the export price ({cents}) is below your floor "
                f"({export_floor * 100:.1f} c/kWh)"
            )
        elif export_price == 0:
            parts.append("exporting earns nothing")
    if not parts:
        return "the plan has nowhere better for this solar"
    text = " and ".join(parts)
    return text[0].upper() + text[1:]


# Words that mark a limit on what an inverter sends out. Generic terms from
# the controls themselves, in any integration: never a brand or a model.
_LIMIT_WORDS = re.compile(
    r"export|feed[\s_-]?in|curtail|"
    r"(?:power|output|generation|active[\s_]power)[\s_]limit|"
    r"limit[\s_](?:power|output|generation)",
    re.IGNORECASE,
)
_SWITCH_WORDS = re.compile(
    r"zero[\s_-]?export|curtail|"
    r"(?:export|feed[\s_-]?in)[\s_-]?(?:power[\s_-]?)?limit|"
    r"limit[\s_-]?(?:export|feed[\s_-]?in)",
    re.IGNORECASE,
)
# A battery's own limits are not solar or export controls.
_NOT_SOLAR = re.compile(r"charg|discharg|batter|soc\b|import", re.IGNORECASE)


def suggest_controls(
    entities: Iterable[Mapping[str, Any]], inverter_platforms: Iterable[str]
) -> list[dict[str, str]]:
    """The limit-type controls the found inverter integrations expose.

    `entities`: one mapping per candidate entity, with `entity_id`,
    `platform`, `unit` and `name`. `inverter_platforms`: the integrations
    Find my panels found to be this site's solar inverters. Judged by unit,
    domain and the generic words of a limit; there is no list of brands.
    Each result: entity_id, kind, name, platform. Limits in kW first, then W,
    then %, then switches: the order the target is most direct in."""
    platforms = {str(p) for p in inverter_platforms}
    rank = {KIND_EXPORT_KW: 0, KIND_EXPORT_W: 1, KIND_POWER_PCT: 2, KIND_SWITCH: 3}
    found: list[dict[str, str]] = []
    for row in entities:
        entity_id = str(row.get("entity_id") or "")
        if str(row.get("platform") or "") not in platforms:
            continue
        domain = entity_id.split(".", 1)[0]
        if domain not in ("number", "switch"):
            continue  # helpers are the user's own; they pick those by hand
        kind = control_kind(entity_id, row.get("unit"))
        if kind is None:
            continue
        label = f"{entity_id} {row.get('name') or ''}"
        words = _SWITCH_WORDS if kind == KIND_SWITCH else _LIMIT_WORDS
        if not words.search(label) or _NOT_SOLAR.search(label):
            continue
        found.append(
            {
                "entity_id": entity_id,
                "kind": kind,
                "name": str(row.get("name") or entity_id),
                "platform": str(row.get("platform")),
            }
        )
    found.sort(key=lambda c: (rank[c["kind"]], c["platform"], c["entity_id"]))
    return found


KIND_LABELS = {
    KIND_EXPORT_KW: "export limit, kW",
    KIND_EXPORT_W: "export limit, W",
    KIND_POWER_PCT: "power limit, % of rated output",
    KIND_SWITCH: "switch: on stops export",
}
