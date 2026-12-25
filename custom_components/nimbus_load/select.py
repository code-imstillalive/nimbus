"""Select platform for Nimbus -- the household mode.

nimbus issue #485 (Mark Purcell, Loads spec 9/10 of #476): "Specific
modes of operation for the electric household." Away for a week: no HWS
deadline, pool pump at a maintenance quota, pool heater off. Guests:
bigger HWS target, earlier deadline. Neither reference project has an
equivalent -- HAEO's "scenarios" are snapshot tests, EMHASS leaves it to
the caller's runtime params.

Exactly one entity today: `select.nimbus_household_mode`. Settable by
hand or by an automation (presence, calendar), read at solve time, so a
change takes effect on the next solve cycle with no reload.

**Deliberately not a wizard field.** Mark's own instruction on that issue
was verbatim: "Reuse existing pattern, don't use more wizard fields."
An earlier recap of the settled design reintroduced a per-load
`mode_overrides_enabled` flag; that was caught and dropped, because it
IS a wizard field -- the one thing that instruction most directly
rejected -- and because it is redundant: "no mode-suffixed entity set
for this field" is already a perfectly good off-switch, and #449
separately tracks that wizard as too large at 26 fields.

Same restore-and-seed-once + durable-Store-backstop pattern as
switch.py's NimbusSolverSwitch and number.py's NimbusSolverNumber -- see
number.py's own _SharedNumberStore docstring for the 2026-09-02 incident
that backstop exists to survive. A separate Store file from both, for
the same reason switch.py keeps its own: different value type,
independent platform setup, no shared object, and no overlapping keys to
race over.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from . import pricing_source
from .const import (
    CONF_FORECAST_HOLD_TIME,
    CONF_HOUSEHOLD_MODE,
    CONF_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
    DEFAULT_FORECAST_HOLD_TIME,
    DEFAULT_HOUSEHOLD_MODE,
    DEFAULT_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
    DOMAIN,
    FORECAST_HOLD_TIMES,
    HOUSEHOLD_MODES,
    SOLVER_LOAD_FORECAST_SOURCE_POLICIES,
)

# Same reasoning as number.py/switch.py: a plain restored local value,
# no hub to overload by parallelizing.
PARALLEL_UPDATES = 0

_STORAGE_VERSION = 1


@dataclass
class _SharedSelectStore:
    """One Store + one lock shared by every NimbusSelect instance for a
    given config entry -- same reasoning as switch.py's own
    _SharedSwitchStore (all select keys live in one small JSON file, so
    writes must be serialized)."""

    store: Store[dict[str, Any]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def async_read(self, key: str) -> tuple[str, float] | None:
        """(value, written_at), or None if this key was never written."""
        try:
            data = await self.store.async_load()
        except Exception:  # noqa: BLE001 -- a corrupt/unreadable store file
            # must never block this entity from falling through to its
            # own next fallback (restored state / default). It is a
            # durability BACKSTOP, not a required dependency -- same
            # posture as switch.py's own reader.
            return None
        if not data or key not in data:
            return None
        entry = data[key]
        try:
            return str(entry["value"]), float(entry["written_at"])
        except (TypeError, ValueError, KeyError):
            return None

    async def async_write(self, key: str, value: str) -> None:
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
    # Same independent sw_version read as number.py/switch.py/sensor.py
    # -- see number.py's own async_setup_entry for why this isn't passed
    # between platform modules.
    integration = await async_get_integration(hass, DOMAIN)
    sw_version = str(integration.version) if integration.version else None
    shared_store = _SharedSelectStore(
        store=Store(hass, _STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_selects")
    )
    async_add_entities(
        [
            NimbusSelect(
                entry,
                CONF_HOUSEHOLD_MODE,
                "Household Mode",
                list(HOUSEHOLD_MODES),
                DEFAULT_HOUSEHOLD_MODE,
                sw_version,
                shared_store,
            ),
            # nimbus issue #937 item 4: whether the measured day-ahead
            # verdict is allowed to change which load forecast the LP
            # consumes. Default `off`, which reads no evidence at all --
            # see const.py's own comment on this key, and
            # solver/forecast_source_selection.py's module docstring, for
            # why that is stated as an invariant rather than a default.
            #
            # Same plain-restore pattern as the household mode above:
            # solver_writer reads this select's live state fresh on every
            # solve cycle via the solver-config bridge sensor, so a change
            # takes effect on the next cycle with no reload.
            NimbusSelect(
                entry,
                CONF_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
                "Load Forecast Source Policy",
                list(SOLVER_LOAD_FORECAST_SOURCE_POLICIES),
                DEFAULT_SOLVER_LOAD_FORECAST_SOURCE_POLICY,
                sw_version,
                shared_store,
            ),
            # Read by forecast_hold.py each time a forecast is held.
            NimbusSelect(
                entry,
                CONF_FORECAST_HOLD_TIME,
                "Forecast Hold Time",
                list(FORECAST_HOLD_TIMES),
                DEFAULT_FORECAST_HOLD_TIME,
                sw_version,
                shared_store,
            ),
            NimbusPricingSourceSelect(hass, entry, sw_version),
            NimbusDeviceSetupModeSelect(entry, sw_version),
        ]
    )


class NimbusSelect(SelectEntity, RestoreEntity):
    """One live, dashboard-editable Nimbus choice. See this module's own
    docstring for why this is plain restored local state, never written
    back into entry.options."""

    _attr_has_entity_name = True
    # Same CONFIG marking as NimbusSolverSwitch/NimbusSolverNumber: this
    # is a setting a household chooses, not a reading or a diagnostic.
    _attr_entity_category = EntityCategory.CONFIG
    # nimbus issue #365 (Mark Purcell): no async_update() exists here --
    # state comes from real user selections and RestoreEntity on
    # startup, never from polling anything. Without this, HA's platform
    # 30s poll cadence calls a nonexistent update path every cycle.
    _attr_should_poll = False

    def __init__(
        self,
        entry: ConfigEntry,
        key: str,
        name: str,
        options: list[str],
        default: str,
        sw_version: str | None,
        shared_store: _SharedSelectStore,
    ) -> None:
        self._entry = entry
        self._key = key
        self._default = default
        self._shared_store = shared_store
        self._attr_options = options
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        # Fixed entity_id, same technique/reasoning as
        # NimbusSolverSwitch's own assignment -- one of these per hub, a
        # fixed predictable name is correct and external readers
        # (solver_writer's own bridge read) depend on it.
        self.entity_id = f"select.nimbus_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        self._attr_current_option = default

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        restored = await self.async_get_last_state()
        restored_value: str | None = None
        if restored is not None and restored.state in self._attr_options:
            restored_value = restored.state

        # nimbus issue #342: same freshness compare as switch.py's and
        # number.py's own async_added_to_hass -- a restore-state dump can
        # genuinely be staler than this Store's own last write (the
        # not-fully-diagnosed HA-core startup timing race those modules
        # document), so the Store wins when it has a value and the
        # restore either missed or disagrees.
        stored = await self._shared_store.async_read(self._key)
        if stored is not None and stored[0] in self._attr_options:
            self._attr_current_option = stored[0]
        elif restored_value is not None:
            self._attr_current_option = restored_value
        else:
            self._attr_current_option = self._default

    async def async_select_option(self, option: str) -> None:
        # HA validates `option` against _attr_options before calling
        # this, but assert it anyway rather than persist something the
        # solve-time resolver could never match -- an unknown mode would
        # silently make every override unreachable, which is exactly the
        # failure shape this module's own docstring warns about.
        # nimbus issue #937: worded off `self._key` now that this class backs
        # more than the household mode -- a wrong-entity error message that
        # names the wrong setting sends the reader to the wrong place.
        if option not in self._attr_options:
            raise ValueError(
                f"{option!r} is not a valid Nimbus {self._key} value; "
                f"expected one of {self._attr_options}"
            )
        self._attr_current_option = option
        self.async_write_ha_state()
        await self._shared_store.async_write(self._key, option)


class NimbusPricingSourceSelect(SelectEntity):
    """`select.nimbus_pricing_source` (nimbus #1550): the detected pricing
    providers plus Manual. The current option is derived from the Solver's
    saved pricing fields, so nothing is stored here; see pricing_source.py."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, sw_version: str | None
    ) -> None:
        self._entry = entry
        self._profiles = pricing_source.detected_profiles(hass)
        self._attr_options = [*self._profiles, pricing_source.MANUAL]
        self._attr_unique_id = f"{entry.entry_id}_pricing_source"
        self.entity_id = "select.nimbus_pricing_source"
        self._attr_translation_key = "pricing_source"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )
        self._refresh()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Providers load in any order, and detection needs them loaded, so
        # detect again once HA has started and every few minutes after.
        self.async_on_remove(async_at_started(self.hass, self._redetect))
        self.async_on_remove(
            async_track_time_interval(self.hass, self._redetect, timedelta(minutes=5))
        )

    @callback
    def _redetect(self, *_: Any) -> None:
        self._profiles = pricing_source.detected_profiles(self.hass)
        self._attr_options = [*self._profiles, pricing_source.MANUAL]
        self._refresh()
        self.async_write_ha_state()

    @callback
    def _refresh(self) -> None:
        options = dict(self._entry.options)
        self._attr_current_option = pricing_source.active_label(options, self._profiles)
        self._attr_extra_state_attributes = pricing_source.status(
            options, self._profiles
        )

    async def async_select_option(self, option: str) -> None:
        if option == pricing_source.MANUAL:
            # Nothing to write: prices stay as saved, edited in the Solver
            # settings. Shown as Manual until the options next match a
            # provider.
            self._attr_current_option = option
            self.async_write_ha_state()
            return
        self._profiles = pricing_source.detected_profiles(self.hass)
        profile = self._profiles.get(option)
        if profile is None:
            raise HomeAssistantError(
                f"Nimbus does not detect {option} on this install",
                translation_domain=DOMAIN,
                translation_key="pricing_source_not_detected",
                translation_placeholders={
                    "option": option,
                },
            )
        problems = pricing_source.problems(self.hass, profile)
        if problems:
            raise HomeAssistantError(
                f"Pricing not switched to {option}; nothing changed. "
                + "; ".join(problems),
                translation_domain=DOMAIN,
                translation_key="pricing_source_not_switched",
                translation_placeholders={
                    "option": option,
                    "problems": "; ".join(problems),
                },
            )
        # Both directions in one options write. The hub's update listener
        # reloads it, which runs a fresh solve on the new prices.
        self.hass.config_entries.async_update_entry(
            self._entry,
            options=pricing_source.applied(dict(self._entry.options), profile),
        )


#: Why a mode change was refused, in the household's words.
_MODE_REFUSALS = {
    "dry_run_not_clean": (
        "the dry run is not clean ({changes} setting(s) would change, "
        "{conflicts} conflict(s), {problems} problem(s)). Run Nimbus: Preview "
        "device setup to see them"
    ),
    "mode_transition_not_allowed": (
        "active can only be entered from shadow, after the dry run is clean"
    ),
    "revision_conflict": "the device setup changed meanwhile; try again",
    "no_document": "there is no stored device setup yet; choose shadow first",
    # DC-006 observation slice (#1893).
    "units_undeclared": (
        "these power sensors state no unit, or a misspelt one: {sensors}. "
        "Answer their Repairs (W or kW), or fix the sensors, then try again"
    ),
}


#: The first dry run's wait for the hub's numbers: every 15 s, at most 20
#: times (5 minutes, the regular refresh), then it runs anyway.
_FIRST_REFRESH_RETRY_S = 15
_FIRST_REFRESH_TRIES = 20


class NimbusDeviceSetupModeSelect(SelectEntity):
    """`select.nimbus_device_setup_mode` (nimbus #1574, DC-004): legacy,
    shadow or active, read from the device store, never stored here.
    Choosing one calls the same checked mode change as
    `nimbus_load.device_contract_set_mode`; a refusal raises with its reason
    and changes nothing. Attributes show the stored revision, whether the dry
    run is clean, and how many drift Repairs are open."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, sw_version: str | None) -> None:
        self._entry = entry
        self._attr_options = ["legacy", "shadow", "active"]
        self._attr_unique_id = f"{entry.entry_id}_device_setup_mode"
        self.entity_id = "select.nimbus_device_setup_mode"
        self._attr_translation_key = "device_setup_mode"
        self._attr_current_option = None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Nimbus",
            manufacturer="Nimbus",
            model="Hub",
            sw_version=sw_version,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._async_first_refresh()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_tick, timedelta(minutes=5))
        )

    async def _async_first_refresh(self, *_: Any, tries: int = 0) -> None:
        """The first dry run waits until the hub's numbers are restored, so it
        never reports a problem that is only the startup order (a battery
        whose capacity is not back yet). Every 15 s, at most 20 times, then
        it runs anyway."""
        from homeassistant.helpers.event import async_call_later

        from . import device_contract_ha

        if tries < _FIRST_REFRESH_TRIES and not device_contract_ha.numbers_ready(
            self.hass, self._entry
        ):
            # An async function, so Home Assistant runs the retry on its event
            # loop. A plain lambda is run in a worker thread, where creating
            # a task is refused (0.94.497's devhub validation, 29 Oct 2026:
            # "calls hass.async_create_task from a thread other than the
            # event loop") and the retry never happened.
            async def _retry(_now: Any) -> None:
                await self._async_first_refresh(tries=tries + 1)

            self.async_on_remove(
                async_call_later(self.hass, _FIRST_REFRESH_RETRY_S, _retry)
            )
            return
        await self._async_tick()

    async def _async_tick(self, *_: Any) -> None:
        await self._async_refresh()
        self.async_write_ha_state()

    async def _async_refresh(self) -> None:
        from homeassistant.helpers import issue_registry as ir

        from . import device_contract_ha

        preview = await device_contract_ha.async_preview(self.hass, self._entry)
        prefix = f"{device_contract_ha.ISSUE_DRIFT}_{self._entry.entry_id}_"
        drift = sum(
            1
            for (domain, issue_id) in ir.async_get(self.hass).issues
            if domain == DOMAIN and issue_id.startswith(prefix)
        )
        self._attr_current_option = preview["mode"]
        self._attr_extra_state_attributes = {
            "revision": preview["revision"],
            "dry_run_clean": preview["clean"],
            "dry_run_changes": len(preview["effective_diff"]),
            "dry_run_conflicts": len(preview["conflicts"]),
            "dry_run_problems": len(preview["problems"]),
            # Which problems, not just how many: a count alone left one on a
            # test install undiagnosable for hours (28 Oct 2026).
            "dry_run_problem_list": [
                {"code": p.get("code"), "path": p.get("path")}
                for p in preview["problems"]
            ],
            "devices": len(preview["devices"]),
            "drift_repairs": drift,
        }

    async def async_select_option(self, option: str) -> None:
        from . import device_contract_ha

        if option == self._attr_current_option:
            return
        result = await device_contract_ha.async_set_mode(self.hass, self._entry, option)
        await self._async_refresh()
        self.async_write_ha_state()
        if not result.get("ok"):
            code = str(result.get("code"))
            reason = _MODE_REFUSALS.get(code, code).format(
                changes=len(result.get("effective_diff") or ()),
                conflicts=len(result.get("conflicts") or ()),
                problems=len(result.get("problems") or ()),
                sensors=", ".join(result.get("sensors") or ()),
            )
            raise HomeAssistantError(
                f"Device setup mode not changed to {option}: {reason}.",
                translation_domain=DOMAIN,
                translation_key="device_setup_mode_not_changed",
                translation_placeholders={
                    "option": option,
                    "reason": reason,
                },
            )
