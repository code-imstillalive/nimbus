"""The switch each household member gets: "<name> home".

Tap it when they come or go. It follows their usual nights, or whatever says
they are home, by itself (household_members.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.util import dt as dt_util

from .const import CONF_HOUSEHOLD_MEMBER_FOLLOWS, CONF_HOUSEHOLD_MEMBER_NAME, DOMAIN
from .household_members import MemberLog, expected, is_known, stay_day
from .sensor_flattened import resolve_via_device_field

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.core import Event


class NimbusMemberHomeSwitch(SwitchEntity):
    """ "<name> home": tap it when someone comes or goes."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "household_member_home"

    def __init__(
        self,
        entry: ConfigEntry,
        sub: ConfigSubentry,
        log: MemberLog,
        hub_device_id: str | None = None,
    ) -> None:
        self._entry, self._sub, self._log = entry, sub, log
        name = str(sub.data.get(CONF_HOUSEHOLD_MEMBER_NAME) or sub.title)
        self._attr_unique_id = f"{entry.entry_id}_{sub.subentry_id}_home"
        from homeassistant.util import slugify

        self.entity_id = f"switch.nimbus_{slugify(name)}_home"
        self._attr_device_info = DeviceInfo(
            # Their own device: one shared with the hub moves between the two,
            # and Home Assistant then removes the switch with it.
            identifiers={(DOMAIN, f"{entry.entry_id}_{sub.subentry_id}")},
            name=name,
            manufacturer="Nimbus",
            model="Household member",
            **resolve_via_device_field(  # type: ignore[typeddict-item]
                hub_device_id, entry.entry_id
            ),
        )

    @property
    def is_on(self) -> bool:
        now = dt_util.now()
        return expected(self.hass, self._sub, self._log, stay_day(now), now)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.now()
        first = stay_day(now)
        return {
            "next_nights": {
                (first + timedelta(days=i)).isoformat(): expected(
                    self.hass, self._sub, self._log, first + timedelta(days=i), now
                )
                for i in range(7)
            }
        }

    async def async_added_to_hass(self) -> None:
        from homeassistant.core import callback
        from homeassistant.helpers.event import (
            async_track_state_change_event,
            async_track_time_change,
        )

        changed = callback(lambda event=None: self._changed(event))
        follows = self._sub.data.get(CONF_HOUSEHOLD_MEMBER_FOLLOWS)
        if follows:
            self.async_on_remove(
                async_track_state_change_event(self.hass, [follows], changed)
            )
        self.async_on_remove(
            async_track_time_change(self.hass, changed, minute=0, second=5)
        )
        self._changed()

    def _changed(self, _event: Event[Any] | datetime | None = None) -> None:
        now = dt_util.now()
        if is_known(self._sub, self._log):
            self._log.saw(self._sub.subentry_id, self.is_on, now)
        self._log.save()
        self.async_write_ha_state()

    async def _async_tap(self, home: bool) -> None:
        self._log.tapped(self._sub.subentry_id, home, dt_util.now())
        self._changed()
        for coordinator in (getattr(self._entry, "runtime_data", None) or {}).values():
            if hasattr(coordinator, "async_request_refresh"):
                # In the background: the tap must not wait for every load.
                self.hass.async_create_task(coordinator.async_request_refresh())

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_tap(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_tap(False)
