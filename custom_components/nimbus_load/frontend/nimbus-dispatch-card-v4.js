

// The home's own clock: a Date that reads and sets hours and days in Home
// Assistant's time zone, not in that of the device showing the card (Forgejo
// nimbus-issues 52). The same block in every Nimbus card; the first one loaded
// defines it. Without a zone it is the device's own Date.
window.NimbusHouseDate = window.NimbusHouseDate || (() => {
  const Device = window.Date, offsets = new Map(), formats = {};
  let zone, forZone;
  const offset = (t) => {
    if (!zone || !Number.isFinite(t)) return Number.isFinite(t) ? -new Device(t).getTimezoneOffset() * 6e4 : NaN;
    if (forZone !== zone) { offsets.clear(); forZone = zone; }
    const slot = Math.floor(t / 9e5);
    let o = offsets.get(slot);
    if (o === undefined) {
      const f = formats[zone] || (formats[zone] = new Intl.DateTimeFormat("en-US", { timeZone: zone, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric" }));
      const p = {};
      for (const x of f.formatToParts(slot * 9e5)) p[x.type] = +x.value;
      o = Device.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - slot * 9e5;
      if (offsets.size > 2e4) offsets.clear();
      offsets.set(slot, o);
    }
    return o;
  };
  // a wall-clock reading (kept as if it were UTC) -> the moment it names
  const moment = (w) => { const t = w - offset(w - offset(w)); return t + offset(t) === w ? t : w - offset(w); };
  const WALL = /^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?$/;
  class HouseDate extends Device {
    constructor(...a) {
      if (!a.length) super();
      else if (a.length > 1) super(moment(Device.UTC(...a)));
      else if (typeof a[0] === "string" && WALL.test(a[0])) super(moment(Device.parse(a[0] + "Z")));
      else super(a[0]);
    }
    static parse(s) { return new HouseDate(String(s)).getTime(); }
    static get zone() { return zone; }
    static set zone(z) { if (z) { try { new Intl.DateTimeFormat("en-US", { timeZone: z }); zone = z; } catch (_e) { /* a zone this browser does not know: the device's */ } } }
    getTimezoneOffset() { return -offset(this.getTime()) / 6e4; }
  }
  for (const part of ["FullYear", "Month", "Date", "Day", "Hours", "Minutes", "Seconds", "Milliseconds"]) {
    HouseDate.prototype["get" + part] = function () { const t = this.getTime(); return new Device(t + offset(t))["getUTC" + part](); };
    if (part !== "Day") HouseDate.prototype["set" + part] = function (...a) { const t = this.getTime(), w = new Device(t + offset(t)); w["setUTC" + part](...a); return this.setTime(moment(w.getTime())); };
  }
  for (const say of ["toLocaleString", "toLocaleDateString", "toLocaleTimeString"]) {
    HouseDate.prototype[say] = function (lang, o) { return Device.prototype[say].call(this, lang, zone ? { timeZone: zone, ...o } : o); };
  }
  return HouseDate;
})();

// The home's own currency sign and the name of its hundredth, from Home
// Assistant's currency (nimbus #2872): "$" and "c" for every dollar, "€" and
// "ct" for the euro. `amount` is the sign as it stands before a number.
function nimbusDispatchMoney(hass) {
  const code = (hass && hass.config && hass.config.currency) || "AUD";
  let sign = "$";
  try {
    const parts = new Intl.NumberFormat("en", { style: "currency", currency: code, currencyDisplay: "narrowSymbol" }).formatToParts(0);
    sign = parts.find((p) => p.type === "currency").value;
  } catch (e) { /* not a currency code: the dollar sign, as before */ }
  const cent = { EUR: "ct", GBP: "p", INR: "p", CHF: "Rp", SEK: "öre", NOK: "øre", DKK: "øre", PLN: "gr" }[code];
  return {
    sign,
    amount: /[A-Za-zł]$/.test(sign) && sign !== "R" ? sign + " " : sign,
    cent: cent || "c",
    centSign: cent || "\u00a2",
  };
}

// Outside Australia a home that has no P2P isn't shown P2P (nimbus #2872). With no
// country set in Home Assistant, or any P2P in the plan, everything is shown.
function nimbusDispatchNoP2p(hass, plan) {
  const country = hass && hass.config && hass.config.country;
  if (!country || country === "AU") return false;
  const a = (plan && plan.attributes) || {};
  const rows = Array.isArray(a.forecast) ? a.forecast : [];
  return !(parseFloat(a.p2p_match_fraction) > 0)
    && !rows.some((p) => parseFloat(p.p2p_rate) > 0 || parseFloat(p.bonus_price) > 0);
}

// The price columns of the forecast table that say nothing here: no fee (0.05 c
// or more) and no consolidated price in the rows shown (`shown`, else the whole
// plan). A fee is what is on top of import_price_before_fees, published where
// something else than a fee moved the price too. P2P goes by
// whether it is set up, in any country: a block with a rate, a bonus price or a
// P2P sensor keeps it, also while nothing is matched. `settings` are the
// attributes of sensor.nimbus_solver_config; one still unread counts as set.
function nimbusDispatchUnusedColumns(plan, settings, shown) {
  const rows = Array.isArray(plan) ? plan : [], num = (v) => parseFloat(v) || 0;
  const moved = (p) => p.import_price_source === "consolidated" && p.consolidated_import_price != null && !isNaN(parseFloat(p.consolidated_import_price));
  const seen = Array.isArray(shown) ? shown : rows, base = (p) => p.import_price_before_fees != null ? p.import_price_before_fees : moved(p) ? p.consolidated_import_price : p.import_price_raw;
  const fee = (p) => num(p.import_price) - num(base(p));
  const set = settings || {}, rates = [1, 2, 3].map((n) => set["solver_p2p_block_" + n + "_rate_kw"]).concat(set.solver_p2p_bonus_price);
  const p2p = rates.some((v) => v == null || num(v) > 0) || set.solver_p2p_settlement_history_sensor || set.solver_p2p_matched_rate_forecast_sensor || set.solver_p2p_matched_rate_forecast_sensor_2
    || rows.some((p) => num(p.p2p_rate) > 0 || num(p.bonus_price) > 0);
  return [seen.some((p) => Math.abs(fee(p)) >= 0.0005) ? "" : "Fees", seen.some(moved) ? "" : "Cons", p2p ? "" : "P2P"].filter(Boolean);
}

class NimbusDispatchCardV4 extends HTMLElement {
  // nimbus issue #551 (Mark Purcell): this card's own setConfig() below
  // already tolerates a missing/empty config -- every field degrades
  // gracefully -- but a household adding it from HA's own card picker
  // used to get a config with none of the six core entity fields set,
  // which is technically valid but not actually USEFUL until they're
  // filled in by hand. HA's picker calls getStubConfig(hass) with the
  // real live hass object, so the three fields the Solver's own config
  // wizard already collects (battery power/SoC/solar power -- see
  // sensor.nimbus_solver_config's own attributes, docs/configuration-
  // reference.md Step 1/3) can be pre-filled directly, on any install
  // that's already run that wizard. grid_power_entity and the two
  // input_select/input_boolean helper fields (mode_select_entity,
  // armed_entity) have no Nimbus-known source -- see docs/dashboards.md,
  // both are described there as household-created helpers with no
  // fixed name -- so those three stay blank, same as an unconfigured
  // field already degrades today.
  static getStubConfig(hass) {
    const cfg = hass && hass.states && hass.states["sensor.nimbus_solver_config"];
    const attrs = (cfg && cfg.attributes) || {};
    return {
      mode_select_entity: "",
      armed_entity: "",
      battery_power_entity: attrs.solver_battery_power_sensor || "",
      battery_soc_entity: attrs.solver_battery_soc_sensor || "",
      grid_power_entity: "",
      solar_power_entity: attrs.solver_solar_power_sensor || "",
    };
  }

  setConfig(config) {
    this.config = config || {};
    // Nimbus issue #364 (Mark Purcell): this card shipped with 8 real
    // household-specific entity_ids hardcoded directly in the source --
    // works only on this exact devhub install, unusable by any other
    // Nimbus HACS install. Resolved from card config instead, same "no
    // hardcoding" convention the rest of this project follows -- every
    // household (including this one) now configures these explicitly in
    // the dashboard YAML `config:` block (see docs/dashboards.md).
    // CORE fields: the card degrades gracefully (idle/zero/unknown) if
    // left unset, but is only meaningfully USEFUL once these are real.
    this._modeEntity = this.config.mode_select_entity || "";
    this._armedEntity = this.config.armed_entity || "";
    this._battEntity = this.config.battery_power_entity || "";
    this._socEntity = this.config.battery_soc_entity || "";
    this._gridEntity = this.config.grid_power_entity || "";
    this._gridSign = 1;
    this._solarEntity = this.config.solar_power_entity || "";
    // OPTIONAL fields: no default at all -- an unset optional entity
    // hides its own UI element entirely rather than showing a
    // permanently-red/unknown chip for something the household never
    // had in the first place (e.g. an EV charger, or a second node's
    // own job-health monitor).
    this._evEntity = this.config.ev_charger_power_entity || null;
    this._p2pThresholdEntity = this.config.p2p_threshold_entity || null;
    // nimbus issue #388 (Mark Purcell): docs/dashboards.md documents
    // battery_power_entity as "positive = discharging", but a SigEnergy-
    // style install's own real sensor is the opposite convention -- the
    // exact reason the Solver has its own solver_battery_power_positive_
    // is_charge flag (#299/#307). Without this, every charging period
    // renders as DISCHARGING (and the 18h "Actual" history line mirrors
    // against the plan) on any install using that convention, with no
    // way to fix it short of a manual template-sensor workaround.
    // Explicit override, undefined by default (no hardcoded true/false
    // here) -- only set when a household's own sensor config entity is
    // unavailable/stale for some reason. The normal path (no override
    // configured) auto-detects from the Solver's own
    // sensor.nimbus_solver_config attributes in _battSign() below, so the
    // card agrees with the plan it overlays by construction, with zero
    // extra config for the common case.
    this._battPositiveIsChargeOverride =
      typeof this.config.battery_power_positive_is_charge === 'boolean'
        ? this.config.battery_power_positive_is_charge
        : null;
    // Arbitrary-length list of {entity, label} health/status chips shown
    // in the footer -- generalizes what used to be two hardcoded
    // "NUC1 writer"/"NUC2 writer" chips (a two-node-failover concept
    // specific to this one household's own architecture) into something
    // any install can configure zero, one, or several of.
    this._healthChecks = Array.isArray(this.config.health_checks)
      ? this.config.health_checks.filter((h) => h && h.entity)
      : [];
  }
  getCardSize() { return 12; }

  set hass(hass) {
    window.NimbusHouseDate.zone = hass && hass.config && hass.config.time_zone;
    this._hass = hass;
    this._adoptSolverSensors();
    this._maybeFetchHistory();
    this._render();
  }

  // nimbus #1574 stage 1: a field left blank in the card's YAML follows the
  // Solver's own sensor on every render, not only when the card is first
  // added (getStubConfig). A tester's card was created before his Solver
  // had a battery power sensor, so it stayed blank forever: no "Actual"
  // history line, no live battery reading. An explicit YAML value always
  // wins; only blank fields adopt.
  _adoptSolverSensors() {
    const cfg = this._hass && this._hass.states && this._hass.states["sensor.nimbus_solver_config"];
    const attrs = (cfg && cfg.attributes) || {};
    const pick = (own, solverKey) => own || attrs[solverKey] || "";
    const batt = pick(this.config.battery_power_entity, "solver_battery_power_sensor");
    if (batt !== this._battEntity) {
      this._battEntity = batt;
      this._historyFetchedAt = 0;  // a newly adopted sensor needs its history
      this._actualHistory = [];
    }
    this._socEntity = pick(this.config.battery_soc_entity, "solver_battery_soc_sensor");
    this._solarEntity = pick(this.config.solar_power_entity, "solver_solar_power_sensor");
    // Household, 21 Nov 2026: the generated Control Panel tab's card has no
    // YAML a household can edit, so the dispatch helpers and the grid meter
    // come from Nimbus's own settings too (Solver settings, step 1).
    this._armedEntity = pick(this.config.armed_entity, "solver_dispatch_arm_switch");
    this._modeEntity = pick(this.config.mode_select_entity, "solver_dispatch_mode_select");
    this._gridEntity = pick(
      this.config.grid_power_entity,
      attrs.switchboard_grid_meter_sensor ? "switchboard_grid_meter_sensor" : "grid_sensor"
    );
    // The setting describes Nimbus's own grid meter, not one named in this
    // card's YAML.
    this._gridSign =
      !this.config.grid_power_entity && attrs.solver_grid_meter_positive_is_import === false ? -1 : 1;
  }

  // Clears the render throttle so the very next hass update (arriving once
  // this service call actually lands) renders immediately instead of
  // waiting out the background-churn throttle window -- keeps direct user
  // actions feeling instant while still throttling unrelated hass ticks.
  _clearRenderThrottle() {
    if (this._pendingRenderTimer) { clearTimeout(this._pendingRenderTimer); this._pendingRenderTimer = null; }
    this._lastRenderAt = 0;
  }

  // Household, 21 Nov 2026: with a car or second battery as a Battery
  // Participant, the plan's battery_kw and soc_pct are every battery
  // together. Chips above the table (House / each participant / All) pick
  // which battery the table and chart show; House by default. Single-battery
  // installs get no chips and the plan's own rows, unchanged.
  _batteries(fcEnt) {
    const b = fcEnt && fcEnt.attributes && fcEnt.attributes.batteries;
    return Array.isArray(b) ? b : [];
  }

  _batteryViewKey() {
    let v = this._batteryViewSel;
    if (v === undefined) {
      try { v = window.localStorage.getItem('nimbus_battery_view'); } catch (e) { v = null; }
      this._batteryViewSel = v || 'home';
    }
    return this._batteryViewSel;
  }

  _viewRows(fcEnt) {
    const rows = (fcEnt && fcEnt.attributes && fcEnt.attributes.forecast) || [];
    const bats = this._batteries(fcEnt);
    const view = this._batteryViewKey();
    if (bats.length < 2 || view === 'all') return rows;
    const b = bats.find(x => x && x.name === view) || bats.find(x => x && x.name === 'home');
    if (!b || !Array.isArray(b.forecast)) return rows;
    return rows.map((r, i) => {
      const x = b.forecast[i];
      if (!x) return r;
      return Object.assign({}, r, {
        battery_kw: (parseFloat(x.discharge_kw) || 0) - (parseFloat(x.charge_kw) || 0),
        soc_pct: x.soc_pct,
      });
    });
  }

  _setBatteryView(v) {
    this._clearRenderThrottle();
    this._batteryViewSel = v;
    try { window.localStorage.setItem('nimbus_battery_view', v); } catch (e) { /* per-viewer only */ }
    this._render();
  }

  _batteryChips(fcEnt) {
    const bats = this._batteries(fcEnt);
    if (bats.length < 2) return '';
    const view = this._batteryViewKey();
    const chips = bats.map(b => b && b.name).filter(Boolean).concat(['all']);
    // Household, 21 Nov 2026: "House. EV. All", and EV 1, EV 2 for more cars.
    // Which participants are cars comes from their own "Report as" setting
    // (sensor.nimbus_solver_config flex_vehicle_participants); a stationary
    // battery, or a list not readable yet, keeps the participant's name.
    const cfg = this._hass && this._hass.states && this._hass.states['sensor.nimbus_solver_config'];
    const veh = cfg && cfg.attributes && cfg.attributes.flex_vehicle_participants;
    const cars = Array.isArray(veh) ? chips.filter(n => veh.indexOf(n) >= 0) : [];
    const label = n => {
      if (n === 'home') return 'House';
      if (n === 'all') return 'All';
      const i = cars.indexOf(n);
      if (i < 0) return n;
      return cars.length === 1 ? 'EV' : 'EV ' + (i + 1);
    };
    const known = chips.indexOf(view) >= 0 ? view : 'home';
    return '<div class="mode-chip-row bview-row">' + chips.map(n =>
      '<button class="mode-chip bview-chip ' + (n === known ? 'active' : '') + '" data-bview="' +
      String(n).replace(/&/g, '&amp;').replace(/"/g, '&quot;') + '">' +
      String(label(n)).replace(/&/g, '&amp;').replace(/</g, '&lt;') + '</button>'
    ).join('') + '</div>';
  }

  _setMode(mode) {
    this._clearRenderThrottle();
    if (!this._modeEntity) return;
    this._hass.callService('input_select', 'select_option', {entity_id: this._modeEntity, option: mode});
  }

  _toggleArmed() {
    this._clearRenderThrottle();
    if (!this._armedEntity) return;
    const armed = this._hass.states[this._armedEntity];
    const isOn = armed && armed.state === 'on';
    this._hass.callService('input_boolean', isOn ? 'turn_off' : 'turn_on', {entity_id: this._armedEntity});
  }

  _setRisk(entityId, value) {
    this._clearRenderThrottle();
    this._hass.callService('number', 'set_value', {entity_id: entityId, value});
  }

  // nimbus_load.solve_now (services.yaml) is a real, no-argument,
  // hub-level service -- no entity_id/target needed, unlike every
  // other service call in this file. _solving/_render() give the
  // button real visual feedback ("Solving…", disabled) for the
  // duration of the call instead of looking like a no-op click while
  // the real solve (up to ~2 minutes on this household's own solve
  // times, see solver_writer.py's own acquire_lock() comment) runs.
  async _solveNow() {
    if (this._solving) return;
    this._solving = true;
    this._clearRenderThrottle();
    this._render();
    try {
      await this._hass.callService('nimbus_load', 'solve_now', {});
    } catch (err) {
      console.error('nimbus-dispatch-card-v4: solve_now failed', err);
    } finally {
      this._solving = false;
      this._clearRenderThrottle();
      this._render();
    }
  }

  _maybeFetchHistory() {
    const now = Date.now();
    if (this._historyFetchedAt && now - this._historyFetchedAt < 5 * 60 * 1000) return;
    this._historyFetchedAt = now;
    const start = new Date(now - 18 * 3600 * 1000).toISOString();
    if (!this._battEntity) return;
    this._hass.callApi('GET', 'history/period/' + start + '?filter_entity_id=' + this._battEntity + '&minimal_response')
      .then(data => {
        const series = (data && data[0]) || [];
        // nimbus issue #388: the raw history API always returns the
        // sensor's own native sign -- apply the same flip as the live
        // reading (_battSign()) so the "Actual" line overlaid on the
        // timeline matches the plan's own convention instead of being
        // mirrored against it on a positive-is-charge install.
        const sign = this._battSign() * this._kwScaleOf(this._battEntity);
        this._actualHistory = series
          .map(pt => [new Date(pt.last_changed || pt.lu * 1000).getTime(), parseFloat(pt.state) * sign])
          .filter(pt => !isNaN(pt[1]));
        this._render();
      })
      .catch(() => { this._actualHistory = this._actualHistory || []; });
  }

  _num(entityId, fallback) {
    const e = this._hass.states[entityId];
    const v = e ? parseFloat(e.state) : NaN;
    return isNaN(v) ? fallback : v;
  }

  // Real entities on this project can be natively W or kW depending on
  // which sensor -- read the entity's own unit_of_measurement rather than
  // assume, and convert to kW consistently (already-documented, real gotcha
  // for sensor.combined_total_dc_power specifically, which is native W).
  static powerScaleToKw(unit) {
    // nimbus #1570: the same table as power_units.py (POWER_TO_KW);
    // tests/test_1570_every_reader_and_card_converts.py checks every card against it.
    const NIMBUS_POWER_TO_KW = {"mw": 1e3, "w": 1e-3, "kw": 1.0, "gw": 1e6, "tw": 1e9, "btu/h": 0.00029307107};
    const NIMBUS_POWER_EXACT = {"mW": 1e-6, "MW": 1e3};
    if (typeof unit !== 'string') return 1;
    const u = unit.trim();
    if (Object.prototype.hasOwnProperty.call(NIMBUS_POWER_EXACT, u)) return NIMBUS_POWER_EXACT[u];
    const k = u.toLowerCase();
    return Object.prototype.hasOwnProperty.call(NIMBUS_POWER_TO_KW, k) ? NIMBUS_POWER_TO_KW[k] : 1;
  }

  // The entity's own unit, as a multiplier to kW (1 when it has none).
  _kwScaleOf(entityId) {
    const e = this._hass && this._hass.states[entityId];
    return NimbusDispatchCardV4.powerScaleToKw(e && e.attributes && e.attributes.unit_of_measurement);
  }

  _numAsKw(entityId, fallback) {
    const e = this._hass.states[entityId];
    if (!e) return fallback;
    const v = parseFloat(e.state);
    if (isNaN(v)) return fallback;
    return v * this._kwScaleOf(entityId);
  }

  _fmtNum(v, decimals, suffix) {
    return (isNaN(v) ? '—' : v.toFixed(decimals)) + (suffix || '');
  }

  // nimbus issue #388: the sign multiplier to apply to whatever
  // battery_power_entity's raw sensor reports, so this card's own
  // "positive = discharging" convention (docs/dashboards.md) holds
  // regardless of which way the household's own hardware reports it.
  // The explicit card-config override (set in setConfig()) always wins
  // when present; otherwise this reads the Solver's own
  // solver_battery_power_positive_is_charge flag straight off
  // sensor.nimbus_solver_config's attributes -- the same hub, the same
  // flag the Solver itself already uses to normalize this exact sensor
  // (#299/#307), so the card agrees with the plan it overlays by
  // construction rather than guessing independently. Missing/unavailable
  // sensor.nimbus_solver_config (e.g. mid-restart) defaults to `false`
  // (no sign flip), matching every install's behaviour before this fix.
  _battSign() {
    if (this._battPositiveIsChargeOverride !== null) {
      return this._battPositiveIsChargeOverride ? -1 : 1;
    }
    const cfg = this._hass && this._hass.states['sensor.nimbus_solver_config'];
    const positiveIsCharge = !!(cfg && cfg.attributes && cfg.attributes.solver_battery_power_positive_is_charge);
    return positiveIsCharge ? -1 : 1;
  }

  // Real absolute sell rate = spot + P2P premium (bonus_price is deliberately
  // just the incremental premium, per nimbus's own field-semantics convention
  // -- never show it bare, always spot+bonus). Distinguishes "spot only" from
  // a genuine active P2P period so the reasoning text never implies P2P
  // revenue when there isn't any.
  _fmtSell(p) {
    if (!p) return '—';
    const spot = parseFloat(p.export_price) || 0;
    const bonus = parseFloat(p.bonus_price) || 0;
    const total = (spot + bonus) * 100;
    const m = nimbusDispatchMoney(this._hass);
    if (bonus > 0.01) {
      return total.toFixed(1) + m.cent + '/kWh (spot ' + (spot * 100).toFixed(1) + m.cent + ' + P2P ' + (bonus * 100).toFixed(1) + m.cent + ')';
    }
    return total.toFixed(1) + m.cent + (this._noP2p ? '/kWh' : '/kWh (spot only, no P2P this period)');
  }

  _render(force) {
    const money = nimbusDispatchMoney(this._hass);
    const hass = this._hass;
    if (!hass) return;
    // Real root cause of "scroll takes a million clicks to move a line"
    // (2026-09-05): the scroll-position restore alone didn't fix this --
    // `set hass()` fires on essentially every state change anywhere in HA,
    // which for a live dashboard can be several times a SECOND. Restoring
    // scrollTop after each rebuild is correct but each rebuild still tears
    // out and recreates the actual scrollable DOM node, which resets the
    // browser's own scroll/momentum physics every single time -- so a
    // mouse-wheel notch or scrollbar click barely gets a chance to move
    // before the next rebuild interrupts it. Real fix: throttle full
    // rebuilds to at most once every 3s. A direct user action (mode click,
    // kill switch, slider release) still re-renders immediately via
    // force=true, so the card never feels unresponsive to something the
    // user actually did -- only background hass churn gets throttled.
    if (this._sliderDragging) return;
    const now = Date.now();
    if (!force && this._lastRenderAt && now - this._lastRenderAt < 3000) {
      if (!this._pendingRenderTimer) {
        const wait = 3000 - (now - this._lastRenderAt);
        this._pendingRenderTimer = setTimeout(() => {
          this._pendingRenderTimer = null;
          this._render(true);
        }, wait);
      }
      return;
    }
    this._lastRenderAt = now;
    const prevWrap = this._built ? this.shadowRoot.querySelector('.ftable-wrap') : null;
    const prevScrollTop = prevWrap ? prevWrap.scrollTop : 0;
    // 2026-09-07: direct household report -- horizontal scroll snapped
    // back to the left on every re-render ("magnetic, pulls to the left
    // every second"). Same real cause as the vertical version this file
    // already fixed (2026-09-05, see this function's own top-of-function
    // comment): every re-render tears out and rebuilds .ftable-wrap's DOM
    // node, resetting its scroll position -- but that earlier fix only
    // ever captured/restored scrollTop, never scrollLeft, so the
    // horizontal axis was still silently broken every ~3s throttled
    // rebuild. Same capture-before/restore-after pattern, just the other
    // axis too.
    const prevScrollLeft = prevWrap ? prevWrap.scrollLeft : 0;

    const modeEnt = this._modeEntity ? hass.states[this._modeEntity] : undefined;
    const mode = modeEnt ? modeEnt.state : 'Self-Consume';
    const armedEnt = this._armedEntity ? hass.states[this._armedEntity] : undefined;
    const armed = armedEnt ? armedEnt.state === 'on' : false;
    const socEnt = this._socEntity ? hass.states[this._socEntity] : undefined;
    const soc = socEnt ? parseFloat(socEnt.state) : 0;
    const minSoc = this._num('number.nimbus_solver_battery_min_soc_percent', 2);
    const maxSoc = this._num('number.nimbus_solver_battery_max_soc_percent', 100);
    const fcEnt = hass.states['sensor.nimbus_solver_battery_forecast'];
    this._noP2p = nimbusDispatchNoP2p(hass, fcEnt);
    const fc = this._viewRows(fcEnt);
    const p0 = fc[0];
    const solverStatus = fcEnt ? (fcEnt.attributes.status || '?') : '?';
    const clamped = fcEnt ? fcEnt.attributes.n_clamped_periods : undefined;
    const solveSecs = fcEnt ? fcEnt.attributes.solve_seconds : undefined;
    const generatedAt = fcEnt ? fcEnt.attributes.generated_at : undefined;
    const healthChips = this._healthChecks.map((h) => ({label: h.label || h.entity, ent: hass.states[h.entity]}));

    let dir = 'NO PLAN YET', dirColor = '#9aa0ac', reasoning = 'No Solver plan yet.', bkw = 0, isIdle = true;
    // Direct household correction (2026-09-05): a single bare "5.7 kW" next
    // to the status heading was ambiguous -- "no one knows" what it means.
    // When set (real/disarmed branch only, where the number is genuinely
    // measured rather than a clearly-labeled plan like "PLANNED DISCHARGE"),
    // this replaces the single value with real grid/solar/battery shown
    // together so the number is never ambiguous again.
    let kwTriple = null;

    // Real dichotomy (2026-09-05, direct household design): ARMED is the
    // master kill switch -- disarmed means nothing below is followed at
    // all, exactly matching HAEO's own single on/off automation toggle.
    // Once armed, "Automatic" mode blindly follows the Nimbus Solver's own
    // plan (labeled PLANNED, same computation as before this change) --
    // any other mode is a genuine MANUAL override and must never claim to
    // be following the plan, even though the gauge/chart above still show
    // what the plan IS for reference. This card's own kill switch is a
    // LOCAL, devhub-only rehearsal (input_boolean.devhub_nimbus_dispatch_
    // armed_rehearsal) -- devhub has no inverter, so arming it here can
    // never move anything real. The real switch is NUC1's own
    // input_boolean.nimbus_live_dispatch_armed, gating the already-built
    // automation.nimbus_live_dispatch, unchanged and untouched by this
    // card -- deploying "for real" means reusing that automation exactly
    // as it already exists, not building a new one.
    if (!armed) {
      // Second direct household correction (2026-09-05): the big status
      // heading shouldn't say "DISARMED" at all -- that's already shown by
      // the small ARMED/DISARMED pill next to the kill switch. This
      // heading's job is to describe what the real house is ACTUALLY doing
      // right now, same as it does for every other mode -- CHARGING (SOLAR),
      // CHARGING (GRID), DISCHARGING, or SELF-CONSUME, read from real, live
      // measured sensors (never the Solver's plan, since dispatch is off).
      // nimbus #1570: every power entity through the shared converter
      // (battery, grid and EV were read raw; a W sensor read as kW).
      const realBatt = this._numAsKw(this._battEntity, 0) * this._battSign();
      const realGrid = this._numAsKw(this._gridEntity, 0) * this._gridSign;
      const realSolarKw = this._numAsKw(this._solarEntity, 0);
      const realEv = this._evEntity ? this._numAsKw(this._evEntity, 0) : 0;
      bkw = realBatt;
      kwTriple = {grid: realGrid, solar: realSolarKw, batt: realBatt};
      const evActive = realEv > 0.05;
      isIdle = Math.abs(realBatt) <= 0.05 && !evActive;
      if (realBatt > 0.05) {
        dir = 'DISCHARGING' + (evActive ? ' + EV CHARGING' : ''); dirColor = '#3ddc84';
      } else if (realBatt < -0.05) {
        // Real bug, 2026-09-06 (household live report): a flat 0.05kW
        // grid threshold correctly detects genuine nighttime grid-charge
        // (solar=0) but mislabels a high-solar day's own measurement
        // noise/rounding as "CHARGING (GRID)" -- confirmed live: 8.7kW
        // solar, 4.7kW charging, 0.2kW grid (>0.05 threshold) labeled
        // GRID when NUC1's own card correctly showed SOLAR for the
        // identical real, mirrored sensors. Grid must now also be a real
        // fraction of whatever solar is producing, not just above the
        // absolute noise floor -- at solar=0 this reduces to the exact
        // same nighttime behaviour as before (realSolarKw*0.05 = 0).
        const fromGrid = realGrid > 0.05 && realGrid > realSolarKw * 0.05;
        dir = (fromGrid ? 'CHARGING (GRID)' : 'CHARGING (SOLAR)') + (evActive ? ' + EV' : '');
        dirColor = fromGrid ? '#4fa3ff' : '#ffb340';
      } else if (evActive) {
        // Battery itself idle, but the EV charger drawing power on its own
        // is still real, genuine "charging" activity -- direct household
        // ask: this must never collapse into a plain SELF-CONSUME label.
        dir = 'CHARGING (EV)'; dirColor = '#4fa3ff';
      } else {
        dir = 'SELF-CONSUME'; dirColor = '#9aa0ac';
      }
      const battNote = realBatt > 0.05
        ? ('the battery is discharging ' + realBatt.toFixed(1) + ' kW')
        : (realBatt < -0.05 ? ('the battery is charging ' + Math.abs(realBatt).toFixed(1) + ' kW') : 'the battery is idle');
      const evNote = realEv > 0.05 ? (', and the EV charger is drawing ' + realEv.toFixed(1) + ' kW') : '';
      // Direct household correction: drop the meta-commentary about
      // rehearsal/devhub entirely -- just say what's actually happening.
      reasoning = 'Dispatch is off: ' + battNote + evNote + '.';
    } else if (mode === 'Automatic') {
      if (p0) {
      bkw = parseFloat(p0.battery_kw) || 0;
      const sellLabel = this._fmtSell(p0);
      // nimbus issue TBD (real household finding, 2026-09-09): this used
      // to read import_price_raw (the wholesale-only component, no TOU/
      // network fees) -- every "at Xc/kWh" sentence below explains the
      // LP's own real dispatch decision, which is made against the full
      // all-in import_price (the same figure Control Panel's own reading
      // must match what actually governs the plan), not the raw
      // wholesale sliver of it. That mismatch is exactly what a
      // household saw as "Control Panel shows 13.9c, Cost Flex shows
      // 7c" on the same period -- two real numbers, but the wrong one
      // was driving the explanation of a decision made on the other.
      const imp = p0.import_price * 100;
      const solarKw = parseFloat(p0.solar_kw) || 0;
      const loadKw = parseFloat(p0.load_kw) || 0;
      const dischargeKw = bkw > 0 ? bkw : 0;
      const chargeKw = bkw < 0 ? -bkw : 0;
      // Energy balance across all three sources: grid + solar + battery-discharge = load + battery-charge + export.
      const netGrid = loadKw + chargeKw - solarKw - dischargeKw; // >0 => importing, <0 => exporting
      const gridImportKw = Math.max(0, netGrid);
      const gridExportKw = Math.max(0, -netGrid);

      if (bkw > 0.05) {
        isIdle = false;
        if (gridExportKw > 0.05) {
          dir = 'PLANNED DISCHARGE'; dirColor = '#3ddc84';
          reasoning = 'Battery discharging ' + dischargeKw.toFixed(1) + ' kW plus ' + solarKw.toFixed(1) + ' kW solar covers the ' + loadKw.toFixed(1) + ' kW load with ' + gridExportKw.toFixed(1) + ' kW left to export at ' + sellLabel + ' - worth more now than buying it back later at ' + imp.toFixed(1) + money.cent + '/kWh.';
        } else if (gridImportKw > 0.05) {
          dir = 'PLANNED DISCHARGE'; dirColor = '#3ddc84';
          reasoning = 'Battery discharging ' + dischargeKw.toFixed(1) + ' kW plus ' + solarKw.toFixed(1) + ' kW solar still leaves ' + gridImportKw.toFixed(1) + ' kW of the ' + loadKw.toFixed(1) + ' kW load coming from the grid at ' + imp.toFixed(1) + money.cent + '/kWh - the plan still prefers discharging over holding charge here.';
        } else {
          // Real household finding, 2026-09-11: this branch (battery
          // discharging, but grid_export_kw ~0 -- the discharge exactly
          // covers the load and nothing crosses the meter either way)
          // used to still show the plain "PLANNED DISCHARGE" label,
          // identical to the export case above -- confusingly implying
          // a VPP-style export dispatch when the plan is genuinely
          // self-consume-shaped. Confirmed live: the real inverter's
          // own EMS correctly went into Self Consume mode for exactly
          // this plan (see the live-dispatch automation's own matching
          // grid_export_kw check, added the same day), while this card
          // kept showing "PLANNED DISCHARGE" for the identical period --
          // the label and the real hardware mode disagreed. Distinct
          // label (not a plain reuse of "PLANNED SELF-CONSUME", which
          // means the battery is genuinely IDLE, a different real
          // state) so a household can still see the battery is actively
          // moving, just not exporting.
          dir = 'PLANNED DISCHARGE (SELF-CONSUME)'; dirColor = '#9aa0ac';
          reasoning = 'Battery discharging ' + dischargeKw.toFixed(1) + ' kW plus ' + solarKw.toFixed(1) + ' kW solar exactly covers the ' + loadKw.toFixed(1) + ' kW load - no grid import or export needed.';
        }
      } else if (bkw < -0.05) {
        isIdle = false;
        if (gridImportKw < 0.05) {
          dir = 'PLANNED CHARGE (SOLAR)'; dirColor = '#ffb340';
          reasoning = 'Solar (' + solarKw.toFixed(1) + ' kW) covers the ' + loadKw.toFixed(1) + ' kW load with ' + chargeKw.toFixed(1) + ' kW spare charging the battery for free' + (gridExportKw > 0.05 ? (' and ' + gridExportKw.toFixed(1) + ' kW still exported') : '') + ' - no grid import involved.';
        } else {
          let bestSell = -Infinity, bestIdx = -1;
          for (let i = 1; i < fc.length; i++) {
            const v = (parseFloat(fc[i].export_price) || 0) + (parseFloat(fc[i].bonus_price) || 0);
            if (v > bestSell) { bestSell = v; bestIdx = i; }
          }
          const bestSellLabel = bestIdx >= 0 ? this._fmtSell(fc[bestIdx]) : null;
          const bestSellC = bestSell > -Infinity ? bestSell * 100 : null;
          const solarInvolved = solarKw > 0.05;
          dir = solarInvolved ? 'PLANNED CHARGE (SOLAR + GRID)' : 'PLANNED CHARGE (GRID)';
          dirColor = solarInvolved ? '#a78bfa' : '#4fa3ff';
          const solarNote = solarInvolved ? (solarKw.toFixed(1) + ' kW solar plus ') : '';
          if (bestSellC !== null && bestSellC > imp) {
            const hoursAhead = (bestIdx >= 0 && fc[bestIdx].time) ? Math.round((new Date(fc[bestIdx].time).getTime() - new Date(p0.time).getTime()) / 3600000) : null;
            reasoning = solarNote + gridImportKw.toFixed(1) + ' kW of grid import at ' + imp.toFixed(1) + money.cent + '/kWh is charging the battery to store energy the plan expects to sell for up to ' + bestSellLabel + (hoursAhead !== null ? ' around +' + hoursAhead + 'h' : '') + ' - the spread covers the round trip.';
          } else {
            reasoning = solarNote + gridImportKw.toFixed(1) + ' kW of grid import at ' + imp.toFixed(1) + money.cent + '/kWh is charging the battery - current export value (' + sellLabel + ') doesn\'t justify this on price alone, so the solver is likely holding reserve rather than chasing an arbitrage.';
          }
        }
      } else {
        dir = 'PLANNED SELF-CONSUME'; dirColor = '#9aa0ac'; isIdle = true;
        if (gridImportKw > 0.05) {
          reasoning = 'Solar (' + solarKw.toFixed(1) + ' kW) covers part of the ' + loadKw.toFixed(1) + ' kW load, with ' + gridImportKw.toFixed(1) + ' kW topped up from the grid at ' + imp.toFixed(1) + money.cent + '/kWh - battery is idle, neither charging nor discharging.';
        } else if (gridExportKw > 0.05) {
          reasoning = 'Solar (' + solarKw.toFixed(1) + ' kW) exceeds the ' + loadKw.toFixed(1) + ' kW load with ' + gridExportKw.toFixed(1) + ' kW exported at ' + sellLabel + ' - battery is idle, neither charging nor discharging.';
        } else {
          reasoning = 'Solar (' + solarKw.toFixed(1) + ' kW) matches the ' + loadKw.toFixed(1) + ' kW load directly - no grid import/export, battery idle.';
        }
      }
      }
    } else {
      // A genuine manual override -- armed, but explicitly NOT following
      // the Solver's plan. Never borrow the PLANNED reasoning text here,
      // or this silently implies the plan is being followed when it isn't.
      isIdle = (mode === 'Self-Consume' || mode === 'Preserve');
      const manualColors = {'Self-Consume': '#9aa0ac', 'Charge': '#4fa3ff', 'Discharge': '#3ddc84', 'Preserve': '#ffb340'};
      dir = 'MANUAL: ' + mode.toUpperCase();
      dirColor = manualColors[mode] || '#e8eaf0';
      reasoning = 'Manual override selected (' + mode + ') -- this does NOT follow the Nimbus plan shown in the gauge/timeline below. Switch mode back to Automatic to resume following the Solver blindly.';
    }

    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    const gaugePct = clamp((soc - minSoc) / Math.max(1, (maxSoc - minSoc)), 0, 1);
    const gAngle = 180 - gaugePct * 180;
    const gRad = gAngle * Math.PI / 180;
    const gcx = 125, gcy = 125, gr = 95;
    const needleX = gcx + gr * Math.cos(gRad);
    const needleY = gcy - gr * Math.sin(gRad);
    // Colour by position in the real min-max range (not absolute SoC%) so a
    // household with a high min-SoC floor still sees red near ITS OWN empty,
    // not literal 0% -- red near empty, yellow through the middle, green
    // near full (2026-09-05, direct household ask).
    const gaugeColor = gaugePct < 0.15 ? '#ff5a5a' : (gaugePct > 0.85 ? '#3ddc84' : '#ffd54f');
    const gArcLen = Math.PI * gr;

    // Real, always-visible tri-colour gauge track (2026-09-05, direct
    // household correction: "tri coloured as it goes down" -- a single
    // dynamic-colour fill that only ever showed ONE colour at a time was
    // not what was asked for. Same severity-band convention already
    // established elsewhere in this project's gauges (red/yellow/green
    // bands + a needle) -- three fixed arcs spanning the whole track,
    // always rendered regardless of current SoC, with the needle (drawn
    // separately, unchanged) showing where the real value sits among them.
    const gaugeBandDef = [[0, 0.15, '#ff5a5a'], [0.15, 0.85, '#ffd54f'], [0.85, 1, '#3ddc84']];
    const gaugeBands = gaugeBandDef.map(([from, to, color]) => {
      const segLen = (to - from) * gArcLen;
      const offset = -(from * gArcLen);
      return '<path d="M 30 125 A ' + gr + ' ' + gr + ' 0 0 1 220 125" fill="none" stroke="' + color + '" stroke-width="14" stroke-linecap="butt"' +
        ' stroke-dasharray="' + segLen + ' ' + gArcLen + '" stroke-dashoffset="' + offset + '" opacity="0.9"/>';
    }).join('');

    // Direct household ask (2026-09-07, annotated screenshot): the chart
    // only shows 3 real days (72h) now, not the full 96h forecast --
    // fewer days sharing the same horizontal space means each real day
    // gets more width, and the y-axis (below) scales to what's actually
    // visible instead of a possibly-off-screen 4th-day extreme, reading
    // less flat/horizontally-squeezed. This clips a CHART-ONLY view --
    // fc itself stays the full forecast for the table and every other
    // reader below, unaffected.
    const CHART_HORIZON_HOURS = 72;
    const chartCutoffMs = Date.now() + CHART_HORIZON_HOURS * 3600000;
    const fcChart = fc.filter(p => new Date(p.time).getTime() <= chartCutoffMs);
    // Direct household ask (2026-09-07): "timeline numbers need 25% extra
    // height" -- the dispatch-plan chart itself (not the table). 220 -> 275
    // (+25%) directly, simplest possible fix: more real plot height for
    // the same width, no change to width/padding/label spacing.
    const TW = 1000, TH = 275, padL = 46, padR = 20, padT = 16, padB = 34;
    const plotW = TW - padL - padR, plotH = TH - padT - padB;
    const nowMs = Date.now();
    const actual = this._actualHistory || [];
    const times = fcChart.map(p => new Date(p.time).getTime());
    const tMin = actual.length ? Math.min(actual[0][0], times[0] || nowMs) : (times[0] || nowMs - 3600000);
    const tMax = times.length ? times[times.length - 1] : nowMs + CHART_HORIZON_HOURS * 3600000;
    const xOf = t => padL + ((t - tMin) / Math.max(1, (tMax - tMin))) * plotW;
    const maxAbsKw = Math.max(1, ...fcChart.map(p => Math.abs(p.battery_kw || 0)), ...actual.map(a => Math.abs(a[1] || 0)));
    const yZero = padT + plotH * 0.55;
    const yScale = (plotH * 0.42) / maxAbsKw;
    const yOfKw = kw => yZero - kw * yScale;
    const yOfSoc = s => padT + plotH - (s / 100) * plotH;

    let areaPath = '';
    if (fcChart.length) {
      areaPath = 'M ' + xOf(times[0]) + ' ' + yZero;
      fcChart.forEach((p, i) => { areaPath += ' L ' + xOf(times[i]) + ' ' + yOfKw(p.battery_kw || 0); });
      areaPath += ' L ' + xOf(times[times.length - 1]) + ' ' + yZero + ' Z';
    }
    let socPath = '';
    // soc_pct is the SoC at the END of each period: drawn there, so a sale's
    // SoC drop sits under its own period (household, 12 Oct 2026).
    fcChart.forEach((p, i) => { socPath += (i === 0 ? 'M ' : ' L ') + xOf(Math.min(tMax, times[i] + (p.hours || 0) * 3600000)) + ' ' + yOfSoc(p.soc_pct || 0); });
    let actualPath = '';
    actual.forEach((a, i) => { actualPath += (i === 0 ? 'M ' : ' L ') + xOf(a[0]) + ' ' + yOfKw(a[1]); });

    // P2P highlight bands (2026-09-05, direct household ask): shade every
    // period where bonus_price is genuinely active (the incremental P2P
    // premium over spot -- see _fmtSell()'s own comment on this field's
    // semantics), so the P2P window is visible directly on this timeline
    // without cross-referencing the Solver tab. One rect per period rather
    // than merging runs -- adjacent active periods render as one
    // continuous band anyway, and this stays correct even if the P2P
    // window is ever non-contiguous (multiple blocks) in the future.
    let p2pBands = '';
    for (let i = 0; i < fcChart.length; i++) {
      const bonus = parseFloat(fcChart[i].bonus_price) || 0;
      if (bonus <= 0.01) continue;
      const x1 = xOf(times[i]);
      const x2 = xOf(times[i + 1] !== undefined ? times[i + 1] : times[i] + 5 * 60000);
      if (x2 <= x1) continue;
      p2pBands += '<rect x="' + x1 + '" y="' + padT + '" width="' + (x2 - x1) + '" height="' + plotH + '" fill="#ffd54f" opacity="0.14"/>';
    }

    const nowX = xOf(nowMs);
    const hourMarks = [];
    for (let h = 0; h <= CHART_HORIZON_HOURS; h += 3) {
      const t = nowMs + h * 3600000;
      if (t <= tMax) hourMarks.push({x: xOf(t), label: h === 0 ? 'now' : '+' + h + 'h'});
    }

    // Compact top-bar mode selector (2026-09-05, direct household correction,
    // stated repeatedly and finally landed here): the old tall stacked-icon
    // button row (with its own section-label) duplicated exactly what the
    // ARMED/DISARMED pill text already said ("having Self-Consume near the
    // button when Self-Consume has another button nearby is redundant") and
    // cost real vertical space the forecast table below needed. Now a single
    // small inline row of abbreviated chips, living in the top bar itself
    // next to the pill/kill-switch -- the chip's own highlight IS the mode
    // indicator, so the pill no longer repeats the mode name (see below).
    // Order matters here, per direct household correction: Automatic on the
    // LEFT, Self-Consume on the RIGHT -- deliberately so SC (the chip) never
    // sits immediately next to anything else already implying self-consume
    // (e.g. the DISARMED reasoning text), which read as a visual duplicate.
    const modes = ['Automatic', 'Charge', 'Discharge', 'Preserve', 'Self-Consume'];
    const modeAbbr = {'Self-Consume': 'SC', 'Charge': 'CH', 'Discharge': 'DIS', 'Preserve': 'PRE', 'Automatic': 'AUTO'};
    const modeButtons = modes.map(m => (
      '<button class="mode-chip ' + (m === mode ? 'active' : '') + '" data-mode="' + m + '" title="' + m + '">' + modeAbbr[m] + '</button>'
    )).join('');

    const okColor = e => (e && e.state === 'ok') ? '#3ddc84' : '#ff5a5a';
    const statusColor = solverStatus === 'optimal' ? '#3ddc84' : '#ff5a5a';
    const lastSolvedStr = generatedAt ? new window.NimbusHouseDate(generatedAt).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : '?';

    // Risk aversion sliders (2026-09-05, direct household ask, second time --
    // real, live number.nimbus_solver_* entities on THIS devhub instance,
    // confirmed via ha_search before wiring, never the remote_homeassistant
    // mirror_* copies of the same entities. min/max/step (0-1, step 0.05)
    // confirmed live too, not guessed.
    // 2026-09-07, direct household ask ("I need to know it works"):
    // each slider now shows what it's ACTUALLY doing this cycle, not
    // just its own setting -- solver_writer.py's own _risk_aversion_
    // effect_now() (published on this same fcEnt) exposes the real
    // raw-vs-risk-adjusted gap the LP was fed. A nonzero effect is
    // direct proof the slider bit; a genuine 0.00 at a nonzero slider
    // value is equally real proof the forecast band is currently
    // zero-width (nothing to hedge against right now), not a broken
    // control -- both states are shown explicitly rather than the
    // dashboard staying silent on which one is true.
    const riskEffects = (fcEnt && fcEnt.attributes) || {};
    const riskSliders = [
      ['number.nimbus_solver_risk_aversion', 'Load / Solar Risk Aversion', riskEffects.solar_risk_effect_now_kw, 'kW'],
      ['number.nimbus_solver_import_price_risk_aversion', 'Import Price Risk Aversion', riskEffects.import_price_risk_effect_now, '$/kWh'],
      ['number.nimbus_solver_export_price_risk_aversion', 'Export Price Risk Aversion', riskEffects.export_price_risk_effect_now, '$/kWh']
    ].map(([eid, label, effect, unit]) => {
      const ent = hass.states[eid];
      const val = ent ? parseFloat(ent.state) : NaN;
      const known = !isNaN(val);
      const pct = known ? clamp(val, 0, 1) * 100 : 0;
      const hasEffect = typeof effect === 'number';
      const effectStr = hasEffect
        ? (unit === 'kW' ? effect.toFixed(2) + ' kW' : (effect >= 0 ? '+' : '') + (effect * 100).toFixed(2) + money.cent + '/kWh')
        : 'no data yet';
      const effectColor = hasEffect && Math.abs(effect) > 1e-6 ? '#3ddc84' : '#9aa0ac';
      return '<div class="risk-item' + (known ? '' : ' risk-item-unknown') + '">' +
        '<div class="risk-item-head"><span class="label">' + label + '</span><span class="value" data-risk-value="' + eid + '">' + (known ? val.toFixed(2) : '—') + '</span></div>' +
        '<input class="risk-slider" type="range" min="0" max="1" step="0.05" value="' + (known ? val : 0) + '" data-entity="' + eid + '" ' + (known ? '' : 'disabled') + ' style="--risk-pct:' + pct + '%">' +
        '<div class="risk-effect" style="color:' + effectColor + '">live effect this cycle: ' + effectStr + '</div>' +
      '</div>';
    }).join('');

    const tuningStats = [
      ['Min SoC', this._fmtNum(this._num('number.nimbus_solver_battery_min_soc_percent', NaN), 0, '%')],
      ['Max SoC', this._fmtNum(this._num('number.nimbus_solver_battery_max_soc_percent', NaN), 0, '%')],
      ['Capacity', this._fmtNum(this._num('number.nimbus_solver_battery_capacity_kwh', NaN), 1, ' kWh')],
      ['Efficiency', this._fmtNum(this._num('number.nimbus_solver_efficiency_percent', NaN), 0, '%')],
      ['Max Charge', this._fmtNum(this._num('number.nimbus_solver_max_charge_kw', NaN), 1, ' kW')],
      ['Max Discharge', this._fmtNum(this._num('number.nimbus_solver_max_discharge_kw', NaN), 1, ' kW')],
      ['Charge Cost', this._fmtNum(this._num('number.nimbus_solver_charge_cost', NaN), 3, '/kWh')],
      ['Discharge Cost', this._fmtNum(this._num('number.nimbus_solver_discharge_cost', NaN), 3, '/kWh')],
      ['Salvage', this._fmtNum(this._num('number.nimbus_solver_salvage_value', NaN), 2, '/kWh')]
    ];
    const tuningItems = tuningStats.map(([label, value]) =>
      '<div class="tuning-item"><span class="label">' + label + '</span><span class="value">' + value + '</span></div>'
    ).join('');

    // Economics & Quality (2026-09-05, direct household ask: "we cannot
    // see the solver table otherwise without swapping to another view").
    // Pulled from the same sensors the Solver tab's own markdown card
    // reads (sensor.nimbus_solver_battery_forecast's own attributes,
    // sensor.nimbus_solver_quality_report, sensor.p2p_nightly_volume_
    // threshold_kwh) but rendered in this card's own dark tuning-item
    // style, not a bolted-on plain table -- EPR is yesterday's real
    // retrospective score, the P2P threshold is tonight's forward
    // estimate; kept clearly labeled as such rather than implied to be
    // the same kind of number.
    const qrEnt = hass.states['sensor.nimbus_solver_quality_report'];
    const thEnt = this._p2pThresholdEntity ? hass.states[this._p2pThresholdEntity] : undefined;
    const qrOk = qrEnt && !['unavailable', 'unknown', ''].includes(qrEnt.state);
    const thOk = thEnt && !['unavailable', 'unknown', ''].includes(thEnt.state);
    const totalCost = fcEnt ? fcEnt.attributes.total_cost : undefined;
    const p2pMatchFrac = fcEnt ? fcEnt.attributes.p2p_match_fraction : undefined;
    const econStats = [
      // nimbus issue #411 (Mark Purcell): `totalCost !== undefined` only
      // catches the undefined case -- a genuinely infeasible plan's real
      // `total_cost: null` (see #390) passed this guard (`null !==
      // undefined` is true), then parseFloat(null) is NaN and
      // NaN.toFixed(2) renders the literal string "$NaN". `!= null`
      // (loose equality) catches both null and undefined in one check.
      ['Plan Cost (horizon)', totalCost != null ? money.amount + parseFloat(totalCost).toFixed(2) : '—'],
      ['P2P Match', p2pMatchFrac !== undefined ? (parseFloat(p2pMatchFrac) * 100).toFixed(0) + '%' : '—'],
      // nimbus issue #411 (Mark Purcell): sensor.nimbus_solver_quality_
      // report's own `state` is already expressed as a percent (e.g.
      // "-5.76" meaning -5.76%, matching the Regret card's own "Yesterday"
      // tile) -- the `* 100` here was a real double-conversion bug,
      // rendering -576% instead of -5.8%. toFixed(1) (not toFixed(0))
      // to keep the same one-decimal precision the Regret card shows.
      ['EPR (yesterday)', qrOk ? parseFloat(qrEnt.state).toFixed(1) + '%' : '—'],
      ['Real P2P (yesterday)', qrOk ? money.amount + parseFloat(qrEnt.attributes.real_p2p_dollars || 0).toFixed(2) + ' / ' + parseFloat(qrEnt.attributes.real_p2p_volume_kwh || 0).toFixed(1) + 'kWh' : '—'],
      ['Tracking Fidelity', qrOk ? (parseFloat(qrEnt.attributes.tracking_fidelity || 0) * 100).toFixed(0) + '%' : '—']
    ];
    if (this._p2pThresholdEntity) {
      econStats.push(["Tonight's P2P Threshold", thOk ? parseFloat(thEnt.state).toFixed(1) + ' kWh' : '—']);
    }
    const econItems = econStats.filter(([label]) => !(this._noP2p && label.includes('P2P'))).map(([label, value]) =>
      '<div class="tuning-item"><span class="label">' + label + '</span><span class="value">' + value + '</span></div>'
    ).join('');

    // Forecast interval table (2026-09-05). Direct household correction:
    // "make sure the table in control panel has the same slots as
    // markdown table with the same match and breakdowns... just applying
    // your new styling" + "it has to have cost, fees, fit, p2p etc." --
    // this now mirrors devhub's own real "Solver Forecast" markdown card
    // (nimbus-devhub, Forecaster view) EXACTLY: same 10 columns, same
    // math, same TOTAL-row-then-stop-at-midnight behaviour, same P2P
    // field semantics -- only the rendering is this card's own dark
    // styling. Column math, verbatim from that markdown card's own Jinja:
    //   Buy¢  = import_price_raw * 100         (raw commodity price only), or
    //           import_price_before_fees where another source or a guard set
    //           the price of a row that is not consolidated
    //   Fees¢ = (import_price - base) * 100    (TOU/certs on top), where
    //           base is import_price_before_fees where it is published, else
    //           consolidated_import_price on a row whose
    //           import_price_source is "consolidated" (#1786 live), else
    //           import_price_raw. Household, 19 Oct 2026: with
    //           consolidation driving the plan, the old formula showed
    //           consolidation's move as negative "fees".
    //   Cons¢ = (consolidated_import_price - import_price_raw) * 100 on a
    //           consolidated row, blank otherwise, in violet ("option b is
    //           definitely better for transparency... in different
    //           colour please").
    //   Sell¢ = export_price * 100             (plain spot, on its own)
    //   P2P¢  = the matched P2P rate, p2p_rate * 100, with the forecast
    //           share of export matched (p2p_share) beside it, whenever any
    //           P2P is matched -- also when it pays less than spot
    //           (household, 14 Nov 2026: "if P2P exists... golden numbers
    //           should display. PERIOD"). 0 when nothing is matched. A plan
    //           from before p2p_rate falls back to export_price +
    //           bonus_price when bonus_price > 0.01, as before.
    //   Batt  = battery_kw, plus a lightning-bolt suffix when
    //           export_bonus_kw > 0 (this period is genuinely counting
    //           toward the P2P-matched volume).
    //   Grid  = energy balance across the same three sources used
    //           everywhere on this card (grid + solar + discharge = load +
    //           charge + export) -- positive imports, negative exports.
    // Runs from "now" until the forecast's own date rolls over, then
    // renders one bold TOTAL row (today's real P2P $ + Net$ across every
    // period shown) and stops -- identical scope to the markdown card,
    // not an arbitrary row cap.
    const ftFmtTime = (t) => {
      const d = new window.NimbusHouseDate(t);
      return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    };
    const ftDateKey = (t) => {
      const d = new window.NimbusHouseDate(t);
      return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    };
    let ftDate = null, ftDone = false, ftDayNet = 0, ftDayP2p = 0, ftPeriodCount = 0;
    const ftRows = [];
    // Real, live grid reading -- used to prefer measured data over the
    // forecast estimate specifically on the "now" row (direct household
    // ask: "maybe at current time period row?"). Every other row keeps the
    // Solver's own forecast-derived figure, since nothing measured exists
    // for a future period.
    const realGridNow = this._numAsKw(this._gridEntity, NaN) * this._gridSign;
    // nimbus issue #421 (Mark Purcell): the identical real-data-on-the-
    // NOW-row treatment above was never applied to the BATT column --
    // it always showed the Solver's own PLANNED battery_kw, even for
    // the current period, while the big status heading above (and the
    // reasoning text) show the REAL measured, sign-corrected reading.
    // With dispatch disarmed, the plan is a genuine hypothetical that
    // can legitimately disagree with reality in both direction and
    // magnitude -- confirmed live: heading showed "CHARGING (SOLAR)"/
    // -7.0kW while this same row's own BATT cell showed +1.7kW
    // (discharging, by this card's own sign convention) for the exact
    // same instant. Same fix as realGridNow: prefer the real, sign-
    // corrected measured value on the now row only.
    const realBattNow = this._numAsKw(this._battEntity, NaN) * this._battSign();
    for (let idx = 0; idx < fc.length && !ftDone; idx++) {
      const p = fc[idx];
      const pDate = ftDateKey(p.time);
      if (ftDate !== null && pDate !== ftDate) {
        const totalNetClass = ftDayNet < -0.001 ? 'net-pos' : (ftDayNet > 0.001 ? 'net-neg' : '');
        ftRows.push(
          // colspan="2" (Time+Source): spreads this row's own long label
          // across two columns instead of one, same reasoning as before.
          // BUT this alone already broke once (2026-09-07: removing the
          // SOURCE column also removed this colspan, collapsing the
          // label back into Time ALONE and reintroducing the exact
          // "column forced wide by one long cell" bug this was built to
          // prevent -- confirmed live, directly caused a real household
          // report of a mysterious gap after the Time column that had
          // nothing to do with SOURCE at all). `white-space: normal`
          // (overriding table.ftable td's own default `nowrap`) is the
          // real, structural fix on top of the colspan: this specific
          // cell is now allowed to WRAP its own long text across
          // multiple lines instead of forcing ANY column wide to fit it
          // on one line, regardless of how many columns it spans or
          // whether a future edit changes that number again.
          '<tr class="total-row">' +
            // Household, 19 Oct 2026: the long "— <date> TOTAL (shown
            // rows) —" label stretched Time and Source ("crazy ugly"):
            // auto layout shares spare width by each column's longest
            // content. The heading already says "now until midnight".
            '<td colspan="2" style="font-weight:700;">Total</td>' +
            '<td class="num"></td><td class="num col-fees"></td><td class="num col-cons"></td><td class="num"></td>' +
            '<td class="num col-p2p-total"><span class="p2p-pill">+' + money.amount + ftDayP2p.toFixed(2) + '</span></td>' +
            '<td class="num"></td><td class="num"></td><td class="num"></td><td class="num"></td><td class="num"></td>' +
            '<td class="num ' + totalNetClass + '" style="font-weight:700;">' + money.amount + ftDayNet.toFixed(2) + '</td>' +
          '</tr>'
        );
        ftDone = true;
        break;
      }
      ftDate = pDate;
      ftPeriodCount++;
      ftDayNet += parseFloat(p.net_cost) || 0;
      ftDayP2p += (parseFloat(p.bonus_price) || 0) * (parseFloat(p.export_bonus_kw) || 0) * (parseFloat(p.hours) || 0);

      const before = parseFloat(p.import_price_before_fees);
      const consRow = p.import_price_source === 'consolidated'
        && p.consolidated_import_price !== null
        && p.consolidated_import_price !== undefined
        && !isNaN(parseFloat(p.consolidated_import_price));
      const buyC = !consRow && !isNaN(before) ? before * 100 : (parseFloat(p.import_price_raw) || 0) * 100;
      const baseC = !isNaN(before) ? before * 100 : consRow ? parseFloat(p.consolidated_import_price) * 100 : buyC;
      const feesC = ((parseFloat(p.import_price) || 0) * 100) - baseC;
      const consC = consRow ? baseC - buyC : null;
      const consCell = consC === null
        ? ''
        : (consC > 0.05 ? '+' : '') + consC.toFixed(1);
      const spotC = (parseFloat(p.export_price) || 0) * 100;
      const bonusRaw = parseFloat(p.bonus_price) || 0;
      const hasRate = p.p2p_rate !== undefined && p.p2p_rate !== null;
      const rateC = hasRate ? (parseFloat(p.p2p_rate) || 0) * 100 : 0;
      const p2pActive = hasRate ? rateC > 0.1 : bonusRaw > 0.01;
      const p2pFullC = !p2pActive ? 0 : (hasRate ? rateC : spotC + bonusRaw * 100);
      const shareRaw = p.p2p_share;
      const p2pShare = (p2pActive && shareRaw !== undefined && shareRaw !== null)
        ? ' · ' + Math.round((parseFloat(shareRaw) || 0) * 100) + '%'
        : '';
      let bkwRow = parseFloat(p.battery_kw) || 0;
      if (idx === 0 && !isNaN(realBattNow)) bkwRow = realBattNow;
      const battColor = bkwRow > 0.05 ? '#3ddc84' : (bkwRow < -0.05 ? '#4fa3ff' : '#5a6070');
      const bonusKwActive = (parseFloat(p.export_bonus_kw) || 0) > 0;
      const net = parseFloat(p.net_cost) || 0;
      const netClass = net < -0.001 ? 'net-pos' : (net > 0.001 ? 'net-neg' : '');
      const p2pCell = p2pActive
        ? '<span class="p2p-pill">' + p2pFullC.toFixed(1) + p2pShare + '</span>'
        : '<span style="opacity:0.35;">0.0</span>';
      // Source split (Solar vs Grid share of this period's dispatch) --
      // direct household ask to bring this back: "i loved the small bar
      // with yellow and blue percentages... place it between Time and
      // Buy". Real per-period fields already published by the Solver
      // (dispatch_source_a/b_label/_pct) -- not invented, same fields
      // this card used before the markdown-table-parity pass removed it.
      const srcAPct = parseFloat(p.dispatch_source_a_pct);
      const srcBPct = parseFloat(p.dispatch_source_b_pct);
      const hasSource = !isNaN(srcAPct) && !isNaN(srcBPct) && (srcAPct + srcBPct) > 0;
      // nimbus issue #459 (Mark Purcell): the source cell renders both
      // formats in the DOM, and a container-query rule below shows only
      // one at a time -- Raf's 14px split pill (.src-wide) on cards wide
      // enough for it, a 9px split dot (.src-compact) on cards narrow
      // enough that every extra pixel matters. Same solar/grid split-by-
      // percent encoding, same title, just at two different physical
      // sizes. Kept as one HTML path so future edits touch one place.
      const srcTitle = hasSource
        ? nimbusEscape(p.dispatch_source_a_label || 'Solar') + ' ' + srcAPct.toFixed(0) + '% / ' + nimbusEscape(p.dispatch_source_b_label || 'Grid') + ' ' + srcBPct.toFixed(0) + '%'
        : 'no source data';
      const srcSegments = hasSource
        ? '<span class="seg seg-a" style="width:' + srcAPct + '%"></span><span class="seg seg-b" style="width:' + srcBPct + '%"></span>'
        : '';
      const sourceBar =
        '<span class="src-wide">' +
          (hasSource
            ? '<span class="source-bar" title="' + srcTitle + '">' + srcSegments + '</span>'
            : '<span style="opacity:0.3;">—</span>') +
        '</span>' +
        '<span class="src-compact">' +
          '<span class="source-dot' + (hasSource ? '' : ' source-dot-empty') + '" title="' + srcTitle + '">' + srcSegments + '</span>' +
        '</span>';
      // Grid column (direct household ask): energy balance across the same
      // three sources used everywhere else on this card -- grid + solar +
      // discharge = load + charge + export, rearranged to isolate grid.
      // Positive = importing from the grid, negative = exporting to it.
      // On the "now" row specifically, prefer the real measured meter
      // reading over this forecast-derived figure when it's available.
      const loadKwRow = parseFloat(p.load_kw) || 0;
      const solarKwRow = parseFloat(p.solar_kw) || 0;
      const dischargeKwRow = bkwRow > 0 ? bkwRow : 0;
      const chargeKwRow = bkwRow < 0 ? -bkwRow : 0;
      let gridKwRow = loadKwRow + chargeKwRow - solarKwRow - dischargeKwRow;
      if (idx === 0 && !isNaN(realGridNow)) gridKwRow = realGridNow;
      const gridColor = gridKwRow > 0.05 ? '#ffb340' : (gridKwRow < -0.05 ? '#3ddc84' : '#5a6070');
      // nimbus #459: compact-only trader-convention grid colour class
      // (positive = import = green, negative = export = red). Wide
      // rendering keeps the existing solver-perspective inline colour.
      const gridSignClass = gridKwRow > 0.05 ? ' grid-pos' : (gridKwRow < -0.05 ? ' grid-neg' : '');
      ftRows.push(
        '<tr class="' + (idx === 0 ? 'now-row' : '') + '">' +
          // nimbus issue #459: TIME cell carries three inline spans and
          // a container-query rule below shows the right combination for
          // the container width. Wide cards see "HH:MM <now-tag>", narrow
          // cards see just <now-tag> on the now row (HH:MM hidden) and
          // HH:MM on every other row. Non-now rows are the same string
          // either way; the wide/compact difference is only on row 0.
          '<td class="time-col">' +
            '<span class="time-clock">' + ftFmtTime(p.time) + '</span>' +
            (idx === 0
              ? '<span class="time-nowtag-wide now-tag">now</span>' +
                '<span class="time-nowtag-compact now-tag">NOW</span>'
              : '') +
          '</td>' +
          '<td class="source-col col-source">' + sourceBar + '</td>' +
          // nimbus #459: compact @container hides col-source, col-fees,
          // col-p2p, col-net; wide format shows every column. .buy-color
          // and .sell-color are the two colored data cells in compact
          // (red buy, green sell) mirroring the target sample; wide
          // format inherits the ambient text colour instead.
          '<td class="num col-buy buy-color">' + buyC.toFixed(1) + '</td>' +
          '<td class="num col-fees">' + feesC.toFixed(1) + '</td>' +
          '<td class="num col-cons cons-color">' + consCell + '</td>' +
          '<td class="num col-sell sell-color">' + spotC.toFixed(1) + '</td>' +
          '<td class="num col-p2p">' + p2pCell + '</td>' +
          '<td class="num col-load">' + (parseFloat(p.load_kw) || 0).toFixed(1) + '</td>' +
          '<td class="num col-pv">' + (parseFloat(p.solar_kw) || 0).toFixed(1) + '</td>' +
          '<td class="num col-batt" style="color:' + battColor + '; font-weight:600;">' + bkwRow.toFixed(1) + (bonusKwActive ? ' &#9889;' : '') + '</td>' +
          '<td class="num col-grid' + gridSignClass + '" style="color:' + gridColor + ';">' + gridKwRow.toFixed(1) + '</td>' +
          '<td class="num col-soc">' + (parseFloat(p.soc_pct) || 0).toFixed(0) + '%</td>' +
          '<td class="num col-net ' + netClass + '">' + money.amount + net.toFixed(2) + '</td>' +
        '</tr>'
      );
    }
    const forecastRows = ftRows.join('');
    // Fees, Cons and P2P only where they say something (Mark Purcell, 28 Dec 2026).
    // Fees and Cons go by the rows shown: a column of 0.0 says nothing, whatever
    // tomorrow has (Mark Purcell, 29 Dec 2026). The link beside the legend shows
    // them anyway.
    const ftUnused = nimbusDispatchUnusedColumns(fc, (hass.states['sensor.nimbus_solver_config'] || {}).attributes, fc.slice(0, ftPeriodCount))
      .filter((c) => !(c === 'P2P' && this._noP2p));
    let ftAll = false;
    try { ftAll = window.localStorage.getItem('nimbus_all_columns') === '1'; } catch (e) { /* per-viewer only */ }
    const ftHide = (c) => !ftAll && ftUnused.includes(c);
    const FT_ROWS = ftPeriodCount;

    if (!this._built) { this.attachShadow({mode: 'open'}); this._built = true; }

    const html =
      '<style>' +
        /* nimbus issue #400 (Mark Purcell): the right column's grid-track
           minimum (below) and table.ftable's own real min-width used to be
           two independently-hardcoded numbers (460px vs 640px) that
           silently drifted apart -- the actual root cause of #400, not
           just "the wrong number." A single custom property is now the
           one real source of truth for "how wide the forecast table
           actually needs to be"; both the table's own min-width and the
           grid track that has to make room for it reference this SAME
           value, so a future change to the table (an added column, wider
           currency formatting) can never again silently reintroduce this
           exact mismatch in only one of the two places. */
        // 2026-09-07: reduced 640px -> 560px -- 640 was set (issue #400)
        // before #457's own row-padding tightening (7px/12px -> 3px/10px)
        // and this session's SOURCE-column shrink (34px -> 22px bar,
        // tighter padding); 640 had gone stale and was forcing the table
        // wider than its real current content needs, causing an
        // unwanted horizontal scrollbar in the new chart/table
        // side-by-side layout below. Re-verify this value directly
        // (not by feel) if row content changes again.
        ':host { display:block; container-type: inline-size; --ftable-min-width: 780px; }' +
        // nimbus issue #400 follow-up: a screenshot from Mark's real
        // Sections-view dashboard showed forecast-table content stopping
        // hard at the card's own right edge with no visible scrollbar --
        // not what .ftable-wrap's own overflow-x:auto should produce if
        // it were genuinely containing the overflow. .card itself had no
        // overflow containment of its own, meaning IF anything upstream
        // (grid track sizing, an unusual Sections-view width computation)
        // ever renders a descendant wider than intended, that overflow
        // has nothing stopping it from visually bleeding past the card's
        // own rounded border into the surrounding dashboard, instead of
        // being contained and left to whichever inner element's own
        // overflow-x:auto SHOULD be handling it. This is a real, always-
        // worth-having defensive backstop regardless of whether it's the
        // exact mechanism in Mark's case (still being confirmed against
        // his real rendered width) -- converts "content bleeds past the
        // card into the dashboard" into, at worst, "content is clipped at
        // the card's own edge," never a broken-looking layout escape.
        '.card { background: radial-gradient(circle at 15% 0%, #1c2433 0%, #0f131b 60%), linear-gradient(160deg, #14181f 0%, #0d1016 100%);' +
          ' border: 1px solid rgba(255,255,255,0.06); border-radius: 20px; padding: 26px 30px 24px; color: #e8eaf0;' +
          ' font-family: var(--paper-font-body1_-_font-family, sans-serif); box-shadow: 0 8px 32px rgba(0,0,0,0.45); overflow-x: hidden;}' +
        '.top-row { display:flex; align-items:flex-start; justify-content:space-between; gap: 24px; flex-wrap: wrap; }' +
        '.title-row { display:flex; align-items:center; gap: 18px; flex-wrap: wrap; }' +
        '.title { font-size: 1.5em; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; opacity: 0.95; }' +
        '.subtitle { font-size: 1.15em; opacity: 0.5; margin-top: 4px; }' +
        '.mode-pill { font-size: 1.0em; padding: 6px 14px; border-radius: 20px; font-weight:700; letter-spacing:0.06em;' +
          ' background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.1); white-space: nowrap; }' +
        '.mode-chip-row { display:flex; gap: 6px; flex-wrap: wrap; }' +
        '.bview-row { margin: 4px 0 6px; }' +
        '.mode-chip { background: rgba(255,255,255,0.03); border: 1.5px solid rgba(255,255,255,0.1); border-radius: 10px;' +
          ' padding: 6px 11px; color: #cfd3dc; font-size: 0.95em; font-weight: 700; letter-spacing: 0.03em;' +
          ' cursor: pointer; transition: all 0.2s ease; }' +
        '.mode-chip:hover { background: rgba(255,255,255,0.08); border-color: rgba(255,255,255,0.22); }' +
        '.mode-chip.active { background: rgba(79,163,255,0.18); border-color: #4fa3ff; color: #fff; box-shadow: 0 0 10px rgba(79,163,255,0.3); }' +
        '.mode-chip[data-mode="Automatic"].active { background: rgba(61,220,132,0.18); border-color: #3ddc84; box-shadow: 0 0 10px rgba(61,220,132,0.35); }' +
        '.kill-switch { display:flex; align-items:center; gap: 10px; cursor: pointer; user-select: none; flex-shrink: 0; }' +
        '.kill-switch .label { font-size: 1.1em; font-weight: 700; letter-spacing: 0.05em; }' +
        '.kill-switch .track { width: 56px; height: 30px; border-radius: 15px; position: relative; transition: background 0.2s ease;' +
          ' border: 1.5px solid rgba(255,255,255,0.15); }' +
        '.kill-switch .knob { width: 24px; height: 24px; border-radius: 50%; background: #fff; position: absolute; top: 2px; transition: left 0.2s ease;' +
          ' box-shadow: 0 1px 4px rgba(0,0,0,0.4); }' +
        '.hero { display:flex; align-items:center; gap: 40px; margin: 16px 0 8px; flex-wrap: wrap; width: 100%; }' +
        '.hero svg { width: 100%; max-width: 300px; height: auto; flex-shrink: 0; }' +
        '.gauge-status { text-align:left; flex-shrink: 0; max-width: 260px; }' +
        '.gauge-status .dir { font-size: 1.7em; font-weight: 800; letter-spacing: 0.02em; line-height: 1.15; }' +
        '.gauge-status .kw { font-size: 1.5em; opacity: 0.75; font-weight: 500; margin-top: 2px; }' +
        '.kw-triple { display:flex; flex-direction:column; gap: 2px; font-size: 1.05em; opacity: 0.85; margin-top: 4px; }' +
        '.kw-triple b { opacity: 0.55; font-weight: 600; margin-right: 4px; }' +
        '.reasoning { font-size: 1.35em; line-height: 1.5; opacity: 0.85; flex: 1 1 300px; min-width: 260px; }' +
        '.range-labels { display:flex; justify-content:space-between; font-size: 1.05em; opacity: 0.5; width: 250px; margin-top: 4px; }' +
        '.section-label { font-size: 1.05em; text-transform: uppercase; letter-spacing: 0.09em; opacity: 0.5; margin: 22px 0 8px; }' +
        // 2026-09-07, direct household instruction after four failed
        // content-aware formulas (fixed 2fr/1fr + breakpoint, flexbox,
        // grid+minmax(max-content,1fr), grid+"1fr max-content"): design
        // the CONTAINERS first, fixed at exactly 2/3 and 1/3 of the
        // row, and place each object inside its own box -- rather than
        // trying to make either box grow or shrink to match its
        // content, which is what caused every prior failure (whichever
        // box's content was estimated wrong ended up crushing the
        // other, or overflowing the row).
        //
        // grid-template-columns: 2fr 1fr is a literal, content-BLIND
        // fixed split -- chart-col is always exactly 2/3 of the row,
        // table-col always exactly 1/3, regardless of what's inside
        // either one. `min-width: 0` on both (overriding a CSS Grid
        // item's own default auto-min-size, which is otherwise its
        // content's max-content width and WOULD silently override the
        // fr split for whichever side has more content) is what makes
        // this actually hold: without it, table-col's real content
        // would still force it wider than 1/3 the moment that content
        // exceeds a third of the row, the exact failure mode from every
        // earlier attempt tonight. With it, table-col is a true, fixed
        // 1/3-width box; if table.ftable's real content is wider than
        // that box, .ftable-wrap's own overflow-x:auto scrolls WITHIN
        // that box only -- it can never crush the chart or push the
        // page/card wider. Same real tradeoff as the very first
        // attempt tonight (a fixed fraction can mean an internal table
        // scrollbar on a content-heavy render), but now bounded and
        // contained instead of distorting the whole row's geometry.
        '.chart-table-grid { display:block; }' +
        '.chart-col, .table-col { min-width: 0; }' +
        // Household, 19 Oct 2026, adding Cons¢: "no scrolling please...
        // make the table wider at the cost of the plan getting narrower on
        // the left". The table's track can never shrink below its own
        // --ftable-min-width, so it never scrolls sideways; the chart gives
        // up the width instead. Two columns
        // only from 1150px: 320 (chart floor) + 28 (gap) + 780
        // (--ftable-min-width) + margin; narrower cards stack, table at
        // full width. Redo this sum if --ftable-min-width changes.
        '@container (min-width: 1150px) {' +
          '.chart-table-grid { display:grid; grid-template-columns: minmax(320px, 1fr) minmax(var(--ftable-min-width), max-content); gap: 20px 28px; align-items:stretch; }' +
        '}' +
        // Direct household ask (2026-09-07): chart should stretch down
        // to fill whatever vertical space table-col's own (taller) row
        // count gives it, not sit at a fixed aspect-ratio height with
        // empty space below. align-items:stretch above makes chart-col
        // itself match table-col's height; chart-col is flex-column so
        // .timeline-wrap can flex:1 to fill THAT; the svg's own
        // height:100% (was auto) plus preserveAspectRatio="none" (set
        // where the svg is built, not here) is what actually stretches
        // the drawn chart to fill the taller box instead of
        // letterboxing at its own fixed 1000:275 ratio.
        '.chart-col { display:flex; flex-direction:column; }' +
        '.timeline-wrap { width: 100%; flex: 1; min-height: 0; overflow-x: auto; }' +
        '.timeline-wrap svg { width: 100%; height: 100%; display: block; min-width: 480px; }' +
        '.legend { display:flex; gap: 20px; font-size: 1.05em; opacity: 0.65; margin-top: 8px; flex-wrap: wrap; }' +
        '.legend span { display:inline-flex; align-items:center; gap:6px; }' +
        '.legend .dot { width:10px; height:10px; border-radius:50%; display:inline-block; }' +
        '.footer { display:flex; gap: 24px; flex-wrap: wrap; margin-top: 20px; padding-top: 16px; border-top: 1px solid rgba(255,255,255,0.06);' +
          ' font-size: 1.15em; opacity: 0.78; align-items: center; }' +
        '.chip { display:inline-flex; align-items:center; gap:7px; }' +
        '.chip .dot { width:9px; height:9px; border-radius:50%; display:inline-block; }' +
        '.solve-now-btn { margin-left: auto; background: rgba(79,163,255,0.14); border: 1.5px solid rgba(79,163,255,0.4); color: #cfe4ff;' +
          ' border-radius: 8px; padding: 6px 14px; font-size: 0.9em; font-weight: 700; letter-spacing: 0.02em; cursor: pointer; transition: background 0.15s ease; }' +
        '.solve-now-btn:hover:not(:disabled) { background: rgba(79,163,255,0.26); }' +
        '.solve-now-btn:disabled { opacity: 0.6; cursor: not-allowed; }' +
        '.tuning-row { display:flex; gap: 28px; flex-wrap: wrap; margin-top: 18px; padding-top: 16px; border-top: 1px solid rgba(255,255,255,0.06); align-items: center; }' +
        '.tuning-item { display:flex; flex-direction:column; gap: 3px; }' +
        '.tuning-item .label { font-size: 1.0em; text-transform: uppercase; letter-spacing: 0.07em; opacity: 0.45; }' +
        '.tuning-item .value { font-size: 1.4em; font-weight: 600; }' +
        '.tuning-link { margin-left: auto; font-size: 1.15em; color: #4fa3ff; text-decoration: none; align-self: center; }' +
        '.tuning-link:hover { text-decoration: underline; }' +
        '.risk-row { display:flex; gap: 28px; flex-wrap: wrap; margin: 4px 0 18px; }' +
        '.risk-item { display:flex; flex-direction:column; gap: 6px; min-width: 200px; flex: 1 1 220px; }' +
        '.risk-item-unknown { opacity: 0.4; }' +
        '.risk-item-head { display:flex; justify-content:space-between; align-items:baseline; font-size: 1.1em; }' +
        '.risk-item-head .label { text-transform: uppercase; letter-spacing: 0.05em; font-size: 0.82em; opacity: 0.55; }' +
        '.risk-item-head .value { font-weight: 700; font-size: 1.15em; color: #4fa3ff; }' +
        '.risk-slider { -webkit-appearance: none; appearance: none; width: 100%; height: 6px; border-radius: 3px; cursor: pointer;' +
          ' background: linear-gradient(90deg, #4fa3ff var(--risk-pct, 0%), rgba(255,255,255,0.08) var(--risk-pct, 0%)); outline: none; }' +
        '.risk-slider::-webkit-slider-thumb { -webkit-appearance: none; width: 18px; height: 18px; border-radius: 50%; background: #fff;' +
          ' border: 3px solid #4fa3ff; cursor: pointer; box-shadow: 0 1px 4px rgba(0,0,0,0.5); }' +
        '.risk-slider::-moz-range-thumb { width: 18px; height: 18px; border-radius: 50%; background: #fff; border: 3px solid #4fa3ff; cursor: pointer; }' +
        '.risk-slider:disabled { cursor: not-allowed; }' +
        '.risk-effect { font-size: 0.85em; opacity: 0.75; font-variant-numeric: tabular-nums; }' +
        // nimbus issue #456 (Mark Purcell): only ~11 of 142 real periods
        // were visible per screenful -- max-height raised (more rows fit
        // before scrolling) and td padding tightened (each row itself
        // takes less vertical space) together, not just one or the other,
        // since either alone still leaves most of a 142-row table below
        // the fold.
        // nimbus issue #459 (Mark Purcell): .ftable-wrap is itself a
        // size container so the table swaps to a compact 5ch-TIME +
        // 1ch-SOURCE-dot + fixed-layout format when the wrap's own
        // available width drops below ~500px (phone-width card, the case
        // Raf's font-size + Time-col fix in v0.94.157/.158 still leaves
        // clipped). Wide cards keep Raf's format unchanged.
        '.ftable-wrap { width: 100%; overflow-x: auto; overflow-y: auto; max-height: 640px; margin-top: 4px; border-radius: 12px; border: 1px solid rgba(255,255,255,0.06); }' +
        // Default: wide format (Raf). Show the pill, hide the dot;
        // show the inline lowercase "now" tag, hide the compact NOW.
        '.src-wide { display: inline-flex; vertical-align: middle; }' +
        '.src-compact { display: none; }' +
        '.time-clock { }' +
        '.time-nowtag-wide { display: inline; }' +
        '.time-nowtag-compact { display: none; }' +
        '.ftable-note { font-size: 1.0em; opacity: 0.45; margin: 0 0 6px; }' +
        // Household, 19 Oct 2026 ("the table still wastes space... the left
        // plan gets larger again"; then "squished... you need at least
        // another 25%"): the table's track is its own max-content width,
        // never below --ftable-min-width (780px), so it is neither stretched
        // nor squeezed and the chart takes the rest. .ftable-wrap is no
        // longer a size container (that made its content width count as 0);
        // the compact layout's query now reads the card (:host) instead.
        // The heading and the legend wrap inside the table's width.
        '.table-col > .section-label, .table-col > .ftable-note { width: 0; min-width: 100%; }' +
        // nimbus issue #459 (Mark Purcell) removed width:100% here because
        // back then table.ftable's container was the WHOLE wide panel
        // (uncapped, ~1900px) -- leftover width past the table's real
        // content got redistributed as ugly empty column padding.
        // 2026-09-07: re-added now that the container is different --
        // table-col is a fixed, content-blind 1/3 of the row (see
        // .chart-table-grid's own CSS comment), a modest, STABLE box, not
        // an unbounded panel. Without width:100%, table.ftable sat at its
        // own natural content width inside that box, which on a lighter
        // render (fewer P2P pills, fewer populated columns) left real dead
        // space on both sides while every column stayed packed at its bare
        // minimum -- squished AND wasted space at once, a direct household
        // report. With width:100%, the table always exactly fills its
        // fixed box: on a lighter render the extra width spreads evenly
        // across columns instead of sitting empty; on a heavier render
        // (more real content than the box can hold) min-width plus
        // .ftable-wrap's own overflow-x:auto still floor it and scroll
        // internally, unchanged -- the #459 regression can't recur because
        // the container itself can no longer grow unbounded the way the
        // old full-width single-column layout could.
        // Direct household ask (2026-09-07): whole table font 20%
        // smaller (1.08em -> 0.86em) to help it fit without scrolling,
        // now that the real Time-column bug (not SOURCE, not font size)
        // is fixed -- a genuine, if partial, further reduction on top.
        'table.ftable { border-collapse: collapse; font-size: 0.86em; min-width: var(--ftable-min-width); width: 100%; }' +
        // Cons¢ in violet at every width, the same colour as the Solver
        // tab's Whole Plan table (household, 19 Oct 2026: "in different
        // colour please"; then "not in purple like the other markdown").
        'table.ftable td.cons-color, table.ftable th.cons-color { color: violet; }' +
        'table.ftable thead th { text-align: left; text-transform: uppercase; letter-spacing: 0.06em; font-size: 0.85em; opacity: 0.5;' +
          ' font-weight: 600; padding: 6px 10px; border-bottom: 1px solid rgba(255,255,255,0.1); position: sticky; top: 0; background: #14181f; }' +
        'table.ftable thead th.num { text-align: right; }' +
        // nimbus issue #456: 7px 12px sized each row for something denser
        // than one line of 1-2 digit numbers -- 3px 10px keeps every
        // value comfortably legible while roughly halving row height, and
        // .num gets an even tighter 6px horizontal since a short number
        // needs far less side margin than a text label does.
        'table.ftable td { padding: 3px 10px; border-bottom: 1px solid rgba(255,255,255,0.04); white-space: nowrap; }' +
        'table.ftable td.num { text-align: right; font-variant-numeric: tabular-nums; padding-left: 6px; padding-right: 6px; }' +
        // Direct household ask: Time read as a "huge wide column" --
        // real cause was the total-row's own long label sharing this
        // column (fixed above via colspan), not the short "14:30 now"
        // values themselves. This padding tightens it further now that
        // nothing else is forcing it wide.
        'table.ftable th.time-col, table.ftable td.time-col { padding-left: 8px; padding-right: 8px; }' +
        // Direct household ask (2026-09-07): narrower still, but bar
        // width and font must NOT change -- padding is the only
        // remaining knob.
        'table.ftable th.source-col, table.ftable td.source-col { padding-left: 2px; padding-right: 2px; }' +
        // "Source" (uppercase + 0.06em letter-spacing, same as every
        // other header) is itself wider than the 14px bar below it --
        // dropping letter-spacing and shrinking the font specifically
        // for this one header keeps the real word instead of
        // abbreviating it, while still actually fitting tight.
        'table.ftable th.source-col { letter-spacing: 0; font-size: 0.72em; }' +
        'table.ftable tbody tr:nth-child(even) { background: rgba(255,255,255,0.02); }' +
        'table.ftable tbody tr:hover { background: rgba(79,163,255,0.08); }' +
        'table.ftable td.net-pos { color: #3ddc84; }' +
        'table.ftable td.net-neg { color: #ff7a7a; }' +
        'table.ftable tr.now-row td { background: rgba(255,77,141,0.07); border-bottom-color: rgba(255,77,141,0.15); }' +
        'table.ftable tr.now-row td:first-child { border-left: 2px solid #ff4d8d; }' +
        'table.ftable tr.total-row td { background: rgba(255,213,79,0.06); border-top: 1px solid rgba(255,213,79,0.25); border-bottom: 1px solid rgba(255,213,79,0.25); }' +
        '.now-tag { font-size: 0.78em; text-transform: uppercase; letter-spacing: 0.06em; color: #ff4d8d; opacity: 0.85; margin-left: 4px; }' +
        'table.no-p2p .col-p2p, table.no-p2p .col-p2p-total, table.no-fees .col-fees, table.no-cons .col-cons { display: none; }' +
        '.ft-columns { background: none; border: 0; padding: 0; font: inherit; color: #4fa3ff; cursor: pointer; text-decoration: underline; }' +
        '.p2p-pill { display: inline-block; background: rgba(255,213,79,0.16); color: #ffd54f; border: 1px solid rgba(255,213,79,0.35);' +
          ' border-radius: 10px; padding: 1px 9px; font-weight: 700; font-size: 0.92em; }' +
        // nimbus issue #456: 56px gave the SOURCE indicator noticeably
        // more visual weight than the numeric columns beside it -- 34px
        // still reads clearly as a two-segment bar (its own title
        // attribute carries the exact solar/grid % on hover) at a width
        // closer to what a numeric column actually needs.
        // Direct household ask (2026-09-07): table needed a horizontal
        // scrollbar in the new 2/3+1/3 layout -- SOURCE was still sized
        // for the old wider row padding, not #457's tightened one.
        // 34px -> 22px plus tighter column padding (matches .num's own
        // 6px, was the default 10px td padding) directly reduces the
        // table's real minimum content width instead of growing the
        // grid share to compensate.
        // 2026-09-07: 22px still wasn't narrow enough -- confirmed live,
        // still scrolling. 14px, no more shrinking room without losing
        // the two-segment bar shape entirely.
        // Household, 19 Oct 2026: the bar was "tiny" in a wide column. The
        // table's grid track is now floored at --ftable-min-width, so the
        // squeeze that forced 14px is gone: the bar fills its cell.
        '.source-bar { display: flex; width: 100%; min-width: 28px; height: 7px; border-radius: 3px; overflow: hidden; background: rgba(255,255,255,0.06); }' +
        '.source-bar .seg-a { background: #ffb340; }' +
        '.source-bar .seg-b { background: #4fa3ff; }' +
        // nimbus #459: in-row split dot for the compact format. Same
        // orange/blue solar/grid split as the wide pill, in a ~9px
        // circle -- fits inside a 1ch column and stays visible with the
        // legend colour scheme.
        '.source-dot { display: inline-flex; width: 9px; height: 9px; border-radius: 50%; overflow: hidden; background: rgba(255,255,255,0.06); vertical-align: middle; }' +
        '.source-dot .seg-a { background: #ffb340; height: 100%; }' +
        '.source-dot .seg-b { background: #4fa3ff; height: 100%; }' +
        '.source-dot-empty { background: rgba(255,255,255,0.08); }' +
        // nimbus #459: narrow-container compact format. Fires when the
        // ftable-wrap resolves below 500px (phone cards, ~360-412px
        // real). Every rule inside this block only applies then;
        // wide-card rendering is unchanged.
        // Wide-format header spans: name + unit read inline as one token
        // ("Buy\u00a2" / "Load kW"). The unit sits alongside the name with
        // a hair-space; compact stacks them below.
        '.hdr-name, .hdr-unit { display: inline; }' +
        '.hdr-unit { margin-left: 0.15em; }' +
        '@container (max-width: 530px) {' +
          // Auto layout so the browser sizes columns to their content
          // (BUY at 4 digits gets more than SoC at 3). min-width: 0
          // keeps the table from forcing a horizontal scrollbar.
          'table.ftable { table-layout: auto; min-width: 0; width: 100%; }' +
          // Shrink the whole compact table so 8 columns fit inside
          // 290-300px without values overrunning column borders. 0.72em
          // (~10-11px) is the same visual density as the 2026-09-07
          // target sample; values sit inside their cells with margin.
          'table.ftable { font-size: 0.72em; }' +
          // Every cell gets a right border for column separation. Numerics
          // right-align so wider values sit against the border and
          // narrower ones fall short of it, giving visible whitespace.
          'table.ftable td, table.ftable thead th { padding: 4px 3px; text-align: center; border-right: 1px solid rgba(255,255,255,0.15); }' +
          'table.ftable td:last-child, table.ftable thead th:last-child { border-right: none; }' +
          'table.ftable td.num, table.ftable thead th.num { padding-left: 2px; padding-right: 4px; text-align: right; }' +
          // Two-line stacked header: name on top, unit underneath, both
          // centred. Mirrors 2026-09-07 target sample.
          'table.ftable thead th { line-height: 1.1; letter-spacing: -0.01em; vertical-align: middle; text-align: center; }' +
          'table.ftable thead th .hdr-name { display: block; font-weight: 600; }' +
          'table.ftable thead th .hdr-unit { display: block; margin-left: 0; opacity: 0.75; font-weight: 400; }' +
          // TIME: exactly 5ch, centred. Clock hidden on the now row;
          // NOW tag hidden on every other row.
          'table.ftable th.time-col, table.ftable td.time-col { width: 5ch; min-width: 5ch; max-width: 5ch; padding-left: 3px; padding-right: 3px; }' +
          'table.ftable tr.now-row td.time-col .time-clock { display: none; }' +
          'table.ftable td.time-col .time-nowtag-wide { display: none; }' +
          'table.ftable tr.now-row td.time-col .time-nowtag-compact { display: inline; margin-left: 0; font-size: 0.85em; }' +
          // Hide source, fees, p2p, net entirely in compact. Only 8
          // columns render: Time, Buy\u00a2, Sell\u00a2, Load, PV, Batt,
          // Grid, SoC (2026-09-07 target from Mark Purcell).
          'table.ftable th.col-source, table.ftable td.col-source { display: none; }' +
          'table.ftable th.col-fees, table.ftable td.col-fees { display: none; }' +
          'table.ftable th.col-cons, table.ftable td.col-cons { display: none; }' +
          'table.ftable th.col-p2p, table.ftable td.col-p2p { display: none; }' +
          'table.ftable th.col-net, table.ftable td.col-net { display: none; }' +
          // Colored data cells: buy red, sell green. Header font colours
          // match so "Buy\u00a2" and "Sell\u00a2" read as a legend for the
          // two coloured columns.
          'table.ftable td.buy-color { color: #e04a3f; }' +
          'table.ftable th.buy-color { color: #e04a3f; }' +
          'table.ftable td.sell-color { color: #3ddc84; }' +
          'table.ftable th.sell-color { color: #3ddc84; }' +
          // Trader-convention grid colour: positive (import) green,
          // negative (export) red. Overrides the inline solver-
          // perspective colour used in the wide format.
          'table.ftable td.col-grid.grid-pos { color: #3ddc84 !important; }' +
          'table.ftable td.col-grid.grid-neg { color: #e04a3f !important; }' +
        '}' +
        /* Landscape/desktop layout (nimbus issue #391, Mark Purcell): below
           this breakpoint the card stays a single vertical column (the
           original, unchanged mobile/narrow layout). At/above it, the header
           + hero gauge + risk sliders move into a left column alongside the
           timeline + forecast table in a right column, so a wide desktop
           panel view uses the available horizontal space instead of one
           long scroll. Footer/tuning/economics stay full-width below both
           columns either way -- they're already horizontal chip rows, not
           something that benefits from a second column.

           FIXED 2026-09-06 (regression, Mark Purcell): the first version of
           this used `@media (min-width: 900px)`, which measures the BROWSER
           VIEWPORT width, not the card's own rendered width. In a real HA
           dashboard the card sits behind the sidebar/header chrome and any
           dashboard-level column/section sizing -- its own actual available
           width can be well under the full viewport even when the viewport
           itself is plenty wide, so the media query can silently never fire
           depending on window size, sidebar state, or how the dashboard
           view lays this card out, with zero connection to whether the CARD
           ITSELF has room for two columns. Switched to a CSS container
           query instead (`container-type: inline-size` on :host, `@container`
           instead of `@media`) -- this measures the card's own rendered
           width directly, so the two-column layout applies exactly when
           there's genuinely enough room for it, independent of viewport
           size, sidebar, or how any specific dashboard chooses to size this
           card's own container.

           FIXED 2026-09-06 (issue #400, Mark Purcell): the container
           query fired correctly (confirmed live, this fix's own
           container-type/@container are what's being served), but its
           900px breakpoint and the right column's 460px track minimum
           were never reconciled against what that column's own children
           actually need -- `.timeline-wrap svg` and `table.ftable` below
           both carry a real `min-width` of their own (480px/640px), and
           `.col-right { min-width: 0 }` (needed so the grid TRACK itself
           can't force the whole card wider, the mechanism that fixed
           #391) means once the track ends up narrower than 640px, the
           table just overflows/scrolls inside its own `.ftable-wrap`
           instead. Two columns firing on a card that's, say, 950px wide
           gives the right column roughly 460-500px -- comfortably over
           the OLD 460px floor, comfortably under the table's real 640px
           need -- so Mark saw exactly the "fires, but doesn't fit"
           overflow his own issue described, not #391's original
           "never fires at all" failure.

           Fixed at the root, not just with new numbers: two independently
           hardcoded numbers drifting apart is exactly what caused this,
           so patching in another pair of literals that happen to agree
           TODAY would only set up the identical bug for whenever
           table.ftable's own real min-width next changes (an added
           column, wider currency formatting). Instead, the right
           column's grid-track minimum below now reads
           `var(--ftable-min-width)` -- the SAME custom property
           `table.ftable`'s own `min-width` uses (declared once on
           `:host`, above) -- so the two values structurally cannot
           disagree again; change the table's real minimum and the grid
           track that has to make room for it updates automatically.
           (The breakpoint itself has to stay a literal -- `@container`
           size-query conditions don't reliably support `var()` across
           every frontend HA embeds, unlike a plain property value like
           the grid-template-columns line below -- so 1020px is derived
           by hand: 320 (left floor) + 36 (gap) + 640 (--ftable-min-width,
           kept in sync by eye since a query condition can't reference it
           directly) + a 24px safety margin for scrollbar/border
           rounding. If --ftable-min-width above is ever changed, this
           breakpoint needs the same arithmetic redone by hand.)
           Two columns now only ever appear once there's genuinely enough
           real room for both at their own true minimum widths, with zero
           gap between "fires" and "fits". `1.65fr` is unchanged, so on
           any screen wider than the breakpoint the right column still
           grows well past its floor, taking its normal proportional
           share of whatever space is left over -- the floor is only
           ever a minimum, never a ceiling. */
        // 2026-09-07 (household explicit request): the landscape/2-column
        // mode above disliked in practice regardless of available width --
        // reverting to the original single-column stacked layout unconditionally.
        // Deliberately NOT deleting the @container plumbing above
        // (container-type/--ftable-min-width) since nothing else in this
        // file depends on removing it, and it's a smaller diff to just
        // never trigger the grid than to unwind everything that grew
        // around it (#391/#395/#400/#407).
        '.layout-grid { display:block; }' +
        // Household, 3 Nov 2026: the Power Flow tab shows this card's own
        // forecast table beside the flow ("SAME means SAME"), so the table
        // can never drift from the Control Panel's. `table_only: true`
        // hides everything else and lets the table fill the height it is
        // given (--nimbus-ftable-height, set by the flow card).
        (this.config.table_only
          ? '.col-left, .chart-col, .footer .chip, .footer ~ * { display:none !important; }' +
            '.chart-table-grid { display:block !important; }' +
            '.card { padding: 0 0 0 4px !important; background: none !important; border: none !important; box-shadow: none !important; }' +
            // 5 Nov 2026: with no background of its own here, the text and
            // the sticky header follow the theme, as the Power Flow card
            // around it does (near-white on a light theme's white card).
            '.card { color: var(--primary-text-color, #e8eaf0) !important; }' +
            'table.ftable thead th { background: var(--ha-card-background, var(--card-background-color, #14181f)) !important; }' +
            '.footer { border-top: none !important; margin-top: 12px !important; padding-top: 0 !important; }' +
            '.ftable-wrap { max-height: var(--nimbus-ftable-height, 640px) !important; }'
          : '') +
      '</style>' +
      '<div class="card">' +
      '<div class="layout-grid">' +
      '<div class="col-left">' +
        '<div class="top-row">' +
          '<div class="title-row">' +
            '<div><div class="title">Nimbus Dispatch</div></div>' +
          '</div>' +
          '<div style="display:flex; align-items:center; gap:16px; flex-wrap: wrap;">' +
            '<div class="mode-chip-row">' + modeButtons + '</div>' +
            '<div class="mode-pill" style="color:' + dirColor + '">' + (armed ? 'ARMED' : 'DISARMED') + '</div>' +
            '<div class="kill-switch" id="kill-switch">' +
              '<span class="label" style="color:' + (armed ? '#5a6070' : '#e8eaf0') + '">OFF</span>' +
              '<div class="track" style="background:' + (armed ? 'rgba(61,220,132,0.35)' : 'rgba(255,255,255,0.08)') + '; border-color:' + (armed ? '#3ddc84' : 'rgba(255,255,255,0.15)') + '">' +
                '<div class="knob" style="left:' + (armed ? '28px' : '3px') + '; background:' + (armed ? '#3ddc84' : '#fff') + '"></div>' +
              '</div>' +
              '<span class="label" style="color:' + (armed ? '#3ddc84' : '#5a6070') + '">ON</span>' +
            '</div>' +
          '</div>' +
        '</div>' +
        '<div class="hero">' +
          '<svg viewBox="0 0 250 145" preserveAspectRatio="xMidYMid meet">' +
            gaugeBands +
            '<circle cx="' + needleX + '" cy="' + needleY + '" r="8" fill="#fff" stroke="' + gaugeColor + '" stroke-width="3"/>' +
            '<text x="125" y="118" text-anchor="middle" fill="#e8eaf0" font-size="26" font-weight="700">' + soc.toFixed(0) + '%</text>' +
          '</svg>' +
          '<div class="gauge-status">' +
            '<div class="dir" style="color:' + dirColor + '">' + nimbusEscape(dir) + '</div>' +
            (kwTriple
              ? '<div class="kw-triple">' +
                  '<span><b>Grid</b> ' + kwTriple.grid.toFixed(1) + ' kW</span>' +
                  '<span><b>Solar</b> ' + kwTriple.solar.toFixed(1) + ' kW</span>' +
                  '<span><b>Battery</b> ' + kwTriple.batt.toFixed(1) + ' kW</span>' +
                '</div>'
              : '<div class="kw">' + (isIdle ? 'Idle' : Math.abs(bkw).toFixed(1) + ' kW') + '</div>') +
            '<div class="range-labels"><span>' + minSoc + '% floor</span><span>' + maxSoc + '% ceiling</span></div>' +
          '</div>' +
          '<div class="reasoning">' + nimbusEscape(reasoning) + '</div>' +
        '</div>' +
        '<div class="section-label" style="margin:8px 0 6px;">Risk Sliders -- how much the plan hedges against forecast being wrong</div>' +
        '<div class="risk-row">' + riskSliders + '</div>' +
      '</div>' + // .col-left
      '<div class="col-right">' +
      // Fixed 2/3:1/3 containers -- see .chart-table-grid's own CSS
      // comment, above, for why content-aware sizing was abandoned.
      '<div class="chart-table-grid">' +
      '<div class="chart-col">' +
        '<div class="section-label" style="margin-top:0;">Dispatch Plan - next 3 days (plan vs. actual)</div>' +
        // preserveAspectRatio="none" (was xMidYMid meet) -- direct
        // household ask: stretch to fill the taller box .chart-col's
        // own align-items:stretch now gives it, rather than
        // letterboxing at the fixed 1000:TH ratio. Deliberate stretch,
        // not a bug -- this SVG has no circular/square elements whose
        // aspect ratio would look wrong distorted.
        '<div class="timeline-wrap"><svg viewBox="0 0 ' + TW + ' ' + TH + '" preserveAspectRatio="none">' +
          '<defs>' +
            '<linearGradient id="fillGradV4" x1="0" y1="0" x2="0" y2="1">' +
              '<stop offset="0%" stop-color="#3ddc84" stop-opacity="0.55"/>' +
              '<stop offset="45%" stop-color="#3ddc84" stop-opacity="0.08"/>' +
              '<stop offset="55%" stop-color="#4fa3ff" stop-opacity="0.08"/>' +
              '<stop offset="100%" stop-color="#4fa3ff" stop-opacity="0.55"/>' +
            '</linearGradient>' +
          '</defs>' +
          '<line x1="' + padL + '" y1="' + yZero + '" x2="' + (TW - padR) + '" y2="' + yZero + '" stroke="rgba(255,255,255,0.12)" stroke-width="1"/>' +
          p2pBands +
          (areaPath ? '<path d="' + areaPath + '" fill="url(#fillGradV4)" stroke="none"/>' : '') +
          hourMarks.map(m => '<line x1="' + m.x + '" y1="' + padT + '" x2="' + m.x + '" y2="' + (padT + plotH) + '" stroke="rgba(255,255,255,0.05)" stroke-width="1"/>' +
            '<text x="' + m.x + '" y="' + (TH - 12) + '" fill="#e8eaf0" opacity="0.5" font-size="6" text-anchor="middle">' + m.label + '</text>').join('') +
          (actualPath ? '<path d="' + actualPath + '" fill="none" stroke="#ffffff" stroke-width="1.1" stroke-opacity="0.8"/>' : '') +
          (socPath ? '<path d="' + socPath + '" fill="none" stroke="#ffb340" stroke-width="1.6" stroke-dasharray="3 3" stroke-opacity="0.8"/>' : '') +
          '<line x1="' + nowX + '" y1="' + padT + '" x2="' + nowX + '" y2="' + (padT + plotH) + '" stroke="#ff4d8d" stroke-width="1.5"/>' +
          '<circle cx="' + nowX + '" cy="' + padT + '" r="3" fill="#ff4d8d"/>' +
        '</svg></div>' +
        '<div class="legend">' +
          '<span><span class="dot" style="background:#3ddc84"></span>Planned discharge</span>' +
          '<span><span class="dot" style="background:#4fa3ff"></span>Planned charge</span>' +
          '<span><span class="dot" style="background:#ffffff"></span>Actual (measured, last 18h)</span>' +
          '<span><span class="dot" style="background:#ffb340"></span>Planned SoC %</span>' +
          '<span><span class="dot" style="background:#ff4d8d"></span>Now</span>' +
          (this._noP2p ? '' : '<span><span class="dot" style="background:#ffd54f"></span>P2P active</span>') +
        '</div>' +
      '</div>' + // .chart-col
      '<div class="table-col">' +
        '<div class="section-label" style="margin-top:0;">Forecast Intervals -- now until midnight (' + FT_ROWS + ' periods shown)</div>' +
        '<div class="ftable-note">' +
          '<span class="source-bar" style="display:inline-flex; vertical-align:middle; width:28px;"><span class="seg seg-a" style="width:60%"></span><span class="seg seg-b" style="width:40%"></span></span> Source = Solar (orange) / Grid (blue) share &middot; ' +
          ('Buy&cent; = raw commodity price' +
            (ftHide('Fees') ? '' : ' &middot; Fees&cent; = network TOU/certificates on top') +
            (ftHide('Cons') ? '' : ' &middot; Cons&cent; = how far price consolidation moved Buy&cent; (violet, blank when it did not)') +
            (this._noP2p || ftHide('P2P') ? '' : ' &middot; P2P&cent; = real total P2P rate (Sell&cent; + bonus, gold when active, 0 otherwise) &middot; &#9889; = period counts toward tonight\'s matched P2P volume')
          ).replace(/&cent;/g, money.centSign === '\u00a2' ? '&cent;' : ' ' + money.centSign) +
          (ftUnused.length ? ' &middot; Not used here: ' + ftUnused.join(', ') + ' <button type="button" class="ft-columns" id="ft-columns">' + (ftAll ? 'hide' : 'show') + '</button>' : '') +
        '</div>' +
        this._batteryChips(fcEnt) +
        '<div class="ftable-wrap"><table class="ftable' + (this._noP2p || ftHide('P2P') ? ' no-p2p' : '') + (ftHide('Fees') ? ' no-fees' : '') + (ftHide('Cons') ? ' no-cons' : '') + '">' +
          '<thead><tr>' +
            // nimbus #459: each header cell carries a .hdr-name and .hdr-unit
            // span. Wide format shows both inline ("Buy\u00a2" reads as one
            // token); compact stacks them as two lines to keep header
            // width down to the number width itself.
            '<th class="time-col col-time"><span class="hdr-name">Time</span></th>' +
            '<th class="source-col col-source"><span class="hdr-name">Source</span></th>' +
            '<th class="num col-buy buy-color"><span class="hdr-name">Buy</span><span class="hdr-unit">' + money.centSign + '</span></th>' +
            '<th class="num col-fees"><span class="hdr-name">Fees</span><span class="hdr-unit">' + money.centSign + '</span></th>' +
            '<th class="num col-cons cons-color"><span class="hdr-name">Cons</span><span class="hdr-unit">' + money.centSign + '</span></th>' +
            '<th class="num col-sell sell-color"><span class="hdr-name">Sell</span><span class="hdr-unit">' + money.centSign + '</span></th>' +
            '<th class="num col-p2p"><span class="hdr-name">P2P</span><span class="hdr-unit">' + money.centSign + '</span></th>' +
            '<th class="num col-load"><span class="hdr-name">Load</span><span class="hdr-unit">kW</span></th>' +
            '<th class="num col-pv"><span class="hdr-name">PV</span><span class="hdr-unit">kW</span></th>' +
            '<th class="num col-batt"><span class="hdr-name">Batt</span><span class="hdr-unit">kW</span></th>' +
            '<th class="num col-grid"><span class="hdr-name">Grid</span><span class="hdr-unit">kW</span></th>' +
            '<th class="num col-soc"><span class="hdr-name">SoC</span><span class="hdr-unit">%</span></th>' +
            '<th class="num col-net"><span class="hdr-name">Net</span><span class="hdr-unit">' + money.sign + '</span></th>' +
          '</tr></thead>' +
          '<tbody>' + forecastRows + '</tbody>' +
        '</table></div>' +
      '</div>' + // .table-col
      '</div>' + // .chart-table-grid
      '</div>' + // .col-right
      '</div>' + // .layout-grid
        '<div class="footer">' +
          '<span class="chip"><span class="dot" style="background:' + statusColor + '"></span>Solver: ' + nimbusEscape(solverStatus) + (clamped !== undefined ? ' (' + clamped + ' clamped)' : '') + '</span>' +
          '<span class="chip">Solved in ' + (solveSecs !== undefined ? solveSecs + 's' : '?') + ' at ' + lastSolvedStr + '</span>' +
          healthChips.map((h) => '<span class="chip"><span class="dot" style="background:' + okColor(h.ent) + '"></span>' + nimbusEscape(h.label) + '</span>').join('') +
          // Direct household ask (2026-09-07, Mark Purcell via phone):
          // "a button on the control card which calls action solve
          // now... rather than waiting for it to do it all on next
          // cycle." nimbus_load.solve_now already exists as a real,
          // no-argument service (services.yaml) that "reuses the exact
          // same solve path the periodic timer and price-triggered
          // solve both call" (README's own docs) -- this button is
          // pure UI wiring onto an already-real mechanism, not a new
          // one. this._solving guards against a double-click firing a
          // second overlapping call while one is still in flight.
          '<button class="solve-now-btn" id="solve-now-btn" ' + (this._solving ? 'disabled' : '') + '>' +
            (this._solving ? 'Solving…' : 'Solve Now') +
          '</button>' +
        '</div>' +
        // Real household finding: this used to hardcode a devhub-only
        // dashboard path ("/nimbus-devhub/solver") -- the exact same
        // per-household hardcoding class as nimbus issue #364, just a
        // raw href instead of a config field. Since that path doesn't
        // exist on any OTHER install's own dashboard, HA silently fell
        // through to whichever view happened to load by default (HAEO's,
        // on the real household's own system) instead of erroring
        // visibly. Fixed to HA's own universal integration-settings URL
        // (/config/integrations/integration/<domain>) -- this shows
        // every Nimbus hub instance with its real "Configure" action
        // right there, identically on every install, no per-household
        // config needed at all since the domain itself never changes.
        '<div class="tuning-row">' + tuningItems +
          '<a class="tuning-link" href="/config/integrations/integration/nimbus_load">Full Solver settings &rarr;</a>' +
        '</div>' +
        '<div class="section-label" style="margin:18px 0 8px;">Economics &amp; Quality</div>' +
        '<div class="tuning-row" style="border-top:none; padding-top:0; margin-top:0;">' + econItems + '</div>' +
      '</div>';

    // Household, 18 Oct 2026 (phone): "When scrolling down user cannot stop
    // and see data cos page instantly scrolls back up." Every rebuild used
    // to replace the whole shadow DOM, including the forecast table's
    // 640px scroll box -- most of a phone screen -- so the element under
    // the finger was torn out mid-swipe every 3 s. After the first build
    // the new markup is patched onto the existing nodes instead
    // (nimbusPatchChildren): only changed text and attributes are written,
    // and the nodes being scrolled stay where they are.
    if (!this._patched) {
      this.shadowRoot.innerHTML = html;
      this._patched = true;
    } else {
      const tpl = document.createElement('template');
      tpl.innerHTML = html;
      nimbusPatchChildren(this.shadowRoot, tpl.content);
    }
    // Nodes kept by the patch keep their listeners; bind only new ones.
    if (!this._bound) this._bound = new WeakSet();
    const fresh = (el) => {
      if (!el || this._bound.has(el)) return false;
      this._bound.add(el);
      return true;
    };

    // Restore the forecast table's own scroll position immediately -- see
    // the comment at the top of _render() for why this is needed at all.
    // Only when the box is a new node. Household, 18 Oct 2026 (iPhone,
    // after the patch shipped): "still resetting. Less dramatic". Writing
    // scrollTop on the node being swiped, even to its own value, stops
    // iOS's momentum scroll, so a kept node is left alone.
    const newWrap = this.shadowRoot.querySelector('.ftable-wrap');
    if (newWrap && newWrap !== prevWrap) {
      if (prevScrollTop) newWrap.scrollTop = prevScrollTop;
      if (prevScrollLeft) newWrap.scrollLeft = prevScrollLeft;
    }

    this.shadowRoot.querySelectorAll('.mode-chip:not(.bview-chip)').forEach(btn => {
      if (fresh(btn)) btn.addEventListener('click', () => this._setMode(btn.dataset.mode));
    });
    this.shadowRoot.querySelectorAll('.bview-chip').forEach(btn => {
      if (fresh(btn)) btn.addEventListener('click', () => this._setBatteryView(btn.dataset.bview));
    });
    const killSwitch = this.shadowRoot.getElementById('kill-switch');
    if (fresh(killSwitch)) killSwitch.addEventListener('click', () => this._toggleArmed());
    const solveNowBtn = this.shadowRoot.getElementById('solve-now-btn');
    if (fresh(solveNowBtn)) solveNowBtn.addEventListener('click', () => this._solveNow());
    const columnsBtn = this.shadowRoot.getElementById('ft-columns');
    if (fresh(columnsBtn)) columnsBtn.addEventListener('click', () => {
      try { window.localStorage.setItem('nimbus_all_columns', window.localStorage.getItem('nimbus_all_columns') === '1' ? '0' : '1'); } catch (e) { /* per-viewer only */ }
      this._clearRenderThrottle();
      this._render();
    });
    this.shadowRoot.querySelectorAll('.risk-slider').forEach(el => {
      if (!fresh(el)) return;
      const valueLabel = () => this.shadowRoot.querySelector('[data-risk-value="' + el.dataset.entity + '"]');
      const startDrag = () => { this._sliderDragging = true; };
      const endDrag = () => {
        this._sliderDragging = false;
        this._setRisk(el.dataset.entity, parseFloat(el.value));
      };
      el.addEventListener('pointerdown', startDrag);
      el.addEventListener('input', () => {
        const label = valueLabel();
        if (label) label.textContent = parseFloat(el.value).toFixed(2);
        el.style.setProperty('--risk-pct', (parseFloat(el.value) * 100) + '%');
      });
      el.addEventListener('change', endDrag);
      // Safety net: if pointerup/change never fires for some reason (e.g. a
      // keyboard-driven change), don't leave the card permanently frozen.
      el.addEventListener('pointerup', () => { setTimeout(() => { this._sliderDragging = false; }, 0); });
    });
  }
}
// Patch `target`'s children to match `source`'s (a parsed template), reusing
// every node whose type and tag still match, so a re-render keeps the nodes
// a user is scrolling, touching or typing into. Replaced only where the
// structure differs. Household phone report, 18 Oct 2026.
// Matching key: tag, id and first class. A section that appears or goes
// above the table (a banner, a note) would otherwise shift every later
// sibling onto the wrong node, and the table's scroll box was rebuilt anyway.
// HACS review (hacs/default#12099, 2 Nov 2026): entity states and card
// config strings are escaped before they go into innerHTML.
function nimbusEscape(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function nimbusPatchKey(n) {
  if (n.nodeType !== 1) return '#' + n.nodeType;
  const cls = (n.getAttribute('class') || '').trim().split(/\s+/)[0] || '';
  return n.nodeName + '#' + (n.getAttribute('id') || '') + '.' + cls;
}

function nimbusPatchChildren(target, source) {
  const want = Array.from(source.childNodes);
  for (let i = 0; i < want.length; i++) {
    const next = want[i];
    let cur = target.childNodes[i];
    if (!cur) {
      target.appendChild(next);
      continue;
    }
    const key = nimbusPatchKey(next);
    if (nimbusPatchKey(cur) !== key) {
      // A matching node further on means the ones before it are gone:
      // remove those, so the match itself is never detached (moving a node
      // loses its scroll position). No match means this one is new.
      let j = -1;
      for (let k = i + 1; k < target.childNodes.length; k++) {
        if (nimbusPatchKey(target.childNodes[k]) === key) { j = k; break; }
      }
      if (j < 0) {
        target.insertBefore(next, cur);
        continue;
      }
      for (let k = i; k < j; k++) target.removeChild(target.childNodes[i]);
      cur = target.childNodes[i];
    }
    if (cur.nodeType !== 1) {
      if (cur.nodeValue !== next.nodeValue) cur.nodeValue = next.nodeValue;
      continue;
    }
    for (const a of Array.from(cur.attributes)) {
      if (!next.hasAttribute(a.name)) cur.removeAttribute(a.name);
    }
    for (const a of Array.from(next.attributes)) {
      if (cur.getAttribute(a.name) !== a.value) cur.setAttribute(a.name, a.value);
    }
    if (cur.tagName === 'INPUT' && cur !== (cur.getRootNode().activeElement)) {
      const v = next.getAttribute('value');
      if (v !== null && cur.value !== v) cur.value = v;
    }
    nimbusPatchChildren(cur, next);
  }
  while (target.childNodes.length > want.length) target.removeChild(target.lastChild);
}

// nimbus #1601: Home Assistant replaces window.customElements with its scoped
// custom-element-registry polyfill shortly after the page starts. A card that
// registers before that swap lands in the browser's native registry, which HA
// no longer reads, so it shows "Custom element doesn't exist" until a refresh
// happens to change the timing (measured: this card at 61 ms, the swap at
// ~500 ms). Register now, then check again once the page has settled and
// register on whichever registry HA uses by then -- as a subclass, because a
// registry refuses a constructor it has already seen. HA's own card waits on
// that registry's whenDefined() and rebuilds the moment this lands.
function nimbusRegisterCard(name, cls) {
  const ensure = () => {
    const registry = window.customElements;
    if (!registry || registry.get(name)) return;
    try {
      registry.define(name, class extends cls {});
    } catch (_e) {
      // registered meanwhile by another copy of this card: nothing to do
    }
  };
  try {
    customElements.define(name, cls);
  } catch (_e) {
    // already registered (an older copy of this card loaded first)
  }
  for (const ms of [0, 100, 500, 1500, 5000, 15000]) setTimeout(ensure, ms);
  window.addEventListener("load", ensure, { once: true });
}

nimbusRegisterCard('nimbus-dispatch-card-v4', NimbusDispatchCardV4);
window.customCards = window.customCards || [];
window.customCards.push({ type: 'nimbus-dispatch-card-v4', name: 'Nimbus Dispatch Card v4', description: 'Unified Nimbus mode control, live decision gauge, dispatch timeline, and tuning stats' });
