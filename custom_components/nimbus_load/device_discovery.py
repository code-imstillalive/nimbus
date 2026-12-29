"""Discovery: what Home Assistant already knows, as a proposal for the
household to confirm (DC-005, docs/specs/device-contract/
005-discovery-and-provider-selection.md; nimbus #1574).

**A proposal, never a mapping.** Every binding this module returns has
`provenance.confirmed: false`. A role whose evidence is ambiguous or
insufficient gets no binding and a question instead. Nothing here stores,
commits or calls a service; a proposal becomes stored state only through
DC-004's commit, after the household confirms it (DC-R13, DC-R15).

Step 1 (this module so far): the Energy Dashboard
-------------------------------------------------
What the household already told Home Assistant's Energy Dashboard, read by
`device_resolver` (#1590), becomes:

* one Grid: its import and export energy statistics, HA's power statistic
  (`stat_rate`, positive from the grid) and its import and export price
  entities;
* one Solar per solar source (two inverters are two devices, DC-001 / F02),
  with its energy statistic and power;
* one Battery per battery source, with its charge and discharge energy, power
  (HA's sign is the contract's: positive discharging) and SoC. A battery's
  capacity is not in the Energy Dashboard, so it is always a question;
* the whole-house Load, and one Load per individual device, with its energy
  and power. `included_in_stat` becomes an `included_in_measurement`
  relationship to the device whose total contains it; a top-level device is
  included in the whole house, which is how the Energy Dashboard itself
  counts untracked consumption.

Several sources for one role (an older grid source with two import flows,
or two grid sources) are a question listing every one: list position never
decides (Mark's review of #1590). A fixed `number_energy_price` is reported,
not proposed, as `hub_options` does today: Nimbus wants a live price.

Pure: no Home Assistant import. The HA side gathers the preferences and the
registry ids (DC-005 step 5).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

try:
    from . import device_contract as dc
    from . import device_resolver as dr
except ImportError:  # loaded standalone (tests, the standalone path)
    import device_contract as dc  # type: ignore[no-redef]
    import device_resolver as dr  # type: ignore[no-redef]

# Long-term statistics the Energy Dashboard reads are hourly changes.
STATISTIC_SEMANTICS = "hourly_change"

# Question and finding codes.
Q_SEVERAL_SOURCES = "several_sources"
Q_FACT_NEEDED = "fact_needed"
F_FIXED_PRICE = "fixed_price_not_proposed"
F_INCLUDED_IN_UNKNOWN = "included_in_unknown_statistic"
F_SOLAR_FORECAST = "solar_forecast_config_entry"
F_NO_ENERGY_DASHBOARD = "no_energy_dashboard"
F_GRID_ENERGY_SUMMED = "grid_energy_summed"

_GRID_ID = "grid"
_HOUSE_ID = "load_house"


@dataclass
class Proposal:
    """DC-005 "The proposal"."""

    document: dict[str, Any]
    questions: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    problems: list[dc.Problem] = field(default_factory=list)


def _evidence(field_name: str, index: int, section: str) -> dict[str, Any]:
    return {
        "kind": dr.ENERGY_DASHBOARD,
        "section": section,
        "index": index,
        "field": field_name,
    }


def _provenance(evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "origin": "energy_dashboard",
        "confirmed": False,
        "overridden": False,
        "evidence": [evidence],
    }


def _entity(
    entity_id: str,
    evidence: dict[str, Any],
    registry_ids: Mapping[str, str],
    direction: str | None = None,
) -> dict[str, Any]:
    source: dict[str, Any] = {"kind": "entity_state", "entity_id": entity_id}
    if entity_id in registry_ids:
        source["registry_id"] = registry_ids[entity_id]
    binding: dict[str, Any] = {"source": source, "provenance": _provenance(evidence)}
    if direction is not None:
        # HA's Energy Dashboard power is already in the contract's sign
        # (device_resolver's module doc): native and canonical agree.
        binding["normalization"] = {
            "positive_direction": direction,
            "native_positive_direction": direction,
        }
    return binding


def _statistic(statistic_id: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": {
            "kind": "recorder_statistic",
            "statistic_id": statistic_id,
            "interval_semantics": STATISTIC_SEMANTICS,
        },
        "provenance": _provenance(evidence),
    }


def _slug(text: str | None, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = fallback
    return slug[:50]


def _unique(base: str, taken: set[str]) -> str:
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}_{n}", n + 1
    taken.add(candidate)
    return candidate


class _Builder:
    def __init__(self, registry_ids: Mapping[str, str]) -> None:
        self.registry_ids = registry_ids
        self.questions: list[dict[str, Any]] = []
        self.findings: list[dict[str, Any]] = []

    def one(
        self,
        device: dict[str, Any],
        role: str,
        candidates: list[tuple[str, dict[str, Any]]],
        make: Any,
    ) -> None:
        """Bind `role` when exactly one distinct source was found; ask when
        several were; do nothing when none was."""
        distinct = list(dict.fromkeys(source for source, _ev in candidates))
        if len(distinct) == 1:
            source, evidence = candidates[0]
            device["bindings"][role] = make(source, evidence)
        elif len(distinct) > 1:
            self.questions.append(
                {
                    "code": Q_SEVERAL_SOURCES,
                    "device": device["id"],
                    "role": role,
                    "candidates": [
                        {
                            "source": source,
                            "binding_source": make(source, evidence)["source"],
                            "evidence": [evidence],
                        }
                        for source, evidence in candidates
                    ],
                }
            )


def propose_from_energy_dashboard(
    prefs: Mapping[str, Any] | None,
    *,
    site: Mapping[str, Any] | None = None,
    registry_ids: Mapping[str, str] | None = None,
) -> Proposal:
    """The Energy Dashboard's preferences as a DC-005 proposal (module doc).

    `site` supplies `name`, `timezone` and `currency` from Home Assistant's
    own configuration; `registry_ids` maps an entity_id to its entity
    registry entry id, so a later rediscovery can match it after a rename
    (DC-005 decision 2)."""
    b = _Builder(registry_ids or {})
    sources = dr.parse_energy_sources(prefs)
    consumers = dr.device_consumption(prefs)
    raw_sources = [s for s in (prefs or {}).get("energy_sources") or []]
    if not sources and not consumers:
        b.findings.append(
            {
                "code": F_NO_ENERGY_DASHBOARD,
                "message": "the Energy Dashboard names no grid, solar, battery "
                "or individual device",
            }
        )

    taken = {_GRID_ID, _HOUSE_ID}
    grid: dict[str, Any] = {
        "id": _GRID_ID,
        "kind": "grid",
        "name": "Grid connection",
        "boundary": {"id": "point_of_connection", "domain": "ac", "phases": "all"},
        "bindings": {},
        "constraints": {},
    }
    taken.add("point_of_connection")
    house: dict[str, Any] = {
        "id": _HOUSE_ID,
        "kind": "load",
        "name": "Whole house",
        "load_class": "aggregate",
        "boundary": {"id": "total_end_use", "domain": "ac", "phases": "all"},
        "bindings": {},
        "flexibility": {"mode": "none"},
        "constraints": {},
    }
    taken.add("total_end_use")
    devices: list[dict[str, Any]] = [grid, house]
    relationships: list[dict[str, Any]] = [
        {"kind": "supplies", "from": _GRID_ID, "to": _HOUSE_ID}
    ]

    # --- Grid: every grid source pools into the one Grid, per role ----------
    grid_roles: dict[str, list[tuple[str, dict[str, Any]]]] = {
        "import_energy": [],
        "export_energy": [],
        "power": [],
        "import_price": [],
        "export_price": [],
    }
    for src in sources:
        if src.kind != "grid":
            continue
        for role, values, name in (
            ("import_energy", src.energy_from, "stat_energy_from"),
            ("export_energy", src.energy_to, "stat_energy_to"),
            ("power", src.rate, "stat_rate"),
            ("import_price", src.price_import, "entity_energy_price"),
            ("export_price", src.price_export, "entity_energy_price_export"),
        ):
            for value in values:
                grid_roles[role].append(
                    (value, _evidence(name, src.index, "energy_sources"))
                )
        raw = raw_sources[src.index] if src.index < len(raw_sources) else {}
        _fixed_prices(raw, src.index, b)

    regs = b.registry_ids
    for role in ("import_energy", "export_energy"):
        stats = list(dict.fromkeys(stat for stat, _ev in grid_roles[role]))
        if len(stats) > 1:
            # Home Assistant adds a grid's statistics together: they are
            # parts of one total, not alternatives. DC-001 binds one
            # statistic, so the role stays empty and the parts are named.
            b.findings.append(
                {
                    "code": F_GRID_ENERGY_SUMMED,
                    "device": grid["id"],
                    "role": role,
                    "statistic_ids": stats,
                    "message": "the Energy Dashboard adds these statistics "
                    "together for the grid; one binding cannot hold their "
                    "sum, so none is proposed",
                }
            )
            continue
        b.one(grid, role, grid_roles[role], _statistic_maker())
    b.one(grid, "power", grid_roles["power"], _entity_maker(regs, "import"))
    b.one(grid, "import_price", grid_roles["import_price"], _entity_maker(regs))
    b.one(grid, "export_price", grid_roles["export_price"], _entity_maker(regs))

    # --- Solar and Battery: one device per source ----------------------------
    for src in sources:

        def evidence(name: str, src: dr.EnergySource = src) -> dict[str, Any]:
            return _evidence(name, src.index, "energy_sources")

        if src.kind == "solar":
            device = {
                "id": _unique("solar", taken),
                "kind": "solar",
                "name": src.name or "Solar",
                "bindings": {},
                "constraints": {},
            }
            b.one(
                device,
                "energy",
                [(v, evidence("stat_energy_from")) for v in src.energy_from],
                _statistic_maker(),
            )
            b.one(
                device,
                "power",
                [(v, evidence("stat_rate")) for v in src.rate],
                _entity_maker(regs, "generation"),
            )
            for entry in src.forecast_entries:
                b.findings.append(
                    {
                        "code": F_SOLAR_FORECAST,
                        "device": device["id"],
                        "config_entry_id": entry,
                        "message": "a solar forecast integration is configured "
                        "for this source; its forecast entity is matched by a "
                        "provider profile, not by the Energy Dashboard",
                    }
                )
            devices.append(device)
            relationships.append(
                {"kind": "supplies", "from": device["id"], "to": _HOUSE_ID}
            )
        elif src.kind == "battery":
            device = {
                "id": _unique("battery", taken),
                "kind": "battery",
                "name": src.name or "Battery",
                "bindings": {},
                "constraints": {},
            }
            b.one(
                device,
                "discharge_energy",
                [(v, evidence("stat_energy_from")) for v in src.energy_from],
                _statistic_maker(),
            )
            b.one(
                device,
                "charge_energy",
                [(v, evidence("stat_energy_to")) for v in src.energy_to],
                _statistic_maker(),
            )
            b.one(
                device,
                "power",
                [(v, evidence("stat_rate")) for v in src.rate],
                _entity_maker(regs, "discharge"),
            )
            if src.soc:
                b.one(
                    device,
                    "soc",
                    [(src.soc, evidence("stat_soc"))],
                    _entity_maker(regs),
                )
            # The Energy Dashboard has no capacity, and DC-001 requires one.
            b.questions.append(
                {
                    "code": Q_FACT_NEEDED,
                    "device": device["id"],
                    "fact": "capacity",
                    "message": "how much energy the battery holds, in kWh, and "
                    "whether that is its usable or nominal capacity",
                }
            )
            devices.append(device)
            relationships.append(
                {"kind": "supplies", "from": device["id"], "to": _HOUSE_ID}
            )

    # --- Loads: the Energy Dashboard's individual devices -------------------
    by_stat: dict[str, str] = {}
    loads: list[tuple[dr.DeviceConsumption, dict[str, Any]]] = []
    for item in consumers:
        device = {
            "id": _unique(
                "load_" + _slug(item.name or item.stat.split(".", 1)[-1], "device"),
                taken,
            ),
            "kind": "load",
            "name": item.name or item.stat,
            # No load_class: the Energy Dashboard does not say whether a
            # device is a circuit or an appliance, and DC-001 does not need it.
            "bindings": {},
            "flexibility": {"mode": "none"},
            "constraints": {},
        }
        b.one(
            device,
            "energy",
            [
                (
                    item.stat,
                    _evidence("stat_consumption", item.index, "device_consumption"),
                )
            ],
            _statistic_maker(),
        )
        if item.rate:
            b.one(
                device,
                "power",
                [(item.rate, _evidence("stat_rate", item.index, "device_consumption"))],
                _entity_maker(regs, "consumption"),
            )
        by_stat.setdefault(item.stat, str(device["id"]))
        loads.append((item, device))
        devices.append(device)

    for item, device in loads:
        inclusion_evidence = _evidence(
            "included_in_stat" if item.included_in else "top_level",
            item.index,
            "device_consumption",
        )
        if item.included_in is None:
            parent = _HOUSE_ID
        elif item.included_in in by_stat and by_stat[item.included_in] != device["id"]:
            parent = by_stat[item.included_in]
        else:
            b.findings.append(
                {
                    "code": F_INCLUDED_IN_UNKNOWN,
                    "device": device["id"],
                    "statistic_id": item.included_in,
                    "message": "included_in_stat names a statistic no "
                    "proposed device owns; no inclusion is proposed",
                }
            )
            continue
        relationships.append(
            {
                "kind": "included_in_measurement",
                "child": device["id"],
                "parent": parent,
                "quantity": "consumption",
                "confirmed": False,
                "evidence": [inclusion_evidence],
            }
        )

    site_in = site or {}
    document: dict[str, Any] = {
        "schema_version": dc.SCHEMA_VERSION,
        "site": {
            "id": "site",
            "name": site_in.get("name") or "Home",
            "timezone": site_in.get("timezone"),
            "currency": site_in.get("currency"),
            # Discovery never grants control (DC-R15; DC-007 owns that).
            "control_policy": "observation_only",
        },
        "devices": devices,
        "relationships": relationships,
        "accounting": {
            "demand": {
                "mode": "inclusive",
                "root_load_id": _HOUSE_ID,
                "separate_load_ids": [],
            }
        },
        "shared_constraints": [],
    }
    return Proposal(
        document=document,
        questions=b.questions,
        findings=b.findings,
        problems=dc.validate(document),
    )


def _statistic_maker() -> Any:
    return lambda source, evidence: _statistic(source, evidence)


def _entity_maker(registry_ids: Mapping[str, str], direction: str | None = None) -> Any:
    return lambda source, evidence: _entity(source, evidence, registry_ids, direction)


def _fixed_prices(raw: Any, index: int, b: _Builder) -> None:
    if not isinstance(raw, Mapping):
        return
    places: list[tuple[str, Any]] = [
        ("number_energy_price", raw.get("number_energy_price")),
        ("number_energy_price_export", raw.get("number_energy_price_export")),
    ]
    for direction in ("flow_from", "flow_to"):
        for flow in raw.get(direction) or []:
            if isinstance(flow, Mapping):
                places.append(
                    (
                        f"{direction}.number_energy_price",
                        flow.get("number_energy_price"),
                    )
                )
    for name, value in places:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            b.findings.append(
                {
                    "code": F_FIXED_PRICE,
                    "device": _GRID_ID,
                    "evidence": _evidence(name, index, "energy_sources"),
                    "value": value,
                    "message": "a fixed price is not proposed: Nimbus plans "
                    "against a live price sensor",
                }
            )


# --- Step 2: provider profiles (DC-005 "Provider adapters and the support
# matrix") ---------------------------------------------------------------------
#
# A profile maps one integration's built-in unique_id keys to Grid roles.
# The HA side finds each configured instance's entities by unique_id and
# passes `{key: entity_id}`; a renamed entity is still found.
#
# What each row binds was read from the provider, not guessed:
# * LocalVolts v2 (purcell-lab/localvolts_v2 at b4cfbaee, sensor.py): the
#   `<entry>_current_buy_rate` and `_current_sell_rate` sensors carry a
#   `forecast` attribute of the raw per-direction rows DC-002's localvolts_v2
#   adapter reads (`direction`, `quality`, `intervalEnd`, `flexUp`);
#   `buy_flex_up` / `sell_flex_up` are the current prices pricing_autodetect
#   already proposes.
# * Amber Express: `<site>_general_price` / `_feed_in_price` carry `forecast`
#   and `detailedForecast` (DC-002's amber_express adapter).
# * Amber Electric (core): `<site>-forecasts-general` / `-forecasts-feed_in`
#   carry `forecasts` (DC-002's amberelectric adapter).

PROFILE_VERSION = 1

_LV = "localvolts_v2"
_AMBER_EXPRESS = "amber_express"
_AMBER_CORE = "amberelectric"

# profile -> ((role, key, attribute_path or None, adapter spec or None), ...)
PROFILES: dict[str, tuple[tuple[str, str, str | None, dict[str, Any] | None], ...]] = {
    _LV: (
        ("import_price", "buy_flex_up", None, None),
        ("export_price", "sell_flex_up", None, None),
        (
            "import_price_forecast",
            "current_buy_rate",
            "forecast",
            {"name": _LV, "version": 1, "field": "flexUp", "direction": "Buy"},
        ),
        (
            "export_price_forecast",
            "current_sell_rate",
            "forecast",
            {"name": _LV, "version": 1, "field": "flexUp", "direction": "Sell"},
        ),
    ),
    _AMBER_EXPRESS: (
        ("import_price", "general_price", None, None),
        ("export_price", "feed_in_price", None, None),
        (
            "import_price_forecast",
            "general_price",
            "forecast",
            {"name": _AMBER_EXPRESS, "version": 1},
        ),
        (
            "export_price_forecast",
            "feed_in_price",
            "forecast",
            {"name": _AMBER_EXPRESS, "version": 1},
        ),
    ),
    _AMBER_CORE: (
        (
            "import_price_forecast",
            "forecasts-general",
            "forecasts",
            {"name": _AMBER_CORE, "version": 1},
        ),
        (
            "export_price_forecast",
            "forecasts-feed_in",
            "forecasts",
            {"name": _AMBER_CORE, "version": 1},
        ),
    ),
}

# Recognised, but DC-001 has no role to hold what they publish yet, or the
# provider does not say enough to propose it (spec decision 3's matrix).
REPORTED_ONLY = {
    "aemo_nem": "AEMO's regional wholesale forecast extends a retail feed; "
    "DC-001 has no regional-spot role to hold it yet",
    "nem_pd7day": "PD7DAY continues a retail feed past its horizon; DC-001 "
    "has no continuation role to hold it yet (DC-002 decision 5)",
    "openadr3_ven": "OpenADR states neither its currency nor whether a price "
    "is a full tariff, so it is reported and never proposed (pricing_autodetect)",
}
# LocalVolts keys with no DC-001 role of their own: the matched P2P rate and
# the settlement history would need the export price role, which the current
# sell price already holds (DC-002's open question 2 on #1574).
_LV_NO_ROLE = ("sell_matched_cost", "p2p_settlement_history")

# --- Equipment profiles (DC-R17: one reviewed PR each) ----------------------
#
# A price profile above fills the Grid device. An equipment profile fills the
# battery, solar and Whole house devices from one inverter integration, keyed
# by the integration's own unique_id keys, so a renamed entity is still found.
#
# Sigenergy (`sigen` integration, #2514; keys read live from a real Sigenergy
# site by Mark Purcell, 12-13 Nov 2026). Its battery power reads positive while
# CHARGING, measured on that site for this key: the sign is set per key, never
# assumed for every Sigenergy model. Grid power has no single native sensor
# there: import and export are two magnitudes, each positive only while its
# own direction flows and 0 otherwise (checked live against the plant's
# importing/exporting binary sensors, 13 Nov 2026), so they fill the Grid's
# separate `import_power` and `export_power` roles.
_SIGEN = "sigen"

EQUIPMENT_PROFILE_VERSION = 1

# profile -> ((device kind, role, key, native positive direction or None), ...)
EQUIPMENT_PROFILES: dict[str, tuple[tuple[str, str, str, str | None], ...]] = {
    _SIGEN: (
        (
            "battery",
            "power",
            "sigen_inverter_inverter_ess_charge_discharge_power",
            "charge",
        ),
        ("battery", "soc", "sigen_plant_plant_ess_soc", None),
        ("solar", "power", "sigen_plant_plant_photovoltaic_power", "generation"),
        ("load", "power", "sigen_plant_plant_total_load_power", "consumption"),
        ("grid", "import_power", "sigen_plant_plant_grid_import_power", "import"),
        ("grid", "export_power", "sigen_plant_plant_grid_export_power", "export"),
    ),
}

# The contract's own positive direction for each signed (kind, role).
_CANONICAL_DIRECTION = {
    ("battery", "power"): "discharge",
    ("solar", "power"): "generation",
    ("load", "power"): "consumption",
    ("grid", "import_power"): "import",
    ("grid", "export_power"): "export",
}

# Keys an equipment profile recognises but binds to no role, and why.
_EQUIPMENT_NO_ROLE: dict[str, dict[str, str]] = {
    _SIGEN: {
        "sigen_plant_plant_consumed_power": "a second meter of the whole "
        "house; the Whole house device's power is the plant's Total Load, so "
        "this one is not bound (set it as the whole-house cross-check, or a "
        "Power Signal with the Whole house role, if you want it)",
    },
}

F_PROFILE_SEVERAL = "profile_several_instances"
F_PROFILE_REPORTED = "profile_reported_only"
F_PROFILE_NO_ROLE = "profile_key_has_no_role"
F_PROFILE_UNKNOWN = "profile_unknown"


def _identity(binding: Mapping[str, Any]) -> tuple[Any, ...]:
    source = binding.get("source") or {}
    adapter = source.get("adapter") or {}
    return (
        source.get("kind"),
        source.get("entity_id") or source.get("statistic_id"),
        source.get("attribute_path"),
        adapter.get("name"),
        adapter.get("field"),
        adapter.get("direction"),
    )


def _profile_binding(
    profile: str,
    instance: str,
    key: str,
    entity_id: str,
    path: str | None,
    adapter: dict[str, Any] | None,
    registry_ids: Mapping[str, str],
) -> dict[str, Any]:
    source: dict[str, Any] = (
        {"kind": "entity_state", "entity_id": entity_id}
        if path is None
        else {
            "kind": "entity_attribute",
            "entity_id": entity_id,
            "attribute_path": path,
            "adapter": dict(adapter or {}),
        }
    )
    if entity_id in registry_ids:
        source["registry_id"] = registry_ids[entity_id]
    binding: dict[str, Any] = {
        "source": source,
        "provenance": {
            "origin": "provider_profile",
            "confirmed": False,
            "overridden": False,
            "evidence": [
                {
                    "kind": "provider_profile",
                    "profile": profile,
                    "profile_version": PROFILE_VERSION,
                    "instance": instance,
                    "key": key,
                }
            ],
        },
    }
    if path is not None:
        binding["normalization"] = {"quality": "forecast"}
    return binding


def _candidate(binding: Mapping[str, Any]) -> dict[str, Any]:
    source = binding["source"]
    out = {
        "source": source.get("entity_id") or source.get("statistic_id"),
        "binding_source": copy.deepcopy(source),
        "evidence": copy.deepcopy(binding["provenance"]["evidence"]),
    }
    # A forecast's quality, so accepting the candidate keeps it.
    if binding.get("normalization"):
        out["normalization"] = copy.deepcopy(binding["normalization"])
    return out


def add_provider_profiles(
    proposal: Proposal,
    detected: Sequence[Mapping[str, Any]],
    *,
    registry_ids: Mapping[str, str] | None = None,
) -> Proposal:
    """`proposal` with each detected provider profile's Grid roles added
    (DC-005 step 2). `detected` is one item per configured instance:
    `{"profile": name, "instance": its config entry or site, "keys": {key:
    entity_id}}`.

    A profile with more than one instance proposes nothing (spec: "several =
    ambiguous"). A role that already holds a different source, from the
    Energy Dashboard or another profile, becomes a question listing every one
    and loses its binding; the same source twice is corroboration, both
    pieces of evidence kept."""
    regs = registry_ids or {}
    document = copy.deepcopy(proposal.document)
    questions = copy.deepcopy(proposal.questions)
    findings = copy.deepcopy(proposal.findings)
    grid = next(d for d in document["devices"] if d["kind"] == "grid")

    instances: dict[str, list[Mapping[str, Any]]] = {}
    for item in detected:
        instances.setdefault(str(item.get("profile")), []).append(item)

    candidates: dict[str, list[dict[str, Any]]] = {}
    for role, binding in grid["bindings"].items():
        candidates.setdefault(role, []).append(binding)
    for profile, items in sorted(instances.items()):
        names = sorted(str(i.get("instance")) for i in items)
        if profile in REPORTED_ONLY:
            findings.append(
                {
                    "code": F_PROFILE_REPORTED,
                    "profile": profile,
                    "instances": names,
                    "message": REPORTED_ONLY[profile],
                }
            )
            continue
        if profile in EQUIPMENT_PROFILES:
            continue  # _add_equipment_profiles
        if profile not in PROFILES:
            findings.append(
                {
                    "code": F_PROFILE_UNKNOWN,
                    "profile": profile,
                    "instances": names,
                    "message": "not in the support matrix; its roles stay manual",
                }
            )
            continue
        if len(items) > 1:
            findings.append(
                {
                    "code": F_PROFILE_SEVERAL,
                    "profile": profile,
                    "instances": names,
                    "message": "more than one is configured; nothing is "
                    "proposed rather than guessing which one the site uses",
                }
            )
            continue
        (item,) = items
        keys = item.get("keys") or {}
        for role, key, path, adapter in PROFILES[profile]:
            entity_id = keys.get(key)
            if isinstance(entity_id, str) and entity_id:
                candidates.setdefault(role, []).append(
                    _profile_binding(
                        profile,
                        str(item.get("instance")),
                        key,
                        entity_id,
                        path,
                        adapter,
                        regs,
                    )
                )
        if profile == _LV:
            findings.extend(
                {
                    "code": F_PROFILE_NO_ROLE,
                    "profile": profile,
                    "key": key,
                    "entity_id": keys[key],
                    "message": "the P2P matched rate and settlement have no "
                    "DC-001 role of their own yet; the export price role holds "
                    "the current sell price",
                }
                for key in _LV_NO_ROLE
                if isinstance(keys.get(key), str) and keys[key]
            )

    # A role step 1 already asked about stays a question: a profile's source
    # joins its candidates, it never settles them.
    asked = {
        q["role"]: q
        for q in questions
        if q.get("code") == Q_SEVERAL_SOURCES and q.get("device") == grid["id"]
    }
    bindings: dict[str, Any] = {}
    for role, found in candidates.items():
        if role in asked:
            known = {
                _identity({"source": c.get("binding_source") or {}})
                for c in asked[role]["candidates"]
            }
            for b in found:
                if _identity(b) not in known:
                    known.add(_identity(b))
                    asked[role]["candidates"].append(_candidate(b))
            continue
        groups: dict[tuple[Any, ...], dict[str, Any]] = {}
        for binding in found:
            ident = _identity(binding)
            if ident in groups:
                groups[ident]["provenance"]["evidence"].extend(
                    copy.deepcopy(binding["provenance"]["evidence"])
                )
            else:
                groups[ident] = copy.deepcopy(binding)
        if len(groups) == 1:
            bindings[role] = next(iter(groups.values()))
            continue
        questions.append(
            {
                "code": Q_SEVERAL_SOURCES,
                "device": grid["id"],
                "role": role,
                "candidates": [_candidate(b) for b in groups.values()],
            }
        )
    grid["bindings"] = bindings

    # After the Grid's price roles are settled above, which rebuilds its
    # bindings: an equipment profile's grid roles (a Sigenergy plant's import
    # and export power) join them here instead of being dropped by it.
    _add_equipment_profiles(document, questions, findings, instances, regs)
    return Proposal(
        document=document,
        questions=questions,
        findings=findings,
        problems=dc.validate(document),
    )


def _equipment_identity(binding: Mapping[str, Any]) -> tuple[Any, ...]:
    """`_identity` plus the sensor's native sign: the same sensor named
    twice with opposite signs is a disagreement, never corroboration."""
    norm = binding.get("normalization") or {}
    return (*_identity(binding), norm.get("native_positive_direction"))


def _equipment_binding(
    profile: str,
    instance: str,
    kind: str,
    role: str,
    key: str,
    entity_id: str,
    native: str | None,
    registry_ids: Mapping[str, str],
) -> dict[str, Any]:
    source: dict[str, Any] = {"kind": "entity_state", "entity_id": entity_id}
    if entity_id in registry_ids:
        source["registry_id"] = registry_ids[entity_id]
    binding: dict[str, Any] = {
        "source": source,
        "provenance": {
            "origin": "provider_profile",
            "confirmed": False,
            "overridden": False,
            "evidence": [
                {
                    "kind": "provider_profile",
                    "profile": profile,
                    "profile_version": EQUIPMENT_PROFILE_VERSION,
                    "instance": instance,
                    "key": key,
                }
            ],
        },
    }
    canonical = _CANONICAL_DIRECTION.get((kind, role))
    if canonical is not None and native is not None:
        binding["normalization"] = {
            "positive_direction": canonical,
            "native_positive_direction": native,
        }
    return binding


def _equipment_device(
    document: dict[str, Any], questions: list[dict[str, Any]], kind: str
) -> dict[str, Any]:
    """The proposal's device of `kind` (the Whole house for a load), or a new
    one supplying the house when the Energy Dashboard named none.

    Assumes at most one device of `kind` exists going in: with two (say two
    batteries), it binds to the first rather than asking which. True today,
    since discovery makes one battery and one solar device and a profile runs
    for one instance only; a profile that can meet several must ask instead
    (Mark Purcell, #2523 review)."""
    devices = document["devices"]
    if kind == "load":
        return next(d for d in devices if d["id"] == _HOUSE_ID)
    found = next((d for d in devices if d["kind"] == kind), None)
    if found is not None:
        return found
    taken = {str(d["id"]) for d in devices}
    device: dict[str, Any] = {
        "id": _unique(kind, taken),
        "kind": kind,
        "name": kind.title(),
        "bindings": {},
        "constraints": {},
    }
    devices.append(device)
    document.setdefault("relationships", []).append(
        {"kind": "supplies", "from": device["id"], "to": _HOUSE_ID}
    )
    if kind == "battery":
        questions.append(
            {
                "code": Q_FACT_NEEDED,
                "device": device["id"],
                "fact": "capacity",
                "message": "how much energy the battery holds, in kWh, and "
                "whether that is its usable or nominal capacity",
            }
        )
    return device


def _add_equipment_profiles(
    document: dict[str, Any],
    questions: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    instances: Mapping[str, Sequence[Mapping[str, Any]]],
    regs: Mapping[str, str],
) -> None:
    """Each single-instance equipment profile's roles, joined to the device
    that holds them. A role the Energy Dashboard already filled with the same
    sensor and sign is corroborated; a different sensor or sign becomes a
    question listing both, as a price profile's does."""
    for profile, items in sorted(instances.items()):
        if profile not in EQUIPMENT_PROFILES:
            continue
        if len(items) != 1:
            findings.append(
                {
                    "code": F_PROFILE_SEVERAL,
                    "profile": profile,
                    "instances": sorted(str(i.get("instance")) for i in items),
                    "message": "more than one is configured; nothing is "
                    "proposed rather than guessing which one the site uses",
                }
            )
            continue
        (item,) = items
        keys = item.get("keys") or {}
        instance = str(item.get("instance"))
        for kind, role, key, native in EQUIPMENT_PROFILES[profile]:
            entity_id = keys.get(key)
            if not (isinstance(entity_id, str) and entity_id):
                continue
            device = _equipment_device(document, questions, kind)
            new = _equipment_binding(
                profile, instance, kind, role, key, entity_id, native, regs
            )
            asked = next(
                (
                    q
                    for q in questions
                    if q.get("code") == Q_SEVERAL_SOURCES
                    and q.get("device") == device["id"]
                    and q.get("role") == role
                ),
                None,
            )
            if asked is not None:
                asked["candidates"].append(_candidate(new))
                continue
            current = device["bindings"].get(role)
            if current is None:
                device["bindings"][role] = new
            elif _equipment_identity(current) == _equipment_identity(new):
                current["provenance"]["evidence"].extend(
                    copy.deepcopy(new["provenance"]["evidence"])
                )
            else:
                del device["bindings"][role]
                questions.append(
                    {
                        "code": Q_SEVERAL_SOURCES,
                        "device": device["id"],
                        "role": role,
                        "candidates": [_candidate(current), _candidate(new)],
                    }
                )
        _add_derived_grid_power(document, questions, profile, instance)
        for key, why in _EQUIPMENT_NO_ROLE.get(profile, {}).items():
            if isinstance(keys.get(key), str) and keys[key]:
                findings.append(
                    {
                        "code": F_PROFILE_NO_ROLE,
                        "profile": profile,
                        "key": key,
                        "entity_id": keys[key],
                        "message": why,
                    }
                )


def _add_derived_grid_power(
    document: dict[str, Any],
    questions: list[dict[str, Any]],
    profile: str,
    instance: str,
) -> None:
    """The Grid's net `power` as import minus export (DC-R16 `derived`, the
    registered `difference`), when an equipment profile filled both and
    nothing else gives the net: no sensor of its own, and no open question
    about one. Readiness and observation read the net, so without this a
    site with only the two magnitudes would need a template helper."""
    grid = next(d for d in document["devices"] if d["kind"] == "grid")
    bindings = grid["bindings"]
    if "power" in bindings or not {"import_power", "export_power"} <= set(bindings):
        return
    if any(
        q.get("code") == Q_SEVERAL_SOURCES
        and q.get("device") == grid["id"]
        and q.get("role") == "power"
        for q in questions
    ):
        return
    bindings["power"] = {
        "source": {
            "kind": "derived",
            "calculation": "difference",
            "depends_on": [f"{grid['id']}.import_power", f"{grid['id']}.export_power"],
        },
        "provenance": {
            "origin": "derived",
            "confirmed": False,
            "overridden": False,
            "evidence": [
                {
                    "kind": "provider_profile",
                    "profile": profile,
                    "profile_version": EQUIPMENT_PROFILE_VERSION,
                    "instance": instance,
                    "derived_from": ["import_power", "export_power"],
                }
            ],
        },
    }


# --- Step 3: history pairing (DC-005 "Evidence", decision 4) -----------------
#
# Only for a device whose energy the proposal binds but whose power it does
# not: the Energy Dashboard named a counter and no `stat_rate`. #1590's
# `match_power_sensor` integrates each candidate power sensor hour by hour
# against that counter, both signs. History may not decide alone (the spec's
# evidence table), so even a clean match is a question to confirm, with its
# error and sign; it never becomes a binding here.

Q_CONFIRM_MATCH = "confirm_history_match"
F_PAIRING = "history_pairing_inconclusive"

# kind -> (role the positive counter fills, role the opposite one fills)
_PAIRING_COUNTERS = {
    "grid": ("import_energy", "export_energy"),
    "battery": ("discharge_energy", "charge_energy"),
    "solar": ("energy", None),
    "load": ("energy", None),
}
_OPPOSITE = {
    "import": "export",
    "discharge": "charge",
    "generation": "consumption",
    "consumption": "generation",
}


def pairing_targets(proposal: Proposal) -> dict[str, tuple[str, str | None]]:
    """{device id: (positive counter statistic, opposite counter or None)}
    for every device that has energy but no power: what the HA side must
    fetch history for, and for which devices it must offer candidates."""
    out: dict[str, tuple[str, str | None]] = {}
    for device in proposal.document["devices"]:
        roles = _PAIRING_COUNTERS.get(device["kind"])
        bindings = device.get("bindings") or {}
        if roles is None or "power" in bindings:
            continue
        stats = [
            (bindings.get(role) or {}).get("source", {}).get("statistic_id")
            if role
            else None
            for role in roles
        ]
        if stats[0]:
            out[device["id"]] = (stats[0], stats[1])
    return out


def add_history_pairing(
    proposal: Proposal,
    candidates: Mapping[str, Mapping[str, dr.Series]],
    statistics: Mapping[str, dr.Series],
    start: Any,
    end: Any,
    *,
    registry_ids: Mapping[str, str] | None = None,
) -> Proposal:
    """`proposal` with a question or a finding for each pairing target
    (`pairing_targets`). `candidates[device_id]` are the power sensors the HA
    side offers for that device (the same HA device narrows the search, never
    decides it); `statistics` holds each counter's history over [start, end).
    A device asked about already, or offered no candidates, is left alone."""
    regs = registry_ids or {}
    document = copy.deepcopy(proposal.document)
    questions = copy.deepcopy(proposal.questions)
    findings = copy.deepcopy(proposal.findings)
    asked = {(q.get("device"), q.get("role")) for q in questions}
    kinds = {d["id"]: d["kind"] for d in document["devices"]}

    for device_id, (out_stat, in_stat) in sorted(pairing_targets(proposal).items()):
        offered = candidates.get(device_id)
        if not offered or (device_id, "power") in asked:
            continue
        energy_out = statistics.get(out_stat)
        energy_in = statistics.get(in_stat) if in_stat else None
        if energy_out is None or (in_stat and energy_in is None):
            findings.append(
                {
                    "code": F_PAIRING,
                    "device": device_id,
                    "status": dr.INSUFFICIENT,
                    "reason": "no counter history to compare against",
                }
            )
            continue
        match = dr.match_power_sensor(
            offered, start, end, energy_out=energy_out, energy_in=energy_in
        )
        direction = CANONICAL_POWER_DIRECTION[kinds[device_id]]
        evidence = {
            "kind": "history_pairing",
            "window": [str(start), str(end)],
            "status": match.status,
            "error": match.error,
            "ranking": [list(r) for r in match.ranking],
        }
        if match.status == dr.CANDIDATE and match.entity_id is not None:
            native = direction if match.sign != -1 else _OPPOSITE[direction]
            source: dict[str, Any] = {
                "kind": "entity_state",
                "entity_id": match.entity_id,
            }
            if match.entity_id in regs:
                source["registry_id"] = regs[match.entity_id]
            questions.append(
                {
                    "code": Q_CONFIRM_MATCH,
                    "device": device_id,
                    "role": "power",
                    "candidates": [
                        {
                            "source": match.entity_id,
                            "binding_source": source,
                            "normalization": {
                                "positive_direction": direction,
                                "native_positive_direction": native,
                            },
                            "evidence": [evidence],
                        }
                    ],
                }
            )
        elif match.status == dr.AMBIGUOUS:
            questions.append(
                {
                    "code": Q_SEVERAL_SOURCES,
                    "device": device_id,
                    "role": "power",
                    "candidates": [
                        {
                            "source": entity_id,
                            "binding_source": {
                                "kind": "entity_state",
                                "entity_id": entity_id,
                                **(
                                    {"registry_id": regs[entity_id]}
                                    if entity_id in regs
                                    else {}
                                ),
                            },
                            "evidence": [evidence],
                        }
                        for entity_id, _err in match.ranking
                        if _err <= match.error + dr.TIE_ABS
                    ],
                }
            )
        else:
            findings.append(
                {
                    "code": F_PAIRING,
                    "device": device_id,
                    "status": match.status,
                    "reason": match.reason,
                }
            )
    return Proposal(
        document=document,
        questions=questions,
        findings=findings,
        problems=dc.validate(document),
    )


CANONICAL_POWER_DIRECTION = {
    kind: dc.CANONICAL_ROLE_DIRECTION[(kind, "power")]
    for kind in ("grid", "battery", "solar", "load")
}


# --- Step 4: rediscovery against a stored document (DC-005 "Rediscovery") ----
#
# A fresh proposal is compared with the stored document and turned into a
# list of differences. Nothing is applied: a difference is shown, and only
# the household's confirmation (step 5, DC-004's commit) changes the store.
#
# * Identity is DC-001's: the registry id where both sides have one, else
#   entity_id plus attribute path, else statistic id. Never entity_id alone
#   when a registry id says otherwise, and never list position (decision 2).
# * A confirmed binding is never replaced: a different discovered source is
#   an `alternative`, shown with its evidence (decision 5).
# * A device is matched by the sources it shares with a stored device of the
#   same kind; the Grid and the whole-house load are the site's own. A
#   discovered device matching no stored one is `new_device`; one matching
#   two is a question. A stored device discovery no longer sees is reported,
#   never removed: absence of evidence is not removal.

D_FILL = "fill"
D_ALTERNATIVE = "alternative"
D_RENAMED = "renamed"
D_NEW_DEVICE = "new_device"
D_NOT_SEEN = "not_seen"
Q_REPLACED = "replaced_equipment"
Q_DEVICE_MATCH = "device_match_ambiguous"


# --- Grid direction: import is the counter that rises at night ---------------
#
# The Energy Dashboard's grid pairing is copied as it is. On the reference
# household (14 Nov 2026) it had import and export reversed, so discovery
# proposed them reversed too. In the small hours a house with no solar output
# imports; it rarely exports. So when the counter proposed as export rose
# clearly more overnight than the one proposed as import, on most nights,
# the two are swapped in the proposal and a finding says why.

F_GRID_REVERSED = "grid_import_export_reversed"
#: Local hours counted as "night": no solar, after the evening peak.
NIGHT_HOURS = (1, 5)
#: Nights needed before the pairing is judged at all.
MIN_NIGHTS = 3
#: The export counter must rise at least this many times the import one.
REVERSED_RATIO = 3.0
#: kWh the export counter must rise over the nights counted, so a quiet
#: meter's noise is never read as a reversal.
MIN_NIGHT_KWH = 1.0


def night_rise(
    series: Sequence[tuple[Any, float | None]], local: Any
) -> dict[Any, float]:
    """kWh a counter rose in each night's NIGHT_HOURS, by local date. Drops
    (a daily counter's midnight reset, a restart) are not counted."""
    out: dict[Any, float] = {}
    prev: tuple[Any, float] | None = None
    for when, value in series:
        if value is None:
            prev = None
            continue
        t = local(when)
        if prev is not None:
            pt = local(prev[0])
            in_window = NIGHT_HOURS[0] <= pt.hour < NIGHT_HOURS[1] and (
                NIGHT_HOURS[0] <= t.hour < NIGHT_HOURS[1]
            )
            if in_window and pt.date() == t.date() and value > prev[1]:
                out[t.date()] = out.get(t.date(), 0.0) + (value - prev[1])
            elif in_window and pt.date() == t.date():
                out.setdefault(t.date(), 0.0)
        prev = (when, value)
    return out


def grid_energy_pair(proposal: Proposal) -> tuple[str, str] | None:
    """The statistic ids proposed for the grid's import and export energy,
    when both are proposed."""
    grid = next(
        (d for d in proposal.document.get("devices", []) if d.get("kind") == "grid"),
        None,
    )
    if grid is None:
        return None
    ids = []
    for role in ("import_energy", "export_energy"):
        source = ((grid.get("bindings") or {}).get(role) or {}).get("source") or {}
        if source.get("kind") != "recorder_statistic" or not source.get("statistic_id"):
            return None
        ids.append(str(source["statistic_id"]))
    return ids[0], ids[1]


def check_grid_direction(
    proposal: Proposal,
    histories: Mapping[str, Sequence[tuple[Any, float | None]]],
    local: Any,
) -> Proposal:
    """`proposal` with the grid's import and export energy swapped when the
    counter proposed as export clearly rose more at night, and a finding
    saying so. Unchanged otherwise, or with too little history to tell."""
    pair = grid_energy_pair(proposal)
    if pair is None:
        return proposal
    imp_id, exp_id = pair
    if not histories.get(imp_id) or not histories.get(exp_id):
        return proposal  # one counter has no history at all: nothing to compare
    imp = night_rise(histories[imp_id], local)
    exp = night_rise(histories[exp_id], local)
    # Home Assistant records a counter only when it changes, so a counter
    # that stayed flat all night has no night of its own: that night is 0.
    nights = sorted(set(imp) | set(exp))
    if len(nights) < MIN_NIGHTS:
        return proposal
    imp_total = sum(imp.get(n, 0.0) for n in nights)
    exp_total = sum(exp.get(n, 0.0) for n in nights)
    export_ahead = sum(1 for n in nights if exp.get(n, 0.0) > imp.get(n, 0.0))
    if not (
        exp_total >= MIN_NIGHT_KWH
        and exp_total >= REVERSED_RATIO * imp_total
        and export_ahead * 2 > len(nights)
    ):
        return proposal
    out = copy.deepcopy(proposal)
    grid = next(d for d in out.document["devices"] if d.get("kind") == "grid")
    bindings = grid["bindings"]
    bindings["import_energy"], bindings["export_energy"] = (
        bindings["export_energy"],
        bindings["import_energy"],
    )
    evidence = {
        "kind": "night_direction",
        "nights": len(nights),
        "rose_kwh": {imp_id: round(imp_total, 3), exp_id: round(exp_total, 3)},
    }
    for role in ("import_energy", "export_energy"):
        bindings[role].setdefault("provenance", {}).setdefault("evidence", []).append(
            dict(evidence)
        )
    out.findings.append(
        {
            "code": F_GRID_REVERSED,
            "device": grid["id"],
            "import_energy": exp_id,
            "export_energy": imp_id,
            "nights": len(nights),
            "message": f"the Energy Dashboard has the grid's import and export "
            f"the other way round: over {len(nights)} nights, {exp_id} rose "
            f"{exp_total:.1f} kWh between {NIGHT_HOURS[0]:02d}:00 and "
            f"{NIGHT_HOURS[1]:02d}:00 and {imp_id} {imp_total:.1f} kWh, when a "
            f"house imports, so {exp_id} is proposed as import and {imp_id} as "
            f"export. Worth correcting in the Energy Dashboard too",
        }
    )
    return out


@dataclass
class Rediscovery:
    differences: list[dict[str, Any]] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    # Discovered devices the household already said are part of a stored one
    # (`LINKED_SOURCES`), so the answer can be shown and taken back.
    linked: list[dict[str, Any]] = field(default_factory=list)


def _same_source(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if a.get("registry_id") and b.get("registry_id"):
        return a["registry_id"] == b["registry_id"]
    if a.get("entity_id") or b.get("entity_id"):
        return (a.get("entity_id"), a.get("attribute_path")) == (
            b.get("entity_id"),
            b.get("attribute_path"),
        )
    return a.get("statistic_id") is not None and a.get("statistic_id") == b.get(
        "statistic_id"
    )


def _sources(device: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    # A summed binding (one setting, several strings) counts each of its parts.
    return [
        s
        for b in (device.get("bindings") or {}).values()
        for s in ((b or {}).get("sources") or [(b or {}).get("source") or {}])
    ]


#: A stored device's other known sources: what the household said is part of
#: it, though it is not what the device is bound to (one string of a solar
#: system, a second counter of the same battery). Read only to recognise it.
LINKED_SOURCES = "linked_sources"

#: A device of these kinds is often listed more than once in the Energy
#: Dashboard under other sensors (per string, per inverter, per counter), so
#: one that shares no source with a stored device of its kind may still be it.
_MAY_BE_KINDS = ("solar", "battery")


def _shares(sources: Sequence[Mapping[str, Any]], found: Mapping[str, Any]) -> bool:
    return any(_same_source(s, f) for s in sources for f in _sources(found))


def _linked(device: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list(device.get(LINKED_SOURCES) or [])


#: Words that say what a sensor measures, not which load it measures.
_MEASURE_WORDS = frozenset(
    (
        "sensor",
        "power",
        "energy",
        "consumption",
        "consumed",
        "usage",
        "used",
        "total",
        "active",
        "import",
        "kwh",
        "wh",
        "kw",
        "w",
        "watt",
        "watts",
        "current",
        "daily",
        "today",
    )
)


def _sensor_ids(device: Mapping[str, Any]) -> set[str]:
    ids = (s.get("entity_id") or s.get("statistic_id") for s in _sources(device))
    return {str(i) for i in ids if i}


def _stems(device: Mapping[str, Any]) -> set[str]:
    """What a load is called, in its name and its sensors' ids, without the
    words for what is measured: `sensor.pool_pump_power` and
    `sensor.pool_pump_energy` are both "pool pump"."""
    texts = [device.get("name")] + [i.split(".", 1)[-1] for i in _sensor_ids(device)]
    out = set()
    for text in texts:
        words = re.split(r"[^a-z0-9]+", str(text or "").lower())
        stem = " ".join(w for w in words if w and w not in _MEASURE_WORDS)
        if re.search(r"[a-z]", stem):
            out.add(stem)
    return out


def _loads_it_may_be(
    found: Mapping[str, Any],
    loads: Sequence[Mapping[str, Any]],
    equipment: Mapping[str, str],
) -> list[Mapping[str, Any]]:
    """The stored loads a discovered one may be. A home has many loads, so its
    kind alone is no reason to ask. The best evidence decides: the very same
    sensor (bound as a statistic in one and as an entity in the other), else
    the same name, else a name with all the other's words in it ("Oven", "CB-PW
    Oven") or sensors of one Home Assistant device (`equipment`)."""
    ids = _sensor_ids(found)
    if same := [d for d in loads if ids & _sensor_ids(d)]:
        return same
    called = _stems(found)
    if named := [d for d in loads if called & _stems(d)]:
        return named

    def owners(device: Mapping[str, Any]) -> set[str]:
        return {equipment[i] for i in _sensor_ids(device) if i in equipment}

    def alike(device: Mapping[str, Any]) -> bool:
        pairs = [
            (set(a.split()), set(b.split())) for a in called for b in _stems(device)
        ]
        return any(a <= b or b <= a for a, b in pairs)

    mine = owners(found)
    return [d for d in loads if alike(d) or mine & owners(d)]


def _site_device(device: Mapping[str, Any]) -> str | None:
    if device.get("kind") == "grid":
        return "grid"
    if device.get("kind") == "load" and device.get("load_class") == "aggregate":
        return "house"
    return None


def rediscover(
    stored: Mapping[str, Any],
    proposal: Proposal,
    *,
    present_registry_ids: frozenset[str] | None = None,
    equipment: Mapping[str, str] | None = None,
) -> Rediscovery:
    """The differences between `stored` (a DC-001 document) and a fresh
    `proposal` (section comment above). `present_registry_ids` are the entity
    registry entries that exist now, so a stored source whose entry has gone
    can be told from one that was merely renamed; without it, replaced
    equipment is never inferred. `equipment` is entity id -> the Home
    Assistant device it belongs to, for `_loads_it_may_be()`."""
    out = Rediscovery(
        questions=copy.deepcopy(proposal.questions),
        findings=copy.deepcopy(proposal.findings),
    )
    stored_devices = list(stored.get("devices") or [])
    matched_stored: set[str] = set()
    # proposal device id -> the stored device it is, so a question about it
    # names the device the household has, not discovery's own id.
    as_stored: dict[str, str] = {}
    pairs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []

    for found in proposal.document["devices"]:
        site = _site_device(found)
        if site is not None:
            matches = [d for d in stored_devices if _site_device(d) == site]
        else:
            same_kind = [
                d
                for d in stored_devices
                if d.get("kind") == found["kind"] and _site_device(d) is None
            ]
            # What a device is bound to says more than what was linked to it.
            matches = [d for d in same_kind if _shares(_sources(d), found)] or [
                d for d in same_kind if _shares(_linked(d), found)
            ]
        if len(matches) > 1:
            out.questions.append(
                {
                    "code": Q_DEVICE_MATCH,
                    "device": found["id"],
                    "stored_devices": sorted(d["id"] for d in matches),
                    "message": "this discovered device shares sources with more "
                    "than one stored device",
                }
            )
            continue
        if not matches:
            if site is None:
                new = {"kind": D_NEW_DEVICE, "device": copy.deepcopy(found)}
                if found["kind"] in _MAY_BE_KINDS and same_kind:
                    # No shared source does not make it another device: the
                    # household says which (`same_device`, or a new one).
                    new["may_be"] = [
                        {"id": d["id"], "name": d.get("name") or d["id"]}
                        for d in same_kind
                    ]
                out.differences.append(new)
            continue
        (target,) = matches
        matched_stored.add(target["id"])
        as_stored[found["id"]] = target["id"]
        if _shares(_linked(target), found):
            out.linked.append(
                {"device": copy.deepcopy(found), "stored_device": target["id"]}
            )
        pairs.append((target, found))

    # A load already found by its own sensor is not also another one.
    unseen = [
        d
        for d in stored_devices
        if d.get("kind") == "load"
        and _site_device(d) is None
        and d["id"] not in matched_stored
    ]
    for new in out.differences:
        if new["kind"] == D_NEW_DEVICE and new["device"]["kind"] == "load":
            maybe = _loads_it_may_be(new["device"], unseen, equipment or {})
            if maybe:
                new["may_be"] = [
                    {"id": d["id"], "name": d.get("name") or d["id"]} for d in maybe
                ]

    for target, found in pairs:
        # Several discovered devices that are one stored device are parts of
        # it: a part's sensor is never offered as the whole's.
        parts = sum(t["id"] == target["id"] for t, _f in pairs) > 1 or any(
            (b or {}).get("sources") for b in (target.get("bindings") or {}).values()
        )
        _compare_bindings(
            target,
            found,
            present_registry_ids,
            out,
            renames_only=parts and _site_device(target) is None,
        )

    # Only an empty role is proposed into. A "which one" about a role the
    # stored device already binds becomes an alternative per other candidate
    # (decision 5), so answering it can never replace the stored binding.
    by_id = {d["id"]: d for d in stored_devices}
    kept: list[dict[str, Any]] = []
    for question in out.questions:
        target = by_id.get(as_stored.get(question.get("device") or "", ""))
        held = ((target or {}).get("bindings") or {}).get(question.get("role"))
        if (
            question.get("code") not in (Q_SEVERAL_SOURCES, Q_CONFIRM_MATCH)
            or target is None
            or held is None
        ):
            kept.append(question)
            continue
        old = held.get("source") or {}
        offered: set[Any] = set()
        for cand in question.get("candidates") or ():
            new = cand.get("binding_source")
            if (
                not new
                or _same_source(old, new)
                or cand.get("source") in offered
                or any(_same_source(s, new) for s in _linked(target))
            ):
                continue
            offered.add(cand.get("source"))
            out.differences.append(
                {
                    "kind": D_ALTERNATIVE,
                    "device": target["id"],
                    "role": question["role"],
                    "stored_source": copy.deepcopy(old),
                    "stored_confirmed": bool(
                        (held.get("provenance") or {}).get("confirmed")
                    ),
                    # Whole, so a sign or forecast normalization is kept.
                    "candidate": copy.deepcopy(dict(cand)),
                }
            )
    out.questions = kept

    for question in out.questions:
        if question.get("device") in as_stored:
            question["device"] = as_stored[question["device"]]
    for device in stored_devices:
        if device["id"] not in matched_stored and _site_device(device) is None:
            out.findings.append(
                {
                    "code": D_NOT_SEEN,
                    "device": device["id"],
                    "message": "discovery did not find this device's sources; "
                    "it stays as stored",
                }
            )
    return out


def _compare_bindings(
    stored: Mapping[str, Any],
    found: Mapping[str, Any],
    present: frozenset[str] | None,
    out: Rediscovery,
    *,
    renames_only: bool = False,
) -> None:
    have = stored.get("bindings") or {}
    linked = _linked(stored)
    for role, binding in (found.get("bindings") or {}).items():
        new = binding.get("source") or {}
        old_binding = have.get(role)
        if old_binding is None:
            if renames_only:
                continue
            out.differences.append(
                {
                    "kind": D_FILL,
                    "device": stored["id"],
                    "role": role,
                    "binding": copy.deepcopy(binding),
                }
            )
            continue
        old = old_binding.get("source") or {}
        if _same_source(old, new):
            if old.get("entity_id") and old.get("entity_id") != new.get("entity_id"):
                out.differences.append(
                    {
                        "kind": D_RENAMED,
                        "device": stored["id"],
                        "role": role,
                        "registry_id": old.get("registry_id"),
                        "stored_entity_id": old.get("entity_id"),
                        "entity_id": new.get("entity_id"),
                    }
                )
            continue
        if renames_only or any(_same_source(s, new) for s in linked):
            continue  # already answered: it is part of this device
        gone = (
            present is not None
            and old.get("registry_id") is not None
            and old["registry_id"] not in present
        )
        if gone:
            out.questions.append(
                {
                    "code": Q_REPLACED,
                    "device": stored["id"],
                    "role": role,
                    "stored_source": copy.deepcopy(old),
                    "candidate": _candidate(binding),
                    "message": "the stored source no longer exists and discovery "
                    "found another; confirm it is the replacement",
                }
            )
            continue
        out.differences.append(
            {
                "kind": D_ALTERNATIVE,
                "device": stored["id"],
                "role": role,
                "stored_source": copy.deepcopy(old),
                "stored_confirmed": bool(
                    (old_binding.get("provenance") or {}).get("confirmed")
                ),
                "candidate": _candidate(binding),
            }
        )


# --- Step 5: applying the household's confirmation (pure) --------------------
#
# A confirmation names what the household accepted, by what discovery
# offered: a difference (`fill`, `renamed`, `alternative`, `new_device`) or a
# question's candidate (`several_sources`, `confirm_history_match`,
# `replaced_equipment`). Anything not offered is refused, and one refusal
# refuses the whole confirmation: it is applied completely or not at all.
# Each accepted binding is `confirmed: true`; its evidence is kept.

R_NOT_OFFERED = "not_offered"
R_CAPACITY_NEEDED = "capacity_needed"
R_UNKNOWN_DEVICE = "unknown_device"
R_CHOSEN_TWICE = "chosen_twice"

# Two more choices, about a discovered device rather than one of its roles:
# it is a stored device already (`stored_device` names which), and taking
# that answer back so it is asked about again.
C_SAME_DEVICE = "same_device"
C_UNLINK = "unlink"

# Where an accepted binding came from, in DC-001's provenance vocabulary. A
# history match has no origin of its own in DC-001: the household chose it,
# so it is recorded as `manual` with the history evidence kept beside it.
_ORIGIN = {
    "energy_dashboard": "energy_dashboard",
    "provider_profile": "provider_profile",
    "history_pairing": "manual",
}


def _accepted(candidate: Mapping[str, Any]) -> dict[str, Any]:
    evidence = copy.deepcopy(candidate.get("evidence") or [])
    kind = evidence[0].get("kind") if evidence else None
    binding: dict[str, Any] = {
        "source": copy.deepcopy(candidate["binding_source"]),
        "provenance": {
            "origin": _ORIGIN.get(str(kind), "manual"),
            "confirmed": True,
            "overridden": False,
            "evidence": evidence,
        },
    }
    if candidate.get("normalization"):
        binding["normalization"] = copy.deepcopy(candidate["normalization"])
    return binding


def _confirmed(binding: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(binding))
    out.setdefault("provenance", {})
    out["provenance"]["confirmed"] = True
    out["provenance"].setdefault("overridden", False)
    return out


def _link(
    rediscovery: Rediscovery,
    devices: Mapping[Any, dict[str, Any]],
    found_id: Any,
    choice: Mapping[str, Any],
    choices: Sequence[Mapping[str, Any]],
    changed: list[tuple[Any, Any]],
) -> bool:
    """Record a discovered device as part of the stored one the household named.
    Its sources are remembered, never put in place of one the device has. Only
    when it is the single one in question of its kind do its other roles fill
    empty ones: one of several may be a part, and a part is not the whole. A
    home has many loads, so for them "several" is several said to be this one."""
    unsure = [
        d
        for d in rediscovery.differences
        if d["kind"] == D_NEW_DEVICE and d.get("may_be")
    ]
    offer = next((d for d in unsure if d["device"]["id"] == found_id), None)
    if offer is None or choice.get("stored_device") not in [
        m["id"] for m in offer["may_be"]
    ]:
        return False
    found = offer["device"]
    target = devices[choice["stored_device"]]
    known = target.setdefault(LINKED_SOURCES, [])
    known.extend(
        copy.deepcopy(dict(s))
        for s in _sources(found)
        if not any(_same_source(k, s) for k in known)
    )
    if found["kind"] == "load":
        several = [
            c
            for c in choices
            if c.get("kind") == C_SAME_DEVICE and c.get("stored_device") == target["id"]
        ]
    else:
        several = [d for d in unsure if d["device"]["kind"] == found["kind"]]
    alone = len(several) == 1
    if alone and not any(
        x["stored_device"] == target["id"] for x in rediscovery.linked
    ):
        have = target.setdefault("bindings", {})
        for role, binding in (found.get("bindings") or {}).items():
            if role not in have:
                have[role] = _confirmed(binding)
                changed.append((target["id"], role))
    return True


def _unlink(
    rediscovery: Rediscovery, devices: Mapping[Any, dict[str, Any]], found_id: Any
) -> bool:
    """Take back a link: its sources are forgotten, with any role `_link`
    filled from them (before the link the device held none of them)."""
    link = next((x for x in rediscovery.linked if x["device"]["id"] == found_id), None)
    if link is None:
        return False
    target = devices[link["stored_device"]]
    gone = _sources(link["device"])
    left = [s for s in _linked(target) if not any(_same_source(s, g) for g in gone)]
    if left:
        target[LINKED_SOURCES] = left
    else:
        target.pop(LINKED_SOURCES, None)
    target["bindings"] = {
        r: b
        for r, b in (target.get("bindings") or {}).items()
        if not any(_same_source((b or {}).get("source") or {}, g) for g in gone)
    }
    return True


def apply_confirmation(
    stored: Mapping[str, Any],
    rediscovery: Rediscovery,
    choices: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[str, str]]]:
    """(new document, refusals, changed (device, role) pairs).

    Each choice is `{"kind", "device", "role", "entity_id"}`; a `new_device`
    choice names the discovered device by `device` (its proposed id) and, for
    a battery, carries `capacity: {value, unit, basis}`; a `same_device` one
    names the stored device it is by `stored_device`. With any refusal the
    document returned is `stored`, unchanged."""
    document = copy.deepcopy(dict(stored))
    devices = {d["id"]: d for d in document.get("devices") or []}
    refusals: list[dict[str, Any]] = []
    changed: list[tuple[Any, Any]] = []

    def refuse(choice: Mapping[str, Any], reason: str) -> None:
        refusals.append({"choice": dict(choice), "reason": reason})

    placed: set[Any] = set()  # discovered devices this confirmation has placed
    for choice in choices:
        kind = choice.get("kind")
        device_id = choice.get("device")
        role = choice.get("role")
        entity_id = choice.get("entity_id")

        if kind in (D_NEW_DEVICE, C_SAME_DEVICE):
            if device_id in placed:
                refuse(choice, R_CHOSEN_TWICE)
                continue
            placed.add(device_id)

        if kind == C_SAME_DEVICE:
            if not _link(rediscovery, devices, device_id, choice, choices, changed):
                refuse(choice, R_NOT_OFFERED)
            continue

        if kind == C_UNLINK:
            if not _unlink(rediscovery, devices, device_id):
                refuse(choice, R_NOT_OFFERED)
            continue

        if kind == D_NEW_DEVICE:
            offer = next(
                (
                    d["device"]
                    for d in rediscovery.differences
                    if d["kind"] == D_NEW_DEVICE and d["device"]["id"] == device_id
                ),
                None,
            )
            if offer is None:
                refuse(choice, R_NOT_OFFERED)
                continue
            device = copy.deepcopy(offer)
            if device["kind"] == "battery":
                capacity = choice.get("capacity")
                if not isinstance(capacity, Mapping):
                    refuse(choice, R_CAPACITY_NEEDED)
                    continue
                device["capacity"] = dict(capacity)
            device["id"] = _unique(device["id"], set(devices))
            device["bindings"] = {
                r: _confirmed(b) for r, b in (device.get("bindings") or {}).items()
            }
            document.setdefault("devices", []).append(device)
            devices[device["id"]] = device
            changed.extend((device["id"], r) for r in device["bindings"])
            continue

        if device_id not in devices:
            refuse(choice, R_UNKNOWN_DEVICE)
            continue
        target = devices[device_id]

        if kind == D_RENAMED:
            offer = next(
                (
                    d
                    for d in rediscovery.differences
                    if d["kind"] == D_RENAMED
                    and (d["device"], d["role"]) == (device_id, role)
                    and d["entity_id"] == entity_id
                ),
                None,
            )
            if offer is None:
                refuse(choice, R_NOT_OFFERED)
                continue
            target["bindings"][role]["source"]["entity_id"] = entity_id
            changed.append((device_id, role))
            continue

        if kind == D_FILL:
            offer = next(
                (
                    d
                    for d in rediscovery.differences
                    if d["kind"] == D_FILL
                    and (d["device"], d["role"]) == (device_id, role)
                    and (
                        d["binding"]["source"].get("entity_id")
                        or d["binding"]["source"].get("statistic_id")
                    )
                    == entity_id
                ),
                None,
            )
            if offer is None:
                refuse(choice, R_NOT_OFFERED)
                continue
            target.setdefault("bindings", {})[role] = _confirmed(offer["binding"])
            changed.append((device_id, role))
            continue

        candidate: Mapping[str, Any] | None = None
        if kind == D_ALTERNATIVE:
            candidate = next(
                (
                    d["candidate"]
                    for d in rediscovery.differences
                    if d["kind"] == D_ALTERNATIVE
                    and (d["device"], d["role"]) == (device_id, role)
                    and d["candidate"]["source"] == entity_id
                ),
                None,
            )
        elif kind == Q_REPLACED:
            candidate = next(
                (
                    q["candidate"]
                    for q in rediscovery.questions
                    if q.get("code") == Q_REPLACED
                    and (q["device"], q["role"]) == (device_id, role)
                    and q["candidate"]["source"] == entity_id
                ),
                None,
            )
        elif kind in (Q_SEVERAL_SOURCES, Q_CONFIRM_MATCH):
            candidate = next(
                (
                    c
                    for q in rediscovery.questions
                    if q.get("code") == kind
                    and (q.get("device"), q.get("role")) == (device_id, role)
                    for c in q.get("candidates") or ()
                    if c.get("source") == entity_id and c.get("binding_source")
                ),
                None,
            )
        if candidate is None:
            refuse(choice, R_NOT_OFFERED)
            continue
        target.setdefault("bindings", {})[role] = _accepted(candidate)
        changed.append((device_id, role))

    if refusals:
        return copy.deepcopy(dict(stored)), refusals, []
    return document, [], changed


# --- DC-007 slice 1: a new install's answers -----------------------------------

#: The devices a new install always keeps: DC-R01's minimal valid site.
_ALWAYS_KEPT = frozenset({_GRID_ID, _HOUSE_ID})


def ask_for_sensors(
    proposal: Proposal,
    found: Mapping[str, Sequence[str]],
    *,
    registry_ids: Mapping[str, str] | None = None,
) -> Proposal:
    """`proposal` with a question for each essential reading it has no source
    for, listing `found`: {"soc": [...], "load": [...]}, sensors of the same
    integration as the Energy Dashboard's own meters.

    27 Dec 2026, a brand-new install walked through: the Energy Dashboard names
    no battery level and no house power, so a new owner was told "nothing bound
    yet" while both sensors sat beside the meters it did name. They are offered,
    never assumed: a name is a hint, the owner decides."""
    regs = registry_ids or {}
    questions = copy.deepcopy(proposal.questions)
    asked = {(q.get("device"), q.get("role")) for q in questions}

    def candidate(entity_id: str, direction: str | None) -> dict[str, Any]:
        source = {"kind": "entity_state", "entity_id": entity_id}
        if entity_id in regs:
            source["registry_id"] = regs[entity_id]
        out: dict[str, Any] = {
            "source": entity_id,
            "binding_source": source,
            "evidence": [{"kind": "same_integration"}],
        }
        if direction:
            out["normalization"] = {
                "positive_direction": direction,
                "native_positive_direction": direction,
            }
        return out

    for kind, role, key, direction in (
        ("load", "power", "load", "consumption"),
        ("battery", "soc", "soc", None),
    ):
        offered = list(dict.fromkeys(found.get(key) or ()))
        for device in proposal.document.get("devices") or ():
            if (
                not offered
                or device.get("kind") != kind
                or (kind == "load" and device.get("id") != _HOUSE_ID)
                or role in (device.get("bindings") or {})
                or (device.get("id"), role) in asked
            ):
                continue
            questions.append(
                {
                    "code": Q_SEVERAL_SOURCES,
                    "device": device["id"],
                    "role": role,
                    "candidates": [candidate(e, direction) for e in offered],
                }
            )
    return Proposal(
        document=proposal.document,
        questions=questions,
        findings=proposal.findings,
        problems=proposal.problems,
    )


def answer_proposal(
    proposal: Proposal,
    keep: Collection[str],
    answers: Mapping[int, Any],
) -> dict[str, Any]:
    """The document a new install confirms (DC-007 slice 1): `proposal`'s,
    with only the devices in `keep` (the grid and the house are always kept),
    and each answered question applied.

    `answers` maps a question's index in `proposal.questions` to:
    - for `several_sources` and `confirm_history_match`: the chosen
      candidate's `source`, or None to leave the role as proposed;
    - for `fact_needed` (capacity): `{"value": kWh, "basis": "usable" |
      "nominal"}`, or None to leave it unset.

    Every binding that remains is marked confirmed: the household saw it and
    kept it. Relationships to a device that was not kept are dropped."""
    document = copy.deepcopy(proposal.document)
    kept = set(keep) | _ALWAYS_KEPT
    document["devices"] = [d for d in document.get("devices") or () if d["id"] in kept]
    by_id = {d["id"]: d for d in document["devices"]}

    def _ends(rel: Mapping[str, Any]) -> list[Any]:
        return [rel[k] for k in ("from", "to", "parent", "child") if k in rel] + list(
            rel.get("devices") or ()
        )

    document["relationships"] = [
        r
        for r in document.get("relationships") or ()
        if all(end in by_id for end in _ends(r))
    ]
    for index, answer in answers.items():
        if answer is None or not 0 <= index < len(proposal.questions):
            continue
        question = proposal.questions[index]
        device = by_id.get(question.get("device"))
        if device is None:
            continue
        if question.get("code") == Q_FACT_NEEDED:
            if question.get("fact") == "capacity" and isinstance(answer, Mapping):
                device["capacity"] = {
                    "value": float(answer["value"]),
                    "unit": "kWh",
                    "basis": str(answer.get("basis") or "usable"),
                }
            continue
        candidate = next(
            (
                c
                for c in question.get("candidates") or ()
                if c.get("source") == answer and c.get("binding_source")
            ),
            None,
        )
        if candidate is not None:
            device.setdefault("bindings", {})[question["role"]] = _accepted(candidate)
    for device in document["devices"]:
        device["bindings"] = {
            role: _confirmed(b) for role, b in (device.get("bindings") or {}).items()
        }
    return document
