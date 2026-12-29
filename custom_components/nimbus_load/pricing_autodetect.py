"""Find a LocalVolts v2 install and propose Nimbus's pricing profile from it
(nimbus #1550, LocalVolts first).

A household should not have to know which of LocalVolts v2's ~27 sensors feed
which Solver field. Picking them by hand is how a tester ended up with P2P
missing from his plan entirely: he set the P2P matched-rate sensor but not the
price forecast array, and without the array Nimbus prices on its generic path,
which does not read the matched rate at all.

What this does
--------------
* **Detects** a configured, loaded `localvolts_v2` config entry and resolves
  each sensor by its integration and its built-in unique_id,
  `<config entry id>_<key>` -- never by entity_id, which a household can
  rename (the reference household's own LV v2 sensors came up as
  `sensor.hallway_zone_...` after an area assignment and were renamed back).
* **Proposes, and applies only on confirmation** (nimbus #1686, Mark
  Purcell). Proposals cover EMPTY fields only and are listed under Configure
  -> Review pricing suggestions, as field: current -> proposed with their
  source. Nothing is written until the household submits that step. The
  Solver settings wizard shows saved values only, so saving it for an
  unrelated reason can never commit a proposal. A field the household has
  set, to anything, is never proposed for, even while its entity is missing
  (startup, an integration reload): that is reported, not replaced.
* **Tells the household** at startup when LocalVolts v2 is installed and a
  profile field is still empty, and when a matched-rate sensor is set without
  a price forecast array (the trap above). It changes no configuration.
* **More than one LocalVolts v2 account** (several NMIs) is ambiguous: nothing
  is proposed, rather than guessing which site the Solver should plan.

The profile is the one the reference household and the LV v2 maintainer
agreed on #1550 (6 Oct 2026): five fields, each a distinct role. That is the
whole Basic contract.

#1537 adds one TRANSITIONAL binding outside it (`LV_V2_OPTIONAL_PROFILE`): the
second P2P matched-rate source, proposed from LV v2's Sell P2P Matched Cost
(`haeo_feed.py` key `sell_matched_cost`). It is a legacy binding for one Grid
pricing role, kept until the provider profile (#1574, PR #1585) carries both
projections of the matched rate itself. It is never counted as missing, never
notified about, and never needed to finish setup.

AEMO NEM Data (nimbus #1578)
----------------------------
`aemo_nem`'s regional 30-minute forecast is a WHOLESALE price. Nimbus reads
it in any price field (it is often a feed-in price, and with network fees a
buy price), but proposes it for one field only: the regional spot forecast,
which extends a retail feed past its own horizon. Whether a household's own
tariff passes spot through is not something Nimbus can see, so it never
pre-fills the import or export price with it. Same rules as above: detected by config entry and the entity's
built-in unique_id (`sensor.aemo_nem_<region>_current_30min_forecast`, set
once at creation, so a renamed entity is still found), proposed only where
the field is empty, never overwritten, and only when a price forecast array
is set (the one path that reads the field). With several regions configured, the
one matching the home's NEM region (the Companion App geocode) is proposed;
if that does not single one out, nothing is.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import known_sources, sensor_discovery
from .const import (
    CONF_SOLVER_EXPORT_PRICE_SENSOR,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_3,
    CONF_SOLVER_FLAT_FEE_RATE,
    CONF_SOLVER_IMPORT_PRICE_SENSOR,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_3,
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
    CONF_SOLVER_NETWORK_FEE_1_RATE,
    CONF_SOLVER_NETWORK_FEE_2_RATE,
    CONF_SOLVER_NETWORK_FEE_3_RATE,
    CONF_SOLVER_NETWORK_FEE_DEFAULT_RATE,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
)
from .price_intervals import (
    AEMO_NEM_DOMAIN,
    AEMO_NEM_FORECAST_KEY,
    AMBER_CORE_DOMAIN,
    AMBER_EXPRESS_DOMAIN,
    OPENADR_DOMAIN,
    PD7DAY_DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

LV_V2_DOMAIN = "localvolts_v2"

# Solver field -> LocalVolts v2 sensor key (its unique_id suffix). Ordered as
# the household sees them: Grid Prices step, then Sources step.
LV_V2_PROFILE: dict[str, str] = {
    CONF_SOLVER_IMPORT_PRICE_SENSOR: "buy_flex_up",
    CONF_SOLVER_EXPORT_PRICE_SENSOR: "sell_flex_up",
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR: "flex_up_forecast",
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR: "current_sell_rate",
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR: "p2p_settlement_history",
}

# nimbus #1537: transitional, optional bindings. Pre-filled where empty like
# the profile above, but outside the Basic contract: not counted in the
# startup "fields are empty" notification, so an install never has to set one.
LV_V2_OPTIONAL_PROFILE: dict[str, str] = {
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2: "sell_matched_cost",
    # nimbus #1786: the site's loss-factor codes (LV v2 2.13.0, metadata
    # sensors, disabled by default -- pre-filled once the household enables
    # them; a disabled entity is skipped below).
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR: "metadata_tni",
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR: "metadata_dlf",
}

NOTIFY_DETECTED_ID = "nimbus_localvolts_v2_detected"
NOTIFY_AEMO_DETECTED_ID = "nimbus_aemo_nem_detected"
NOTIFY_AMBER_EXPRESS_DETECTED_ID = "nimbus_amber_express_detected"
NOTIFY_AMBER_CORE_DETECTED_ID = "nimbus_amber_electric_detected"
NOTIFY_OPENADR_DETECTED_ID = "nimbus_openadr_detected"
NOTIFY_P2P_TRAP_ID = "nimbus_p2p_matched_rate_without_price_array"
NOTIFY_MISSING_ID = "nimbus_pricing_entity_missing"
NOTIFY_FEES_DOUBLED_ID = "nimbus_fees_on_top_of_flex_up"

# Every fee Nimbus adds on top of the import price (solver_inputs/prices.py).
_FEE_RATE_KEYS = (
    CONF_SOLVER_NETWORK_FEE_DEFAULT_RATE,
    CONF_SOLVER_NETWORK_FEE_1_RATE,
    CONF_SOLVER_NETWORK_FEE_2_RATE,
    CONF_SOLVER_NETWORK_FEE_3_RATE,
    CONF_SOLVER_FLAT_FEE_RATE,
)


def detect_localvolts_v2_profile(hass: HomeAssistant) -> dict[str, str]:
    """Solver field -> entity_id for every profile sensor this install's
    LocalVolts v2 actually provides, or {} if there is no single loaded
    LocalVolts v2 entry. A sensor an older LV v2 release does not have
    (Flex Up Forecast arrived in 2.8.0, Sell Flex Up in 2.9.0) is simply
    absent from the result; a disabled entity is skipped. Includes the
    transitional LV_V2_OPTIONAL_PROFILE bindings, for pre-fill only."""
    entries = [
        e
        for e in hass.config_entries.async_entries(LV_V2_DOMAIN)
        # ConfigEntryState.LOADED, compared by value so this module needs no
        # config_entries import (keeps the flow's unit-test stubs unchanged).
        if getattr(e.state, "value", e.state) == "loaded"
    ]
    if len(entries) != 1:
        if len(entries) > 1:
            _LOGGER.debug(
                "Nimbus: %d LocalVolts v2 entries; not proposing a pricing "
                "profile, the site is ambiguous",
                len(entries),
            )
        return {}
    entry_id = entries[0].entry_id
    registry = er.async_get(hass)
    found: dict[str, str] = {}
    for field, key in {**LV_V2_PROFILE, **LV_V2_OPTIONAL_PROFILE}.items():
        entity_id = registry.async_get_entity_id(
            "sensor", LV_V2_DOMAIN, f"{entry_id}_{key}"
        )
        if entity_id is None:
            continue
        reg_entry = registry.async_get(entity_id)
        if reg_entry is not None and reg_entry.disabled_by is not None:
            continue
        found[field] = entity_id
    return found


def _registry_candidates(
    hass: HomeAssistant, domain: str, matches: Any
) -> dict[str, str]:
    """unique_id -> entity_id for the enabled sensors of every loaded
    `domain` entry whose built-in unique_id satisfies `matches`: the one
    registry lookup every source-finding path shares (nimbus #1994)."""
    return known_sources.registry_sensors(hass, domain, matches)


def _one_for_home_region(
    hass: HomeAssistant, candidates: dict[str, str], label: str
) -> str | None:
    """The single candidate, or with several (one per configured region) the
    one whose unique_id names the home's NEM region; else None rather than
    a guessed region."""
    if len(candidates) > 1:
        region, _ = sensor_discovery.resolve_geocoded_region_and_prefix(
            hass.states.async_all("sensor"),
            (hass.config.latitude, hass.config.longitude),
        )
        if region:
            tag = f"_{region.lower()}_"
            candidates = {u: e for u, e in candidates.items() if tag in u.lower()}
    if len(candidates) != 1:
        if candidates:
            _LOGGER.debug(
                "Nimbus: %d %s regional forecasts and no single home region; "
                "not proposing one",
                len(candidates),
                label,
            )
        return None
    return next(iter(candidates.values()))


def detect_aemo_nem_forecast(hass: HomeAssistant) -> dict[str, str]:
    """{CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR: entity_id} for the AEMO
    NEM Data regional 30-minute forecast this install should use, or {}.

    Candidates are the enabled `current_30min_forecast` sensors of every
    loaded `aemo_nem` entry, found through the entity registry by their
    built-in unique_id. One candidate is proposed as is. Several (one per
    configured region) are narrowed to the home's NEM region; anything
    still not unique proposes nothing rather than a guessed region."""
    entity_id = _one_for_home_region(
        hass,
        _registry_candidates(
            hass,
            AEMO_NEM_DOMAIN,
            lambda uid: uid.endswith(f"_{AEMO_NEM_FORECAST_KEY}"),
        ),
        "AEMO NEM Data",
    )
    return {CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR: entity_id} if entity_id else {}


# NEM PD7DAY's days 1-7 regional spot forecast, `nem_pd7day_<region>_forecast`
# (sensor.py, PD7DayForecastSensor). Not the `_forecast_days27` continuation,
# and not a tariff sensor: those are a different horizon and a different basis.
_PD7DAY_FORECAST_UID = re.compile(r"nem_pd7day_[a-z]+\d_forecast")


def detect_pd7day_forecast(hass: HomeAssistant) -> dict[str, str]:
    """{CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR: entity_id} for NEM
    PD7DAY's days 1-7 regional spot forecast, or {}. Same rules as AEMO NEM
    Data: registry unique_id, enabled, loaded, home region when several."""
    entity_id = _one_for_home_region(
        hass,
        _registry_candidates(
            hass,
            PD7DAY_DOMAIN,
            lambda uid: _PD7DAY_FORECAST_UID.fullmatch(uid) is not None,
        ),
        "NEM PD7DAY",
    )
    return {CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR: entity_id} if entity_id else {}


def detect_amber_express_profile(hass: HomeAssistant) -> dict[str, str]:
    """{import field: general price, export field: feed-in price} from a
    single Amber Express site, or {} (nimbus #1580).

    These are the household's own retail prices, so unlike a wholesale
    forecast they are proposed for the import and export price fields --
    only where empty, like every proposal here. Found by integration and
    built-in unique_id (`<site>_general_price`, `<site>_feed_in_price`).
    More than one site is ambiguous: nothing is proposed. A field whose
    sensor is missing or disabled is simply absent from the result."""
    found = _registry_candidates(
        hass,
        AMBER_EXPRESS_DOMAIN,
        lambda uid: uid.endswith(("_general_price", "_feed_in_price")),
    )
    sites = {
        uid.removesuffix(suffix)
        for uid in found
        for suffix in ("_general_price", "_feed_in_price")
        if uid.endswith(suffix)
    }
    if len(sites) != 1:
        if len(sites) > 1:
            _LOGGER.debug(
                "Nimbus: %d Amber Express sites; not proposing prices", len(sites)
            )
        return {}
    site = next(iter(sites))
    out: dict[str, str] = {}
    if f"{site}_general_price" in found:
        out[CONF_SOLVER_IMPORT_PRICE_SENSOR] = found[f"{site}_general_price"]
    if f"{site}_feed_in_price" in found:
        out[CONF_SOLVER_EXPORT_PRICE_SENSOR] = found[f"{site}_feed_in_price"]
    return out


def detect_amber_core_profile(hass: HomeAssistant) -> dict[str, str]:
    """{import field: general forecast, export field: feed-in forecast} from
    a single Home Assistant core Amber Electric site, or {} (nimbus #1579).

    Found by integration and built-in unique_id
    (`<site>-forecasts-general`, `<site>-forecasts-feed_in`): the FORECAST
    sensors, whose `forecasts` rows Nimbus reads, not the current-price
    ones. Controlled load is not an import price for the whole site and is
    never proposed. More than one site proposes nothing."""
    found = _registry_candidates(
        hass,
        AMBER_CORE_DOMAIN,
        lambda uid: uid.endswith(("-forecasts-general", "-forecasts-feed_in")),
    )
    sites = {uid.rsplit("-forecasts-", 1)[0] for uid in found}
    if len(sites) != 1:
        if len(sites) > 1:
            _LOGGER.debug(
                "Nimbus: %d Amber Electric sites; not proposing prices", len(sites)
            )
        return {}
    site = next(iter(sites))
    out: dict[str, str] = {}
    if f"{site}-forecasts-general" in found:
        out[CONF_SOLVER_IMPORT_PRICE_SENSOR] = found[f"{site}-forecasts-general"]
    if f"{site}-forecasts-feed_in" in found:
        out[CONF_SOLVER_EXPORT_PRICE_SENSOR] = found[f"{site}-forecasts-feed_in"]
    return out


def detect_openadr_price_sensors(hass: HomeAssistant) -> dict[str, list[str]]:
    """{"import": [...], "export": [...]} entity_ids of every enabled OpenADR
    3 VEN price sensor (nimbus #1583), by integration and built-in unique_id
    (`<entry>_<program>_price` / `..._export_price`). Reported, never
    pre-filled: OpenADR states neither currency nor whether a price is a full
    tariff or an incentive added to one."""
    found = _registry_candidates(
        hass, OPENADR_DOMAIN, lambda uid: uid.endswith("_price")
    )
    out: dict[str, list[str]] = {"import": [], "export": []}
    for uid, entity_id in sorted(found.items()):
        out["export" if uid.endswith("_export_price") else "import"].append(entity_id)
    return out


def detect_pd7day_tariff_pair(hass: HomeAssistant) -> dict[str, str]:
    """{import field: tariff, export field: export tariff} for a single NEM
    PD7DAY network tariff, or {} (household, 20 Oct 2026).

    A tariff sensor's `value` is PD7DAY's own retail estimate (calibrated
    spot plus that tariff's network component), a price forecast to compare
    with the provider's. Found by integration and built-in unique_id
    (`<entry>_<region>_<distributor>_<code>_tariff`, `..._export_tariff`).
    With more than one import tariff configured nothing is proposed: which
    one the site's meter is on is the household's to say."""
    found = _registry_candidates(
        hass, PD7DAY_DOMAIN, lambda uid: uid.endswith("_tariff")
    )
    imports = {u: e for u, e in found.items() if not u.endswith("_export_tariff")}
    if len(imports) != 1:
        if imports:
            _LOGGER.debug(
                "Nimbus: %d NEM PD7DAY import tariffs; not proposing one",
                len(imports),
            )
        return {}
    uid, entity_id = next(iter(imports.items()))
    out = {CONF_SOLVER_IMPORT_PRICE_SENSOR: entity_id}
    export = found.get(uid.removesuffix("_tariff") + "_export_tariff")
    if export:
        out[CONF_SOLVER_EXPORT_PRICE_SENSOR] = export
    return out


#: Sources 3 and 4 of the Grid Prices step, in order (household, 20 Oct
#: 2026): (import field, export field).
_EXTRA_SOURCE_SLOTS = (
    (CONF_SOLVER_IMPORT_PRICE_SENSOR_2, CONF_SOLVER_EXPORT_PRICE_SENSOR_2),
    (CONF_SOLVER_IMPORT_PRICE_SENSOR_3, CONF_SOLVER_EXPORT_PRICE_SENSOR_3),
)
_ALL_PRICE_FIELDS = (
    CONF_SOLVER_IMPORT_PRICE_SENSOR,
    CONF_SOLVER_EXPORT_PRICE_SENSOR,
    *(f for pair in _EXTRA_SOURCE_SLOTS for f in pair),
)


def _extra_source_proposals(
    filled: dict[str, Any], profiles: list[tuple[str, dict[str, str]]]
) -> list[tuple[str, str, str]]:
    """Each detected price profile not already in use, placed in the first
    empty extra-source slot (sources 3, then 4), so a site whose provider is
    one integration still gets the others to compare. A profile is skipped
    when any of its sensors is already set in a price field, and nothing is
    placed in a slot whose import field has a value."""
    out: list[tuple[str, str, str]] = []
    for source, profile in profiles:
        imp = profile.get(CONF_SOLVER_IMPORT_PRICE_SENSOR)
        if not imp:
            continue
        used = {filled.get(f) for f in _ALL_PRICE_FIELDS}
        if any(e in used for e in profile.values()):
            continue
        slot = next(
            (pair for pair in _EXTRA_SOURCE_SLOTS if not filled.get(pair[0])), None
        )
        if slot is None:
            break
        imp_field, exp_field = slot
        filled[imp_field] = imp
        out.append((imp_field, imp, source))
        exp = profile.get(CONF_SOLVER_EXPORT_PRICE_SENSOR)
        if exp and not filled.get(exp_field):
            filled[exp_field] = exp
            out.append((exp_field, exp, source))
    return out


def detect_regional_spot_forecast(
    hass: HomeAssistant,
) -> tuple[dict[str, str], str | None]:
    """The regional spot forecast to propose, and the integration it came
    from. NEM PD7DAY first: its forecast runs about seven days and is
    spike-calibrated, against AEMO NEM Data's ~39 hours (#1550's capture).
    AEMO NEM Data otherwise."""
    pd7 = detect_pd7day_forecast(hass)
    if pd7:
        return pd7, "NEM PD7DAY"
    aemo = detect_aemo_nem_forecast(hass)
    if aemo:
        return aemo, "AEMO NEM Data"
    return {}, None


def missing_profile_entities(
    hass: HomeAssistant, options: dict[str, Any]
) -> dict[str, str]:
    """Solver field -> configured entity_id, for each pricing field that
    points at an entity this install does not have. Typically a value copied
    from another household's setup (the reference household's own writer
    sensors, e.g. `sensor.localvolts_price_forecast`), which Nimbus then
    reads as empty without a word."""
    return {
        field: value
        for field in (*LV_V2_PROFILE, *LV_V2_OPTIONAL_PROFILE)
        if isinstance(value := options.get(field), str)
        and value
        and hass.states.get(value) is None
    }


#: Human labels for the pricing fields a suggestion can fill (#1686), as the
#: Solver settings wizard names them.
PRICING_FIELD_LABELS: dict[str, str] = {
    CONF_SOLVER_IMPORT_PRICE_SENSOR: "Import price",
    CONF_SOLVER_EXPORT_PRICE_SENSOR: "Export price",
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR: "Price forecast array",
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR: "P2P matched rate",
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2: "P2P matched rate (second source)",
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR: "P2P settlement history",
    CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR: "Regional spot forecast",
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR: "Transmission node (TNI)",
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR: "DLF code",
    CONF_SOLVER_IMPORT_PRICE_SENSOR_2: "Source 3, buy price",
    CONF_SOLVER_EXPORT_PRICE_SENSOR_2: "Source 3, sell price",
    CONF_SOLVER_IMPORT_PRICE_SENSOR_3: "Source 4, buy price",
    CONF_SOLVER_EXPORT_PRICE_SENSOR_3: "Source 4, sell price",
}


def _proposals(
    hass: HomeAssistant, defaults: dict[str, Any]
) -> list[tuple[str, str, str]]:
    """(field, proposed entity_id, source) for each pricing field that is
    EMPTY in `defaults` and that a detected integration can fill.

    **A field that has a value is never proposed for**, even when its entity
    has no state right now (nimbus #1686, Mark Purcell). An entity can be
    absent for a while at startup or during an integration reload, and a
    saved choice is the household's, so a missing one is reported
    (`missing_profile_entities`, the startup notification), never replaced.

    Precedence, unchanged from #1550/#1580/#1579/#1578: LocalVolts v2, then
    Amber Express, then Home Assistant core Amber Electric; the regional spot
    forecast only where a price forecast array is set (the one path that
    reads it).

    Household, 20 Oct 2026: a retail price profile that is not the
    provider's (Amber when LocalVolts is the provider, say), and a single
    NEM PD7DAY network tariff, are proposed as sources 3 and 4, to compare
    and, once scored, to blend (`_extra_source_proposals`).
    """
    filled = dict(defaults)
    out: list[tuple[str, str, str]] = []
    amber_express = detect_amber_express_profile(hass)
    amber_core = detect_amber_core_profile(hass)
    for source, profile in (
        ("LocalVolts v2", detect_localvolts_v2_profile(hass)),
        ("Amber Express", amber_express),
        ("Amber Electric", amber_core),
    ):
        for field, entity_id in profile.items():
            if not filled.get(field):
                filled[field] = entity_id
                out.append((field, entity_id, source))
    out.extend(
        _extra_source_proposals(
            filled,
            [
                ("Amber Express", amber_express),
                ("Amber Electric", amber_core),
                ("NEM PD7DAY tariff", detect_pd7day_tariff_pair(hass)),
            ],
        )
    )
    if filled.get(CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR):
        spot, spot_source = detect_regional_spot_forecast(hass)
        for field, entity_id in spot.items():
            if not filled.get(field):
                filled[field] = entity_id
                out.append((field, entity_id, spot_source or "regional forecast"))
    return out


def with_detected_profile(
    hass: HomeAssistant, defaults: dict[str, Any]
) -> dict[str, Any]:
    """`defaults` with every EMPTY pricing field filled from a detected
    integration. The detector the adapter tests exercise; no form default and
    no save calls it (nimbus #1686): suggestions are applied only from the
    "Review pricing suggestions" step, after the household confirms them."""
    out = dict(defaults)
    for field, entity_id, _source in _proposals(hass, defaults):
        out[field] = entity_id
    return out


def pricing_suggestions(
    hass: HomeAssistant,
    options: dict[str, Any],
    energy_dashboard_prices: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Each change "Review pricing suggestions" would make, for the household
    to confirm (nimbus #1686): `{"field", "label", "current", "proposed",
    "source"}`. Empty fields only; a field with a value is never listed.

    `energy_dashboard_prices` are the import/export price entities HA's
    Energy Dashboard names (#1067). They come first, as they did when they
    pre-filled the grid step, because they are the household's own choice.
    """
    seeded = dict(options)
    out: list[dict[str, Any]] = []

    def _add(field: str, entity_id: str, source: str) -> None:
        out.append(
            {
                "field": field,
                "label": PRICING_FIELD_LABELS.get(field, field),
                "current": options.get(field) or None,
                "proposed": entity_id,
                "source": source,
            }
        )

    for field in (CONF_SOLVER_IMPORT_PRICE_SENSOR, CONF_SOLVER_EXPORT_PRICE_SENSOR):
        entity_id = (energy_dashboard_prices or {}).get(field)
        if entity_id and not seeded.get(field):
            seeded[field] = entity_id
            _add(field, entity_id, "Energy Dashboard")
    for field, entity_id, source in _proposals(hass, seeded):
        _add(field, entity_id, source)
    return out


def apply_pricing_suggestions(
    options: dict[str, Any], suggestions: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """`options` with each suggestion applied where its field is STILL empty,
    and the list actually applied. Re-checked at apply time so a value set
    since the list was shown is never overwritten."""
    merged = dict(options)
    applied = []
    for item in suggestions:
        if not merged.get(item["field"]):
            merged[item["field"]] = item["proposed"]
            applied.append(item)
    return merged, applied


async def async_notify_pricing_setup(
    hass: HomeAssistant, options: dict[str, Any], asked: set[str] | None = None
) -> None:
    """At startup, tell the household (a persistent notification, nothing
    changed) when LocalVolts v2 is installed but a profile field is empty,
    and when the P2P matched rate is set without a price forecast array.

    `asked` is what the household has already been asked about (kept by
    the caller across restarts). The LocalVolts question is asked once for
    a given set of empty fields and added to it (Mark Purcell, 6 Nov 2026:
    "prompt once and ask", not every day)."""
    detected = detect_localvolts_v2_profile(hass)
    missing = missing_profile_entities(hass, options)
    if missing:
        listed = ", ".join(f"`{eid}`" for eid in missing.values())
        _LOGGER.warning(
            "Nimbus Solver: pricing setting(s) point at entities that do not "
            "exist on this install: %s",
            listed,
        )
        await _notify(
            hass,
            NOTIFY_MISSING_ID,
            "Nimbus: a price sensor does not exist",
            f"Solver settings point at {listed}, which this install does not "
            "have, so Nimbus reads nothing from "
            + ("it" if len(missing) == 1 else "them")
            + ". Open Nimbus → Configure → Solver settings"
            + (
                " and choose the sensor you mean. Nimbus never replaces a saved "
                "choice, even when its entity is missing (it may be reloading)."
                if detected
                else " and choose your own sensors."
            ),
        )
    # Only the Basic profile counts: an empty transitional binding
    # (LV_V2_OPTIONAL_PROFILE) is never reported as something to fill in.
    # Mark Purcell, 6 Nov 2026: an import or export price set to a sensor
    # that isn't this LocalVolts entry's own means the household buys or
    # sells elsewhere, so its LocalVolts fields are rightly empty.
    own = set(detected.values())
    elsewhere = any(
        options.get(f) and options.get(f) not in own
        for f in (CONF_SOLVER_IMPORT_PRICE_SENSOR, CONF_SOLVER_EXPORT_PRICE_SENSOR)
    )
    empty = [
        f
        for f in detected
        if f in LV_V2_PROFILE
        and not options.get(f)
        and f not in missing
        and not elsewhere
    ]
    question = f"{NOTIFY_DETECTED_ID}:{','.join(sorted(empty))}"
    if empty and (asked is None or question not in asked):
        if asked is not None:
            asked.add(question)
        await _notify(
            hass,
            NOTIFY_DETECTED_ID,
            "Nimbus found LocalVolts v2",
            f"{len(empty)} of Nimbus's {len(LV_V2_PROFILE)} LocalVolts price "
            "fields are empty. Open Nimbus → Configure → Review pricing "
            "suggestions: each LocalVolts v2 sensor Nimbus proposes is listed "
            "there, and nothing changes unless you confirm it.",
        )
    amber = {} if detected else detect_amber_express_profile(hass)
    amber_empty = [f for f in amber if not options.get(f)]
    core = {} if detected or amber else detect_amber_core_profile(hass)
    core_empty = [f for f in core if not options.get(f)]
    adr = detect_openadr_price_sensors(hass)
    adr_empty = [
        (label, adr[side])
        for side, field, label in (
            ("import", CONF_SOLVER_IMPORT_PRICE_SENSOR, "import"),
            ("export", CONF_SOLVER_EXPORT_PRICE_SENSOR, "export"),
        )
        if adr[side] and not options.get(field)
    ]
    if adr_empty:
        listed = "; ".join(
            f"{label}: " + ", ".join(f"`{e}`" for e in eids)
            for label, eids in adr_empty
        )
        await _notify(
            hass,
            NOTIFY_OPENADR_DETECTED_ID,
            "Nimbus found OpenADR price programs",
            f"OpenADR price sensors ({listed}) can be read as your import or "
            "export price: choose one in Nimbus → Configure → Solver settings "
            "if it is your full tariff price. OpenADR does not say whether a "
            "price is the full tariff or an incentive on top of it, or what "
            "currency it is in, so Nimbus does not pick one for you. Nothing "
            "has been changed.",
        )
    if core_empty:
        await _notify(
            hass,
            NOTIFY_AMBER_CORE_DETECTED_ID,
            "Nimbus found Amber Electric",
            f"{len(core_empty)} of Nimbus's import/export price fields "
            + ("is" if len(core_empty) == 1 else "are")
            + " empty. Open Nimbus → Configure → Review pricing suggestions: "
            "your Amber Electric general and feed-in forecast sensors are "
            "listed there, and nothing changes unless you confirm them. Nimbus "
            "reads their forecast price (per kWh) as Home Assistant publishes it.",
        )
    if amber_empty:
        await _notify(
            hass,
            NOTIFY_AMBER_EXPRESS_DETECTED_ID,
            "Nimbus found Amber Express",
            f"{len(amber_empty)} of Nimbus's import/export price fields "
            + ("is" if len(amber_empty) == 1 else "are")
            + " empty. Open Nimbus → Configure → Review pricing suggestions: "
            "your Amber Express general and feed-in price sensors are listed "
            "there, and nothing changes unless you confirm them. Nimbus reads "
            "their prices exactly as Amber Express publishes them, in the "
            "pricing mode you chose there.",
        )
    spot, spot_source = (
        detect_regional_spot_forecast(hass)
        if options.get(CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR)
        else ({}, None)
    )
    if spot and not options.get(CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR):
        await _notify(
            hass,
            NOTIFY_AEMO_DETECTED_ID,
            f"Nimbus found {spot_source}",
            "Nimbus's regional spot forecast is empty, so prices past the end "
            "of your price forecast array are held at its last value. Open "
            "Nimbus → Configure → Review pricing suggestions: "
            f"`{spot[CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR]}` is proposed "
            "there, and nothing changes unless you confirm it. It is the "
            "wholesale price, used only to extend your retail prices past the "
            "end of their own forecast. A field you leave blank stays blank.",
        )
    if (
        options.get(CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR)
        or options.get(CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2)
    ) and not options.get(CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR):
        _LOGGER.warning(
            "Nimbus Solver: a P2P matched-rate sensor is set but no price "
            "forecast array, so the matched rate is not read and P2P is not "
            "priced. Set Solver settings -> Price forecast array."
        )
        await _notify(
            hass,
            NOTIFY_P2P_TRAP_ID,
            "Nimbus: P2P is not being priced",
            "A P2P matched-rate sensor is set, but no price forecast array. "
            "Without the array Nimbus does not read the matched rate, so your "
            "plan shows no P2P premium. Open Nimbus → Configure → Solver "
            "settings and set the price forecast array"
            + (
                f" (LocalVolts v2: `{detected[CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR]}`)."
                if CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR in detected
                else "."
            ),
        )

    # nimbus issue #1564: LocalVolts' Buy Flex Up is already spot PLUS the
    # network layer (its own sensor says so, and measured on the reference
    # household 2026-10-06: Flex Up minus spot equalled that install's
    # configured network + flat fee to the cent in every settled interval,
    # 1.30 c midday, 7.50 c off-peak, 22.31 c peak). Nimbus adds its
    # network/flat fees on top of the import price, so with Flex Up as the
    # import sensor any non-zero fee is counted twice and the LP sees grid
    # energy dearer than it is. Notify only; the household decides.
    # nimbus #1574 stage 2: reported as a Home Assistant Repair
    # (setup_health.py), which clears itself once the fees are 0; the
    # notification this used to raise is dismissed instead.
    doubled = detect_fees_doubled(hass, options, detected=detected)
    if doubled is not None:
        _LOGGER.warning(
            "Nimbus Solver: the import price is LocalVolts v2 Buy Flex Up, "
            "which already includes network charges, and fees are also set "
            "(%s) -- they are counted twice",
            doubled[1],
        )
    await _dismiss(hass, NOTIFY_FEES_DOUBLED_ID)


def detect_fees_doubled(
    hass: HomeAssistant,
    options: dict[str, Any],
    *,
    detected: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """(Flex Up entity, listed fees) when the import price is the detected
    LocalVolts v2 Buy Flex Up and any network/flat fee is non-zero, else
    None (nimbus #1564). Pure apart from the registry read."""
    if detected is None:
        detected = detect_localvolts_v2_profile(hass)
    flex_up = detected.get(CONF_SOLVER_IMPORT_PRICE_SENSOR)
    if not flex_up or options.get(CONF_SOLVER_IMPORT_PRICE_SENSOR) != flex_up:
        return None
    fees = {k: _as_float(options.get(k)) for k in _FEE_RATE_KEYS}
    set_fees = {k: v for k, v in fees.items() if v > 0}
    if not set_fees:
        return None
    return flex_up, ", ".join(f"`{k}` = {v:g}" for k, v in set_fees.items())


def detect_fees_on_pd7day_tariff(
    hass: HomeAssistant, options: dict[str, Any]
) -> tuple[str, str] | None:
    """(tariff entity, listed fees) when the import price is a NEM PD7DAY
    import TARIFF sensor and any network/flat fee is non-zero, else None
    (nimbus #1581).

    A PD7DAY tariff's `value` is spot PLUS that tariff's own network
    component (its rows carry `network_rate`), and Nimbus adds its own
    network/flat fees on top of the import price, so with both the network
    charge is counted twice -- the same trap as LocalVolts' Flex Up (#1564).
    Identified by integration and built-in unique_id
    (`<entry>_<region>_<distributor>_<code>_tariff`); an export tariff is
    not an import price and fees are not added to export."""
    entity_id = options.get(CONF_SOLVER_IMPORT_PRICE_SENSOR)
    if not isinstance(entity_id, str) or not entity_id:
        return None
    reg = er.async_get(hass).async_get(entity_id)
    uid = str(getattr(reg, "unique_id", "") or "")
    if (
        reg is None
        or getattr(reg, "platform", None) != PD7DAY_DOMAIN
        or not uid.endswith("_tariff")
        or uid.endswith("_export_tariff")
    ):
        return None
    set_fees = {k: v for k in _FEE_RATE_KEYS if (v := _as_float(options.get(k))) > 0}
    if not set_fees:
        return None
    return entity_id, ", ".join(f"`{k}` = {v:g}" for k, v in set_fees.items())


async def _dismiss(hass: HomeAssistant, notification_id: str) -> None:
    try:
        await hass.services.async_call(
            "persistent_notification",
            "dismiss",
            {"notification_id": notification_id},
        )
    except Exception:  # noqa: BLE001 -- a notification must never block setup
        _LOGGER.debug("Nimbus: could not dismiss notification %s", notification_id)


# NEM retailers and feeds whose price makes an install Australian-NEM. A plain
# template sensor named after one (the reference household's own LocalVolts
# sensors) counts too, by entity_id.
_NEM_PRICE_PLATFORMS = frozenset(
    {
        LV_V2_DOMAIN,
        AMBER_CORE_DOMAIN,
        AMBER_EXPRESS_DOMAIN,
        PD7DAY_DOMAIN,
        AEMO_NEM_DOMAIN,
    }
)
_NEM_PRICE_NAME = re.compile(r"localvolts|amber|nem_pd7day|aemo")


def _is_nem_price(hass: HomeAssistant, entity_id: Any) -> bool:
    if not isinstance(entity_id, str) or not entity_id:
        return False
    reg = er.async_get(hass).async_get(entity_id)
    if getattr(reg, "platform", None) in _NEM_PRICE_PLATFORMS:
        return True
    return _NEM_PRICE_NAME.search(entity_id) is not None


def detect_missing_regional_forecast(
    hass: HomeAssistant, options: dict[str, Any]
) -> tuple[str, str] | None:
    """(what was found, where to set it) when an Australian-NEM install has no
    regional spot forecast, else None (16 Oct 2026, a tester's install).

    Without one, prices past the retailer's own forecast are one flat level,
    and the stale-source fallback (#1793) has no AEMO series to switch to. A
    non-NEM install is never told about it. The existing setup notification
    only fires when a forecast integration is already installed, and can be
    dismissed; this one says what to install when none is, and clears itself
    once the field is set."""
    if options.get(CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR):
        return None
    if not any(
        _is_nem_price(hass, options.get(k))
        for k in (CONF_SOLVER_IMPORT_PRICE_SENSOR, CONF_SOLVER_EXPORT_PRICE_SENSOR)
    ):
        return None
    spot, source = detect_regional_spot_forecast(hass)
    found = spot.get(CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR)
    if found:
        return (
            f"Nimbus found `{found}` ({source}).",
            (
                "Choose it in Nimbus → Configure → Review pricing suggestions, "
                "or set it as the regional spot forecast in Configure → Solver "
                "settings."
            ),
        )
    return (
        "No regional forecast integration is installed.",
        (
            "Install NEM PD7DAY from HACS (purcell-lab/nem_pd7day), add it for "
            "your region, restart, then choose its spot price forecast as the "
            "regional spot forecast in Nimbus → Configure → Solver settings."
        ),
    )


def _as_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


async def _notify(
    hass: HomeAssistant, notification_id: str, title: str, message: str
) -> None:
    try:
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {"notification_id": notification_id, "title": title, "message": message},
        )
    except Exception:  # noqa: BLE001 -- a notification must never block setup
        _LOGGER.debug("Nimbus: could not create notification %s", notification_id)
