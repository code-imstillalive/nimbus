"""Household member subentry flow: a person whose stays the forecasts learn.

Reached by "+ Add" on the Nimbus hub, like a Load. Only a name is needed. The
person need not be a Home Assistant user (household, 26 Dec 2026).
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.helpers import selector

from ..const import (
    CONF_HOUSEHOLD_MEMBER_FOLLOWS,
    CONF_HOUSEHOLD_MEMBER_NAME,
    CONF_HOUSEHOLD_MEMBER_SIGN,
    CONF_HOUSEHOLD_MEMBER_USUAL_DAYS,
)
from ..household_members import WEEKDAYS
from . import form_action_placeholders, missing_entity_errors

_FOLLOWS = [
    "person",
    "device_tracker",
    "calendar",
    "schedule",
    "input_boolean",
    "binary_sensor",
]
_SIGNS = [
    "climate",
    "light",
    "media_player",
    "fan",
    "switch",
    "binary_sensor",
    "input_boolean",
    "person",
    "device_tracker",
]


def _schema(defaults: dict[str, Any]) -> vol.Schema:
    # suggested_value, never default=, so a cleared field stays cleared (#339).
    def given(key: str) -> dict[str, Any]:
        return {"suggested_value": defaults.get(key)}

    return vol.Schema(
        {
            vol.Required(
                CONF_HOUSEHOLD_MEMBER_NAME,
                description=given(CONF_HOUSEHOLD_MEMBER_NAME),
            ): selector.TextSelector(),
            vol.Optional(
                CONF_HOUSEHOLD_MEMBER_USUAL_DAYS,
                description=given(CONF_HOUSEHOLD_MEMBER_USUAL_DAYS),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(WEEKDAYS),
                    multiple=True,
                    translation_key=CONF_HOUSEHOLD_MEMBER_USUAL_DAYS,
                )
            ),
            vol.Optional(
                CONF_HOUSEHOLD_MEMBER_SIGN,
                description=given(CONF_HOUSEHOLD_MEMBER_SIGN),
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain=_SIGNS)),
            vol.Optional(
                CONF_HOUSEHOLD_MEMBER_FOLLOWS,
                description=given(CONF_HOUSEHOLD_MEMBER_FOLLOWS),
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain=_FOLLOWS)),
        }
    )


class NimbusHouseholdMemberSubentryFlowHandler(ConfigSubentryFlow):
    """Add (or reconfigure) one household member."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = (
            self._get_reconfigure_subentry()
            if self.source == SOURCE_RECONFIGURE
            else None
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = missing_entity_errors(self.hass, _schema(user_input), user_input)
            name = str(user_input[CONF_HOUSEHOLD_MEMBER_NAME]).strip()
            if not name:
                errors[CONF_HOUSEHOLD_MEMBER_NAME] = "name_needed"
            if not errors:
                data = {**user_input, CONF_HOUSEHOLD_MEMBER_NAME: name}
                if subentry is not None:
                    return self.async_update_and_abort(
                        self._get_entry(), subentry, title=name, data=data
                    )
                return self.async_create_entry(title=name, data=data)
        shown = user_input or (dict(subentry.data) if subentry is not None else {})
        return self.async_show_form(
            description_placeholders=form_action_placeholders(self),
            step_id="user",
            data_schema=_schema(shown),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self.async_step_user(user_input)
