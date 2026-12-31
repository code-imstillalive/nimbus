// nimbus-chart-card.js
//
// Nimbus's own chart card, drawn with Apache ECharts (Apache-2.0), which
// Nimbus ships beside this file (echarts.min.js). It replaces the
// apexcharts-card (HACS) the Forecaster and Solver tabs used to need, so a new
// install draws every Nimbus chart with nothing extra to install
// (household, 10 Dec 2026: "if this is a native ha chart system it would
// simplify... no need for apex").
//
// It reads the same settings Nimbus wrote for apexcharts-card, the part of
// that card's options Nimbus uses: header (title, values), graph_span, span
// (start / end / offset), now, update_interval, chart_type (donut,
// radialBar), yaxis (id, min, max, decimals, opposite, show, title,
// tickAmount, label formatter), and per series entity, attribute,
// data_generator, transform, group_by, extend_to, type, curve, color,
// stroke_width, stroke_dash, opacity, unit, float_precision, min/max and
// show (in_header, in_legend, in_chart). The card keeps apexcharts-card's
// element ids (#header, #header__title, #header__states, #graph-wrapper), so
// card-mod styles written for it keep working.
//
// How it fetches and redraws, kept deliberately light:
//   * history is read once, then only the part since the last read
//     (each series keeps its own points in memory);
//   * the chart redraws on its update_interval (1 minute if none is given),
//     never on every state change of the entities it draws;
//   * the drawing stops while the card is off screen.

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

const NC_ECHARTS_URL = "/nimbus_load/echarts.min.js?v=6.1.0";
const NC_PALETTE = ["#4fa3ff", "#ffb340", "#3ddc84", "#ff4d8d", "#4FC3C7", "#ab47bc", "#e8615f", "#9aa0ac"];

function ncLoadEcharts(hass) {
  if (!window.__nimbusEcharts) {
    // Its own copy, given the home's clock: ECharts puts its hours and its
    // midnights on the axis by the Date it is handed.
    const url = hass && typeof hass.hassUrl === "function" ? hass.hassUrl(NC_ECHARTS_URL) : NC_ECHARTS_URL;
    window.__nimbusEcharts = fetch(url).then((r) => {
      if (!r.ok) throw new Error("ECharts did not load from " + NC_ECHARTS_URL);
      return r.text();
    }).then((code) => {
      const lib = {};
      new Function("exports", "module", "Date", code)(lib, {}, window.NimbusHouseDate);
      if (!lib.init) throw new Error("ECharts did not start");
      return lib;
    }).catch((e) => {
      window.__nimbusEcharts = null;
      throw e;
    });
  }
  return window.__nimbusEcharts;
}

// "5min", "1h", "-12h", "+48h", "4d", "10sec" -> milliseconds
function ncDur(v, dflt) {
  if (typeof v === "number") return v;
  const m = /^\s*([+-]?)(\d+(?:\.\d+)?)\s*(ms|s|sec|second|seconds|min|minute|minutes|m|h|hour|hours|d|day|days|w|week|weeks)\s*$/i.exec(String(v || ""));
  if (!m) return dflt === undefined ? 0 : dflt;
  const unit = m[3].toLowerCase();
  const k =
    unit === "ms" ? 1 :
    ["s", "sec", "second", "seconds"].includes(unit) ? 1e3 :
    ["min", "minute", "minutes", "m"].includes(unit) ? 6e4 :
    ["h", "hour", "hours"].includes(unit) ? 36e5 :
    ["d", "day", "days"].includes(unit) ? 864e5 : 6048e5;
  return (m[1] === "-" ? -1 : 1) * parseFloat(m[2]) * k;
}

function ncStartOf(t, unit) {
  const d = new window.NimbusHouseDate(t);
  switch (String(unit)) {
    case "minute": d.setSeconds(0, 0); break;
    case "hour": d.setMinutes(0, 0, 0); break;
    case "day": d.setHours(0, 0, 0, 0); break;
    case "week": { d.setHours(0, 0, 0, 0); const wd = (d.getDay() + 6) % 7; d.setDate(d.getDate() - wd); break; }
    case "month": d.setHours(0, 0, 0, 0); d.setDate(1); break;
    case "year": d.setHours(0, 0, 0, 0); d.setMonth(0, 1); break;
    default: break;
  }
  return d.getTime();
}

function ncEndOf(t, unit) {
  const s = new window.NimbusHouseDate(ncStartOf(t, unit));
  switch (String(unit)) {
    case "minute": s.setMinutes(s.getMinutes() + 1); break;
    case "hour": s.setHours(s.getHours() + 1); break;
    case "day": s.setDate(s.getDate() + 1); break;
    case "week": s.setDate(s.getDate() + 7); break;
    case "month": s.setMonth(s.getMonth() + 1); break;
    case "year": s.setFullYear(s.getFullYear() + 1); break;
    default: break;
  }
  return s.getTime();
}

// "EVAL:function (v) {...}" -> the function; anything else -> undefined
function ncEval(v) {
  if (typeof v === "function") return v;
  if (typeof v !== "string" || !v.startsWith("EVAL:")) return undefined;
  try {
    return new Function("Date", "return (" + v.slice(5) + ");")(window.NimbusHouseDate);
  } catch (_e) {
    return undefined;
  }
}

function ncNum(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : parseFloat(v);
  return Number.isFinite(n) ? n : null;
}

// a value as the header shows it: rounded to its precision, no trailing zeros
function ncFmt(v, precision) {
  if (v === null || v === undefined || !Number.isFinite(v)) return "–";
  const p = Number.isInteger(precision) ? precision : 1;
  const r = parseFloat(v.toFixed(p));
  return String(Object.is(r, -0) ? 0 : r);
}

const NC_GROUP = {
  last: (v) => v[v.length - 1],
  first: (v) => v[0],
  max: (v) => Math.max(...v),
  min: (v) => Math.min(...v),
  sum: (v) => v.reduce((a, b) => a + b, 0),
  avg: (v) => v.reduce((a, b) => a + b, 0) / v.length,
  median: (v) => { const s = [...v].sort((a, b) => a - b); const m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; },
  delta: (v) => v[v.length - 1] - v[0],
  diff: (v) => v[v.length - 1] - v[0],
};

// Runs of zero become gaps. A step ends where the zero starts, so the point
// there is given twice: once at the last value, once as the gap.
function ncHideZero(pts) {
  const out = [];
  let prev = null;
  for (const [t, v] of pts) {
    if (v) out.push([t, v]);
    else if (prev) out.push([t, prev], [t, null]);
    prev = v;
  }
  return out;
}

class NimbusChartCard extends HTMLElement {
  static getStubConfig() {
    return { header: { show: true, title: "Chart" }, series: [] };
  }

  setConfig(config) {
    if (!config || !Array.isArray(config.series)) throw new Error("nimbus-chart-card: series is required");
    // Home Assistant freezes the config it hands a card; the card keeps its
    // prepared transforms and generators on each series, so it works on a copy.
    this._c = JSON.parse(JSON.stringify(config));
    this._cache = {};
    this._built = false;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    if (this._hass) this._start();
  }

  set hass(hass) {
    window.NimbusHouseDate.zone = hass && hass.config && hass.config.time_zone;
    const first = !this._hass;
    this._hass = hass;
    if (first && this._c && this.isConnected) this._start();
  }

  get hass() {
    return this._hass;
  }

  connectedCallback() {
    if (this._c && this._hass) this._start();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    this._timer = null;
    if (this._ro) this._ro.disconnect();
    this._ro = null;
    if (this._ec) this._ec.dispose();
    this._ec = null;
    this._built = false;
  }

  getCardSize() {
    const h = ncNum(((this._c || {}).apex_config || {}).chart && this._c.apex_config.chart.height) || 300;
    return Math.ceil(h / 50) + 2;
  }

  _type() {
    return (this._c && this._c.chart_type) || "line";
  }

  _build() {
    const c = this._c;
    const hdr = c.header || {};
    const sub = (((c.apex_config || {}).subtitle) || {}).text;
    const h = ncNum((((c.apex_config || {}).chart) || {}).height) || 300;
    this.shadowRoot.innerHTML =
      "<style>" +
      ":host{display:block;height:100%}" +
      "ha-card{height:100%;box-sizing:border-box;overflow:hidden;display:flex;flex-direction:column;padding:0 0 8px;container-type:inline-size}" +
      "#header{padding:12px 16px 2px;flex:none}" +
      "#header__title{font-size:var(--ha-card-header-font-size,20px);line-height:1.3;color:var(--secondary-text-color);font-weight:500;margin:0 0 6px}" +
      "#header__states{display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px clamp(10px,4cqw,22px)}" +
      ".st{display:flex;flex-direction:column;min-width:0}" +
      ".st .v{font-size:clamp(17px,7cqw,28px);font-weight:500;line-height:1.1;white-space:nowrap}" +
      ".st .v small{font-size:.55em;font-weight:400;opacity:.85;margin-left:1px}" +
      ".st .n{font-size:clamp(11px,3.4cqw,13px);color:var(--primary-text-color);opacity:.9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}" +
      "#graph-wrapper{flex:1 1 auto;display:flex;flex-direction:column;min-height:0}" +
      ".sub{margin:4px 16px 0;color:var(--secondary-text-color);font-size:12px;line-height:1.4;flex:none}" +
      "#graph{width:100%;height:" + h + "px;flex:1 1 auto;min-height:120px}" +
      ".lg{display:flex;flex-wrap:wrap;justify-content:center;gap:4px 14px;padding:4px 14px 0;font-size:12.5px;color:var(--primary-text-color)}" +
      ".lg span{cursor:pointer;white-space:nowrap;display:inline-flex;align-items:center;gap:6px}" +
      ".lg span.off{opacity:.35}" +
      ".lg i{width:10px;height:10px;border-radius:50%;display:inline-block;flex:none}" +
      ".err{padding:12px 16px;color:var(--error-color,#db4437);font-size:13px}" +
      "</style>" +
      "<ha-card><div id=\"header\"></div><div id=\"graph-wrapper\"><div class=\"sub\"></div><div id=\"graph\"></div><div class=\"lg\"></div></div></ha-card>";
    const header = this.shadowRoot.getElementById("header");
    if (hdr.show !== false) {
      if (hdr.title) {
        const t = document.createElement("div");
        t.id = "header__title";
        t.textContent = hdr.title;
        header.appendChild(t);
      }
      const states = document.createElement("div");
      states.id = "header__states";
      header.appendChild(states);
    }
    const subEl = this.shadowRoot.querySelector(".sub");
    if (sub) subEl.textContent = sub; else subEl.remove();
    this._built = true;
  }

  async _start() {
    if (!this._c || !this._hass || !this.isConnected) return;
    if (!this._built) this._build();
    if (!this._timer) {
      const every = Math.max(ncDur(this._c.update_interval, 6e4), 5e3);
      this._timer = setInterval(() => this._refresh(), every);
    }
    try {
      const echarts = await ncLoadEcharts(this._hass);
      if (!this.isConnected) return;
      const el = this.shadowRoot.getElementById("graph");
      if (!this._ec) {
        this._ec = echarts.init(el, null, { renderer: "canvas" });
        this._ro = new ResizeObserver(() => {
          if (!this._ec) return;
          this._ec.resize();
          // ring and breakdown layouts are computed from the size: redo them
          if (this._last) this._ec.setOption(this._option(...this._last), { notMerge: true, lazyUpdate: true });
        });
        this._ro.observe(el);
      }
      await this._refresh();
    } catch (err) {
      this._error(err);
    }
  }

  _error(err) {
    const g = this.shadowRoot && this.shadowRoot.getElementById("graph");
    if (!g) return;
    const d = document.createElement("div");
    d.className = "err";
    d.textContent = "Nimbus chart: " + String(err && err.message ? err.message : err);
    g.replaceWith(d);
  }

  _window() {
    const c = this._c, now = Date.now();
    const sp = c.span || {};
    const len = ncDur(c.graph_span || "24h", 864e5);
    let start, end;
    if (sp.start) { start = ncStartOf(now, sp.start); end = start + len; }
    else if (sp.end) { end = ncEndOf(now, sp.end); start = end - len; }
    else { end = now; start = end - len; }
    if (sp.offset) { const o = ncDur(sp.offset); start += o; end += o; }
    return { start, end, now };
  }

  _show(s) {
    const sh = s.show || {};
    return {
      header: sh.in_header !== false,
      legend: sh.in_legend !== false,
      chart: sh.in_chart !== false,
      legendValue: sh.legend_value !== false,
    };
  }

  // the value of a history state for a series: attribute or state, transformed
  _value(s, st) {
    if (!st) return null;
    let x = s.attribute ? (st.attributes || {})[s.attribute] : st.state;
    if (s.transform) {
      try {
        if (!s._tf) s._tf = new Function("x", "hass", "entity", "'use strict'; " + s.transform);
        x = s._tf.call(this, x, this._hass, st);
      } catch (_e) {
        return null;
      }
    }
    return ncNum(x);
  }

  async _history(s, win) {
    const key = s.entity + "|" + (s.attribute || "");
    const cache = (this._cache[key] = this._cache[key] || { pts: [], to: 0 });
    const from = cache.to ? Math.max(cache.to - 6e4, win.start) : win.start;
    const to = Math.min(win.end, win.now);
    if (to > from) {
      const r = await this._hass.callWS({
        type: "history/history_during_period",
        start_time: new Date(from).toISOString(),
        end_time: new Date(to).toISOString(),
        entity_ids: [s.entity],
        minimal_response: !s.attribute,
        no_attributes: !s.attribute,
        significant_changes_only: false,
      });
      const rows = (r && r[s.entity]) || [];
      const fresh = [];
      let attrs = {};
      for (const row of rows) {
        if (row.a) attrs = row.a;
        const t = ((s.attribute ? row.lu : (row.lc || row.lu)) || 0) * 1000;
        const st = { state: row.s, attributes: s.attribute ? attrs : {}, entity_id: s.entity };
        fresh.push([Math.max(t, from), this._value(s, st)]);
      }
      cache.pts = cache.pts.filter((p) => p[0] < from).concat(fresh);
      cache.to = to;
    }
    // keep one point before the window, for a line that starts at its left edge
    const cut = cache.pts.findIndex((p) => p[0] >= win.start);
    if (cut > 1) cache.pts = cache.pts.slice(cut - 1);
    return cache.pts;
  }

  _group(s, pts, win) {
    const g = s.group_by;
    if (!g || !g.duration) return pts;
    const dur = ncDur(g.duration, 0);
    if (!dur) return pts;
    const fn = NC_GROUP[g.func || "avg"] || NC_GROUP.avg;
    const fill = g.fill || "last";
    const stop = Math.min(win.end, win.now);
    const out = [];
    let i = 0, prev = null;
    while (i < pts.length && pts[i][0] < win.start) { if (pts[i][1] !== null) prev = pts[i][1]; i++; }
    for (let b = win.start; b < stop; b += dur) {
      const vals = g.start_with_last && prev !== null ? [prev] : [];
      while (i < pts.length && pts[i][0] < b + dur) { if (pts[i][1] !== null) vals.push(pts[i][1]); i++; }
      if (vals.length) { const v = fn(vals); out.push([b, v]); prev = vals[vals.length - 1]; }
      else if (fill === "last") { if (prev !== null) out.push([b, prev]); }
      else out.push([b, fill === "zero" ? 0 : null]);
    }
    return out;
  }

  async _data(s, win) {
    if (s.data_generator) {
      const AF = Object.getPrototypeOf(async function () {}).constructor;
      if (!s._gen) s._gen = new AF("Date", "entity", "start", "end", "hass", "moment", "'use strict'; " + s.data_generator);
      const d = await s._gen.call(this, window.NimbusHouseDate, this._hass.states[s.entity], new Date(win.start), new Date(win.end), this._hass, undefined);
      return (Array.isArray(d) ? d : []).map((p) => Array.isArray(p) ? [+new Date(p[0]), ncNum(p[1])] : [+new Date(p.x), ncNum(p.y)]);
    }
    return this._group(s, await this._history(s, win), win);
  }

  // the value a series shows in the header and legend
  _current(s, pts, win) {
    if (!s.data_generator) return this._value(s, this._hass.states[s.entity]);
    let v = null;
    for (const p of pts) { if (p[0] <= win.now && p[1] !== null) v = p[1]; }
    // Nothing up to now: the next one to come. It took the last, so the battery
    // level showed where the plan ends, days ahead.
    if (v === null) for (const p of pts) if (p[1] !== null) { v = p[1]; break; }
    return v;
  }

  _unit(s) {
    if (s.unit !== undefined) return s.unit;
    if (s.attribute) return "";
    const st = this._hass.states[s.entity];
    return (st && st.attributes && st.attributes.unit_of_measurement) || "";
  }

  async _refresh() {
    if (!this._ec || !this._hass || !this.isConnected) return;
    try {
      const win = this._window();
      // The near-white line of our own charts is the theme's text colour, so it
      // shows on a light theme too (nimbus #2872), in tabs added before as well.
      const ink = this._colours().ink;
      const colour = (c) => (String(c).toLowerCase() === "#e8eaf0" ? ink : c);
      const list = (this._c.series || []).map((s, i) => ({ s, i, color: colour(s.color || NC_PALETTE[i % NC_PALETTE.length]) }));
      for (const x of list) {
        const sh = this._show(x.s);
        x.show = sh;
        x.pts = sh.chart || sh.header || sh.legend ? await this._data(x.s, win) : [];
        const isBar = ["column", "bar"].includes(x.s.type || this._type());
        // A recorded state holds until it changes: carry the last one up to
        // now, so a reading that has not changed today (one point) is still
        // drawn as a line, as apexcharts-card did.
        if (!x.s.data_generator && !isBar && x.pts.length) {
          const until = Math.min(win.now, win.end);
          const last = x.pts[x.pts.length - 1];
          if (last[0] < until && last[1] !== null) x.pts = x.pts.concat([[until, last[1]]]);
        }
        if (x.s.extend_to !== false && !isBar && x.pts.length && !["donut", "pie", "radialBar"].includes(this._type())) {
          const target = x.s.extend_to === "now" ? Math.min(win.now, win.end) : win.end;
          const last = x.pts[x.pts.length - 1];
          if (last[0] < target) x.pts = x.pts.concat([[target, last[1]]]);
        }
        x.value = this._current(x.s, x.pts, win);
        // Drawn only where there is something: no line along zero, and no
        // legend entry in a window without any.
        if (x.s.hide_zero) {
          x.pts = ncHideZero(x.pts);
          if (!x.pts.some((p) => p[0] >= win.start && p[0] <= win.end && p[1] !== null)) x.show = { ...sh, legend: false };
        }
        x.unit = this._unit(x.s);
        x.text = ncFmt(x.value, x.s.float_precision);
      }
      this._header(list);
      this._legend(list);
      this._last = [list, win];
      this._ec.setOption(this._option(list, win), { notMerge: true, lazyUpdate: true });
    } catch (err) {
      console.warn("nimbus-chart-card:", err);
    }
  }

  _header(list) {
    const box = this.shadowRoot.getElementById("header__states");
    if (!box) return;
    const colorize = (this._c.header || {}).colorize_states;
    const showStates = (this._c.header || {}).show_states === true;
    box.textContent = "";
    if (!showStates) return;
    for (const x of list) {
      if (!x.show.header) continue;
      const d = document.createElement("div");
      d.className = "st";
      const v = document.createElement("div");
      v.className = "v";
      v.textContent = x.text;
      if (colorize) v.style.color = x.color;
      if (x.unit) { const u = document.createElement("small"); u.textContent = x.unit; v.appendChild(u); }
      const n = document.createElement("div");
      n.className = "n";
      n.textContent = x.s.name || x.s.entity;
      d.appendChild(v);
      d.appendChild(n);
      box.appendChild(d);
    }
  }

  _legend(list) {
    const lg = this.shadowRoot.querySelector(".lg");
    if (!lg) return;
    const conf = ((this._c.apex_config || {}).legend) || {};
    const t = this._type();
    lg.textContent = "";
    if (conf.show === false || t === "donut" || t === "pie" || t === "radialBar") return;
    this._off = this._off || new Set();
    for (const x of list) {
      if (!x.show.legend || !x.show.chart) continue;
      const it = document.createElement("span");
      if (this._off.has(x.s.name)) it.classList.add("off");
      const dot = document.createElement("i");
      dot.style.background = x.color;
      it.appendChild(dot);
      const label = (x.s.name || x.s.entity) + (x.show.legendValue ? ": " + x.text + (x.unit ? " " + x.unit : "") : "");
      it.appendChild(document.createTextNode(label));
      it.addEventListener("click", () => {
        const name = x.s.name || x.s.entity;
        if (this._off.has(name)) this._off.delete(name); else this._off.add(name);
        it.classList.toggle("off");
        this._ec && this._ec.dispatchAction({ type: "legendToggleSelect", name });
      });
      lg.appendChild(it);
    }
  }

  _colours() {
    const cs = getComputedStyle(this);
    const v = (n, d) => (cs.getPropertyValue(n) || "").trim() || d;
    return { ink: v("--primary-text-color", "#e1e1e1"), mute: v("--secondary-text-color", "#9b9b9b"), line: v("--divider-color", "rgba(127,127,127,.25)"),
      card: v("--ha-card-background", v("--card-background-color", "#1c1c1c")) };
  }

  _option(list, win) {
    const c = this._c, t = this._type(), col = this._colours();
    const apex = c.apex_config || {};
    const base = {
      animation: false, backgroundColor: "transparent",
      textStyle: { color: col.ink, fontFamily: "var(--ha-font-family-body, Roboto, sans-serif)" },
    };
    const drawn = list.filter((x) => x.show.chart);
    if (t === "donut" || t === "pie") {
      return { ...base, tooltip: { trigger: "item", valueFormatter: (v) => v + "" },
        series: [{ type: "pie", radius: t === "donut" ? ["55%", "80%"] : "80%", center: ["50%", "50%"],
          itemStyle: { borderColor: col.card, borderWidth: 2 },
          label: { position: "inside", color: "#fff", fontWeight: 600, formatter: (p) => (p.value ? ncFmt(p.value, drawn[p.dataIndex].s.float_precision) : "") },
          labelLine: { show: false },
          data: drawn.map((x) => ({ name: x.s.name, value: x.value || 0, itemStyle: { color: x.color } })) }] };
    }
    if (t === "radialBar") {
      const pct = drawn.map((x) => {
        const lo = ncNum(x.s.min) ?? 0, hi = ncNum(x.s.max) ?? 100;
        return x.value === null ? 0 : Math.max(0, Math.min(100, ((x.value - lo) / (hi - lo)) * 100));
      });
      const want = (apex.legend || {}).show !== false;
      const W = this._ec ? this._ec.getWidth() : 400, H = this._ec ? this._ec.getHeight() : 280;
      const labels = drawn.map((x) => x.s.name + ":  " + x.text + (x.unit ? " " + x.unit : " %"));
      const fs = 13, rowH = 22, legW = want ? Math.max(...labels.map((l) => l.length)) * fs * 0.56 + 26 : 0;
      // legend beside the rings only when the rings stay at least as big as with it on top
      const besideR = (Math.min(W - legW - 24, H - 16)) / 2;
      const aboveR = (Math.min(W - 16, H - drawn.length * rowH - 20)) / 2;
      const beside = want && besideR >= aboveR;
      const R = Math.max(30, beside ? besideR : want ? aboveR : Math.min(W - 16, H - 16) / 2);
      const cx = beside ? 8 + (W - legW - 16) / 2 : W / 2;
      const cy = beside || !want ? H / 2 : drawn.length * rowH + 12 + (H - drawn.length * rowH - 12) / 2;
      const bw = Math.max(6, Math.min(16, R * 0.11));
      return { ...base, tooltip: { trigger: "item", formatter: (p) => drawn[p.dataIndex].s.name + ": " + drawn[p.dataIndex].text },
        graphic: want ? drawn.map((x, i) => ({ type: "group", ...(beside ? { right: 12 } : { left: Math.max(8, (W - legW) / 2) }), top: 8 + i * rowH, children: [
          { type: "circle", shape: { cx: 0, cy: 8, r: 6 }, style: { fill: x.color } },
          { type: "text", left: 12, top: 0, style: { text: labels[i], fill: col.ink, font: fs + "px Roboto, sans-serif" } }] })) : [],
        polar: { radius: [R * 0.3, R], center: [cx, cy] },
        angleAxis: { max: 100, startAngle: 90, show: false },
        radiusAxis: { type: "category", data: drawn.map((x) => x.s.name), inverse: true, show: false },
        series: [{ type: "bar", coordinateSystem: "polar", roundCap: true, barWidth: bw, showBackground: true,
          backgroundStyle: { color: "rgba(127,127,127,.15)" }, data: pct.map((v, i) => ({ value: v, itemStyle: { color: drawn[i].color } })) }] };
    }
    // axes: one per configured yaxis (by id), several on a side sit side by side
    const ycfg = Array.isArray(c.yaxis) && c.yaxis.length ? c.yaxis : [{}];
    const idx = (s) => { if (!s.yaxis_id) return 0; const k = ycfg.findIndex((y) => y.id === s.yaxis_id); return k < 0 ? 0 : k; };
    const off = { left: 0, right: 0 };
    const yAxis = ycfg.map((y, k) => {
      const ax = y.apex_config || {};
      const fmt = ncEval((ax.labels || {}).formatter);
      const dec = Number.isInteger(y.decimals) ? y.decimals : null;
      const side = y.opposite ? "right" : "left";
      let lo = ncNum(y.min), hi = ncNum(y.max);
      const flip = lo !== null && hi !== null && lo > hi;
      // apexcharts-card drew no axis when min was above max (the Forecaster's
      // humidity scale): the series draw upside down, the axis stays hidden
      const show = y.show !== false && !flip;
      if (flip) [lo, hi] = [hi, lo];
      const a = { type: "value", show, position: side, offset: show ? off[side] : 0, inverse: flip,
        min: lo ?? undefined, max: hi ?? undefined,
        splitNumber: ax.tickAmount || undefined, scale: lo === null && hi === null,
        interval: ax.tickAmount && lo !== null && hi !== null ? (hi - lo) / ax.tickAmount : undefined,
        name: (ax.title || {}).text || "", nameLocation: "middle", nameRotate: y.opposite ? -90 : 90, nameGap: 36,
        nameTextStyle: { color: col.ink, fontWeight: 600 },
        axisLabel: { color: col.mute, showMinLabel: Number.isInteger(ncNum(y.min) ?? 0), showMaxLabel: Number.isInteger(ncNum(y.max) ?? 0),
          formatter: (v) => (fmt ? fmt(v) : dec !== null ? v.toFixed(dec) : String(Math.round(v * 100) / 100)) },
        axisLine: { show: false }, splitLine: { show: k === 0, lineStyle: { color: col.line, type: "dashed" } } };
      if (show) off[side] += 62;
      return a;
    });
    // apexcharts-card's fill.opacity: one number for every series, or one per
    // drawn series, in order (the battery chart: [1, 1, 1, 0.15, 0.08, ...]).
    const fillCfg = (apex.fill || {}).opacity;
    const fillOp = (k) => ncNum(Array.isArray(fillCfg) ? fillCfg[k] : fillCfg);
    const series = drawn.map((x, k) => {
      const s = x.s, st = s.type || "line", bar = st === "column" || st === "bar";
      const width = ncNum(s.stroke_width) ?? 5, dash = ncNum(s.stroke_dash) || 0;
      const op = ncNum(s.opacity);
      const o = { name: s.name || s.entity, type: bar ? "bar" : "line", yAxisIndex: idx(s), data: x.pts, color: x.color,
        showSymbol: false, symbol: "none", connectNulls: false, z: 2, sampling: x.pts.length > 2000 ? "lttb" : undefined };
      if (bar) {
        o.itemStyle = { opacity: op ?? 0.9 };
        o.barMaxWidth = 26;
        if (s.stack) o.stack = String(s.stack);
        const dl = apex.dataLabels || {};
        if (dl.enabled) { const f = ncEval(dl.formatter); o.label = { show: true, position: "top", color: col.ink, fontSize: 11, formatter: (p) => (f ? f(p.value[1]) : ncFmt(p.value[1], 1)) }; }
      } else {
        const curve = s.curve || "smooth";
        o.step = curve === "stepline" ? "end" : false;
        o.smooth = curve === "smooth" ? 0.25 : false;
        const area = st === "area";
        o.lineStyle = { width, type: dash ? [dash, dash] : "solid", opacity: width === 0 ? 0 : area ? 1 : (op ?? 1) };
        if (area) o.areaStyle = { opacity: op ?? fillOp(k) ?? 0.7 };
        // `marker`: a flat mark at each point and no line, for a total over stacked bars
        if (s.marker) Object.assign(o, { showSymbol: true, symbol: "rect", symbolSize: [30, 3], sampling: undefined, z: 3, lineStyle: { opacity: 0 } });
        if (width === 0 && !area) { o.silent = true; o.tooltip = { show: false }; }
      }
      return o;
    });
    // marker lines: "now" and the horizontal annotations, each on its own axis,
    // carried by an empty helper series so no data series' tooltip changes
    const marks = new Map();
    const addMark = (axis, m) => { if (!marks.has(axis)) marks.set(axis, []); marks.get(axis).push(m); };
    // a white Now line is the theme's text colour, or a light theme hides it
    const nowColour = c.now && String(c.now.color).toLowerCase() === "#ffffff" ? col.ink : (c.now || {}).color;
    if (c.now && c.now.show) addMark(0, { xAxis: win.now, lineStyle: { color: nowColour || "#e91e63", width: 2, type: "dashed" }, label: { formatter: c.now.label || "", color: nowColour || col.ink, position: "end" } });
    for (const a of (apex.annotations || {}).yaxis || []) {
      const axis = Number.isInteger(a.yAxisIndex) && a.yAxisIndex < yAxis.length ? a.yAxisIndex : 0;
      addMark(axis, { yAxis: a.y, lineStyle: { color: a.borderColor || col.mute, width: a.borderWidth || 1, type: a.strokeDashArray ? "dashed" : "solid", opacity: a.opacity ?? 0.6 }, label: { show: false } });
    }
    for (const [axis, data] of marks) {
      series.push({ name: "__marks" + axis, type: "line", yAxisIndex: axis, data: [], silent: true, tooltip: { show: false }, markLine: { silent: true, symbol: "none", data } });
    }
    // every series a single bar at one moment (a breakdown): bars side by side
    const breakdown = drawn.length > 0 && drawn.every((x) => ["column", "bar"].includes(x.s.type || t) && x.pts.length <= 1);
    if (breakdown) {
      for (const o of series) {
        if (o.type !== "bar") continue;
        o.data = [o.data.length ? o.data[o.data.length - 1][1] : null];
        o.barMaxWidth = 80;
        o.barGap = "18%";
        if (o.label) {
          const f = o.label.formatter;
          const slot = (this._ec ? this._ec.getWidth() - 90 : 300) / Math.max(1, series.length);
          // narrow bars: whole dollars past 10, so neighbouring labels never touch
          const tight = slot < 62;
          o.label.fontSize = tight ? 10 : 11;
          o.label.formatter = (p) => {
            const v = p.value;
            if (!tight || v === null) return f({ value: [0, v] });
            if (Math.abs(v) < 10) return String(f({ value: [0, Math.round(v * 10) / 10] })).replace(/(\.\d)0(?=\D*$)/, "$1");
            return String(f({ value: [0, Math.round(v)] })).replace(/\.0+(?=\D*$)/, "");
          };
        }
      }
    }
    const bars = series.some((o) => o.type === "bar");
    const pad = bars && win.end - win.start > 3 * 864e5 ? 12 * 36e5 : 0;
    const long = win.end - win.start > 5 * 864e5;
    const xl = ((apex.xaxis || {}).labels || {}).show !== false;
    const units = new Map(drawn.map((x) => [x.s.name || x.s.entity, x.unit]));
    const hidden = new Set(drawn.filter((x) => (ncNum(x.s.stroke_width) === 0 && (x.s.type || "line") !== "area") || ncNum(x.s.opacity) === 0).map((x) => x.s.name || x.s.entity));
    const selected = {};
    for (const n of this._off || []) selected[n] = false;
    return {
      ...base,
      legend: { show: false, selected },
      grid: { left: 16 + Math.max(off.left, 54), right: 16 + Math.max(off.right, 10), top: 24, bottom: xl ? 30 : 10, containLabel: false },
      tooltip: { trigger: "axis", confine: true,
        formatter: (ps) => {
          const rows = (Array.isArray(ps) ? ps : [ps]).filter((p) => !hidden.has(p.seriesName) && p.value !== null && p.value !== undefined && (!Array.isArray(p.value) || (p.value[1] !== null && p.value[1] !== undefined)));
          if (!rows.length) return "";
          const esc = (z) => String(z).replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
          if (breakdown) return rows.map((p) => p.marker + esc(p.seriesName) + ": <b>" + esc(ncFmt(p.value, 2)) + "</b> " + esc(units.get(p.seriesName) || "")).join("<br>");
          const when = new window.NimbusHouseDate(rows[0].value[0]).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
          return esc(when) + "<br>" + rows.map((p) => p.marker + esc(p.seriesName) + ": <b>" + esc(ncFmt(p.value[1], 2)) + "</b> " + esc(units.get(p.seriesName) || "")).join("<br>");
        } },
      dataZoom: [{ type: "inside", filterMode: "none" }],
      xAxis: breakdown ? { type: "category", data: [""], axisLabel: { show: false }, axisTick: { show: false }, axisLine: { show: false } } : { type: "time", min: win.start - 2 * pad, max: win.end + pad,
        axisLabel: { show: xl, color: col.mute, hideOverlap: true, formatter: long ? "{d} {MMM}" : "{d} {MMM} {HH}:{mm}" },
        splitLine: { show: true, lineStyle: { color: col.line, type: "dashed" } }, axisLine: { lineStyle: { color: col.line } } },
      yAxis, series,
    };
  }
}

// nimbus #1601: Home Assistant swaps window.customElements for its scoped
// registry shortly after the page starts; register again once it has.
function nimbusChartRegisterCard(name, cls) {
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

nimbusChartRegisterCard("nimbus-chart-card", NimbusChartCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "nimbus-chart-card",
  name: "Nimbus Chart",
  description: "Nimbus's own chart card (ECharts, shipped with Nimbus): the Forecaster and Solver charts.",
});
