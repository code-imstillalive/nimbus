"""Nimbus's own solar forecaster on real Home Assistant (solar_forecaster_ha.py, the Configure step,
the PV String fields, the sensor, and what the Solver does with it). No network: the weather fetch
is replaced, so the forecaster stays in `learning` (synthetic data only).

One behaviour, in named parts:

1. a PV String saves the owner's tilt and direction, and a cleared field stays cleared;
2. Configure -> Solar forecaster finds the per-MPPT power sensors (not the house or battery ones),
   adds the ticked ones as PV Strings and switches the forecaster on; the sensor appears, says it is
   learning, and the Solver's settings carry how to use it; switched off, all of that goes;
3. switched on with no PV Strings, a Repair says so;
4. the Solver: `replace` plans on it alone where it covers and the other sources fill in beyond;
   `blend` adds it as one more member; with no forecast at all, nothing changes.
"""

from __future__ import annotations

import asyncio
import pickle
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import numpy as np
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nimbus_load import energy as nimbus_energy
from custom_components.nimbus_load import solar_forecaster_ha
from custom_components.nimbus_load import weather as nimbus_weather
from custom_components.nimbus_load.const import (
    CONF_PV_STRING_AZIMUTH,
    CONF_PV_STRING_ENTITY,
    CONF_PV_STRING_TILT,
    CONF_SOLAR_FORECASTER_ENABLED,
    CONF_SOLAR_FORECASTER_ENERGY_SOURCE,
    CONF_SOLAR_FORECASTER_HISTORY_DAYS,
    CONF_SOLAR_FORECASTER_USE,
    DOMAIN,
    SOLAR_FORECASTER_ENERGY_NONE,
    SUBENTRY_TYPE_PV_STRING,
)
from custom_components.nimbus_load.solar_forecaster import runner
from custom_components.nimbus_load.solar_forecaster.model import Trained
from custom_components.nimbus_load.solver_inputs import solar as solar_inputs


async def _setup(hass: HomeAssistant, options: dict | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Nimbus (solar forecaster)", data={}, options=options or {}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _power(hass: HomeAssistant, platform: str, object_id: str, name: str) -> str:
    reg = er.async_get(hass).async_get_or_create(
        "sensor", platform, object_id, suggested_object_id=object_id
    )
    hass.states.async_set(
        reg.entity_id,
        "1.2",
        {"unit_of_measurement": "kW", "device_class": "power", "friendly_name": name},
    )
    return reg.entity_id


async def test_solar_forecaster_from_setup_to_the_solver(hass: HomeAssistant) -> None:
    no_net = patch.object(runner, "fetch_weather", return_value=runner.FetchReport())
    in_process = patch.object(
        solar_forecaster_ha, "USE_PROCESS", False
    )  # so the patch applies
    with no_net, in_process:
        # part 1: a PV String keeps the owner's tilt and direction; cleared, it stays cleared
        entry = await _setup(hass)
        wall = _power(hass, "inverter", "inv_2_mppt1_power", "Inverter 2 MPPT1 power")
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_PV_STRING), context={"source": "user"}
        )
        flow = await hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {
                CONF_PV_STRING_ENTITY: wall,
                CONF_PV_STRING_TILT: 90,
                CONF_PV_STRING_AZIMUTH: 0,
            },
        )
        assert flow["type"] is FlowResultType.CREATE_ENTRY
        (sub,) = [
            s
            for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_TYPE_PV_STRING
        ]
        assert (sub.data[CONF_PV_STRING_TILT], sub.data[CONF_PV_STRING_AZIMUTH]) == (
            90,
            0,
        )
        flow = await entry.start_subentry_reconfigure_flow(hass, sub.subentry_id)
        await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {CONF_PV_STRING_ENTITY: wall}
        )
        await hass.async_block_till_done()
        assert CONF_PV_STRING_TILT not in entry.subentries[sub.subentry_id].data

        # part 2: Configure -> Solar forecaster: find, tick, switch on
        roof1 = _power(hass, "inverter", "inv_1_mppt1_power", "Inverter 1 MPPT1 power")
        roof2 = _power(hass, "inverter", "inv_1_mppt2_power", "Inverter 1 MPPT2 power")
        idle = _power(hass, "inverter", "inv_1_mppt3_power", "Inverter 1 MPPT3 power")
        hass.states.async_set(
            idle, "0", {"unit_of_measurement": "kW", "device_class": "power"}
        )
        _power(
            hass, "inverter", "inv_1_battery_power", "Battery power"
        )  # never an array
        _power(
            hass, "template", "pv1_mppt_copy_power", "PV1 MPPT copy"
        )  # a template copy loses to the device's own
        # a second inverter brand (#2678): its own integration names no MPPT or string, and
        # it is offered too, not dropped because the first brand's integration "won"
        other = _power(hass, "other_inverter", "inv_b_dc_power", "Inverter B DC power")
        other_c = _power(
            hass, "other_inverter", "inv_c_dc_power", "Inverter C DC power"
        )
        # a hybrid system's own per-string sensor ("pv1" between underscores, #2678), and
        # its plant total, which already counts inverters B and C (a site total at the
        # point of common coupling): the total is the input, B and C are offered unticked
        pv1 = _power(hass, "hybrid", "hybrid_inverter_pv1_power", "Hybrid PV1 power")
        plant = _power(hass, "hybrid", "hybrid_plant_pv_power", "Hybrid plant PV power")
        for eid, kw in ((other, "1.4"), (other_c, "1.6"), (pv1, "0.9"), (plant, "3.0")):
            hass.states.async_set(
                eid, kw, {"unit_of_measurement": "kW", "device_class": "power"}
            )
        # an earlier PV String on another integration's copy of the plant total (#2678: an
        # EV app's "Solar power"): the inverter's own total replaces it, with no hand work
        copy = _power(hass, "ev_app", "ev_app_solar_power", "EV app solar power")
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_PV_STRING), context={"source": "user"}
        )
        await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {CONF_PV_STRING_ENTITY: copy}
        )
        await hass.async_block_till_done()
        # a PV String on a second, older inverter the Energy dashboard doesn't list (a tester's
        # Fronius beside a declared GoodWe): nothing is removed without the household's tick,
        # so it is offered for removal, unticked, and kept on a Submit that adds other arrays
        older = _power(hass, "fronius", "fronius_south_ac_power", "Fronius south")
        flow = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_PV_STRING), context={"source": "user"}
        )
        await hass.config_entries.subentries.async_configure(
            flow["flow_id"], {CONF_PV_STRING_ENTITY: older}
        )
        await hass.async_block_till_done()
        day = {
            h * 3600.0: max(0.0, 3.0 * np.sin(np.pi * ((h % 24) - 6) / 12))
            for h in range(72)
        }
        # Which integrations are solar inverters is the user's own declaration: the Energy
        # dashboard's solar production sources (#2678, Mark Purcell: "only use real solar
        # inverters for primary data sources"). Only their sensors are offered; another
        # integration's "solar power" (an EV wallbox app's, here) is not, and a PV String on
        # one is replaced on Submit.
        wallbox = _power(
            hass, "ev_wallbox", "wallbox_solar_power", "Wallbox solar power"
        )
        reg = er.async_get(hass)
        for plat in ("inverter", "other_inverter", "hybrid"):
            reg.async_get_or_create(
                "sensor",
                plat,
                f"{plat}_pv_energy",
                suggested_object_id=f"{plat}_pv_energy",
            )
        from homeassistant.components.energy.data import async_get_manager

        energy_prefs = await async_get_manager(hass)
        await energy_prefs.async_update(
            {
                "energy_sources": [
                    {"type": "solar", "stat_energy_from": f"sensor.{plat}_pv_energy"}
                    for plat in ("inverter", "other_inverter", "hybrid")
                ]
            }
        )
        result = await hass.config_entries.options.async_init(entry.entry_id)
        if (
            result["type"] is FlowResultType.ABORT
        ):  # restoring right after setup: open it again
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_init(entry.entry_id)
        assert "solar_forecaster" in result["menu_options"]
        from custom_components.nimbus_load.flows import solar_forecaster_steps as sfs

        # a brand-new install with no statistics, at night: every input reads 0, so none can be
        # judged and all are ticked (by day, the reading now decides)
        with patch.object(sfs, "sun_elevation", create=True, return_value=-20.0):
            assert await sfs.producing(hass, [roof1, idle]) == {roof1, idle}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "solar_forecaster"}
        )
        assert result["step_id"] == "solar_forecaster"
        by_day = patch.object(sfs, "sun_elevation", create=True, return_value=45.0)
        by_day.start()
        same = patch.object(
            sfs,
            "hourly_means",
            AsyncMock(return_value={plant: day, copy: dict(day)}),
        )
        same.start()
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SOLAR_FORECASTER_ENABLED: True,
                CONF_SOLAR_FORECASTER_USE: "blend",
                CONF_SOLAR_FORECASTER_HISTORY_DAYS: 14,
                "find_panels": True,
            },
        )
        # first, the solar inverters found on this Home Assistant (#2712, Mark Purcell: "you have
        # these solar inverters installed, use them?"): the Energy dashboard's own pre-ticked;
        # another integration's single derived "solar power" reading is not an inverter and is
        # not listed at all (Mark: "it isn't a solar inverter... it is going to be rubbish")
        assert result["step_id"] == "solar_forecaster_inverters"
        found_inv = {
            o["value"]: o["label"]
            for o in result["data_schema"].schema["inverters"].config["options"]
        }
        assert {"inverter", "other_inverter", "hybrid"} <= set(found_inv)
        assert "ev_wallbox" not in found_inv and "ev_app" not in found_inv
        (inv_field,) = [
            k for k in result["data_schema"].schema if str(k) == "inverters"
        ]
        assert set(inv_field.default()) == {"inverter", "other_inverter", "hybrid"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"inverters": []}
        )  # none ticked: asked again, saying it was your choice, not a failed search
        assert result["step_id"] == "solar_forecaster_inverters"
        assert result["errors"] == {"base": "no_inverters_chosen"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"inverters": ["inverter", "other_inverter", "hybrid"]}
        )
        assert result["step_id"] == "solar_forecaster_find"
        offered = [
            o["value"] for o in result["data_schema"].schema["arrays"].config["options"]
        ]
        assert wallbox not in offered
        assert set(offered) == {
            roof1,
            roof2,
            idle,
            other,
            other_c,
            pv1,
            plant,
        }  # not the battery, not the template copy, not the one already added
        (field,) = [k for k in result["data_schema"].schema if str(k) == "arrays"]
        assert set(field.default()) == {
            roof1,
            roof2,
            pv1,
            plant,
        }  # an input with no output, or a part of a total also offered: not ticked
        by_day.stop()
        same.stop()
        # nothing counted twice against PV Strings already set up (#2678): a site total
        # whose parts are already PV Strings is offered unticked; a found sensor that is
        # a part of a PV String total is unticked; a found total over found parts
        # unticks the parts
        now = {"t": 3.0, "a": 1.4, "b": 1.6, "x": 0.9}
        assert sfs.double_counts(
            {"t": "Plant", "x": "PV1"}, {"a": "A", "b": "B"}, {}, now
        ) == {"t": "A + B"}
        assert sfs.double_counts(
            {"a": "SE 1", "b": "SE 2", "x": "PV1"}, {"t": "Plant"}, {}, now
        ) == {"a": "Plant", "b": "Plant"}
        assert sfs.double_counts(
            {"t": "Plant", "a": "SE 1", "b": "SE 2"}, {}, {}, now
        ) == {"a": "Plant", "b": "Plant"}
        # #2712: a solar source made by another integration between the inverter and the
        # Energy dashboard (a flow splitter): the integration it reads is the inverter, found
        # through the entity its config names, or through one of its own entities whose state
        # names it. A source that leads to no per-array sensor at all leaves nothing filtered:
        # Find my panels offers every integration's rather than nothing.
        splitter = MockConfigEntry(
            domain="flow_splitter", options={"generation_entity": roof1}
        )
        splitter.add_to_hass(hass)
        split_rate = reg.async_get_or_create(
            "sensor",
            "flow_splitter",
            "solar2grid",
            config_entry=splitter,
            suggested_object_id="splitter_solar2grid",
        ).entity_id
        riemann = MockConfigEntry(domain="integration", options={"source": split_rate})
        riemann.add_to_hass(hass)
        split_energy = reg.async_get_or_create(
            "sensor",
            "integration",
            "solar2grid_energy",
            config_entry=riemann,
            suggested_object_id="splitter_solar2grid_energy",
        ).entity_id
        splitter2 = MockConfigEntry(domain="other_splitter", options={})
        splitter2.add_to_hass(hass)
        split2_rate = reg.async_get_or_create(
            "sensor",
            "other_splitter",
            "solar2house",
            config_entry=splitter2,
            suggested_object_id="other_splitter_solar2house",
        ).entity_id
        named = reg.async_get_or_create(
            "text",
            "other_splitter",
            "generation_entity",
            config_entry=splitter2,
            suggested_object_id="other_splitter_generation_entity",
        ).entity_id
        hass.states.async_set(named, other)
        dead_end = reg.async_get_or_create(
            "sensor", "dead_end", "pv_energy", suggested_object_id="dead_end_pv_energy"
        ).entity_id
        for sources, expected in (
            ([{"type": "solar", "stat_energy_from": split_energy}], {"inverter"}),
            (
                [
                    {
                        "type": "solar",
                        "stat_energy_from": split_energy,
                        "stat_rate": split2_rate,
                    }
                ],
                {"inverter", "other_inverter"},
            ),
        ):
            await energy_prefs.async_update({"energy_sources": sources})
            assert await sfs.solar_platforms(hass) == expected
        await energy_prefs.async_update(
            {"energy_sources": [{"type": "solar", "stat_energy_from": dead_end}]}
        )
        found, solar = await sfs.panel_candidates(hass, set())
        assert solar == set() and roof1 in {o["value"] for o in found}
        await energy_prefs.async_update(
            {
                "energy_sources": [
                    {"type": "solar", "stat_energy_from": f"sensor.{plat}_pv_energy"}
                    for plat in ("inverter", "other_inverter", "hybrid")
                ]
            }
        )
        (remove,) = [k for k in result["data_schema"].schema if str(k) == "remove"]
        assert remove.default() == []  # offered for removal, never ticked
        removable = {
            entry.subentries[o["value"]].data[CONF_PV_STRING_ENTITY]
            for o in result["data_schema"].schema["remove"].config["options"]
        }
        assert older in removable and wall not in removable
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"arrays": [roof1, roof2, plant], "remove": []}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        strings = {
            s.data[CONF_PV_STRING_ENTITY]
            for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_TYPE_PV_STRING
        }
        # the copy's PV String is replaced by the inverter's own total; the older
        # inverter's is kept, as it was not ticked for removal
        assert strings == {wall, roof1, roof2, plant, older}
        # what counts as a solar inverter, from what an integration reports, never a list of
        # brands (#2712): a hybrid plant's PV1-PV4, two inverters' DC power (their AC power is
        # the same panels again, so DC is offered), a single "solar power" total is a total,
        # and a retired config entry's sensors are not offered at all
        for k in range(1, 5):
            _power(
                hass,
                "sigen",
                f"sigen_inverter_pv{k}_power",
                f"Sigen Inverter PV{k} Power",
            )
        for i in (1, 2):
            for kind in ("dc", "ac"):
                _power(
                    hass,
                    "solaredge_modbus_multi",
                    f"solaredge_i{i}_{kind}_power",
                    f"SolarEdge I{i} {kind.upper()} Power",
                )
        _power(hass, "amber_v2x", "v2x_solar_power", "Solar power")
        retired = MockConfigEntry(domain="solaredge_modbus", title="SolarEdge SE7K")
        retired.add_to_hass(hass)  # never set up: not loaded
        old = (
            er.async_get(hass)
            .async_get_or_create(
                "sensor",
                "solaredge_modbus",
                "se7k_dc_power",
                config_entry=retired,
                suggested_object_id="se7k_dc_power",
            )
            .entity_id
        )
        hass.states.async_set(
            old, "2.0", {"unit_of_measurement": "kW", "device_class": "power"}
        )
        inv = {i["platform"]: i for i in sfs.inverters_found(hass)}
        assert inv["sigen"]["kind"] == "inverter" and inv["sigen"]["arrays"] == 4
        assert inv["solaredge_modbus_multi"]["kind"] == "inverter"
        assert inv["solaredge_modbus_multi"]["arrays"] == 2  # DC, not DC and AC
        assert "amber_v2x" not in inv  # a derived reading, never an inverter
        # Mark's rule (#2716 review): a single-reading integration is still asked about when
        # the Energy dashboard leads to it, or when no per-array inverter exists at all (a
        # basic inverter that reports one power figure), never by name
        traced = {i["platform"]: i for i in sfs.inverters_found(hass, {"amber_v2x"})}
        assert traced["amber_v2x"]["kind"] == "total"
        with patch.object(
            sfs,
            "_array_families",
            return_value={"basic_inverter": ["sensor.symo_power"]},
        ):
            (lone,) = sfs.inverters_found(hass)
        assert (lone["platform"], lone["kind"]) == ("basic_inverter", "total")
        assert "solaredge_modbus" not in inv
        offered_se = {
            o["value"]
            for o in sfs.find_array_sensors(hass, set(), {"solaredge_modbus_multi"})
        }
        assert offered_se == {
            "sensor.solaredge_i1_dc_power",
            "sensor.solaredge_i2_dc_power",
        }
        assert entry.options[CONF_SOLAR_FORECASTER_ENABLED] is True
        assert entry.options[CONF_SOLAR_FORECASTER_HISTORY_DAYS] == 14
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        # The forecaster's start is a background task: on a loaded CI runner it can
        # still read "starting" here (seen once, 29 Nov). Let it get past that first.
        for _ in range(100):
            state = hass.states.get("sensor.nimbus_solar_forecast")
            if state is not None and state.attributes.get("status") != "starting":
                break
            await asyncio.sleep(0.02)
            await hass.async_block_till_done()
        state = hass.states.get("sensor.nimbus_solar_forecast")
        assert state is not None and state.attributes["status"] in (
            "fetching_history",
            "learning",
        )
        assert len(state.attributes["arrays"]) == 5  # the older inverter's is kept
        assert "Copernicus/ECMWF" in state.attributes["attribution"]
        # the weather runs on hand are known from the moment the saved state loads, not only
        # after the first weather pass, which can take a while after a restart (a tester's
        # Solar Lab read "weather: -" for 50 minutes after an update, 30 Nov 2026)
        rt = solar_forecaster_ha.runtime_for(entry.entry_id)
        run = datetime(2026, 11, 29, 0, tzinfo=UTC)
        await hass.async_add_executor_job(
            rt.store.save,
            "ecmwf",
            run,
            {"t": np.array([run.timestamp()]), "ghi": np.array([100.0])},
        )
        rt.status.weather_runs.clear()
        await hass.async_add_executor_job(rt._load_saved)
        assert rt.status.weather_runs.get("ecmwf") == "2026-11-29 00Z"
        # A change to the PV strings retrains from scratch, but the last scoreboard stays on
        # show, marked as from before the change, until the new one has rows (a tester's
        # scoreboard went blank after he set his strings' tilt and direction, 1 Dec 2026)
        old_row = {
            "date": "2026-11-27",
            "actual_kwh": 41.2,
            "forecast_kwh": 39.8,
            "p10_kwh": 33.0,
            "p90_kwh": 45.1,
        }
        saved = {
            "arrays_key": "strings as they were before the change",
            "trained": Trained({}, 1.2, 0.0, {"rows": [old_row]}),
            "trained_at": "2026-11-28T10:00:00+00:00",
        }
        rt.dir.mkdir(parents=True, exist_ok=True)
        await hass.async_add_executor_job(
            (rt.dir / "model.pkl").write_bytes, pickle.dumps(saved)
        )
        await hass.async_add_executor_job(rt._load_saved)
        assert rt.trained is None  # the old model is never used for the new strings
        shown = rt.attributes()
        assert [r["date"] for r in shown["scoreboard"]] == ["2026-11-27"]
        assert shown.get("scoreboard_from_before") == "2026-11-28T10:00:00+00:00"
        # weather.nimbus_weather: the same ECMWF weather as a standard weather entity, present
        # while the forecaster is on (no weather yet: unavailable)
        assert hass.states.get("weather.nimbus_weather").state == "unavailable"
        # Home Assistant's stop never waits on the worker (#2695): a weather decode or
        # training job still running in it held a restart for minutes, because Python
        # waits for a pool's running work at exit. Shutting the pool down terminates
        # the worker, and Home Assistant's stop event does that.
        calls = []

        class _FakePool:
            def shutdown(self, wait=True, cancel_futures=False):
                calls.append(("shutdown", wait))

            def terminate_workers(self):
                calls.append(("terminate",))

        solar_forecaster_ha._POOL = _FakePool()
        solar_forecaster_ha.shutdown_pool()
        assert ("terminate",) in calls and solar_forecaster_ha._POOL is None
        assert solar_forecaster_ha._STOP_LISTENER is not None
        # today / rest of today / tomorrow in kWh, and the Energy dashboard's solar forecast:
        # there, but empty until the first forecast
        for kind in ("today", "today_remaining", "tomorrow"):
            st = hass.states.get(f"sensor.nimbus_solar_forecast_{kind}")
            assert st is not None and st.attributes["unit_of_measurement"] == "kWh"
        assert (
            await nimbus_energy.async_get_solar_forecast(hass, entry.entry_id) is None
        )
        # the Energy dashboard: its settings screen lists only service-type integrations, so
        # Nimbus adds itself to the chosen solar source and puts itself back when dropped
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        solar = {"type": "solar", "stat_energy_from": "sensor.daily_pv_inv1"}
        await manager.async_update({"energy_sources": [solar]})
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_SOLAR_FORECASTER_ENERGY_SOURCE: "sensor.daily_pv_inv1",
            },
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        def linked() -> list:
            (src,) = manager.data["energy_sources"]
            return src.get("config_entry_solar_forecast") or []

        assert linked() == [entry.entry_id]
        await manager.async_update({"energy_sources": [solar]})  # saved without it
        await hass.async_block_till_done()
        assert linked() == [entry.entry_id]
        await manager.async_update(
            {"energy_sources": []}
        )  # the source deleted: a Repair
        await hass.async_block_till_done()
        assert ir.async_get(hass).async_get_issue(
            DOMAIN, solar_forecaster_ha.ISSUE_ENERGY_SOURCE_GONE
        )
        # #2737: choosing another source, or "Not in the Energy dashboard", takes Nimbus off the
        # source it was on (the Energy screen never lists Nimbus, so nobody else can); another
        # integration's forecast on that source stays
        other = "01OTHERFORECAST"
        solar2 = {"type": "solar", "stat_energy_from": "sensor.daily_pv_inv2"}
        await manager.async_update(
            {
                "energy_sources": [
                    {**solar, "config_entry_solar_forecast": [entry.entry_id, other]},
                    solar2,
                ]
            }
        )
        await hass.async_block_till_done()

        def on_each() -> list:
            return [
                s.get("config_entry_solar_forecast") or []
                for s in manager.data["energy_sources"]
            ]

        for want, expect in (
            ("sensor.daily_pv_inv2", [[other], [entry.entry_id]]),
            (SOLAR_FORECASTER_ENERGY_NONE, [[other], []]),
        ):
            hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_SOLAR_FORECASTER_ENERGY_SOURCE: want},
            )
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert on_each() == expect, want
        t = datetime(2026, 11, 28, 0, 0, tzinfo=UTC).timestamp()  # 10:00 in Brisbane
        strip = [
            {
                "time": datetime.fromtimestamp(t + k * 10800, UTC).isoformat(),
                "sky": sky,
                "cloud": 50,
                "rain": rain,
                "temperature": 20 + k,
                "sun_up": k < 3,
            }
            for k, (sky, rain) in enumerate(
                [("clear", 0.0), ("storm", 2.0), ("partly_cloudy", 0.0)]
                + [("clear_night", 0.0)] * 5
            )
        ]
        assert nimbus_weather.now_entry(strip, t + 10800)["sky"] == "storm"
        hourly = nimbus_weather.hourly(strip, t + 10800)
        assert hourly[0]["condition"] == "lightning-rainy"
        assert hourly[0]["native_precipitation"] == 6.0  # 2 mm/h for 3 hours
        assert hourly[-1]["condition"] == "clear-night"
        (today,) = nimbus_weather.daily(
            strip, t, solar_forecaster_ha.dt_util.get_time_zone("Australia/Brisbane")
        )
        # the day's worst daytime weather, its range of temperature, its rain
        assert (
            (today["condition"], today["native_templow"], today["native_temperature"])
            == (
                "lightning-rainy",
                20,
                24,
            )
        )  # 10:00 to 22:00 local; the 29th has only 3 intervals here (cut-off, left out)
        assert today["native_precipitation"] == 6.0
        cfg = hass.states.get("sensor.nimbus_solver_config").attributes
        assert (cfg["solar_forecaster_use"], cfg["solar_forecaster_sensor"]) == (
            "blend",
            "sensor.nimbus_solar_forecast",
        )
        # switched off: no sensor, nothing handed to the Solver
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_SOLAR_FORECASTER_ENABLED: False}
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert solar_forecaster_ha.runtime_for(entry.entry_id) is None
        assert (
            hass.states.get("sensor.nimbus_solver_config").attributes[
                "solar_forecaster_use"
            ]
            is None
        )

        # part 3: on, but no PV Strings: a Repair says so
        bare = MockConfigEntry(
            domain=DOMAIN,
            title="Nimbus (bare)",
            data={},
            options={CONF_SOLAR_FORECASTER_ENABLED: True},
        )
        bare.add_to_hass(hass)
        await solar_forecaster_ha.async_start(hass, bare)
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, solar_forecaster_ha.ISSUE_NO_ARRAYS
            )
            is not None
        )
        # the 21:00 snapshot of the other forecasts' "tomorrow" is kept in the forecaster's own file
        # (the scoreboard's source where the recorder does not keep those sensors)
        rt = solar_forecaster_ha.runtime_for(bare.entry_id)
        await hass.async_add_executor_job(
            rt._save_snapshot, "2026-01-10", {"Solcast": 34.1}
        )
        logged = await hass.async_add_executor_job(rt._load_snapshots)
        assert logged["2026-01-10"] == {"Solcast": 34.1}
        # Solar Lab scores its own forecast from the first night: at 21:00 it keeps its own
        # "tomorrow" figure and what the panels made today, and each day with both is a live row
        # on the scoreboard, long before the 12 days its cross-validated score needs (a tester
        # saw an empty scoreboard for days after setting up, 1 Dec 2026)
        today = dt_util.now(rt.tz).date()
        tomorrow, yesterday = today + timedelta(days=1), today - timedelta(days=1)
        rt.forecast = runner.Forecast(
            rows=[],
            days=[
                {
                    "date": today.isoformat(),
                    "p10": 1.0,
                    "p50": 2.0,
                    "p90": 3.0,
                    "clear": 5.0,
                    "model": "ecmwf",
                    "partial": True,
                },
                {
                    "date": tomorrow.isoformat(),
                    "p10": 30.5,
                    "p50": 36.2,
                    "p90": 41.0,
                    "partial": False,
                },
            ],
            tier="ecmwf",
            live_ratio=None,
            now_kw=None,
            plan_until=None,
        )
        # the card shows when "the rest of today" was worked out, so a stale figure is
        # obvious at a glance (Mark Purcell, 3 Dec 2026, on #2731)
        rt.made_at = "2026-01-10T08:00:00+00:00"
        rt._today(rt.forecast, None, 0.0)
        assert rt.today["rest_kwh"] == 2.0
        assert rt.today["worked_out_at"] == "2026-01-10T08:00:00+00:00"
        rt.today = {"date": today.isoformat(), "made_so_far_kwh": 40.3}
        await hass.async_add_executor_job(
            rt._save_snapshot, yesterday.isoformat(), {"Solcast": 33.0}
        )
        await hass.async_add_executor_job(
            rt._save_snapshot,
            yesterday.isoformat(),
            {"_nimbus": {"p10": 31.0, "p50": 35.2, "p90": 40.1}},
        )
        await rt._tick_snapshot(None)
        logged = await hass.async_add_executor_job(rt._load_snapshots)
        assert logged[tomorrow.isoformat()]["_nimbus"] == {
            "p10": 30.5,
            "p50": 36.2,
            "p90": 41.0,
        }
        assert (
            logged[yesterday.isoformat()]["Solcast"] == 33.0
        )  # a later save adds, never replaces
        await hass.async_add_executor_job(
            rt._save_snapshot, yesterday.isoformat(), {"_measured": 37.0}
        )
        await rt._async_yardsticks()
        board = rt.attributes()["scoreboard"]
        assert [
            (r["date"], r["forecast_kwh"], r["actual_kwh"], r.get("live"))
            for r in board
        ] == [(yesterday.isoformat(), 35.2, 37.0, True)]
        assert board[0]["p10_kwh"] == 31.0 and board[0]["p90_kwh"] == 40.1
        assert (
            logged[today.isoformat()]["_measured"] == 40.3
        )  # today scores tomorrow morning
        solar_forecaster_ha.async_stop(bare.entry_id)
        await hass.config_entries.async_unload(entry.entry_id)

        # part 3a: the weather decode and training run in a low-priority worker process; if that
        # process cannot run, the forecaster stops with a clear error instead of running the work
        # inside Home Assistant (where it slowed the Solver on a production install, 28 Nov 2026)
        broken = patch.object(
            solar_forecaster_ha,
            "_pool",
            side_effect=OSError("no processes here"),
        )
        with broken, patch.object(solar_forecaster_ha, "USE_PROCESS", True):
            try:
                await solar_forecaster_ha.run_heavy(hass, runner.low_priority)
                raised = False
            except solar_forecaster_ha.NoWorkerProcess:
                raised = True
        assert raised

        # part 3b: other solar forecasts already installed are found by integration and key, not by
        # name (two Forecast.Solar planes summed per day, Solcast's day 3 is two days ahead), and a
        # yardstick is judged on its "tomorrow" total as it stood the evening before
        reg = er.async_get(hass)
        for uid, plat, key in (
            ("p1_tomorrow", "forecast_solar", "energy_production_tomorrow"),
            ("p2_tomorrow", "forecast_solar", "energy_production_tomorrow"),
            ("p1_today", "forecast_solar", "energy_production_today"),
            ("sc_d3", "solcast_solar", "total_kwh_forecast_d3"),
            ("sc_peak", "solcast_solar", "peak_w_tomorrow"),  # not a daily total
        ):
            reg.async_get_or_create(
                "sensor", plat, uid, suggested_object_id=uid, translation_key=key
            )
        found = solar_forecaster_ha.find_yardsticks(hass)
        assert set(found) == {"Forecast.Solar", "Solcast"}
        assert [len(found["Forecast.Solar"][k]) for k in (0, 1)] == [1, 2]
        assert set(found["Solcast"]) == {2}
        # Find my panels: a second sensor on the same panels (the same reading, hour by hour)
        # is a copy; a different array is not, however alike (#2678: measured on a test
        # install, two strings on one roof track each other at correlation 0.998, size 0.99)
        from custom_components.nimbus_load.flows import solar_forecaster_steps as fsteps

        hours = [3600.0 * h for h in range(72)]
        shape = [max(0.0, 5 * np.sin(np.pi * ((h % 24) - 6) / 12)) for h in range(72)]
        mppt = dict(zip(hours, shape, strict=True))
        copy = {
            h: v * 1.002 for h, v in mppt.items()
        }  # another integration's reading of it
        alike = {  # another string on the same roof: correlation 0.998, size 0.99
            h: v * (0.99 + 0.03 * np.sin(1.7 * h / 3600)) for h, v in mppt.items()
        }
        bigger = {h: v * 1.02 for h, v in mppt.items()}  # same roof, more panels
        rng = np.random.default_rng(3)
        twin_roof = {h: max(0.0, v + rng.normal(0, 0.25)) for h, v in mppt.items()}
        wall = {
            h: (v * 0.4 if (h // 3600) % 24 < 12 else v * 0.05) for h, v in mppt.items()
        }
        assert fsteps.panels_match(mppt, copy) is not None
        assert (
            fsteps.panels_match(mppt, twin_roof) is None
        )  # a second array facing the same way
        assert fsteps.panels_match(mppt, wall) is None
        assert fsteps.panels_match(mppt, alike) is None
        assert fsteps.panels_match(mppt, bigger) is None
        flat = dict.fromkeys(hours, 1.2)  # two readings that never move prove nothing
        assert fsteps.panels_match(flat, dict(flat)) is None
        stuck = {h: 1.2 + 1e-12 * (i % 7) for i, h in enumerate(hours)}
        assert fsteps.panels_match(stuck, dict(stuck)) is None
        # a dead input beside a copy is not "a total and its parts"; a real total is,
        # on the recorder's history too when its parts have no statistics
        dead = dict.fromkeys(hours, 0.0)
        both = {h: v + copy[h] for h, v in mppt.items()}
        assert (
            fsteps.parts_of_totals(
                ["t", "a", "d"], {"t": mppt, "a": copy, "d": dead}, {}
            )
            == {}
        )
        assert fsteps.parts_of_totals(
            ["t", "a", "b"], {"t": both}, {}, {"t": both, "a": mppt, "b": copy}
        ) == {"a": "t", "b": "t"}
        # the copy is the best match, not the first one found, and only when no other
        # sensor fits nearly as well (then it cannot be told which panels it reads)
        series = {"mppt": mppt, "alike": alike, "copy": copy, "wall": wall}
        series["c1"] = {h: v * 1.005 for h, v in mppt.items()}
        series["c2"] = {h: v * 0.993 for h, v in mppt.items()}

        def pair(a, b):
            return series[a], series[b]

        assert fsteps.best_copy("mppt", ["alike", "copy", "wall"], pair) == "copy"
        assert fsteps.best_copy("mppt", ["alike", "wall"], pair) is None
        assert fsteps.best_copy("mppt", ["c1", "c2"], pair) is None
        # like is compared with like: statistics for both when both have them, else the
        # recorder's history for both, averaged over time the way statistics are
        stats, history = {"a": mppt, "b": copy}, {"a": alike, "b": alike, "c": wall}
        assert fsteps.like_for_like("a", "b", stats, history) == (mppt, copy)
        assert fsteps.like_for_like("a", "c", stats, history) == (alike, wall)
        assert fsteps.like_for_like("a", "d", stats, history) == ({}, {})
        # 1 kW for 59 minutes then 9 kW for one: the hour's mean is 1.13 kW, not 5; the
        # last reading carries into the next hour, and not past "unavailable"
        spell = [(0.0, 1.0), (3540.0, 9.0), (9000.0, None)]
        timed = fsteps.time_weighted_hourly(spell, 10800.0)
        assert [round(timed[h], 3) for h in (0.0, 3600.0)] == [1.133, 9.0]
        assert set(timed) == {0.0, 3600.0, 7200.0} and timed[7200.0] == 9.0
        points = [(100.0, 40.0), (200.0, 42.5), (300.0, float("nan")), (400.0, 50.0)]
        assert solar_forecaster_ha.value_at(points, 350.0) == 42.5
        assert solar_forecaster_ha.value_at(points, 50.0) is None

    # part 4: the Solver. Three periods; the own forecast covers the first two.
    grid = [
        datetime(2026, 1, 10, 2, 0, tzinfo=UTC) + timedelta(minutes=30 * i)
        for i in range(3)
    ]
    other = (
        np.array([5.0, 5.0, 5.0]),
        np.array([1.0, 1.0, 1.0]),
        np.array([8.0, 8.0, 8.0]),
    )
    own = ([2.0, 2.0, 2.0], [1.5, 1.5, 1.5], [3.0, 3.0, 3.0])
    cfg = {"solar_forecaster_sensor": "sensor.nimbus_solar_forecast"}

    def run(use, end, fetched):
        values, lowers, uppers, flags = (
            [other[0].copy()],
            [other[1].copy()],
            [other[2].copy()],
            [False],
        )
        with (
            patch.object(solar_inputs, "_own_forecast_end", return_value=end),
            patch.object(
                solar_inputs, "_fetch_solar_source_safe", return_value=fetched
            ),
        ):
            solar_inputs._apply_own_solar_forecaster(
                {**cfg, "solar_forecaster_use": use},
                grid,
                3,
                values,
                lowers,
                uppers,
                flags,
            )
        return values, lowers, uppers, flags

    v, _lo, hi, _ = run("replace", grid[2], own)
    assert (
        len(v) == 1 and list(v[0]) == [2.0, 2.0, 5.0] and list(hi[0]) == [3.0, 3.0, 8.0]
    )
    v, *_ = run("blend", grid[2], own)
    assert len(v) == 2 and list(v[1]) == [
        2.0,
        2.0,
        5.0,
    ]  # neutral (the others' value) past its end
    v, *_ = run("replace", None, own)  # no rows yet: unchanged
    assert len(v) == 1 and list(v[0]) == [5.0, 5.0, 5.0]
    v, *_ = run("forecast_only", grid[2], own)
    # the Solver takes it no further than its plan_until (days shown but not proved are never
    # planned on), and not at all when it says none
    rows = [
        {"time": (grid[0] + timedelta(minutes=15 * i)).isoformat()} for i in range(16)
    ]

    class _Writer:
        def __init__(self, gate):
            self.attrs = {"forecast": rows, "plan_until": gate}

        def ha_get(self, _entity):
            return {"attributes": self.attrs}

    with patch.object(
        solar_inputs, "_solver_writer", lambda: _Writer(grid[1].isoformat())
    ):
        assert solar_inputs._own_forecast_end("sensor.x") == grid[1]
    with patch.object(solar_inputs, "_solver_writer", lambda: _Writer(None)):
        assert solar_inputs._own_forecast_end("sensor.x") is None
    assert len(v) == 1 and list(v[0]) == [5.0, 5.0, 5.0]
