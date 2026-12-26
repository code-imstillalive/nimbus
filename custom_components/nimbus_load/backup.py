"""Backup platform: leave Nimbus's own files alone while a backup is packed.

Home Assistant calls this before and after every backup. The packer lists a
folder and then adds each file, and as shipped it fails the WHOLE backup when
a listed file is gone by the time it gets there. Nimbus writes the plan's
decision inputs every five minutes (through a temporary file) and deletes the
expired ones, so those wait until the backup is done. The records are kept in
memory meanwhile.

Neither function may raise: that would fail the backup too.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from . import decision_inputs_store


async def async_pre_backup(hass: HomeAssistant) -> None:
    """A backup is starting."""
    decision_inputs_store.pause()


async def async_post_backup(hass: HomeAssistant) -> None:
    """The backup is done, or failed."""
    decision_inputs_store.resume()
