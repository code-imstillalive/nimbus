"""Constants for the Nimbus integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "nimbus_load"

# Config subentry type key -- one Nimbus hub, many "load" subentries added via
# a "+" on the hub's device page (no repeated full "Add Integration" flow per
# load, no restart to add the 2nd through Nth load). Same mechanism HAEO uses
# for its own Battery/Load/Solar elements (confirmed against haeo_repo's own
# flows/hub.py -- async_get_supported_subentry_types).
SUBENTRY_TYPE_LOAD: Final = "load"

# Power Signal: forecasts any measured power sensor (battery, solar, grid
# or anything else) as its own target, with the same engine as a Load (it
# reads CONF_LOAD_SENSOR the same way). A separate, one-field subentry type
# because a signal has no fixed-schedule mode (2026-08-15).
SUBENTRY_TYPE_SIGNAL: Final = "power_signal"

# Power Source, PV String and Battery Tower (2026-08-23): wiring metadata
# for the topology card, not forecast targets. They replaced a hand-edited,
# one-household YAML file. "Power Source" rather than "Inverter", and the PV
# String's and Battery Tower's link to it is optional: PV wired through a
# separate inverter from the battery (seen on a real install) renders as its
# own branch.
SUBENTRY_TYPE_POWER_SOURCE: Final = "power_source"
SUBENTRY_TYPE_PV_STRING: Final = "pv_string"
SUBENTRY_TYPE_BATTERY_TOWER: Final = "battery_tower"

# Sixth subentry type (2026-09-07, nimbus issue #486, sub-issue 10 of
# Mark Purcell's controllable-loads spec #476): a real, LP-scheduled
# load -- something the Solver can actually plan the timing/level of,
# distinct from a plain forecasted Load subentry (which the Solver only
# ever treats as fixed, unavoidable demand). solver_writer.py builds
# SheddableLoadConfig/AdequacyLoadConfig instances from these each
# solve and feeds them into build_plan() -- before this, both lists
# were always empty; neither LP class, despite existing since #229/
# #16, had ever run on a live install.
#
# Scoped to the two `kind`s with an existing, tested solver class
# today -- "sheddable" (SheddableLoadConfig), "deferrable"
# (AdequacyLoadConfig, #477's soft-shortfall version) and, since
# #774/v0.94.270, "thermal" (ThermalLoadConfig's hard-constrained
# temperature state variable). The wizard grew one kind at a time as
# the solver-side work landed, exactly as intended.
#
# "quota" and "price_gated" remain reserved rather than selectable.
# Worth knowing before anyone adds the latter: price-gating needs no
# kind of its own -- a "deferrable" load with value_per_kwh set and no
# real deadline pressure IS a price-gated load (#482), and that is how
# the household-mode price presets reach the pool heater.
SUBENTRY_TYPE_CONTROLLABLE_LOAD: Final = "controllable_load"

# Household member (household_members.py): a person whose stays the load
# forecasts learn. Not a Home Assistant user: a name, and what tells Nimbus
# when they are home.
SUBENTRY_TYPE_HOUSEHOLD_MEMBER: Final = "household_member"
CONF_HOUSEHOLD_MEMBER_NAME: Final = "household_member_name"
CONF_HOUSEHOLD_MEMBER_USUAL_DAYS: Final = "household_member_usual_days"
CONF_HOUSEHOLD_MEMBER_FOLLOWS: Final = "household_member_follows"
CONF_HOUSEHOLD_MEMBER_SIGN: Final = "household_member_sign"

# Power Source fields -- one real hardware unit that connects to the
# switchboard (an inverter, a hybrid battery/inverter unit, a battery-
# only BMS, etc). Both sensors optional: a PV-only unit has no real
# battery_power_sensor to give, and dc_power_sensor is a genuine bonus
# (total PV throughput regardless of whether the battery is doing
# anything -- see nimbus-topology-card.js's own real, direct household
# catch: "the card's own inverter header was showing ONLY
# battery_power, making a fully-charged, solar-producing inverter look
# falsely idle").
CONF_POWER_SOURCE_NAME: Final = "power_source_name"
CONF_POWER_SOURCE_BATTERY_SENSOR: Final = "power_source_battery_sensor"
CONF_POWER_SOURCE_DC_SENSOR: Final = "power_source_dc_sensor"

# PV String fields -- one real physical string/array. entity is the
# only required field (its own live power reading); power_source is
# OPTIONAL (see the module-level comment above SUBENTRY_TYPE_POWER_
# SOURCE for why) -- blank means "an independent PV source, not wired
# through any of my configured Power Sources," not an error. label is
# a free-text hint for the diagram (e.g. "MPPT2", "String A", "West
# array") -- deliberately not a structured MPPT-number field, since
# that's a Sungrow-specific concept, not universal.
CONF_PV_STRING_ENTITY: Final = "pv_string_entity"
CONF_PV_STRING_LABEL: Final = "pv_string_label"
CONF_PV_STRING_POWER_SOURCE: Final = "pv_string_power_source"
# Nimbus's own solar forecaster (solar_forecaster/): the array's tilt (degrees from flat) and the
# direction it faces (degrees from north, clockwise: north 0, east 90, south 180, west 270). Both
# optional: given, they are used exactly; blank, they are learned from the string's own output.
CONF_PV_STRING_TILT: Final = "pv_string_tilt"
CONF_PV_STRING_AZIMUTH: Final = "pv_string_azimuth"

# Battery Tower fields -- one real physical battery pack/tower. Only
# the 4 fields nimbus-topology-card.js's own _batteryBox() actually renders
# (confirmed by reading that function directly, 2026-08-23, rather than
# assuming every field this household's own old hardcoded prefix
# convention implied -- current/status/lifetime-charge/lifetime-
# discharge are real Sungrow register readings but were never actually
# displayed on the diagram). soc_sensor is the one field genuinely
# worth treating as the "most important, fill this in first" one, but
# even it stays Optional -- a household mid-way through filling in the
# wizard shouldn't hit a hard validation error. power_source is
# OPTIONAL for the same reason as PV String above.
CONF_BATTERY_TOWER_SOC_SENSOR: Final = "battery_tower_soc_sensor"
CONF_BATTERY_TOWER_SOH_SENSOR: Final = "battery_tower_soh_sensor"
CONF_BATTERY_TOWER_VOLTAGE_SENSOR: Final = "battery_tower_voltage_sensor"
CONF_BATTERY_TOWER_TEMPERATURE_SENSOR: Final = "battery_tower_temperature_sensor"
CONF_BATTERY_TOWER_POWER_SOURCE: Final = "battery_tower_power_source"

CONF_LOAD_SENSOR: Final = "load_sensor"
# Power Signal role (2026-08-23) -- explicit, not inferred from naming.
# Real live check against this household's own Power Signals found
# "Logger Battery power" (contains "battery", would've matched a naive
# keyword guess) alongside "Combined Total DC Power" (the real Solar
# signal -- no "solar" anywhere) and "Logger Meter total active power"
# (the real Grid signal -- no "grid" anywhere) -- naming alone genuinely
# cannot distinguish these, for this household or anyone else's. A
# household picks the role ONCE when creating the Power Signal; the
# topology card then auto-wires Grid/Battery power straight from
# whichever Power Signal carries that role, same zero-config-file
# mechanism loads already use, no Switchboard wizard field needed for
# either. Optional, defaults to "other" -- every Power Signal that
# isn't specifically Battery/Solar/Grid (most of them) needs no change.
CONF_SIGNAL_ROLE: Final = "signal_role"
# nimbus #2293: the power signal (subentry id) whose meter already measures
# this one ("Pool pump is part of Circuit 1"). One tier: a signal that is
# part of another has none of its own. The view of DC-003's confirmed
# `included_in_measurement`; display only until DC-006 (Mark Purcell).
CONF_PART_OF: Final = "part_of"
PART_OF_NONE: Final = "none"
SIGNAL_ROLE_OTHER: Final = "other"
SIGNAL_ROLE_BATTERY: Final = "battery"
SIGNAL_ROLE_SOLAR: Final = "solar"
SIGNAL_ROLE_GRID: Final = "grid"
# nimbus #2299 (Mark Purcell, Cottonwood): a second meter of the whole house's
# own draw (a Sigenergy "Total Load" beside "Consumed Power"). The cards keep
# it off the circuits, so House is not drawn twice. Display only.
SIGNAL_ROLE_WHOLE_HOUSE: Final = "whole_house"

# Controllable Load fields (2026-09-07, nimbus issue #486). `kind`
# selects which LP class solver_writer.py builds this subentry into --
# see SUBENTRY_TYPE_CONTROLLABLE_LOAD's own comment above for why only
# two kinds are wired to a real solver class today. power_sensor is the
# one field every kind shares (the real, measured device power, for
# monitoring/tracking-fidelity -- sub-issue 8/#484, not read by the LP
# itself). The rest are kind-specific; solver_writer.py reads only the
# ones its own `kind` branch needs, so a sheddable load's unused
# deferrable_* fields (and vice versa) are simply never read, not an
# error to leave them blank.
CONF_CONTROLLABLE_LOAD_NAME: Final = "controllable_load_name"
CONF_CONTROLLABLE_LOAD_KIND: Final = "controllable_load_kind"
CONF_CONTROLLABLE_LOAD_POWER_SENSOR: Final = "controllable_load_power_sensor"
# nimbus issue #534 item 3 / the output-layer gap it depends on: the real
# entity this load is actually COMMANDED through, once the solver's own
# guarded commanded_state (#484) has somewhere real to go. Deliberately a
# SEPARATE field from CONF_CONTROLLABLE_LOAD_POWER_SENSOR above (a load's
# own measured power) and CONF_DEFERRABLE_DONE_ENTITY below (what tells
# the solver the load is finished) -- #534's own real device (a DIY
# water_heater MQTT bridge) has three genuinely different entities for
# these three questions, and conflating them would silently break on any
# install where they differ. Optional and defaults to a real no-op: a
# load with no device entity configured is scored/planned by the LP
# exactly as today, just never physically commanded -- matches every
# other optional field's own no-op convention in this subentry. Domain
# is read directly off the entity_id at dispatch time (switch.*/
# water_heater.*/climate.* -- see dispatch_commanded_state()'s own
# docstring in solver_writer.py for the domain-pluggable design).
CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY: Final = "controllable_load_device_entity"
# nimbus issue #756 (follow-up to #534): climate.* has no universal safe
# "on" mode the way switch (turn_on) and water_heater ("performance") do
# -- a real climate entity's own hvac_modes can include any subset of
# heat/cool/dry/fan_only/heat_cool/auto, and guessing one (confirmed live
# against a real reference-household climate entity: hvac_modes included
# BOTH heat and cool, with supported_features NOT advertising the
# TURN_ON/TURN_OFF capability bits, so climate.turn_on/turn_off is not a
# safe universal substitute either) would risk silently commanding a real
# HVAC unit into the wrong mode. This field names which hvac_mode to
# request when commanded_state is True; "off" is always used when False,
# since "off" is universally present in HA's own HVACMode enum. Optional,
# same no-op convention as CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY above --
# a climate device_entity configured with this left blank logs a WARNING
# and dispatches nothing on ON transitions (never guesses), while OFF
# transitions still work (no ambiguity there). Per this project's own
# no-hardcoding standard: never inferred from the entity's own supported
# hvac_modes, always an explicit household/installer choice.
CONF_CONTROLLABLE_LOAD_CLIMATE_ON_HVAC_MODE: Final = (
    "controllable_load_climate_on_hvac_mode"
)
# #534 item 3's own two device-side constraints, "configurable per load
# rather than hard-coded" (its own explicit wording) rather than a single
# hardcoded default shared by every load regardless of what real hardware
# is behind it. min_hold_minutes overrides load_run_state.py's own
# DEFAULT_MIN_HYSTERESIS_PERIODS-based debounce for JUST this load when
# set (None -- the default -- keeps today's shared default, a real
# no-op); max_activations_per_day is a genuinely new concept (#484's own
# hysteresis debounces CHATTER, it has no notion of a daily count at all)
# -- None (the default) means no cap, matching every other optional
# field's no-op convention. See load_run_state.py's own activations_
# today/record_activation()/activation_allowed() for the real mechanism.
CONF_CONTROLLABLE_LOAD_MIN_HOLD_MINUTES: Final = "controllable_load_min_hold_minutes"
CONF_CONTROLLABLE_LOAD_MAX_ACTIVATIONS_PER_DAY: Final = (
    "controllable_load_max_activations_per_day"
)
# nimbus issue #875, household decision 2026-09-15: how long this load's
# real measured state may disagree with what Nimbus commanded before
# Nimbus RE-SENDS the command. Per load, for the same "each load has its
# own urgency" reason #769 settled -- a heat pump slow to register power
# wants longer than a pool pump. Unset falls back to load_run_state.
# DEFAULT_REAFFIRM_AFTER_SECONDS (15 min); 0 disables re-sending for this
# load entirely, restoring the pre-#875 edge-triggered-only behaviour.
#
# A re-send NEVER counts against CONF_CONTROLLABLE_LOAD_MAX_ACTIVATIONS_
# PER_DAY above -- see load_run_state.record_reaffirm(), which keeps its
# own separate counter precisely so a reminder cannot consume one of the
# device-side activations #534's cap exists to protect.
CONF_CONTROLLABLE_LOAD_REAFFIRM_AFTER_MINUTES: Final = (
    "controllable_load_reaffirm_after_minutes"
)
CONTROLLABLE_LOAD_KIND_SHEDDABLE: Final = "sheddable"
CONTROLLABLE_LOAD_KIND_DEFERRABLE: Final = "deferrable"
# Reserved for #479 (quota), #482 (price_gated) -- not yet backed by a
# real solver-side class, so not offered in the wizard's own kind
# selector yet (see flows/controllable_load_subentry.py).
CONTROLLABLE_LOAD_KIND_QUOTA: Final = "quota"
# nimbus issue #774: wired up (network.py's own ThermalLoadConfig/
# ThermalLoadPlan, solver_writer.py's build_controllable_loads()) -- a
# genuine HARD LP constraint on a real temperature state variable,
# offered in the wizard's own kind selector alongside sheddable/deferrable.
CONTROLLABLE_LOAD_KIND_THERMAL: Final = "thermal"
CONTROLLABLE_LOAD_KIND_PRICE_GATED: Final = "price_gated"

# kind=sheddable -- maps directly onto SheddableLoadConfig
# (solver/elements.py). max_power_kw there is this load's own forecast
# ceiling; nominal_kw here is the real, configured rated power used
# when this subentry has no linked Forecaster load of its own (see
# CONF_CONTROLLABLE_LOAD_LINKED_LOAD below) -- a flat, always-available
# forecast rather than nothing at all.
CONF_SHEDDABLE_NOMINAL_KW: Final = "sheddable_nominal_kw"
CONF_SHEDDABLE_MIN_FRACTION: Final = "sheddable_min_fraction"
CONF_SHEDDABLE_SHED_COST: Final = "sheddable_shed_cost"

# kind=deferrable -- maps directly onto AdequacyLoadConfig
# (solver/elements.py, #477). earliest/deadline are real 24hr-decimal
# hours (same UX and same midnight-ambiguity fix as CONF_SCHEDULE_
# START_HOUR/CONF_SCHEDULE_END_HOUR on the plain Load subentry -- see
# flows/load_subentry.py's own comment on why a real TimeSelector was
# rejected). value_per_kwh is optional -- see AdequacyLoadConfig's own
# docstring on what leaving it unset (a pure deadline target) vs
# setting it (also price-gated beyond the target, #482 groundwork)
# each mean.
CONF_DEFERRABLE_MAX_POWER_KW: Final = "deferrable_max_power_kw"
CONF_DEFERRABLE_TARGET_KWH: Final = "deferrable_target_kwh"
CONF_DEFERRABLE_EARLIEST_HOUR: Final = "deferrable_earliest_hour"
CONF_DEFERRABLE_DEADLINE_HOUR: Final = "deferrable_deadline_hour"
CONF_DEFERRABLE_SHORTFALL_PRICE: Final = "deferrable_shortfall_price"
CONF_DEFERRABLE_VALUE_PER_KWH: Final = "deferrable_value_per_kwh"
# nimbus issue #482's own spec, deliberately left open when the rest of
# that issue shipped (#672/v0.94.230): "either a fixed number OR an
# entity (e.g. a template sensor computing hashprice x hashrate / power
# in $/kWh, or a 'willing to pay' input_number)". CONF_DEFERRABLE_VALUE_
# PER_KWH above is the fixed-number half; this is the live-entity half
# -- same "read fresh every solve, no config reload needed" pattern
# already established for CONF_BATTERY_PARTICIPANT_CHARGE_LIMIT_ENTITY
# (see that field's own comment). When set, its CURRENT numeric state
# overrides the static field above for that solve cycle -- the static
# field still acts as the safe_num() fallback if the entity's state is
# ever unavailable/non-numeric, so a load never silently loses its
# price gate entirely just because one solve caught the entity mid-
# update. None (the default, left blank) is a complete no-op -- the
# static field above is used unconditionally, exactly like every
# install before this field existed.
CONF_DEFERRABLE_VALUE_PER_KWH_ENTITY: Final = "deferrable_value_per_kwh_entity"
# nimbus issue #2654 (Mark Purcell, golden rules Rule 4): a second, higher credit
# for the periods where the solar forecast covers the house load AND this
# load's own max power (a hot water boost "on solar"), the normal credit
# above applying everywhere else. Built into a per-period value_per_kwh
# array, which AdequacyLoadConfig already supports. Blank (default) = off.
CONF_DEFERRABLE_SOLAR_VALUE_PER_KWH: Final = "deferrable_solar_value_per_kwh"
# nimbus issue #482: a real cumulative cap on how much energy this load
# may draw per REAL CALENDAR DAY -- see AdequacyLoadConfig's own
# max_kwh_per_day docstring for the full reasoning (a price-gated load,
# value_per_kwh set with no real target_kwh pressure, has nothing else
# bounding how much it draws once the shadow price sits below its own
# credited value; a genuine daily energy budget, e.g. "the miner may
# use at most 20 kWh a day", needs its own explicit cap). Optional,
# same no-op convention as every other optional deferrable field.
CONF_DEFERRABLE_MAX_KWH_PER_DAY: Final = "deferrable_max_kwh_per_day"
# nimbus issue #769 (Mark Purcell). Household decision 2026-09-15, in
# their own words: "each load can have its own urgency then." Nimbus may
# defer this load past the opening of its window only if it genuinely
# expects to save more than this many dollars. Hot water can demand a
# dollar before it is willing to wait; a pool pump happily chases two
# cents.
#
# Denominated in dollars rather than $/kWh deliberately -- a household
# can say what waiting is worth to them, which they cannot do with a
# per-kWh weight. See AdequacyLoadConfig.min_deferral_saving_dollars for
# the exact semantics and for why this one soft cost is ALLOWED to beat
# real price signals, unlike every other member of that family.
#
# 0.0/unset is a complete no-op, so no existing install's dispatch
# changes until someone sets a number.
CONF_DEFERRABLE_MIN_DEFERRAL_SAVING_DOLLARS: Final = (
    "deferrable_min_deferral_saving_dollars"
)
# nimbus issue #480 (sub-issue 4 of #476): "hot water scheduled for 3h,
# tank reaches setpoint after 2h -- the third hour is still bought."
# Both optional; done_entity alone is enough for a binary_sensor (its
# own "on" state IS the done condition). A numeric sensor (e.g. a tank
# temperature) needs done_when too -- see solver_writer.py's own
# _evaluate_done_condition() for the small, safe comparison-expression
# parser this feeds (deliberately not eval() -- a fixed operator set
# parsed explicitly).
CONF_DEFERRABLE_DONE_ENTITY: Final = "deferrable_done_entity"
CONF_DEFERRABLE_DONE_WHEN: Final = "deferrable_done_when"

# kind=thermal (nimbus issue #774) -- maps directly onto
# solver.elements.ThermalLoadConfig, see that class's own docstring for
# the full design (a genuine HARD temperature-deadline constraint,
# replacing AdequacyLoadConfig's own soft shortfall-price shape for loads
# whose "must heat every day" guarantee kept breaking via ~12 loosely-
# coordinated soft mechanisms). earliest/deadline hours use the SAME real
# 24hr-decimal-hour convention as CONF_DEFERRABLE_EARLIEST_HOUR/
# CONF_DEFERRABLE_DEADLINE_HOUR above -- one shared UX for both kinds.
# heating_rate_c_per_kwh/idle_decay_c_per_hour are OPTIONAL overrides of
# the value thermal_forecast.py's own learn_thermal_rates() already
# derives from real recorder history -- None (the default, left blank) is
# a complete no-op, the learned value is used exactly as it already is for
# the dashboard's own temperature-forecast display.
# The real water_heater/climate entity this load's own live temperature
# is read FROM -- done_condition.py's own read_current_temperature()
# (reused as-is, same "one real implementation" reasoning that module's
# own docstring already establishes) reads its `current_temperature`
# attribute to become ThermalLoadConfig.initial_temperature_c each solve.
# Deliberately a SEPARATE field from CONF_CONTROLLABLE_LOAD_DEVICE_ENTITY
# (what this load is COMMANDED through) -- #534's own real device already
# established these as genuinely different questions for deferrable
# loads; a thermal load asks the identical two questions.
CONF_THERMAL_TEMPERATURE_ENTITY: Final = "thermal_temperature_entity"
CONF_THERMAL_MAX_POWER_KW: Final = "thermal_max_power_kw"
CONF_THERMAL_TARGET_TEMPERATURE_C: Final = "thermal_target_temperature_c"
CONF_THERMAL_EARLIEST_HOUR: Final = "thermal_earliest_hour"
CONF_THERMAL_DEADLINE_HOUR: Final = "thermal_deadline_hour"
# Tier 3 of Mark's own objective hierarchy (primary: heat every day;
# secondary, subordinate, in order: early > cheap > reheat if it gets too
# cold) -- an OWNED, priced mid-day reheat action, mirroring
# ThermalLoadConfig.comfort_floor_c/comfort_floor_cost. Both optional;
# None (the default, left blank) means no reheat pressure at all, exactly
# matching that class's own no-op convention.
CONF_THERMAL_COMFORT_FLOOR_C: Final = "thermal_comfort_floor_c"
CONF_THERMAL_COMFORT_FLOOR_COST: Final = "thermal_comfort_floor_cost"
CONF_THERMAL_HEATING_RATE_C_PER_KWH: Final = "thermal_heating_rate_c_per_kwh"
CONF_THERMAL_IDLE_DECAY_C_PER_HOUR: Final = "thermal_idle_decay_c_per_hour"

# Battery Participant fields (2026-09-08, nimbus issue #563 -- the
# config surface for #467 stage 1's own `batteries: list[BatteryConfig]`
# support). Deliberately a DIFFERENT subentry type from SUBENTRY_TYPE_
# BATTERY_TOWER above -- a Battery Tower is pure topology/wiring
# metadata for the dashboard's topology card, never read by the Solver
# at all; a Battery Participant is a real, independently-metered LP
# dispatch participant (a second inverter, an EV on a shared DC
# charger -- see solver/elements.py's own BatteryConfig docstring,
# "topology" note, for why these are genuinely different concerns).
# Every field here maps directly onto one solver/elements.py
# BatteryConfig field -- see build_extra_batteries() in solver_writer.py
# for the real construction. The household's own single, existing
# hub-level battery (CONF_SOLVER_BATTERY_* above) stays exactly as-is
# and always becomes the "home" participant (batteries[0], keeping the
# P2P fixed-export gate per nimbus issue #467's own stage-1 note) --
# these subentries are ADDITIONAL participants on top of it, never a
# replacement. Zero Battery Participant subentries configured is a
# real no-op: solver_writer.py's own batteries list is then exactly
# [home], byte-identical to v0.94.177's own single-battery behaviour --
# the explicit "upgrade is a no-op" requirement from #563's own issue
# body.
SUBENTRY_TYPE_BATTERY_PARTICIPANT: Final = "battery_participant"
CONF_BATTERY_PARTICIPANT_NAME: Final = "battery_participant_name"
CONF_BATTERY_PARTICIPANT_CAPACITY_KWH: Final = "battery_participant_capacity_kwh"
CONF_BATTERY_PARTICIPANT_MIN_SOC_PERCENT: Final = "battery_participant_min_soc_percent"
CONF_BATTERY_PARTICIPANT_MAX_SOC_PERCENT: Final = "battery_participant_max_soc_percent"
CONF_BATTERY_PARTICIPANT_MAX_CHARGE_KW: Final = "battery_participant_max_charge_kw"
CONF_BATTERY_PARTICIPANT_MAX_DISCHARGE_KW: Final = (
    "battery_participant_max_discharge_kw"
)
CONF_BATTERY_PARTICIPANT_SOC_SENSOR: Final = "battery_participant_soc_sensor"
CONF_BATTERY_PARTICIPANT_POWER_SENSOR: Final = "battery_participant_power_sensor"
# Same real-world variance BatteryConfig's own hub-level sibling
# (CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE) already has to handle --
# different real hardware/integrations publish the opposite sign
# convention for "charging." Defaults True (positive=charge) to match
# that existing hub-level field's own default, so a household already
# used to that convention doesn't have to think about it again per
# participant unless their SPECIFIC sensor genuinely differs (e.g. this
# issue's own real case: Tesla's own DC-charging power sensors and the
# Sigen inverter's own EV-charger channel do not necessarily share the
# home pack's sign convention).
CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE: Final = (
    "battery_participant_power_positive_is_charge"
)
CONF_BATTERY_PARTICIPANT_EFFICIENCY_PERCENT: Final = (
    "battery_participant_efficiency_percent"
)
CONF_BATTERY_PARTICIPANT_DEGRADATION_COST_PER_KWH: Final = (
    "battery_participant_degradation_cost_per_kwh"
)
CONF_BATTERY_PARTICIPANT_SALVAGE_VALUE: Final = "battery_participant_salvage_value"
# #563 item 4: an optional live number entity (e.g. a real EV's own
# `number.*_charge_limit`) whose CURRENT value overrides this
# participant's own configured max_soc_percent for that solve -- the
# household's own real, changeable charge-limit preference (a car
# usually charged to 80% but occasionally set to 100% before a long
# trip) rather than a static wizard field that would otherwise go stale
# the next time they change it in the vehicle's own app. None (the
# default, left blank) is a complete no-op -- max_soc_percent above is
# used unconditionally, exactly like every other participant.
CONF_BATTERY_PARTICIPANT_CHARGE_LIMIT_ENTITY: Final = (
    "battery_participant_charge_limit_entity"
)

# #563 item 2 (2026-09-08): availability gating -- the EV-specific half
# left explicitly deferred out of the original config-surface PR (#566)
# per Mark Purcell's own live-tested review on issue #563 ("today's
# state shows it concretely: the Model 3 is away while the Model Y is
# home... configuring the three participants now would make the plan
# LESS physical than the interim virtual pack"). An optional binary_
# sensor (e.g. `binary_sensor.m3p_t_located_at_home`) whose CURRENT
# state gates this participant's charge/discharge for the WHOLE solve
# (solver_writer.py's build_extra_batteries() reads it once per solve
# cycle and sets solver.elements.BatteryConfig.available accordingly --
# see that field's own docstring for why this is whole-horizon, not a
# mid-horizon prediction of when the car will return). None (the
# default, left blank) is a complete no-op -- the participant is always
# available, exactly like a real second inverter with no away state.
CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY: Final = (
    "battery_participant_available_entity"
)
# The availability entity's states that mean "available" (22 Oct 2026),
# comma-separated, e.g. "Charging, Connected" for a charger status sensor.
# Blank: "on" for a binary_sensor/input_boolean/switch, "home" for a
# device_tracker/person (availability.py).
CONF_BATTERY_PARTICIPANT_AVAILABLE_STATES: Final = (
    "battery_participant_available_states"
)
# Optional departure deadline pair (#563 item 2, the second half) --
# the LP is pushed to reach must_have_soc_by_departure_percent BY
# departure_hour, the same "cumulative energy... plus target" HARD
# mechanism adequacy loads already use (see solver.elements.BatteryConfig.
# must_have_soc_by_period_index/must_have_soc_kwh's own docstring).
# Household enters a wall-clock hour (0-23, same convention as the
# existing Solver P2P block start/end hour fields); build_extra_
# batteries() resolves that hour to a real period index against THIS
# solve's own PeriodGrid, silently a no-op if the departure hour falls
# outside the current horizon (a normal case, not a misconfiguration --
# see BatteryConfig's own docstring). Both None (the default) is a
# real no-op -- no deadline is ever enforced.
CONF_BATTERY_PARTICIPANT_DEPARTURE_HOUR: Final = "battery_participant_departure_hour"
CONF_BATTERY_PARTICIPANT_MUST_HAVE_SOC_BY_DEPARTURE_PERCENT: Final = (
    "battery_participant_must_have_soc_by_departure_percent"
)

# nimbus issue #467 item 4: a CALENDAR-driven departure, as an
# alternative to the fixed hour/percent pair directly above.
#
# The fixed pair answers "this car leaves at 07:00 every day and should have
# 60% in it". The calendar answers a different question -- when does it
# actually leave, and how far is it going -- and sizes the requirement from
# real DISTANCE instead of a percentage the household has to convert by hand.
#
# Additive and precedence-ordered rather than a replacement: when the calendar
# resolves a trip inside this horizon it wins, and the fixed pair stays as the
# fallback for every solve where it does not (an empty calendar, a trip beyond
# the horizon, an event with no distance in it). An install that configures
# only the fixed pair is completely unaffected.
#
# `_TRIP_CALENDAR_ENTITY` is an HA `calendar.*` entity. Distance comes from the
# event's own summary or description ("Trip to Brisbane 120 km", "30 mi") --
# see solver_inputs/calendar_trips.py for the parsing rules and, importantly,
# for why an event with no parseable distance is IGNORED with a warning rather
# than given an invented default trip size.
CONF_BATTERY_PARTICIPANT_TRIP_CALENDAR_ENTITY: Final = (
    "battery_participant_trip_calendar_entity"
)
# Consumption, used to turn a distance into kWh. Named in kWh/100km because
# that is how both vehicle specs and the household's own dashboard quote it.
CONF_BATTERY_PARTICIPANT_KWH_PER_100KM: Final = "battery_participant_kwh_per_100km"
# nimbus issue #467 item 4: a real-world middle for road vehicles, so the
# calendar entity is the only thing a household actually has to choose. Most
# passenger EVs sit between 15 and 20 in real mixed driving; 18 is deliberately
# mid-range rather than optimistic, because under-estimating consumption
# under-charges for the trip, which is the failure that leaves someone short.
DEFAULT_PARTICIPANT_KWH_PER_100KM: Final = 18.0
# Optional: an odometer entity, so a trip already under way only requires the
# charge for the distance REMAINING. Absent, the full trip is required, which
# is conservative in the right direction -- the pack ends up fuller than
# strictly needed, never emptier.
CONF_BATTERY_PARTICIPANT_ODOMETER_ENTITY: Final = "battery_participant_odometer_entity"
# #2914: take a calendar trip's energy out of the car's battery in the plan,
# count the car as away for the length of the event, and give every trip in
# the horizon its own charge target. Off (the default): only the soonest
# trip's target, and the planned level stays flat after departure.
CONF_BATTERY_PARTICIPANT_TRIP_ENERGY: Final = "battery_participant_trip_energy"
# #2140 (Mark Purcell, 28 Oct 2026: "do both"): what flex telemetry reports
# this participant as. `auto` (the default) is a vehicle when a departure
# hour or a trip calendar is set; `vehicle` and `stationary` override that
# either way, for a car without departure settings or a house battery given
# a departure deadline for another reason.
CONF_BATTERY_PARTICIPANT_ASSET_KIND: Final = "battery_participant_asset_kind"
PARTICIPANT_ASSET_KIND_AUTO: Final = "auto"
PARTICIPANT_ASSET_KIND_VEHICLE: Final = "vehicle"
PARTICIPANT_ASSET_KIND_STATIONARY: Final = "stationary"

# nimbus-issues #38 (Mark's site, 21 Dec 2026): whether this participant's
# charging is inside the live whole-house meter, so period 0's house load
# takes it off (the 22 Nov 2026 tester fix) or not. `auto` (the default)
# takes it off only while the meter reads at least that much: a car charging
# at 20 kW on a DC charger on the inverter's DC side cannot be inside a meter
# that reads 1.7 kW. `inside` always takes it off (the 22 Nov behaviour);
# `outside` never does, for a charger the meter never sees.
CONF_BATTERY_PARTICIPANT_CHARGER_METERING: Final = (
    "battery_participant_charger_metering"
)
PARTICIPANT_CHARGER_METERING_AUTO: Final = "auto"
PARTICIPANT_CHARGER_METERING_INSIDE: Final = "inside"
PARTICIPANT_CHARGER_METERING_OUTSIDE: Final = "outside"
# nimbus-issues #43 (Mark Purcell): one car, two chargers, one inside the
# whole-house meter and one outside it. The power sensor of the one inside:
# what it reads comes off the meter, whatever the car's own sensor and the
# setting above say.
CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SENSOR: Final = (
    "battery_participant_metered_charger_sensor"
)
# Mark Purcell, 29 Dec 2026: from which day that sensor can be trusted (his
# also counted the other charger until 12 December). Blank: always.
CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SINCE: Final = (
    "battery_participant_metered_charger_since"
)

# #563 item 3 (2026-09-08): the shared-charger power constraint, the
# other half deferred out of #566. An optional free-text group name --
# two or more Battery Participant subentries sharing the SAME non-empty
# group name draw from one real physical charger (Mark's own real case:
# two Teslas on one shared Sigen DC charger). None/empty (the default)
# is a real no-op -- an ungrouped participant is unaffected, see
# solver.elements.BatteryConfig.shared_charger_group's own docstring.
CONF_BATTERY_PARTICIPANT_SHARED_CHARGER_GROUP: Final = (
    "battery_participant_shared_charger_group"
)
# The group's own real kW ceiling -- only meaningful when shared_
# charger_group is also set. When multiple participants in the same
# group each declare a value, network.py uses the MINIMUM non-None
# value found (see BatteryConfig.shared_charger_max_kw's own docstring
# for why that's the conservative, physically-safe reading). None (the
# default) on every member of a group means the group name alone has
# nothing to constrain against -- an honest partial config, silently
# skipped, not an error.
CONF_BATTERY_PARTICIPANT_SHARED_CHARGER_MAX_KW: Final = (
    "battery_participant_shared_charger_max_kw"
)

# #2652: charger-aware availability that rolls with the clock. All optional;
# a participant that sets none of them is planned as before. The model, and
# what each setting does, is in solver_inputs/ev_availability.py.
#
# How long a car that is not plugged in (or is plugged in with its session
# off) is held out of the plan before it is planned back. Was a fixed 1 hour.
CONF_BATTERY_PARTICIPANT_AWAY_HOURS: Final = "battery_participant_away_hours"
DEFAULT_PARTICIPANT_AWAY_HOURS: Final = 1.0
# An input_datetime or timestamp sensor: while the car is not plugged in it
# is planned back at this time, if that is later than the away hours.
CONF_BATTERY_PARTICIPANT_RETURN_BY_ENTITY: Final = (
    "battery_participant_return_by_entity"
)
# Where two cars share the main charger and its own entities do not say
# which one is on it: an entity that is on while THIS car is the one (a
# template matching the charger's reading of the connected car to this car,
# for instance). With it set, the car is on the charger only when the
# availability entity (if any) and this both say so.
CONF_BATTERY_PARTICIPANT_CHARGER_CAR_ENTITY: Final = (
    "battery_participant_charger_car_entity"
)
# #2699: an entity whose `forecast` attribute says how much this battery can
# charge (or discharge) in each period, in kW or W (a charger-availability
# template: 25 kW on a DC charger, 11.52 kW on an AC one, 0 on neither). Each
# period's limit comes from it, under the battery's own max charge/discharge;
# with no forecast its reading now holds for every period. Blank: no change.
CONF_BATTERY_PARTICIPANT_CHARGE_POWER_FORECAST_ENTITY: Final = (
    "battery_participant_charge_power_forecast_entity"
)
CONF_BATTERY_PARTICIPANT_DISCHARGE_POWER_FORECAST_ENTITY: Final = (
    "battery_participant_discharge_power_forecast_entity"
)
# An entity that says a charge or discharge session is running on the main
# charger (a charge switch, a charger status), and its "running" states; or,
# for a sensor with no such states (a power reading), the size above which a
# session is running.
CONF_BATTERY_PARTICIPANT_SESSION_ENTITY: Final = "battery_participant_session_entity"
CONF_BATTERY_PARTICIPANT_SESSION_STATES: Final = "battery_participant_session_states"
CONF_BATTERY_PARTICIPANT_SESSION_ABOVE: Final = "battery_participant_session_above"
# A second, slower or charge-only charger this car also uses: the entity that
# says the car is on it, that entity's "on it" states, the charger's own
# limits, and how long before the plan may assume the car is moved to its
# main charger (or an entity giving a later time).
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ENTITY: Final = (
    "battery_participant_second_charger_entity"
)
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_STATES: Final = (
    "battery_participant_second_charger_states"
)
# A threshold for a second-charger entity with no on/off state (its power),
# and the same "this car is the one on it" entity as the main charger's.
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_ABOVE: Final = (
    "battery_participant_second_charger_above"
)
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_CAR_ENTITY: Final = (
    "battery_participant_second_charger_car_entity"
)
# What the plan may count on once the swap hours have passed: the main
# charger both ways (the default), or its discharge only, the car still
# charging at the second charger's rate.
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_AFTER_SWAP: Final = (
    "battery_participant_second_charger_after_swap"
)
PARTICIPANT_AFTER_SWAP_BOTH: Final = "charge_and_discharge"
PARTICIPANT_AFTER_SWAP_DISCHARGE_ONLY: Final = "discharge_only"
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_CHARGE_KW: Final = (
    "battery_participant_second_charger_max_charge_kw"
)
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_MAX_DISCHARGE_KW: Final = (
    "battery_participant_second_charger_max_discharge_kw"
)
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_SWAP_HOURS: Final = (
    "battery_participant_second_charger_swap_hours"
)
DEFAULT_PARTICIPANT_SWAP_HOURS: Final = 2.0
CONF_BATTERY_PARTICIPANT_SECOND_CHARGER_UNTIL_ENTITY: Final = (
    "battery_participant_second_charger_until_entity"
)
# A daily window (local times of day) in whose current or next occurrence a
# car has only what it is plugged into now. Both set, or neither.
CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_START: Final = (
    "battery_participant_plugged_only_start"
)
CONF_BATTERY_PARTICIPANT_PLUGGED_ONLY_END: Final = (
    "battery_participant_plugged_only_end"
)
# A per-plug discharge budget: the most the car discharges per plug-in, in
# kWh or in Ah (converted at the pack voltage: a sensor, or an entered
# figure), and the entity counting what this plug-in has discharged (kWh, Wh
# or Ah by its unit). Until the counter goes back to 0 the plan has only what
# is left; with a replug interval set it may count on one more budget per
# interval, and with none it assumes no replug at all.
CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_KWH: Final = (
    "battery_participant_session_budget_kwh"
)
CONF_BATTERY_PARTICIPANT_SESSION_BUDGET_AH: Final = (
    "battery_participant_session_budget_ah"
)
CONF_BATTERY_PARTICIPANT_SESSION_PACK_VOLTAGE: Final = (
    "battery_participant_session_pack_voltage"
)
CONF_BATTERY_PARTICIPANT_SESSION_PACK_VOLTAGE_ENTITY: Final = (
    "battery_participant_session_pack_voltage_entity"
)
CONF_BATTERY_PARTICIPANT_SESSION_ENERGY_ENTITY: Final = (
    "battery_participant_session_energy_entity"
)
CONF_BATTERY_PARTICIPANT_SESSION_REPLUG_HOURS: Final = (
    "battery_participant_session_replug_hours"
)

# 2026-09-03: a real household was guided to add a temperature/humidity
# Power Signal using SIGNAL_ROLE_OTHER, since no dedicated role existed --
# NimbusForecastSensor unconditionally builds every power-signal subentry
# as SensorDeviceClass.POWER / UnitOfPower.KILO_WATT, and coordinator.py
# unconditionally passes convert_power=True for its own forecast target,
# so a genuinely non-power signal (°C, %) got mislabelled as kW and the
# coordinator logged a real "unconvertible unit" warning every cycle
# trying to PowerConverter-convert temperature/humidity into kW. These two
# roles let sensor.py/coordinator.py give a weather-type signal correct
# units/device_class and skip power conversion entirely, instead of
# forcing every non-electrical signal through power semantics.
SIGNAL_ROLE_TEMPERATURE: Final = "temperature"
SIGNAL_ROLE_HUMIDITY: Final = "humidity"
CONF_TEMPERATURE_SENSOR: Final = "temperature_sensor"
CONF_TEMPERATURE_FORECAST_SENSOR: Final = "temperature_forecast_sensor"
# nimbus #1847: home / away for the load forecast, optional. The entity
# says whether anyone is home; the two datetimes give the trip ahead.
CONF_OCCUPANCY_ENTITY: Final = "occupancy_entity"
CONF_OCCUPANCY_DEPARTURE: Final = "occupancy_departure"
CONF_OCCUPANCY_RETURN: Final = "occupancy_return"
# nimbus #1847 (TD944, 30 Oct 2026): an "away" switch is on while away, the
# reverse of a presence sensor. Off (default): on / home means home.
CONF_OCCUPANCY_ON_MEANS_AWAY: Final = "occupancy_on_means_away"
CONF_HUMIDITY_SENSOR: Final = "humidity_sensor"
# Shared, hub-level: a measured on/off signal that's on while the inverter
# is curtailing solar (an export-limit-active state, for example), with an
# optional forward `forecast` attribute. Never another optimiser's control
# or plan entity (the runtime rule; the reference household had pointed it
# at one, found and cleared 31 Oct 2026). Added for curtailment-driven
# loads (e.g. a pool heater run only to soak up otherwise-curtailed solar,
# never for its own schedule or the weather).
CONF_CURTAILMENT_SENSOR: Final = "curtailment_sensor"
# Hub-level, the solar forecaster's own (Mark Purcell, Forgejo #2753 review, 5 Dec 2026): a
# MEASURED "held back now" signal -- an on/off entity that is on while the inverters are
# curtailed, or a numeric export/output limit in percent (curtailing under 100). Separate from
# CONF_CURTAILMENT_SENSOR on purpose: the load forecaster wants an entity with a forward
# `forecast`, and a limit sensor has none, so one setting can't serve both.
CONF_SOLAR_CURTAILMENT_SENSOR: Final = "solar_curtailment_sensor"

# Shared, hub-level -- REAL MEASURED power sensors only (this household's
# own Modbus meter/inverter readings), added 2026-08-15 so a load's model
# can see what else is happening on the switchboard at the same moment
# (a load can look identical at "10am, 22C" whether the battery happens
# to be mid-charge or not -- without this the model has no way to
# separate that confound from genuine load-driven signal). Deliberately
# NEVER an HAEO plan/forecast entity -- see this repo's own CLAUDE.md
# PRIME DIRECTIVE. All three optional and independent of each other; a
# household with only some of these wired up (or none) degrades
# gracefully, same as every other optional sensor on this form.
CONF_BATTERY_SENSOR: Final = "battery_sensor"
CONF_GRID_SENSOR: Final = "grid_sensor"
CONF_SOLAR_SENSOR: Final = "solar_sensor"

CONF_FORECAST_HORIZON_HOURS: Final = "forecast_horizon_hours"
CONF_RETRAIN_HOUR_LOCAL: Final = "retrain_hour_local"
CONF_TRAIN_DAYS: Final = "train_days"
# Where the retrain job pulls historical training data from.
#
# recorder -- the original, and still the safe default: reads the raw states table via
#   get_significant_states(). Full sample resolution (every state change), but bounded
#   by the recorder's own purge window -- an install with the HA default
#   purge_keep_days=10 (or lower) genuinely cannot produce more than that much training
#   history from this path, no matter what CONF_TRAIN_DAYS asks for. Confirmed live on
#   Mark Purcell's own install 2026-08-28: a CONF_TRAIN_DAYS=30 request returned just
#   5.9 days / 568 points because everything older had already been purged.
#
# lts -- long-term statistics only: reads the hour-bucketed statistics table via
#   recorder.statistics.statistics_during_period(). Kept indefinitely by the recorder
#   daemon (independently of purge_keep_days), so 30/90/365-day retrains are actually
#   possible on an install where the recorder itself only retains a few days. Cost:
#   hourly means, not full-resolution states -- fine for slowly-varying loads, blurs
#   sharp intra-hour transitions (a pool pump switching on/off).
#
# hybrid -- BOTH: recent CONF_HYBRID_RECENT_DAYS at full recorder resolution PLUS the
#   remainder of CONF_TRAIN_DAYS at hourly LTS, deduplicated at the boundary in favour
#   of the recorder points. Captures both sharp recent behaviour AND long-run
#   weekly/seasonal patterns. Best-quality option on a well-configured install,
#   graceful-degrades to just-recorder on an install where LTS is empty and to
#   just-LTS on an install where recorder has already purged everything.
CONF_TRAINING_SOURCE: Final = "training_source"
TRAINING_SOURCE_RECORDER: Final = "recorder"
TRAINING_SOURCE_LTS: Final = "lts"
TRAINING_SOURCE_HYBRID: Final = "hybrid"
TRAINING_SOURCE_CHOICES: Final = (
    TRAINING_SOURCE_RECORDER,
    TRAINING_SOURCE_LTS,
    TRAINING_SOURCE_HYBRID,
)
# In hybrid mode, how many trailing days come from recorder. The remainder
# (CONF_TRAIN_DAYS - CONF_HYBRID_RECENT_DAYS) comes from LTS. 5 is comfortably below
# HA's default 10-day purge_keep_days so almost every install produces both halves.
CONF_HYBRID_RECENT_DAYS: Final = "hybrid_recent_days"

# nimbus #256: solve again when a configured price sensor changes. Retailer
# prices are revised several times as a block approaches settlement, and
# the phase-locked periodic solve (#244) only catches the first settled
# price of each 5-minute block. Default OFF. When on, it listens to every
# configured solver_*_price_sensor{,_2,_3} and calls
# solver_runtime.async_run_solve(), behind the same overlap lock, with a
# debounce so a burst of correlated changes becomes one solve.
CONF_SOLVE_ON_PRICE_CHANGE: Final = "solve_on_price_change"
CONF_SOLVE_ON_PRICE_CHANGE_DEBOUNCE_S: Final = "solve_on_price_change_debounce_s"

# Per-load, NOT shared -- unlike temperature/humidity/curtailment (whole-
# house signals every load's model can reasonably use), a fixed daily
# schedule window (e.g. a pool pump timer running 8am-3pm) is specific to
# one particular load. Both optional; a load with neither configured gets
# a permanently-zero in_schedule feature (a no-op, not an error) since
# most loads genuinely have no fixed timer.
CONF_SCHEDULE_START_HOUR: Final = "schedule_start_hour"
CONF_SCHEDULE_END_HOUR: Final = "schedule_end_hour"

# Also per-load, also optional, and deliberately a THIRD, separate choice
# from the schedule window alone -- three real modes, not two:
#   1. No schedule set at all -- pure ML, in_schedule always 0 (unchanged
#      default behaviour for any load with no fixed timer).
#   2. Schedule set, expected load NOT set -- in_schedule is one ML input
#      feature among many; the model still statistically learns what
#      power looks like during the window from real history. This is a
#      genuine estimate, and can come out noisy/blurred if the load's
#      real on/off timing varies day to day (confirmed live 2026-08-15:
#      HWS L1's real finish time swings by hours some days -- manual
#      top-ups included -- so its ML-blended forecast during the window
#      came out smoothed to ~2kW instead of its real ~3.7kW capacity).
#   3. BOTH schedule and expected load set -- a hard, deterministic
#      override: predict exactly this value for the whole window, 0
#      outside it, bypassing the ML model for this load entirely. Not a
#      guess refined by a hint -- literally what the user told the
#      system to expect, full stop. User's own framing, 2026-08-15:
#      "that converts a guess from a guess to what we tell it to do."
CONF_EXPECTED_LOAD_KW: Final = "expected_load_kw"

# nimbus #1703 (household, 11 Oct 2026): for a load that runs in bursts (a
# washer, an oven, an AC). At or above RUNNING_THRESHOLD_KW the forecast holds
# the current draw for RUN_HOLD_HOURS, then nothing; below it, nothing at all.
# A run that keeps going keeps extending the hold. Both optional; unset, the
# load keeps its learned forecast exactly as before.
CONF_RUNNING_THRESHOLD_KW: Final = "running_threshold_kw"
CONF_RUN_HOLD_HOURS: Final = "run_hold_hours"
# Off by default. On: while the load is off, and after a hold, forecast the
# runs it usually makes (its learned pattern) instead of nothing -- for a load
# with a regular pattern, such as an AC on hot afternoons.
CONF_RUN_HOLD_LEARNED_WHEN_OFF: Final = "run_hold_learned_when_off"
DEFAULT_RUN_HOLD_HOURS: Final = 1.0

# nimbus issue #1566: the Forecaster must cover the Solver's whole plan.
# The Solver plans TIER0_MINUTES + TOTAL_HORIZON_HOURS (solver_writer.py,
# 5 min + 96 h) ahead and, past the end of a load forecast, holds the last
# forecast value flat (resample_forecast). With the old 48 h default every
# install's days 3-4 were planned on one flat, usually small, early-morning
# load, so the plan's lowest SoC sat too high -- reported by a tester,
# 2026-10-06. 97 h covers the 96 h 5 min plan with a margin;
# test_forecaster_horizon pins the relationship so a
# longer Solver horizon cannot silently outgrow it again. A saved value
# below the minimum is raised to it at run time (coordinator._horizon_hours).
MIN_FORECAST_HORIZON_HOURS: Final = 97
DEFAULT_FORECAST_HORIZON_HOURS: Final = MIN_FORECAST_HORIZON_HOURS
DEFAULT_RETRAIN_HOUR_LOCAL: Final = 3
DEFAULT_TRAIN_DAYS: Final = 30
# Default stays recorder to preserve exact current behaviour on every existing install
# -- opt-in to lts/hybrid via the Forecaster options form. Confirmed safe by construction:
# a fresh install with no options set at all will resolve this default and take the
# original recorder-only path unchanged.
DEFAULT_TRAINING_SOURCE: Final = "recorder"
DEFAULT_HYBRID_RECENT_DAYS: Final = 5
# Default OFF preserves exact current behaviour on every existing install
# -- see CONF_SOLVE_ON_PRICE_CHANGE's own comment above. A 5s debounce is
# chosen deliberately: Amber's coordinator updates several correlated
# sensors within tens of milliseconds of each other; 5s comfortably
# coalesces that whole burst into one solve but is much shorter than the
# ~5-min cadence between real Amber pulls, so a genuine second update
# arriving 10s later still triggers its own solve.
DEFAULT_SOLVE_ON_PRICE_CHANGE: Final = False
DEFAULT_SOLVE_ON_PRICE_CHANGE_DEBOUNCE_S: Final = 5.0
DEFAULT_FALLBACK_TEMPERATURE_C: Final = 22.0
# No humidity-forecast integration exists to source a horizon-length
# humidity forecast from (unlike temperature, which has one) -- the
# coordinator instead holds humidity at its most-recently-observed value
# across the whole forecast horizon, and falls back to this constant when
# no humidity sensor is configured at all or has never reported.
DEFAULT_FALLBACK_HUMIDITY_PCT: Final = 50.0

# Forecast/prediction grid resolution.
RESAMPLE_MINUTES: Final = 15

# How often the published forecast is regenerated from the loaded model
# (inference only, under a second). Shorter than RESAMPLE_MINUTES so the
# live value, the forecast's first point, is a fresh prediction more often;
# every point is still a real prediction, never interpolated (2026-08-15:
# 15 minutes drew a staircase).
UPDATE_INTERVAL_MINUTES: Final = 2

# Sanity floor -- refuse to train on too little real history.
MIN_TRAINING_POINTS: Final = 500

# Lag features, in grid steps (RESAMPLE_MINUTES apart) -- e.g. with
# RESAMPLE_MINUTES=15, LAG_SHORT_STEPS=1 is "15 minutes ago",
# LAG_LONG_STEPS=4 is "60 minutes ago". Confirmed via real backtesting
# (2026-08-14, 30 days of this household's own actual history) that these
# two are consistently among the most important features GBRT uses across
# every load tested, well ahead of calendar features alone.
LAG_SHORT_STEPS: Final = 1
LAG_LONG_STEPS: Final = 4

# Fraction of available training data held out, chronologically (never
# randomly -- a random split leaks future information into training for a
# time series), to let the model pick GBRT vs k-NN for itself each retrain
# rather than assuming one is always better. Confirmed live: with too
# little data GBRT can tie or lose to k-NN; with a full 30-day window GBRT
# won clearly on every load tested. Rather than hardcode a day-count
# threshold from one household's numbers, let each load's own retrain
# decide from its own real, current data.
VALIDATION_HOLDOUT_FRACTION: Final = 0.2

# Entity attribute keys. ATTR_FORECAST: a "forecast" attribute holding a
# list of {"time": ..., "value": ...} dicts, plus a top-level
# unit_of_measurement / device_class -- a generic, self-describing shape,
# not modeled on or tied to any specific downstream consumer.
ATTR_FORECAST: Final = "forecast"
ATTR_MODEL_TRAINED_AT: Final = "model_trained_at"
# nimbus issue #1556: how old the served model is, and since when
# retraining has been failing (None while retraining succeeds).
ATTR_MODEL_AGE_DAYS: Final = "model_age_days"
ATTR_RETRAIN_FAILING_SINCE: Final = "retrain_failing_since"
# A served model older than this, while retraining keeps failing, is
# logged once per failure episode (nimbus issue #1556).
STALE_MODEL_WARN_DAYS: Final = 7
ATTR_TRAINING_POINTS: Final = "training_points"
# One of "unscheduled" / "scheduled_ml" / "deterministic" -- see the
# CONF_EXPECTED_LOAD_KW comment above for what each mode means. Exposed
# on every load's own forecast sensor (not just deterministic ones) so
# any dashboard, script, or future tooling can read live which mode a
# load is actually in, instead of needing to be told by hand which
# entities are which -- config drives this attribute, nothing downstream
# should ever hardcode a list of entity names to get the same answer.
ATTR_MODE: Final = "mode"
# nimbus issue #1575 (Mark's review of #1593): where a forecast came from,
# and whether it is usable. A configured rule is not a learned forecast, and
# its exact band is not measured certainty; an incomplete rule is not missing
# history. See coordinator.forecast_provenance().
ATTR_FORECAST_ORIGIN: Final = "forecast_origin"
ATTR_FORECAST_READINESS: Final = "forecast_readiness"
FORECAST_ORIGIN_RULE: Final = "configured_rule"
FORECAST_ORIGIN_LEARNED: Final = "learned"
FORECAST_READY: Final = "ready"
FORECAST_INCOMPLETE_RULE: Final = "incomplete_rule"
FORECAST_NOT_TRAINED: Final = "not_trained"
# Model validation diagnostics (2026-08-15) -- raw MAE and its scale-
# independent MASE counterpart, both dicts keyed by candidate name
# ("knn"/"gbrt"/"naive"), exposed on every ML-path load's own forecast
# sensor. Empty dicts (not omitted) when there wasn't enough validation
# data to compute them -- e.g. a load that only just started training --
# so any dashboard/automation reading these can distinguish "genuinely
# nothing to show yet" from a missing attribute key.
ATTR_VALIDATION_MAE: Final = "validation_mae"
ATTR_VALIDATION_MASE: Final = "validation_mase"
# Nimbus issue #351 (Mark Purcell): the metric that actually DECIDES
# model_type -- rolling-origin recursive multi-step MAE. It had been
# computed and stored on TrainedModel since #351 and published nowhere,
# so the one number explaining why a given install runs k-NN rather than
# GBRT was unreadable from outside. Found while fixing #937's own
# version of the same gap, below.
ATTR_VALIDATION_RECURSIVE_MAE: Final = "validation_recursive_mae"
# Nimbus issue #937: the same candidates scored at several recursive
# horizons (4 h / 12 h / 24 h), so "does the winner change with horizon"
# is readable rather than arguable. Diagnostic only -- selection still
# uses ATTR_VALIDATION_RECURSIVE_MAE above.
#
# This attribute exists because devhub caught the first version of #937
# shipping the value into coordinator.data and stopping there, never
# reaching a published attribute -- the #1013 class exactly (wired into
# one layer, invisible at the next), and a metric nobody can read back
# is not a metric.
ATTR_VALIDATION_RECURSIVE_MAE_BY_HORIZON: Final = "validation_recursive_mae_by_horizon"
# Nimbus issue #113 (Mark Purcell, 2026-08-25): makes ATTR_VALIDATION_
# MASE's own empty-dict-when-insufficient-data behaviour diagnosable
# instead of a bare {} -- how many real week-over-week points were
# actually found (out of the fixed threshold needed), plus the actual
# resample resolution and real elapsed calendar span the deployed model
# trained on (distinct from the configured train_days request, which a
# fresh-ish install's own real history may not yet be able to satisfy).
# See ml/model.py's own TrainedModel docstring for the full reasoning.
ATTR_MASE_SCALE_POINTS: Final = "mase_scale_points"
ATTR_RESAMPLE_MINUTES: Final = "resample_minutes"
ATTR_TRAINING_SPAN_DAYS: Final = "training_span_days"
# "load" or "power_signal" -- lets anything downstream (e.g. a dashboard
# chart script) tell the two subentry types apart generically, by
# reading this live attribute, rather than by hardcoding which specific
# entity names belong to which category.
ATTR_SUBENTRY_TYPE: Final = "subentry_type"
ATTR_SIGNAL_ROLE: Final = "signal_role"
# Real gap found live (2026-08-25, direct household report: "the
# topology card... still not working... make it respond to wizard
# selected nimbus only entities"): ATTR_SIGNAL_ROLE's own docstring
# above already states the intent -- "so the topology dashboard card
# can auto-discover which power signal is Grid/Battery/Solar directly
# from hass.states, zero config file needed" -- but a card CAN'T act on
# that discovery without also knowing the REAL LIVE entity_id this
# forecast is built from (self._source_sensor already existed
# internally, just was never actually exposed). Without this, any
# topology dashboard has no choice but to hardcode a guess at which
# real sensor corresponds to which role, exactly the class of hardcoding
# this project's own standing rule exists to prevent.
ATTR_SOURCE_SENSOR: Final = "source_sensor"

# --- Solver configuration (2026-08-20) ---
# Everything the Solver needs to plan for any household, collected by the
# Solver settings wizard instead of hand-made helper entities. One aggregate
# battery envelope (capacity, power, efficiency), not separate battery and
# inverter elements: the inverter's own firmware routes internally, and
# Nimbus only needs the system-level numbers a nameplate or app shows.
CONF_SOLVER_BATTERY_CAPACITY_KWH: Final = "solver_battery_capacity_kwh"
# Optional de-rating for real, aged battery capacity -- a real, honest
# gap this integration has had no answer for at all until now: capacity
# was previously a single static number, with no way to reflect real
# degradation over the battery's life. Deliberately simple for a first
# pass: one number the owner updates occasionally (from their own
# inverter app/BMS reading), NOT an automated fade-tracking model --
# effective_capacity = capacity_kwh * soh_percent / 100.
CONF_SOLVER_BATTERY_SOH_PERCENT: Final = "solver_battery_soh_percent"
# Entity reference, NOT a static number -- SoC changes continuously; this
# must track a real live % sensor, same convention as every other sensor
# field on this form.
CONF_SOLVER_BATTERY_SOC_SENSOR: Final = "solver_battery_soc_sensor"
CONF_SOLVER_BATTERY_MIN_SOC_PERCENT: Final = "solver_battery_min_soc_percent"
CONF_SOLVER_BATTERY_MAX_SOC_PERCENT: Final = "solver_battery_max_soc_percent"
# The AGGREGATE, grid-facing power envelope -- not per-inverter, not
# per-cell. See the module-level comment above for why this is
# deliberately one number each, not a per-device breakdown.
CONF_SOLVER_MAX_CHARGE_KW: Final = "solver_max_charge_kw"
CONF_SOLVER_MAX_DISCHARGE_KW: Final = "solver_max_discharge_kw"
# Optional live entity whose `max` attribute is the hardware's current
# discharge ceiling; unset means use solver_max_discharge_kw (nimbus #125).
# It was a hardcoded entity_id, and on another install an unrelated entity
# with that name clamped discharge to 1.93 kW instead of 24 kW, so it's a
# per-install setting now.
CONF_SOLVER_MAX_DISCHARGE_LIVE_ENTITY: Final = "solver_max_discharge_live_entity"
# The household's own dispatch helpers, for the generated Control Panel card
# (household, 21 Nov 2026): the input_boolean that arms dispatch and the
# input_select of dispatch modes. Optional; Nimbus never commands with them,
# the card shows and flips them. Published on sensor.nimbus_solver_config.
CONF_SOLVER_DISPATCH_ARM_SWITCH: Final = "solver_dispatch_arm_switch"
CONF_SOLVER_DISPATCH_MODE_SELECT: Final = "solver_dispatch_mode_select"
# ONE blended round-trip efficiency number (battery chemistry loss +
# inverter AC-DC conversion loss combined) -- HAEO models these as two
# separate numbers on two separate elements; Nimbus deliberately doesn't,
# per the same already-validated simplification.
CONF_SOLVER_EFFICIENCY_PERCENT: Final = "solver_efficiency_percent"
CONF_SOLVER_GRID_MAX_IMPORT_KW: Final = "solver_grid_max_import_kw"
CONF_SOLVER_GRID_MAX_EXPORT_KW: Final = "solver_grid_max_export_kw"
# nimbus #2257: the site's live import limit -- its supply's trip point less
# a margin for an appliance switching on (the reference household: 44 kW
# against about 46). Not a planning preference like Grid Max Import: it is
# compared with the live meter at dispatch (site_limit.py). 0 = off, the
# default, so nothing changes until a household sets it.
CONF_SOLVER_SITE_IMPORT_LIMIT_KW: Final = "solver_site_import_limit_kw"
DEFAULT_SOLVER_SITE_IMPORT_LIMIT_KW: Final = 0.0
# The Forecaster's grid sensor reads positive while importing (Home
# Assistant's Energy Dashboard convention). Off for a meter that reads the
# other way.
CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT: Final = (
    "solver_grid_meter_positive_is_import"
)
DEFAULT_SOLVER_GRID_METER_POSITIVE_IS_IMPORT: Final = True
# nimbus issue #493 (Signals 4/7 of #489, item 1 -- Mark Purcell's own
# authorized next step, real target: Open Dynamic Export's own
# `opModExpLimW`/`opModImpLimW` MQTT publish, a SA-Power-Networks-
# certified CSIP-AUS/SEP2/IEEE-2030.5 client -- see
# solver_writer.resolve_envelope_limit_kw()'s own docstring for the full
# "why these two shapes" reasoning). Optional: a DNSP's dynamic import/
# export limit, live or forecast-shaped, that bounds the plan per period
# ABOVE AND BEYOND the static CONF_SOLVER_GRID_MAX_IMPORT_KW/_EXPORT_KW
# values above -- blank (the default) is a clean no-op, the static
# values alone still fully define the plan's own grid bounds, same
# convention as every other optional Solver source field.
CONF_SOLVER_ENVELOPE_IMPORT_LIMIT_ENTITY: Final = "solver_envelope_import_limit_entity"
CONF_SOLVER_ENVELOPE_EXPORT_LIMIT_ENTITY: Final = "solver_envelope_export_limit_entity"
CONF_SOLVER_IMPORT_PRICE_SENSOR: Final = "solver_import_price_sensor"
CONF_SOLVER_EXPORT_PRICE_SENSOR: Final = "solver_export_price_sensor"
# Optional SECOND/THIRD price sources (2026-08-25, direct household ask:
# "u also are missing my blended price forecasts... in case we can feed
# it more than one... e.g. aemo... and amber"). Same blend-don't-pick-one
# reasoning already proven for solar (see CONF_SOLVER_SOLAR_FORECAST_
# SENSOR_2/_3 below and ml/blend.py's own module docstring) -- a
# wholesale forecast (AEMO) and a retail forecast (Amber, LocalVolts,
# etc) are independently-modeled, so their disagreement is itself a
# real, earned uncertainty signal, not noise to average away. Optional
# and blank by default -- a single-source install (the overwhelming
# majority today) behaves byte-identically to before these fields
# existed; configuring a second/third source is what turns blending on.
CONF_SOLVER_IMPORT_PRICE_SENSOR_2: Final = "solver_import_price_sensor_2"
CONF_SOLVER_IMPORT_PRICE_SENSOR_3: Final = "solver_import_price_sensor_3"
CONF_SOLVER_EXPORT_PRICE_SENSOR_2: Final = "solver_export_price_sensor_2"
CONF_SOLVER_EXPORT_PRICE_SENSOR_3: Final = "solver_export_price_sensor_3"
# Entity references only -- panel size/tilt/azimuth/inverter model
# numbers are deliberately NOT asked for here. That's a separate solar-
# forecast integration's job (Solcast, Forecast.Solar, etc, which already
# handle those specs in their own config); the Solver only needs to know
# WHICH entity carries the resulting forecast, same division of
# responsibility HAEO's own schema uses (core/schema/elements/solar.py --
# a bare forecast entity reference, nothing about the panels themselves).
CONF_SOLVER_SOLAR_FORECAST_SENSOR: Final = "solver_solar_forecast_sensor"
# Optional SECOND solar source (2026-08-22, direct household ask, after
# real live evidence: on one real morning, Open-Meteo's own forecast
# (2.3kW) was significantly FURTHER from real conditions (5.1-7.3kW)
# than the primary source's own model (6.2kW) was -- proving neither
# single source is reliably right on its own, the exact scenario a real
# blend is meant to help with. Optional and blank by default -- a
# fresh/single-source install behaves byte-identically to before this
# field existed; only configuring it turns blending on at all. See
# ml/blend.py's own module docstring for the "every forecast is wrong,
# so blend rather than pick one" reasoning this implements.
CONF_SOLVER_SOLAR_FORECAST_SENSOR_2: Final = "solver_solar_forecast_sensor_2"
# Optional THIRD solar source (2026-08-22, direct household finding: a
# real live check showed the primary AND second source both
# overpredicting real measured solar by 36-57% at the SAME moment --
# proof two sources sharing the same directional bias don't cancel out
# when averaged, they just average the bias. A third, genuinely
# differently-modeled source (this household's own real install:
# Solcast, satellite-imagery-anchored, architecturally distinct from
# both a self-trained ML model and a different NWP provider) gives the
# blend a real chance at partially-uncorrelated error for the first
# time. Blank (the default) is a complete no-op, same guarantee as
# _2 above.
CONF_SOLVER_SOLAR_FORECAST_SENSOR_3: Final = "solver_solar_forecast_sensor_3"
# Auto-include known solar sources (switch.py), kept separate from sources
# 1-3 (household, 2026-08-22): sources 1-3 are what the household picked,
# and auto-include adds Open-Meteo and Solcast only when switched on.
# nimbus #1994: both integrations are found through the entity registry
# (known_sources.py), never by entity_id. A new install that already has
# Solcast starts with it ON (1.0.0 one-click install, #1930; #1914). An
# existing switch keeps its value.
CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR: Final = "solver_auto_include_known_solar"
DEFAULT_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR: Final = False
# Real-dispatch groundwork, phase 1 (2026-08-27) -- see solver_runtime.py's
# own _log_dispatch_dry_run() docstring for the full story. Default False,
# same as the toggle above: Nimbus never assumes a household wants a new
# capability turned on just because an upgrade added the entity for it.
# This switch only ever produces a log line -- there is no write path in
# the codebase yet for it to enable even if someone flips it on.
CONF_SOLVER_DISPATCH_DRY_RUN: Final = "solver_dispatch_dry_run"
DEFAULT_SOLVER_DISPATCH_DRY_RUN: Final = False
# nimbus issue #494 (Signals 5/7 of #489): the period-0 demand-response
# offer-curve price sweep (solver/network.py's own build_plan(compute_
# offer_curve=True), sensor.nimbus_offer_curve). Default False, same
# "opt-in, no ambient cost" reasoning as every other Solver toggle here
# -- #494's own spec explicitly calls for this NOT running on every
# 5-minute solve by default (7 extra simplex re-solves per direction,
# every cycle, for a capability most installs never asked for).
CONF_SOLVER_OFFER_CURVE_ENABLED: Final = "solver_offer_curve_enabled"
DEFAULT_SOLVER_OFFER_CURVE_ENABLED: Final = False
# nimbus issue #496 (Signals 7/7 of #489): the grid-operator/load-ranging
# flex signals (solver/network.py's own build_plan(compute_signals=True),
# sensor.nimbus_flex_signals) -- GridSignals/BatterySignals'
# ranging-derived fields/LoadSignals, all of #491/#492's own already-
# shipped work, published for the first time here. Default False, same
# "opt-in, no ambient cost" reasoning as CONF_SOLVER_OFFER_CURVE_ENABLED
# just above -- and for good reason, not just convention: compute_signals'
# own docstring (network.py) measured ranging adding ~5s on top of a
# ~0.6s bare solve on this project's own 288-period timing-regression
# scenario, and a real, live, still-open finding the same night this
# switch was added (nimbus issue #773) confirmed devhub's own real
# problem shape (~12k variables, ~1.5k binaries) was ALREADY occasionally
# hitting HiGHS's 60s per-call time limit on the PLAIN solve, no ranging
# involved. Turning this on unconditionally for every real solve cycle
# would risk directly worsening that same live capacity problem -- a
# household opting in should do so deliberately, watching solve times
# after flipping it, exactly the re-measure-at-your-own-scale posture
# compute_signals' own docstring already asks of any caller.
#
# THE REAL FIGURE, measured on a live install rather than a synthetic
# scenario (2026-09-26/27, recorded on #496 and asked for there by
# @purcell-lab: "that's real information a household turning the switch on
# should be told"): the reference household's hourly median solve time
# stepped 1.16 s -> 10.30 s at the hour this switch went on, an 8.9x rise,
# and held there for the five hours it stayed on. Nothing failed -- a 10 s
# solve still fits the 1-minute tick, with no skipped cycles, no overlaps
# and no solve failures -- so the honest summary is "~9x slower, still
# working", not "dangerous". That is also the number to compare your own
# install against after flipping it: a 9x rise is expected; a rise that
# puts a cycle past the tick interval is not, and #773 is why the
# difference matters on a big enough problem.
#
# The nem-flex-telemetry record does NOT need it (nimbus #1634, 8 Oct
# 2026): its flex_available_up_kw/_down_kw are physical availability, pure
# arithmetic, and the two envelope shadow prices it would add are nullable.
CONF_SOLVER_FLEX_SIGNALS_ENABLED: Final = "solver_flex_signals_enabled"
# nimbus issue #1213 (Mark Purcell): an additive price-event test sensor,
# for simulating a real NEM Market Price Cap (LOR2/LOR3, $23.20/kWh --
# already confirmed live for the reference household in #675/#705) or a
# Minimum System Load negative-price floor, against the ACTUAL live
# forecast, before such an event happens rather than only explaining one
# afterwards.
#
# Two fields, both genuinely opt-in:
#
#   CONF_SOLVER_PRICE_EVENT_SENSOR   a household-managed sensor whose own
#       `forecast` attribute is the same {"time", "value"} step-point list
#       every other price path here already reads. Blank -> exact no-op.
#   CONF_SOLVER_PRICE_EVENT_ENABLED  the arm. Default False, so an install
#       that has configured a sensor but not armed it is still byte-
#       identical to today -- the same human-stays-in-the-loop shape
#       CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED already uses.
#
# Deliberately NOT a live AEMO LOR/MSL feed and NOT a hardcoded $23.20
# constant: the household builds the sensor, picks the magnitude and picks
# the window, which is the same "real household-provided entity, Nimbus
# only reads it" pattern the rest of this file follows. The issue's own
# prior-art check confirmed neither EMHASS nor HAEO has an equivalent.
CONF_SOLVER_PRICE_EVENT_SENSOR: Final = "solver_price_event_sensor"
CONF_SOLVER_PRICE_EVENT_ENABLED: Final = "solver_price_event_enabled"
DEFAULT_SOLVER_PRICE_EVENT_ENABLED: Final = False
DEFAULT_SOLVER_FLEX_SIGNALS_ENABLED: Final = False
# nimbus issue #696, Stage 2: opts the real production solve into the
# new primary/secondary objective architecture (solver/lp.py's
# CalibratedOptions) for the four existing tie-break mechanisms
# (proximal_weight, smoothness_weight, adequacy_earliness_budget_kw,
# battery_charge_earliness_budget_kw) -- see network.py's own
# build_plan() docstring on `solve_options` for the full mechanism. A MIP
# no longer falls back to the hand-tuned magnitudes (nimbus #702): its
# binaries are settled on the primary objective alone, then pinned, and the
# residual LP runs the same calibrated logic (solver/lp.py's solve()).
# Default TRUE, unlike every other Solver switch above -- the
# household's own explicit, repeated instruction was to make this the
# real, live default now, not an opt-in a household has to discover and
# enable themselves. Still a real, live, dashboard-editable escape
# hatch (matching this project's own established "every new solver
# mechanism gets a switch, not a silent hardcoded flip" convention) --
# a household can flip this off without a code deploy if the new
# architecture ever needs rolling back on their own live install.
CONF_SOLVER_CALIBRATED_OBJECTIVE_ENABLED: Final = "solver_calibrated_objective_enabled"
DEFAULT_SOLVER_CALIBRATED_OBJECTIVE_ENABLED: Final = True
# Household, 20 Dec 2026: a retailer may show its forecast for the interval
# as the current price for its first seconds (LocalVolts: a `Fcst` row, then
# the firm `Exp` row 12-36 s in; in daylight the forecast ran 1-5 c cheaper,
# so the plan started grid charges that stopped when the firm price came).
# The guard (default on, no delay) judges a grid-charge START on the dearer
# of that forecast and the last firm price. The wait (default off) starts no
# grid charge until the price is firm, unless the price is below 0. Neither
# touches a charge already running, a discharge, a P2P block or a spike.
# Entities: switch.nimbus_solver_charge_start_firm_guard_enabled and
# switch.nimbus_solver_charge_start_wait_firm_enabled.
CONF_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED: Final = (
    "solver_charge_start_firm_guard_enabled"
)
DEFAULT_SOLVER_CHARGE_START_FIRM_GUARD_ENABLED: Final = True
CONF_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED: Final = (
    "solver_charge_start_wait_firm_enabled"
)
DEFAULT_SOLVER_CHARGE_START_WAIT_FIRM_ENABLED: Final = False
# nimbus issue #1259: the PV forecast step between solar_kw[0] (the live-
# measured anchor) and solar_kw[1] (the first genuine forecast period).
# The issue proposed blending the anchor forward over the first few
# periods; that proposal was tested against the one real event on record
# and REJECTED -- every decay shape considered would have made that event
# 2.8x to 6.9x WORSE, because the anchor was the stale number and the
# forecast was correctly anticipating a real cloud-clearing ramp. Mark
# Purcell's own decision on the issue, verbatim: "don't build mechanism
# 1... Leaving open as a measurement task rather than an implementation
# one, unless a second real event shows a different shape."
#
# This switch enables THAT measurement, and nothing else. When on, each
# solve records the index-0-vs-index-1 pair whenever they disagree
# materially, then grades both against what the real solar sensor
# actually did at index 1's own timestamp -- so the open question ("how
# often do they disagree, and when they do, which one is closer?") gets
# answered from many events rather than from the one screenshot that
# opened the issue.
#
# Default False, for two separate reasons, both real:
#   1. It can never change a plan -- it only reads history and publishes
#      a diagnostic -- but it DOES add a recorder-history fetch per
#      resolved event, and this project has a documented, measured
#      solve-time incident from exactly that class of ambient cost
#      (flex signals: median solve 1.16s -> 10.3s, and a 145s cycle
#      against a 60s tick). An opt-in measurement must not levy that on
#      an install that never asked for it.
#   2. A measurement whose whole purpose is to settle an open design
#      question should be turned on deliberately, on the installs whose
#      data is wanted, and turned off again once it is answered.
CONF_SOLVER_NOWCAST_MEASUREMENT_ENABLED: Final = "solver_nowcast_measurement_enabled"
DEFAULT_SOLVER_NOWCAST_MEASUREMENT_ENABLED: Final = False

# nimbus issue #1357: does the EPR/regret scorer's perfect-foresight oracle get
# to RE-TIME the day's Controllable Loads, or must it serve them exactly when
# they actually ran?
#
# Off by default, and the default is the whole point rather than caution. This
# moves published EPR and regret on any install with a configured Controllable
# Load, and #768's own thread records that the DIRECTION is not determinable
# from the code: an AdequacyLoadConfig adds both the freedom to re-time and the
# obligation to deliver, and those push opposite ways. A household needs to be
# able to run the same days with it on and off and compare the two EPR series,
# which is impossible if the first release it appears in simply changes the
# number.
#
# Structurally inert where there are no Controllable Loads (the reference
# household reads n_controllable_loads=0), so turning it on there changes
# nothing at all -- which is also why it cannot be validated there.
CONF_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED: Final = (
    "solver_score_controllable_loads_enabled"
)
DEFAULT_SOLVER_SCORE_CONTROLLABLE_LOADS_ENABLED: Final = False
# nimbus #1786 (Mark Purcell): the consolidated price forecast always runs and
# is published in shadow. This switch, off by default, makes it LIVE: the
# consolidated import/export replace the scheduling prices for every future
# period (never the current settled block). Off by default because it changes
# the plan; adoption follows measured least error, per Mark on #1786.
CONF_SOLVER_PRICE_CONSOLIDATION_LIVE: Final = "solver_price_consolidation_live"
DEFAULT_SOLVER_PRICE_CONSOLIDATION_LIVE: Final = False
# Household, 27 Dec 2026: learned prices (solver_inputs/price_learning.py).
# Live: the plan uses them by itself once this home's own days have proved them,
# stops when they earn nothing, and starts again when they are proved again.
CONF_SOLVER_PRICE_LEARNING_LIVE: Final = "solver_price_learning_live"
DEFAULT_SOLVER_PRICE_LEARNING_LIVE: Final = False
# Off: nothing is learned or tested, and no plan uses it.
CONF_SOLVER_PRICE_LEARNING_ENABLED: Final = "solver_price_learning_enabled"
DEFAULT_SOLVER_PRICE_LEARNING_ENABLED: Final = True
# The days the proof is drawn from.
CONF_SOLVER_PRICE_LEARNING_DAYS: Final = "solver_price_learning_days"
DEFAULT_SOLVER_PRICE_LEARNING_DAYS: Final = 14
# nimbus #1797: two-stage stochastic dispatch (solar p10/p50/p90) in the main
# solve. Off by default: the deterministic plan drives dispatch and the
# stochastic solve runs in shadow, publishing only its `stochastic` summary.
# On, the stochastic plan drives dispatch, falling back to the deterministic
# plan for any cycle where it fails or is too slow. Off by default because it
# changes dispatch; adopt it on days of shadow evidence, not on the model.
CONF_SOLVER_STOCHASTIC_DISPATCH: Final = "solver_stochastic_dispatch"
DEFAULT_SOLVER_STOCHASTIC_DISPATCH: Final = False
# nimbus #1797: the stochastic solve's tuning, each a dashboard number
# (no hardcoded values). Commit window: how long the decision now must
# hold across every solar day before the plan may react (the solar
# forecasts update on a 30-minute grid). Low/high day weight: the weight
# of each of the low and high solar days; the middle day gets the rest
# (0.3 / 0.4 / 0.3, Swanson's rule, by default). Drive time limit: the
# whole stochastic solve's budget when it drives; over it, that cycle uses
# the main plan. Check every: how often the shadow solve runs.
CONF_SOLVER_STOCHASTIC_STAGE1_MINUTES: Final = "solver_stochastic_stage1_minutes"
DEFAULT_SOLVER_STOCHASTIC_STAGE1_MINUTES: Final = 30.0
CONF_SOLVER_STOCHASTIC_TAIL_WEIGHT: Final = "solver_stochastic_tail_weight"
DEFAULT_SOLVER_STOCHASTIC_TAIL_WEIGHT: Final = 0.3
CONF_SOLVER_STOCHASTIC_DRIVE_BUDGET_SECONDS: Final = (
    "solver_stochastic_drive_budget_seconds"
)
DEFAULT_SOLVER_STOCHASTIC_DRIVE_BUDGET_SECONDS: Final = 10.0
CONF_SOLVER_STOCHASTIC_SHADOW_INTERVAL_MINUTES: Final = (
    "solver_stochastic_shadow_interval_minutes"
)
DEFAULT_SOLVER_STOCHASTIC_SHADOW_INTERVAL_MINUTES: Final = 5.0
CONF_SOLVER_LOAD_FORECAST_SENSOR: Final = "solver_load_forecast_sensor"
# Optional, more granular alternative to the single sensor above (2026-08-23,
# real bug found live: solver_writer.py used to hardcode a Python list of
# ONE household's own 18 circuit-breaker forecast entities, non-empty on
# every install, which made the config-flow-driven single-sensor fallback
# above permanently unreachable dead code for anyone else -- see nimbus
# repo issue #56, reported and precisely diagnosed by an independent
# installer). Multi-entity selector, genuinely empty by default -- when
# blank, the writer sums nothing here and falls through to
# CONF_SOLVER_LOAD_FORECAST_SENSOR above, exactly the portable, config-
# driven behaviour that field was always meant to provide. A household
# that wants per-circuit summation (this project's own reference install
# included) fills this in explicitly through the wizard; nobody else pays
# for that sophistication by default.
CONF_SOLVER_LOAD_FORECAST_ENTITIES: Final = "solver_load_forecast_entities"
# Same real bug class, same issue #56: a single hardcoded cross-check
# sensor name (this project's own sensor.cb_total_combined_power_adjusted_kw)
# silently produced a permanently-null whole_house_cross_check_now_kw
# attribute on every other install. Genuinely optional -- None/blank is a
# clean no-op (the cross-check simply doesn't run), not a degraded mode.
CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR: Final = (
    "solver_whole_house_cross_check_sensor"
)
# Built-in EPR/regret/tracking quality scoring (2026-08-25, direct ask:
# "it should be a part of the suite to monitor epr and trend and
# regret... nimbus should have it built in" -- previously only available
# via a real-world reference script, docs/real-world-integration/files/
# nimbus_solver_quality_writer.py, hardcoded to one household's own
# LocalVolts/Sungrow/Modbus stack). These two REAL MEASURED sensors are
# what compute_daily_quality_report() (solver_writer.py) needs to score
# yesterday's actual dispatch against a perfect-foresight oracle --
# genuinely different from every *_FORECAST_SENSOR field above (those
# feed the forward-looking plan; these feed a backward-looking score
# against what already, provably happened). Both optional: blank is a
# clean no-op (no quality score published, same "not yet configured"
# state the dashboard card already handles), not a degraded mode --
# matches CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR's own convention
# exactly, including reusing THAT field for the real load side (no new
# field needed there -- it's already a real measured sensor, not a
# forecast, whenever it's configured).
CONF_SOLVER_SOLAR_POWER_SENSOR: Final = "solver_solar_power_sensor"
CONF_SOLVER_BATTERY_POWER_SENSOR: Final = "solver_battery_power_sensor"
# Real, confirmed-live bug found by Mark Purcell (issue #299, 2026-08-31):
# compute_daily_quality_report() treats CONF_SOLVER_BATTERY_POWER_SENSOR's
# raw history as already following this project's own established sign
# convention (positive = discharge, negative = charge -- matches this
# household's own sensor.logger_battery_power) with NO way to say
# otherwise. A SigEnergy plant's own sensor.sigen_plant_battery_power uses
# the OPPOSITE convention (positive = charge). Confirmed live on Mark's
# install: while genuinely discharging 2kW, the sensor read -0.008kW.
# Every charge event was silently booked as a discharge and vice versa,
# producing EPR = -137.47% (structurally invalid -- EPR is bounded to
# [0%, ~100%+] since j_ach can never beat a perfect-foresight oracle
# scored under the correct sign).
#
# Fixed per Mark's own "Option A" (a config-flow flag, not silent
# auto-detection -- "silent-fixing conventions in prod is a code-smell",
# his words, correct). False (the default) reproduces the ORIGINAL,
# undocumented assumption byte-for-byte on every existing install --
# this project's own reference household's sensor already matches that
# convention, so nothing changes for it. True inverts the sign before any
# charge/discharge split happens, for households (like Mark's SigEnergy
# one) whose own hardware reports the opposite way.
CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE: Final = (
    "solver_battery_power_positive_is_charge"
)
# Optional retailer-specific settlement hook -- the one piece of the
# reference script that genuinely CAN'T be made retailer-agnostic by
# reading recorder history alone (a real bonus/P2P settlement amount is
# only ever known to the retailer's own API, days can't be re-solved to
# discover it). Retailer-agnostic in SHAPE, not tied to LocalVolts by
# name: any entity publishing `attributes.history: {"YYYY-MM-DD":
# {"export_cost": <$>, "export_volume": <kWh>}}` works -- LocalVolts'
# own sensor.lv_v2_p2p_confirmed_history already happens to publish
# exactly this shape (a real adapter for a different retailer would
# publish the same shape from its own settlement API). Blank (the
# default): compute_daily_quality_report() prices export at the plain
# configured export price only, no bonus term -- an honest, real EPR
# for any install with no bonus/P2P program at all, just a less precise
# one for a household that DOES have one but hasn't wired this field in.
CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR: Final = (
    "solver_p2p_settlement_history_sensor"
)
# Real hardcoded-foreign-entity audit (2026-09-02, Mark Purcell's real
# "online Claude" handoff report, direct household escalation: "STANDING
# DIRECTIVE WAS AND STILL IS: NO HARD WIRED NIMBUS PARTS... NO LOCAL
# ENTITIES NAMED IN CODE"). main()'s own has_localvolts branch hardcoded
# `sensor.localvolts_price_forecast` as BOTH the feature-detection check
# AND the read source for a real, richer per-5-minute price forecast
# array -- silently unreachable for every install without that exact
# LocalVolts entity, regardless of whether their own retailer/market
# integration publishes an equivalent forecast-array sensor under a
# different name. Retailer-agnostic in SHAPE, not tied to LocalVolts by
# name: any entity whose own `attributes.forecast` is a list of
# `{time, costsflexup, earningsflexup}`-shaped points works -- see
# resample_price_with_extrapolation()'s own docstring for the exact
# shape this reads. Blank (the default): falls straight through to the
# already-existing generic branch (CONF_SOLVER_IMPORT_PRICE_SENSOR/
# CONF_SOLVER_EXPORT_PRICE_SENSOR's own forecast-attribute-or-flat
# behaviour) -- a clean no-op, not a degraded mode, same convention as
# every other optional field in this file.
CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR: Final = "solver_price_forecast_array_sensor"
# Same audit, same real bug class: fetch_aemo_forecast() hardcoded
# `sensor.nem_pd7day_qld1_nem_spot_price_forecast` -- Australian-
# NEM-region-specific by NATURE (a genuinely real, honest, disclosed
# limitation with no portable equivalent for a non-NEM market yet -- see
# fetch_aemo_forecast()'s own docstring), but hardcoded to one specific
# STATE'S region (QLD1) even within the NEM, which a household in NSW/
# VIC/SA/TAS running the same purcell-lab/nem_pd7day integration for
# their OWN region could never reach. Blank (the default): returns []
# (fetch_aemo_forecast()'s own already-existing "unavailable" fallback)
# -- the AEMO-anchored far-horizon extrapolation simply doesn't run,
# same graceful degradation every other optional Solver input already
# has, not a new failure mode.
CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR: Final = (
    "solver_regional_spot_forecast_sensor"
)
# nimbus #2190 (Mark Purcell, 31 Oct 2026): an optional AEMO NEM Data
# forecast sensor (`start_time` / `end_time` / `price` rows: AEMO's own
# 30-minute predispatch, refreshed every 30 min). Where it covers, it is the
# wholesale behind the "retail from RRP" price source; the regional forecast
# above (PD7DAY, `calibrated`) takes over past its last row. Blank: the
# regional forecast alone, as before.
CONF_SOLVER_AEMO_FORECAST_SENSOR: Final = "solver_aemo_forecast_sensor"
# Same audit, a different sensor from the forecast one above: a real,
# live/historical wholesale spot-price sensor (this household's own is
# `sensor.aemo_nem_qld1_current_5min_period_price`, a DIFFERENT AEMO
# integration from purcell-lab/nem_pd7day, from the older, separately-
# documented `aemo_nem`/HA_AemoNemData integration -- same "one specific
# region's entity name" hardcoding, same fix. Used to build a real
# (retail-markup vs wholesale) offset from RECORDED history, not a
# forward forecast -- genuinely a different consumer from
# CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR, not a duplicate field.
# Blank (the default): compute_5min_offset()'s own existing "either
# side's history unavailable" fallback (an empty dict, caller falls
# back further) -- same graceful no-op as every other optional field.
CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR: Final = (
    "solver_regional_spot_current_price_sensor"
)
# nimbus #1786 (Mark): a site's spot price is the regional RRP x MLF x DLF.
# The two codes that identify the factors -- the transmission node (TNI) and
# the distribution loss factor code -- are read from these sensors (LV v2
# 2.13.0 exposes both, disabled by default), and their values come from
# AEMO's published tables (`solver_inputs/loss_factors.py`), never fitted.
# Blank (the default): no factor is known and the AEMO-based price source
# stays as it was, wholesale plus the learned offset.
CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR: Final = "solver_loss_factor_tni_sensor"
# nimbus #2133: the site's postcode, a one-time setting for the flex
# telemetry record's `region` and `postcode_prefix` when no single Companion
# App geocoded-location sensor gives them (sensor_discovery). Optional.
CONF_SITE_POSTCODE: Final = "site_postcode"
CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR: Final = "solver_loss_factor_dlf_code_sensor"
# Same audit, a third and last real gap: resample_real_p2p_rate()
# hardcoded `sensor.localvolts_p2p_forecast` -- a genuinely different
# CONCEPT from CONF_SOLVER_PRICE_FORECAST_ARRAY_SENSOR above (that one
# is a general retail price forecast; this one is real, live PER-
# INTERVAL P2P-MATCHING data -- matchedCost/volume/proportionP2P per
# point, the empirical rate a community-trading/peer-export program
# actually paid for each already-elapsed-or-upcoming interval, not a
# plain buy/sell price). Retailer-agnostic in shape: any entity whose
# own `attributes.forecast` is a list of `{time, matchedCost, volume,
# proportionP2P}`-shaped points works -- see resample_real_p2p_rate()'s
# own docstring for the exact formula this reads it with. Blank (the
# default): that function's own existing "missing/malformed source"
# fallback -- a flat 0.0 array, never a crash, same as every other
# optional field in this file. A household with no P2P/community-
# trading program at all (the vast majority of installs) leaves this
# blank forever, same as CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR.
CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR: Final = (
    "solver_p2p_matched_rate_forecast_sensor"
)
# nimbus #1537 item 3: an optional SECOND matched-rate source. TRANSITIONAL:
# a legacy binding for one Grid pricing role (the P2P matched rate), kept
# until the provider profile (#1574 / PR #1585) carries both of LocalVolts
# v2's projections of that rate itself; migrate it there, do not build on
# it. Never required, never part of the Basic setup, and it never creates a
# commitment or changes P2P volume -- the blocks and settlement history are
# unchanged by it.
#
# Either field may hold either row shape (the raw triple above, or
# `{time, value}` rows with a per-kWh unit and a known interval), detected
# from the rows, never the entity name. Conflict and expiry rules (Mark
# Purcell's review of PR #1592): per interval, of the sources that ANSWER it
# (an explicit no-match or a rate, $0 included), the newest snapshot decides;
# a source older than solver_writer.P2P_RATE_SOURCE_MAX_AGE answers nothing.
# See solver_writer._resolve_p2p_observations. Blank (the default): the
# single-source behaviour, unchanged.
CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2: Final = (
    "solver_p2p_matched_rate_forecast_sensor_2"
)
# nimbus #1786 (Mark Purcell): price sources recorded for comparison only.
# The decision-input capture stores each one's forecast series with every
# horizon record, so a consolidation rule can be scored against them later.
# The solve never reads this field: a source listed here changes no price,
# no plan and no dispatch. Read from the config entry's own options, not
# the solver-config bridge sensor, so an install whose bridge entity is
# written by another install still records its own list. Empty (the
# default): only the sources the Solver uses are recorded, as before.
CONF_SOLVER_PRICE_COMPARISON_SENSORS: Final = "solver_price_comparison_sensors"
# Real forward temperature/humidity mirror for the dashboard's own
# Forecaster chart (2026-08-25) -- points at a weather.* entity (Nimbus
# calls weather.get_forecasts for you) or a sensor.* whose own 'forecast'
# attribute already carries datetime/temperature[/humidity] entries,
# same two accepted shapes as CONF_TEMPERATURE_FORECAST_SENSOR. A
# SEPARATE field, not a reuse of that Forecaster-level one, deliberately:
# fetch_solver_config() (this file's only real consumer) reads config
# EXCLUSIVELY through sensor.nimbus_solver_config's own attributes, which
# only ever expose Solver-specific fields -- keeping this Solver-scoped
# avoids reaching across into the Forecaster's own settings surface. A
# real household is free to point both fields at the same entity. Blank
# (the default): no mirror published, a clean no-op -- never a hardcoded
# entity_id guess (an earlier version of this field's own driver
# function DID hardcode a weather.pirateweather/weather.home preference
# order, caught and corrected the same day: "make sure whatever u do
# nothing is hard wired it is all template wizard").
CONF_SOLVER_WEATHER_FORECAST_SENSOR: Final = "solver_weather_forecast_sensor"
# Real, PORTABILITY BUG found and fixed live (nimbus repo issue #100,
# Mark Purcell -- an independent installer's own health-check, findings
# 1 & 2): the multi-circuit summing path (sum_load_forecasts()) used to
# unconditionally add a bare, hardcoded module-level constant --
# INVERTER_SELF_CONSUMPTION_KW = 0.215 -- to every load total and every
# load confidence band, on EVERY install, regardless of whether that
# household's own hardware has any such bias at all, let alone one of
# exactly 215W. That constant's own original comment (still true, and
# still the right value -- for ONE specific household) explains where
# it came from: "the Sungrow logger's own internal accounting draws a
# constant real ~215W nothing on the Zigbee CB network can ever see."
# Real, specific, and completely inapplicable to anyone with different
# hardware -- exactly the class of thing this whole config-flow
# refactor (2026-08-20 onward) exists to eliminate.
#
# Concretely, this is what produced BOTH of Mark's own findings from a
# single mechanism: (1) his lower-band values sitting dead flat at
# 0.215 for 362/363 points -- his own source's real lower/upper keys
# resample to ~0 whenever unset, the household-specific constant was
# then unconditionally added on top, and the defensive upper-clamp
# (`max(total_upper_kw[i], total_kw[i])`) hid the same addition on the
# upper side once the real point value grew past it; (2) a genuinely
# wrong, if small (215W), bias baked into every OTHER install's own
# load total and band width, silently, with zero way to turn it off or
# even see it was being added at all before this field existed.
#
# 0.0 (the default) is a genuine no-op -- an install that's never set
# this returns exactly the sum of its own configured circuits, nothing
# added. This project's own reference household needs to
# set this to 0.215 ONCE, manually, on its own dashboard after this
# field first ships -- there is nothing in entry.options for a
# brand-new field to seed itself from, so even the household whose real
# hardware this constant was originally measured against starts at 0.0
# too, same as everyone else, until set.
CONF_SOLVER_INVERTER_SELF_CONSUMPTION_KW: Final = "solver_inverter_self_consumption_kw"
DEFAULT_SOLVER_INVERTER_SELF_CONSUMPTION_KW: Final = 0.0
# Economic POLICY, not hardware -- how cautious the solver should be
# about cycling the battery. Real, non-obvious history worth remembering
# if these are ever misconfigured: a household running this same solver
# design found that a zero-friction (both costs at $0, 100% efficiency)
# battery is mathematically a free wash-trade machine -- the LP can
# simultaneously charge AND discharge at zero net cost, producing rapid,
# meaningless oscillation. elements.py's own DegenerateConfigError guards
# against exactly this (strict 0<efficiency<1 required) -- these three
# fields are the other half of that same protection, and should never be
# left at zero/100% together.
CONF_SOLVER_CHARGE_COST: Final = "solver_charge_cost"
CONF_SOLVER_DISCHARGE_COST: Final = "solver_discharge_cost"
CONF_SOLVER_SALVAGE_VALUE: Final = "solver_salvage_value"
# nimbus issue #348 (Mark Purcell, codebase review): these used to be
# plain module-level constants in solver_writer.py (FIXED_DAILY_CHARGES,
# SELF_CONSUME_HOURS_AFTER_MIDNIGHT_CLOSE) -- silently applied to every
# install with zero visibility or way to change them, regardless of
# that install's own real retailer/tariff or P2P program shape. Real
# wizard fields now. The fixed charge defaults to this repo's own reference
# household's 1.95. The self-consume hours default to 0 (no restriction,
# household 19 Oct 2026, promised on #1700): after midnight the plan is
# free to charge or discharge, and the battery reserve is what stops it
# selling cheaply. An install that stored its own value keeps it.
CONF_SOLVER_FIXED_DAILY_CHARGE: Final = "solver_fixed_daily_charge"
CONF_SOLVER_POST_WINDOW_SELF_CONSUME_HOURS: Final = (
    "solver_post_window_self_consume_hours"
)
# Real economic cycle-wear cost (2026-08-22, Track B2). $/kWh, applied
# per kWh of THROUGHPUT in EITHER direction (charge OR discharge) --
# see BatteryConfig's own degradation_cost_per_kwh docstring (solver/
# elements.py) for the full "why separate from charge_cost/
# discharge_cost" reasoning and the real "(replacement cost) / (2 *
# capacity * rated EFC)" derivation. 0.0 (the default) is a genuine
# no-op -- byte-identical to every scenario built before this field
# existed.
CONF_SOLVER_DEGRADATION_COST_PER_KWH: Final = "solver_degradation_cost_per_kwh"
DEFAULT_SOLVER_DEGRADATION_COST_PER_KWH: Final = 0.0
# Optional, P2P-specific -- only relevant to an installer with a peer-to-
# peer energy trading platform (e.g. LocalVolts in Australia). Left blank
# (0) for anyone without one; the Solver simply never sees any bonus-
# priced export opportunity in that case.
CONF_SOLVER_P2P_BONUS_PRICE: Final = "solver_p2p_bonus_price"
CONF_SOLVER_P2P_BONUS_VOLUME_KWH: Final = "solver_p2p_bonus_volume_kwh"

# P2P fixed-rate delivery blocks (2026-08-21) -- distinct from the bonus
# price/volume pair above. The bonus pair is an ECONOMIC INCENTIVE (extra
# $/kWh up to a daily cap) that the LP is still free to decide WHEN to
# claim. These blocks are a HARD CONSTRAINT: a real P2P trading platform
# is a pre-committed delivery arrangement, not a price-taking market --
# chasing the momentary best price within the window breaks the actual
# deal (see GridConfig.fixed_export_kw's own docstring, solver/elements.py,
# for the full real-world finding this was built from). Up to 3 fixed,
# independent, optional blocks -- each is (rate_kw, start_hour, end_hour);
# rate_kw <= 0 is the "this block isn't configured" signal (a $0 fixed
# rate is meaningless, so no separate enable/disable flag is needed). A
# fresh install with no P2P platform at all leaves every block at its
# default (off) -- zero behaviour change, the LP decides export freely.
CONF_SOLVER_P2P_BLOCK_1_RATE_KW: Final = "solver_p2p_block_1_rate_kw"
CONF_SOLVER_P2P_BLOCK_1_START_HOUR: Final = "solver_p2p_block_1_start_hour"
CONF_SOLVER_P2P_BLOCK_1_END_HOUR: Final = "solver_p2p_block_1_end_hour"
CONF_SOLVER_P2P_BLOCK_2_RATE_KW: Final = "solver_p2p_block_2_rate_kw"
CONF_SOLVER_P2P_BLOCK_2_START_HOUR: Final = "solver_p2p_block_2_start_hour"
CONF_SOLVER_P2P_BLOCK_2_END_HOUR: Final = "solver_p2p_block_2_end_hour"
CONF_SOLVER_P2P_BLOCK_3_RATE_KW: Final = "solver_p2p_block_3_rate_kw"
CONF_SOLVER_P2P_BLOCK_3_START_HOUR: Final = "solver_p2p_block_3_start_hour"
CONF_SOLVER_P2P_BLOCK_3_END_HOUR: Final = "solver_p2p_block_3_end_hour"
# nimbus issue #565: real, live household observation -- the periodic
# solve is deliberately phase-locked ~30s after the real NEM 5-minute
# boundary (#244), but a P2P block's own rate is a fixed, pre-configured
# $/kWh value with no live-price dependency at all, so there's no real
# reason the block's own START needs to wait for the literal hour
# boundary. Shared across all 3 blocks (this household's own real usage
# is one active block at a time, and shaving dispatch lag is a systemic
# concern, not a per-block one) -- shifts every configured block's own
# effective start minute earlier by this many minutes. 0 (default) is a
# complete no-op. See fetch_p2p_fixed_export_kw()'s own docstring
# (solver_writer.py) for the exact minute-granularity mechanism.
CONF_SOLVER_P2P_BLOCK_LEAD_TIME_MINUTES: Final = "solver_p2p_block_lead_time_minutes"
# Household, 24-25 Nov 2026: a steady kW added to the discharge setpoint while
# the plan exports, for an inverter that delivers a steady amount less at the
# grid meter than asked (measured ~0.35-0.4 kW at 14 and 10.5 kW). Read by the
# battery dispatch blueprint (and a household's own dispatch automation); no
# meter feedback, so it cannot hunt (Mark Purcell, #2621). 0 = no change.
CONF_SOLVER_P2P_EXPORT_BIAS_KW: Final = "solver_p2p_export_bias_kw"
# nimbus issue #567: a real household ask, live -- "is there a way to
# receive a signal spike alert and instigate max discharge?" Deliberately
# NOT built around any one retailer's own named alert product (this
# household uses LocalVolts, which has no dedicated spike entity at all;
# per the project's own standing no-hardcoding rule every entity/
# retailer/value must be a config-flow wizard field). Two independent,
# optional trigger mechanisms, per the household's own live design
# refinement (see the issue's own comment thread):
#   - CONF_SOLVER_PRICE_SPIKE_THRESHOLD ($/kWh, number.py, default 0.0 =
#     off): the PRIMARY mechanism -- compared directly against the
#     household's own already-configured live import price, no external
#     integration required at all.
#   - CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY (optional binary_sensor,
#     wizard-only entity pointer): an ADDITIONAL/alternative trigger for
#     a household that DOES have a real named alert product (e.g.
#     Amber's own Spike). Either condition being true counts as "a spike
#     is happening" -- see solver_writer.py's own spike-detection logic.
# Neither alone does anything without the household also explicitly
# arming CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED (switch.py) -- human
# stays in the loop for the actual discharge decision, matching the
# project's own "visibility + one deliberate action, not a silent
# automatic override" caution elsewhere. CONF_SOLVER_PRICE_SPIKE_
# DISCHARGE_KW (number.py, a real live-editable slider, not a binary
# max/off) is the rate the household wants while armed+active -- the
# household's own real point: "during spikes... the long dragging
# ones it's always best to control the output cos u could sell too
# fast," so instant full-power dump isn't the right default control
# surface for a real, possibly multi-hour spike event.
CONF_SOLVER_PRICE_SPIKE_THRESHOLD: Final = "solver_price_spike_threshold"
DEFAULT_SOLVER_PRICE_SPIKE_THRESHOLD: Final = 0.0
# nimbus issue #1654: a soft battery reserve. The bottom `reserve` percent of
# capacity is sold only when the price beats `release price` ($/kWh). Both 0
# (the default) = off, plans unchanged.
CONF_SOLVER_BATTERY_RESERVE_PERCENT: Final = "solver_battery_reserve_percent"
DEFAULT_SOLVER_BATTERY_RESERVE_PERCENT: Final = 0.0
CONF_SOLVER_BATTERY_RESERVE_RELEASE_PRICE: Final = (
    "solver_battery_reserve_release_price"
)
DEFAULT_SOLVER_BATTERY_RESERVE_RELEASE_PRICE: Final = 0.0
# Mark Purcell, 27 Dec 2026: what each kWh the battery is under its reserve
# costs the plan for each hour it stays there, so a short dip for a price
# spike is cheap and a long one isn't. Works with or without a release price,
# and brings a battery that starts under the reserve back. 0 = off.
CONF_SOLVER_BATTERY_RESERVE_HOURLY_COST: Final = "solver_battery_reserve_hourly_cost"
DEFAULT_SOLVER_BATTERY_RESERVE_HOURLY_COST: Final = 0.0
# nimbus issue #2651 (Mark Purcell): the overnight need. Through each night
# the battery keeps the forecast house load until solar next covers the
# house, plus `contingency` percent of capacity; selling below that costs
# `premium` ($/kWh) in the plan. Premium 0 (the default) = off, plans
# unchanged, and the flat reserve above works as before either way.
CONF_SOLVER_BATTERY_NEED_PREMIUM: Final = "solver_battery_need_premium"
DEFAULT_SOLVER_BATTERY_NEED_PREMIUM: Final = 0.0
CONF_SOLVER_BATTERY_NEED_CONTINGENCY_PERCENT: Final = (
    "solver_battery_need_contingency_percent"
)
DEFAULT_SOLVER_BATTERY_NEED_CONTINGENCY_PERCENT: Final = 0.0
# Household, 20 Oct 2026: "Don't sell below" ($/kWh). Below this export price
# an exported kWh is worth next to nothing to the plan, so energy that could
# go into the battery is stored instead of sold cheaply; a full battery still
# exports, and at or above it the plan decides on price as before. Not a hard
# override ("it should not be authoritarian overrides... but should stop it
# from selling cheap"). It also stops the direction-change margin from
# holding the battery idle while period 0 exports below it. 0 (the default)
# = off, plans unchanged. See solver/elements.py's GridConfig.
CONF_SOLVER_EXPORT_FLOOR_PRICE: Final = "solver_export_floor_price"
DEFAULT_SOLVER_EXPORT_FLOOR_PRICE: Final = 0.0
# nimbus #2228 (household, 3 Nov 2026: "it is making no economical sense"):
# a cost on each kWh the battery sends to the grid, and only that. Discharge
# Cost prices every discharged kWh, so raising it to stop selling against a
# low forecast (#1749) also stopped the battery covering the house. 0 = off.
CONF_SOLVER_BATTERY_SELL_MARGIN: Final = "solver_battery_sell_margin"
DEFAULT_SOLVER_BATTERY_SELL_MARGIN: Final = 0.0
# The Mode Change Minimum Gain (solver_plan.period0_mode_gate): entering
# Hold, Import or Export from a passive mode in period 0 costs the plan this
# much ($ per change), so it happens only when it earns at least that over as
# long as the new mode would last (up to 15 minutes). A return to
# Self-Consume, and leaving Import or Export, are never held back. 18 Oct
# 05:25-06:56 the plan flipped between discharge and hold for fractions of a
# cent at the reserve floor, and the inverter got 26 mode commands. 0 = off.
# (The key keeps its first name, from nimbus issue #1654's keep rule.)
CONF_SOLVER_PERIOD0_HYSTERESIS: Final = "solver_period0_hysteresis"
DEFAULT_SOLVER_PERIOD0_HYSTERESIS: Final = 0.01
# Household, 12 Oct 2026: a battery cannot take full charge power near full
# (the CC->CV taper). From `taper start` percent SoC the plan's charge ceiling
# falls in a straight line to `power at full` percent of max charge at 100%.
# Defaults from the reference household's measured charging, 9-11 Oct:
# ~24 kW at 92-96%, 14 at 97.5%, 10 at 98.5%, 6 at 99.5% on a 40 kW battery.
# Taper start 100 = off (charge at max right up to max SoC).
CONF_SOLVER_CHARGE_TAPER_START_PERCENT: Final = "solver_charge_taper_start_percent"
DEFAULT_SOLVER_CHARGE_TAPER_START_PERCENT: Final = 90.0
CONF_SOLVER_CHARGE_POWER_AT_FULL_PERCENT: Final = "solver_charge_power_at_full_percent"
DEFAULT_SOLVER_CHARGE_POWER_AT_FULL_PERCENT: Final = 10.0
# nimbus #1654: the hours of day (local time) the reserve applies in. Start ==
# end (the default 0 / 0) = all day, the original behaviour. Start > end wraps
# midnight (22 -> 5.5 = 22:00-05:30). Outside the window the reserve is
# released, so a pre-dawn reserve can be sold before the morning price drop.
CONF_SOLVER_BATTERY_RESERVE_START_HOUR: Final = "solver_battery_reserve_start_hour"
DEFAULT_SOLVER_BATTERY_RESERVE_START_HOUR: Final = 0.0
CONF_SOLVER_BATTERY_RESERVE_END_HOUR: Final = "solver_battery_reserve_end_hour"
DEFAULT_SOLVER_BATTERY_RESERVE_END_HOUR: Final = 0.0
# Household, 14 Oct 2026: "charge by" -- the battery holds at least
# `charge_by_percent` of capacity by `charge_by_hour` (local time) every day
# of the plan. Without it the plan kept the cheap pre-block charge "for
# later" on every 15 s re-plan and never started it (14 Oct, 10:00-15:00).
# 0 % (the default) = off, plans unchanged.
CONF_SOLVER_CHARGE_BY_HOUR: Final = "solver_charge_by_hour"
DEFAULT_SOLVER_CHARGE_BY_HOUR: Final = 16.0
CONF_SOLVER_CHARGE_BY_PERCENT: Final = "solver_charge_by_percent"
DEFAULT_SOLVER_CHARGE_BY_PERCENT: Final = 0.0
# nimbus issue #1784 (Mark Purcell): the solar "running low" gate. While
# measured PV (30-minute mean of solver_solar_power_sensor, from the
# recorder) runs below ON % of Solcast's p50 reference -- the lower of the
# current half-hour's p50 and the one 30 minutes earlier -- the rest of
# TODAY plans on Solcast p10. Off again above OFF %. Judged only while both
# p50s are at least MIN kW; MIN 0 = off. Mark's defaults: 2 kW, 70 %, 90 %.
# Mirrored as literals in solver_inputs/solar_running_low.py (HA-free).
CONF_SOLVER_SOLAR_RUNNING_LOW_MIN_P50_KW: Final = "solver_solar_running_low_min_p50_kw"
DEFAULT_SOLVER_SOLAR_RUNNING_LOW_MIN_P50_KW: Final = 2.0
CONF_SOLVER_SOLAR_RUNNING_LOW_ON_PERCENT: Final = "solver_solar_running_low_on_percent"
DEFAULT_SOLVER_SOLAR_RUNNING_LOW_ON_PERCENT: Final = 70.0
CONF_SOLVER_SOLAR_RUNNING_LOW_OFF_PERCENT: Final = (
    "solver_solar_running_low_off_percent"
)
DEFAULT_SOLVER_SOLAR_RUNNING_LOW_OFF_PERCENT: Final = 90.0
# Minutes every judged reading must stay below ON % before the gate turns
# on; 0 = on at the first low reading. Measured, 16 Oct 2026: a late start
# tripped the bare gate for 17 minutes; 10 minutes of confirmation does not.
CONF_SOLVER_SOLAR_RUNNING_LOW_CONFIRM_MINUTES: Final = (
    "solver_solar_running_low_confirm_minutes"
)
DEFAULT_SOLVER_SOLAR_RUNNING_LOW_CONFIRM_MINUTES: Final = 10.0
CONF_SOLVER_PRICE_SPIKE_DISCHARGE_KW: Final = "solver_price_spike_discharge_kw"
DEFAULT_SOLVER_PRICE_SPIKE_DISCHARGE_KW: Final = 0.0
CONF_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED: Final = "solver_price_spike_override_armed"
DEFAULT_SOLVER_PRICE_SPIKE_OVERRIDE_ARMED: Final = False
CONF_SOLVER_PRICE_SPIKE_ALERT_ENTITY: Final = "solver_price_spike_alert_entity"

# Real, per-kWh import FEES on top of the raw spot/commodity price --
# network TOU tariff + any flat always-on charge (certificates, etc.)
# (2026-08-22, direct household demand, after the 8.4c vs 7.1c Buy¢/
# Fees¢ split: "how do they configure fees column... I TOLD U NO
# HARDCODED INPUTS - this has to work as user setting" -- the writer
# script's own network_energy_rate()/CERTIFICATES_RATE had been plain
# hardcoded Python constants tuned to THIS household's own real Energex
# NTC 6900 tariff, with zero way for anyone on a different retailer/
# network/region to configure their own).
#
# SAME shape as the P2P blocks above, deliberately -- rate<=0 is the
# "not configured" signal for the 3 override blocks, no separate
# enable flag needed. Genuinely portable: a flat single-rate tariff
# just sets DEFAULT_RATE and leaves all 3 blocks off; a 2-tier
# peak/offpeak retailer sets DEFAULT_RATE (offpeak) + one block
# (peak); this household's own real 3-tier structure (peak/offpeak/
# shoulder) is DEFAULT_RATE=shoulder + Block1=peak + Block2=offpeak.
# A household that hasn't bothered figuring out their own network
# tariff at all (or is on a plan where it's simply not tracked) leaves
# everything at 0 -- Fees¢ correctly shows 0, exactly as honest/no-op
# as every other optional Solver field.
CONF_SOLVER_NETWORK_FEE_DEFAULT_RATE: Final = "solver_network_fee_default_rate"
CONF_SOLVER_NETWORK_FEE_1_RATE: Final = "solver_network_fee_1_rate"
CONF_SOLVER_NETWORK_FEE_1_START_HOUR: Final = "solver_network_fee_1_start_hour"
CONF_SOLVER_NETWORK_FEE_1_END_HOUR: Final = "solver_network_fee_1_end_hour"
CONF_SOLVER_NETWORK_FEE_2_RATE: Final = "solver_network_fee_2_rate"
CONF_SOLVER_NETWORK_FEE_2_START_HOUR: Final = "solver_network_fee_2_start_hour"
CONF_SOLVER_NETWORK_FEE_2_END_HOUR: Final = "solver_network_fee_2_end_hour"
CONF_SOLVER_NETWORK_FEE_3_RATE: Final = "solver_network_fee_3_rate"
CONF_SOLVER_NETWORK_FEE_3_START_HOUR: Final = "solver_network_fee_3_start_hour"
CONF_SOLVER_NETWORK_FEE_3_END_HOUR: Final = "solver_network_fee_3_end_hour"
# A separate, always-on flat per-kWh add-on (this household's own real
# use: Certificates $0.008246/kWh) -- distinct from the TOU blocks
# above since a flat fee applies regardless of hour, no window needed.
CONF_SOLVER_FLAT_FEE_RATE: Final = "solver_flat_fee_rate"

# Risk-aversion dials (2026-08-21) -- CONF_SOLVER_RISK_AVERSION already
# existed as a hardcoded writer-script constant (RISK_AVERSION=0.25);
# this is just exposing it as a real, live, dashboard-editable setting
# for the first time, same as every other Solver field.
CONF_SOLVER_RISK_AVERSION: Final = "solver_risk_aversion"
# Import/export price risk aversion (2026-08-21, second pass, same
# session) -- a single shared CONF_SOLVER_PRICE_RISK_AVERSION was built
# first, then split into two independent dials within hours, following
# real, direct Mark Purcell feedback: "price risk on the buy side says
# move energy now and on the sell side says the same thing in the
# opposite direction on the same state of charge, so a single control
# will fight itself" -- confirmed correct and mirrored, per Mark's own
# parallel, on how HAEO already handles this (separate weights for
# battery-to-grid vs battery-to-load, unlike EMHASS's own single shared
# weight covering everything). Genuinely replaced, not aliased --
# the single-scalar version had been live only a couple of hours with
# no real household usage to preserve, so a clean replacement is more
# honest than a deprecated-but-kept alias.
CONF_SOLVER_IMPORT_PRICE_RISK_AVERSION: Final = "solver_import_price_risk_aversion"
CONF_SOLVER_EXPORT_PRICE_RISK_AVERSION: Final = "solver_export_price_risk_aversion"

# Quality-report SoC-discrepancy reliability thresholds (nimbus issue
# #538, Mark Purcell, real household finding on this repo's own
# v0.94.166): _soc_discrepancy_stats() used to call a scored day
# "reliable" purely on the achieved SoC integration staying inside the
# physical [0, 100] range -- but a genuinely large, sustained
# disagreement WITHIN that range (his own real case: raising the
# configured battery capacity kept the trajectory in-range while the
# gap against the real SoC sensor stayed at 40.7 points max / 10.85
# mean) still flipped the flag to "reliable". These two thresholds are
# the second, independent test: max/mean discrepancy in points beyond
# which a day is called unreliable even though it never left [0, 100].
# Same "never hardcoded, every value is a real config-flow/dashboard
# field" discipline as every other Solver number.
CONF_SOLVER_SOC_DISCREPANCY_MAX_THRESHOLD_PCT: Final = (
    "solver_soc_discrepancy_max_threshold_pct"
)
CONF_SOLVER_SOC_DISCREPANCY_MEAN_THRESHOLD_PCT: Final = (
    "solver_soc_discrepancy_mean_threshold_pct"
)

# nimbus issue #452 (Mark Purcell): cross-check the current interval's
# real retail commodity price against AEMO's own live P5MIN wholesale
# price (CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR above -- already
# the exact entity this check needs, no new sensor field required). A
# raw retail-vs-wholesale gap is EXPECTED (network fees, retailer
# margin) -- what's genuinely anomalous is a gap from the household's
# own typical same-time-of-day markup (compute_5min_offset()'s own
# bucketed mean). This is the threshold on THAT residual, in $/kWh, same
# "never hardcoded, dashboard-tunable" discipline as every other Solver
# threshold number.
CONF_SOLVER_AEMO_P5MIN_DISAGREEMENT_THRESHOLD_DOLLARS: Final = (
    "solver_aemo_p5min_disagreement_threshold_dollars"
)

# nimbus #1778 (Mark Purcell): the P5MIN false-spike guard's threshold, in
# AUD/MWh (AEMO's own unit and currency, whatever the install's). A P5MIN
# interval, or an Amber forward price, at or above it (or within 10% of the
# Market Price Cap, if lower) is a spike. The guard distrusts one that an
# infeasible run produced or dispatch contradicted -- see p5min_guard.py.
CONF_SOLVER_P5MIN_FALSE_SPIKE_THRESHOLD_MWH: Final = (
    "solver_p5min_false_spike_threshold_mwh"
)

# Intra-plan smoothness weight (real household finding, 2026-09-08): the
# solver's own network.py already has an "intra-plan smoothness" mechanism
# (_add_intraplan_smoothness_penalty, added 2026-08-20 for this exact
# symptom -- see that function's own docstring: "a single solve's own
# battery_kw swung -1.25 -> -33.15 -> -0.30 kW across three consecutive
# 5-minute periods while the real import price was byte-identical across
# all of them -- classic LP degeneracy, not a real decision"). It was
# already wired into every real build_plan() call in this file, but always
# passed network.DEFAULT_SMOOTHNESS_WEIGHT_KW -- a plain hardcoded Python
# constant, invisible to and untunable by any household, the same
# "no hardcoding" gap #538 found and fixed for two other fields the day
# before. Confirmed live the same day this was added: NUC1's own first day
# of real live dispatch (the household's new Nimbus Battery Automation
# (LIVE)) showed exactly this degenerate-burst pattern in a live plan --
# so this is not a hypothetical, it's the mechanism a real household
# needed to actually be able to turn up. Same "never hardcoded, every
# value is a real config-flow/dashboard field" discipline as every other
# Solver number; default matches network.DEFAULT_SMOOTHNESS_WEIGHT_KW
# exactly, so rolling this out is a no-op until a household actually
# raises it.
CONF_SOLVER_INTRAPLAN_SMOOTHNESS_WEIGHT_KW: Final = (
    "solver_intraplan_smoothness_weight_kw"
)
# Same real gap, same fix, for network.py's sibling mechanism 1
# (cross-solve proximal regularization -- how much each new solve is
# pulled toward the PREVIOUS solve's own committed plan, vs. mechanism 4
# above which only compares periods WITHIN one solve). Also never
# overridden at any real build_plan() call site in this file -- always
# silently fell through to build_plan()'s own DEFAULT_PROXIMAL_WEIGHT_KW
# parameter default, the identical hardcoded-and-untunable shape as
# smoothness_weight. Exposed alongside it rather than left for a
# follow-up: same mechanism family, same household ask ("no hardcoding"),
# and leaving one sibling tunable while the other stays hardcoded would
# be a confusing half-fix.
CONF_SOLVER_PROXIMAL_WEIGHT_KW: Final = "solver_proximal_weight_kw"

# nimbus issue #692 (household, live-observed 2026-09-10): a household
# who just watched this exact tiny tie-break magnitude get hand-tuned in
# code (0.01 too strong, conflicted with intraplan smoothness; 0.005
# fixed it) directly asked for the ability to adjust it themselves if it
# ever turns out insufficient in practice, rather than needing another
# code change -- same "never hardcoded, every value is a real dashboard
# field" discipline as smoothness_weight/proximal_weight above. Default
# matches network.DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW exactly, so
# rolling this out is a no-op until a household actually raises it.
CONF_SOLVER_BATTERY_CHARGE_EARLINESS_BUDGET_KW: Final = (
    "solver_battery_charge_earliness_budget_kw"
)

DEFAULT_SOLVER_SOH_PERCENT: Final = 100.0
DEFAULT_SOLVER_MIN_SOC_PERCENT: Final = 5.0
DEFAULT_SOLVER_MAX_SOC_PERCENT: Final = 100.0
DEFAULT_SOLVER_EFFICIENCY_PERCENT: Final = 95.0
DEFAULT_SOLVER_CHARGE_COST: Final = 0.01
DEFAULT_SOLVER_DISCHARGE_COST: Final = 0.01
DEFAULT_SOLVER_SALVAGE_VALUE: Final = 0.15
# Household, 9 Oct 2026: 1.95 was the reference household's own LocalVolts
# charge, and every new install inherited it whatever its retailer. 0 means
# "not set". An existing install keeps its stored value (RestoreNumber, then
# the shared Store), so only a fresh install sees this default.
DEFAULT_SOLVER_FIXED_DAILY_CHARGE: Final = 0.0
DEFAULT_SOLVER_POST_WINDOW_SELF_CONSUME_HOURS: Final = 0
DEFAULT_SOLVER_P2P_BONUS_PRICE: Final = 0.0
DEFAULT_SOLVER_P2P_BONUS_VOLUME_KWH: Final = 0.0
# Every block defaults OFF (rate_kw=0) regardless of which block number --
# deliberately NOT seeded with any specific household's own real values,
# so a fresh install for anyone else starts genuinely blank (see this
# module's own comment above the block CONF_* keys). An already-configured
# household enables a block by setting its own real rate/hours once,
# manually, the same as tuning any other number.nimbus_solver_* entity.
DEFAULT_SOLVER_P2P_BLOCK_RATE_KW: Final = 0.0
DEFAULT_SOLVER_P2P_BLOCK_START_HOUR: Final = 0
DEFAULT_SOLVER_P2P_BLOCK_END_HOUR: Final = 0
DEFAULT_SOLVER_P2P_BLOCK_LEAD_TIME_MINUTES: Final = 0
DEFAULT_SOLVER_P2P_EXPORT_BIAS_KW: Final = 0.0
# Every fee field defaults to 0 -- deliberately NOT seeded with this
# household's own real tariff (same "genuinely blank for anyone else"
# principle as the P2P blocks above). This household's own real values
# get set once, manually, the same as tuning any other number.nimbus_
# solver_* entity -- never hardcoded into the integration itself again.
DEFAULT_SOLVER_NETWORK_FEE_RATE: Final = 0.0
DEFAULT_SOLVER_NETWORK_FEE_START_HOUR: Final = 0
DEFAULT_SOLVER_NETWORK_FEE_END_HOUR: Final = 0
DEFAULT_SOLVER_FLAT_FEE_RATE: Final = 0.0
# Matches the writer script's own pre-existing RISK_AVERSION=0.25 default
# exactly -- rolling this platform out is a no-op for risk_aversion on an
# already-configured household. Both import/export price risk aversion
# default OFF (0.0) -- a fresh install (or this household, until set)
# sees zero behaviour change on either side.
DEFAULT_SOLVER_RISK_AVERSION: Final = 0.25
DEFAULT_SOLVER_IMPORT_PRICE_RISK_AVERSION: Final = 0.0
DEFAULT_SOLVER_EXPORT_PRICE_RISK_AVERSION: Final = 0.0
# nimbus issue #538 (Mark Purcell): his own ask's suggested starting
# point ("something like 15 points max, or 8 points mean") -- #427's own
# first real measurement (22.5 max / 6.9 mean) was judged worth flagging
# by that same household, so these sit just below it. Purely a starting
# default; a household with noisier sensors tunes it via the dashboard
# number, no release needed.
DEFAULT_SOLVER_SOC_DISCREPANCY_MAX_THRESHOLD_PCT: Final = 15.0
DEFAULT_SOLVER_SOC_DISCREPANCY_MEAN_THRESHOLD_PCT: Final = 8.0
# nimbus issue #452: comfortably above the smallest real price step this
# project's own data shows (~1c/kWh, same reference point CONF_SOLVER_
# INTRAPLAN_SMOOTHNESS_WEIGHT_KW's own comment below uses) -- flags a
# genuinely large residual, not routine forecast noise. Purely a
# starting default; tunable per household via the dashboard number, no
# release needed.
DEFAULT_SOLVER_AEMO_P5MIN_DISAGREEMENT_THRESHOLD_DOLLARS: Final = 0.10
# nimbus #1778: "$5,000/MWh, or within 10% of the cap" -- p5min_guard.py.
DEFAULT_SOLVER_P5MIN_FALSE_SPIKE_THRESHOLD_MWH: Final = 5000.0
# Matches network.py's own DEFAULT_SMOOTHNESS_WEIGHT_KW exactly -- see
# CONF_SOLVER_INTRAPLAN_SMOOTHNESS_WEIGHT_KW's own comment above for why.
DEFAULT_SOLVER_INTRAPLAN_SMOOTHNESS_WEIGHT_KW: Final = 0.005
# Matches network.py's own DEFAULT_PROXIMAL_WEIGHT_KW exactly -- see
# CONF_SOLVER_PROXIMAL_WEIGHT_KW's own comment above for why.
DEFAULT_SOLVER_PROXIMAL_WEIGHT_KW: Final = 0.005
# Matches network.py's own DEFAULT_BATTERY_CHARGE_EARLINESS_BUDGET_KW
# exactly -- see CONF_SOLVER_BATTERY_CHARGE_EARLINESS_BUDGET_KW's own
# comment above for why.
DEFAULT_SOLVER_BATTERY_CHARGE_EARLINESS_BUDGET_KW: Final = 0.005

# Switchboard-level hub Configure step (2026-08-23) -- the topology
# dashboard card's own top-of-diagram sensors (grid meter, current buy/
# sell price, real switchboard-level battery power, daily kWh figures),
# read live from cfg the same way the Solver settings wizard's own
# fields are, instead of the household-specific topology_map.yaml this
# used to be hardcoded in. Genuinely everything here is Optional -- a
# fresh install with none of these filled in still gets a real diagram,
# just missing whichever rows depend on the blank fields (matches the
# already-established pattern: a blank field is a clean no-op, not a
# degraded/broken state).
CONF_SWITCHBOARD_GRID_METER_SENSOR: Final = "switchboard_grid_meter_sensor"
CONF_SWITCHBOARD_IMPORT_PRICE_SENSOR: Final = "switchboard_import_price_sensor"
CONF_SWITCHBOARD_EXPORT_PRICE_SENSOR: Final = "switchboard_export_price_sensor"
# Deliberately a SEPARATE field from solver_battery_soc_sensor (Solver
# settings) -- that one is a %, this one is the real, live, signed
# switchboard-level battery power sensor (kW) the topology card's own
# source-mix coloring needs. Different unit, different purpose, a
# household with only one of the two configured shouldn't lose either
# feature.
CONF_SWITCHBOARD_BATTERY_POWER_SENSOR: Final = "switchboard_battery_power_sensor"
CONF_SWITCHBOARD_IMPORT_ENERGY_DAILY_SENSOR: Final = (
    "switchboard_import_energy_daily_sensor"
)
CONF_SWITCHBOARD_EXPORT_ENERGY_DAILY_SENSOR: Final = (
    "switchboard_export_energy_daily_sensor"
)
CONF_SWITCHBOARD_HOUSE_LOAD_ENERGY_DAILY_SENSOR: Final = (
    "switchboard_house_load_energy_daily_sensor"
)
CONF_SWITCHBOARD_SOLAR_ENERGY_DAILY_SENSOR: Final = (
    "switchboard_solar_energy_daily_sensor"
)
CONF_SWITCHBOARD_BATTERY_CHARGE_DAILY_SENSOR: Final = (
    "switchboard_battery_charge_daily_sensor"
)
CONF_SWITCHBOARD_BATTERY_DISCHARGE_DAILY_SENSOR: Final = (
    "switchboard_battery_discharge_daily_sensor"
)


# Whether Nimbus learns what 1 % of the battery really gives and shows it
# (battery_learner.py). No plan reads it, on or off.
CONF_BATTERY_LEARNING_ENABLED: Final = "battery_learning_enabled"
DEFAULT_BATTERY_LEARNING_ENABLED: Final = True

# Whether a load's forecast follows the temperature ahead, by what the load's
# own history shows it uses for cooling and heating (ml/weather_load.py):
# switch.nimbus_load_weather_enabled.
CONF_LOAD_WEATHER_ENABLED: Final = "load_weather_enabled"
DEFAULT_LOAD_WEATHER_ENABLED: Final = True

# nimbus issue #485 (Mark Purcell, Loads spec 9/10): household modes.
#
# "Specific modes of operation for the electric household." Away for a
# week: no HWS deadline, pool pump at a maintenance quota, pool heater
# off. Guests: bigger HWS target, earlier deadline. Neither reference
# project has this -- HAEO's "scenarios" are snapshot tests, EMHASS
# leaves it to the caller's runtime params.
#
# ONE new hub-level entity, and deliberately NOT a new wizard field.
# Mark's own instruction on that issue was verbatim: "Reuse existing
# pattern, don't use more wizard fields." An earlier recap of the
# settled design reintroduced a per-load `mode_overrides_enabled` flag;
# that was caught and dropped, because it IS a wizard field and because
# it is redundant -- "no mode-suffixed entity set for this field" is
# already a perfectly good off-switch, and #449 separately tracks that
# wizard as too large at 26 fields.
#
# Modes are a fixed set rather than free text: they key the mode-suffixed
# override entities, so an arbitrary string would silently create
# unreachable overrides. Extending the set is a deliberate code change.
CONF_HOUSEHOLD_MODE: Final = "household_mode"
DEFAULT_HOUSEHOLD_MODE: Final = "home"
HOUSEHOLD_MODES: Final = ("home", "away", "guests", "economy")

# nimbus issue #937 item 4: whether the measured verdict is allowed to change
# which load forecast the LP actually consumes.
#
# That issue measured naive persistence beating the ML load forecaster on 11 of
# 14 scored days on the reference household, mean -$0.71/day, worst day -$3.42
# -- and then the forecaster kept being used, because nothing connected the
# measurement to the decision. Its own item 4 is the ask:
#
#     Consider whether persistence deserves to be a real fallback. If a
#     household's own data shows persistence winning consistently, the honest
#     product answer might be to use it, or to blend.
#
# **Default `off`, and `off` reads no evidence at all** -- see
# solver/forecast_source_selection.py's own docstring for why that is stated as
# an invariant rather than a default. This sits directly on the live dispatch
# path of a household running real battery dispatch and real P2P money, and the
# evidence for acting is 14 days from one install, which #937 itself flags as
# "a small sample... One household. The forecaster trains per-install, so this
# may not generalise at all." An install that never touches this entity
# dispatches byte-identically to before it existed.
#
# A SELECT rather than a switch, because the issue names two different product
# answers ("use it, or to blend") and because `measure` -- publish the
# recommendation, change nothing -- is the honest position between measuring and
# acting, and is the state this issue has effectively been in for two weeks
# without it being deliberate or visible.
#
# Fixed option set for the same reason HOUSEHOLD_MODES above is: the strings key
# real branches in select_forecast_source(), so an arbitrary value must not
# silently mean something. It means `off`, reported as `policy_unrecognised`
# rather than normalised away.
CONF_SOLVER_LOAD_FORECAST_SOURCE_POLICY: Final = "solver_load_forecast_source_policy"
DEFAULT_SOLVER_LOAD_FORECAST_SOURCE_POLICY: Final = "off"
SOLVER_LOAD_FORECAST_SOURCE_POLICIES: Final = (
    "off",
    "measure",
    "blend",
    "persistence",
)


# How long a load's last finished forecast is used while what Nimbus has
# learned is read again after a restart (forecast_hold.py), and the minutes.
CONF_FORECAST_HOLD_TIME: Final = "forecast_hold_time"
DEFAULT_FORECAST_HOLD_TIME: Final = "6_hours"
FORECAST_HOLD_TIMES: Final = {
    "10_minutes": 10,
    "30_minutes": 30,
    "1_hour": 60,
    "3_hours": 180,
    "6_hours": 360,
}


# --- Nimbus's own solar forecaster (solar_forecaster/, solar_forecaster_ha.py) ------------------
# Off by default: it downloads weather (~230 MB a day, ~35 MB per history day once) and trains a
# model, so the household turns it on. `use` decides what the Solver does with it:
#   forecast_only -- publish sensor.nimbus_solar_forecast, change nothing in the plan (compare first);
#   blend         -- add it as one more member of the solar blend;
#   replace       -- plan on it alone; the other sources come back only while it has no forecast.
CONF_SOLAR_FORECASTER_ENABLED: Final = "solar_forecaster_enabled"
DEFAULT_SOLAR_FORECASTER_ENABLED: Final = False
CONF_SOLAR_FORECASTER_USE: Final = "solar_forecaster_use"
SOLAR_FORECASTER_USE_FORECAST_ONLY: Final = "forecast_only"
SOLAR_FORECASTER_USE_BLEND: Final = "blend"
SOLAR_FORECASTER_USE_REPLACE: Final = "replace"
SOLAR_FORECASTER_USES: Final = (
    SOLAR_FORECASTER_USE_FORECAST_ONLY,
    SOLAR_FORECASTER_USE_BLEND,
    SOLAR_FORECASTER_USE_REPLACE,
)
DEFAULT_SOLAR_FORECASTER_USE: Final = SOLAR_FORECASTER_USE_FORECAST_ONLY
# Days of weather history fetched for the first training (and kept): ~35 MB each, once.
CONF_SOLAR_FORECASTER_HISTORY_DAYS: Final = "solar_forecaster_history_days"
DEFAULT_SOLAR_FORECASTER_HISTORY_DAYS: Final = 30
SOLAR_FORECASTER_MIN_TRAINING_DAYS: Final = 7
SOLAR_FORECASTER_UNIQUE_ID_SUFFIX: Final = "solar_forecast"
# The Energy dashboard's solar source (its energy sensor) Nimbus forecasts for. Home Assistant's
# Energy settings offer only service-type integrations as forecasts, and Nimbus is a hub, so
# Nimbus adds itself to that source and puts itself back whenever the Energy settings are saved
# without it. "none": not in the Energy dashboard.
CONF_SOLAR_FORECASTER_ENERGY_SOURCE: Final = "solar_forecaster_energy_source"
SOLAR_FORECASTER_ENERGY_NONE: Final = "none"
