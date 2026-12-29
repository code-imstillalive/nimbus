"""Configure -> Device setup: the existing-install path (DC-007 slice 2, #1574).

One menu on the hub's own Configure, offering what DC-007's spec lists for an
install that already exists:

- in `legacy`: the dry run, and the move to `shadow` when it is clean
  (DC-005 decision 7: confirming needs a stored document);
- in `shadow` and `active`: **Review what Nimbus finds** (DC-005's
  rediscovery as one choice per difference: a fill, a rename or a new device
  pre-ticked, an alternative to a confirmed binding never), and **Mode**.
  A solar, battery or load that may be one the home already has is never
  ticked: it is asked about on a page of its own, all of a kind together.

Every step goes through the same services the actions use
(`device_contract_ha`): nothing here writes a setting or the store itself.
An options flow ends by saving the entry's options, so each step saves them
as they are *after* the step's own commit: a view written by the commit is
never put back.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.helpers import selector

from . import missing_entity_errors

#: The one entity field each device-setup step takes, for the #2392 check.
_ENTITY_FIELD = vol.Schema({vol.Optional("entity_id"): selector.EntitySelector()})

#: The difference kinds pre-ticked on Review (DC-007, the existing-install path).
_PRE_TICKED = ("fill", "renamed", "new_device")


def _describe(difference: dict[str, Any]) -> str:
    """One rediscovery difference in plain words."""
    kind = difference.get("kind")
    where = f"{difference.get('device')} {str(difference.get('role') or '').replace('_', ' ')}".strip()
    if kind == "fill":
        source = (difference.get("binding") or {}).get("source") or {}
        found = source.get("entity_id") or source.get("statistic_id")
        return f"Fill {where}: {found}"
    if kind == "renamed":
        return (
            f"Renamed {where}: {difference.get('stored_entity_id')} is now "
            f"{difference.get('entity_id')}"
        )
    if kind == "alternative":
        found = (difference.get("candidate") or {}).get("source")
        return f"Alternative for {where}: {found} (yours stays unless you tick this)"
    if kind == "new_device":
        device = difference.get("device") or {}
        name = device.get("name") or device.get("id")
        source = _first_source(device)
        if source in (None, name):  # the Energy Dashboard has no name for it
            return f"New device: {name}"
        return f"New device: {name} ({source})"
    return f"{kind}: {where}"


def _first_source(device: dict[str, Any]) -> str | None:
    """The first sensor a discovered device is bound to, so two devices with
    the same name (two inverters' batteries, both "Battery") can be told apart."""
    for binding in (device.get("bindings") or {}).values():
        source = (binding or {}).get("source") or {}
        found = source.get("entity_id") or source.get("statistic_id")
        if found:
            return str(found)
    return None


#: Batteries a single review can give a capacity to, one box each (#2537).
MAX_NEW_BATTERIES = 4


#: What the match page calls each kind it asks about, in the order it asks.
_MATCH_WORDS = {"solar": "solar", "battery": "battery", "load": "load"}


def _capacity_box() -> Any:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=0.1,
            max=1000,
            step=0.1,
            unit_of_measurement="kWh",
            mode=selector.NumberSelectorMode.BOX,
        )
    )


def _batteries_text(batteries: list[dict[str, Any]]) -> str:
    listed = "; ".join(
        f"battery {n} is {_describe(d).removeprefix('New device: ')}"
        for n, d in enumerate(batteries, start=1)
    )
    return f" Each new battery's own usable capacity: {listed}." if listed else ""


def _load_pairs(
    group: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Each found load with each stored one it may be, in the order shown."""
    return [(d, yours) for d in group for yours in d["may_be"]]


def _new_batteries(differences: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The new batteries a review offers, in order, at most MAX_NEW_BATTERIES."""
    return [
        d
        for d in differences
        if d.get("kind") == "new_device"
        and (d.get("device") or {}).get("kind") == "battery"
    ][:MAX_NEW_BATTERIES]


def _choice(difference: dict[str, Any], capacity: float | None) -> dict[str, Any]:
    """The `device_contract_confirm` choice for one ticked difference."""
    kind = difference["kind"]
    if kind == "new_device":
        device = difference["device"]
        out: dict[str, Any] = {"kind": kind, "device": device["id"]}
        if device.get("kind") == "battery" and capacity:
            out["capacity"] = {"value": capacity, "unit": "kWh", "basis": "usable"}
        return out
    entity_id = {
        "fill": lambda d: (
            (d.get("binding") or {}).get("source", {}).get("entity_id")
            or (d.get("binding") or {}).get("source", {}).get("statistic_id")
        ),
        "renamed": lambda d: d.get("entity_id"),
        "alternative": lambda d: (d.get("candidate") or {}).get("source"),
    }[kind](difference)
    return {
        "kind": kind,
        "device": difference.get("device"),
        "role": difference.get("role"),
        "entity_id": entity_id,
    }


class DeviceSetupSteps:
    """Mixed into the hub's options flow: Configure -> Device setup."""

    hass: Any
    config_entry: Any
    _review: dict[str, Any] | None = None
    _choices: list[dict[str, Any]] | None = None
    _edit: dict[str, Any] | None = None

    def _finish(self) -> Any:
        # The options as they are now, after any commit this step made.
        return self.async_create_entry(data=dict(self.config_entry.options))  # type: ignore[attr-defined]

    async def _mode(self) -> str:
        from .. import device_contract_ha

        return (await device_contract_ha.async_preview(self.hass, self.config_entry))[
            "mode"
        ]

    async def async_step_device_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """The Device setup menu, by mode."""
        mode = await self._mode()
        options = (
            ["device_setup_dry_run"]
            if mode == "legacy"
            else [
                "device_setup_review",
                "device_setup_edit",
                "device_setup_control",
                "device_setup_mode",
            ]
        )
        return self.async_show_menu(  # type: ignore[attr-defined]
            step_id="device_setup",
            menu_options=options,
            description_placeholders={"mode": mode},
        )

    async def async_step_device_setup_dry_run(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """What the device setup would build from today's settings, and the
        move to `shadow` when the dry run is clean."""
        from .. import device_contract_ha

        preview = await device_contract_ha.async_preview(self.hass, self.config_entry)
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get("go_shadow"):
                return self._finish()
            result = await device_contract_ha.async_set_mode(
                self.hass, self.config_entry, "shadow"
            )
            if result.get("ok"):
                return self._finish()
            errors["base"] = "mode_refused"
        lines = [
            f"- {c['code']}: {c['path']}" for c in preview.get("conflicts") or ()
        ] + [
            f"- {d['path']}: {d['now']} -> {d['after']}"
            for d in preview.get("effective_diff") or ()
        ]
        schema = (
            vol.Schema(
                {vol.Optional("go_shadow", default=False): selector.BooleanSelector()}
            )
            if preview.get("clean")
            else vol.Schema({})
        )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_dry_run",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "result": "clean: nothing would change"
                if preview.get("clean")
                else "not clean",
                "details": "\n".join(lines) or "- nothing",
            },
        )

    async def async_step_device_setup_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Legacy, shadow or active, through the same checks as the select."""
        from .. import device_contract_ha

        preview = await device_contract_ha.async_preview(self.hass, self.config_entry)
        errors: dict[str, str] = {}
        if user_input is not None:
            target = user_input["mode"]
            if target == preview["mode"]:
                return self._finish()
            result = await device_contract_ha.async_set_mode(
                self.hass, self.config_entry, target
            )
            if result.get("ok"):
                return self._finish()
            errors["base"] = "mode_refused"
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_mode",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "mode", default=preview["mode"]
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["legacy", "shadow", "active"],
                            translation_key="device_setup_mode",
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "mode": preview["mode"],
                "result": "clean" if preview.get("clean") else "not clean",
            },
        )

    async def async_step_device_setup_review(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Review what Nimbus finds: one tick per difference."""

        errors: dict[str, str] = {}
        if user_input is not None and self._review is not None:
            differences = self._review["differences"]
            ticked = [int(i) for i in user_input.get("choices") or ()]
            # One box per new battery (#2537): a single shared box gave every
            # new battery the same capacity, so two batteries got the total each.
            capacities = {
                d["device"]["id"]: user_input.get(f"capacity_kwh_{n}")
                for n, d in enumerate(_new_batteries(differences), start=1)
            }
            choices = [
                _choice(
                    differences[i],
                    capacities.get((differences[i].get("device") or {}).get("id"))
                    if differences[i]["kind"] == "new_device"
                    else None,
                )
                for i in ticked
            ]
            linked = self._review["linked"]
            if linked and "linked" in user_input:
                kept = set(user_input["linked"])
                choices += [
                    {"kind": "unlink", "device": x["device"]["id"]}
                    for i, x in enumerate(linked)
                    if str(i) not in kept
                ]
            self._choices = choices
            return await self._next_match()
        return await self._show_review(errors)

    async def _show_review(self, errors: dict[str, str]) -> Any:
        """The review page as things are now; straight to the match page when
        that is all there is to ask."""
        from .. import device_contract_ha

        self._review = await device_contract_ha.async_discover(
            self.hass, self.config_entry
        )
        found = [
            d
            for d in self._review.get("differences") or ()
            if d.get("kind") in ("fill", "renamed", "alternative", "new_device")
        ]
        differences = [d for d in found if not d.get("may_be")]
        unsure = [d for d in found if d.get("may_be")]
        linked = list(self._review.get("linked") or ())
        self._review.update(
            differences=differences,
            linked=linked,
            unsure=[
                group
                for kind in _MATCH_WORDS
                if (group := [d for d in unsure if d["device"].get("kind") == kind])
            ],
        )
        self._choices = []
        if not differences and not linked and unsure and not errors:
            return await self._next_match()
        if not differences and not linked and not unsure:
            return self.async_show_form(  # type: ignore[attr-defined]
                step_id="device_setup_nothing", data_schema=vol.Schema({})
            )
        options = [
            selector.SelectOptionDict(value=str(i), label=_describe(d))
            for i, d in enumerate(differences)
        ]
        schema: dict[Any, Any] = {}
        if differences:
            schema[
                vol.Optional(
                    "choices",
                    default=[
                        str(i)
                        for i, d in enumerate(differences)
                        if d["kind"] in _PRE_TICKED
                    ],
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, multiple=True)
            )
        batteries = _new_batteries(differences)
        for n, _battery in enumerate(batteries, start=1):
            schema[vol.Optional(f"capacity_kwh_{n}")] = _capacity_box()
        if linked:
            schema[
                vol.Optional("linked", default=[str(i) for i in range(len(linked))])
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=str(i),
                            label=_describe(
                                {"kind": "new_device", "device": x["device"]}
                            ).removeprefix("New device: "),
                        )
                        for i, x in enumerate(linked)
                    ],
                    multiple=True,
                )
            )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_review",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"batteries": _batteries_text(batteries)},
        )

    async def _next_match(self) -> Any:
        """The next kind to ask about, or the save when none is left."""
        assert self._review is not None
        if self._review["unsure"]:
            if self._review["unsure"][0][0]["device"].get("kind") == "load":
                return self._show_loads({})
            return self._show_match({})
        return await self._save_review()

    async def _save_review(self) -> Any:
        """Confirm every answer at once; a refusal starts the review again."""
        from .. import device_contract_ha

        if not self._choices:
            return self._finish()
        assert self._review is not None
        result = await device_contract_ha.async_confirm(
            self.hass, self.config_entry, self._review["revision"], self._choices
        )
        if result.get("ok"):
            return self._finish()
        return await self._show_review(
            {"base": str(result.get("code") or "confirm_refused")}
        )

    async def async_step_device_setup_match(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Solar (or batteries) that may be what the home already has: part of
        it, a device of its own, or left unanswered and asked again."""
        if user_input is None or not self._review or not self._review.get("unsure"):
            return await self._show_review({})
        group = self._review["unsure"][0]
        same = [int(i) for i in user_input.get("same") or ()]
        separate = [int(i) for i in user_input.get("separate") or ()]
        yours = group[0]["may_be"]
        stored = user_input.get("stored_device") or (
            yours[0]["id"] if len(yours) == 1 else None
        )
        capacities = {
            d["device"]["id"]: user_input.get(f"capacity_kwh_{n}")
            for n, d in enumerate(_new_batteries(group), start=1)
        }
        if set(same) & set(separate):
            return self._show_match({"base": "match_both"}, user_input)
        if same and stored is None:
            return self._show_match({"base": "match_which"}, user_input)
        if any(
            group[i]["device"].get("kind") == "battery"
            and not capacities.get(group[i]["device"]["id"])
            for i in separate
        ):
            return self._show_match({"base": "match_capacity"}, user_input)
        assert self._choices is not None
        self._choices += [
            {
                "kind": "same_device",
                "device": group[i]["device"]["id"],
                "stored_device": stored,
            }
            for i in same
        ] + [
            _choice(group[i], capacities.get(group[i]["device"]["id"]))
            for i in separate
        ]
        self._review["unsure"].pop(0)
        return await self._next_match()

    async def async_step_device_setup_match_loads(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Loads that may be ones the home already has: one row for each pair
        of a found load and one of yours, and the found ones once more for a
        load of its own."""
        if user_input is None or not self._review or not self._review.get("unsure"):
            return await self._show_review({})
        group = self._review["unsure"][0]
        pairs = _load_pairs(group)
        same = [pairs[int(i)] for i in user_input.get("same") or ()]
        separate = [group[int(i)] for i in user_input.get("separate") or ()]
        answered = [d["device"]["id"] for d, _y in same]
        answered += [d["device"]["id"] for d in separate]
        if len(set(answered)) < len(answered):
            return self._show_loads({"base": "match_once"}, user_input)
        assert self._choices is not None
        self._choices += [
            {
                "kind": "same_device",
                "device": d["device"]["id"],
                "stored_device": yours["id"],
            }
            for d, yours in same
        ] + [_choice(d, None) for d in separate]
        self._review["unsure"].pop(0)
        return await self._next_match()

    def _show_loads(
        self, errors: dict[str, str], given: dict[str, Any] | None = None
    ) -> Any:
        assert self._review is not None
        given = given or {}
        group = self._review["unsure"][0]

        def ticks(labels: list[str]) -> Any:
            return selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=str(i), label=label)
                        for i, label in enumerate(labels)
                    ],
                    multiple=True,
                )
            )

        found = [_describe(d).removeprefix("New device: ") for d in group]
        pairs = [
            f"{_describe(d).removeprefix('New device: ')} = your {y['name']}"
            for d, y in _load_pairs(group)
        ]
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_match_loads",
            data_schema=vol.Schema(
                {
                    vol.Optional("same", default=given.get("same") or []): ticks(pairs),
                    vol.Optional(
                        "separate", default=given.get("separate") or []
                    ): ticks(found),
                }
            ),
            errors=errors,
        )

    def _show_match(
        self, errors: dict[str, str], given: dict[str, Any] | None = None
    ) -> Any:
        assert self._review is not None
        given = given or {}
        group = self._review["unsure"][0]
        kind = group[0]["device"]["kind"]
        yours = group[0]["may_be"]
        rows = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(
                        value=str(i), label=_describe(d).removeprefix("New device: ")
                    )
                    for i, d in enumerate(group)
                ],
                multiple=True,
            )
        )
        schema: dict[Any, Any] = {
            vol.Optional("same", default=given.get("same") or []): rows
        }
        if len(yours) > 1:
            chosen = given.get("stored_device")
            schema[
                vol.Optional("stored_device", default=chosen)
                if chosen
                else vol.Optional("stored_device")
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=y["id"], label=str(y["name"]))
                        for y in yours
                    ]
                )
            )
        schema[vol.Optional("separate", default=given.get("separate") or [])] = rows
        batteries = _new_batteries(group)
        for n, _battery in enumerate(batteries, start=1):
            key = f"capacity_kwh_{n}"
            schema[
                vol.Optional(key, default=given[key])
                if given.get(key)
                else vol.Optional(key)
            ] = _capacity_box()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_match",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "what": _MATCH_WORDS[kind],
                "yours": ", ".join(str(y["name"]) for y in yours),
                "batteries": _batteries_text(batteries).replace(
                    "Each new battery's own usable capacity",
                    "If it is a battery of its own, give its usable capacity",
                ),
            },
        )

    async def async_step_device_setup_nothing(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Rediscovery found nothing new."""
        return self._finish()

    async def async_step_device_setup_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Advanced, a binding: which device (DC-007 slice 3)."""
        from .. import device_contract_ha

        state = await device_contract_ha.async_state(self.hass, self.config_entry)
        devices = [
            d
            for d in (state.get("document") or {}).get("devices") or ()
            if _editable_roles(d)
        ]
        if user_input is not None:
            device = next(d for d in devices if d["id"] == user_input["device"])
            self._edit = {"revision": state["revision"], "device": device}
            return await self.async_step_device_setup_edit_source()
        if not devices:
            return self.async_show_form(  # type: ignore[attr-defined]
                step_id="device_setup_nothing", data_schema=vol.Schema({})
            )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_edit",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=d["id"], label=str(d.get("name") or d["id"])
                                )
                                for d in devices
                            ]
                        )
                    )
                }
            ),
        )

    async def async_step_device_setup_edit_source(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Advanced, a binding: which role, and its new source. Validated by
        DC-002 before it is saved; a refused one changes nothing."""
        from .. import device_contract_ha

        assert self._edit is not None
        device = self._edit["device"]
        errors: dict[str, str] = {}
        if user_input is not None and "entity_id" in user_input:
            errors = missing_entity_errors(self.hass, _ENTITY_FIELD, user_input)
        if not errors and user_input is not None and "entity_id" in user_input:
            result = await device_contract_ha.async_set_source(
                self.hass,
                self.config_entry,
                self._edit["revision"],
                device["id"],
                user_input["role"],
                user_input["entity_id"],
            )
            if result.get("ok"):
                return self._finish()
            errors["base"] = str(result.get("code") or "confirm_refused")
        roles = _editable_roles(device)
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_edit_source",
            data_schema=vol.Schema(
                {
                    vol.Required("role", default=roles[0]): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=r,
                                    label=f"{r.replace('_', ' ')}: "
                                    f"{device['bindings'][r]['source'].get('entity_id')}",
                                )
                                for r in roles
                            ]
                        )
                    ),
                    vol.Required("entity_id"): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor")
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"name": str(device.get("name") or device["id"])},
        )

    async def async_step_device_setup_control(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Control: which controllable load (DC-007 slice 4)."""
        from .. import device_contract_ha

        state = await device_contract_ha.async_state(self.hass, self.config_entry)
        devices = [
            d
            for d in (state.get("document") or {}).get("devices") or ()
            if device_contract_ha.controllable(d)
        ]
        if user_input is not None:
            device = next(d for d in devices if d["id"] == user_input["device"])
            self._edit = {"revision": state["revision"], "device": device}
            return await self.async_step_device_setup_control_device()
        if not devices:
            return self.async_show_form(  # type: ignore[attr-defined]
                step_id="device_setup_no_control", data_schema=vol.Schema({})
            )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_control",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=d["id"],
                                    label=f"{d.get('name') or d['id']}: "
                                    + (
                                        "Nimbus may control it"
                                        if (d.get("control") or {}).get("authorised")
                                        else "not controlled"
                                    ),
                                )
                                for d in devices
                            ]
                        )
                    )
                }
            ),
        )

    async def async_step_device_setup_control_device(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Control: name the entity, say what Nimbus will command, and need an
        explicit tick. Unticking revokes, at once."""
        from .. import device_contract_ha

        assert self._edit is not None
        device = self._edit["device"]
        control = device.get("control") or {}
        errors: dict[str, str] = {}
        if user_input is not None and user_input.get("authorise"):
            # Only when granting control: revoking must always go through at
            # once, whatever state the device is in (#2392).
            errors = missing_entity_errors(self.hass, _ENTITY_FIELD, user_input)
        if not errors and user_input is not None and "authorise" in user_input:
            result = await device_contract_ha.async_set_control(
                self.hass,
                self.config_entry,
                self._edit["revision"],
                device["id"],
                user_input.get("entity_id"),
                bool(user_input["authorise"]),
                self.context.get("user_id"),  # type: ignore[attr-defined]
            )
            if result.get("ok"):
                return self._finish()
            errors["base"] = str(result.get("code") or "confirm_refused")
        entity: dict[Any, Any] = {}
        if control.get("entity_id"):
            entity = {"default": control["entity_id"]}
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="device_setup_control_device",
            data_schema=vol.Schema(
                {
                    vol.Optional("entity_id", **entity): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain=[
                                "switch",
                                "input_boolean",
                                "climate",
                                "water_heater",
                            ]
                        )
                    ),
                    vol.Required(
                        "authorise", default=bool(control.get("authorised"))
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={"name": str(device.get("name") or device["id"])},
        )

    async def async_step_device_setup_no_control(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """No controllable load to authorise."""
        return self._finish()


def _editable_roles(device: dict[str, Any]) -> list[str]:
    """A device's roles bound to an entity's state: the ones Edit a source
    can switch (a forecast or a statistic needs its own adapter or id)."""
    return sorted(
        role
        for role, b in (device.get("bindings") or {}).items()
        if (b.get("source") or {}).get("kind") == "entity_state"
    )
