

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

/**
 * Topology Card — a real SVG power-flow diagram: Switchboard, 2 Inverters
 * (each with PV strings + battery towers), auto-discovered Loads, whole-
 * house readout.
 *
 * v9, 2026-08-23 -- Import/export price now also auto-detected, from
 * Nimbus's own Solver config (see _discoverPriceFromSolverConfig()'s
 * own header comment) rather than the Switchboard wizard's separate
 * price fields. Direct household correction after the Switchboard
 * wizard's saved price fields were found pointing at stale, no-longer-
 * used Amber sensors: "ur job was ot use what was input into nimbus" --
 * the Solver's own Grid step already asks for and stores the correct
 * price sensors (LocalVolts, not Amber, on this household's real
 * system) for its own LP dispatch decisions; duplicating that entry in
 * a second wizard was exactly what let the two drift out of sync. The
 * Switchboard wizard's switchboard_import_price_sensor/
 * switchboard_export_price_sensor fields stay as fallback-only, same
 * treatment v8 already gave grid_meter/battery_power.
 *
 * v8, 2026-08-23 -- Grid and Battery switchboard power are now also
 * auto-discovered, same zero-config-file mechanism as Loads (see
 * _discoverPowerSignalsByRole()'s own header comment): any Nimbus Power
 * Signal subentry with an explicit signal_role of "grid" or "battery"
 * wins over both the Switchboard wizard's own saved fields and the
 * static topology_map.yaml fallback. Direct Mark Purcell critique of
 * the original wizard-only design ("topology card and forecast cards
 * should only rely on nimbus sensors, not other entities from actual
 * devices... you have hard coded all your cb sensors into the cards"),
 * sharpened by the household into the concrete rule this now
 * implements: "nimbus entities should be auto detected by topo card
 * and only the daily summaries should be a part of a wizard." The
 * Switchboard wizard's own switchboard_grid_meter_sensor/
 * switchboard_battery_power_sensor fields are gone as of nimbus
 * v0.72.0 -- kept readable here purely for backward compatibility with
 * an install that saved them before this change.
 *
 * v7, 2026-08-20 -- Loads are no longer a hand-maintained list in
 * topology_map.yaml. Every Nimbus "load" subentry (HWS, pool, an
 * individual circuit breaker -- anything added via the Nimbus hub's own
 * "+ Add" -> Load UI) auto-publishes a forecast sensor named
 * sensor.nimbus_<source_object_id>_forecast, deterministically derived
 * from its own real source sensor's entity_id (see nimbus's own
 * sensor.py:_object_id_from_source -- e.g. sensor.cb_pw_l1_power ->
 * sensor.nimbus_cb_pw_l1_power_forecast) and carries a `subentry_type`
 * attribute distinguishing "load" from "power_signal". _discoverLoads()
 * below scans hass.states for exactly these at EVERY render (no config
 * needed, no redeploy needed) -- add a load in the Nimbus UI, it appears
 * on this card on the very next hass update. "power_signal" subentries
 * (Battery/Solar/Grid/Whole House) are deliberately excluded here --
 * those are already shown elsewhere on this same diagram (the inverter
 * bars, the switchboard bus, the whole-house headline), duplicating them
 * as generic "load" tiles too would be wrong, not just redundant.
 *
 * v6, per direct design feedback:
 * - Every "is this flowing" check now normalizes to watts first
 *   (toWatts()) instead of comparing a raw number against a threshold --
 *   a real bug: sensor.logger_meter_total_active_power reports in kW, so
 *   a genuine 0.6kW/600W reading was failing a ">5" check meant for watts
 *   and showing as idle/no-arrow.
 * - Each inverter is now a tall vertical bar (a smaller, fatter version
 *   of the switchboard bus itself, same visual language) instead of a
 *   small horizontal box. PV strings tap its LEFT side via a perfectly
 *   straight horizontal line at the string's own height (no diagonal
 *   fan-in). The battery chain taps its BOTTOM via a single straight
 *   vertical drop, then chains horizontally -- never a diagonal.
 * - Loads are back to a single column, but each one now gets ONE direct
 *   line straight off the main switchboard bus itself (the bus is
 *   extended to span the full load-list height) -- no intermediate
 *   spine/trunk system at all, since "each is directly wired to the
 *   switchboard" in reality.
 * - Added real daily kWh headlines (whole-house daily load, daily solar
 *   generation, daily battery charge/discharge) sourced from the same
 *   entities already confirmed live on this system's own working
 *   sunsynk-power-flow-card / power-flow-card-plus configs -- not
 *   guessed.
 *
 * Deliberately vanilla JS + hand-laid-out SVG, no framework/build step.
 * Config shape mirrors config/topology_map.yaml exactly.
 *
 * Registration: automatic. As of nimbus issue #79, this file ships
 * bundled with the integration and is served + registered as an extra
 * JS module by frontend.py's own async_register_frontend() -- no
 * manual Settings -> Dashboards -> Resources step, no /local/ copy. Add
 * `type: custom:nimbus-topology-card` to any view; it shows up in the
 * card picker (searchable as "Nimbus") as "Nimbus Topology" (nimbus
 * issue #519 -- renamed from "Topology Card"/"switchboard-topology-
 * card", which had neither "nimbus" in its type nor its picker name).
 * The old `custom:switchboard-topology-card` tag is kept registered as
 * an alias below for one or two releases, for any dashboard already
 * using it.
 */

const NS = "http://www.w3.org/2000/svg";

const COLORS = {
  gridNode: "#d8d8d8",
  gridSell: "#3ac6e8",
  gridImport: "#e0524a",
  solar: "#f0a839",
  inverter: "#c9d94a",
  battery: "#4ac9e0",
  batteryLow: "#e05a5a",
  load: "#c874d1",
  // A circuit's own sub-device, drawing power: a clearly deeper shade of the
  // same purple for its tile, so it reads as part of its circuit (household,
  // 7 Nov 2026; #9a4fb0 was too close). Its value keeps `load`, to stay legible.
  subLoad: "#6a2486",
  bus: "#d8d8d8",
  unavailable: "#454549",
  line: "#454549",
  lineActive: "#f0a839",
  text: "#f2f2f2",
  textDim: "#8a8a8a",
  wh: "#ffd23f",
  // Dedicated live/health indicator (2026-08-16 ask: "green dots on all
  // entities for load so we know they are live... if they go rogue or
  // unavailable or unknown they should turn red") -- deliberately separate
  // from `unavailable` above, which greys out a whole tile's own
  // border/fill (an idle/inactive visual), not an alarm color. This pair
  // is a clean 2-state signal (is the underlying real sensor answering at
  // all right now?) fully decoupled from active/idle, purple/dim, etc.
  healthy: "#3ecf5c",
  unhealthy: "#e0524a",
  // A third real state, distinct from both (2026-08-17, direct ask: "the
  // warning would appear in the topology card... green/red dot?"): the
  // RAW circuit sensor can be perfectly healthy while that same load's
  // own Nimbus FORECAST entity failed to fetch during the Solver's last
  // solve (see nimbus_solver_forecast_writer.py's own fetch_load_
  // forecast_safe() -- individually guarded, defaults to 0.0 rather than
  // crash, but that failure is real and worth surfacing here, not just
  // silently absorbed). Amber, not red -- a stale/missing FORECAST is a
  // real but lesser concern than the raw sensor itself being down.
  forecastWarning: "#e0a83a",
};

// A faint, low-opacity tint over an active node's own dark background --
// full-strength color was reserved for the border/icon/value text, so an
// active node looked identical to an idle one except for a thin outline.
// This adds a second, translucent rect on top of the base fill only when
// active, same shape/corner-radius, no change to any existing element.
// Maps HA's own standard weather condition strings (what any weather.*
// entity's state literally is -- confirmed live against weather.pirateweather
// returning "clear-night") to one of this card's own basic line-art icon
// kinds. Deliberately coarse ("basic" was the ask) -- every condition HA
// defines lands on one of 4 shapes, not a bespoke icon per condition.
const WEATHER_ICON_KIND = {
  "sunny": "sun", "clear-day": "sun", "clear": "sun",
  "clear-night": "moon",
  "partlycloudy": "cloud", "cloudy": "cloud", "fog": "cloud",
  "windy": "cloud", "windy-variant": "cloud", "exceptional": "cloud",
  "rainy": "rain", "pouring": "rain", "lightning": "rain",
  "lightning-rainy": "rain", "hail": "rain", "snowy": "rain", "snowy-rainy": "rain",
};

function fillOverlay(x, y, w, h, rx, color) {
  return svgEl("rect", { x: x - w / 2, y: y - h / 2, width: w, height: h, rx, fill: color, opacity: 0.12 });
}

function svgEl(tag, attrs, children) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== undefined && v !== null) el.setAttribute(k, v);
  }
  for (const child of children || []) el.appendChild(child);
  return el;
}

function numOf(state) {
  if (!state || state.state === "unavailable" || state.state === "unknown") return NaN;
  return parseFloat(state.state);
}

// A price sensor's value in dollars (euro, ...) per kWh, by its own unit:
// 7.32 ct/kWh is 0.0732 (nimbus #2872). The spellings are
// price_intervals.MINOR_UNIT_SPELLINGS; anything else is taken as it stands.
const TOPOLOGY_MINOR_UNITS = ["c", "\u00a2", "ct", "cts", "cent", "cents", "€ct", "ct€", "eurocent", "eurocents", "p", "pence", "\u00f8re", "\u00f6re", "ore", "rp", "rp.", "rappen", "gr", "grosz", "groszy"];
function topologyPrice(state) {
  const unit = String((state && state.attributes && state.attributes.unit_of_measurement) || "").trim().toLowerCase().replace(/ /g, "");
  let scale = 1;
  for (const [per, factor] of [["/kwh", 1], ["/mwh", 0.001]]) {
    if (unit.endsWith(per)) scale = factor * (TOPOLOGY_MINOR_UNITS.includes(unit.slice(0, -per.length)) ? 0.01 : 1);
  }
  return numOf(state) * scale;
}

// Normalizes a power reading to watts before any magnitude/threshold
// comparison -- entities on this system report power in either W or kW
// depending on the sensor, and a raw-number threshold silently breaks
// for whichever unit it wasn't tuned for (confirmed live: a real 0.6kW
// grid reading failed a ">5" check meant for watts).
function topologyPowerScaleToKw(unit) {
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

// nimbus #1570: every power unit via the shared table. No unit keeps
// this card's historical assumption (W), so nothing changes for a
// unit-less sensor.
function toWatts(state) {
  const n = numOf(state);
  if (Number.isNaN(n)) return NaN;
  const unit = state.attributes && state.attributes.unit_of_measurement;
  if (typeof unit !== "string" || !unit.trim()) return n;
  return n * topologyPowerScaleToKw(unit) * 1000;
}

function fmtValue(state) {
  if (!state || state.state === "unavailable" || state.state === "unknown") {
    return { text: "—", healthy: false };
  }
  const num = parseFloat(state.state);
  if (Number.isNaN(num)) return { text: state.state, healthy: true };
  const unit = state.attributes && state.attributes.unit_of_measurement;
  return { text: `${num.toFixed(Math.abs(num) >= 100 ? 0 : 1)}${unit ? " " + unit : ""}`, healthy: true };
}

// Small refined line-art icons -- deliberately NOT emoji.
function icon(kind, cx, cy, size, color) {
  const s = size;
  const g = svgEl("g", { stroke: color, fill: "none", "stroke-width": 1.5, "stroke-linejoin": "round", "stroke-linecap": "round" });
  if (kind === "bolt") {
    g.appendChild(svgEl("path", {
      d: `M ${cx + s * 0.12} ${cy - s} L ${cx - s * 0.5} ${cy + s * 0.15} L ${cx - s * 0.05} ${cy + s * 0.15} L ${cx - s * 0.12} ${cy + s} L ${cx + s * 0.5} ${cy - s * 0.15} L ${cx + s * 0.05} ${cy - s * 0.15} Z`,
      fill: color, stroke: "none",
    }));
  } else if (kind === "sun") {
    g.appendChild(svgEl("circle", { cx, cy, r: s * 0.48 }));
    for (let a = 0; a < 8; a++) {
      const ang = (a / 8) * Math.PI * 2;
      g.appendChild(svgEl("line", {
        x1: cx + Math.cos(ang) * s * 0.68, y1: cy + Math.sin(ang) * s * 0.68,
        x2: cx + Math.cos(ang) * s * 0.98, y2: cy + Math.sin(ang) * s * 0.98,
      }));
    }
  } else if (kind === "battery") {
    g.appendChild(svgEl("rect", { x: cx - s * 0.6, y: cy - s * 0.42, width: s * 1.05, height: s * 0.84, rx: 2 }));
    g.appendChild(svgEl("rect", { x: cx + s * 0.45, y: cy - s * 0.16, width: s * 0.16, height: s * 0.32, fill: color, stroke: "none" }));
  } else if (kind === "house") {
    g.appendChild(svgEl("path", { d: `M ${cx - s} ${cy + s * 0.15} L ${cx} ${cy - s * 0.85} L ${cx + s} ${cy + s * 0.15}` }));
    g.appendChild(svgEl("rect", { x: cx - s * 0.62, y: cy + s * 0.1, width: s * 1.24, height: s * 0.75 }));
  } else if (kind === "moon") {
    // Classic crescent trick: a full circle with a second, offset circle
    // cut out of it via a "hole" path (even-odd fill), stroke-only outline.
    g.appendChild(svgEl("path", {
      d: `M ${cx - s * 0.15} ${cy - s * 0.6}
          A ${s * 0.6} ${s * 0.6} 0 1 0 ${cx - s * 0.15} ${cy + s * 0.6}
          A ${s * 0.45} ${s * 0.45} 0 1 1 ${cx - s * 0.15} ${cy - s * 0.6} Z`,
    }));
  } else if (kind === "cloud") {
    g.appendChild(svgEl("circle", { cx: cx - s * 0.35, cy: cy + s * 0.1, r: s * 0.38 }));
    g.appendChild(svgEl("circle", { cx: cx + s * 0.05, cy: cy - s * 0.12, r: s * 0.48 }));
    g.appendChild(svgEl("circle", { cx: cx + s * 0.48, cy: cy + s * 0.12, r: s * 0.36 }));
    g.appendChild(svgEl("path", {
      d: `M ${cx - s * 0.7} ${cy + s * 0.42} L ${cx + s * 0.85} ${cy + s * 0.42}`,
    }));
  } else if (kind === "rain") {
    g.appendChild(svgEl("circle", { cx: cx - s * 0.35, cy: cy - s * 0.15, r: s * 0.32 }));
    g.appendChild(svgEl("circle", { cx: cx + s * 0.05, cy: cy - s * 0.35, r: s * 0.4 }));
    g.appendChild(svgEl("circle", { cx: cx + s * 0.45, cy: cy - s * 0.15, r: s * 0.3 }));
    g.appendChild(svgEl("path", { d: `M ${cx - s * 0.65} ${cy + s * 0.1} L ${cx + s * 0.75} ${cy + s * 0.1}` }));
    [-0.4, 0, 0.4].forEach((dx) => {
      g.appendChild(svgEl("line", {
        x1: cx + dx * s, y1: cy + s * 0.35, x2: cx + dx * s - s * 0.12, y2: cy + s * 0.7,
      }));
    });
  }
  return g;
}

// nimbus #1702 (household, 11 Oct 2026): the Topology sensors are set in
// Nimbus -> Configure -> Topology diagram settings only. The card used to
// merge its own YAML under the wizard's values field by field, so its editor
// could show sensors that were not in use, and nothing said which was which.
// Where the wizard holds any Topology setting, the card's own `switchboard`
// and `inverters` are ignored and the editor lists them as ignored. An
// install that has never run the wizard keeps using the card's own config.
const TOPOLOGY_SWITCHBOARD_FIELDS = {
  grid_meter: ["switchboard_grid_meter_sensor", "Grid meter"],
  import_price: ["switchboard_import_price_sensor", "Import price"],
  export_price: ["switchboard_export_price_sensor", "Export price"],
  battery_power: ["switchboard_battery_power_sensor", "Battery power"],
  import_energy_daily: ["switchboard_import_energy_daily_sensor", "Grid import, daily"],
  export_energy_daily: ["switchboard_export_energy_daily_sensor", "Grid export, daily"],
  house_load_energy_daily: ["switchboard_house_load_energy_daily_sensor", "House load, daily"],
  solar_energy_daily: ["switchboard_solar_energy_daily_sensor", "Solar, daily"],
  battery_charge_daily: ["switchboard_battery_charge_daily_sensor", "Battery charge, daily"],
  battery_discharge_daily: ["switchboard_battery_discharge_daily_sensor", "Battery discharge, daily"],
};

// The wizard's switchboard in the card's own keys; empty fields are null.
function topologyWizardSwitchboard(attrs) {
  const raw = (attrs && attrs.switchboard) || {};
  const out = {};
  for (const key in TOPOLOGY_SWITCHBOARD_FIELDS) {
    out[key] = raw[TOPOLOGY_SWITCHBOARD_FIELDS[key][0]] || null;
  }
  return out;
}

// True when the wizard holds any Topology setting at all.
function topologyWizardHolds(attrs) {
  if (!attrs) return false;
  if ((attrs.power_sources || []).length) return true;
  return Object.values(topologyWizardSwitchboard(attrs)).some((v) => v);
}

// The card config's own Topology entries that the wizard overrides, as
// readable names ("switchboard.grid_meter", "inverters").
function topologyIgnoredEntries(config, attrs) {
  if (!topologyWizardHolds(attrs)) return [];
  const out = [];
  const sb = (config && config.switchboard) || {};
  for (const key of Object.keys(sb)) {
    if (sb[key]) out.push(`switchboard.${key}`);
  }
  if (config && Array.isArray(config.inverters) && config.inverters.length) {
    out.push("inverters");
  }
  return out;
}

// Real, deterministic inverse of Nimbus's own sensor.py:_object_id_from_source
// -- that function turns "sensor.cb_pw_l1_power" into
// "sensor.nimbus_cb_pw_l1_power_forecast" by string concatenation alone
// (no HA name/slug auto-derivation involved, unlike the friendly-name ->
// entity_id gotcha documented elsewhere in this project's CLAUDE.md), so
// reversing it here is exact and safe, not a guess. Returns null for
// anything that doesn't match the expected shape.
function liveEntityFromForecast(forecastEntityId) {
  const m = /^sensor\.nimbus_(.+)_forecast$/.exec(forecastEntityId);
  return m ? `sensor.${m[1]}` : null;
}

// The home's own currency sign and the name of its hundredth, from Home
// Assistant's currency (nimbus #2872): "$" and "c" for every dollar, "€" and
// "ct" for the euro. `amount` is the sign as it stands before a number.
function nimbusTopologyMoney(hass) {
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

class TopologyCard extends HTMLElement {
  // nimbus issue #551 (Mark Purcell, real household finding): HA's own
  // card picker inserts `{ type: "custom:nimbus-topology-card" }` with
  // NO other keys when a household adds this card from the picker (no
  // getStubConfig() below meant that was a red error card, the first
  // thing a household saw right after #519 made the card findable at
  // all). switchboard/inverters now default to {}/[] instead of
  // throwing when simply absent -- exactly the "wizard-configured
  // install overrides both keys wholesale anyway" shape #550/#551 both
  // describe, and exactly what docs/dashboards.md already tells a
  // household to write by hand (`switchboard: {}` / `inverters: []`).
  // The throw is kept, renamed off the pre-#519 tag, for the one case
  // that's still a real misconfiguration: a value of the WRONG TYPE
  // (a typo'd string/number where an object/array belongs), not a
  // missing key.
  static getStubConfig() {
    return { switchboard: {}, inverters: [] };
  }

  // nimbus #1702: the visual editor shows the Topology sensors read-only.
  static getConfigElement() {
    return document.createElement("nimbus-topology-card-editor");
  }

  setConfig(config) {
    config = config || {};
    const switchboard = config.switchboard !== undefined ? config.switchboard : {};
    const inverters = config.inverters !== undefined ? config.inverters : [];
    if (typeof switchboard !== "object" || switchboard === null || Array.isArray(switchboard)) {
      throw new Error("nimbus-topology-card: switchboard must be an object");
    }
    if (!Array.isArray(inverters)) {
      throw new Error("nimbus-topology-card: inverters must be an array");
    }
    this._config = { ...config, switchboard, inverters };
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._buildStaticShell();
  }

  // Reads Nimbus's own REAL, live version off any of its devices'
  // sw_version (2026-08-20 -- Nimbus's own sensor.py now sets this from
  // its manifest.json via async_get_integration(), single source of
  // truth, no more hand-syncing a version string here). hass.devices /
  // hass.entities are standard, well-established fields on the frontend
  // hass object (same class of API as hass.states, already used
  // extensively elsewhere in this file) -- but this is the one place this
  // card reads them, so it's kept defensive: any missing piece (an older
  // HA frontend without these fields, a Nimbus version that predates
  // sw_version, no Nimbus devices yet) returns null and the caller falls
  // back to the static topology_map.yaml value instead of breaking.
  _discoverNimbusVersion() {
    const hass = this._hass;
    if (!hass.entities || !hass.devices) return null;
    for (const entityId in hass.states) {
      if (!entityId.startsWith("sensor.nimbus_") || !entityId.endsWith("_forecast")) continue;
      const entReg = hass.entities[entityId];
      const device = entReg && entReg.device_id ? hass.devices[entReg.device_id] : undefined;
      if (device && device.sw_version) return device.sw_version;
    }
    return null;
  }

  // Auto-discovers every Nimbus LOAD (not power_signal) subentry's
  // forecast sensor from live hass state, deterministically derives its
  // real live/measured sibling entity, and derives a display name from
  // the entity's own resolved friendly_name (composed by HA as "<device
  // name> Forecast" for these entities -- stripping the fixed " Forecast"
  // suffix recovers exactly the device's own title, e.g. "CB-PW HWS L1",
  // the same name the household already sees on that load's own device
  // page). Sorted by name for a stable, jitter-free row order across
  // renders -- hass.states key order isn't a guaranteed stable sort.
  _discoverLoads() {
    const states = this._hass.states;
    const loads = [];
    for (const entityId in states) {
      if (!entityId.startsWith("sensor.nimbus_") || !entityId.endsWith("_forecast")) continue;
      const state = states[entityId];
      const attrs = state.attributes || {};
      if (attrs.subentry_type !== "load") continue;
      const live = liveEntityFromForecast(entityId);
      if (!live) continue;
      const friendly = attrs.friendly_name || entityId;
      const name = friendly.endsWith(" Forecast") ? friendly.slice(0, -" Forecast".length) : friendly;
      loads.push({ name, forecast: entityId, live, partOf: attrs.part_of_source_sensor || "" });
    }
    loads.sort((a, b) => a.name.localeCompare(b.name));
    // nimbus #2293: a load that is part of another ("Fridge" inside a
    // circuit) is listed straight after it, indented; one tier only. A
    // parent that isn't a load here leaves it in the plain list.
    const byLive = new Map(loads.map((l) => [l.live, l]));
    const out = [];
    for (const l of loads) {
      const parent = l.partOf ? byLive.get(l.partOf) : null;
      if (parent && parent !== l && !parent.partOf) continue;
      out.push(l);
      for (const c of loads) {
        if (c !== l && c.partOf && c.partOf === l.live && !l.partOf) out.push({ ...c, sub: true });
      }
    }
    return out;
  }

  // Household, 23 Oct 2026 (clean install): a controllable load (heat
  // pump, pool pump, HWS under Nimbus's control) publishes no forecast
  // sensor, so _discoverLoads() never found it and the diagram left it out.
  // sensor.nimbus_topology_config lists each one with the entity_ids of its
  // own Commanded State and today's delivered / target sensors.
  _discoverControllableLoads(topoAttrs) {
    const list = (topoAttrs && topoAttrs.controllable_loads) || [];
    return list.filter((c) => c && (c.commanded_state || c.power_sensor || c.device_entity));
  }

  // Auto-discovers the Grid and Battery Power Signal's real live sensor
  // (2026-08-23, nimbus v0.72.0's explicit signal_role attribute -- see
  // that project's own const.py comment on CONF_SIGNAL_ROLE for why
  // this can't be inferred from naming: this exact household's own
  // real signals are "Logger Battery power" [contains "battery",
  // would've matched a naive guess], "Combined Total DC Power" [the
  // real Solar signal, no "solar" anywhere], "Logger Meter total
  // active power" [the real Grid signal, no "grid" anywhere] -- naming
  // alone genuinely cannot tell these apart). A household picks the
  // role once when creating the Power Signal in Nimbus; this replaces
  // the old switchboard_grid_meter_sensor/switchboard_battery_power_
  // sensor wizard fields entirely -- same zero-config-file mechanism
  // _discoverLoads() already uses. Returns {battery, grid}, either
  // null if that role hasn't been assigned to any Power Signal yet
  // (falls back to the static/wizard-saved value in _render()).
  _discoverPowerSignalsByRole() {
    const states = this._hass.states;
    const result = { battery: null, grid: null };
    for (const entityId in states) {
      if (!entityId.startsWith("sensor.nimbus_") || !entityId.endsWith("_forecast")) continue;
      const attrs = states[entityId].attributes || {};
      if (attrs.subentry_type !== "power_signal") continue;
      const role = attrs.signal_role;
      if (role !== "battery" && role !== "grid") continue;
      const live = liveEntityFromForecast(entityId);
      if (live) result[role] = live;
    }
    return result;
  }

  // Auto-discovers import/export price from Nimbus's own Solver config
  // (2026-08-23) -- Nimbus's Solver Grid step already collects exactly
  // these two entity IDs (solver_import_price_sensor/
  // solver_export_price_sensor, exposed via sensor.nimbus_solver_config,
  // the same bridge-sensor pattern as sensor.nimbus_topology_config).
  // Real, direct household correction: "ur job was ot use what was
  // input into nimbus" -- entering the same price sensor twice, once in
  // the Solver wizard and again in the Switchboard wizard, is exactly
  // the kind of duplicated-entry drift that put stale Amber sensors on
  // this card after LocalVolts had long since replaced them (see the
  // Switchboard wizard's own switchboard_import_price_sensor/
  // switchboard_export_price_sensor fields, kept as fallback-only, same
  // treatment as _discoverPowerSignalsByRole() above). Returns
  // {import, export}, either null if the Solver wizard's Grid step
  // hasn't been filled in yet (falls back to the static/wizard-saved
  // switchboard value in _render()).
  _discoverPriceFromSolverConfig() {
    const state = this._hass.states["sensor.nimbus_solver_config"];
    const attrs = (state && state.attributes) || {};
    return {
      import: attrs.solver_import_price_sensor || null,
      export: attrs.solver_export_price_sensor || null,
    };
  }

  // The whole-house headline and its daily solar / battery / load stats
  // drew only when the card's own YAML carried a `whole_house` block, and
  // the dashboard Nimbus generates never writes one: a clean install showed
  // none of them although the Switchboard daily sensors were configured.
  // The Solver config already names the whole-house meter and its forecast,
  // so the headline is taken from there; a card's own block still wins.
  // null when the Solver names neither and no daily figure is configured.
  _discoverWholeHouseFromSolverConfig(switchboard) {
    const state = this._hass.states["sensor.nimbus_solver_config"];
    const attrs = (state && state.attributes) || {};
    const live = attrs.solver_whole_house_cross_check_sensor || null;
    const forecast = attrs.solver_load_forecast_sensor || null;
    const sb = switchboard || {};
    const anyDaily =
      sb.house_load_energy_daily ||
      sb.solar_energy_daily ||
      sb.battery_charge_daily ||
      sb.battery_discharge_daily;
    if (!live && !forecast && !anyDaily) return null;
    return { live, forecast };
  }

  // Auto-discovers Power Source (inverter) / PV String / Battery Tower
  // subentries + the switchboard's own hub-level fields from sensor.
  // nimbus_topology_config (nimbus v0.68.0's NimbusTopologyConfigSensor
  // bridge -- config_entries.subentries/.options aren't exposed via
  // HA's plain REST API, same root reason _discoverLoads() has to read
  // hass.states rather than config directly). Returns null when the
  // sensor doesn't exist yet OR exists with zero configured Power
  // Sources (today's real state for this household, and every fresh
  // install, until the Solver settings wizard's own subentries are
  // actually filled in -- task #171) -- the caller (_render()) treats
  // null as "use the static topology_map.yaml config exactly as
  // before this feature existed," so this is fully additive, zero
  // behavior change until a household actually configures the wizard.
  //
  // Deliberately reshapes the live subentry data into EXACTLY the
  // shape _render()/_batteryBox() already consume for the static
  // config, rather than changing any render-side logic -- inverters
  // swap wholesale (the moment any Power Source subentry exists, the
  // static list is stale by definition, since a household wouldn't
  // configure a new one), the PV string label uses the subentry's own
  // free-text label (no MPPT-number assumption -- most installs won't
  // know or want to expose their own MPPT wiring), battery towers get
  // a synthetic "Tower N" position label (subentries have no natural
  // name the way the old "battery_tower_2" prefix convention did) and
  // carry their own DIRECT entity refs rather than a naming-convention
  // prefix (see _batteryBox()'s own dual-shape handling below).
  _discoverTopologyConfig() {
    const state = this._hass.states["sensor.nimbus_topology_config"];
    if (!state) return null;
    const attrs = state.attributes || {};
    const powerSources = attrs.power_sources || [];
    if (!powerSources.length) return null;

    const pvBySource = {};
    (attrs.pv_strings || []).forEach((pv) => {
      const key = pv.pv_string_power_source || "__unassigned__";
      (pvBySource[key] = pvBySource[key] || []).push(pv);
    });
    const towersBySource = {};
    (attrs.battery_towers || []).forEach((bt) => {
      const key = bt.battery_tower_power_source || "__unassigned__";
      (towersBySource[key] = towersBySource[key] || []).push(bt);
    });

    const inverters = powerSources.map((ps) => ({
      id: ps.subentry_id,
      name: ps.power_source_name || ps.subentry_id,
      battery_power: ps.power_source_battery_sensor || null,
      dc_power: ps.power_source_dc_sensor || null,
      pv_strings: (pvBySource[ps.subentry_id] || []).map((pv) => ({
        entity: pv.pv_string_entity,
        label: pv.pv_string_label || pv.pv_string_entity,
      })),
      battery_towers: (towersBySource[ps.subentry_id] || []).map((bt, i) => ({
        soc: bt.battery_tower_soc_sensor,
        soh: bt.battery_tower_soh_sensor,
        voltage: bt.battery_tower_voltage_sensor,
        temperature: bt.battery_tower_temperature_sensor,
        // bt.title is the subentry's own real identity (nimbus's
        // NimbusTopologyConfigSensor, fixed 2026-08-23 -- auto-derived
        // from the SoC sensor's own friendly_name at creation time, e.g.
        // "Battery Tower 2"), which is the REAL physical tower number,
        // not just this tower's position within its own inverter's
        // group. Found live migrating this household's own 4 real
        // towers: 2 & 4 both live on inverter 1, so the old synthetic
        // `Tower ${i+1}` fallback showed BOTH as "Tower 1"/"Tower 2",
        // silently discarding which was actually which. Only falls back
        // to the synthetic position label for a subentry created before
        // this fix (title genuinely absent) or the rare case a title
        // somehow never got set.
        label: bt.title || `Tower ${i + 1}`,
      })),
    }));

    // switchboard is hub-level (entry.options), not per-subentry -- a
    // household can genuinely have SOME fields migrated and others
    // still blank (mid-migration, or simply never filled a given
    // field in). Mapped 1:1 to the SAME keys topology_map.yaml's own
    // static switchboard: block already uses, so _render() never
    // needs to know which source a value came from.
    const switchboard = topologyWizardSwitchboard(attrs);

    return { inverters, switchboard };
  }

  set hass(hass) {
    window.NimbusHouseDate.zone = hass && hass.config && hass.config.time_zone;
    this._hass = hass;
    this._render();
  }

  getCardSize() {
    return 20;
  }

  _buildStaticShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        /* 2026-08-20 mobile fix: overflow-x lets the diagram scroll/pan
           horizontally on a narrow screen instead of the browser having
           nowhere to put the overflow -- paired with the SVG's own
           per-render min-width below (see _render()'s "totalW" usage),
           this is what actually stops mobile from shrinking. */
        ha-card { padding: 12px; background: #101013; overflow-x: auto; }
        /* width: 100% still stretches the diagram to fill a WIDE
           container exactly as before (the desktop "fill the whole page"
           panel view is untouched) -- min-width is set dynamically in JS,
           per render, to this diagram's own true native pixel width, so
           on a container NARROWER than that (a phone) the SVG can no
           longer be squeezed down past the point of being legible; the
           card scrolls instead of shrinking labels/values into unreadable
           text. */
        svg { width: 100%; height: auto; display: block; }
        text { font-family: var(--paper-font-body1_-_font-family, sans-serif); }
        .node-label { font-size: 7.5px; font-weight: 500; }
        .node-value-big { font-size: 10.5px; font-weight: 600; }
        .node-value-sub { font-size: 6.5px; font-weight: 400; }
        .wh-value { font-size: 17px; font-weight: 700; }
        .wh-label { font-size: 7px; font-weight: 500; letter-spacing: 0.3px; }
        .stat-value { font-size: 13px; font-weight: 700; }
        .stat-label { font-size: 7px; font-weight: 500; letter-spacing: 0.2px; }
        .flow-line { stroke-dasharray: 7 6; animation: flow 0.9s linear infinite; }
        @keyframes flow { to { stroke-dashoffset: -13; } }
        .glow { filter: url(#glow); }
        /* nimbus issue #553 (Mark Purcell): a plain HTML banner ABOVE the
           SVG, not drawn inside it -- this diagram's own coordinate math
           (rowTop/cursorY/invZoneBottom etc. in _render()) has real,
           documented history of layout-overlap bugs from stacking more
           text than reserved space accounts for, and this card has no
           way to visually test a new SVG text placement before shipping.
           A sibling HTML element carries zero risk to that math and
           costs nothing to toggle -- the SVG (Loads/signals included)
           keeps rendering underneath exactly as it already does on a
           loads-only install, satisfying #553's own "keep drawing the
           discovered Loads and signals beneath the message" ask for
           free, not as something this banner has to coordinate with. */
        .empty-state {
          display: none;
          padding: 10px 12px;
          margin-bottom: 10px;
          border-radius: 8px;
          background: #1a1a1f;
          border: 1px solid #333;
          /* Fixed, like the card: a theme text colour would be dark on this
             dark banner in a light theme (#2289 item 4). */
          color: #9a9a9a;
          font-size: 12.5px;
          line-height: 1.4;
        }
        .empty-state.show { display: block; }
      </style>
      <ha-card>
        <div id="empty-state" class="empty-state">
          No topology configured. Nimbus hub → Configure → add a Power
          Source, PV Strings and Battery Towers; this card fills in
          automatically.
        </div>
        <svg id="svg" viewBox="0 0 1600 800" xmlns="${NS}"></svg>
      </ha-card>
    `;
    this._svg = this.shadowRoot.getElementById("svg");
    this._emptyState = this.shadowRoot.getElementById("empty-state");
  }

  _entityState(entityId) {
    return this._hass && entityId ? this._hass.states[entityId] : undefined;
  }

  // Thin outlined box: small vector icon + label top row, big value
  // centered, optional extra sub-lines stacked at the bottom.
  // `kind` says what the box is, for a page that restyles this drawing: the
  // words in it are the owner's own and say nothing about it.
  _box(x, y, w, h, opts) {
    const { iconKind, label, valueText, subLines, color, healthy, active, kind } = opts;
    const strokeColor = healthy === false ? COLORS.unavailable : color;
    const group = svgEl("g", kind ? { "data-kind": kind } : {});
    group.appendChild(svgEl("rect", {
      x: x - w / 2, y: y - h / 2, width: w, height: h, rx: 10,
      fill: "#161619", stroke: strokeColor, "stroke-width": 1.8,
      class: active && healthy !== false ? "glow" : "",
    }));
    if (active && healthy !== false) group.appendChild(fillOverlay(x, y, w, h, 10, strokeColor));
    if (label) {
      const iconSize = 6.5;
      const lx = iconKind ? x - w / 2 + 20 : x - w / 2 + 9;
      if (iconKind) {
        group.appendChild(icon(iconKind, x - w / 2 + 11, y - h / 2 + 12, iconSize, strokeColor));
      }
      const labelEl = svgEl("text", { x: lx, y: y - h / 2 + 14, class: "node-label", style: `fill:${COLORS.textDim}` });
      labelEl.textContent = label;
      group.appendChild(labelEl);
    }
    if (valueText) {
      // Was a fixed +30 -- at h=30 (PV strings, shrunk from a taller
      // original during an earlier padding pass without rescaling this)
      // that lands exactly on the box's own bottom edge, zero margin,
      // crashing into whatever sits below. A purely h-proportional offset
      // (tried first) broke the OTHER direction instead -- the label above
      // sits at a fixed +14 regardless of h, so scaling the value's offset
      // by h alone shrinks the label-to-value gap on a short box and the
      // two started overlapping. +26 (down from 30) is verified to clear
      // the bottom edge with real margin at h=30 (PV strings) while still
      // sitting comfortably below the label, and shifts the taller Grid
      // box (h=68) up 4px with no ill effect there.
      const valueEl = svgEl("text", {
        x, y: y - h / 2 + 26, "text-anchor": "middle",
        class: "node-value-big", style: `fill:${strokeColor}`,
      });
      valueEl.textContent = valueText;
      group.appendChild(valueEl);
    }
    (subLines || []).forEach((line, i) => {
      const subEl = svgEl("text", {
        x, y: y - h / 2 + 44 + i * 11, "text-anchor": "middle",
        class: "node-value-sub", style: `fill:${COLORS.textDim}`,
      });
      subEl.textContent = line;
      group.appendChild(subEl);
    });
    return { group, cx: x, cy: y, w, h, healthy: healthy !== false, active: !!active };
  }

  _batteryBox(x, y, w, h, tower, active) {
    // Dual shape (2026-08-23): `tower` is either a legacy naming-
    // convention prefix string ("battery_tower_2", topology_map.yaml's
    // static config -- entity IDs derived by convention) or a live-
    // discovered object with direct entity refs + its own label (a
    // Battery Tower subentry, no naming-convention assumption at all --
    // see _discoverTopologyConfig()). Normalized once here so
    // everything below is unchanged either way.
    const isLegacy = typeof tower === "string";
    const socEntity = isLegacy ? `sensor.${tower}_soc` : tower.soc;
    const sohEntity = isLegacy ? `sensor.${tower}_soh` : tower.soh;
    const vEntity = isLegacy ? `sensor.${tower}_voltage` : tower.voltage;
    const tEntity = isLegacy ? `sensor.${tower}_temperature` : tower.temperature;
    const label = isLegacy ? tower.replace("battery_tower_", "Tower ") : tower.label;

    const socState = this._entityState(socEntity);
    const sohState = this._entityState(sohEntity);
    const vState = this._entityState(vEntity);
    const tState = this._entityState(tEntity);
    const soc = numOf(socState);
    const healthy = !!(socState && socState.state !== "unavailable" && socState.state !== "unknown");
    // Same fix as loads/PV strings: a healthy-but-currently-idle tower (its
    // own parent inverter not actively charging/discharging right now) was
    // rendering in full battery-blue, indistinguishable from one genuinely
    // flowing -- `active` is passed down from the per-inverter real signal.
    const color = !healthy ? COLORS.unavailable : active ? COLORS.battery : COLORS.textDim;

    const group = svgEl("g", { "data-kind": "tower" });
    group.appendChild(svgEl("rect", {
      x: x - w / 2, y: y - h / 2, width: w, height: h, rx: 10,
      fill: "#161619", stroke: color, "stroke-width": 1.8,
      class: healthy ? "glow" : "",
    }));
    if (active && healthy) group.appendChild(fillOverlay(x, y, w, h, 10, color));
    group.appendChild(icon("battery", x - w / 2 + 11, y - h / 2 + 12, 6.5, color));
    const labelEl = svgEl("text", { x: x - w / 2 + 20, y: y - h / 2 + 14, class: "node-label", style: `fill:${COLORS.textDim}` });
    labelEl.textContent = label;
    group.appendChild(labelEl);

    const barX = x - w / 2 + 9, barY = y - h / 2 + 21, barW = w - 18, barH = 8;
    group.appendChild(svgEl("rect", { x: barX, y: barY, width: barW, height: barH, rx: 4, fill: "#0c0c0e" }));
    if (!Number.isNaN(soc)) {
      const fillW = Math.max(2, Math.min(barW, (soc / 100) * barW));
      group.appendChild(svgEl("rect", { x: barX, y: barY, width: fillW, height: barH, rx: 4, fill: soc > 20 ? COLORS.battery : COLORS.batteryLow }));
    }
    // Was +13 -- only 4px between this baseline and the stats line below
    // (y+h/2-6), not enough clearance given each line's own font ascent/
    // descent; the SOC% number was visually crashing into "SOH .. V .. °C".
    const socEl = svgEl("text", { x, y: barY + barH + 9, "text-anchor": "middle", class: "node-value-big", style: `fill:${color}` });
    socEl.textContent = Number.isNaN(soc) ? "—" : `${soc.toFixed(0)}%`;
    group.appendChild(socEl);

    // a sensor that is there but has no reading ("unavailable") is a dash too, not NaN
    const whole = (e) => (e && Number.isFinite(numOf(e)) ? numOf(e).toFixed(0) : null);
    const [soh, volts, temp] = [whole(sohState), whole(vState), whole(tState)];
    const stats = [
      soh === null ? "SOH —" : `SOH ${soh}%`,
      `${volts === null ? "—" : volts}V`,
      `${temp === null ? "—" : temp}°C`,
    ];
    const statEl = svgEl("text", { x, y: y + h / 2 - 6, "text-anchor": "middle", class: "node-value-sub", style: `fill:${COLORS.textDim}` });
    statEl.textContent = stats.join("  ·  ");
    group.appendChild(statEl);

    return { group, cx: x, cy: y, healthy };
  }

  // One controllable load: its name, what Nimbus has commanded now (and its
  // live power where the household set a power sensor), and today's
  // delivered against target. Active (lit) while commanded on.
  _controllableTile(x, y, w, h, ctrl) {
    const cmd = this._entityState(ctrl.commanded_state);
    const power = ctrl.power_sensor ? this._entityState(ctrl.power_sensor) : undefined;
    const delivered = this._entityState(ctrl.delivered_today);
    const target = this._entityState(ctrl.target_today);
    const cmdText = cmd && cmd.state !== "unavailable" && cmd.state !== "unknown" ? cmd.state : null;
    const healthy = cmdText !== null;
    const active = cmdText === "on";
    const color = !healthy ? COLORS.unavailable : active ? COLORS.load : COLORS.textDim;
    const num = (st) => (st && !Number.isNaN(parseFloat(st.state)) ? parseFloat(st.state) : null);
    const d = num(delivered), t = num(target);
    const today = d !== null && t !== null ? `${d.toFixed(1)}/${t.toFixed(1)} kWh` : d !== null ? `${d.toFixed(1)} kWh` : "";
    const value = power ? fmtValue(power).text : cmdText ? cmdText.toUpperCase() : "—";

    const group = svgEl("g", {});
    group.appendChild(svgEl("rect", {
      x: x - w / 2, y: y - h / 2, width: w, height: h, rx: 7,
      fill: "#161619", stroke: color, "stroke-width": active ? 1.8 : 1.2,
      "stroke-dasharray": "4 2", opacity: active ? 1 : 0.5,
      class: active ? "glow" : "",
    }));
    if (active) group.appendChild(fillOverlay(x, y, w, h, 7, color));
    group.appendChild(svgEl("circle", {
      cx: x - w / 2 + 6, cy: y, r: 4,
      fill: healthy ? COLORS.healthy : COLORS.unhealthy,
    }));
    const nameEl = svgEl("text", { x: x - w / 2 + 15, y: y + 2.5, class: "node-label", style: `fill:${COLORS.text}` });
    nameEl.textContent = ctrl.name;
    group.appendChild(nameEl);
    const valueEl = svgEl("text", { x: x + w / 2 - 70, y: y + 3, "text-anchor": "end", class: "node-value-big", style: `fill:${color}` });
    valueEl.textContent = value;
    group.appendChild(valueEl);
    const todayEl = svgEl("text", { x: x + w / 2 - 4, y: y + 3, "text-anchor": "end", class: "node-value-sub", style: `fill:${COLORS.textDim}` });
    todayEl.textContent = today;
    group.appendChild(todayEl);
    return { group, active };
  }

  _loadTile(x, y, w, h, load, failedForecasts) {
    const liveState = this._entityState(load.live);
    const fcState = this._entityState(load.forecast);
    const live = fmtValue(liveState);
    const fc = fmtValue(fcState);
    const liveW = toWatts(liveState);
    const active = !Number.isNaN(liveW) && Math.abs(liveW) > 5;
    // Purple means "actually drawing power right now" -- a healthy-but-idle
    // load (a very normal state, most loads are idle most of the time) was
    // rendering in the same full purple as an active one, which read as
    // "18 things are all drawing power" at a glance when almost none were.
    const color = !live.healthy ? COLORS.unavailable : active ? (load.sub ? COLORS.subLoad : COLORS.load) : COLORS.textDim;
    // Real, distinct third state: the raw circuit is fine, but THIS
    // load's own Nimbus forecast failed during the Solver's last solve
    // (see COLORS.forecastWarning's own comment) -- checked against the
    // real failed_load_entities list published by nimbus_solver_
    // forecast_writer.py, not re-derived here.
    const forecastFailed = !!(failedForecasts && load.forecast && failedForecasts.has(load.forecast));

    const group = svgEl("g", {});
    group.appendChild(svgEl("rect", {
      x: x - w / 2, y: y - h / 2, width: w, height: h, rx: 7,
      fill: "#161619", stroke: color, "stroke-width": active ? 1.8 : 1.2,
      opacity: active ? 1 : 0.5,
      class: active && live.healthy ? "glow" : "",
    }));
    if (active && live.healthy) group.appendChild(fillOverlay(x, y, w, h, 7, color));
    // Dedicated live/health dot -- green whenever the real underlying
    // sensor is answering at all (regardless of active/idle), red the
    // instant it goes unavailable/unknown/missing, amber when the raw
    // sensor is fine but this load's own Nimbus FORECAST failed during
    // the Solver's last solve (a real, distinct, lesser concern -- see
    // COLORS.forecastWarning's own comment). Deliberately separate from
    // `color` above (which encodes active-vs-idle-vs-broken as one 3-way
    // signal for the tile's own border/fill) -- this dot answers a
    // different, narrower question on purpose: "is this live right now."
    // r bumped 2.1 -> 4 (direct ask: "these should be bigger... tiny...
    // maybe dot x 2?") -- not a blind 2x, since at the old r=2.1/label-at
    // -x+9 spacing a full doubling would land the dot's own right edge
    // PAST the label's left edge (a real, checked collision, not
    // assumed) -- dot center also nudged x+5 -> x+6 and the label pushed
    // x+9 -> x+15 so there's still a clean ~5px gap between them at the
    // new, larger size.
    group.appendChild(svgEl("circle", {
      cx: x - w / 2 + 6, cy: y, r: 4,
      fill: !live.healthy ? COLORS.unhealthy : forecastFailed ? COLORS.forecastWarning : COLORS.healthy,
    }));
    const nameEl = svgEl("text", { x: x - w / 2 + 15, y: y + 2.5, class: "node-label", style: `fill:${COLORS.text}` });
    nameEl.textContent = load.name;
    group.appendChild(nameEl);
    const valueEl = svgEl("text", { x: x + w / 2 - 40, y: y + 3, "text-anchor": "end", class: "node-value-big", style: `fill:${color === COLORS.subLoad ? COLORS.load : color}` });
    valueEl.textContent = live.text;
    group.appendChild(valueEl);
    const fcEl = svgEl("text", { x: x + w / 2 - 4, y: y + 3, "text-anchor": "end", class: "node-value-sub", style: `fill:${COLORS.textDim}` });
    fcEl.textContent = `fc ${fc.text}`;
    group.appendChild(fcEl);

    return { group, cx: x, cy: y, active, healthy: live.healthy };
  }

  // Directional line: dashed + animated when active, with a large
  // arrowhead at the midpoint. The arrow always points from (x1,y1) toward
  // (x2,y2) -- callers that need to show reversed flow (e.g. the grid
  // connector when exporting) swap their own endpoints, not this function.
  // `colorOverride` lets a specific connector (e.g. grid export) render in
  // a different color than the default orange "flow" color.
  _line(x1, y1, x2, y2, active, colorOverride) {
    const activeColor = colorOverride || COLORS.lineActive;
    const group = svgEl("g", {});
    group.appendChild(svgEl("line", {
      x1, y1, x2, y2,
      stroke: active ? activeColor : COLORS.line,
      "stroke-width": active ? 2.2 : 1.2,
      opacity: active ? 0.95 : 0.35,
      class: active ? "flow-line" : "",
    }));
    if (active) {
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
      const ang = Math.atan2(y2 - y1, x2 - x1);
      const ah = 13;
      const bx1 = mx - ah * Math.cos(ang - Math.PI / 6.5), by1 = my - ah * Math.sin(ang - Math.PI / 6.5);
      const bx2 = mx - ah * Math.cos(ang + Math.PI / 6.5), by2 = my - ah * Math.sin(ang + Math.PI / 6.5);
      const tipX = mx + ah * 0.55 * Math.cos(ang), tipY = my + ah * 0.55 * Math.sin(ang);
      group.appendChild(svgEl("polygon", {
        points: `${tipX},${tipY} ${bx1},${by1} ${bx2},${by2}`,
        fill: activeColor, stroke: "#161619", "stroke-width": 1,
      }));
    }
    return group;
  }

  // Live proportional supply mix (solar / battery-discharge / grid-import)
  // feeding the switchboard right now -- null when idle. Unit-normalized.
  // 1 for a grid meter that reads positive while importing, -1 for one that
  // counts the other way (Solver tab: grid meter positive is import).
  _gridSign() {
    const s = this._hass && this._hass.states["sensor.nimbus_solver_config"];
    return s && (s.attributes || {}).solver_grid_meter_positive_is_import === false ? -1 : 1;
  }

  _busMix(cfg) {
    let solarW = 0;
    (cfg.inverters || []).forEach((inv) => (inv.pv_strings || []).forEach((s) => {
      const w = toWatts(this._entityState(s.entity));
      if (!Number.isNaN(w) && w > 0) solarW += w;
    }));
    const battW = cfg.switchboard.battery_power ? toWatts(this._entityState(cfg.switchboard.battery_power)) : NaN;
    const batteryW = !Number.isNaN(battW) && battW > 0 ? battW : 0;
    const gridW = toWatts(this._entityState(cfg.switchboard.grid_meter)) * this._gridSign();
    const gridImportW = !Number.isNaN(gridW) && gridW > 0 ? gridW : 0;
    const total = solarW + batteryW + gridImportW;
    if (total < 5) return null;
    return { solar: solarW / total, battery: batteryW / total, grid: gridImportW / total };
  }

  _render() {
    if (!this._svg || !this._hass) return;
    // Live-discovered Power Source/PV String/Battery Tower subentries
    // (2026-08-23, see _discoverTopologyConfig()'s own header comment)
    // win over the static topology_map.yaml config -- inverters swap
    // wholesale, switchboard merges field-by-field so a partial
    // migration doesn't blank out fields the household hasn't touched
    // yet. null (the real, current state for this household and every
    // fresh install -- task #171 hasn't migrated anyone's real data
    // yet) makes this byte-identical to `const cfg = this._config`,
    // exactly as it was before this feature existed.
    const liveTopology = this._discoverTopologyConfig();
    // nimbus #1702: where the wizard holds any Topology setting, the card's
    // own switchboard and inverters are ignored entirely -- no field-by-field
    // merge, so a stale entry in the card cannot fill a gap unseen.
    const topoState = this._hass.states["sensor.nimbus_topology_config"];
    const topoAttrs = topoState ? topoState.attributes || {} : null;
    let cfg = topologyWizardHolds(topoAttrs)
      ? {
          ...this._config,
          inverters: liveTopology ? liveTopology.inverters : [],
          switchboard: topologyWizardSwitchboard(topoAttrs),
        }
      : this._config;
    // nimbus issue #553 (Mark Purcell, real household finding): covers
    // BOTH cases the issue asks for with one check, for free -- a
    // missing/never-populated sensor.nimbus_topology_config entity (the
    // early `if (!state) return null;` in _discoverTopologyConfig()
    // above) and a wizard genuinely never run (`if (!powerSources.length)
    // return null;` there) both leave liveTopology null, which falls
    // back to cfg.inverters = this._config's own static inverters --
    // empty for exactly the same "nothing configured yet" installs this
    // issue describes. No live topology AND no static fallback either
    // means cfg.inverters is empty here regardless of which of the two
    // reasons caused it.
    if (this._emptyState) {
      this._emptyState.classList.toggle("show", cfg.inverters.length === 0);
    }
    // Power Signal role auto-detection (2026-08-23) -- a completely
    // independent Nimbus mechanism from the topology wizard above, so
    // applied as its own separate override layer regardless of whether
    // liveTopology exists. Wins over BOTH the wizard-saved switchboard
    // fields AND the static topology_map.yaml fallback -- see
    // _discoverPowerSignalsByRole()'s own header comment for why.
    const roleSignals = this._discoverPowerSignalsByRole();
    if (roleSignals.battery || roleSignals.grid) {
      cfg = {
        ...cfg,
        switchboard: {
          ...cfg.switchboard,
          ...(roleSignals.battery ? { battery_power: roleSignals.battery } : {}),
          ...(roleSignals.grid ? { grid_meter: roleSignals.grid } : {}),
        },
      };
    }
    // Import/export price auto-detection from Nimbus's own Solver
    // config (2026-08-23) -- see _discoverPriceFromSolverConfig()'s own
    // header comment. Same override precedence as roleSignals above:
    // wins over both the wizard-saved switchboard fields and the static
    // topology_map.yaml fallback.
    const solverPrices = this._discoverPriceFromSolverConfig();
    if (solverPrices.import || solverPrices.export) {
      cfg = {
        ...cfg,
        switchboard: {
          ...cfg.switchboard,
          ...(solverPrices.import ? { import_price: solverPrices.import } : {}),
          ...(solverPrices.export ? { export_price: solverPrices.export } : {}),
        },
      };
    }
    // The Forecaster step's own Grid and Battery sensors, where neither the
    // card, the wizard nor a Power Signal role named one (household, 23 Oct
    // 2026: a clean install left at role "other" drew an empty Grid box).
    // Applied last and only to an empty field, so it never displaces any of
    // the above, and kept out of `switchboard` so it cannot make the wizard
    // look like it holds the Topology settings (#1702).
    const meters = (topoAttrs && topoAttrs.forecaster_meters) || {};
    if ((meters.grid_meter && !cfg.switchboard.grid_meter) || (meters.battery_power && !cfg.switchboard.battery_power)) {
      cfg = {
        ...cfg,
        switchboard: {
          ...cfg.switchboard,
          ...(!cfg.switchboard.grid_meter && meters.grid_meter ? { grid_meter: meters.grid_meter } : {}),
          ...(!cfg.switchboard.battery_power && meters.battery_power ? { battery_power: meters.battery_power } : {}),
        },
      };
    }
    if (!cfg.whole_house) {
      const derivedWholeHouse = this._discoverWholeHouseFromSolverConfig(cfg.switchboard);
      if (derivedWholeHouse) cfg = { ...cfg, whole_house: derivedWholeHouse };
    }
    const lines = [];
    const nodes = [];

    // ---- Inverters: each a tall vertical bar (a smaller, fatter version
    // of the switchboard bus itself) -- PV strings tap its LEFT side via
    // a perfectly straight horizontal line at the string's own height,
    // the battery chain taps its BOTTOM via a single straight vertical
    // drop then chains horizontally. No diagonal lines anywhere here. ----
    const rowGap = 40;
    const rowTop = 50;
    const invBarW = 17;
    const pvW = 72, pvH = 30, pvGap = 9;
    const batW = 100, batH = 52, batGap = 11, batTapDrop = 22;

    const invX = 208;
    let cursorY = rowTop;
    let maxBatteryRightEdge = 0;
    const invResults = [];

    cfg.inverters.forEach((inv) => {
      const strings = inv.pv_strings || [];
      const towers = inv.battery_towers || [];
      const invBarH = Math.max(68, strings.length * (pvH + pvGap) - pvGap + 16);
      const invTop = cursorY;
      const invBottom = invTop + invBarH;
      const invMidY = (invTop + invBottom) / 2;

      // Real per-inverter battery power -- sensor.battery_power_signed_inv{1,2},
      // confirmed live (2026-08-14): signed W, positive = discharging (battery
      // feeding the house through this inverter), negative = charging, same
      // sign convention already used for the whole-system logger_battery_power.
      // No per-tower power/current reading is reliable enough to use (live
      // current read 0.0A on both towers even while one's own parent inverter
      // was actively discharging 13.4kW) -- this per-inverter figure is the
      // most granular real signal available, and drives both the vertical
      // drop and every horizontal tower-connector's direction/activity below,
      // not just a fixed always-on/always-same-direction line.
      const battState = inv.battery_power ? this._entityState(inv.battery_power) : undefined;
      const battVal = fmtValue(battState);
      const battW = toWatts(battState);
      const discharging = !Number.isNaN(battW) && battW > 5;
      const charging = !Number.isNaN(battW) && battW < -5;
      const battActive = discharging || charging;
      // Computed early (rather than inside the PV-strings loop below, which
      // builds the actual string boxes) so the inverter bar's own fill tint
      // -- drawn before that loop runs -- knows whether solar is active too.
      const pvActive = strings.some((str) => {
        const w = toWatts(this._entityState(str.entity));
        return !Number.isNaN(w) && Math.abs(w) > 5;
      });

      // Inverter bar itself.
      const invGroup = svgEl("g", {});
      invGroup.appendChild(svgEl("rect", {
        x: invX - invBarW / 2, y: invTop, width: invBarW, height: invBarH, rx: 8,
        fill: "#161619", stroke: COLORS.inverter, "stroke-width": 2, class: "glow",
      }));
      if (pvActive || battActive) {
        invGroup.appendChild(svgEl("rect", {
          x: invX - invBarW / 2, y: invTop, width: invBarW, height: invBarH, rx: 8,
          fill: pvActive ? COLORS.solar : COLORS.battery, opacity: 0.12,
        }));
      }
      // Name + sub-label sit to the RIGHT of the bar's own top, not
      // centered above it -- real household catch, 2026-08-27, with a
      // screenshot: centered-above placement sits directly on invX, the
      // same X every vertical connector at this row (the battery-tap
      // drop, and this inverter's own share of the cross-inverter link
      // above it) is drawn through, so the label visually breaks
      // whichever line happens to be active that render. Offsetting
      // sideways clears invX unconditionally, for any tower/link
      // combination, instead of depending on a vertical-gap number that
      // only happens to be big enough for today's specific layout.
      const invLabel = svgEl("text", { x: invX + invBarW / 2 + 10, y: invTop + 4, "text-anchor": "start", class: "node-label", style: `fill:${COLORS.text}` });
      invLabel.textContent = inv.name;
      invGroup.appendChild(invLabel);

      // Real per-inverter total DC power (sensor.total_dc_power_inv{1,2}) --
      // genuinely different from battery_power above: DC power is total PV
      // throughput regardless of whether the battery is doing anything at
      // all. Direct household catch, 2026-08-22: this header used to show
      // ONLY battery_power, so a fully-charged inverter with real solar
      // flowing straight through to the switchboard (battery legitimately
      // 0W, both its towers full) looked falsely idle. Kept as ONE combined
      // line (not a new third text row) deliberately -- this card has real,
      // documented history of layout-overlap bugs from stacking more text
      // than a header's own reserved vertical space accounts for; a single
      // line needs zero new headroom. Battery flow is appended only when
      // genuinely active (not shown as "▲ 0 W" clutter when idle, which
      // is most of the time) -- it's still fully represented separately by
      // the tower-connector arrows below regardless of whether it's named
      // here.
      const dcState = inv.dc_power ? this._entityState(inv.dc_power) : undefined;
      const dcVal = fmtValue(dcState);
      const dcW = toWatts(dcState);
      const dcHealthy = dcVal.healthy;
      if (dcState || battState) {
        const parts = [];
        if (dcHealthy) parts.push(dcVal.text);
        if (battActive && battVal.healthy) parts.push(`${discharging ? "▼" : "▲"} ${battVal.text}`);
        const subLabel = svgEl("text", {
          x: invX + invBarW / 2 + 10, y: invTop + 18, "text-anchor": "start", class: "node-value-sub",
          style: `fill:${dcHealthy && dcW > 5 ? COLORS.solar : (battActive ? COLORS.battery : COLORS.textDim)}`,
        });
        subLabel.textContent = parts.length ? parts.join(" · ") : "—";
        invGroup.appendChild(subLabel);
      }
      nodes.push(invGroup);

      // PV strings: one per tap point, evenly spaced along the bar's
      // height, connected by a straight horizontal line at that exact Y.
      strings.forEach((str, si) => {
        const tapY = invTop + ((si + 0.5) / strings.length) * invBarH;
        const px = invX - invBarW / 2 - 40 - pvW / 2;
        const state = this._entityState(str.entity);
        const val = fmtValue(state);
        const w = toWatts(state);
        const isActive = val.healthy && Math.abs(w) > 5;
        // Same fix already applied to loads: a healthy-but-idle string (the
        // entire card, every night) was rendering in full solar-orange
        // regardless of actually producing anything.
        // str.label (2026-08-23, live-discovered PV String subentries --
        // a free-text label, no MPPT-number assumption) wins when
        // present; falls back to the legacy static config's own
        // MPPT-number-derived label otherwise.
        const node = this._box(px, tapY, pvW, pvH, {
          kind: "string",
          iconKind: "sun", label: str.label || `MPPT${str.mppt}`, valueText: val.text,
          color: isActive ? COLORS.solar : COLORS.textDim, healthy: val.healthy, active: isActive,
        });
        nodes.push(node.group);
        lines.push(this._line(px + pvW / 2, tapY, invX - invBarW / 2, tapY, isActive));
      });

      // Battery chain: one straight vertical drop from the bar's own
      // bottom-center, then chained horizontally between towers. Direction
      // now follows real flow: discharging reverses both the drop and every
      // tower connector so the arrow points battery -> inverter (matching
      // "outputting"); charging keeps the original inverter -> battery
      // direction; idle draws inactive (no arrow at all), instead of the
      // old always-on, always-one-direction line.
      if (towers.length) {
        const batY = invBottom + batTapDrop + batH / 2;
        if (discharging) {
          lines.push(this._line(invX, batY, invX, invBottom, true, COLORS.battery));
        } else {
          lines.push(this._line(invX, invBottom, invX, batY, charging, COLORS.battery));
        }
        let rowRightEdge = invX;
        towers.forEach((tower, ti) => {
          const bx = invX + batW / 2 + 20 + ti * (batW + batGap);
          const batNode = this._batteryBox(bx, batY, batW, batH, tower, battActive);
          nodes.push(batNode.group);
          const segActive = battActive && batNode.healthy;
          if (discharging) {
            lines.push(this._line(bx - batW / 2, batY, rowRightEdge, batY, segActive, COLORS.battery));
          } else {
            lines.push(this._line(rowRightEdge, batY, bx - batW / 2, batY, segActive, COLORS.battery));
          }
          rowRightEdge = bx + batW / 2;
        });
        maxBatteryRightEdge = Math.max(maxBatteryRightEdge, rowRightEdge);
      }

      const rowBottom = towers.length ? invBottom + batTapDrop + batH + 10 : invBottom + 10;
      // Real net AC-side flow for THIS inverter -- dcW (real PV throughput,
      // already computed above) plus battW using its own already-confirmed
      // sign convention (positive=discharging=adds to what's available,
      // negative=charging=subtracts) -- NOT just "is something active"
      // (the old pvActive||battActive check), because that conflated two
      // opposite real directions into one always-"exporting" arrow. Direct
      // household catch, 2026-08-23, with a real screenshot: an inverter
      // charging its OWN battery harder than its own solar covers (dcW
      // 2103W, battery charging -5049W -> netW -2946W) was being drawn
      // exactly the same as a genuinely exporting inverter -- both showing
      // an arrow pointing INTO the bus, when this one is actually a net
      // IMPORTER. netW<0 means this inverter needs MORE power than its own
      // solar is making (charging faster than solar alone can supply) --
      // the shortfall has to come from somewhere else on the shared AC bus
      // (in practice, almost always another inverter's own surplus, since
      // that's the dominant real source -- see the cross-inverter link
      // built right after this loop, which names that source directly
      // rather than leaving a viewer to infer it from two separate arrows).
      const netW = (Number.isNaN(dcW) ? 0 : dcW) + (Number.isNaN(battW) ? 0 : battW);
      invResults.push({
        x: invX + invBarW / 2, y: invMidY,
        active: Math.abs(netW) > 5,
        reversed: netW < -5,
        netW,
        color: pvActive ? undefined : battActive ? COLORS.battery : undefined,
      });
      cursorY = rowBottom + rowGap;
    });

    const invZoneBottom = cursorY - rowGap;

    // ---- Cross-inverter transfer link -- a real, direct household ask
    // (2026-08-23: "inverter 1 has surplus... gives some to inverter 2 and
    // sends rest ot bussbar"). Two separate inverters have NO direct wire
    // between them -- the only real electrical path for one's surplus to
    // reach another's battery is via the shared AC switchboard (convert to
    // AC, onto the bus, back to DC on the other side) -- so this is
    // deliberately NOT drawn as a fictional direct connection bypassing the
    // bus. It exists alongside, not instead of, each inverter's own correct
    // bus connector above (which still shows the REST of the exporting
    // inverter's surplus, and the importing inverter's own remaining net
    // draw) -- this link specifically names and quantifies the one real
    // relationship a viewer would otherwise have to infer from two
    // separately-directed arrows converging on a bus shared with 18 other
    // loads. Scoped to the single largest exporter/importer pair -- this
    // household has exactly 2 inverters, where that's the only pair that
    // can exist; documented here rather than silently assuming 2 for any
    // future install with more.
    const exporters = invResults.filter((r) => r.netW > 5).sort((a, b) => b.netW - a.netW);
    const importers = invResults.filter((r) => r.netW < -5).sort((a, b) => a.netW - b.netW);
    if (exporters.length && importers.length) {
      const src = exporters[0];
      const dst = importers[0];
      const transferW = Math.min(src.netW, -dst.netW);
      // Real household catch, 2026-08-27, with a real screenshot: the old
      // smooth bezier's control points sat only 34-54px off the inverter
      // bar -- well inside the battery-tower boxes' own footprint (towers
      // extend out to maxBatteryRightEdge, computed above in the same
      // per-inverter loop this link's own src/dst points come from), so
      // the curve AND its "N W via bus" label routinely overlapped tower
      // box borders and text. Fix: route past maxBatteryRightEdge (real
      // clear space, not a guessed fixed offset) with a straight elbow
      // (two straight segments meeting at one vertical run at linkX) --
      // matches the household's own direct ask for a straight-line link,
      // and a vertical line at a single clear X is simpler to keep
      // label-free-of-boxes than a curve whose midpoint moves with
      // src.y/dst.y every render.
      const linkX = maxBatteryRightEdge + 40;
      const midY = (src.y + dst.y) / 2;
      const crossGroup = svgEl("g", {});
      crossGroup.appendChild(svgEl("path", {
        d: `M ${src.x} ${src.y} L ${linkX} ${src.y} L ${linkX} ${dst.y} L ${dst.x} ${dst.y}`,
        fill: "none", stroke: COLORS.battery, "stroke-width": 2, "stroke-dasharray": "5,4", opacity: 0.85,
      }));
      // Arrowhead sits mid-way along the vertical run, pointing toward
      // dst -- same fixed-X vertical line the path itself uses, so it
      // can never drift into the src/dst inverter bars regardless of
      // how far apart the two rows are.
      const ang = dst.y > src.y ? Math.PI / 2 : -Math.PI / 2;
      const ah = 11;
      const tipX = linkX, tipY = midY;
      crossGroup.appendChild(svgEl("polygon", {
        points: `${tipX},${tipY} ${tipX - ah * Math.cos(ang - Math.PI / 6.5)},${tipY - ah * Math.sin(ang - Math.PI / 6.5)} ${tipX - ah * Math.cos(ang + Math.PI / 6.5)},${tipY - ah * Math.sin(ang + Math.PI / 6.5)}`,
        fill: COLORS.battery, stroke: "#161619", "stroke-width": 1,
      }));
      const label = svgEl("text", {
        x: linkX + 14, y: midY - 8, "text-anchor": "start", class: "node-value-sub", style: `fill:${COLORS.battery}`,
      });
      label.textContent = `${Math.round(transferW)} W via bus`;
      crossGroup.appendChild(label);
      nodes.push(crossGroup);
    }

    // ---- Loads: single column, each with its OWN direct line straight
    // off the main switchboard bus -- the bus itself is the only "spine",
    // extended to cover the full load-list height, since every load is
    // literally directly wired to the switchboard in reality. ----
    const loads = this._discoverLoads();
    const ctrlLoads = this._discoverControllableLoads(topoAttrs);
    const tileW = 300, tileH = 20, tileGap = 4;
    // busX must clear the widest battery row too, not just a fixed margin
    // off the inverter bar -- this exact bug (bus rendering on top of the
    // second tower) already happened once this session from forgetting
    // this, confirmed again live via the local render just now. Margin
    // bumped 50 -> 170 (2026-08-27) so the cross-inverter link's own
    // vertical run (maxBatteryRightEdge + 40) and its "N W via bus"
    // label (~100-110px wide, starting at linkX + 14) always have clear
    // room before the bus bar -- the two were only 10px apart at the old
    // margin whenever battery towers were the wider constraint, letting
    // the label run straight into the bus/load column.
    const busX = Math.max(invX + invBarW / 2 + 680, maxBatteryRightEdge + 170);
    const loadX0 = busX + 260;
    const loadsTop = rowTop;
    const loadsBottom = loadsTop + (loads.length + ctrlLoads.length) * (tileH + tileGap) - tileGap;

    // ---- Switchboard bus: spans whichever is taller, the inverter zone
    // or the loads column, so every element on either side can tap it
    // directly with a single straight line. ----
    const busTop = rowTop - 15;
    const busBottom = Math.max(invZoneBottom, loadsBottom) + 15;
    const busH = busBottom - busTop;
    const busMidY = (busTop + busBottom) / 2;

    const mix = this._busMix(cfg);
    // Dominant-source color (2026-08-15, explicit ask: "anything from
    // the grid should be RED incl the switchboard") -- computed here,
    // before the bus outline is drawn, so the SAME value already used
    // for the load connectors below also drives the switchboard's own
    // border. Falls back to the fixed neutral COLORS.bus only when mix
    // itself is unavailable (e.g. a real entity reporting unavailable).
    let dominantColor = COLORS.bus;
    if (mix) {
      const bySize = [["solar", COLORS.solar], ["battery", COLORS.battery], ["grid", COLORS.gridImport]]
        .sort((a, b) => mix[b[0]] - mix[a[0]]);
      dominantColor = bySize[0][1];
    }
    const busGroup = svgEl("g", {});
    busGroup.appendChild(svgEl("rect", {
      x: busX - invBarW / 2, y: busTop, width: invBarW, height: busH, rx: 8,
      fill: "#0c0c0e", stroke: dominantColor, "stroke-width": 2.2, class: "glow",
    }));
    if (mix) {
      const segs = [["solar", COLORS.solar], ["battery", COLORS.battery], ["grid", COLORS.gridNode]];
      let segY = busTop + 3;
      const innerH = busH - 6;
      segs.forEach(([key, color]) => {
        const segH = mix[key] * innerH;
        if (segH > 0.5) {
          busGroup.appendChild(svgEl("rect", {
            x: busX - invBarW / 2 + 3, y: segY, width: invBarW - 6, height: segH,
            fill: color, opacity: 0.85,
          }));
        }
        segY += segH;
      });
    }
    const busLabel = svgEl("text", { x: busX, y: busTop - 24, "text-anchor": "middle", class: "node-label", style: `fill:${COLORS.text}` });
    busLabel.textContent = "Switchboard";
    busGroup.appendChild(busLabel);
    nodes.push(busGroup);

    invResults.forEach((r) => {
      // Direction now follows real net flow (r.reversed, see netW's own
      // comment above) instead of always drawing inverter->bus regardless
      // of whether this inverter is actually a net importer right now.
      if (r.reversed) {
        lines.push(this._line(busX - invBarW / 2, r.y, r.x, r.y, r.active, r.color));
      } else {
        lines.push(this._line(r.x, r.y, busX - invBarW / 2, r.y, r.active, r.color));
      }
    });

    // Real, live list of which (if any) load forecasts failed during the
    // Solver's last solve (2026-08-17, see COLORS.forecastWarning's own
    // comment) -- read once per render from the same standalone
    // aggregate sensor nimbus_solver_forecast_writer.py already
    // publishes (sensor.nimbus_household_load_total_forecast), not
    // re-derived or separately polled here. Missing/unavailable sensor
    // (e.g. before the writer's first ever run) degrades to an empty
    // Set, same as "nothing has failed" -- never breaks rendering.
    const failedForecastsState = this._entityState("sensor.nimbus_household_load_total_forecast");
    const failedForecasts = new Set(
      (failedForecastsState && failedForecastsState.attributes && failedForecastsState.attributes.failed_load_entities) || []
    );

    // Load connector lines match whichever source (solar/battery/grid-
    // import) is genuinely dominant right now, same color language as
    // everywhere else on the card: orange=solar, blue=battery, red=grid
    // import ("grid is evil" -- deliberate design choice, not a health/
    // warning indicator here). dominantColor itself is computed above
    // (before the switchboard bus outline is drawn), reused here as-is.
    // A sub-device hangs off its circuit's tile, not the bus (#2293): one
    // spine per circuit, down to its last sub-device, and a stub into each.
    // The indent leaves each stub's arrow room to show, and one spine means
    // no arrow lands on another.
    const subIndent = 64;
    const spineX = loadX0 + 12;
    let parentY = null;
    let spine = null;
    const flushSpine = () => {
      if (spine) lines.push(this._line(spineX, spine.top, spineX, spine.bottom, spine.active, dominantColor));
      spine = null;
    };
    loads.forEach((load, i) => {
      const ly = loadsTop + i * (tileH + tileGap);
      if (load.sub && parentY !== null) {
        const tile = this._loadTile(loadX0 + subIndent + (tileW - subIndent) / 2, ly, tileW - subIndent, tileH, { ...load, name: "↳ " + load.name }, failedForecasts);
        if (!spine) spine = { top: parentY + tileH / 2, bottom: ly, active: false };
        spine.bottom = ly;
        spine.active = spine.active || tile.active;
        lines.push(this._line(spineX, ly, loadX0 + subIndent, ly, tile.active, dominantColor));
        nodes.push(tile.group);
        return;
      }
      flushSpine();
      parentY = ly;
      const tile = this._loadTile(loadX0 + tileW / 2, ly, tileW, tileH, load, failedForecasts);
      lines.push(this._line(busX + invBarW / 2, ly, loadX0, ly, tile.active, dominantColor));
      nodes.push(tile.group);
    });
    ctrlLoads.forEach((ctrl, j) => {
      const ly = loadsTop + (loads.length + j) * (tileH + tileGap);
      const tile = this._controllableTile(loadX0 + tileW / 2, ly, tileW, tileH, ctrl);
      lines.push(this._line(busX + invBarW / 2, ly, loadX0, ly, tile.active, dominantColor));
      nodes.push(tile.group);
    });

    // ---- Grid: centered on the bus, with live price/FIT and today's
    // import/export kWh. ----
    const gmW = 150, gmH = 68;
    const gmY = busTop - 70;
    const meterState = this._entityState(cfg.switchboard.grid_meter);
    const meterVal = fmtValue(meterState);
    const buyPrice = cfg.switchboard.import_price ? topologyPrice(this._entityState(cfg.switchboard.import_price)) : NaN;
    const sellPrice = cfg.switchboard.export_price ? topologyPrice(this._entityState(cfg.switchboard.export_price)) : NaN;
    const impDaily = cfg.switchboard.import_energy_daily ? fmtValue(this._entityState(cfg.switchboard.import_energy_daily)) : null;
    const expDaily = cfg.switchboard.export_energy_daily ? fmtValue(this._entityState(cfg.switchboard.export_energy_daily)) : null;
    const gmSub = [];
    const money = nimbusTopologyMoney(this._hass);
    if (!Number.isNaN(buyPrice) || !Number.isNaN(sellPrice)) {
      gmSub.push(`Buy ${Number.isNaN(buyPrice) ? "—" : money.amount + buyPrice.toFixed(2)}  ·  Sell ${Number.isNaN(sellPrice) ? "—" : money.amount + sellPrice.toFixed(2)}`);
    }
    if (impDaily || expDaily) {
      gmSub.push(`↓${impDaily ? impDaily.text : "—"}  ↑${expDaily ? expDaily.text : "—"}`);
    }
    // logger_meter_total_active_power sign convention, confirmed directly
    // against a live reading (-11.5kW while genuinely selling): negative =
    // exporting/selling, positive = importing/buying -- matches how
    // _busMix() already treats this same entity elsewhere in this file.
    // A meter that counts the other way is turned round (_gridSign).
    const meterW = toWatts(meterState) * this._gridSign();
    const exporting = meterVal.healthy && !Number.isNaN(meterW) && meterW < -5;
    const importing = meterVal.healthy && !Number.isNaN(meterW) && meterW > 5;
    const gridActive = exporting || importing;
    const gmNode = this._box(busX, gmY, gmW, gmH, {
      kind: "grid",
      iconKind: "bolt", label: "Grid", valueText: meterVal.text, subLines: gmSub,
      color: exporting ? COLORS.gridSell : COLORS.gridNode, healthy: meterVal.healthy,
      active: gridActive,
    });
    nodes.push(gmNode.group);
    // Importing: arrow points from Grid INTO the switchboard (original
    // direction). Exporting: arrow points OUT of the switchboard toward
    // Grid instead -- swap the line's own endpoints to reverse it, and
    // color it to match the box (blue, not the default orange).
    if (exporting) {
      lines.push(this._line(busX, busTop, gmNode.cx, gmY + gmH / 2, gridActive, COLORS.gridSell));
    } else {
      lines.push(this._line(gmNode.cx, gmY + gmH / 2, busX, busTop, gridActive));
    }

    // ---- Whole-house headline + real daily kWh stats (solar generation,
    // battery charge/discharge, house load) sourced from this system's
    // own already-working sunsynk/power-flow-card-plus configs. Each daily
    // figure gets its own bold number + small caption block (matching the
    // reference card's own style) instead of being buried in one small
    // dim line -- these were reported as "still missing" when they were
    // too small/crammed to notice. ----
    const wh = cfg.whole_house;
    let whGroup = null;
    let whHeight = 0;
    if (wh) {
      const whLive = fmtValue(this._entityState(wh.live));
      const whFc = fmtValue(this._entityState(wh.forecast));
      const houseDaily = cfg.switchboard.house_load_energy_daily ? fmtValue(this._entityState(cfg.switchboard.house_load_energy_daily)) : null;
      const solarDaily = cfg.switchboard.solar_energy_daily ? fmtValue(this._entityState(cfg.switchboard.solar_energy_daily)) : null;
      const chgDaily = cfg.switchboard.battery_charge_daily ? fmtValue(this._entityState(cfg.switchboard.battery_charge_daily)) : null;
      const dischgDaily = cfg.switchboard.battery_discharge_daily ? fmtValue(this._entityState(cfg.switchboard.battery_discharge_daily)) : null;

      whHeight = 78;
      whGroup = svgEl("g", {});
      whGroup.appendChild(icon("house", 22, 22, 9, COLORS.wh));
      const val = svgEl("text", { x: 38, y: 24, class: "wh-value", style: `fill:${COLORS.wh}` });
      val.textContent = `${whLive.text}  /  ${whFc.text}`;
      whGroup.appendChild(val);
      const lbl = svgEl("text", { x: 38, y: 36, class: "wh-label", style: `fill:${COLORS.textDim}` });
      lbl.textContent = "WHOLE HOUSE — LIVE / FORECAST";
      whGroup.appendChild(lbl);

      const statBlocks = [];
      if (solarDaily) statBlocks.push({ value: solarDaily.text, label: "DAILY SOLAR", color: COLORS.solar });
      if (chgDaily || dischgDaily) statBlocks.push({ value: `↓${chgDaily ? chgDaily.text : "—"} ↑${dischgDaily ? dischgDaily.text : "—"}`, label: "DAILY BATTERY", color: COLORS.battery });
      if (houseDaily) statBlocks.push({ value: houseDaily.text, label: "DAILY LOAD", color: COLORS.wh });
      statBlocks.forEach((s, i) => {
        const sx = 20 + i * 155;
        const sv = svgEl("text", { x: sx, y: 60, class: "stat-value", style: `fill:${s.color}` });
        sv.textContent = s.value;
        whGroup.appendChild(sv);
        const sl = svgEl("text", { x: sx, y: 71, class: "stat-label", style: `fill:${COLORS.textDim}` });
        sl.textContent = s.label;
        whGroup.appendChild(sl);
      });

      // Basic weather: icon + temperature + condition + a live clock.
      // Positioned to the right of the daily stat blocks -- plenty of
      // empty header-row space out there before the Grid box's own
      // column starts.
      const wxState = cfg.weather ? this._entityState(cfg.weather) : undefined;
      if (wxState) {
        const wxHealthy = wxState.state !== "unavailable" && wxState.state !== "unknown";
        const wxKind = WEATHER_ICON_KIND[wxState.state] || "cloud";
        const wxTemp = wxState.attributes && wxState.attributes.temperature;
        const wxUnit = (wxState.attributes && wxState.attributes.temperature_unit) || "°C";
        const wxX = 20 + statBlocks.length * 155 + 15;
        whGroup.appendChild(icon(wxKind, wxX, 55, 15, wxHealthy ? COLORS.wh : COLORS.unavailable));
        const wxVal = svgEl("text", { x: wxX + 26, y: 60, class: "stat-value", style: `fill:${wxHealthy ? COLORS.wh : COLORS.unavailable}` });
        wxVal.textContent = wxHealthy && typeof wxTemp === "number" ? `${wxTemp.toFixed(0)}${wxUnit}` : "—";
        whGroup.appendChild(wxVal);
        const now = new window.NimbusHouseDate();
        const hh = String(now.getHours()).padStart(2, "0");
        const mm = String(now.getMinutes()).padStart(2, "0");
        const conditionLabel = wxHealthy ? wxState.state.replace(/-/g, " ") : "unavailable";
        const wxLbl = svgEl("text", { x: wxX + 26, y: 71, class: "stat-label", style: `fill:${COLORS.textDim}` });
        wxLbl.textContent = `${conditionLabel} · ${hh}:${mm}`;
        whGroup.appendChild(wxLbl);
      }
    }

    const totalW = Math.max(loadX0 + tileW, busX + 260) + 20;
    const totalH = busBottom + 20;
    // Prefer the real, live version (read off any Nimbus device's own
    // sw_version, see _discoverNimbusVersion() above); falls back to the
    // static topology_map.yaml value only if the live lookup can't find
    // anything (older HA frontend, or a Nimbus version predating this).
    const nimbusVersion = this._discoverNimbusVersion() || cfg.nimbus_version;
    const footerHeight = nimbusVersion ? 20 : 0;

    // nimbus issue #1531 (tester finding): the Grid box is placed ABOVE the
    // bus in diagram coordinates (gmY = busTop - 70, so its top edge is at
    // y = -69), and the only thing that used to move the diagram down into
    // the viewBox was the whole-house header's own height -- which is 0 on
    // every install whose card YAML has no `whole_house` block, i.e. every
    // install following docs/dashboards.md. The reference household's
    // dashboard happens to set it, so the box was never seen cut off there.
    // Shift by whatever the topmost element actually needs, independent of
    // the header: with the header present this is 79 instead of 78 (one
    // pixel); without it, 79 instead of 0, which brings the Grid box into
    // view. The header group itself is not shifted and shares no horizontal
    // space with the Grid column, so the two still never collide.
    const diagramTop = gmY - gmH / 2;
    const topShift = Math.max(whHeight, Math.ceil(-diagramTop) + 10);

    this._svg.setAttribute("viewBox", `0 0 ${totalW} ${totalH + topShift + footerHeight}`);
    // Mobile fix (see the CSS comment in _buildStaticShell()): floors the
    // rendered width at this diagram's own true native pixel scale, every
    // render (totalW itself varies with the real, auto-discovered load
    // count) -- a container wider than this still gets the existing 100%
    // stretch-to-fill behavior untouched; a container narrower than this
    // (a phone) now scrolls instead of squeezing every label illegible.
    this._svg.style.minWidth = `${totalW}px`;
    this._svg.innerHTML = "";
    const defs = svgEl("defs", {}, [
      svgEl("filter", { id: "glow", x: "-60%", y: "-60%", width: "220%", height: "220%" }, [
        svgEl("feGaussianBlur", { stdDeviation: 2.2, result: "blur" }),
        svgEl("feMerge", {}, [
          svgEl("feMergeNode", { in: "blur" }),
          svgEl("feMergeNode", { in: "SourceGraphic" }),
        ]),
      ]),
    ]);
    this._svg.appendChild(defs);

    const shiftGroup = svgEl("g", { transform: `translate(0, ${topShift})` });
    lines.forEach((l) => shiftGroup.appendChild(l));
    nodes.forEach((n) => shiftGroup.appendChild(n));
    this._svg.appendChild(shiftGroup);
    if (whGroup) this._svg.appendChild(whGroup);

    if (nimbusVersion) {
      const footer = svgEl("text", {
        x: totalW / 2, y: topShift + totalH + 14, "text-anchor": "middle",
        class: "node-value-sub", style: `fill:${COLORS.textDim}`,
      });
      footer.textContent = `Powered by Nimbus v${nimbusVersion}`;
      this._svg.appendChild(footer);
    }
  }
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

// nimbus #1702: the card editor. Topology sensors are shown, not edited:
// they are set in Nimbus -> Configure -> Topology diagram settings, and the
// card follows them with no card edit. Entries left in the card's own config
// that the wizard overrides are listed as ignored, with a button to remove
// them from the card.
const TOPOLOGY_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function topologyEscape(text) {
  return String(text).replace(/[&<>"']/g, (c) => TOPOLOGY_ESCAPES[c]);
}

class NimbusTopologyCardEditor extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this._draw();
  }

  set hass(hass) {
    window.NimbusHouseDate.zone = hass && hass.config && hass.config.time_zone;
    this._hass = hass;
    this._draw();
  }

  _draw() {
    if (!this._hass || !this._config) return;
    const state = this._hass.states["sensor.nimbus_topology_config"];
    const attrs = state ? state.attributes || {} : null;
    const where = "Nimbus &rarr; Configure &rarr; Topology diagram settings";
    if (!topologyWizardHolds(attrs)) {
      this.innerHTML = `<div style="padding:8px 0;line-height:1.5">
        This install has no Topology settings yet. Set the sensors in
        <b>${where}</b>. Until then the card uses the <code>switchboard</code>
        and <code>inverters</code> entries in its own YAML (code editor).
      </div>`;
      return;
    }
    const sb = topologyWizardSwitchboard(attrs);
    const rows = Object.keys(TOPOLOGY_SWITCHBOARD_FIELDS).map((key) => {
      const label = TOPOLOGY_SWITCHBOARD_FIELDS[key][1];
      const value = sb[key] ? `<code>${topologyEscape(sb[key])}</code>` : "<i>not set</i>";
      return `<tr><td style="padding:2px 12px 2px 0">${label}</td><td>${value}</td></tr>`;
    }).join("");
    const counts = [
      [(attrs.power_sources || []).length, "power source"],
      [(attrs.pv_strings || []).length, "PV string"],
      [(attrs.battery_towers || []).length, "battery tower"],
    ].map(([n, what]) => `${n} ${what}${n === 1 ? "" : "s"}`).join(", ");
    const ignored = topologyIgnoredEntries(this._config, attrs);
    const ignoredHtml = ignored.length
      ? `<div style="margin-top:12px;padding:8px;border-left:3px solid var(--warning-color, #ffa600)">
          <b>Ignored:</b> this card's own ${ignored.map((e) => `<code>${topologyEscape(e)}</code>`).join(", ")}.
          The settings above are used instead.
          <div style="margin-top:8px"><button id="nimbus-topology-clear">Remove them from this card</button></div>
        </div>`
      : "";
    this.innerHTML = `<div style="padding:8px 0;line-height:1.5">
      <div>Set in <b>${where}</b>. To change one, change it there; this card follows.</div>
      <table style="margin-top:8px;border-collapse:collapse">${rows}</table>
      <div style="margin-top:8px">${counts}.</div>
      ${ignoredHtml}
    </div>`;
    const button = this.querySelector("#nimbus-topology-clear");
    if (button) {
      button.addEventListener("click", () => {
        const config = { ...this._config, switchboard: {}, inverters: [] };
        this.dispatchEvent(new CustomEvent("config-changed", {
          detail: { config }, bubbles: true, composed: true,
        }));
      });
    }
  }
}

nimbusRegisterCard("nimbus-topology-card-editor", NimbusTopologyCardEditor);
nimbusRegisterCard("nimbus-topology-card", TopologyCard);
// nimbus issue #519: kept as a back-compat alias for one or two releases
// -- a dashboard already using `type: custom:switchboard-topology-card`
// (the card's original registered name) must keep rendering after this
// rename. Custom elements can't register the same class under a second
// tag name directly, hence the trivial subclass.
nimbusRegisterCard("switchboard-topology-card", class extends TopologyCard {});

window.customCards = window.customCards || [];
window.customCards.push({
  type: "nimbus-topology-card",
  name: "Nimbus Topology",
  description: "Nimbus switchboard power-flow diagram — inverters, batteries, loads.",
});
