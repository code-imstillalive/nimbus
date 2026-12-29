"""Switch platform for Nimbus -- live, dashboard-editable Solver toggles.

2026-08-22, direct household ask, after a sharp catch: nimbus_solver_
forecast_writer.py (the reference household's own Solver writer)
was silently including two hardcoded, known-integration solar sources
(Open-Meteo, Solcast) OUTSIDE the 3 real solar_forecast_sensor_1/2/3
config fields entirely -- dressed up as "auto-detect", but with no way
to see it happening or turn it off. "then what is the purposed of
having 3 inputs since it forces user ot autodetect... that feels
wrong." Household's own design, verbatim: "user should pick 1... or
1+2... or 1+2+3 to get their desired blend... or yes can tick auto
detect from existing... for ease... otherwise it should be just a
setting they chose."

Exactly one switch entity today -- see const.py's own comment on
CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR for the full "default False, not
True" and "these two anchors aren't equally portable" reasoning.

Same restore-and-seed-once pattern as number.py's NimbusSolverNumber
(see that module's own docstring for the full "why not entry.options"
reasoning -- a full hub reload on every dashboard toggle would be bad
UX for something this light). HA has no built-in RestoreSwitch the way
it has RestoreNumber for numbers -- SwitchEntity + RestoreEntity
together is the standard equivalent.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from . import household_members, known_sources, member_switch, sensor_flattened
from .const import (
    CONF_BATTERY_LEARNING_ENABLED,
    CONF_LOAD_WEATHER_ENABLED,
    CONF_SOLVE_ON_PRICE_CHANGE,
    CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
    CONF_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
    CONF_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
    CONF_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
    CONF_SOLVER_CURTAILMENT_CONTROL,
    CONF_SOLVER_DISPATCH_DRY_RUN,
    CONF_SOLVER_FLEX_SIGNALS_ENABLED,
    CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
    CONF_SOLVER_OFFER_CURVE_ENABLED,
    CONF_SOLVER_PRICE_CONSOLIDATION_LIVE,
    CONF_SOLVER_PRICE_EVENT_ENABLED,
    CONF_SOLVER_PRICE_LEARNING_ENABLED,
    CONF_SOLVER_PRICE_LEARNING_LIVE,
    CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
    CONF_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
    CONF_SOLVER_STOCHASTIC_DISPATCH,
    DEFAULT_BATTERY_LEARNING_ENABLED,
    DEFAULT_LOAD_WEATHER_ENABLED,
    DEFAULT_SOLVE_ON_PRICE_CHANGE,
    DEFAULT_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
    DEFAULT_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
    DEFAULT_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
    DEFAULT_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
    DEFAULT_SOLVER_CURTAILMENT_CONTROL,
    DEFAULT_SOLVER_DISPATCH_DRY_RUN,
    DEFAULT_SOLVER_FLEX_SIGNALS_ENABLED,
    DEFAULT_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    DEFAULT_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
    DEFAULT_SOLVER_OFFER_CURVE_ENABLED,
    DEFAULT_SOLVER_PRICE_CONSOLIDATION_LIVE,
    DEFAULT_SOLVER_PRICE_EVENT_ENABLED,
    DEFAULT_SOLVER_PRICE_LEARNING_ENABLED,
    DEFAULT_SOLVER_PRICE_LEARNING_LIVE,
    DEFAULT_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
    DEFAULT_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
    DEFAULT_SOLVER_STOCHASTIC_DISPATCH,
    DOMAIN,
)

# Same reasoning as number.py: a plain restored local toggle, no hub to
# overload by parallelizing.
PARALLEL_UPDATES = 0

# nimbus issue #342 (Mark Purcell): this module's own docstring above
# claims "same restore-and-seed-once pattern as number.py", but number.py
# ALSO has a durable Store backstop (see that module's own _SharedNumberStore
# docstring for the 2026-09-02 incident it exists to survive) -- this
# platform had none at all, bare RestoreEntity + seed-from-options only. A
# restore-state miss (the same genuine, still-not-fully-diagnosed HA-core
# startup timing race number.py's own comment describes) silently flips
# e.g. switch.nimbus_solve_on_price_change back to its class default with
# zero real fallback. A SEPARATE storage file/instance from number.py's own
# _SharedNumberStore, deliberately -- these are a different type (bool, not
# float) and are set via independent platform setup calls with no shared
# object between them; a genuinely shared single Store instance would need
# its own asyncio.Lock shared across both platforms too, real added
# complexity for a benefit that doesn't apply here (switch and number keys
# never overlap, so there's no real cross-entity write race to protect
# against, only the same single-entity restore-vs-Store freshness compare
# number.py already solves).
_STORAGE_VERSION = 1

_LOGGER = logging.getLogger(__name__)


@dataclass
class _SharedSwitchStore:
    """One Store + one lock, shared by every NimbusSolverSwitch instance
    for a given config entry -- same reasoning as number.py's own
    _SharedNumberStore (all switch keys live in the same small JSON file,
    so writes must be serialized)."""

    store: Store[dict[str, Any]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def _async_read_entry(self, key: str) -> tuple[bool, float] | None:
        """Returns (value, written_at), or None if this key has never
        been written."""
        try:
            data = await self.store.async_load()
        except Exception:  # noqa: BLE001 -- a corrupt/unreadable store file
            # must never block this entity from falling through to its
            # own next fallback (entry.options / class default); it's a
            # durability BACKSTOP, not a required dependency.
            return None
        if not data or key not in data:
            return None
        entry = data[key]
        try:
            return bool(entry["value"]), float(entry["written_at"])
        except (TypeError, ValueError, KeyError):
            return None

    async def async_write(self, key: str, value: bool) -> None:
        async with self.lock:
            try:
                data = await self.store.async_load() or {}
            except Exception:  # noqa: BLE001 -- same reasoning as above
                data = {}
            # nimbus #2656: a Solver-tab change goes in the settings history.
            prev = data.get(key)
            old = prev.get("value") if isinstance(prev, dict) else prev
            data[key] = {"value": value, "written_at": time.time()}
            await self.store.async_save(data)
        from . import settings_history

        await settings_history.async_note(
            getattr(self.store, "hass", None),
            getattr(self.store, "key", ""),
            key,
            old,
            value,
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    # Same independent sw_version read as number.py/sensor.py -- see
    # number.py's own async_setup_entry for why this isn't passed
    # between platform modules.
    integration = await async_get_integration(hass, DOMAIN)
    sw_version = str(integration.version) if integration.version else None
    shared_store = _SharedSwitchStore(
        store=Store(
            hass, _STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_solver_switches"
        )
    )
    log = await household_members.async_log(hass, entry)
    hub_device_id = sensor_flattened.resolve_hub_device_id(hass, entry)
    for member in household_members.members(entry):
        async_add_entities(
            [member_switch.NimbusMemberHomeSwitch(entry, member, log, hub_device_id)],
            config_subentry_id=member.subentry_id,
        )
    async_add_entities(
        [
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
                "Auto-Include Known Solar Integrations",
                DEFAULT_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR,
                sw_version,
                shared_store,
            ),
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_DISPATCH_DRY_RUN,
                "Dispatch Dry Run",
                DEFAULT_SOLVER_DISPATCH_DRY_RUN,
                sw_version,
                shared_store,
            ),
            # nimbus issue #494 (Signals 5/7 of #489): period-0 offer-
            # curve price sweep, off by default -- see const.py's own
            # comment on CONF_SOLVER_OFFER_CURVE_ENABLED. Plain toggle,
            # no _reconfigure_dependents() side effect needed (solver_
            # writer.py's main() reads this switch's live state fresh on
            # every solve cycle, same as CONF_SOLVER_AUTO_INCLUDE_KNOWN_
            # SOLAR above -- there's no live listener to re-register the
            # way CONF_SOLVE_ON_PRICE_CHANGE needs).
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_OFFER_CURVE_ENABLED,
                "Offer Curve Enabled",
                DEFAULT_SOLVER_OFFER_CURVE_ENABLED,
                sw_version,
                shared_store,
            ),
            # nimbus issue #496 (Signals 7/7 of #489): grid-operator/
            # load-ranging flex signals, off by default -- see const.py's
            # own comment on CONF_SOLVER_FLEX_SIGNALS_ENABLED for the real
            # measured-overhead and live-capacity reasoning. Same plain-
            # toggle pattern as CONF_SOLVER_OFFER_CURVE_ENABLED just
            # above -- solver_writer.py reads this switch's live state
            # fresh every solve cycle, no _reconfigure_dependents() needed.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_FLEX_SIGNALS_ENABLED,
                "Flex Signals Enabled",
                DEFAULT_SOLVER_FLEX_SIGNALS_ENABLED,
                sw_version,
                shared_store,
            ),
            # nimbus issue #1213 (Mark Purcell): arms the additive
            # price-event simulation. Default OFF, and off is a complete
            # no-op even with a sensor configured -- the same
            # human-stays-in-the-loop shape
            # CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED uses below, and for a
            # stronger reason: while this is on, every published price,
            # plan and cost reflects a SIMULATED market event rather than
            # the real one, so it must never be something an install
            # drifts into. Same plain-toggle pattern as the two above --
            # solver_writer.py reads this switch's live state fresh on
            # every solve cycle, no _reconfigure_dependents() needed.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_PRICE_EVENT_ENABLED,
                "Price Event Simulation Armed",
                DEFAULT_SOLVER_PRICE_EVENT_ENABLED,
                sw_version,
                shared_store,
            ),
            # nimbus issue #567: the household's own explicit "arm" for
            # the price-spike discharge override -- default off. Human
            # stays in the loop for the actual discharge decision (see
            # const.py's own comment on CONF_SOLVER_PRICE_SPIKE_
            # OVERRIDE_ARMED for the full design). Same plain-toggle
            # reasoning as CONF_SOLVER_OFFER_CURVE_ENABLED just above --
            # solver_writer.py reads this switch's live state fresh on
            # every solve cycle, no _reconfigure_dependents() needed.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
                "Price Spike Override Armed",
                DEFAULT_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED,
                sw_version,
                shared_store,
            ),
            # Issue #232 follow-up: this used to live in the config-flow
            # wizard's solver_grid step. Moved out to a live switch entity
            # for exactly the same reason NimbusSolverNumber exists --
            # this is a runtime feature toggle a household will want to
            # flip on/off (e.g. temporarily silence the extra solves
            # during a debug window) without going through Settings ->
            # Devices & services -> Configure. __init__.py's own
            # _configure_price_watcher reads this switch's live state
            # (falling back to entry.options for a not-yet-migrated
            # install, until this entity's own restore/seed lands), and
            # NimbusSolverSwitch.async_turn_on/off below re-invoke that
            # function on every toggle so the listener registers/tears-
            # down live with no hub reload.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVE_ON_PRICE_CHANGE,
                "Solve on Price Change",
                DEFAULT_SOLVE_ON_PRICE_CHANGE,
                sw_version,
                shared_store,
            ),
            # nimbus issue #696, Stage 2: the household's own explicit,
            # repeated ask to make the new primary/secondary objective
            # architecture (solver/lp.py's CalibratedOptions) the real,
            # live default -- see const.py's own comment on CONF_SOLVER_
            # CALIBRATED_OBJECTIVE_ENABLED for the full "default True,
            # unlike every switch above" reasoning. Same plain-toggle
            # pattern as CONF_SOLVER_OFFER_CURVE_ENABLED -- solver_
            # writer.py reads this switch's live state fresh every solve
            # cycle, no _reconfigure_dependents() needed.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
                "Calibrated Objective Enabled",
                DEFAULT_SOLVER_CALIBRATED_OBJECTIVE_ENABLED,
                sw_version,
                shared_store,
            ),
            # Household, 20 Dec 2026: a grid-charge start on a provisional
            # (forecast) current price; see const.py. Read off cfg every
            # solve, plain toggles.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
                "Charge Start Firm Price Guard Enabled",
                DEFAULT_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED,
                sw_version,
                shared_store,
            ),
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
                "Charge Start Wait For Firm Price Enabled",
                DEFAULT_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED,
                sw_version,
                shared_store,
            ),
            # nimbus issue #1259: the index-0-vs-index-1 solar
            # disagreement measurement -- see const.py's own comment on
            # CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED for why the
            # mechanism the issue originally proposed was rejected and
            # this measurement is what replaced it. Same plain-toggle
            # pattern as CONF_SOLVER_OFFER_CURVE_ENABLED: solver_writer
            # reads it fresh off cfg every cycle, so no
            # _reconfigure_dependents() side effect is needed.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
                "Nowcast Measurement",
                DEFAULT_SOLVER_NOWCAST_MEASUREMENT_ENABLED,
                sw_version,
                shared_store,
            ),
            # Curtailment step 2 (household, 10 Dec 2026): on once the battery
            # dispatch blueprint's "Hold solar back" actions (or the
            # household's own automation) carry out the plan's curtailment.
            # Read fresh off cfg each solve, like the switch above. Entity:
            # switch.nimbus_solver_curtailment_control.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_CURTAILMENT_CONTROL,
                "Curtailment Control",
                DEFAULT_SOLVER_CURTAILMENT_CONTROL,
                sw_version,
                shared_store,
            ),
            # nimbus issue #1357: same live-switch resolve path -- the daily
            # quality report reads this key off fetch_solver_config()'s own
            # return value each time it scores a window. Off by default
            # because it MOVES published EPR on an install with Controllable
            # Loads; see const.py's own comment on the key for why the
            # default matters rather than being caution.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
                "Score Controllable Loads",
                DEFAULT_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED,
                sw_version,
                shared_store,
            ),
            # nimbus #1786: the consolidated price drives the plan only while
            # this is on; off, it is published in shadow. Read fresh off cfg
            # every solve, like the switches above.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_PRICE_CONSOLIDATION_LIVE,
                "Price Consolidation Live",
                DEFAULT_SOLVER_PRICE_CONSOLIDATION_LIVE,
                sw_version,
                shared_store,
            ),
            # Household, 27 Dec 2026: read by solver_inputs/price_learning.py
            # every solve.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_PRICE_LEARNING_LIVE,
                "Use Learned Prices",
                DEFAULT_SOLVER_PRICE_LEARNING_LIVE,
                sw_version,
                shared_store,
            ),
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_PRICE_LEARNING_ENABLED,
                "Price Learning",
                DEFAULT_SOLVER_PRICE_LEARNING_ENABLED,
                sw_version,
                shared_store,
            ),
            # nimbus #1797: off, the two-stage stochastic solve runs in
            # shadow; on, it drives dispatch. Read fresh off cfg every solve,
            # like the switches above.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_STOCHASTIC_DISPATCH,
                "Stochastic Dispatch",
                DEFAULT_SOLVER_STOCHASTIC_DISPATCH,
                sw_version,
                shared_store,
            ),
            # nimbus #2257: the sign of the Forecaster's grid sensor, read by
            # sensor.nimbus_battery_allowed_charge_kw.
            NimbusSolverSwitch(
                entry,
                CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
                "Grid Meter Positive Is Import",
                DEFAULT_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
                sw_version,
                shared_store,
            ),
            # Read by battery_learner.py after every solve.
            NimbusSolverSwitch(
                entry,
                CONF_BATTERY_LEARNING_ENABLED,
                "Battery Learning",
                DEFAULT_BATTERY_LEARNING_ENABLED,
                sw_version,
                shared_store,
            ),
            # Read by coordinator.py each quarter hour.
            NimbusSolverSwitch(
                entry,
                CONF_LOAD_WEATHER_ENABLED,
                "Load Forecast Follows Weather",
                DEFAULT_LOAD_WEATHER_ENABLED,
                sw_version,
                shared_store,
            ),
        ]
    )


def fresh_install_default(key: str, solcast_entities, default: bool) -> bool:
    """The first value a switch takes on an install where it has never
    existed (no restored state, no stored value, no option). Only
    auto-include solar differs from its class default: ON when Solcast is
    already there (1.0.0 one-click install, #1930). `solcast_entities()` is
    the entity registry's answer (`known_sources.solcast_entities`, #1994),
    so a renamed Solcast entity still counts."""
    if key == CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR:
        try:
            return bool(solcast_entities()) or default
        except Exception:
            _LOGGER.debug(
                "Nimbus: Solcast lookup for the first default failed", exc_info=True
            )
            return default
    return default


class NimbusSolverSwitch(SwitchEntity, RestoreEntity):
    """One live, dashboard-editable Solver on/off toggle. See this
    module's own docstring for why these are plain restored local
    state, never written back into entry.options."""

    _attr_has_entity_name = True
    # Gold entity-category (2026-08-23) -- same reasoning as
    # NimbusSolverNumber's own CONFIG marking: this is a Solver tuning
    # toggle, not a primary reading or a diagnostic.
    _attr_entity_category = EntityCategory.CONFIG
    # nimbus issue #365 (Mark Purcell): this class has no async_update()
    # at all -- its state is driven entirely by real user toggles
    # (async_turn_on/async_turn_off) and RestoreEntity on startup, never
    # by polling anything external. Without this, HA's platform-level
    # 30s poll cadence calls the (nonexistent) update path on every one
    # of these switches for no reason every cycle.
    _attr_should_poll = False

    def __init__(
        self,
        entry: ConfigEntry,
        key: str,
        name: str,
        default: bool,
        sw_version: str | None,
        shared_store: _SharedSwitchStore,
    ) -> None:
        self._entry = entry
        self._key = key
        self._default = default
        self._shared_store = shared_store
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        # Fixed entity_id, same technique/reasoning as NimbusSolverNumber's
        # own entity_id assignment in number.py -- one of these per hub
        # per field, a fixed, predictable name is correct here.
        self.entity_id = f"switch.nimbus_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        self._attr_is_on = default

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state in ("on", "off"):
            restored_value = last_state.state == "on"
            # nimbus issue #342: same freshness compare as number.py's own
            # NimbusSolverNumber.async_added_to_hass() -- see that
            # method's own comment for the full "why" (a restore-state
            # dump can genuinely be staler than this Store's own last
            # write). Only backfill when the restore isn't older than
            # what the Store already holds, so a genuinely newer Store
            # entry always survives a stale restore.
            restored_at = last_state.last_updated.timestamp()
            stored_entry = await self._shared_store._async_read_entry(self._key)
            if stored_entry is not None and stored_entry[1] > restored_at:
                self._attr_is_on = stored_entry[0]
                return
            self._attr_is_on = restored_value
            await self._shared_store.async_write(self._key, restored_value)
            return
        # No restored state -- try this integration's OWN durable Store
        # next (nimbus issue #342), before ever falling through to a
        # stale wizard-time entry.options value or the hardcoded default.
        stored_entry = await self._shared_store._async_read_entry(self._key)
        if stored_entry is not None:
            self._attr_is_on = stored_entry[0]
            return
        # No restored state AND no Store entry -- this entity has never
        # existed before on this install. Seed from whatever's already in
        # entry.options (same convention as number.py), falling through
        # to _default (set in __init__ above) for a genuinely fresh
        # install.
        seeded = self._entry.options.get(self._key)
        if isinstance(seeded, bool):
            self._attr_is_on = seeded
            await self._shared_store.async_write(self._key, seeded)
            return
        # Genuinely new: the first default can depend on the install
        # (#1930). Written to the Store so it is decided once, never again.
        hass = getattr(self, "hass", None)
        first = (
            fresh_install_default(
                self._key,
                lambda: known_sources.solcast_entities(hass),
                self._default,
            )
            if hass is not None
            else self._default
        )
        if first != self._default:
            self._attr_is_on = first
            await self._shared_store.async_write(self._key, first)

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        await self._shared_store.async_write(self._key, True)
        self._reconfigure_dependents()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._shared_store.async_write(self._key, False)
        self._reconfigure_dependents()

    def _reconfigure_dependents(self) -> None:
        """Toggling CONF_SOLVE_ON_PRICE_CHANGE must (un)register the
        price-change state listener live, no hub reload -- the whole
        point of moving this out of the wizard. Deferred import to
        avoid a circular import between __init__ and switch.py. No-op
        for every other switch key so this stays a plain live toggle
        with zero side-effects.
        """
        if self._key != CONF_SOLVE_ON_PRICE_CHANGE:
            return
        from . import _configure_price_watcher

        _configure_price_watcher(self.hass, self._entry)
