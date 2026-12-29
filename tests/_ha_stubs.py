"""Minimal homeassistant.* stub modules -- just enough surface area for
custom_components/nimbus_load/{__init__,coordinator,sensor}.py to import
successfully, so their real, non-HA-dependent logic can be exercised
against real-shaped mock objects rather than reimplemented for a test.

The real `homeassistant` package is not installed in this project's local
dev environment (a full HA install is a heavy dependency this repo has
deliberately never needed before -- every existing test under tests/
covers solver/, which has zero HA imports at all). Call install_ha_stubs()
once, before importing anything under custom_components.nimbus_load, to
register these stand-ins in sys.modules. Idempotent -- safe to call from
more than one test module without double-registering anything odd.
"""

from __future__ import annotations

import datetime
import sys
import types
from enum import StrEnum
from typing import ClassVar
from unittest.mock import MagicMock


async def _noop_async_added_to_hass(self) -> None:
    pass


async def _noop_async_will_remove_from_hass(self) -> None:
    """Symmetric partner to _noop_async_added_to_hass above -- a real
    entity's own async_will_remove_from_hass() override calling
    `await super().async_will_remove_from_hass()` (e.g. nimbus issue #343's
    fix in sensor.py's _NimbusSolverPushSensor) needs SOMETHING at that
    point in the MRO to resolve to, same reasoning as the added-to-hass
    side."""


def _stub_callback(func):
    """Real HA's homeassistant.core.callback -- setattr(func,
    "_hass_callback", True), verified against HA core's own current
    source (2026-08-23, chasing issue #82). See install_ha_stubs()'s own
    comment on why an identity-only stand-in was a real, proven-wrong
    gap, not a harmless simplification."""
    func._hass_callback = True
    return func


def _stub_async_on_remove(self, func) -> None:
    """Real Entity.async_on_remove(func) contract: store func, call it
    (in reverse-registration order, in the real base class) when the
    entity is removed. Test code that needs to VERIFY cancellation just
    reads self._on_remove_callbacks directly and invokes whichever entry
    it wants -- no stub-level auto-invocation is provided, since no
    current test needs the stub to simulate a real removal lifecycle,
    only to observe that a real entity correctly registered its own
    cleanup. Added 2026-08-23 alongside _NimbusSolverPushSensor's own
    self-driven periodic re-check timer (Silver entity-unavailable) --
    the first real code in this tree to call async_on_remove at all."""
    if not hasattr(self, "_on_remove_callbacks"):
        self._on_remove_callbacks = []
    self._on_remove_callbacks.append(func)


class _StubSelectorConfig(dict):
    """Real HA *SelectorConfig classes are typed dataclasses that also
    serialize like a dict -- a plain dict subclass captures everything a
    schema-building test needs to inspect (which domain/min/max/mode got
    attached) without replicating the exact dataclass machinery."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)


class _StubSelectorBase:
    """Real HA selectors are themselves voluptuous-schema-compatible
    CALLABLES (used directly as the value-validator in
    vol.Schema({key: selector_instance})) -- this stores its own config
    for inspection and passes any value through unchanged when called,
    which is all a schema-building/merge-logic test needs. This
    integration's own tested logic never depends on real selector-side
    UI validation/coercion, only on which selector type + config ended
    up attached to which field.
    """

    def __init__(self, config: dict | None = None) -> None:
        self.config = config

    def __call__(self, value):
        return value


class _StubEntitySelector(_StubSelectorBase):
    pass


class _StubNumberSelector(_StubSelectorBase):
    pass


class _StubTextSelector(_StubSelectorBase):
    pass


class _StubSelectSelector(_StubSelectorBase):
    pass


class _StubFlowBase:
    """Bare stand-in for HA's real ConfigSubentryFlow / OptionsFlowWith-
    ConfigEntry. Real flow-control methods (async_create_entry /
    async_update_and_abort / async_show_form / async_show_menu) return a
    plain, inspectable dict describing what was decided, instead of
    running HA's own real flow-manager machinery (multi-step state
    tracking, translation lookup) underneath -- a test only needs to see
    WHAT a flow step decided (create vs. update vs. show a form for step
    X with schema Y), not HA's own already-proven plumbing for actually
    presenting it.

    __init__ is deliberately NOT overridden here -- real tests construct
    instances via ClassName.__new__(ClassName) (same bypass-heavy-
    __init__ technique already used for NimbusCoordinator) and set only
    the specific attributes (self.hass, self.source, self.config_entry,
    self._solver_data, ...) each test's own method under test actually
    reads.
    """

    def __class_getitem__(cls, item):
        return cls

    def __init__(self, config_entry=None) -> None:
        # Matches real HA's OptionsFlowWithConfigEntry.__init__(self,
        # config_entry) signature/behavior closely enough for
        # NimbusHubOptionsFlow's own __init__ (which calls
        # super().__init__(*args, **kwargs) before setting its own
        # self._solver_data) to actually work when constructed the real
        # way (NimbusHubOptionsFlow(config_entry)), not just via the
        # __new__()-bypass technique used elsewhere in these tests.
        self.config_entry = config_entry

    def async_create_entry(self, *, title: str, data: dict):
        return {"type": "create_entry", "title": title, "data": data}

    def async_update_and_abort(self, entry, subentry, *, title: str, data: dict):
        return {"type": "update_and_abort", "title": title, "data": data}

    def async_abort(self, *, reason: str, description_placeholders=None):
        return {"type": "abort", "reason": reason}

    def async_show_form(
        self,
        *,
        step_id: str,
        data_schema,
        errors: dict | None = None,
        description_placeholders: dict | None = None,
    ):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors,
            "description_placeholders": description_placeholders,
        }

    def async_show_menu(
        self,
        *,
        step_id: str,
        menu_options: list,
        description_placeholders: dict | None = None,
    ):
        return {
            "type": "menu",
            "step_id": step_id,
            "menu_options": menu_options,
            "description_placeholders": description_placeholders,
        }


class _StubConfigFlow(_StubFlowBase):
    """Adds just enough of ConfigFlow's own class-level contract for
    `class NimbusConfigFlow(ConfigFlow, domain=DOMAIN):` to import
    successfully -- real ConfigFlow.__init_subclass__ does real domain-
    registry bookkeeping HA needs at runtime; a test has no such registry
    to register into, so this simply swallows the domain= (and any other
    future) class kwarg rather than replicate that bookkeeping.
    """

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__()

    async def async_set_unique_id(self, unique_id: str) -> None:
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self) -> None:
        pass


class _StubPowerConverter:
    """Real W/kW/MW conversion, not an opaque mock -- pairs with the real
    UnitOfPower stub above. Deliberately narrow (only the 3 units this
    integration could plausibly ever see from a real power sensor) rather
    than a faithful reimplementation of HA's own full unit-conversion
    framework, which isn't what's under test here.
    """

    _TO_WATTS: ClassVar[dict[str, float]] = {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0}

    @classmethod
    def convert(cls, value: float, from_unit: str, to_unit: str) -> float:
        if from_unit not in cls._TO_WATTS or to_unit not in cls._TO_WATTS:
            raise ValueError(
                f"unsupported unit in stub converter: {from_unit!r} -> {to_unit!r}"
            )
        return value * cls._TO_WATTS[from_unit] / cls._TO_WATTS[to_unit]


class _StubStore:
    """Real (not mocked) in-memory stand-in for
    homeassistant.helpers.storage.Store -- backs number.py's own
    _SharedNumberStore durability fallback (2026-09-02, real incident:
    RestoreNumber's own restore-state has a startup timing race with no
    fallback for any dashboard-only field). Persistence is keyed by the
    literal `key` string constructor argument, matching real Store's own
    one-file-per-key behaviour -- two Store(...) instances built with the
    same key string share the same underlying data, same as two real
    Store objects pointing at the same `.storage/<key>` file would.
    `from __future__ import annotations` in number.py means its own
    `Store[dict[str, Any]]` type-hint usage never evaluates at runtime,
    so this stub doesn't need to support subscripting."""

    _shared_data: ClassVar[dict[str, dict]] = {}

    def __init__(self, hass, version: int, key: str) -> None:
        self._key = key
        self._shared_data.setdefault(key, None)

    async def async_load(self):
        return self._shared_data.get(self._key)

    async def async_save(self, data) -> None:
        self._shared_data[self._key] = data


class _StubSection:
    """Stand-in for `homeassistant.data_entry_flow.section` (nimbus #1067).

    Real signature verified against an installed Home Assistant rather than
    guessed: `section(schema: vol.Schema, options: SectionConfig | None = None)`.
    A section nests its own fields one level deep in the submitted
    `user_input`, which is the whole reason the flow code has to flatten --
    so this stub must expose `.schema` for that flattening to walk.
    """

    def __init__(self, schema, options=None):
        self.schema = schema
        self.options = options or {}

    def __call__(self, value):
        """Validate the nested mapping.

        Not decoration: voluptuous rejects any schema VALUE that is not
        callable ("unsupported schema data type"), so without this a wrapped
        schema cannot even be built. Real HA's `section` defines the same
        one-line delegate, verified against an installed Home Assistant.
        """
        return self.schema(value)


def _generic_stub_class(name: str) -> type:
    """A stub base class that tolerates HA's own generic-subscript usage,
    e.g. `class Foo(CoordinatorEntity[MyCoordinator], SensorEntity):` --
    plain `object` isn't subscriptable and would raise TypeError there.

    Also carries a no-op async_added_to_hass() -- any real entity class
    calling `await super().async_added_to_hass()` inside its own override
    (e.g. NimbusSolverSwitch's real restore-state logic) needs SOMETHING
    at that point in the MRO to resolve to, or the call raises
    AttributeError before ever reaching the entity's own real code being
    tested. A no-op is the correct stand-in -- the real base class's own
    restore-state-loading internals are exactly the black box a test here
    shouldn't need to know about, only the entity's own logic that runs
    around it.

    A permissive __init__ (2026-08-23, real crash found testing
    NimbusForecastSensor directly): a real entity's own __init__ calling
    `super().__init__(coordinator)` -- CoordinatorEntity's real
    contract -- walks the MRO to whichever stub base actually defines
    __init__, and with none of them overriding it, that resolved to
    plain object.__init__, which raises TypeError on any extra
    positional/keyword arg. A no-op *args/**kwargs sink is the correct
    stand-in for the same reason async_added_to_hass above is a no-op,
    not a reimplementation of the real base class's own bookkeeping.
    """
    return type(
        name,
        (),
        {
            "__class_getitem__": classmethod(lambda cls, item: cls),
            "async_added_to_hass": _noop_async_added_to_hass,
            "async_will_remove_from_hass": _noop_async_will_remove_from_hass,
            "async_on_remove": _stub_async_on_remove,
            "__init__": lambda self, *args, **kwargs: None,
        },
    )


class _StubCoordinatorEntity:
    """Dedicated (not the generic no-op factory above) -- real
    CoordinatorEntity.__init__(self, coordinator) genuinely stores
    self.coordinator, and several real entity classes' own properties
    (e.g. NimbusForecastSensor.extra_state_attributes reading
    self.coordinator.data) depend on that actually happening, not just
    on construction not crashing. Found live 2026-08-23 constructing
    NimbusForecastSensor directly for the first time in this test
    suite's history -- every entity test before this one only ever
    exercised bare SensorEntity/NumberEntity/SwitchEntity subclasses,
    which never needed this."""

    def __class_getitem__(cls, item):
        return cls

    def __init__(self, coordinator, *args, **kwargs) -> None:
        self.coordinator = coordinator

    async def async_added_to_hass(self) -> None:
        pass

    def _handle_coordinator_update(self) -> None:
        """Real CoordinatorEntity's own default: writes state on every
        coordinator refresh. nimbus issue #740's test needs subclasses
        that override this and call super()._handle_coordinator_update()
        (e.g. NimbusForecastSensor) to not crash under this stub."""
        self.async_write_ha_state()


class _StubDataUpdateCoordinator:
    """Dedicated (not the generic no-op factory above, same reasoning as
    _StubCoordinatorEntity above it) -- real DataUpdateCoordinator.__init__
    genuinely sets self.data = None, and a real subclass's own get()-style
    accessor (nimbus issue #828, NimbusLoadRunStateCoordinator.get()) can
    depend on that attribute existing even before the coordinator's first
    real refresh ever runs. The generic factory's fully-permissive __init__
    does nothing at all, so self.data was simply missing under it -- found
    live 2026-09-13 writing a real "coordinator not yet refreshed" test for
    exactly that accessor, the first test in this suite's history to read
    .data before ever setting it manually."""

    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *args, **kwargs) -> None:
        self.hass = hass
        self.logger = logger
        self.data = None


class _StubRestoredExtraData:
    """What an entity asks Home Assistant to keep beside its last state."""

    def __init__(self, json_dict):
        self.json_dict = json_dict

    def as_dict(self):
        return self.json_dict


def install_ha_stubs() -> None:
    def module(name: str, **attrs) -> types.ModuleType:
        # First-call-wins per attribute (2026-08-23): this module's own
        # docstring promises "idempotent -- safe to call from more than
        # one test module," but the previous unconditional setattr()
        # broke that promise for any attrs value built fresh at call
        # time (MagicMock(), etc.) -- every test FILE that calls
        # install_ha_stubs() re-evaluates e.g. SensorDeviceClass=
        # MagicMock() below, producing a NEW mock object each time,
        # while any class that already imported the OLD mock (e.g.
        # custom_components.nimbus_load.sensor's own class-attribute
        # `_attr_device_class = SensorDeviceClass.POWER`, bound once at
        # that module's own first import and cached by Python's normal
        # module system) stays pinned to the stale identity. A later
        # test file's `is SensorDeviceClass.POWER` assertion then
        # compares against a DIFFERENT MagicMock instance and fails --
        # reproducible only when the full suite runs in an order that
        # imports custom_components.nimbus_load.sensor before this
        # particular test file's own install_ha_stubs() call, which is
        # exactly why it passed in isolation and failed in the full
        # suite. install_ha_stubs() takes no arguments, so every call
        # already passes the exact same literal kwargs -- "first call
        # wins, later calls are true no-ops for already-set attributes"
        # changes nothing about intended behaviour, it just makes the
        # docstring's own claim actually true.
        mod = sys.modules.get(name) or types.ModuleType(name)
        for k, v in attrs.items():
            if not hasattr(mod, k):
                setattr(mod, k, v)
        sys.modules[name] = mod
        return mod

    module("homeassistant")
    module("homeassistant.components")

    # Real (not mocked) redaction, matching HA core's actual documented
    # behaviour (real HA's async_redact_data is, despite the name, a
    # plain synchronous function -- HA's own naming convention for a
    # helper meant to be called from an async context, not because it's
    # itself a coroutine). diagnostics.py's own tests need this to
    # genuinely redact, not just confirm "was this called."
    def _real_async_redact_data(data, to_redact):
        if isinstance(data, dict):
            return {
                k: "**REDACTED**"
                if k in to_redact
                else _real_async_redact_data(v, to_redact)
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [_real_async_redact_data(v, to_redact) for v in data]
        return data

    module(
        "homeassistant.components.diagnostics",
        async_redact_data=_real_async_redact_data,
    )
    module("homeassistant.components.recorder", get_instance=MagicMock())
    module("homeassistant.components.energy")

    # async_get_manager is a placeholder here -- real tests monkeypatch
    # it per-test via unittest.mock.patch("homeassistant.components.
    # energy.data.async_get_manager", ...) to control what fake energy
    # config a given test scenario returns. Registered as a real
    # (awaitable) async function, not a bare MagicMock, so an
    # un-monkeypatched call still returns something await-able instead
    # of raising -- matches this project's own "degrade gracefully by
    # default" convention.
    async def _default_async_get_manager(hass):
        return types.SimpleNamespace(data={})

    module(
        "homeassistant.components.energy.data",
        async_get_manager=_default_async_get_manager,
    )
    module(
        "homeassistant.components.recorder.history", get_significant_states=MagicMock()
    )
    # Long-term statistics reader used by the coordinator's LTS/hybrid training
    # paths. Real signature: (hass, start_time, end_time, statistic_ids, period,
    # units, types) -> {statistic_id: [{start, end, mean, min, max, ...}, ...]}.
    # Left as a plain MagicMock here; tests that exercise the LTS path monkeypatch
    # its return value per scenario, same technique the get_significant_states stub
    # already invites for the recorder-history path.
    module(
        "homeassistant.components.recorder.statistics",
        statistics_during_period=MagicMock(),
        # get_metadata: used by _remediate_forecast_lts_unit (nimbus issue
        # #263) to read a statistic_id's currently-stored LTS unit before
        # deciding whether to correct it. Left as a plain MagicMock here,
        # same convention as statistics_during_period above -- tests that
        # exercise this path monkeypatch its return value per scenario.
        get_metadata=MagicMock(),
    )
    module(
        "homeassistant.components.sensor",
        SensorDeviceClass=MagicMock(),
        SensorEntity=_generic_stub_class("SensorEntity"),
        SensorStateClass=MagicMock(),
    )
    # Real string values, not MagicMock -- number.py's own tests assert
    # "the right device_class landed on the right field," which only
    # means something if these compare/hash like the real StrEnum members
    # they stand in for (plain strings do, since HA's own NumberDeviceClass
    # IS a StrEnum -- confirmed 2026-08-22 against HA core's real current
    # source before this project ever used these values).
    module(
        "homeassistant.components.number",
        NumberDeviceClass=types.SimpleNamespace(
            POWER="power",
            ENERGY="energy",
            ENERGY_STORAGE="energy_storage",
            DURATION="duration",
        ),
        NumberEntity=_generic_stub_class("NumberEntity"),
        NumberMode=types.SimpleNamespace(BOX="box"),
        RestoreNumber=_generic_stub_class("RestoreNumber"),
    )
    module(
        "homeassistant.components.switch",
        SwitchEntity=_generic_stub_class("SwitchEntity"),
    )
    # nimbus issue #485: select.py is the first SELECT-platform module
    # in this integration, so its base class needs a stub here like every
    # other platform above -- without it, importing
    # custom_components.nimbus_load.select fails at collection.
    module(
        "homeassistant.components.select",
        SelectEntity=_generic_stub_class("SelectEntity"),
    )
    module(
        "homeassistant.data_entry_flow",
        section=_StubSection,
        FlowResult=dict,
    )
    module(
        "homeassistant.config_entries",
        ConfigEntry=_generic_stub_class("ConfigEntry"),
        ConfigSubentry=_generic_stub_class("ConfigSubentry"),
        ConfigFlow=_StubConfigFlow,
        ConfigFlowResult=dict,
        ConfigSubentryFlow=_StubFlowBase,
        OptionsFlow=_StubFlowBase,
        OptionsFlowWithConfigEntry=_StubFlowBase,
        # Real string values, verified 2026-08-22 against HA core's actual
        # current source (homeassistant/config_entries.py) rather than
        # guessed -- this integration's own real logic branches on
        # `self.source == SOURCE_RECONFIGURE`, so a wrong stand-in value
        # here would make a test pass for the wrong reason.
        SOURCE_USER="user",
        SOURCE_RECONFIGURE="reconfigure",
        SubentryFlowResult=dict,
    )
    module(
        "homeassistant.helpers.selector",
        EntitySelector=_StubEntitySelector,
        EntitySelectorConfig=_StubSelectorConfig,
        NumberSelector=_StubNumberSelector,
        NumberSelectorConfig=_StubSelectorConfig,
        NumberSelectorMode=types.SimpleNamespace(BOX="box", SLIDER="slider"),
        # TextSelector (2026-08-23, Power Source's own "name" field and PV
        # String's own "label" field) and SelectSelector (2026-08-23, the
        # live-built "which Power Source" dropdown on PV String/Battery
        # Tower) -- same real, minimal stub pattern as EntitySelector/
        # NumberSelector above.
        TextSelector=_StubTextSelector,
        SelectSelector=_StubSelectSelector,
        SelectSelectorConfig=_StubSelectorConfig,
        SelectSelectorMode=types.SimpleNamespace(DROPDOWN="dropdown", LIST="list"),
        # A TypedDict in real HA, so a plain dict here (the new-install wizard's question options).
        SelectOptionDict=dict,
        # Added 2026-08-28 (issue #256) -- same minimal stub pattern as the
        # other selectors above. flows/hub_options.py's own solver-grid
        # schema imports this at module level for the CONF_SOLVE_ON_PRICE_
        # CHANGE toggle, so it must exist on the stub for every test that
        # imports that module (whether or not it exercises the toggle).
        BooleanSelector=_StubSelectorBase,
        # #2652: the participant form's plugged-in-only window times.
        TimeSelector=_StubSelectorBase,
        DateSelector=_StubSelectorBase,
    )
    # Real string values + a REAL converter, not opaque MagicMocks -- this
    # exact area (a solar sensor reporting W while battery/grid sensors
    # report kW) has real, documented live bug history (confirmed
    # 2026-08-15), so a test exercising _current_measured_power()'s unit
    # handling needs genuine numeric conversion to mean anything, not just
    # "was PowerConverter.convert() called."
    module(
        "homeassistant.const",
        UnitOfPower=types.SimpleNamespace(WATT="W", KILO_WATT="kW", MEGA_WATT="MW"),
        # Added 2026-08-30 (issue #290) -- same minimal, real-string-value
        # stub pattern as UnitOfPower above. sensor.py's new
        # NimbusMirrorTemperatureForecastSensor imports this at module
        # level, so it must exist on the stub for every test that imports
        # sensor.py, whether or not it exercises that specific class.
        UnitOfTemperature=types.SimpleNamespace(CELSIUS="°C", FAHRENHEIT="°F"),
        # Added 2026-08-31 (issue #294) -- same minimal, real-string-value
        # stub pattern as UnitOfPower/UnitOfTemperature above.
        # NimbusSolverPriceResponseLatencySensor imports this at module
        # level, so it must exist on the stub for every test that imports
        # sensor.py, whether or not it exercises that specific class.
        UnitOfTime=types.SimpleNamespace(SECONDS="s", MINUTES="min", HOURS="h"),
        # Added nimbus issue #590 -- same minimal, real-string-value stub
        # pattern as UnitOfPower/UnitOfTemperature/UnitOfTime above. The
        # new Controllable Load schedule-view sensors (planned_energy/
        # delivered_today/target_today) import this at module level, so
        # it must exist on the stub for every test that imports sensor.py.
        UnitOfEnergy=types.SimpleNamespace(KILO_WATT_HOUR="kWh", WATT_HOUR="Wh"),
        Platform=MagicMock(),
        # Real string values, not a MagicMock -- confirmed against HA
        # core's own current source (2026-08-23, Gold entity-category
        # work): EntityCategory is a StrEnum with exactly CONFIG/
        # DIAGNOSTIC members. A test asserting `entity.entity_category
        # == EntityCategory.CONFIG` needs real, stable string identity
        # across every import of this module, which a fresh MagicMock()
        # per-attribute-access would not reliably give.
        EntityCategory=types.SimpleNamespace(CONFIG="config", DIAGNOSTIC="diagnostic"),
        # Real string value, matching HA core's own homeassistant.const --
        # services.py's SERVICE_RETRAIN_SCHEMA keys a vol.Optional(...) on
        # this, and a test asserts call.data using the same literal key.
        ATTR_ENTITY_ID="entity_id",
    )

    def _ha_error_init(
        self: Exception,
        *args: object,
        translation_domain: str | None = None,
        translation_key: str | None = None,
        translation_placeholders: dict[str, str] | None = None,
    ) -> None:
        # Real HA's errors take these keywords (#2392, exception
        # translations); the message stays the first argument.
        Exception.__init__(self, *args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders

    module(
        "homeassistant.exceptions",
        # Real HA raises this from a service handler to surface a clean,
        # user-facing error in the frontend rather than a raw traceback --
        # services.py's own unresolved-entity_id path raises it. A plain
        # Exception subclass is enough for a test to assert "the right
        # exception type, with the right message" via pytest.raises.
        ServiceValidationError=type(
            "ServiceValidationError", (Exception,), {"__init__": _ha_error_init}
        ),
        # nimbus issue #809: services.py's own set_controllable_load
        # handler raises this for a genuine runtime failure (no hub
        # configured yet) rather than a call-shape problem
        # (ServiceValidationError, above) -- services.py itself only
        # ever imports it LOCALLY inside the one function that needs it,
        # specifically so module import doesn't require this stub to
        # exist; added here anyway so a test file that wants to assert
        # on it directly (as opposed to just exercising the function
        # that raises it) doesn't have to invent its own stand-in.
        HomeAssistantError=type(
            "HomeAssistantError", (Exception,), {"__init__": _ha_error_init}
        ),
    )
    module(
        "homeassistant.helpers.config_validation",
        # Real cv.entity_ids validates/normalises a service-call field into
        # a list of entity_id strings. SERVICE_RETRAIN_SCHEMA only needs
        # this to be a real callable at vol.Schema({...}) construction
        # time -- none of these tests call hass.services.async_register()
        # for real (hass is a MagicMock), so the schema is never actually
        # invoked to validate anything.
        entity_ids=lambda value: value,
    )
    module(
        "homeassistant.core",
        HomeAssistant=_generic_stub_class("HomeAssistant"),
        # services.py's own type hint on _async_handle_retrain(call: ServiceCall)
        # -- never instantiated by real HA code in these tests (a test builds
        # its own fake ServiceCall-shaped object with .data), just needs to
        # exist as an importable name.
        ServiceCall=_generic_stub_class("ServiceCall"),
        # A real StrEnum with real members, not a generic stub class.
        # `services.py` passes `SupportsResponse.OPTIONAL` as a VALUE to
        # `hass.services.async_register()`, so attribute access has to
        # work -- and real HA compares it by IDENTITY (`is
        # SupportsResponse.NONE`, `is SupportsResponse.ONLY`), which only
        # distinct singleton members can satisfy. Three members, matching
        # HA core's own `homeassistant.core.SupportsResponse`.
        #
        # Added when services.py stopped passing a bare `True` here: that
        # worked at runtime only by accident (`True is not
        # SupportsResponse.NONE` happens to be the answer HA wants) and
        # mypy flagged every one of the four call sites.
        SupportsResponse=StrEnum(
            "SupportsResponse",
            {"NONE": "none", "OPTIONAL": "optional", "ONLY": "only"},
        ),
        # Real, load-bearing behaviour, NOT just "marks a function and
        # returns it unchanged" (that was this comment's own claim before
        # issue #82, 2026-08-23 -- a real, live-breaking bug in this
        # exact area proved it wrong: a plain identity lambda has zero
        # ability to catch a missing @callback, because hass.add_job()'s
        # REAL implementation inspects a function for the _hass_callback
        # attribute specifically to decide whether to run it directly on
        # the event loop or dispatch it to the executor thread pool --
        # confirmed via HA core's own real source. Sets the identical
        # attribute HA's own decorator sets, so a test can genuinely
        # assert "this method is safe to call from hass.add_job()" the
        # same way real HA's own job-dispatch logic would check.
        callback=_stub_callback,
    )
    module("homeassistant.helpers")
    # DeviceInfo is a TypedDict in real HA -- calling it like DeviceInfo(x=1)
    # just returns a plain dict at runtime (TypedDict's own __call__
    # behaviour), NOT a class instance needing __init__ to accept kwargs.
    # A _generic_stub_class here would break on the very first real call
    # site (confirmed live 2026-08-22: number.py's own DeviceInfo(...)
    # call raised "takes no arguments" before this fix).
    module("homeassistant.helpers.entity", DeviceInfo=dict)
    module(
        "homeassistant.helpers.entity_platform",
        AddEntitiesCallback=_generic_stub_class("AddEntitiesCallback"),
    )
    module(
        "homeassistant.helpers.entity_registry",
        async_get=MagicMock(),
        # nimbus issue #873. Real HA has exported this since long before
        # this project's own minimum version; the stub did not, purely
        # because nothing reachable from a stub-based test had called it
        # yet. #768's registry-based power-sensor auto-discovery
        # (`_discover_power_sensor_for_device()`) does, and #873 moved
        # that call out of the `load_kind == "adequacy"` branch so it now
        # runs for EVERY controllable load.
        #
        # Without this, the dispatch tests fail with `AttributeError:
        # module 'homeassistant.helpers.entity_registry' has no attribute
        # 'async_entries_for_device'`, swallowed by the commanded-state
        # guard into `len(services.calls) == 0` with no message -- which
        # is exactly the shape nimbus #1019 is about, and exactly why
        # the first attempt at #873 read as a production regression and
        # was backed out. It was a harness gap the whole time.
        #
        # `[]` is the honest fake: these tests populate no device
        # registry, so a device genuinely has no sibling entities, and
        # discovery correctly returns None rather than a guessed sensor.
        async_entries_for_device=MagicMock(return_value=[]),
        # nimbus #1578: AEMO NEM Data detection lists an entry's entities.
        # `[]` for the same reason as above: no registry is populated.
        async_entries_for_config_entry=MagicMock(return_value=[]),
    )
    module(
        "homeassistant.helpers.device_registry",
        # Real, load-bearing constraint (nimbus issue #335): the new
        # async_get_device_id_by_identifier() helper only exists on HA
        # 2026.9+. Deliberately NOT stubbed here, so hasattr(dr, "async_
        # get_device_id_by_identifier") is False -- exercising the same
        # via_device fallback path this project's own pinned HA test
        # version (2026.8.3, which predates the helper entirely) actually
        # takes. sensor.py's own hub_device_id resolution in async_setup_
        # entry() must degrade to None here, never raise, for every test
        # that imports the sensor module to keep collecting.
        async_get=MagicMock(),
    )
    module("homeassistant.helpers.storage", Store=_StubStore)

    def _register_admin_service(
        hass, domain, service, service_func, schema=None, supports_response=None
    ):
        # Real HA wraps the handler in an admin check on the caller; here the
        # wrapper is marked so a test can see which services are admin-only.
        async def handler(call):
            return await service_func(call)

        handler.admin_only = True
        hass.services.async_register(
            domain, service, handler, schema=schema, supports_response=supports_response
        )

    module(
        "homeassistant.helpers.service",
        async_register_admin_service=_register_admin_service,
    )
    # nimbus #1550: select.py's pricing-source select re-detects providers
    # once HA has started.
    module("homeassistant.helpers.start", async_at_started=MagicMock())
    module(
        "homeassistant.helpers.restore_state",
        RestoreEntity=_generic_stub_class("RestoreEntity"),
        RestoredExtraData=_StubRestoredExtraData,
    )
    module(
        "homeassistant.helpers.event",
        async_track_time_change=MagicMock(),
        # Added 2026-08-22, real gap this exact bug hit: __init__.py's own
        # Solver-runtime scheduling imports this at module level, and this
        # stub not having it made EVERY test importing custom_components.
        # nimbus_load (not just __init__.py's own tests) fail to collect
        # at all with a raw ImportError -- not a hypothetical, this is what
        # broke test_init_forecast_entity_rename.py's real, already-passing
        # test suite the moment that import landed.
        async_track_time_interval=MagicMock(),
        # Added 2026-08-27 (issue #244, phase-locked solver cron) -- same
        # exact gap as async_track_time_interval above: __init__.py now
        # imports this at module level too, and every test importing
        # custom_components.nimbus_load fails to collect without it.
        async_track_utc_time_change=MagicMock(),
        # Added 2026-08-28 (issue #256, native price-triggered solving) --
        # same module-level import gap as async_track_utc_time_change
        # above. __init__.py's own optional price-watcher block imports
        # this at module scope, so it must exist on the stub even for
        # tests that never actually enable the feature.
        async_track_state_change_event=MagicMock(return_value=MagicMock()),
        async_call_later=MagicMock(return_value=MagicMock()),
    )
    module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=_StubDataUpdateCoordinator,
        CoordinatorEntity=_StubCoordinatorEntity,
    )
    module("homeassistant.loader", async_get_integration=MagicMock())
    # HA's cached zone: a real tzinfo, so a datetime can be converted to it.
    dt_stub = MagicMock()
    dt_stub.get_default_time_zone.return_value = datetime.UTC
    module("homeassistant.util", dt=dt_stub)
    module("homeassistant.util.unit_conversion", PowerConverter=_StubPowerConverter)
