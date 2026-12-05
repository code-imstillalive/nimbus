"""Hub-level options for Nimbus -- settings shared across every load.

⚠️ Programmatic callers (scripts, MCP tools, anything driving this flow
over the API rather than a human filling in the UI form): every field
below uses `vol.Optional(key, description={"suggested_value": ...})`,
never `default=`. That means a key genuinely ABSENT from your submitted
`user_input` is ALSO absent from the validated result -- and this step
has no way to tell "the user cleared this field" apart from "this
caller only meant to patch a different field and left this one alone."
A real UI submission always carries every field (the frontend pre-fills
each one from `suggested_value`), so this is invisible there. A
programmatic PARTIAL patch is not safe here: submitting only the 2-3
keys you want to change will silently null every other field on that
step (issue #113/#114, confirmed live -- reproduced via the options-flow
API leaving `temperature_sensor`/`battery_sensor`/`grid_sensor`/
`solar_sensor` wiped after a submission that only meant to touch
`curtailment_sensor`). This is deliberate, documented behavior, not a
bug to work around here -- see #121's own resolution. The fix belongs
in the CALLER: read `entry.options` first, merge your partial dict on
top of it yourself (`{**entry.options, **your_partial_dict}`), and call
`hass.config_entries.async_update_entry(entry, options=merged)`
directly, bypassing this flow entirely. That path can't collide with a
real UI submission, since it's a fully separate code path with an
unambiguous merge contract. Never call this flow's own step handlers
with anything less than the complete set of fields you want preserved.

Set once via the hub's own "Configure" (not "+ Add", which is for loads),
applies to all of them: the same house has one outdoor temperature sensor
and one weather forecast, and there's rarely a reason to retrain 18 loads
on 18 different schedules. Only `load_sensor` genuinely differs per load,
so that's the only field left on the per-load subentry form
(flows/load_subentry.py) -- everything here used to be re-entered on every
single one of 18 loads, which was real, unnecessary friction.

2026-08-20: "Configure" now opens a MENU (Forecaster settings vs Solver
settings) rather than a single form -- the Solver's own real config
surface is substantial enough on its own that cramming it into the same
single screen as the Forecaster's shared sensors would stop being
"logical, simple, clean" per the household's own explicit ask.

2026-08-20, same day, second real ask: "now we just need the dashboard to
allow changing of all of these inputs... grid limits, efficiencies...
cost charges... salvage... etc" -- the 14 plain-numeric Solver fields
(battery capacity/SoH/min-max SoC, max charge/discharge, efficiency, grid
import/export limits, charge/discharge cost, salvage value, P2P bonus
price/volume) moved OUT of this wizard entirely and into their own live,
dashboard-editable number.nimbus_solver_* entities (see number.py's own
module docstring for the full reasoning). What's left here is genuinely
just the 5 entity-POINTER fields -- "which sensor is your SoC/price/
forecast" -- the kind of one-time "what's this called on my system"
choice a wizard is actually right for, not something anyone would slide
on a dashboard. This shrank the wizard from 6 steps to 3 (Battery -> Grid
-> Sources); Power/Policy/P2P no longer exist as separate steps since
every field they used to hold now lives on a dashboard instead.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import OptionsFlowWithConfigEntry
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .. import curtailment
from ..const import (
    ATTR_SIGNAL_ROLE,
    ATTR_SUBENTRY_TYPE,
    CONF_BATTERY_SENSOR,
    CONF_CURTAILMENT_SENSOR,
    CONF_FORECAST_HORIZON_HOURS,
    CONF_GRID_SENSOR,
    CONF_HUMIDITY_SENSOR,
    CONF_HYBRID_RECENT_DAYS,
    CONF_OCCUPANCY_DEPARTURE,
    CONF_OCCUPANCY_ENTITY,
    CONF_OCCUPANCY_ON_MEANS_AWAY,
    CONF_OCCUPANCY_RETURN,
    CONF_RETRAIN_HOUR_LOCAL,
    CONF_SITE_POSTCODE,
    CONF_SOLAR_SENSOR,
    CONF_SOLVER_AEMO_FORECAST_SENSOR,
    CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
    CONF_SOLVER_BATTERY_POWER_SENSOR,
    CONF_SOLVER_BATTERY_SOC_SENSOR,
    CONF_SOLVER_CURTAILMENT_CONTROL_ENTITY,
    CONF_SOLVER_CURTAILMENT_ENABLE_ENTITY,
    CONF_SOLVER_CURTAILMENT_RATED_KW,
    CONF_SOLVER_DISPATCH_ARM_SWITCH,
    CONF_SOLVER_DISPATCH_MODE_SELECT,
    CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY,
    CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY,
    CONF_SOLVER_EXPORT_PRICE_SENSOR,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_3,
    CONF_SOLVER_IMPORT_PRICE_SENSOR,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_3,
    CONF_SOLVER_LOAD_FORECAST_ENTITIES,
    CONF_SOLVER_LOAD_FORECAST_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
    CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
    CONF_SOLVER_PRICE_COMPARISON_SENSORS,
    CONF_SOLVER_PRICE_EVENT_SENSOR,
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
    CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY,
    CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_2,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_3,
    CONF_SOLVER_SOLAR_POWER_SENSOR,
    CONF_SOLVER_WEATHER_FORECAST_SENSOR,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_SWITCHBOARD_BATTERY_CHARGE_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_DISCHARGE_DAILY_SENSOR,
    CONF_SWITCHBOARD_EXPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_EXPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_HOUSE_LOAD_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_IMPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_IMPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_SOLAR_ENERGY_DAILY_SENSOR,
    CONF_TEMPERATURE_FORECAST_SENSOR,
    CONF_TEMPERATURE_SENSOR,
    CONF_TRAIN_DAYS,
    CONF_TRAINING_SOURCE,
    DEFAULT_FORECAST_HORIZON_HOURS,
    DEFAULT_HYBRID_RECENT_DAYS,
    DEFAULT_RETRAIN_HOUR_LOCAL,
    DEFAULT_TRAIN_DAYS,
    DEFAULT_TRAINING_SOURCE,
    MIN_FORECAST_HORIZON_HOURS,
    SIGNAL_ROLE_BATTERY,
    SIGNAL_ROLE_GRID,
    SIGNAL_ROLE_SOLAR,
    SUBENTRY_TYPE_LOAD,
    SUBENTRY_TYPE_SIGNAL,
    TRAINING_SOURCE_CHOICES,
)
from ..energy_prefs import energy_sources
from ..power_input_check import energy_unit_field_errors
from ..price_input_check import (
    PRICE_FIELDS,
    frozen_price_field_errors,
    price_combination_errors,
)
from . import live_numbers, missing_entity_errors
from .device_setup import DeviceSetupSteps
from .solar_forecaster_steps import SolarForecasterSteps

# nimbus #1661: the two price fields the Grid step shows outside "Advanced".
# Household, 20 Oct 2026: every price source stays in view on the Grid
# Prices step, numbered 1-4 in its labels ("it needs to be visible in the
# wizard"); only the event-test and envelope fields collapse.
_GRID_VISIBLE_PRICE_FIELDS = frozenset(
    {
        "solver_import_price_sensor",
        "solver_export_price_sensor",
        "solver_regional_spot_forecast_sensor",
        "solver_aemo_forecast_sensor",
        "solver_regional_spot_current_price_sensor",
        "solver_loss_factor_tni_sensor",
        "solver_loss_factor_dlf_code_sensor",
        "solver_import_price_sensor_2",
        "solver_export_price_sensor_2",
        "solver_import_price_sensor_3",
        "solver_export_price_sensor_3",
    }
)
from ..pricing_autodetect import apply_pricing_suggestions, pricing_suggestions

_LOGGER = logging.getLogger(__name__)


# Curtailment control stays in view on the Sources step: plugging one in is a
# real decision (it is what lets the plan curtail at all), not a refinement.
_SOURCES_VISIBLE_FIELDS = ("solver_curtailment_control_entity",)


async def _curtailment_suggestions(hass: Any) -> str:
    """The limit controls the site's solar inverter integrations expose, as
    the Sources step's own text. The same integrations Find my panels uses
    (the Energy dashboard's solar sources, else whichever report per-array
    power); judged by unit and domain in `curtailment.suggest_controls`.
    Nimbus suggests, the user picks: nothing is filled in."""
    from homeassistant.helpers import entity_registry as er

    from .solar_forecaster_steps import inverters_found, solar_platforms

    try:
        traced = await solar_platforms(hass)
        platforms = traced or {i["platform"] for i in inverters_found(hass, traced)}
        rows = []
        for entry in er.async_get(hass).entities.values():
            if entry.disabled_by or entry.platform not in platforms:
                continue
            state = hass.states.get(entry.entity_id)
            attrs = state.attributes if state is not None else {}
            rows.append(
                {
                    "entity_id": entry.entity_id,
                    "platform": entry.platform,
                    "unit": attrs.get("unit_of_measurement")
                    or entry.unit_of_measurement,
                    "name": attrs.get("friendly_name")
                    or entry.name
                    or entry.original_name,
                }
            )
        found = curtailment.suggest_controls(rows, platforms)
    except Exception:
        _LOGGER.debug("Curtailment control suggestions failed", exc_info=True)
        found = []
    if not found:
        return (
            "Nimbus found no limit control on your solar inverter "
            "integrations; pick any entity that limits your export."
        )
    return "Nimbus found these on your solar inverter integrations: " + "; ".join(
        f"{c['name']} (`{c['entity_id']}`, {curtailment.KIND_LABELS[c['kind']]})"
        for c in found
    )


def _at_least_solver_horizon(value: Any) -> int:
    try:
        return max(int(value), MIN_FORECAST_HORIZON_HOURS)
    except (TypeError, ValueError):
        return DEFAULT_FORECAST_HORIZON_HOURS


def _forecaster_schema(defaults: dict[str, Any]) -> vol.Schema:
    # Real fix (2026-08-22, direct household report: "its not letting me
    # delete anything it remains there even after deleting"). Every
    # Optional ENTITY field below was built with `default=defaults.get(
    # key)` -- the classic, well-documented HA config-flow trap: a
    # voluptuous `default=` isn't just a display hint, it's what
    # voluptuous itself SUPPLIES during validation whenever the
    # submitted payload omits that key. When a user clears an entity
    # picker and submits, the frontend omits the key -- and voluptuous
    # silently refills it right back in with the OLD value from
    # `default=`, so the field can never actually go blank. The correct
    # pattern for a genuinely clearable field is `description={
    # "suggested_value": ...}` -- a pure frontend pre-fill hint that
    # does NOT get injected back into validation, so a real blank
    # submission stays genuinely blank. (`vol.Required` fields below
    # are unaffected -- HA won't let a required field submit truly
    # empty anyway, so "sticky" is the correct behaviour there.)
    return vol.Schema(
        {
            vol.Optional(
                CONF_TEMPERATURE_SENSOR,
                description={"suggested_value": defaults.get(CONF_TEMPERATURE_SENSOR)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            # domain=["sensor", "weather"] (2026-08-24, nimbus #123, Mark
            # Purcell's own real repro): "sensor" alone rejected the
            # natural choice for most installs -- modern HA weather
            # entities no longer carry a "forecast" state attribute at
            # all (removed 2024.x+), so pointing straight at one only
            # works because coordinator.py's own
            # _async_fetch_temperature_forecast() now detects a
            # weather.* entity_id and calls weather.get_forecasts
            # (hourly) internally instead of reading a nonexistent
            # attribute. "sensor" stays accepted too, for anyone who's
            # already built their own forecast-shaped template sensor
            # (or whose weather integration genuinely still uses the
            # old attribute pattern) -- fully backward compatible,
            # zero change for an already-working sensor.* config.
            vol.Optional(
                CONF_TEMPERATURE_FORECAST_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_TEMPERATURE_FORECAST_SENSOR)
                },
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor", "weather"])
            ),
            # Optional -- humidity is a real, validated contributor to
            # forecast accuracy (2026-08-14 backtest), but not every
            # household has a humidity sensor wired up; ml/model.py already
            # defaults to a neutral 50% when this isn't configured, so
            # leaving it unset degrades gracefully rather than breaking.
            vol.Optional(
                CONF_HUMIDITY_SENSOR,
                description={"suggested_value": defaults.get(CONF_HUMIDITY_SENSOR)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            # nimbus #1847: home / away. Any entity whose state says it:
            # a person or zone, a group of people, a presence binary_sensor
            # or input_boolean. The two datetimes are the trip ahead.
            vol.Optional(
                CONF_OCCUPANCY_ENTITY,
                description={"suggested_value": defaults.get(CONF_OCCUPANCY_ENTITY)},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain=["person", "zone", "group", "binary_sensor", "input_boolean"]
                )
            ),
            vol.Optional(
                CONF_OCCUPANCY_ON_MEANS_AWAY,
                default=bool(defaults.get(CONF_OCCUPANCY_ON_MEANS_AWAY, False)),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_OCCUPANCY_DEPARTURE,
                description={"suggested_value": defaults.get(CONF_OCCUPANCY_DEPARTURE)},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain=["input_datetime", "datetime", "sensor"]
                )
            ),
            vol.Optional(
                CONF_OCCUPANCY_RETURN,
                description={"suggested_value": defaults.get(CONF_OCCUPANCY_RETURN)},
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain=["input_datetime", "datetime", "sensor"]
                )
            ),
            # Optional -- HAEO's own solar-curtailment status entity
            # (switch.solar_curtailment on the real system this was built
            # against). Domain is deliberately "switch", not "sensor" --
            # this is a genuinely different entity type than every other
            # field on this form.
            vol.Optional(
                CONF_CURTAILMENT_SENSOR,
                description={"suggested_value": defaults.get(CONF_CURTAILMENT_SENSOR)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="switch")),
            # Optional -- REAL MEASURED power sensors only (this
            # household's own Modbus/inverter readings), never an
            # optimizer's own plan/forecast entity. Point these at
            # whatever your own system calls its battery/grid/solar
            # power sensors -- there's no assumed naming here, unlike
            # the entities this was originally (wrongly) built against.
            vol.Optional(
                CONF_BATTERY_SENSOR,
                description={"suggested_value": defaults.get(CONF_BATTERY_SENSOR)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_GRID_SENSOR,
                description={"suggested_value": defaults.get(CONF_GRID_SENSOR)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_SOLAR_SENSOR,
                description={"suggested_value": defaults.get(CONF_SOLAR_SENSOR)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_FORECAST_HORIZON_HOURS,
                # nimbus #1566: never below the Solver's plan; a value
                # saved before the minimum existed is shown raised, so
                # resubmitting the form cannot fail on it.
                default=_at_least_solver_horizon(
                    defaults.get(
                        CONF_FORECAST_HORIZON_HOURS, DEFAULT_FORECAST_HORIZON_HOURS
                    )
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_FORECAST_HORIZON_HOURS,
                    max=168,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement="hours",
                )
            ),
            vol.Optional(
                CONF_RETRAIN_HOUR_LOCAL,
                default=defaults.get(
                    CONF_RETRAIN_HOUR_LOCAL, DEFAULT_RETRAIN_HOUR_LOCAL
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=23,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement="hour of day (0-23)",
                )
            ),
            vol.Optional(
                CONF_TRAIN_DAYS,
                default=defaults.get(CONF_TRAIN_DAYS, DEFAULT_TRAIN_DAYS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=7,
                    max=180,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement="days",
                )
            ),
            vol.Optional(
                CONF_TRAINING_SOURCE,
                default=defaults.get(CONF_TRAINING_SOURCE, DEFAULT_TRAINING_SOURCE),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(TRAINING_SOURCE_CHOICES),
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_TRAINING_SOURCE,
                )
            ),
            # Only meaningful when training_source=hybrid, but exposed unconditionally
            # -- a dependent-field "only show when X" would need a two-step flow and
            # isn't worth the complexity for one small numeric knob that's a no-op
            # when hybrid isn't selected.
            vol.Optional(
                CONF_HYBRID_RECENT_DAYS,
                default=defaults.get(
                    CONF_HYBRID_RECENT_DAYS, DEFAULT_HYBRID_RECENT_DAYS
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1,
                    max=30,
                    step=1,
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement="days",
                )
            ),
        }
    )


def _entity(
    domain: str = "sensor", include_entities: list[str] | None = None
) -> selector.EntitySelector:
    """`include_entities`, when given a non-empty list, restricts the
    picker's own dropdown to exactly those candidates (2026-08-24, real
    HA behaviour, directly verified: a non-empty list genuinely narrows
    what's offered; an empty list falls through to "no restriction" --
    but every caller here still passes `None`, never `[]`, in that case,
    so this file's own on-disk behaviour never has to depend on that
    empty-list nuance holding forever).

    nimbus issue #340: contrary to what this docstring used to claim,
    HA's EntitySelector DOES enforce include_entities at validation time
    (`vol.In(include_entities)` on every submitted value), so a saved
    value outside the candidate list would make the step -- and with it
    the whole 3-step Solver wizard -- unsubmittable. Callers must
    therefore union any currently-saved value(s) into the list they
    pass here (see _solver_sources_schema()), so the picker restricts
    what's OFFERED as a new choice without ever rejecting what's
    already saved."""
    config: dict[str, Any] = {"domain": domain}
    if include_entities:
        config["include_entities"] = include_entities
    return selector.EntitySelector(selector.EntitySelectorConfig(**config))


def _entity_multi(
    domain: str = "sensor", include_entities: list[str] | None = None
) -> selector.EntitySelector:
    """Real, native HA multi-entity picker -- for the granular, optional
    per-circuit load-summation list (2026-08-23, issue #56's own fix).
    Genuinely empty by default; picking zero entities is a complete no-op,
    not a degraded mode -- see CONF_SOLVER_LOAD_FORECAST_ENTITIES's own
    comment in const.py. `include_entities` -- see _entity()'s own
    docstring above, same mechanism, same safety guarantee."""
    config: dict[str, Any] = {"domain": domain, "multiple": True}
    if include_entities:
        config["include_entities"] = include_entities
    return selector.EntitySelector(selector.EntitySelectorConfig(**config))


def _solver_battery_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_SOLVER_BATTERY_SOC_SENSOR,
                default=defaults.get(CONF_SOLVER_BATTERY_SOC_SENSOR),
            ): _entity(),
            # Optional, unset by default (2026-08-24, nimbus #125) -- see
            # const.py's own CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY comment
            # for the full "hardcoded entity silently overrode a portable
            # install's configured max discharge" story. `description={
            # "suggested_value": ...}`, NOT `default=`, matching this
            # form's own Optional-field convention (see
            # async_step_forecaster's own 2026-08-22/2026-08-24 comments)
            # -- a genuinely optional pointer field must stay clearable.
            vol.Optional(
                CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY
                    )
                },
            ): _entity(domain="number"),
            # Household, 21 Nov 2026: the dispatch helpers the generated
            # Control Panel card shows and flips (it cannot be edited).
            # Optional and blank by default, like the field above.
            vol.Optional(
                CONF_SOLVER_DISPATCH_ARM_SWITCH,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_DISPATCH_ARM_SWITCH)
                },
            ): _entity(domain="input_boolean"),
            vol.Optional(
                CONF_SOLVER_DISPATCH_MODE_SELECT,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_DISPATCH_MODE_SELECT)
                },
            ): _entity(domain="input_select"),
        }
    )


def _solver_grid_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            # Household, 20 Oct 2026: the price sources in the order the
            # Price sources table and the blend use them -- 1 your provider,
            # 2 AEMO (its regional price, made retail by the site's loss
            # factors), 3 and 4 any other forecasts -- all on this one step.
            # They moved here from the Solar & Load step; the option keys
            # are unchanged, so nothing saved moves.
            vol.Required(
                CONF_SOLVER_IMPORT_PRICE_SENSOR,
                default=defaults.get(CONF_SOLVER_IMPORT_PRICE_SENSOR),
            ): _entity(),
            vol.Required(
                CONF_SOLVER_EXPORT_PRICE_SENSOR,
                default=defaults.get(CONF_SOLVER_EXPORT_PRICE_SENSOR),
            ): _entity(),
            # Source 2: AEMO. Forecast, price now, and the site's two loss
            # factor codes (nimbus #1786; see const.py).
            vol.Optional(
                CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR
                    )
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_AEMO_FORECAST_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_AEMO_FORECAST_SENSOR)
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR
                    )
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR)
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR
                    )
                },
            ): _entity(),
            # nimbus #2133: the site's postcode, for the flex telemetry
            # record's region and postcode prefix when no single Companion App
            # geocoded-location sensor gives them. Set once.
            vol.Optional(
                CONF_SITE_POSTCODE,
                description={"suggested_value": defaults.get(CONF_SITE_POSTCODE)},
            ): str,
            # Sources 3 and 4 (2026-08-25): other forecasts to blend, e.g. a
            # retailer's own -- see CONF_SOLVER_IMPORT_PRICE_SENSOR_2/_3 in
            # const.py. description={"suggested_value": ...}, NOT default=,
            # so a configured source can genuinely be cleared.
            vol.Optional(
                CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_IMPORT_PRICE_SENSOR_2)
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_EXPORT_PRICE_SENSOR_2)
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_IMPORT_PRICE_SENSOR_3,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_IMPORT_PRICE_SENSOR_3)
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_EXPORT_PRICE_SENSOR_3,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_EXPORT_PRICE_SENSOR_3)
                },
            ): _entity(),
            # nimbus issue #1213 (Mark Purcell): an optional additive
            # price-event test sensor -- a household-built step-point
            # forecast used to simulate a NEM Market Price Cap or a
            # negative-price floor against the real live forecast. Blank
            # (the default) is a clean no-op, and even a configured sensor
            # does nothing until switch.nimbus_solver_price_event_enabled is
            # armed. description={"suggested_value": ...} rather than
            # default= so it can genuinely be cleared, same convention as
            # every optional source above.
            vol.Optional(
                CONF_SOLVER_PRICE_EVENT_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_PRICE_EVENT_SENSOR)
                },
            ): _entity(),
            # nimbus issue #493 (Signals 4/7 of #489, item 1): an optional
            # live DNSP dynamic import/export envelope -- e.g. Open Dynamic
            # Export's own opModImpLimW/opModExpLimW MQTT-published
            # sensors -- that bounds the plan per period ABOVE AND BEYOND
            # the static max import/export numbers above. Blank (the
            # default) is a clean no-op; see solver_writer.
            # resolve_envelope_limit_kw()'s own docstring for the full
            # "live value or forecast-shaped, unit-aware, falls back to
            # the static limit" behaviour.
            vol.Optional(
                CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY
                    )
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY
                    )
                },
            ): _entity(),
            # 2026-08-29, issue #232 follow-up: native price-triggered
            # solving (issue #256) now lives on a dashboard-editable
            # switch.nimbus_solve_on_price_change + paired
            # number.nimbus_solve_on_price_change_debounce_s -- see
            # switch.py's own module docstring for the full "why not
            # the wizard" story. Same reasoning as every other tuning
            # knob that moved out into number.py in the 2026-08-20
            # refactor: a runtime toggle a household will want to flip
            # off during a debug window shouldn't force a config-flow
            # round-trip through Settings -> Devices & services.
        }
    )


def _with_saved_values(
    candidates: list[str] | None, saved: str | list[str] | None
) -> list[str] | None:
    """Union the currently-saved value(s) for a restricted picker into
    its candidate list (nimbus issue #340). A None/empty candidate list
    means "no restriction" and is returned untouched -- there is nothing
    to be locked out of. Order is preserved; saved extras go last."""
    if not candidates:
        return candidates
    if saved is None:
        return candidates
    saved_list = [saved] if isinstance(saved, str) else [s for s in saved if s]
    extras = [s for s in saved_list if s not in candidates]
    return [*candidates, *extras] if extras else candidates


def _solver_sources_schema(
    defaults: dict[str, Any],
    single_load_forecast_candidates: list[str] | None = None,
    summable_load_forecast_candidates: list[str] | None = None,
) -> vol.Schema:
    """The two `*_candidates` params (2026-08-24, "Group A" of the wizard-
    simplification scoping) narrow the two load-forecast fields' own
    pickers down to Nimbus's real, live forecast output -- see
    _discover_nimbus_load_forecast_candidates()'s own docstring, this
    module's one real source of what belongs in each list. Both default
    to None (== "no restriction", the exact original behaviour) so any
    OTHER caller of this function (there are none live today, but this
    keeps the function itself honestly self-contained rather than
    silently depending on its one real caller always doing discovery
    first) still gets a fully working, if unrestricted, form."""
    # nimbus issue #340: include_entities IS enforced at validation (see
    # _entity()'s docstring), so a saved value outside the live candidate
    # list -- a household's own template forecast, or a wizard opened
    # mid-restart before every Nimbus forecast entity has published --
    # must be folded back into the list, or this step can never be
    # submitted and no Solver setting can be changed at all.
    # Household, 20 Oct 2026 (1.0.0's one-click install, #1930): with no
    # saved choice and exactly ONE whole-house forecast found, that one is the
    # answer -- Nimbus created it, so the household should not have to find
    # its entity id (setup guide, "Find the forecast you just created"). Two
    # or more and nothing is guessed. Taken before the saved value is folded
    # in below, so a saved value always wins.
    load_forecast_default = defaults.get(CONF_SOLVER_LOAD_FORECAST_SENSOR) or (
        single_load_forecast_candidates[0]
        if single_load_forecast_candidates and len(single_load_forecast_candidates) == 1
        else None
    )
    single_load_forecast_candidates = _with_saved_values(
        single_load_forecast_candidates,
        defaults.get(CONF_SOLVER_LOAD_FORECAST_SENSOR),
    )
    summable_load_forecast_candidates = _with_saved_values(
        summable_load_forecast_candidates,
        defaults.get(CONF_SOLVER_LOAD_FORECAST_ENTITIES),
    )
    return vol.Schema(
        {
            vol.Required(
                CONF_SOLVER_SOLAR_FORECAST_SENSOR,
                default=defaults.get(CONF_SOLVER_SOLAR_FORECAST_SENSOR),
            ): _entity(),
            # Optional second solar source (2026-08-22) -- see
            # CONF_SOLVER_SOLAR_FORECAST_SENSOR_2's own comment in
            # const.py for why. Blank is a complete no-op, byte-identical
            # to every install before this field existed --
            # description={"suggested_value": ...}, NOT default=, so it
            # can genuinely be cleared once set (see this schema
            # function's own sibling _forecaster_schema's top-of-function
            # comment for the full "why default= traps a field" story).
            vol.Optional(
                CONF_SOLVER_SOLAR_FORECAST_SENSOR_2,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_SOLAR_FORECAST_SENSOR_2)
                },
            ): _entity(),
            # Optional THIRD solar source (2026-08-22) -- see CONF_SOLVER_
            # SOLAR_FORECAST_SENSOR_3's own comment in const.py for why.
            # Same complete-no-op-when-blank guarantee.
            vol.Optional(
                CONF_SOLVER_SOLAR_FORECAST_SENSOR_3,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_SOLAR_FORECAST_SENSOR_3)
                },
            ): _entity(),
            # Restricted (2026-08-24, Group A) to Nimbus's own real
            # per-signal/per-load forecast entities -- deliberately
            # EXCLUDES sensor.nimbus_household_load_total_forecast (the
            # Solver's own OUTPUT), which is exactly the entity a fresh
            # install with no load subentries configured would otherwise
            # be tempted to point this AT, producing the real, confirmed
            # circular-reference bug issue #118 fixed defensively (see
            # this file's own #118 dated comment history, and
            # _discover_nimbus_load_forecast_candidates()'s docstring
            # below for the precise "why not the aggregate" reasoning).
            vol.Required(
                CONF_SOLVER_LOAD_FORECAST_SENSOR,
                default=load_forecast_default,
            ): _entity(include_entities=single_load_forecast_candidates),
            # Both new, optional, real-bug-fix fields (2026-08-23, issue
            # #56) -- blank/empty is a complete no-op on every install
            # that doesn't set them, same suggested_value (not default=)
            # pattern as the optional solar sources above so they can
            # genuinely be cleared once set. Restricted (2026-08-24,
            # Group A) to genuine per-circuit Load-subentry forecasts --
            # this field's own real job is summing individual circuits,
            # so that's exactly what its own picker now offers.
            vol.Optional(
                CONF_SOLVER_LOAD_FORECAST_ENTITIES,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_LOAD_FORECAST_ENTITIES)
                },
            ): _entity_multi(include_entities=summable_load_forecast_candidates),
            vol.Optional(
                CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR
                    )
                },
            ): _entity(),
            # Built-in EPR/regret/tracking quality scoring (2026-08-25) --
            # see these two fields' own comments in const.py for the full
            # "real measured, not forecast" reasoning. Blank on either is
            # a clean no-op (compute_daily_quality_report() simply never
            # runs), same convention as every other optional field here.
            vol.Optional(
                CONF_SOLVER_SOLAR_POWER_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_SOLAR_POWER_SENSOR)
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_BATTERY_POWER_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_BATTERY_POWER_SENSOR)
                },
            ): _entity(),
            # Curtailment control (curtailment.py, const.py): any
            # integration's limit number or switch. Never pre-filled from a
            # suggestion: plugging one in changes what the plan may do, so
            # the household picks it. Blank = this site cannot curtail.
            vol.Optional(
                CONF_SOLVER_CURTAILMENT_CONTROL_ENTITY,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_CURTAILMENT_CONTROL_ENTITY
                    )
                },
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=list(curtailment.CONTROL_DOMAINS))
            ),
            vol.Optional(
                CONF_SOLVER_CURTAILMENT_ENABLE_ENTITY,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_CURTAILMENT_ENABLE_ENTITY
                    )
                },
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=list(curtailment.ENABLE_DOMAINS))
            ),
            vol.Optional(
                CONF_SOLVER_CURTAILMENT_RATED_KW,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_CURTAILMENT_RATED_KW)
                },
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=1000,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            # Real bug fix (Mark Purcell, issue #299, 2026-08-31) -- see
            # this field's own comment in const.py for the full "SigEnergy
            # reports the opposite battery-power sign" story. Off (the
            # default) is byte-for-byte identical to every install before
            # this field existed.
            vol.Optional(
                CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE
                    )
                },
            ): selector.BooleanSelector(),
            # Optional retailer-specific settlement hook -- see this
            # field's own comment in const.py for the full "why this one
            # genuinely can't be made retailer-agnostic by reading
            # recorder history alone" reasoning.
            vol.Optional(
                CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR
                    )
                },
            ): _entity(),
            # Real hardcoded-foreign-entity audit (2026-09-02) -- see each
            # field's own comment in const.py for the full real-bug
            # story. All four blank by default (a clean no-op, same
            # convention as every other optional field here): the
            # richer price-forecast-array path, the AEMO-anchored far-
            # horizon extrapolation, the empirical retail-markup offset,
            # and the real live P2P-matched rate all simply don't run,
            # falling back to whatever CONF_SOLVER_IMPORT_PRICE_SENSOR/
            # EXPORT_PRICE_SENSOR's own simpler generic path already
            # provides -- never a crash, never a degraded mode.
            vol.Optional(
                CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR
                    )
                },
            ): _entity(),
            vol.Optional(
                CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR
                    )
                },
            ): _entity(),
            # nimbus #1537: an optional second matched-rate source, merged
            # per period with the first (see const.py).
            vol.Optional(
                CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2
                    )
                },
            ): _entity(),
            # nimbus #1786: recorded for comparison only, never read by the
            # solve (see const.py).
            vol.Optional(
                CONF_SOLVER_PRICE_COMPARISON_SENSORS,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_PRICE_COMPARISON_SENSORS
                    )
                },
            ): _entity_multi(),
            # nimbus issue #567: an ADDITIONAL/alternative price-spike
            # trigger for a household with a real named alert product
            # (e.g. Amber's own Spike) -- see const.py's own comment on
            # CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY for the full mechanism
            # (the PRIMARY trigger, a plain $/kWh threshold, is a live
            # number.py entity, not a wizard field). Blank is a complete
            # no-op -- the threshold alone is a fully working install.
            vol.Optional(
                CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY,
                description={
                    "suggested_value": defaults.get(
                        CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY
                    )
                },
            ): _entity(domain="binary_sensor"),
            # Dashboard temp/humidity mirror -- see this field's own
            # comment in const.py for why it's a separate field rather
            # than reusing the Forecaster-level temperature_forecast_
            # sensor. Same dual-domain picker as that field (built
            # directly, not via _entity(), which is typed str-only) --
            # modern weather.* entities are the natural choice for most
            # installs, see CONF_TEMPERATURE_FORECAST_SENSOR's own
            # comment in _forecaster_schema above.
            vol.Optional(
                CONF_SOLVER_WEATHER_FORECAST_SENSOR,
                description={
                    "suggested_value": defaults.get(CONF_SOLVER_WEATHER_FORECAST_SENSOR)
                },
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor", "weather"])
            ),
        }
    )


def _discover_nimbus_load_forecast_candidates(
    hass: Any,
) -> tuple[list[str], list[str]]:
    """ "Group A" of the 2026-08-24 wizard-simplification scoping (direct
    Mark Purcell critique, relayed: entity-pointer fields are confusing
    to fill in cold, since a fresh install has no way to know which of
    its own dozens of live entities are the RIGHT kind of candidate).
    Mirrors the already-proven, already-live pattern nimbus-topology-card.js
    uses client-side (_discoverLoads()/_discoverPowerSignalsByRole()) --
    scan hass.states for Nimbus's own real, live forecast entities
    (every one is tagged with ATTR_SUBENTRY_TYPE at publish time, see
    sensor.py's NimbusForecastSensor), then use that same tag (plus, for
    power signals, the explicit ATTR_SIGNAL_ROLE -- never guessed from
    naming, same reasoning as CONF_SIGNAL_ROLE's own const.py comment)
    to sort them into the two genuinely different things this wizard
    step's two entity-pointer fields each actually want.

    Returns (single_load_forecast_candidates, summable_load_forecast_
    candidates) -- deliberately two separate lists, not one, because the
    two real fields these feed have two different, non-overlapping real
    answers:

    - solver_load_forecast_sensor (single-select, "point at ONE whole-
      house load forecast") wants a Power Signal subentry whose role is
      genuinely "other" (i.e. explicitly NOT battery/solar/grid -- a
      household's own "Whole House Load"/"CB Total Combined Power"-style
      signal), or, less commonly, a single Load subentry directly.
      Deliberately, precisely EXCLUDES sensor.nimbus_household_load_
      total_forecast (the Solver's own per-solve OUTPUT, a
      _NimbusSolverPushSensor, never tagged with ATTR_SUBENTRY_TYPE at
      all -- confirmed via direct source read, 2026-08-24) -- pointing
      this field at that entity is exactly the real, confirmed circular-
      reference bug issue #118 fixed defensively (this function's own
      job is to stop an installer from ever being OFFERED that footgun
      in the first place, not just catch it after the fact).
    - solver_load_forecast_entities (multi-select, "sum these individual
      circuits") wants real, individual Load-subentry forecasts only --
      exactly what this field's own summation logic (sum_load_
      forecasts()) is built to consume.

    Returns ([], []) on any failure (hass not fully ready, an
    unexpected attribute shape) -- same graceful-degradation convention
    as this module's sibling _energy_dashboard_switchboard_suggestions()
    above: a discovery failure must only ever mean "show every entity,
    unrestricted" (both _entity()/_entity_multi() treat an empty list as
    "no restriction"), never break the wizard step itself.
    """
    single: list[str] = []
    summable: list[str] = []
    try:
        for state in hass.states.async_all("sensor"):
            subentry_type = state.attributes.get(ATTR_SUBENTRY_TYPE)
            if subentry_type == SUBENTRY_TYPE_LOAD:
                summable.append(state.entity_id)
                single.append(state.entity_id)
            elif subentry_type == SUBENTRY_TYPE_SIGNAL:
                role = state.attributes.get(ATTR_SIGNAL_ROLE)
                if role not in (
                    SIGNAL_ROLE_BATTERY,
                    SIGNAL_ROLE_SOLAR,
                    SIGNAL_ROLE_GRID,
                ):
                    single.append(state.entity_id)
    except Exception:
        return [], []
    return single, summable


def _type_safe_entity_suggestions(hass: Any) -> dict[str, str]:
    """ "Group B" of the 2026-08-24 wizard-simplification scoping -- a
    real, live device_class scan for the handful of RAW HARDWARE fields
    (temperature/humidity/battery-SoC) where Nimbus has no self-
    describing tag of its own to lean on (unlike Group A's Nimbus
    forecast entities, which always carry ATTR_SUBENTRY_TYPE, a 100%
    reliable signal Nimbus itself controls). Deliberately a SUGGESTION
    (suggested_value, exactly `_energy_dashboard_switchboard_suggestions`'
    own already-proven mechanism above), never a picker restriction --
    a hard include_entities/device_class filter on these fields would
    risk permanently hiding a household's own genuinely-correct sensor
    if it happens to be an untagged template sensor (a real, common
    real-world shape, and worse than the current no-restriction status
    quo, not better).

    Narrower scope than a naive "device_class-filter everything raw"
    approach, and deliberately so -- reasoned through explicitly rather
    than assumed:

    - CONF_TEMPERATURE_SENSOR / CONF_HUMIDITY_SENSOR (device_class
      temperature/humidity): only suggested when EXACTLY ONE live
      sensor of that device_class exists system-wide. Multiple matches
      (a household with several climate sensors) is a real, common
      case -- guessing one arbitrarily would be actively misleading, so
      it's left unsuggested instead, identical to today's behaviour.
    - CONF_SOLVER_BATTERY_SOC_SENSOR (device_class battery): same
      exactly-one rule. Real, honest limitation: device_class=battery
      is also the standard HA convention for low-battery-level
      diagnostics on completely unrelated devices (door sensors,
      remotes, ...) -- on a household with several such devices this
      will essentially always come back empty, which is fine (empty
      means "no regression from today", never "a wrong guess").
    - CONF_BATTERY_SENSOR / CONF_GRID_SENSOR / CONF_SOLAR_SENSOR
      (Forecaster's own shared power sensors) and CONF_SOLVER_IMPORT_
      PRICE_SENSOR / CONF_SOLVER_EXPORT_PRICE_SENSOR are deliberately
      EXCLUDED from this function entirely, not merely rarer -- even
      when device_class narrows candidates to exactly one, there is no
      way to tell FROM device_class alone whether one lone power sensor
      is battery vs grid vs solar, or whether one lone monetary sensor
      is the import vs export price. Suggesting the same entity for two
      different fields (or the wrong one of a pair) would be
      confidently, silently wrong -- worse than staying silent.

    Returns {} on any failure (same graceful-degradation convention as
    every other real-live-data helper in this module).
    """
    try:
        candidates: dict[str, list[str]] = {
            "temperature": [],
            "humidity": [],
            "battery": [],
        }
        for state in hass.states.async_all("sensor"):
            device_class = state.attributes.get("device_class")
            if device_class in candidates:
                candidates[device_class].append(state.entity_id)
        suggestions: dict[str, str] = {}
        if len(candidates["temperature"]) == 1:
            suggestions[CONF_TEMPERATURE_SENSOR] = candidates["temperature"][0]
        if len(candidates["humidity"]) == 1:
            suggestions[CONF_HUMIDITY_SENSOR] = candidates["humidity"][0]
        if len(candidates["battery"]) == 1:
            suggestions[CONF_SOLVER_BATTERY_SOC_SENSOR] = candidates["battery"][0]
    except Exception:
        return {}
    return suggestions


async def _energy_dashboard_solver_source_suggestions(hass: Any) -> dict[str, str]:
    """Starting-point suggestions for the Solver's own source fields, read from
    HA's Energy Dashboard config (nimbus issues #1067 / #448).

    The switchboard form has had this since #554; the Solver's Sources step --
    the form with the most fields, and per #1067 "the highest chance of being
    pointed somewhere wrong" -- never did. This closes that gap without adding a
    single field, which is the whole point: the household's own steer is
    *"wizard less complex and quicker"*, and Mark's standing principle is to
    remove wizard values rather than add cleverness beside them.

    Same two safeguards as `_energy_dashboard_switchboard_suggestions()`, and for
    the same reason -- they are the answer to the household's own question about
    that feature, "how would we know its correctness?":

    1. **Type safety.** Every candidate is checked against what its own state
       actually looks like before being offered. `sensor.grid_active_power` LOOKS
       like the obvious grid sensor and is actually a HAEO forecast on this very
       install (topology_map.yaml's own note) -- that class of mistake is what
       this catches.
    2. **Never silent.** The caller folds these in as `suggested_value` only, for
       fields that are genuinely unset, and a human still has to submit the form.
       A saved value always wins.

    Returns {} on ANY failure. A household with no Energy Dashboard configured,
    an older HA, or an unexpected shape must simply see an unfilled form -- never
    a broken wizard step. Matching `_discover_nimbus_load_forecast_candidates()`'s
    own posture directly above.

    **What is deliberately NOT suggested**, because the restraint matters more
    than the coverage:

    * **Power sensors.** The Energy Dashboard holds ENERGY statistics (kWh,
      `total_increasing`); Nimbus's `solver_battery_power_sensor` and
      `solver_solar_power_sensor` want POWER (kW). Those are different quantities
      on different entities. The tempting bridge -- find the power sensor on the
      same device -- is a guess wearing discovery's clothes, and putting an
      energy stat in a power field is precisely the wrong-kind error safeguard 1
      exists to stop, arriving from the inside.
    * **Forecast sensors.** The solar source names a forecast CONFIG ENTRY, not a
      forecast entity, and that mapping differs per integration. A wrong forecast
      entity fails silently and expensively.
    """
    suggestions: dict[str, str] = {}
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        # nimbus #1589: HA 2026.3+ stores a grid source flat (one connection
        # per source), not as flow_from / flow_to lists; normalised so the
        # loop below reads both.
        sources = energy_sources(manager.data)
    except Exception:
        return {}

    def _numeric_entity(entity_id: object) -> str | None:
        """An entity whose CURRENT state parses as a number.

        Deliberately not a `device_class` check, which is what the switchboard
        sibling uses. Real price entities frequently carry no device_class at
        all -- Amber, LocalVolts and most tariff integrations publish a bare
        numeric sensor -- so requiring one would reject the very entities this
        is meant to find. A numeric state is the honest floor: it rules out the
        `unknown`/`unavailable`/text cases without pretending to a semantic
        check it cannot make. Safeguard 2 is what covers the rest, and this is
        exactly the split that docstring describes.
        """
        if not isinstance(entity_id, str) or not entity_id:
            return None
        state = hass.states.get(entity_id)
        if state is None:
            return None
        try:
            float(state.state)
        except (TypeError, ValueError):
            return None
        return entity_id

    for source in sources:
        if not isinstance(source, dict):
            continue
        kind = source.get("type")
        if kind == "battery":
            # `stat_soc` is the one Energy Dashboard field that is already the
            # exact quantity Nimbus wants, which is why #554's own sibling
            # helper could use it directly too.
            soc = source.get("stat_soc")
            if isinstance(soc, str) and soc:
                state = hass.states.get(soc)
                if (
                    state is not None
                    and state.attributes.get("device_class") == "battery"
                    and state.attributes.get("unit_of_measurement") == "%"
                ):
                    suggestions[CONF_SOLVER_BATTERY_SOC_SENSOR] = soc
        elif kind == "grid":
            # A grid source carries the household's own real tariff entities,
            # one per flow direction. `entity_energy_price` is the entity form;
            # `number_energy_price` is a fixed number and deliberately ignored,
            # since Nimbus wants a live sensor it can resample per period.
            for flow_key, conf_key in (
                ("flow_from", CONF_SOLVER_IMPORT_PRICE_SENSOR),
                ("flow_to", CONF_SOLVER_EXPORT_PRICE_SENSOR),
            ):
                for flow in source.get(flow_key) or []:
                    if not isinstance(flow, dict):
                        continue
                    price = _numeric_entity(flow.get("entity_energy_price"))
                    if price is not None:
                        suggestions.setdefault(conf_key, price)
                        break
    return suggestions


async def _energy_dashboard_switchboard_suggestions(hass: Any) -> dict[str, str]:
    """Real HA Energy Dashboard config (Settings -> Energy), read in-
    process, as a genuine starting-point SUGGESTION for 5 of the 6
    daily-kWh switchboard fields -- never silently trusted, never a
    `default=` (a locked-in value the household can't tell was auto-
    picked), always folded into `_switchboard_schema()`'s own
    `suggested_value` mechanism: visibly pre-filled, still fully
    editable, still needs an explicit form submit before it's ever
    saved -- the exact same mechanism every other field in this wizard
    already uses. 2026-08-23, direct request (Mark Purcell, relayed):
    "Grab the entities from energy dash to start population of
    wizard" -- and the direct household follow-up worth answering
    honestly, not glossing over: "how would we know its correctness?"
    We don't claim to -- see the two safeguards below.

    Safeguard 1 (type-safety, cheap and real): only ever suggests an
    entity whose device_class == "energy" and state_class in ("total",
    "total_increasing") -- catches "wrong KIND of sensor entirely"
    before it's ever proposed. This project has a real, documented
    precedent for exactly the failure this guards against
    (topology_map.yaml's own comment: sensor.grid_active_power LOOKS
    like the obvious grid sensor but is actually a HAEO plan/forecast
    sensor, not a real measurement).

    Safeguard 2 (never silent): the caller only uses a suggestion for a
    field that's genuinely unset in the household's already-saved
    options -- a real saved value always wins, a suggestion never
    overwrites it. And a suggestion is only ever a `suggested_value`,
    visibly sitting in the form for a human to look at and confirm (or
    fix) before it's ever submitted -- never applied without that.

    What safeguard 1 CANNOT catch (a semantic mismatch -- the right
    KIND of sensor, but genuinely the wrong one) is exactly what
    safeguard 2 is for: a human still has to look at it.

    Real, honest limitation: HA's Energy Dashboard's own configured
    source stat is typically a LIFETIME cumulative total (state_class
    total_increasing, never resets) -- not literally "today's kWh" the
    way e.g. sensor.inverter_import_energy_daily (a daily-resetting
    utility_meter) already is on this household's own real install.
    Suggesting it anyway is still worth it as a starting point -- it
    names the right underlying physical sensor, which is most of the
    real friction in filling this field out cold -- but the household
    may still need a separate daily-resetting utility_meter helper
    built FROM this suggestion (Settings -> Helpers -> Utility Meter),
    not this sensor plugged in directly. No auto-suggestion exists for
    house_load_energy_daily -- HA's Energy Dashboard has no single
    whole-house consumption stat (only per-device, via its own separate
    device_consumption list), inventing one here would be a guess, not
    a suggestion.

    Uses homeassistant.components.energy.data.async_get_manager() --
    genuinely internal HA core API, not a stable, documented public
    contract the way config_entries/entity_registry are (confirmed
    against this repo's own general HA-core familiarity, NOT verified
    against a live HA instance -- no live HA available in this dev
    environment). Wrapped in one broad except for exactly this reason:
    any failure (component not loaded, API shape changed since this was
    written, nothing configured at all) must degrade to "no
    suggestions" silently, the same graceful-degradation convention
    used everywhere else in this codebase -- never break the wizard.
    """
    suggestions: dict[str, str] = {}
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        sources = energy_sources(manager.data)  # nimbus #1589, see above

        def _ok(entity_id: str | None) -> str | None:
            if not entity_id:
                return None
            state = hass.states.get(entity_id)
            if state is None:
                return None
            attrs = state.attributes
            if attrs.get("device_class") != "energy":
                return None
            if attrs.get("state_class") not in ("total", "total_increasing"):
                return None
            return entity_id

        def _ok_price(entity_id: object) -> str | None:
            # nimbus issue #554: entity_energy_price (when the household
            # priced this flow via a live entity, not a fixed number --
            # HA's own schema allows either; a fixed number has nothing
            # to suggest here, silently skipped, same "no suggestion is
            # a safe default" posture as every other gap in this
            # function) is a STRING entity_id, not one of this file's
            # own already-registered CONF_* fields -- deliberately
            # separate from _ok() above (which enforces device_class==
            # "energy") since a price sensor's own real device_class
            # convention is "monetary", a completely different unit
            # family. Unlike _forecaster_settings_suggestions()'s own
            # deliberate exclusion of price sensors (no way to tell
            # import vs export from device_class alone among ALL
            # monetary sensors), THIS suggestion is safe for the same
            # reason the energy-sensor suggestions above already are:
            # the Energy Dashboard's own flow_from/flow_to structure is
            # what disambiguates import vs export, not a guess by
            # elimination. Accepts a missing/non-"monetary" device_class
            # rather than rejecting it outright -- several real
            # spot-price integrations (this project's own reference
            # household's Amber sensors included) don't reliably tag it,
            # and rejecting them here would silently suggest nothing on
            # exactly the installs this feature is for; still only ever
            # a suggested_value a human confirms before it's saved.
            if not isinstance(entity_id, str) or not entity_id:
                return None
            state = hass.states.get(entity_id)
            if state is None:
                return None
            device_class = state.attributes.get("device_class")
            if device_class is not None and device_class != "monetary":
                return None
            return entity_id

        for source in sources:
            source_type = source.get("type")
            if source_type == "grid":
                for flow in source.get("flow_from", []):
                    candidate = _ok(flow.get("stat_energy_from"))
                    if candidate:
                        suggestions.setdefault(
                            CONF_SWITCHBOARD_IMPORT_ENERGY_DAILY_SENSOR, candidate
                        )
                    price_candidate = _ok_price(flow.get("entity_energy_price"))
                    if price_candidate:
                        suggestions.setdefault(
                            CONF_SWITCHBOARD_IMPORT_PRICE_SENSOR, price_candidate
                        )
                for flow in source.get("flow_to", []):
                    candidate = _ok(flow.get("stat_energy_to"))
                    if candidate:
                        suggestions.setdefault(
                            CONF_SWITCHBOARD_EXPORT_ENERGY_DAILY_SENSOR, candidate
                        )
                    price_candidate = _ok_price(flow.get("entity_energy_price"))
                    if price_candidate:
                        suggestions.setdefault(
                            CONF_SWITCHBOARD_EXPORT_PRICE_SENSOR, price_candidate
                        )
            elif source_type == "solar":
                candidate = _ok(source.get("stat_energy_from"))
                if candidate:
                    suggestions.setdefault(
                        CONF_SWITCHBOARD_SOLAR_ENERGY_DAILY_SENSOR, candidate
                    )
            elif source_type == "battery":
                # from-battery == discharge, to-battery == charge (HA's
                # own Energy Dashboard convention, matches this file's
                # own real switchboard field names below).
                discharge_candidate = _ok(source.get("stat_energy_from"))
                if discharge_candidate:
                    suggestions.setdefault(
                        CONF_SWITCHBOARD_BATTERY_DISCHARGE_DAILY_SENSOR,
                        discharge_candidate,
                    )
                charge_candidate = _ok(source.get("stat_energy_to"))
                if charge_candidate:
                    suggestions.setdefault(
                        CONF_SWITCHBOARD_BATTERY_CHARGE_DAILY_SENSOR, charge_candidate
                    )
    except Exception:
        return {}
    return suggestions


# 2026-08-23, direct Mark Purcell critique of the original single
# 10-field form ("Complex too many entities... if it's optional don't
# show it") plus the household's own sharper follow-up ("nimbus
# entities should be auto detected by topo card and only the daily
# summaries should be a part of a wizard"): grid_meter and
# battery_power are GONE from this form entirely, not just moved to a
# later step -- nimbus-topology-card.js now auto-discovers both directly
# from whichever Power Signal subentry carries CONF_SIGNAL_ROLE
# "grid"/"battery" (see const.py's own comment on CONF_SIGNAL_ROLE for
# why role has to be explicit, not guessed from naming). What's left
# here is genuinely everything Nimbus has no equivalent for: prices,
# and the 6 daily-kWh accumulator totals -- a household that wants
# none of it can submit this form completely blank and the diagram
# still works off the auto-detected Grid/Battery/Loads alone.
_SWITCHBOARD_SCHEMA_KEYS = (
    CONF_SWITCHBOARD_IMPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_EXPORT_PRICE_SENSOR,
    CONF_SWITCHBOARD_IMPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_EXPORT_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_HOUSE_LOAD_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_SOLAR_ENERGY_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_CHARGE_DAILY_SENSOR,
    CONF_SWITCHBOARD_BATTERY_DISCHARGE_DAILY_SENSOR,
)


def _switchboard_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Everything the topology card can show beyond the auto-detected
    Grid/Battery/Loads: prices and the 6 daily-kWh headline stats.
    Every field genuinely optional -- submitting this form completely
    blank is a valid, working configuration."""
    schema_dict: dict[Any, Any] = {}
    for key in _SWITCHBOARD_SCHEMA_KEYS:
        schema_dict[
            vol.Optional(key, description={"suggested_value": defaults.get(key)})
        ] = _entity()
    return vol.Schema(schema_dict)


# Explicit key lists for the "always take from this submission, never
# silently fall back to whatever's already stored" merge fix (2026-08-22
# -- see async_step_forecaster's own comment for the full story). Kept
# as plain constants, one per schema, so they can't silently drift out
# of sync with whichever fields each schema function actually defines --
# any future field added to a schema needs adding here too, deliberately
# (a missed key here just means that ONE new field keeps the old,
# safer "never touched by this form" merge behaviour, not a crash).
_FORECASTER_SCHEMA_KEYS = (
    CONF_TEMPERATURE_SENSOR,
    CONF_TEMPERATURE_FORECAST_SENSOR,
    CONF_HUMIDITY_SENSOR,
    # nimbus #1847 (TD944, 29 Oct 2026): shown on the step since 0.94.493 but
    # missing here, so the final merge dropped them -- "they don't stick".
    CONF_OCCUPANCY_ENTITY,
    CONF_OCCUPANCY_DEPARTURE,
    CONF_OCCUPANCY_RETURN,
    CONF_OCCUPANCY_ON_MEANS_AWAY,
    CONF_CURTAILMENT_SENSOR,
    CONF_BATTERY_SENSOR,
    CONF_GRID_SENSOR,
    CONF_SOLAR_SENSOR,
    CONF_FORECAST_HORIZON_HOURS,
    CONF_RETRAIN_HOUR_LOCAL,
    CONF_TRAIN_DAYS,
    CONF_TRAINING_SOURCE,
    CONF_HYBRID_RECENT_DAYS,
)
_SOLVER_WIZARD_SCHEMA_KEYS = (
    CONF_SOLVER_BATTERY_SOC_SENSOR,
    CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY,
    CONF_SOLVER_DISPATCH_ARM_SWITCH,
    CONF_SOLVER_DISPATCH_MODE_SELECT,
    CONF_SOLVER_IMPORT_PRICE_SENSOR,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_2,
    CONF_SOLVER_IMPORT_PRICE_SENSOR_3,
    CONF_SOLVER_EXPORT_PRICE_SENSOR,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_2,
    CONF_SOLVER_EXPORT_PRICE_SENSOR_3,
    CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY,
    CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_2,
    CONF_SOLVER_SOLAR_FORECAST_SENSOR_3,
    CONF_SOLVER_LOAD_FORECAST_SENSOR,
    CONF_SOLVER_LOAD_FORECAST_ENTITIES,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_SOLVER_SOLAR_POWER_SENSOR,
    CONF_SOLVER_BATTERY_POWER_SENSOR,
    CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
    CONF_SOLVER_CURTAILMENT_CONTROL_ENTITY,
    CONF_SOLVER_CURTAILMENT_ENABLE_ENTITY,
    CONF_SOLVER_CURTAILMENT_RATED_KW,
    CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
    CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR,
    CONF_SOLVER_AEMO_FORECAST_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
    CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
    CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
    CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
    CONF_SOLVER_PRICE_COMPARISON_SENSORS,
    CONF_SOLVER_WEATHER_FORECAST_SENSOR,
    CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY,
    # nimbus issue #1213: carried through the wizard's own merge like
    # every other optional source, so configuring it in one step is not
    # undone by a later step's save.
    CONF_SOLVER_PRICE_EVENT_SENSOR,
    # nimbus #2136: the site postcode (#2133). Shown on Grid Prices but left
    # out of this list, so the final merge dropped it and it was never saved.
    CONF_SITE_POSTCODE,
)


# nimbus issue #1067 / #448: the key the collapsed group is submitted
# under. Deliberately a single shared constant -- every step that
# collapses uses the same name, so the flattening never has to know which
# step it is unwrapping.
_ADVANCED_SECTION = "advanced"


# nimbus issue #1067 / #448. A collapsed `section` groups the optional fields
# so the handful of real decisions are what a household sees first. HA has had
# config-flow sections since 2024.6, and no flow in this repo used one before
# this -- so these two helpers are the whole mechanism, and they exist because
# a section changes the SHAPE of what comes back.
#
# THE HAZARD, stated plainly because it is the wizard-wipe class this repo has
# already had three of: a section nests its fields one level deep in
# `user_input`. `_absorb_step()` does a flat `.update(user_input)` and then
# NULLS every key of its own schema that is absent from it. Without flattening,
# every field inside the section is absent from the top level, so a single
# submit would null all of them -- silently wiping real configuration. Both
# helpers below exist to make that impossible, and both are tested against that
# exact scenario rather than against their own happy path.


def _collapse_optionals_into_advanced(
    schema: vol.Schema, *, keep_visible: tuple[str, ...] = ()
) -> vol.Schema:
    """Move every `vol.Optional` field into a collapsed "Advanced" section
    (nimbus issues #1067 / #448).

    Applied to an ALREADY-BUILT schema rather than by restructuring the
    declarative literal, deliberately: those literals carry a lot of
    hard-won per-field commentary and `suggested_value` handling, and
    rewriting them by hand to nest fourteen entries is exactly the kind of
    edit that drops one silently. This reads the schema the existing code
    already produced and regroups it, so a field cannot be lost, renamed or
    have its validator changed on the way.

    **Nothing is removed and nothing is renamed.** Every field keeps its key,
    its marker class, its default/suggested_value and its validator; it just
    renders inside a collapsed group. The wizard's own field count is
    unchanged, which is why `test_gates_source_and_docs` still passes at 47 --
    this is about what a new installer must READ before submitting, not about
    taking capability away from an existing one.

    `keep_visible` promotes specific optional keys back to the top level, for
    the case where a field is technically optional but is one of the real
    decisions a household makes.

    Returns the schema UNCHANGED when there is nothing to collapse, so a step
    with no optional fields does not grow an empty section.
    """
    required: dict[Any, Any] = {}
    optional: dict[Any, Any] = {}
    for marker in schema.schema:
        validator = schema.schema[marker]
        key = str(getattr(marker, "schema", marker))
        if isinstance(marker, vol.Optional) and key not in keep_visible:
            optional[marker] = validator
        else:
            required[marker] = validator
    if not optional:
        return schema
    required[vol.Optional(_ADVANCED_SECTION)] = section(
        vol.Schema(optional), {"collapsed": True}
    )
    return vol.Schema(required)


def _flatten_section_input(
    schema: vol.Schema, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Lift a section's nested fields back to the top level.

    HA submits `{"advanced": {"a": 1}, "b": 2}` for a schema whose "advanced"
    key is a `section`. Every consumer downstream -- the merge, the null
    sweep, `config_entry.options` itself -- is flat and predates sections, so
    the nesting is undone here rather than taught to each of them.
    """
    flat = dict(user_input)
    for marker in schema.schema:
        validator = schema.schema[marker]
        if not isinstance(validator, section):
            continue
        nested = flat.pop(str(marker), None)
        if isinstance(nested, dict):
            flat.update(nested)
    return flat


def _effective_schema_keys(schema: vol.Schema) -> list[str]:
    """Every field key a step can submit, sections expanded.

    `_absorb_step()` nulls "keys of this schema not present in the
    submission", which is how a genuinely-cleared optional field stays
    cleared (#341). Iterating `schema.schema` directly would yield the
    SECTION's own key rather than the fields inside it -- so the real fields
    would never be nulled (a clear would not stick) and the section key itself
    would be written into options as a stray None.
    """
    keys: list[str] = []
    for marker in schema.schema:
        validator = schema.schema[marker]
        if isinstance(validator, section):
            keys.extend(str(m) for m in validator.schema.schema)
        else:
            keys.append(str(marker))
    return keys


class NimbusHubOptionsFlow(
    DeviceSetupSteps, SolarForecasterSteps, OptionsFlowWithConfigEntry
):
    """Edit the settings shared by every load, reached via the hub's own
    "Configure" button (not the per-load "+ Add"/edit).

    2026-08-20: now a menu -- Forecaster settings (the original single
    form, unchanged) vs Solver settings (a 3-step wizard: Battery -> Grid
    -> Sources -- SoC/price/forecast entity pointers only, see this
    module's own top-of-file docstring for why the 14 plain-numeric
    fields that used to live here moved to number.py instead). Each
    Solver step accumulates into self._solver_data and chains to the
    next; only the final step actually saves, same MERGE-not-replace
    discipline as the original Forecaster form (see the comment on
    async_step_forecaster below for why that matters).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # nimbus issue #341 (Mark Purcell): this used to start EMPTY,
        # accumulating only keys genuinely submitted to solver_battery/
        # solver_grid/solver_sources this run. async_step_solver_sources'
        # own final merge (below) takes every _SOLVER_WIZARD_SCHEMA_KEYS
        # key from self._solver_data -- so a step the caller/user never
        # reached this run (e.g. programmatically driving only
        # solver_battery, or a UI session that errors out before step 3)
        # resolved every one of that step's fields to None, wiping battery
        # SoC sensor, both price sensors, solar/load forecast entities,
        # and every other Solver Sources field -- including 5 vol.Required
        # ones. Seeding from the entry's own already-stored options here
        # means a step never reached this run keeps its real stored
        # value; a step the caller DID submit this run still overwrites
        # (via .update() in that step's own handler) exactly as before,
        # including genuinely clearing an Optional field within a step
        # that was actually shown. Filtered to this wizard's own keys
        # only -- Forecaster/Switchboard/dashboard number.nimbus_solver_*
        # values are a completely separate concern, untouched by this.
        #
        # Seeding deferred out of __init__ (2026-09-04, live production
        # crash on NUC1 immediately after upgrading to HA core 2026.9.0):
        # `self.config_entry` is a property that HA core's own OptionsFlow
        # deliberately raises ValueError("The config entry is not
        # available during initialisation") on until the flow manager
        # finishes attaching the entry, which only happens AFTER __init__
        # returns. Reading it here made opening this options flow at all
        # a hard 500, every time, confirmed live via the real traceback.
        # `None` here is a genuine "not yet seeded" sentinel, not an
        # empty dict -- see _ensure_solver_data_seeded() below.
        self._solver_data: dict[str, Any] | None = None
        # nimbus #1800: battery/grid numbers answered in this wizard run,
        # written to their live number entities when it finishes.
        self._live_numbers: dict[str, float] = {}

    def _ensure_solver_data_seeded(self) -> None:
        """Seed self._solver_data from self.config_entry.options on first
        real use -- safe here (unlike __init__) because every caller is an
        async_step_* handler, invoked well after the flow manager has
        attached the entry. A no-op once already seeded, so a later step
        in the same wizard run never clobbers what an earlier step's
        _absorb_step() already accumulated."""
        if self._solver_data is not None:
            return
        self._solver_data = {
            k: v
            for k, v in self.config_entry.options.items()
            if k in _SOLVER_WIZARD_SCHEMA_KEYS
        }

    async def _pricing_suggestions(self) -> list[dict[str, Any]]:
        """nimbus #1686: what "Review pricing suggestions" would change.
        Computed fresh each time; never applied without confirmation."""
        energy_dashboard = await _energy_dashboard_solver_source_suggestions(self.hass)
        return pricing_suggestions(
            self.hass,
            dict(self.config_entry.options),
            {
                k: v
                for k, v in energy_dashboard.items()
                if k
                in (CONF_SOLVER_IMPORT_PRICE_SENSOR, CONF_SOLVER_EXPORT_PRICE_SENSOR)
            },
        )

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        # 29 Oct 2026: opened in the minute after a start or reload, the
        # wizard showed blank battery numbers (still being restored), which
        # read as lost settings. Say so instead.
        if live_numbers.restoring(self.hass, self.config_entry.entry_id):
            return self.async_abort(reason="still_starting")
        # nimbus #1686: the review step is offered only when it has something
        # to show, so the menu never leads to an empty page.
        if await self._pricing_suggestions():
            return self.async_show_menu(
                step_id="init",
                menu_options=[
                    "forecaster",
                    "solver_battery",
                    "solar_forecaster",
                    "switchboard",
                    "pricing_suggestions",
                    "device_setup",
                ],
            )
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "forecaster",
                "solver_battery",
                "solar_forecaster",
                "switchboard",
                "device_setup",
            ],
        )

    async def async_step_pricing_suggestions(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """nimbus #1686 (Mark Purcell): the only place a detected price source
        is ever written. Lists each change as field: current -> proposed, with
        its source; Submit applies exactly those, to fields still empty at
        that moment; closing the dialog changes nothing. Every applied change
        is logged and summarised in a notification, so an unintended one can
        be found and reversed."""
        suggestions = await self._pricing_suggestions()
        if not suggestions:
            return self.async_abort(reason="no_pricing_suggestions")
        if user_input is not None:
            merged, applied = apply_pricing_suggestions(
                dict(self.config_entry.options), suggestions
            )
            for item in applied:
                _LOGGER.warning(
                    "Nimbus pricing: %s (%s) set to %s from %s, confirmed in "
                    "Review pricing suggestions (was empty)",
                    item["label"],
                    item["field"],
                    item["proposed"],
                    item["source"],
                )
            if applied:
                try:
                    await self.hass.services.async_call(
                        "persistent_notification",
                        "create",
                        {
                            "notification_id": "nimbus_pricing_suggestions_applied",
                            "title": "Nimbus pricing updated",
                            "message": "You confirmed these changes in Review "
                            "pricing suggestions:\n"
                            + "\n".join(
                                f"- {i['label']}: (empty) -> `{i['proposed']}` "
                                f"(from {i['source']})"
                                for i in applied
                            )
                            + "\n\nTo undo one, clear it in Solver settings.",
                        },
                    )
                except Exception:
                    pass
            return self.async_create_entry(title="", data=merged)
        listed = "\n".join(
            f"- **{i['label']}**: (empty) -> `{i['proposed']}` (from {i['source']})"
            for i in suggestions
        )
        return self.async_show_form(
            step_id="pricing_suggestions",
            data_schema=vol.Schema({}),
            description_placeholders={"suggestions": listed},
        )

    async def async_step_forecaster(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        if user_input is not None:
            # MERGE onto the existing options (2026-08-17, real, flagged
            # risk: "the Nimbus hub's shared Battery/Solar/Grid sensor
            # config can be silently cleared by a stale options-form
            # resubmission") -- but a plain `{**old, **user_input}` spread
            # has its OWN real bug (2026-08-22, direct household report:
            # "its not letting me delete anything... i have found open
            # meteo came back... why?"): when an Optional field is
            # genuinely cleared in the UI, voluptuous can validate that
            # as the key being ABSENT from user_input entirely (not
            # present-with-value-None) -- and a plain spread treats
            # "absent" as "untouched", so the OLD value silently survives
            # forever, and the very next time this form opens, its own
            # `description={"suggested_value": ...}` hint reads that same
            # never-actually-cleared old value straight back out of
            # config_entry.options, making a cleared field visually
            # "come back". Fix: for every key THIS schema actually
            # defines, always take `user_input.get(key)` explicitly
            # (correctly resolves to None whether the key was submitted
            # as None or omitted entirely) -- submitting this form means
            # every field it displays becomes exactly what's shown,
            # including genuinely blank. Only keys OUTSIDE this schema
            # (dashboard number.nimbus_solver_* values, the Solver
            # wizard's own separate fields) are preserved untouched from
            # the existing options -- the real risk the original 2026-08-
            # 17 fix was protecting against, still fully intact.
            #
            # 2026-08-24 (nimbus #121, Mark Purcell's own independent
            # install, real repro): a PARTIAL programmatic update -- an
            # MCP tool calling this options-flow step directly with only
            # 2 of the 6 real keys in user_input, intending to touch just
            # those 2 -- got the other 4 silently wiped to None by this
            # exact loop, since `user_input.get(key)` resolves to None
            # for a key that's genuinely absent for an entirely different
            # reason (the caller never meant to touch it) than the one
            # this loop was built to handle (the real UI submitted the
            # full form and the user genuinely cleared that field).
            #
            # This is a REAL, structural ambiguity, not something a
            # smarter merge can quietly resolve -- confirmed directly
            # (voluptuous test, 2026-08-24): for this file's own
            # `vol.Optional(key, description={"suggested_value": ...})`
            # pattern with NO default=, a key that's truly absent from
            # user_input is ALSO absent from voluptuous's own validated
            # result. Given the already-established, directly-verified
            # 2026-08-22 finding above (a real EntitySelector field,
            # cleared via the actual HA frontend, submits with its key
            # OMITTED, not present-as-None or present-as-""), "key
            # absent" on THIS form is the one and only signal a real UI
            # submission has for "the user cleared this field" -- and a
            # genuine partial patch has no other signal for "leave this
            # one alone" either. Both real, legitimate callers rely on
            # the identical absent-key signal to mean the OPPOSITE thing,
            # and this step function has no way to see caller intent,
            # only the raw dict -- so switching this loop to `if key in
            # user_input: merged[key] = user_input[key]` (the fix that
            # looks obviously correct for the partial-update case) would
            # silently bring the *original* 2026-08-22 bug straight back
            # for every real UI user who clears a field.
            #
            # The correct fix is NOT here -- it's in what the CALLER uses
            # for a genuine partial patch. Home Assistant's own
            # `hass.config_entries.async_update_entry(entry, options=
            # {...})` REPLACES options with exactly the dict given (HA
            # itself does zero merging -- confirmed via
            # `inspect.signature`), so a real partial-patch caller should
            # compute `{**entry.options, **your_partial_dict}` itself and
            # pass that directly to `async_update_entry`, bypassing this
            # options-flow step (and its inherent, load-bearing
            # full-form-submission semantics) entirely. That path can
            # never conflict with a real UI submission, since it's a
            # completely separate code path with its own, unambiguous
            # merge contract. Do NOT "fix" this loop by switching to `if
            # key in user_input` -- it would trade one real, reported bug
            # for a worse, silent regression of an already-shipped one.
            # nimbus issue #1562: refuse an energy counter (Wh/kWh) in a
            # power field -- it cannot be read as kW, and before this it
            # was, silently. Shown back with what was entered.
            errors = {
                **energy_unit_field_errors(
                    self.hass,
                    user_input,
                    [CONF_BATTERY_SENSOR, CONF_GRID_SENSOR, CONF_SOLAR_SENSOR],
                ),
                **missing_entity_errors(self.hass, _forecaster_schema({}), user_input),
            }
            if errors:
                return self.async_show_form(
                    step_id="forecaster",
                    data_schema=_forecaster_schema(
                        {**self.config_entry.options, **user_input}
                    ),
                    errors=errors,
                )
            merged = dict(self.config_entry.options)
            for key in _FORECASTER_SCHEMA_KEYS:
                merged[key] = user_input.get(key)
            return self.async_create_entry(title="", data=merged)

        # Type-safe suggestions (2026-08-24, "Group B") fill in ONLY the
        # gaps -- an already-saved real value always wins, a fresh
        # suggestion never overwrites it. Same {**suggestions, **saved}
        # precedence as async_step_switchboard below.
        existing = dict(self.config_entry.options)
        suggestions = _type_safe_entity_suggestions(self.hass)
        form_defaults = {**suggestions, **existing}
        return self.async_show_form(
            step_id="forecaster",
            data_schema=_forecaster_schema(form_defaults),
        )

    async def async_step_switchboard(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Everything the topology card can show beyond what's now
        auto-detected (Grid/Battery power via Power Signal role, every
        Load) -- prices and the 6 daily-kWh headline stats, the only
        things left with no Nimbus equivalent. Every field genuinely
        optional; submitting this blank is a completely valid
        configuration (the diagram still works off auto-detection
        alone). Same explicit-key merge discipline as every other
        options-flow save in this file -- see async_step_forecaster's
        own comment for why that matters."""
        if user_input is not None:
            missing = missing_entity_errors(
                self.hass, _switchboard_schema({}), user_input
            )
            if missing:
                return self.async_show_form(
                    step_id="switchboard",
                    errors=missing,
                    data_schema=_switchboard_schema(
                        {**self.config_entry.options, **user_input}
                    ),
                )
            merged = dict(self.config_entry.options)
            for key in _SWITCHBOARD_SCHEMA_KEYS:
                merged[key] = user_input.get(key)
            return self.async_create_entry(title="", data=merged)

        # Energy Dashboard suggestions (2026-08-23) fill in ONLY the
        # gaps -- an already-saved real value always wins, a fresh
        # suggestion never overwrites it. {**suggestions, **saved} is
        # deliberate: saved keys on the right win the dict-merge.
        existing = dict(self.config_entry.options)
        suggestions = await _energy_dashboard_switchboard_suggestions(self.hass)
        form_defaults = {**suggestions, **existing}
        return self.async_show_form(
            step_id="switchboard", data_schema=_switchboard_schema(form_defaults)
        )

    def _pending_live_numbers(self) -> dict[str, float]:
        """nimbus #1800: the battery/grid numbers answered this wizard run.
        Created on first use, so a flow built without __init__ (tests) works."""
        if not hasattr(self, "_live_numbers"):
            self._live_numbers = {}
        return self._live_numbers

    def _absorb_step(self, schema: vol.Schema, user_input: dict[str, Any]) -> None:
        """Merge one Solver-wizard step's submission into self._solver_data,
        distinguishing "this step's own key was genuinely cleared" from "a
        different step's key hasn't been reached this run" (nimbus issue
        #341 follow-up, Mark Purcell: seeding self._solver_data from stored
        options in __init__ -- so a step never reached this run keeps its
        real value -- meant a plain `.update(user_input)` could no longer
        tell "cleared on a step actually submitted" apart from "untouched
        because its own step wasn't reached", since both now look identical
        (key simply absent from user_input) once the dict starts pre-
        seeded. Reproduced directly: clearing an Optional field on a step
        that WAS submitted silently kept its old stored value forever).
        Every key belonging to THIS step's own schema that's absent from
        user_input is explicitly nulled -- a genuine clear on a step
        actually shown. Every other key in self._solver_data (seeded from
        stored options for a step not yet reached this run) is untouched.
        """
        self._ensure_solver_data_seeded()
        assert self._solver_data is not None
        # nimbus #1067: flatten FIRST. A section nests its fields, and both
        # the merge below and the null sweep after it are flat. Skipping this
        # would write a dict under the section's own key and then null every
        # real field inside it -- a silent wipe of configuration on submit.
        flat_input = _flatten_section_input(schema, user_input)
        self._solver_data.update(flat_input)
        # nimbus #2289 item 1 (Mark Purcell): a section absent from the
        # submission as a whole keeps its stored fields. The UI always sends
        # every section, so a clear made there still clears; a caller that
        # leaves a section out (an API save) no longer wipes it.
        untouched = {
            str(m)
            for marker in schema.schema
            if isinstance(schema.schema[marker], section)
            and str(marker) not in user_input
            for m in schema.schema[marker].schema.schema
        }
        for key in _effective_schema_keys(schema):
            if key not in flat_input and key not in untouched:
                self._solver_data[key] = None

    async def async_step_solver_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        self._ensure_solver_data_seeded()
        if user_input is not None:
            # nimbus #1800: the battery numbers go to their live entities at
            # the end of the wizard, never into options.
            missing = missing_entity_errors(
                self.hass, _solver_battery_schema({}), user_input
            )
            if missing:
                return self.async_show_form(
                    step_id="solver_battery",
                    errors=missing,
                    data_schema=_solver_battery_schema(
                        {**self.config_entry.options, **user_input}
                    ).extend(
                        live_numbers.schema_fields(
                            self.hass,
                            getattr(self.config_entry, "entry_id", None),
                            "solver_battery",
                        )
                    ),
                )
            self._pending_live_numbers().update(live_numbers.pop_values(user_input))
            self._absorb_step(_solver_battery_schema({}), user_input)
            return await self.async_step_solver_grid()
        # Same Group B suggestion mechanism as async_step_forecaster above
        # -- fills the SoC field ONLY when unambiguous, never overwrites
        # an already-saved real value.
        existing = dict(self.config_entry.options)
        # Two independent suggestion sources, deliberately layered (nimbus
        # #1067). `_type_safe_entity_suggestions` scans for a device_class
        # match; the Energy Dashboard names the entity the household has
        # already told HA is its battery SoC, which is the stronger evidence
        # of the two, so it wins over the scan. A real SAVED value still wins
        # over both -- `existing` is last, and that ordering is what stops a
        # suggestion overwriting real configuration on every wizard open.
        energy_dashboard = await _energy_dashboard_solver_source_suggestions(self.hass)
        suggestions = _type_safe_entity_suggestions(self.hass)
        form_defaults = {**suggestions, **energy_dashboard, **existing}
        return self.async_show_form(
            step_id="solver_battery",
            data_schema=_solver_battery_schema(form_defaults).extend(
                live_numbers.schema_fields(
                    self.hass,
                    getattr(self.config_entry, "entry_id", None),
                    "solver_battery",
                )
            ),
        )

    async def async_step_solver_grid(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        if user_input is not None:
            self._pending_live_numbers().update(live_numbers.pop_values(user_input))
            # nimbus #1067: the SAME wrapping as the form below. A
            # mismatch here means the null sweep walks a different shape
            # than the submission, which is how a silent wipe happens.
            self._absorb_step(
                _collapse_optionals_into_advanced(
                    _solver_grid_schema({}),
                    keep_visible=tuple(sorted(_GRID_VISIBLE_PRICE_FIELDS)),
                ),
                user_input,
            )
            assert self._solver_data is not None  # seeded by _absorb_step
            # nimbus #1661: a price that is frozen at forecast build (LocalVolts
            # Rate All Var) would hide a spike from the plan. Refused here; an
            # existing install is told by a Repair (setup_health).
            errors = frozen_price_field_errors(
                self.hass,
                self._solver_data,
                [key for key, _label in PRICE_FIELDS],
            )
            # nimbus #2191: a combination no single field's own value can be
            # wrong about -- a half-set loss-factor pair, or the same entity
            # doing double duty as a source's buy AND sell price.
            errors.update(price_combination_errors(self._solver_data))
            errors.update(
                missing_entity_errors(
                    self.hass,
                    _collapse_optionals_into_advanced(
                        _solver_grid_schema({}),
                        keep_visible=tuple(sorted(_GRID_VISIBLE_PRICE_FIELDS)),
                    ),
                    user_input,
                )
            )
            # A field inside the collapsed "Advanced" section has nowhere to
            # show a per-field error.
            errors = {
                (k if k in _GRID_VISIBLE_PRICE_FIELDS else "base"): v
                for k, v in errors.items()
            }
            # nimbus #2133: a postcode is four digits, or blank.
            postcode = str(self._solver_data.get(CONF_SITE_POSTCODE) or "").strip()
            if postcode and not re.fullmatch(r"\d{4}", postcode):
                errors["base"] = "site_postcode_invalid"
            if not errors:
                return await self.async_step_solver_sources()
        else:
            errors = {}
        return self.async_show_form(
            step_id="solver_grid",
            errors=errors,
            # nimbus #1067/#448: the price sources stay visible (household,
            # 20 Oct 2026: sources 1-4); the event-test and envelope fields
            # collapse. Nothing removed.
            data_schema=_collapse_optionals_into_advanced(
                _solver_grid_schema(
                    # nimbus #1686 (Mark Purcell): saved values only. This
                    # step used to pre-fill empty price fields from the Energy
                    # Dashboard (#1067) and detected integrations (#1550), so
                    # submitting the wizard for ANY reason saved them. They are
                    # now listed under Configure -> Review pricing suggestions
                    # and applied only when confirmed there.
                    {
                        **dict(self.config_entry.options),
                        # A refused submission keeps what was entered.
                        **((self._solver_data or {}) if errors else {}),
                    }
                ).extend(
                    live_numbers.schema_fields(
                        self.hass,
                        getattr(self.config_entry, "entry_id", None),
                        "solver_grid",
                    )
                ),
                keep_visible=(
                    live_numbers.GRID_IMPORT_FIELD,
                    *sorted(_GRID_VISIBLE_PRICE_FIELDS),
                ),
            ),
        )

    async def async_step_solver_sources(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = missing_entity_errors(
                self.hass,
                _collapse_optionals_into_advanced(
                    _solver_sources_schema({}), keep_visible=_SOURCES_VISIBLE_FIELDS
                ),
                user_input,
            )
        if user_input is not None and not errors:
            # nimbus #1067: the SAME wrapping as the form above -- the null
            # sweep walks this schema, so handing it the unwrapped version
            # would make it iterate top-level keys that are now nested and
            # clear nothing.
            self._absorb_step(
                _collapse_optionals_into_advanced(
                    _solver_sources_schema({}), keep_visible=_SOURCES_VISIBLE_FIELDS
                ),
                user_input,
            )
            assert self._solver_data is not None  # seeded by _absorb_step
            # Same explicit-key-list fix as async_step_forecaster (see its
            # own comment for the full story) -- self._solver_data now
            # holds whatever was actually submitted across all 3 Solver
            # wizard steps; every key the wizard's own 3 schemas define
            # gets taken explicitly from it (None if genuinely cleared or
            # never touched this run), so a cleared optional source
            # actually stays cleared. Everything else in config_entry.
            # options (Forecaster settings, every number.nimbus_solver_*
            # dashboard value) is preserved untouched -- the real risk the
            # original merge-not-replace fix was protecting against.
            merged = dict(self.config_entry.options)
            for key in _SOLVER_WIZARD_SCHEMA_KEYS:
                merged[key] = self._solver_data.get(key)
            # Dismiss config_flow.py's first-run "not configured yet" nudge,
            # if it's still showing -- this is the step that actually seeds
            # number.py's placeholder entities with real values (via the
            # hub reload this options-flow completion triggers), so it's
            # the right moment to clear it. Wrapped for the same reason as
            # its creation -- never let this block a real save.
            try:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": "nimbus_setup_incomplete"},
                )
            except Exception:
                pass
            if self._pending_live_numbers():
                await live_numbers.async_apply(
                    self.hass, self.config_entry.entry_id, self._pending_live_numbers()
                )
            return self.async_create_entry(title="", data=merged)
        single_candidates, summable_candidates = (
            _discover_nimbus_load_forecast_candidates(self.hass)
        )
        # nimbus #1067: the Energy-Dashboard suggestions do NOT belong here,
        # and wiring them here in #1267 made that feature completely inert.
        # The helper returns battery SoC + import/export price; this schema
        # contains none of those three (measured: sources 16 fields, zero
        # targets present). A suggested_value for a key the schema does not
        # contain is silently dropped. They are now called from
        # async_step_solver_battery and async_step_solver_grid below, which
        # are the steps that actually own those fields.
        return self.async_show_form(
            step_id="solver_sources",
            errors=errors,
            # nimbus #1067/#448: 2 required sources stay visible, the 14
            # optional ones collapse behind "Advanced". #1067 names this step
            # as the one with the most fields and "the highest chance of being
            # pointed somewhere wrong"; a new installer now reads two entries
            # instead of sixteen to get a working Solver. Nothing is removed.
            data_schema=_collapse_optionals_into_advanced(
                _solver_sources_schema(
                    # nimbus #1686: saved values only. Detected pricing
                    # (#1550's price forecast array, P2P matched rate and
                    # settlement history; #1578's regional forecast) is
                    # proposed under Review pricing suggestions instead.
                    dict(self.config_entry.options),
                    single_candidates,
                    summable_candidates,
                ),
                keep_visible=_SOURCES_VISIBLE_FIELDS,
            ),
            description_placeholders={
                "curtailment_controls": await _curtailment_suggestions(self.hass)
            },
        )
