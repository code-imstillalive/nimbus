"""DC-004 legacy import: today's settings read into a DC-001 device document
(docs/specs/device-contract/004-migration-and-compatibility.md, "Legacy
import"; decisions recorded on #1574, 18 Oct 2026).

Pure, like `device_contract`: no Home Assistant import, no I/O. The caller
reads a plain snapshot from HA and passes it in; nothing here reads a sensor,
writes a store or calls a service (DC-R15). **Nothing reads the result yet**:
storage, the dry run's effective diff and the modes are later DC-004 steps,
and every install stays in `legacy` until a household switches it.

    import_legacy(snapshot) -> ImportResult

`snapshot` is a dict:
- `options`: the hub config entry's options;
- `numbers`: the live Solver number values, `{key: value}` (the solve reads
  these, not the options: #565/#567);
- `subentries`: `[{"subentry_id", "subentry_type", "title", "data"}]`, in
  creation order;
- `setup_builder_done`: keys the household confirmed through a #1587 Repair;
- `site`: `{"name", "timezone", "currency"}` from HA's own config.

This first step maps the hub-level settings: Grid, whole-house Load, Battery
and Solar, their bindings and constraints. **Every subentry is kept in
`unmapped` and reported, never dropped** (DC-004 `unmapped_subentry`); their
mapping is the next step.

Rules (DC-004):
- **Deterministic:** the same snapshot gives the same serialised document.
- **An empty field is not permission:** a role filled in one place and empty
  in another imports once, with the filled field's provenance.
- **Conflicts are named, never resolved by order:** the document keeps
  neither value, and the conflict carries both sources.
- **Provenance:** every binding and constraint records `origin:
  legacy_import` and its source key path.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

try:
    from . import device_contract as dc
    from . import device_forecasts
except ImportError:  # pragma: no cover - loaded as a top-level module in tests
    import device_contract as dc  # type: ignore[no-redef]
    import device_forecasts  # type: ignore[no-redef]

#: number.py starts a hardware number at this placeholder: "not set".
PLACEHOLDER = 0.1

#: Same-role sources: (device, role, [(path, option key), ...]). The first
#: non-empty one is the binding; a second, different one is a conflict.
_ROLE_SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("grid", "power", ("grid_sensor",)),
    ("grid", "import_price", ("solver_import_price_sensor",)),
    ("grid", "export_price", ("solver_export_price_sensor",)),
    ("battery", "soc", ("solver_battery_soc_sensor",)),
    ("battery", "power", ("solver_battery_power_sensor", "battery_sensor")),
    ("solar", "power", ("solver_solar_power_sensor", "solar_sensor")),
    ("load", "power", ("solver_whole_house_cross_check_sensor",)),
    ("load", "demand_forecast", ("solver_load_forecast_sensor",)),
)

#: (device, constraint, number key). Percent constraints stay percent.
_CONSTRAINTS: tuple[tuple[str, str, str], ...] = (
    ("grid", "import_limit", "solver_grid_max_import_kw"),
    ("grid", "export_limit", "solver_grid_max_export_kw"),
    ("battery", "soc_min", "solver_battery_min_soc_percent"),
    ("battery", "soc_max", "solver_battery_max_soc_percent"),
    ("battery", "charge_limit", "solver_max_charge_kw"),
    ("battery", "discharge_limit", "solver_max_discharge_kw"),
)

#: Hardware numbers whose 0.1 floor means "never set" (number.py).
_PLACEHOLDER_KEYS = frozenset(
    {
        "solver_battery_capacity_kwh",
        "solver_max_charge_kw",
        "solver_max_discharge_kw",
        "solver_grid_max_import_kw",
    }
)

_IDS = {"grid": "grid", "load": "load_house", "battery": "battery", "solar": "solar"}


@dataclass(frozen=True)
class Conflict:
    code: str
    path: str
    sources: tuple[tuple[str, Any], ...]


@dataclass
class ImportResult:
    document: dict[str, Any]
    conflicts: list[Conflict] = field(default_factory=list)
    unmapped: list[dict[str, Any]] = field(default_factory=list)
    problems: list[dc.Problem] = field(default_factory=list)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _number(numbers: dict[str, Any], options: dict[str, Any], key: str) -> Any:
    """A live number, or None when unset or still on its placeholder."""
    value = numbers.get(key, options.get(key))
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if key in _PLACEHOLDER_KEYS and abs(float(value) - PLACEHOLDER) < 1e-9:
        return None
    return value


def _binding(entity_id: str, path: str, confirmed: bool) -> dict[str, Any]:
    return {
        "source": {"kind": "entity_state", "entity_id": entity_id},
        "provenance": {
            "origin": "legacy_import",
            "source_path": path,
            "confirmed": confirmed,
            **({"confirmed_by": "setup_builder"} if confirmed else {}),
        },
    }


#: The grid's price roles whose sensor can carry the forecast too (slice 4).
PRICE_FORECAST_ROLES = ("import_price", "export_price")


def _price_forecast_binding(
    entity_id: str, role: str, unit: str | None
) -> dict[str, Any]:
    """The `<role>_forecast` the Solver reads from a generic price sensor:
    its `forecast` attribute, in the sensor's own unit. With no unit the
    read is refused, never taken as $/kWh (DC-002). It is derived from the
    price binding and has no settings key of its own, so the view writes
    only the price binding's (DC-006 slice 4, #1574)."""
    binding: dict[str, Any] = {
        "source": {
            "kind": "entity_attribute",
            "entity_id": entity_id,
            "attribute_path": "forecast",
            "adapter": {"name": "generic_price_forecast", "version": 1},
        },
        "provenance": {
            "origin": "legacy_import",
            "derived_from": role,
            "confirmed": False,
        },
        "normalization": {"quality": "forecast"},
    }
    if unit:
        binding["normalization"]["native_unit"] = unit
    return binding


#: The Solver's solar forecast settings, in member order (DC-006 slice 3).
_SOLAR_FORECAST_KEYS = (
    "solver_solar_forecast_sensor",
    "solver_solar_forecast_sensor_2",
    "solver_solar_forecast_sensor_3",
)


def _solar_forecast_binding(
    options: dict[str, Any], snapshot: dict[str, Any], confirmed: set[str]
) -> dict[str, Any] | None:
    """The Solar `generation_forecast` binding the Solver reads today
    (`device_forecasts.legacy_solar_binding`): every configured sensor, and
    Open-Meteo and Solcast under auto-include. A configured member carries
    the provenance of its settings key, so a view writes each back to its
    own key; an auto-included member belongs to no key."""
    auto = bool(options.get("solver_auto_include_known_solar"))
    known = snapshot.get("known_sources") or {}
    binding = device_forecasts.legacy_solar_binding(options, auto, known)
    if binding is None:
        return None
    by_entity = {
        options[k]: k for k in reversed(_SOLAR_FORECAST_KEYS) if _text(options.get(k))
    }
    members = binding.get("sources") or [binding["source"]]
    paths = []
    for source in members:
        key = None
        if not source.get("continued_by"):
            key = by_entity.get(source["entity_id"])
        if key is not None:
            source["provenance"] = {
                "origin": "legacy_import",
                "source_path": f"options.{key}",
                "confirmed": key in confirmed,
                **({"confirmed_by": "setup_builder"} if key in confirmed else {}),
            }
            paths.append(f"options.{key}")
    if "source" in binding:
        # One member: its provenance is the binding's, as for any binding.
        binding["provenance"] = binding["source"].pop(
            "provenance", {"origin": "legacy_import", "confirmed": False}
        )
        return binding
    binding["provenance"] = {
        "origin": "legacy_import",
        "member_source_paths": paths,
        "confirmed": bool(paths)
        and all(p.split(".", 1)[1] in confirmed for p in paths),
    }
    return binding


def import_legacy(snapshot: dict[str, Any]) -> ImportResult:
    """Today's hub-level settings as a DC-001 document (module docstring)."""
    options = dict(snapshot.get("options") or {})
    numbers = dict(snapshot.get("numbers") or {})
    # setup_builder records a confirmed fill as "option:<key>" (setup_builder.py).
    confirmed_keys = {
        str(k).split(":", 1)[1] if str(k).startswith("option:") else str(k)
        for k in snapshot.get("setup_builder_done") or ()
    }
    site_in = snapshot.get("site") or {}
    conflicts: list[Conflict] = []

    bindings: dict[str, dict[str, Any]] = {k: {} for k in _IDS}
    for device, role, keys in _ROLE_SOURCES:
        found = [
            (p, v)
            for p, v in ((f"options.{k}", _text(options.get(k))) for k in keys)
            if v
        ]
        distinct = {v for _p, v in found}
        if len(distinct) > 1:
            conflicts.append(
                Conflict(
                    "conflict_role_sources",
                    f"devices.{_IDS[device]}.bindings.{role}",
                    tuple(found),
                )
            )
            continue
        if found:
            path, entity_id = found[0]
            key = path.split(".", 1)[1]
            binding = _binding(entity_id, path, key in confirmed_keys)
            if len(found) > 1:
                # Every key that held this value, so a view writes back to
                # exactly those and never fills one that was empty.
                binding["provenance"]["also_source_paths"] = [p for p, _v in found[1:]]
            bindings[device][role] = binding

    # DC-006 slice 3: the total load forecast is read by the forecast
    # adapters, as the Solver reads it (`forecast` attribute), not as a state.
    demand = bindings["load"].get("demand_forecast")
    if demand is not None:
        demand["source"] = device_forecasts.forecast_source(
            [demand["source"]["entity_id"]], "nimbus_forecast"
        )

    # DC-006 slice 4 (#1574): a price sensor no provider profile reads also
    # gives the forecast the Solver reads from it.
    sources = snapshot.get("price_sources") or {}
    for role in PRICE_FORECAST_ROLES:
        current = bindings["grid"].get(role)
        if current is None:
            continue
        about = sources.get(current["source"]["entity_id"])
        if about is not None and not about.get("profile"):
            bindings["grid"][f"{role}_forecast"] = _price_forecast_binding(
                current["source"]["entity_id"], role, about.get("unit")
            )

    solar_forecast = _solar_forecast_binding(options, snapshot, confirmed_keys)
    if solar_forecast is not None:
        bindings["solar"]["generation_forecast"] = solar_forecast

    # Battery sign: Solver's own declaration (Forecaster declares none).
    battery_power = bindings["battery"].get("power")
    if battery_power is not None:
        positive_is_charge = bool(
            options.get("solver_battery_power_positive_is_charge", False)
        )
        battery_power["normalization"] = {
            "target_unit": "kW",
            "positive_direction": "discharge",
            "native_positive_direction": "charge"
            if positive_is_charge
            else "discharge",
        }

    constraints: dict[str, dict[str, Any]] = {k: {} for k in _IDS}
    for device, name, key in _CONSTRAINTS:
        live = _number(numbers, {}, key)
        stored = _number({}, options, key)
        if live is not None and stored is not None and float(live) != float(stored):
            conflicts.append(
                Conflict(
                    "conflict_setting_copies",
                    f"devices.{_IDS[device]}.constraints.{name}",
                    ((f"options.{key}", stored), (f"numbers.{key}", live)),
                )
            )
            continue
        value = live if live is not None else stored
        if value is not None:
            constraints[device][name] = value

    devices: list[dict[str, Any]] = [
        {
            "id": "grid",
            "kind": "grid",
            "name": "Grid connection",
            "boundary": {"id": "point_of_connection", "domain": "ac", "phases": "all"},
            "bindings": bindings["grid"],
            "constraints": constraints["grid"],
        },
        {
            "id": "load_house",
            "kind": "load",
            "name": "Whole house",
            "load_class": "aggregate",
            "boundary": {"id": "total_end_use", "domain": "ac", "phases": "all"},
            "bindings": bindings["load"],
            "flexibility": {"mode": "none"},
            "constraints": {},
        },
    ]
    if bindings["battery"] or constraints["battery"]:
        battery: dict[str, Any] = {
            "id": "battery",
            "kind": "battery",
            "name": "Battery",
            "bindings": bindings["battery"],
            "constraints": constraints["battery"],
        }
        capacity_live = _number(numbers, {}, "solver_battery_capacity_kwh")
        capacity_opt = _number({}, options, "solver_battery_capacity_kwh")
        if (
            capacity_live is not None
            and capacity_opt is not None
            and float(capacity_live) != float(capacity_opt)
        ):
            conflicts.append(
                Conflict(
                    "conflict_setting_copies",
                    "devices.battery.capacity",
                    (
                        ("options.solver_battery_capacity_kwh", capacity_opt),
                        ("numbers.solver_battery_capacity_kwh", capacity_live),
                    ),
                )
            )
        else:
            capacity = capacity_live if capacity_live is not None else capacity_opt
            if capacity is not None:
                # The wizard asks for usable capacity (#1800).
                battery["capacity"] = {
                    "value": capacity,
                    "unit": "kWh",
                    "basis": "usable",
                }
        devices.append(battery)
    if bindings["solar"]:
        devices.append(
            {
                "id": "solar",
                "kind": "solar",
                "name": "Solar",
                "bindings": bindings["solar"],
                "constraints": {},
            }
        )

    unmapped: list[dict[str, Any]] = []
    authorised = _map_subentries(
        snapshot.get("subentries") or (), devices, conflicts, unmapped
    )
    relationships: list[dict[str, Any]] = [
        {"kind": "supplies", "from": "grid", "to": "load_house"}
    ]
    _map_summed_circuits(
        options,
        snapshot.get("forecast_publishers") or {},
        devices,
        relationships,
        confirmed_keys,
    )
    _map_part_of(snapshot.get("subentries") or (), devices, relationships)

    document: dict[str, Any] = {
        "schema_version": dc.SCHEMA_VERSION,
        "site": {
            "id": "site",
            "name": site_in.get("name") or "Home",
            "timezone": site_in.get("timezone"),
            "currency": site_in.get("currency"),
            # Imported authority stays as it is (household, 18 Oct 2026):
            # `authorised` only where a Controllable Load already commands a
            # device entity; nothing here grants new control.
            "control_policy": "authorised" if authorised else "observation_only",
        },
        "devices": devices,
        "relationships": relationships,
        "accounting": {
            "demand": {
                "mode": "inclusive",
                "root_load_id": "load_house",
                "separate_load_ids": [],
            }
        },
        "shared_constraints": [],
    }
    return ImportResult(
        document=document,
        conflicts=conflicts,
        unmapped=unmapped,
        problems=dc.validate(document),
    )


# --- step 2: subentries ------------------------------------------------------


#: The Solver's summed circuit forecasts (DC-006 slice 3, the load half).
LOAD_CIRCUITS_KEY = "solver_load_forecast_entities"


def _map_summed_circuits(
    options: dict[str, Any],
    publishers: dict[str, str],
    devices: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
    confirmed_keys: set[str],
) -> None:
    """Each forecast the Solver sums (`solver_load_forecast_entities`) as the
    `demand_forecast` of a load inside the whole house (#1574, DC-006 slice 3).

    A forecast a Load subentry publishes (`publishers`: entity id -> subentry
    id) binds on that load's device; any other becomes a `circuit` device of
    its own, so a working setup is never left unconverted. Each is the child
    of an `included_in_measurement` relationship under `load_house`: listing
    it in that setting is the household's confirmation that it is inside the
    total (DC-003, "inclusion is not assumed"). Each binding keeps its place
    in the list (`[i]` on its settings path), so the view writes the list
    back exactly as it was."""
    circuits = options.get(LOAD_CIRCUITS_KEY)
    if not isinstance(circuits, list):
        return
    taken = {d["id"] for d in devices} | {"site"}
    by_subentry = {
        d["history_subentry_id"]: d
        for d in devices
        if d.get("kind") == "load" and d.get("history_subentry_id")
    }
    for i, raw in enumerate(circuits):
        entity = _text(raw)
        if not entity:
            continue
        device = by_subentry.get(publishers.get(entity))
        if device is None or "demand_forecast" in device["bindings"]:
            ident = _unique(_slug(entity.split(".", 1)[-1], "circuit"), taken)
            device = {
                "id": ident,
                "kind": "load",
                "name": entity,
                "load_class": "circuit",
                "bindings": {},
                "flexibility": {"mode": "none"},
                "constraints": {},
            }
            devices.append(device)
        device["bindings"]["demand_forecast"] = {
            "source": device_forecasts.forecast_source([entity], "nimbus_forecast"),
            "provenance": {
                "origin": "legacy_import",
                "source_path": f"options.{LOAD_CIRCUITS_KEY}[{i}]",
                "confirmed": LOAD_CIRCUITS_KEY in confirmed_keys,
            },
        }
        relationships.append(
            {
                "kind": "included_in_measurement",
                "child": device["id"],
                "parent": "load_house",
                "quantity": "consumption",
                "confirmed": True,
            }
        )


#: The subentry key a "part of" answer lives in (nimbus #2293).
PART_OF_KEY = "part_of"


def _map_part_of(
    subentries: Any,
    devices: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> None:
    """Each Load or plain Power Signal set as "part of" another becomes a
    confirmed `included_in_measurement` from it to that circuit (DC-003;
    nimbus #2293, Mark Purcell). The setting is the household's confirmation.
    One tier: a parent that is itself part of another is not followed. The
    child's own link straight to the whole house is replaced, so it is
    counted once, inside its circuit."""
    by_sid = {
        d["history_subentry_id"]: d
        for d in devices
        if d.get("kind") == "load" and d.get("history_subentry_id")
    }
    # A subentry on the whole house's own sensor (a power signal or a load:
    # the house seen again) stands for `load_house`, so a circuit set as part
    # of it is "inside the whole house" (13 Dec 2026: the household's car
    # charger, part of the house total, was cleared by Keep my change).
    house = next((d for d in devices if d.get("id") == "load_house"), None)
    house_entity = (
        ((house or {}).get("bindings") or {}).get("power", {}).get("source", {})
    ).get("entity_id")
    for sub in subentries:
        sensor = (sub.get("data") or {}).get("load_sensor")
        if house is not None and house_entity and sensor == house_entity:
            by_sid.setdefault(sub.get("subentry_id"), house)
    answers = {
        sub.get("subentry_id"): (sub.get("data") or {}).get(PART_OF_KEY)
        for sub in subentries
    }
    for sid, parent_sid in answers.items():
        child, parent = by_sid.get(sid), by_sid.get(parent_sid)
        if child is None or parent is None or child is parent:
            continue
        if by_sid.get(answers.get(parent_sid)) is not None:
            continue  # the parent is itself part of another: one tier only
        relationships[:] = [
            r
            for r in relationships
            if not (
                r.get("kind") == "included_in_measurement"
                and r.get("child") == child["id"]
            )
        ]
        relationships.append(
            {
                "kind": "included_in_measurement",
                "child": child["id"],
                "parent": parent["id"],
                "quantity": "consumption",
                "confirmed": True,
                "provenance": {
                    "origin": "legacy_import",
                    "source_path": f"subentry:{sid}.{PART_OF_KEY}",
                    "parent_subentry_id": parent_sid,
                },
            }
        )


def _slug(text: Any, fallback: str) -> str:
    out = "".join(c if c.isalnum() else "_" for c in str(text or "").lower())
    out = "_".join(part for part in out.split("_") if part)
    if not out or not out[0].isalpha():
        out = f"{fallback}_{out}" if out else fallback
    return out[:40]


def _unique(base: str, taken: set[str]) -> str:
    ident, n = base, 2
    while ident in taken:
        ident, n = f"{base}_{n}", n + 1
    taken.add(ident)
    return ident


def _entity_binding(sub: dict[str, Any], key: str, entity: str) -> dict[str, Any]:
    return {
        "source": {"kind": "entity_state", "entity_id": entity},
        "provenance": {
            "origin": "legacy_import",
            "source_path": f"subentry:{sub.get('subentry_id')}.{key}",
            "confirmed": False,
        },
    }


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


#: A Power Signal's role -> the hub device it measures.
_SIGNAL_DEVICE = {"grid": "grid", "battery": "battery", "solar": "solar"}


def _map_subentries(
    subentries: Any,
    devices: list[dict[str, Any]],
    conflicts: list[Conflict],
    unmapped: list[dict[str, Any]],
) -> bool:
    """Subentries onto the document, in creation order (DC-004 step 2).
    Returns whether any device keeps imported control authority.

    Kept as `unmapped`, never guessed:
    - a Power Signal of role "other" (the whole house, or a circuit: the
      household's call), temperature or humidity;
    - a battery Power Signal with no battery device to bind to (a battery
      needs a capacity, DC-001);
    - topology equipment (power source, PV string, battery tower): DC-005.
    """
    by_id = {d["id"]: d for d in devices}
    taken = set(by_id) | {"site"}
    authorised = False

    def keep(sub: dict[str, Any], code: str) -> None:
        unmapped.append(
            {
                "code": code,
                "subentry_id": sub.get("subentry_id"),
                "subentry_type": sub.get("subentry_type"),
                "title": sub.get("title"),
            }
        )

    # Every sensor the hub's own devices already read (grid, battery, solar,
    # the whole house): a plain power signal on one of them is that device
    # seen again, not a circuit (test box, 7 Nov 2026: its battery and grid
    # meter signals have role "other").
    bound = {
        (b.get("source") or {}).get("entity_id")
        for d in devices
        for b in (d.get("bindings") or {}).values()
    }
    for sub in subentries:
        kind = sub.get("subentry_type")
        data = dict(sub.get("data") or {})
        sid = sub.get("subentry_id")
        if (
            kind == "power_signal"
            and _text(data.get("load_sensor"))
            and _text(data.get("load_sensor")) not in bound
            and data.get("signal_role") in (None, "other")
        ):
            # nimbus #2293 (Mark Purcell): a plain power signal on its own
            # sensor is a circuit, mapped as a Load is, so "part of" has a
            # device at each end. Nothing reads circuit devices for planning
            # before DC-006.
            kind = "load"
        if kind == "power_signal":
            role = data.get("signal_role")
            entity = _text(data.get("load_sensor"))
            if entity is None or role not in _SIGNAL_DEVICE:
                keep(sub, "unmapped_signal_role")
                continue
            target = by_id.get(_SIGNAL_DEVICE[role])
            if target is None:
                if role == "battery":
                    keep(sub, "unmapped_battery_without_capacity")
                    continue
                target = {
                    "id": role,
                    "kind": role,
                    "name": role.title(),
                    "bindings": {},
                    "constraints": {},
                }
                devices.append(target)
                by_id[role] = target
            existing = target["bindings"].get("power")
            if existing is None:
                binding = _entity_binding(sub, "load_sensor", entity)
                binding["history_subentry_id"] = sid
                target["bindings"]["power"] = binding
            elif existing["source"].get("entity_id") != entity:
                conflicts.append(
                    Conflict(
                        "conflict_role_sources",
                        f"devices.{target['id']}.bindings.power",
                        (
                            (
                                existing["provenance"]["source_path"],
                                existing["source"]["entity_id"],
                            ),
                            (f"subentry:{sid}.load_sensor", entity),
                        ),
                    )
                )
                del target["bindings"]["power"]
            else:
                existing["history_subentry_id"] = sid
                existing["provenance"].setdefault("also_source_paths", []).append(
                    f"subentry:{sid}.load_sensor"
                )
        elif kind == "load":
            # nimbus #2244 (Mark Purcell): a Load on the same sensor as the
            # whole house is the house's own load forecast, not a second
            # device. It joins load_house's power binding (its history and
            # its source path), as a power signal on that sensor does.
            entity = _text(data.get("load_sensor"))
            house_power = (
                (by_id.get("load_house") or {}).get("bindings", {}).get("power")
            )
            if (
                entity
                and house_power
                and house_power.get("source", {}).get("entity_id") == entity
            ):
                house_power.setdefault("history_subentry_id", sid)
                house_power["provenance"].setdefault("also_source_paths", []).append(
                    f"subentry:{sid}.load_sensor"
                )
                continue
            ident = _unique(_slug(sub.get("title"), "load"), taken)
            device: dict[str, Any] = {
                "id": ident,
                "kind": "load",
                "name": sub.get("title") or ident,
                "load_class": "circuit",
                "bindings": {},
                "flexibility": {"mode": "none"},
                "constraints": {},
                "history_subentry_id": sid,
            }
            entity = _text(data.get("load_sensor"))
            if entity:
                device["bindings"]["power"] = _entity_binding(
                    sub, "load_sensor", entity
                )
            start, end = data.get("schedule_start_hour"), data.get("schedule_end_hour")
            if start is not None and end is not None:
                device["constraints"]["fixed_hours"] = {
                    "start": start,
                    "end": end,
                    "expected_kw": data.get("expected_load_kw"),
                }
            # Inclusion in the whole-house total is not assumed (DC-003): the
            # household confirms it. Accounting stays inclusive on the house.
            devices.append(device)
            by_id[ident] = device
        elif kind == "battery_participant":
            name = data.get("battery_participant_name") or sub.get("title")
            ident = _unique(_slug(name, "battery"), taken)
            device = {
                "id": ident,
                "kind": "battery",
                "name": name or ident,
                "bindings": {},
                "constraints": {},
                "history_subentry_id": sid,
            }
            soc = _text(data.get("battery_participant_soc_sensor"))
            if soc:
                device["bindings"]["soc"] = _entity_binding(
                    sub, "battery_participant_soc_sensor", soc
                )
            power = _text(data.get("battery_participant_power_sensor"))
            if power:
                binding = _entity_binding(
                    sub, "battery_participant_power_sensor", power
                )
                binding["normalization"] = {
                    "target_unit": "kW",
                    "positive_direction": "discharge",
                    "native_positive_direction": "charge"
                    if data.get("battery_participant_power_positive_is_charge")
                    else "discharge",
                }
                device["bindings"]["power"] = binding
            cap = data.get("battery_participant_capacity_kwh")
            if _is_num(cap):
                device["capacity"] = {"value": cap, "unit": "kWh", "basis": "usable"}
            for key, name_ in (
                ("battery_participant_min_soc_percent", "soc_min"),
                ("battery_participant_max_soc_percent", "soc_max"),
                ("battery_participant_max_charge_kw", "charge_limit"),
                ("battery_participant_max_discharge_kw", "discharge_limit"),
            ):
                if _is_num(data.get(key)):
                    device["constraints"][name_] = data[key]
            devices.append(device)
            by_id[ident] = device
        elif kind == "controllable_load":
            name = data.get("controllable_load_name") or sub.get("title")
            ident = _unique(_slug(name, "load"), taken)
            device = {
                "id": ident,
                "kind": "load",
                "name": name or ident,
                "load_class": "appliance",
                "bindings": {},
                "flexibility": {"mode": data.get("controllable_load_kind") or "none"},
                "constraints": {},
                "history_subentry_id": sid,
            }
            power = _text(data.get("controllable_load_power_sensor"))
            if power:
                device["bindings"]["power"] = _entity_binding(
                    sub, "controllable_load_power_sensor", power
                )
            endpoint = _text(data.get("controllable_load_device_entity"))
            if endpoint:
                # Existing authority, carried across unchanged (household,
                # 18 Oct 2026): Nimbus already commands this entity.
                device["control"] = {
                    "entity_id": endpoint,
                    "authorised": True,
                    "provenance": _entity_binding(
                        sub, "controllable_load_device_entity", endpoint
                    )["provenance"],
                }
                authorised = True
            devices.append(device)
            by_id[ident] = device
        elif kind in ("power_source", "pv_string", "battery_tower"):
            keep(sub, "unmapped_topology_equipment")
        else:
            keep(sub, "unmapped_subentry")
    return authorised


# --- step 4: compatibility views and the dry run -----------------------------

#: Hub constraints -> the live number each came from (and goes back to).
_HUB_NUMBERS = {(d, c): k for d, c, k in _CONSTRAINTS}
#: Battery-participant constraints -> its subentry keys.
_PARTICIPANT_KEYS = {
    "soc_min": "battery_participant_min_soc_percent",
    "soc_max": "battery_participant_max_soc_percent",
    "charge_limit": "battery_participant_max_charge_kw",
    "discharge_limit": "battery_participant_max_discharge_kw",
}


def _write(view: dict[str, Any], path: str, value: Any) -> None:
    """Put `value` at a provenance path: options.<key> or subentry:<id>.<key>.
    `options.<key>[i]` is item i of a list setting (the summed circuits)."""
    if path.startswith("options."):
        key = path.split(".", 1)[1]
        if key.endswith("]") and "[" in key:
            name, index = key[:-1].split("[", 1)
            items = view["options"].setdefault(name, [])
            items.extend([None] * (int(index) + 1 - len(items)))
            items[int(index)] = value
            return
        view["options"][key] = value
    elif path.startswith("subentry:"):
        sid, key = path[len("subentry:") :].split(".", 1)
        view["subentries"].setdefault(sid, {})[key] = value


def with_setting_paths(document: dict[str, Any]) -> dict[str, Any]:
    """`document` with each hub binding that has no settings key given the
    key today's settings use for its role (`_ROLE_SOURCES`), the first as
    `source_path` and the rest as `also_source_paths` (DC-007 slice 1).

    A discovered site's bindings come from the Energy Dashboard or a
    provider, not from a setting, so without this `legacy_view` would write
    nothing and a new install's settings would stay empty. Only entity
    bindings are given a key: a statistic or an action has no setting."""
    out = copy.deepcopy(document)
    keys = {(_IDS[device], role): k for device, role, k in _ROLE_SOURCES}
    for device in out.get("devices") or ():
        short = next((k for k, v in _IDS.items() if v == device["id"]), None)
        if short is None:
            continue
        for role, binding in (device.get("bindings") or {}).items():
            prov = binding.setdefault("provenance", {})
            settings = keys.get((device["id"], role))
            if not settings or prov.get("source_path"):
                continue
            if not (binding.get("source") or {}).get("entity_id"):
                continue
            prov["source_path"] = f"options.{settings[0]}"
            if len(settings) > 1:
                prov["also_source_paths"] = [f"options.{k}" for k in settings[1:]]
    return out


def legacy_view(document: dict[str, Any]) -> dict[str, Any]:
    """Today's settings generated from `document`: one way, owned keys only
    (DC-004 "Compatibility views"). Each binding goes back to exactly the
    key(s) it was imported from, so a field that was empty stays empty. No
    subentry is created or removed: a device without a source subentry
    writes nothing."""
    view: dict[str, Any] = {"options": {}, "numbers": {}, "subentries": {}}
    hub_ids = set(_IDS.values())
    for device in document.get("devices") or ():
        sid = device.get("history_subentry_id")
        hub = device["id"] in hub_ids
        for binding in (device.get("bindings") or {}).values():
            prov = binding.get("provenance") or {}
            entity = (binding.get("source") or {}).get("entity_id")
            paths = [prov.get("source_path"), *(prov.get("also_source_paths") or [])]
            for path in paths:
                if path:
                    _write(view, path, entity)
            # A forecast binding's members each go back to their own key.
            for source in _member_sources(binding):
                path = (source.get("provenance") or {}).get("source_path")
                if path:
                    _write(view, path, source.get("entity_id"))
            native = (binding.get("normalization") or {}).get(
                "native_positive_direction"
            )
            if native is None or device["kind"] != "battery":
                continue
            if prov.get("source_path") == "options.solver_battery_power_sensor":
                view["options"]["solver_battery_power_positive_is_charge"] = (
                    native == "charge"
                )
            elif sid and not hub:
                view["subentries"].setdefault(sid, {})[
                    "battery_participant_power_positive_is_charge"
                ] = native == "charge"
        constraints = device.get("constraints") or {}
        capacity = (device.get("capacity") or {}).get("value")
        if hub:
            short = next((k for k, v in _IDS.items() if v == device["id"]), None)
            for name, value in constraints.items():
                key = _HUB_NUMBERS.get((short, name)) if short else None
                if key:
                    view["numbers"][key] = value
            if device["kind"] == "battery" and capacity is not None:
                view["numbers"]["solver_battery_capacity_kwh"] = capacity
            continue
        if not sid:
            continue
        sub = view["subentries"].setdefault(sid, {})
        if device["kind"] == "battery":
            for name, key in _PARTICIPANT_KEYS.items():
                if name in constraints:
                    sub[key] = constraints[name]
            if capacity is not None:
                sub["battery_participant_capacity_kwh"] = capacity
        hours = constraints.get("fixed_hours")
        if hours:
            sub["schedule_start_hour"] = hours.get("start")
            sub["schedule_end_hour"] = hours.get("end")
            sub["expected_load_kw"] = hours.get("expected_kw")
        control = device.get("control")
        if control:
            # DC-007: a revoked authority clears the entity, so the
            # controllable load stops commanding it at once.
            sub["controllable_load_device_entity"] = (
                control.get("entity_id") if control.get("authorised", True) else ""
            )
    # nimbus #2293: each circuit's "part of", from its confirmed inclusion in
    # another circuit; None for one that is in none, so a change made in
    # the setting shows as drift in `active`.
    sid_of = {
        d["id"]: d.get("history_subentry_id")
        for d in document.get("devices") or ()
        if d.get("kind") == "load" and d.get("history_subentry_id")
    }
    parent_sid: dict[Any, Any] = {}
    for r in document.get("relationships") or ():
        if r.get("kind") != "included_in_measurement" or not r.get("confirmed"):
            continue
        prov = r.get("provenance") or {}
        if str(prov.get("source_path", "")).endswith(f".{PART_OF_KEY}") and prov.get(
            "parent_subentry_id"
        ):
            parent_sid[r.get("child")] = prov["parent_subentry_id"]
        elif r.get("parent") in sid_of:
            parent_sid.setdefault(r.get("child"), sid_of[r.get("parent")])
    for device_id, sid in sid_of.items():
        view["subentries"].setdefault(sid, {})[PART_OF_KEY] = parent_sid.get(device_id)
    view["subentries"] = {k: v for k, v in view["subentries"].items() if v}
    # A list setting keeps its order; a binding removed since leaves no gap.
    if isinstance(view["options"].get(LOAD_CIRCUITS_KEY), list):
        view["options"][LOAD_CIRCUITS_KEY] = [
            e for e in view["options"][LOAD_CIRCUITS_KEY] if e is not None
        ]
    return view


def _member_sources(binding: dict[str, Any]) -> list[dict[str, Any]]:
    """The sources of a binding that carry their own provenance: a
    `sources` list's members, or a forecast binding's single source."""
    sources = binding.get("sources")
    if sources is None:
        sources = [binding.get("source") or {}]
    return [s for s in sources if isinstance(s, dict) and s.get("provenance")]


def view_writes(view: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """Only the owned keys whose current value differs from `view`, in the
    view's own shape: what writing the view would actually change. An empty
    result means the settings already are the view."""
    options = snapshot.get("options") or {}
    numbers = snapshot.get("numbers") or {}
    subs = {
        s["subentry_id"]: s.get("data") or {} for s in snapshot.get("subentries") or ()
    }
    out: dict[str, Any] = {"options": {}, "numbers": {}, "subentries": {}}
    for key, value in view.get("options", {}).items():
        if options.get(key) != value:
            out["options"][key] = value
    for key, value in view.get("numbers", {}).items():
        if numbers.get(key) != value:
            out["numbers"][key] = value
    for sid, data in view.get("subentries", {}).items():
        current = subs.get(sid)
        if current is None:
            continue  # a view never creates a subentry
        changed = {k: v for k, v in data.items() if current.get(k) != v}
        if changed:
            out["subentries"][sid] = changed
    return out


#: The live numbers a document owns: (device id, constraint) -> key, plus the
#: battery's capacity.
_OWNED_NUMBERS = {
    **{(_IDS[short], name): key for (short, name), key in _HUB_NUMBERS.items()},
    ("battery", "capacity"): "solver_battery_capacity_kwh",
}


def owned_number_keys() -> frozenset[str]:
    """Every live number the document owns (DC-004 step 5c, write-through)."""
    return frozenset(_OWNED_NUMBERS.values())


def with_number(
    document: dict[str, Any], key: str, value: float
) -> dict[str, Any] | None:
    """A copy of `document` with the owned live number `key` set to `value`,
    or None when the document does not own `key` or has no device for it.
    The slider edits the document, never a second copy (DC-004, "Number
    entities are the hard case")."""
    target = next((dk for dk, k in _OWNED_NUMBERS.items() if k == key), None)
    if target is None:
        return None
    device_id, name = target
    out = copy.deepcopy(document)
    device = next(
        (d for d in out.get("devices") or () if d.get("id") == device_id), None
    )
    if device is None:
        return None
    if name == "capacity":
        capacity = device.get("capacity")
        if not capacity:
            return None
        capacity["value"] = float(value)
    else:
        device.setdefault("constraints", {})[name] = float(value)
    return out


def drift(document: dict[str, Any], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Each owned setting whose current value differs from the document's
    view: the second master returning (DC-004, "Drift in active mode"). One
    entry per key: {part, subentry_id, key, view, current}."""
    view = legacy_view(document)
    writes = view_writes(view, snapshot)
    options = snapshot.get("options") or {}
    numbers = snapshot.get("numbers") or {}
    subs = {
        x["subentry_id"]: x.get("data") or {} for x in snapshot.get("subentries") or ()
    }
    out: list[dict[str, Any]] = []
    for key, value in writes["options"].items():
        out.append(
            {
                "part": "options",
                "subentry_id": None,
                "key": key,
                "view": value,
                "current": options.get(key),
            }
        )
    for key, value in writes["numbers"].items():
        out.append(
            {
                "part": "numbers",
                "subentry_id": None,
                "key": key,
                "view": value,
                "current": numbers.get(key),
            }
        )
    for sid, fields in writes["subentries"].items():
        for key, value in fields.items():
            out.append(
                {
                    "part": "subentries",
                    "subentry_id": sid,
                    "key": key,
                    "view": value,
                    "current": subs[sid].get(key),
                }
            )
    return out


def adopt(
    document: dict[str, Any],
    snapshot: dict[str, Any],
    part: str,
    subentry_id: str | None,
    key: str,
) -> ImportResult:
    """ "Keep my change" for one drifted key: today's settings as the document
    would generate them, except that one key keeps its current value, imported
    again. Every other drifted key stays as the document has it."""
    view = legacy_view(document)
    keep = copy.deepcopy(snapshot)
    options = dict(keep.get("options") or {})
    numbers = dict(keep.get("numbers") or {})
    for k, v in view["options"].items():
        if not (part == "options" and k == key):
            options[k] = v
    for k, v in view["numbers"].items():
        if not (part == "numbers" and k == key):
            numbers[k] = v
    for sub in keep.get("subentries") or ():
        fields = view["subentries"].get(sub["subentry_id"], {})
        data = dict(sub.get("data") or {})
        for k, v in fields.items():
            if not (
                part == "subentries" and sub["subentry_id"] == subentry_id and k == key
            ):
                data[k] = v
        sub["data"] = data
    keep["options"] = options
    keep["numbers"] = numbers
    # A binding imported from several keys keeps them all on the new value,
    # or the re-import would see two sources disagree (conflict_role_sources).
    drifted = (
        f"subentry:{subentry_id}.{key}" if part == "subentries" else f"{part}.{key}"
    )
    current = _value_at(snapshot, drifted)
    for device in document.get("devices") or ():
        for binding in (device.get("bindings") or {}).values():
            prov = binding.get("provenance") or {}
            paths = [prov.get("source_path"), *(prov.get("also_source_paths") or [])]
            if drifted in paths:
                for path in paths:
                    if path:
                        _set_at(keep, path, current)
    return import_legacy(keep)


def keeps_value(
    document: dict[str, Any],
    snapshot: dict[str, Any],
    part: str,
    subentry_id: str | None,
    key: str,
) -> bool:
    """Whether `document`'s settings give back the setting's current value
    for this one key (an absent key counts as empty)."""
    view = legacy_view(document)
    path = f"subentry:{subentry_id}.{key}" if part == "subentries" else f"{part}.{key}"
    if part == "subentries":
        wanted = view["subentries"].get(subentry_id or "", {}).get(key)
    else:
        wanted = view[part].get(key)
    return bool(
        wanted == _value_at(snapshot, path)
        or (not wanted and not _value_at(snapshot, path))
    )


def _split_path(path: str) -> tuple[str, str | None, str]:
    """`options.<key>`, `numbers.<key>` or `subentry:<id>.<key>` as
    (part, subentry id, key). Anything else is a bug, said plainly (Mark
    Purcell, #1882 review: a `numbers.` path used to fall into the subentry
    parse and fail obscurely; Keep on a drifted Solver number builds one)."""
    for part in ("options", "numbers"):
        if path.startswith(f"{part}."):
            return part, None, path.split(".", 1)[1]
    if path.startswith("subentry:") and "." in path:
        sid, key = path[len("subentry:") :].split(".", 1)
        return "subentries", sid, key
    raise ValueError(f"not a settings path: {path!r}")


def _value_at(snapshot: dict[str, Any], path: str) -> Any:
    part, sid, key = _split_path(path)
    if part != "subentries":
        return (snapshot.get(part) or {}).get(key)
    sub = next(
        (x for x in snapshot.get("subentries") or () if x["subentry_id"] == sid), None
    )
    return (sub or {}).get("data", {}).get(key)


def _set_at(snapshot: dict[str, Any], path: str, value: Any) -> None:
    part, sid, key = _split_path(path)
    if part != "subentries":
        snapshot.setdefault(part, {})[key] = value
        return
    for sub in snapshot.get("subentries") or ():
        if sub["subentry_id"] == sid:
            sub["data"] = {**(sub.get("data") or {}), key: value}


@dataclass
class Preview:
    document: dict[str, Any]
    conflicts: list[Conflict]
    unmapped: list[dict[str, Any]]
    problems: list[dc.Problem]
    #: (path, today's value, the view's value) for every owned key that would
    #: change. Empty = migration changes no consumer's input.
    effective_diff: list[tuple[str, Any, Any]]

    @property
    def clean(self) -> bool:
        return not (self.effective_diff or self.conflicts or self.problems)


_SUBENTRY_OWNED: dict[str, tuple[str, ...]] = {
    "load": (
        "load_sensor",
        PART_OF_KEY,
        "schedule_start_hour",
        "schedule_end_hour",
        "expected_load_kw",
    ),
    "power_signal": ("load_sensor",),
    "battery_participant": (
        "battery_participant_soc_sensor",
        "battery_participant_power_sensor",
        "battery_participant_power_positive_is_charge",
        "battery_participant_capacity_kwh",
        *_PARTICIPANT_KEYS.values(),
    ),
    "controllable_load": (
        "controllable_load_power_sensor",
        "controllable_load_device_entity",
    ),
}


def owned_keys(snapshot: dict[str, Any], unmapped: set[str] | None = None) -> list[str]:
    """Every key path a view may write for this snapshot. Keys outside it
    (tunables, unmapped subentries) are never touched. `unmapped` is the
    import's unmapped subentry ids, computed when not given: a plain power
    signal owns keys only when it became a circuit (#2293)."""
    if unmapped is None:
        unmapped = {str(u.get("subentry_id")) for u in import_legacy(snapshot).unmapped}
    paths = {f"options.{k}" for _d, _r, keys in _ROLE_SOURCES for k in keys}
    paths |= {f"options.{k}" for k in _SOLAR_FORECAST_KEYS}
    paths.add(f"options.{LOAD_CIRCUITS_KEY}")
    paths.add("options.solver_battery_power_positive_is_charge")
    paths |= {f"numbers.{k}" for _d, _c, k in _CONSTRAINTS}
    paths.add("numbers.solver_battery_capacity_kwh")
    for sub in snapshot.get("subentries") or ():
        kind = sub.get("subentry_type")
        keys = _SUBENTRY_OWNED.get(kind, ())
        role = (sub.get("data") or {}).get("signal_role")
        if kind == "power_signal" and role in (None, "other"):
            # A circuit (#2293), unless its sensor is a device the hub
            # already reads, which leaves it unmapped.
            mapped = str(sub.get("subentry_id")) not in unmapped
            keys = ("load_sensor", PART_OF_KEY) if mapped else ()
        elif kind == "power_signal" and role not in _SIGNAL_DEVICE:
            keys = ()  # an unmapped Power Signal is left alone
        paths |= {f"subentry:{sub.get('subentry_id')}.{k}" for k in keys}
    return sorted(paths)


def _today(snapshot: dict[str, Any], path: str) -> Any:
    options = snapshot.get("options") or {}
    if path.startswith("options."):
        return options.get(path.split(".", 1)[1])
    if path.startswith("numbers."):
        key = path.split(".", 1)[1]
        return _number(snapshot.get("numbers") or {}, options, key)
    sid, key = path[len("subentry:") :].split(".", 1)
    for sub in snapshot.get("subentries") or ():
        if sub.get("subentry_id") == sid:
            return (sub.get("data") or {}).get(key)
    return None


def _from_view(view: dict[str, Any], path: str) -> Any:
    if path.startswith("options."):
        return view["options"].get(path.split(".", 1)[1])
    if path.startswith("numbers."):
        return view["numbers"].get(path.split(".", 1)[1])
    sid, key = path[len("subentry:") :].split(".", 1)
    return view["subentries"].get(sid, {}).get(key)


def _same(a: Any, b: Any) -> bool:
    if a in (None, "", []) and b in (None, "", []):
        return True
    if a in (None, False) and b in (None, False):
        return True  # an unset flag and False mean the same to every reader
    if _is_num(a) and _is_num(b):
        return float(a) == float(b)
    return bool(a == b)


def preview(snapshot: dict[str, Any]) -> Preview:
    """The dry run (DC-004): import, generate the views, compare every owned
    key with today's value. Writes nothing."""
    res = import_legacy(snapshot)
    view = legacy_view(res.document)
    diff = [
        (path, before, after)
        for path in owned_keys(
            snapshot, {str(u.get("subentry_id")) for u in res.unmapped}
        )
        if not _same(before := _today(snapshot, path), after := _from_view(view, path))
    ]
    return Preview(res.document, res.conflicts, res.unmapped, res.problems, diff)
