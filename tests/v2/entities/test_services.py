"""The integration's services: registered once, removed on unload, and each
one's answer to a good call and to every way a call can be wrong (#1837).

Covers what lived in #495, #809/#811, #1200, #1574 (device contract
services), #1657 (decision inputs) and the services files.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import voluptuous as vol

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

svc = importlib.import_module("custom_components.nimbus_load.services")
const = importlib.import_module("custom_components.nimbus_load.const")
DOMAIN = const.DOMAIN
BNE = ZoneInfo("Australia/Brisbane")
NOW = datetime(2026, 9, 20, 16, 0, tzinfo=BNE)
Invalid = svc.ServiceValidationError
Failed = sys.modules["homeassistant.exceptions"].HomeAssistantError


class Services:
    def __init__(self):
        self.handlers = {}
        self.schemas = {}

    def has_service(self, domain, service):
        return (domain, service) in self.handlers

    def async_register(
        self, domain, service, handler, schema=None, supports_response=None
    ):
        self.handlers[(domain, service)] = handler
        self.schemas[service] = schema

    def async_remove(self, domain, service):
        del self.handlers[(domain, service)]


class Entries:
    def __init__(self, entries):
        self.entries = entries
        self.updated, self.added, self.reloaded = [], [], []

    def async_entries(self, domain):
        return list(self.entries)

    def async_update_subentry(self, entry, subentry, title, data):
        self.updated.append((subentry.subentry_id, title, data))

    def async_add_subentry(self, entry, subentry):
        subentry.subentry_id = "new1"
        self.added.append(subentry)

    async def async_reload(self, entry_id):
        self.reloaded.append(entry_id)


def _hass(entries=(), states=None):
    states = states or {}
    hass = SimpleNamespace(
        services=Services(),
        config_entries=Entries(list(entries)),
        states=SimpleNamespace(get=states.get),
        data={},
    )

    async def executor(fn, *a):
        return fn(*a)

    hass.async_add_executor_job = executor
    svc.async_register_services(hass)
    return hass


def _call(hass, service, data=None):
    schema = hass.services.schemas[service]
    data = schema(dict(data or {})) if schema is not None else dict(data or {})
    return asyncio.run(
        hass.services.handlers[(DOMAIN, service)](SimpleNamespace(data=data))
    )


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(svc.dt_util, "now", lambda: NOW)
    monkeypatch.setattr(svc.dt_util, "as_utc", lambda t: t.astimezone(UTC))
    monkeypatch.setattr(
        svc.dt_util,
        "parse_datetime",
        lambda s: datetime.fromisoformat(s) if "T" in s else None,
    )
    monkeypatch.setattr(svc.dt_util, "DEFAULT_TIME_ZONE", BNE)


def _hub(**subentries):
    return SimpleNamespace(entry_id="hub1", subentries=subentries, runtime_data={})


# --- registration -----------------------------------------------------------------


def test_every_service_registers_once_and_unloads_completely(monkeypatch):
    # test_every_service_registers_once_and_unloads_completely
    hass = _hass()
    registered = {s for _d, s in hass.services.handlers}
    assert len(registered) == 15  # backtest_settings_change (#2655)
    svc.async_register_services(hass)  # a second hub entry adds nothing
    assert {s for _d, s in hass.services.handlers} == registered
    svc.async_unregister_services(hass)
    assert hass.services.handlers == {}
    svc.async_unregister_services(hass)  # and twice is harmless

    # test_services_that_write_the_configuration_are_admin_only: HACS review
    # (hacs/default#12099, 2 Nov 2026).
    hass = _hass()
    admin = {
        s
        for (_d, s), h in hass.services.handlers.items()
        if getattr(h, "admin_only", False)
    }
    assert admin == {
        svc.SERVICE_SET_CONTROLLABLE_LOAD,
        svc.SERVICE_DEVICE_CONTRACT_SET_MODE,
        svc.SERVICE_DEVICE_CONTRACT_CONFIRM,
    }

    # --- argument parsing -------------------------------------------------------------
    # test_a_window_bound_is_any_iso_time_read_as_local_when_naive
    for value, expected in [
        ("2026-09-20T10:00:00+10:00", datetime(2026, 9, 20, 0, 0, tzinfo=UTC)),
        (
            "2026-09-20T10:00:00",
            datetime(2026, 9, 20, 0, 0, tzinfo=UTC),
        ),  # naive: local
        (datetime(2026, 9, 20, 10, 0), datetime(2026, 9, 20, 0, 0, tzinfo=UTC)),  # noqa: DTZ001
    ]:
        assert svc._coerce_datetime(value) == expected

    # test_a_window_bound_that_is_not_a_time_is_refused
    for value in ["yesterday", 5]:
        with pytest.raises(vol.Invalid):
            svc._coerce_datetime(value)

    # test_any_other_kind_is_refused
    for value in [[], "tail", ["head", "x"], None]:
        with pytest.raises(vol.Invalid):
            svc._coerce_kinds(value)

    # test_retrain_runs_every_forecaster_or_only_the_ones_named
    with monkeypatch.context() as mp:
        a, b = _coordinator(), _coordinator()
        hub = _hub()
        hub.runtime_data = {"subA": a, "subB": b}
        hass = _hass([hub])
        registry = {
            "sensor.a_forecast": SimpleNamespace(unique_id="subA_load_forecast"),
            "sensor.b_forecast": SimpleNamespace(unique_id="subB_signal_forecast"),
            "sensor.other": SimpleNamespace(unique_id="something_else"),
        }
        mp.setattr(
            svc.er, "async_get", lambda hass: SimpleNamespace(async_get=registry.get)
        )
        mp.setattr(
            svc.cv, "entity_ids", lambda v: [v] if isinstance(v, str) else list(v)
        )
        _call(hass, svc.SERVICE_RETRAIN)
        assert (a.retrained, b.retrained) == (1, 1)
        _call(hass, svc.SERVICE_RETRAIN, {"entity_id": ["sensor.b_forecast"]})
        assert (a.retrained, b.retrained) == (1, 2)
        with pytest.raises(Invalid, match="sensor.other, sensor.missing"):
            _call(
                hass,
                svc.SERVICE_RETRAIN,
                {"entity_id": ["sensor.a_forecast", "sensor.other", "sensor.missing"]},
            )
        assert a.retrained == 1  # nothing ran when any name was wrong
        _call(_hass(), svc.SERVICE_RETRAIN)  # no forecasters yet: nothing to do


# --- retrain and solve now -----------------------------------------------------------


def _coordinator():
    c = SimpleNamespace(retrained=0)

    async def retrain():
        c.retrained += 1
        if c.retrained > 5:
            raise RuntimeError("never")

    c._async_retrain = retrain
    return c


@pytest.mark.parametrize("ok", [True, False])
def test_solve_now_runs_a_solve_and_records_only_a_successful_one(
    monkeypatch, ok, caplog
):
    recorded = []

    async def solve(hass):
        return ok

    monkeypatch.setattr(svc.solver_runtime, "async_run_solve", solve)
    monkeypatch.setattr(
        svc.solver_runtime, "record_solve_completed", lambda **kw: recorded.append(kw)
    )
    _call(_hass(), svc.SERVICE_SOLVE_NOW)
    assert recorded == ([{"trigger_source": "solve_now"}] if ok else [])
    assert ("did not produce a successful solve" in caplog.text) is not ok

    # 29 Oct 2026: one landing while a cycle runs asks that cycle for a
    # follow-up instead of starting (and failing) another.
    caplog.clear()
    recorded.clear()
    monkeypatch.setattr(
        svc.solver_runtime, "request_follow_up_if_running", lambda: True
    )
    _call(_hass(), svc.SERVICE_SOLVE_NOW)
    assert recorded == [] and "did not produce" not in caplog.text


# --- reports ----------------------------------------------------------------------------


def test_the_flex_record_service_returns_the_record_or_why_there_is_none(
    writer, monkeypatch
):
    # test_the_flex_record_service_returns_the_record_or_why_there_is_none
    sw = importlib.import_module("custom_components.nimbus_load.solver_writer")
    eid = sw.FLEX_TELEMETRY_ENTITY_ID
    nothing = _call(_hass(), svc.SERVICE_FLEX_TELEMETRY_RECORD)
    assert nothing == {"record": None, "reason": svc._FLEX_TELEMETRY_NOT_PUBLISHED}
    refused = SimpleNamespace(
        attributes={"reason": "no location", "reason_code": "region_unresolved"}
    )
    out = _call(_hass(states={eid: refused}), svc.SERVICE_FLEX_TELEMETRY_RECORD)
    assert out["record"] is None and out["reason_code"] == "region_unresolved"
    record = {"interval_start_utc": "2026-09-20T06:00:00Z"}
    built = SimpleNamespace(
        attributes={"record": record, "clamped_fields": ("x",), "generated_at": "t"}
    )
    assert _call(_hass(states={eid: built}), svc.SERVICE_FLEX_TELEMETRY_RECORD) == {
        "record": record,
        "interval_start_utc": "2026-09-20T06:00:00Z",
        "clamped_fields": ["x"],
        "generated_at": "t",
    }

    # test_a_quality_report_is_scored_for_a_past_window
    with monkeypatch.context() as mp:
        seen = []
        mp.setattr(
            writer,
            "_compute_report_for_window",
            lambda cfg, s, e, allow_partial: seen.append(allow_partial) or {"epr": 0.9},
        )
        out = _call(
            _hass(),
            svc.SERVICE_COMPUTE_QUALITY_REPORT,
            {
                "start": "2026-09-19T00:00:00+10:00",
                "end": "2026-09-19T12:00:00+10:00",
                "allow_partial": False,
            },
        )
        assert out["window_hours"] == 12.0 and out["epr"] == 0.9 and seen == [False]

    # test_a_window_that_cannot_be_scored_says_why
    with monkeypatch.context() as mp:
        for start, end, raises, says in [
            (
                "2026-09-19T12:00:00+10:00",
                "2026-09-19T12:00:00+10:00",
                Invalid,
                "strictly after start",
            ),
            (
                "2026-09-19T12:00:00+10:00",
                "2026-09-21T12:00:00+10:00",
                Invalid,
                "must not be in the future",
            ),
            (
                "2026-09-18T00:00:00+10:00",
                "2026-09-19T00:00:00+10:00",
                Failed,
                "cannot score window",
            ),
        ]:
            with mp.context() as mp:
                mp.setattr(writer, "_compute_report_for_window", lambda *a, **k: None)
                with pytest.raises(raises, match=says):
                    _call(
                        _hass(),
                        svc.SERVICE_COMPUTE_QUALITY_REPORT,
                        {"start": start, "end": end},
                    )

    # test_a_scoring_failure_is_reported_with_its_window
    with monkeypatch.context() as mp:

        def boom(*a, **k):
            raise RuntimeError("no history")

        mp.setattr(writer, "_compute_report_for_window", boom)
        with pytest.raises(Failed, match="scoring failed .*no history"):
            _call(
                _hass(),
                svc.SERVICE_COMPUTE_QUALITY_REPORT,
                {
                    "start": "2026-09-18T00:00:00+10:00",
                    "end": "2026-09-19T00:00:00+10:00",
                },
            )

    # test_rescoring_takes_a_count_of_days_or_one_complete_past_day
    with monkeypatch.context() as mp:
        seen = []
        mp.setattr(
            writer,
            "rescore_quality_history",
            lambda cfg, now, days, only_dates: (
                seen.append((days, only_dates)) or {"ok": 1}
            ),
        )
        assert _call(_hass(), svc.SERVICE_RESCORE_HISTORY, {"days": 3}) == {"ok": 1}
        _call(_hass(), svc.SERVICE_RESCORE_HISTORY, {"date": "2026-09-17"})
        assert seen == [(3, None), (3, {"2026-09-17"})]
        for bad, says in (
            ("2026-09-20", "0 day"),
            ("2026-08-01", "50 day"),
            ("17/09/2026", "not an ISO"),
        ):
            with pytest.raises(Invalid, match=says):
                _call(_hass(), svc.SERVICE_RESCORE_HISTORY, {"date": bad})
        with pytest.raises(vol.Invalid):
            _call(_hass(), svc.SERVICE_RESCORE_HISTORY, {"days": 31})


@pytest.fixture
def writer(monkeypatch):
    sw = importlib.import_module("custom_components.nimbus_load.solver_writer")
    solver_shared = importlib.import_module(
        "custom_components.nimbus_load.solver_shared"
    )
    monkeypatch.setattr(solver_shared, "fetch_solver_config", lambda: {"cfg": 1})
    return sw


@pytest.mark.parametrize(
    ("error", "raises"),
    [(ValueError("too many days"), Invalid), (RuntimeError("disk"), Failed)],
)
def test_a_rescore_failure_is_a_validation_or_a_plain_error(
    writer, monkeypatch, error, raises
):
    def boom(*a, **k):
        raise error

    monkeypatch.setattr(writer, "rescore_quality_history", boom)
    with pytest.raises(raises):
        _call(_hass(), svc.SERVICE_RESCORE_HISTORY, {})


# --- one-hub services ---------------------------------------------------------------------


def test_decision_inputs_export_needs_exactly_one_hub(monkeypatch):
    # test_decision_inputs_export_needs_exactly_one_hub
    with monkeypatch.context() as mp:
        store = importlib.import_module(
            "custom_components.nimbus_load.decision_inputs_store"
        )

        async def export(hass, entry_id, start, end, kinds):
            if kinds == ["horizon"]:
                raise ValueError("window too long")
            return {"entry": entry_id, "kinds": kinds, "start": start}

        mp.setattr(store, "async_export", export)
        window = {
            "start": "2026-09-19T00:00:00+10:00",
            "end": "2026-09-19T06:00:00+10:00",
        }
        out = _call(_hass([_hub()]), svc.SERVICE_EXPORT_DECISION_INPUTS, window)
        assert out == {
            "entry": "hub1",
            "kinds": ["head", "horizon"],
            "start": datetime(2026, 9, 18, 14, 0, tzinfo=UTC),
        }
        with pytest.raises(Invalid, match="window too long"):
            _call(
                _hass([_hub()]),
                svc.SERVICE_EXPORT_DECISION_INPUTS,
                {**window, "kinds": "horizon"},
            )
        with pytest.raises(Invalid, match="exactly one Nimbus hub"):
            _call(_hass([_hub(), _hub()]), svc.SERVICE_EXPORT_DECISION_INPUTS, window)

    # test_the_device_contract_services_reach_the_one_hub
    with monkeypatch.context() as mp:
        dc = importlib.import_module("custom_components.nimbus_load.device_contract_ha")
        seen = []

        def rec(name):
            async def f(hass, entry, *args):
                seen.append((name, entry.entry_id, args))
                return {"ok": True}

            return f

        for name in (
            "async_preview",
            "async_set_mode",
            "async_discover",
            "async_confirm",
        ):
            mp.setattr(dc, name, rec(name))
        hass = _hass([_hub()])
        _call(hass, svc.SERVICE_DEVICE_CONTRACT_PREVIEW)
        _call(hass, svc.SERVICE_DEVICE_CONTRACT_SET_MODE, {"mode": "shadow"})
        _call(hass, svc.SERVICE_DEVICE_CONTRACT_DISCOVER)
        _call(
            hass,
            svc.SERVICE_DEVICE_CONTRACT_CONFIRM,
            {"revision": "4", "choices": [{"kind": "battery", "device": "d1"}]},
        )
        assert [s[0] for s in seen] == [
            "async_preview",
            "async_set_mode",
            "async_discover",
            "async_confirm",
        ]
        assert seen[-1][2] == (4, [{"kind": "battery", "device": "d1"}])
        with pytest.raises(vol.Invalid):
            _call(hass, svc.SERVICE_DEVICE_CONTRACT_SET_MODE, {"mode": "turbo"})
        with pytest.raises(vol.Invalid):
            _call(
                hass,
                svc.SERVICE_DEVICE_CONTRACT_CONFIRM,
                {"revision": 1, "choices": []},
            )
        with pytest.raises(Invalid, match="exactly one Nimbus hub"):
            _call(_hass(), svc.SERVICE_DEVICE_CONTRACT_PREVIEW)

    # test_the_stochastic_summary_is_the_last_shadow_solve
    with monkeypatch.context() as mp:
        plan = importlib.import_module("custom_components.nimbus_load.solver_plan")
        mp.setattr(plan, "stochastic_snapshot", lambda: {"paths": 8})
        assert _call(_hass(), svc.SERVICE_GET_STOCHASTIC_SUMMARY) == {"paths": 8}

    # test_a_new_load_is_created_with_its_kind_and_the_hub_reloads
    with monkeypatch.context() as mp:
        mp.setattr(svc, "ConfigSubentry", lambda **kw: SimpleNamespace(**kw))
        hass = _hass([_hub()])
        out = _set(hass, **{NAME: "Pool pump", KIND: "sheddable"})
        assert out == {
            "created": True,
            "subentry_id": "new1",
            "name": "Pool pump",
            "kind": "sheddable",
            "data": {NAME: "Pool pump", KIND: "sheddable"},
        }
        assert (
            hass.config_entries.added[0].subentry_type
            == const.SUBENTRY_TYPE_CONTROLLABLE_LOAD
        )
        assert hass.config_entries.reloaded == ["hub1"]

    # test_an_existing_load_is_updated_in_place_keeping_its_kind
    hub = _hub(l1=_load("l1", "Hot water", **{KIND: "deferrable", "x": 1}))
    hass = _hass([hub])
    out = _set(hass, **{NAME: "Hot water", "x": None, "y": 2})
    assert out["created"] is False and out["kind"] == "deferrable"
    assert hass.config_entries.updated == [
        ("l1", "Hot water", {NAME: "Hot water", KIND: "deferrable", "y": 2})
    ]
    renamed = _set(hass, subentry_id="l1", **{NAME: "HWS"})
    assert (
        renamed["subentry_id"] == "l1" and hass.config_entries.updated[-1][1] == "HWS"
    )

    # test_a_call_that_cannot_be_applied_changes_nothing
    for entries, data, raises, says in [
        ([], {NAME: "x"}, Failed, "no Nimbus hub"),
        ([_hub()], {}, Invalid, "'controllable_load_name' is required"),
        ([_hub()], {NAME: "New"}, Invalid, "'controllable_load_kind' is required"),
        (
            [_hub(a=_load("a", "Twin"), b=_load("b", "Twin"))],
            {NAME: "Twin"},
            Invalid,
            r"2 existing .*\(a, b\)",
        ),
        (
            [_hub()],
            {NAME: "x", "subentry_id": "nope"},
            Invalid,
            "no controllable_load subentry",
        ),
    ]:
        hass = _hass(entries)
        with pytest.raises(raises, match=says):
            _set(hass, **data)
        assert hass.config_entries.updated == [] and hass.config_entries.reloaded == []

    # test_the_service_accepts_the_wizards_fields_and_its_own_extras
    schema = svc.SERVICE_SET_CONTROLLABLE_LOAD_SCHEMA
    # None clears any field, but never the kind.
    for key in schema.schema:
        field = str(getattr(key, "schema", key))
        if field != "subentry_id":
            assert schema({field: None}) == {field: None}
    hass = _hass([_hub(s1=_load("s1", "Pump", **{KIND: "sheddable", "extra": 1}))])
    out = _set(hass, **{NAME: "Pump", KIND: None, "extra": None})
    assert out["data"] == {NAME: "Pump", KIND: "sheddable"}
    assert (
        schema(
            {
                NAME: "x",
                "subentry_id": "a",
                const.CONF_CONTROLLABLE_LOAD_POWER_SENSOR: "sensor.p",
            }
        )["subentry_id"]
        == "a"
    )
    with pytest.raises(vol.Invalid):
        schema({"no_such_field": 1})


# --- set_controllable_load -------------------------------------------------------------------

NAME = const.CONF_CONTROLLABLE_LOAD_NAME
KIND = const.CONF_CONTROLLABLE_LOAD_KIND


def _load(sid, title, **data):
    return SimpleNamespace(
        subentry_id=sid,
        subentry_type=const.SUBENTRY_TYPE_CONTROLLABLE_LOAD,
        title=title,
        data={NAME: title, **data},
    )


def _set(hass, **data):
    return asyncio.run(
        hass.services.handlers[(DOMAIN, svc.SERVICE_SET_CONTROLLABLE_LOAD)](
            SimpleNamespace(data=data)
        )
    )


def test_the_offset_replay_reads_the_history_file_and_rebuilds_only_the_weighted_blend(
    monkeypatch, tmp_path
):
    """#1786 (Mark Purcell, 1 Nov 2026), #2393: the replay service reads this
    install's stored price error history and changes nothing. An unreadable
    file is an answer, not a failure; the rebuilt blend uses only the sources
    the published blend weights at each lead."""
    import json

    monkeypatch.delenv("NIMBUS_SOLVER_PRICE_ERROR_HISTORY_PATH", raising=False)
    plan = SimpleNamespace(
        attributes={
            "price_consolidation": {
                "import": {"weights": {"1-4 h": {"primary": 1.0}}},
                "export": {},
            }
        }
    )
    hass = _hass(states={"sensor.nimbus_solver_battery_forecast": plan})
    hass.config = SimpleNamespace(path=lambda name: str(tmp_path / name))

    out = _call(hass, svc.SERVICE_REPLAY_PRICE_OFFSETS)
    assert out["error"].startswith("price error history not readable")

    # The history keeps one pair per half hour (`on_stride`), so the
    # synthetic pairs sit on those kept intervals.
    peh = importlib.import_module(
        "custom_components.nimbus_load.solver_inputs.price_error_history"
    )
    keys = [k for k in range(1000, 2000) if peh.on_stride(k)][:12]
    pairs = [[k, 0, 0.30, 0.28] for k in keys]
    history = {
        "samples": {
            "import": {
                "primary": {"1-4 h": {"normal": pairs}},
                "secondary_3": {"1-4 h": {"normal": pairs}},
            }
        }
    }
    (tmp_path / "nimbus_solver_price_error_history.json").write_text(
        json.dumps(history), encoding="utf-8"
    )
    out = _call(hass, svc.SERVICE_REPLAY_PRICE_OFFSETS)
    assert out["blend_sources"] == {"import": {"1-4 h": ["primary"]}, "export": {}}
    assert sorted(out["import"]["primary"]["1-4 h"]) == [
        str(a) for a in sorted(out["alphas"])
    ]
    assert out["import"]["primary"]["1-4 h"][str(out["alphas"][0])]["n"] == 12
    assert out["export"] == {"blend": {}, "blend_staleness": {}}
