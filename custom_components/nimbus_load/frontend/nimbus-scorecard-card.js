// nimbus-scorecard-card.js
//
// Household, 27 Dec 2026: "Build it. For sure. All of it and make it great".
// Every morning, on one card: what the plan said about last night and what
// happened (sensor.nimbus_night_record), and what the prices Nimbus has learned
// to correct are worth here (sensor.nimbus_price_learning), with their settings.
//
// It works nothing out: every figure is read from the two sensors, and last
// night's curve from Home Assistant's own history of the battery's charge.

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

function nimbusScorecardMoney(hass) {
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

const SCORE_AHEAD = ["the next hour", "1 to 3 hours", "3 to 6 hours", "6 to 12 hours", "12 to 24 hours", "over a day"];

class NimbusScorecardCard extends HTMLElement {
  static getStubConfig() { return {}; }

  setConfig(config) {
    this._config = config || {};
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._drawn = null;
    this._wide = null; // the drawings' width in their own units; Lightstream's panels are wider
  }

  getCardSize() { return 12; }

  set hass(hass) {
    window.NimbusHouseDate.zone = hass && hass.config && hass.config.time_zone;
    this._hass = hass;
    const s = hass.states;
    const now = ["night", "prices", "switch", "learn", "days"].map((x) => s[this._id(x)]);
    // Only when one of them changed: Home Assistant calls this many times a minute.
    if (this._drawn && now.every((x, i) => x === this._drawn[i])) return;
    this._drawn = now;
    this._draw(...now);
  }

  _id(what) {
    return this._config[what] || {
      night: "sensor.nimbus_night_record",
      prices: "sensor.nimbus_price_learning",
      switch: "switch.nimbus_solver_price_learning_live",
      learn: "switch.nimbus_solver_price_learning_enabled",
      days: "number.nimbus_solver_price_learning_days",
    }[what];
  }

  _day(iso, long) {
    const d = new window.NimbusHouseDate(iso + "T12:00:00");
    const lang = (this._hass.locale && this._hass.locale.language) || undefined;
    return isNaN(d) ? iso : d.toLocaleDateString(lang, long ? { weekday: "long", day: "numeric", month: "long" } : { weekday: "short", day: "numeric", month: "short" });
  }

  // 0.573 -> "57c", 1.2 -> "$1.20"; the sign only where asked.
  _money(v, signed) {
    if (typeof v !== "number") return "–";
    const a = Math.abs(v), m = this._m;
    const text = a < 0.995 ? `${Math.round(a * 100)}${m.cent.length > 1 ? " " : ""}${m.cent}` : `${m.amount}${a.toFixed(2)}`;
    return (v < -0.0049 ? "−" : signed && v > 0.0049 ? "+" : "") + text;
  }

  _draw(night, prices, sw) {
    this._m = nimbusScorecardMoney(this._hass);
    const p = (prices && prices.attributes) || {};
    const a = (night && night.attributes) || {};
    this._readLevel(a, () => this._draw(night, prices, sw));
    this.shadowRoot.innerHTML = `<style>${SCORE_STYLE}</style><ha-card>
      <div class="head"><div class="title">${this._escape(this._config.title || "Scorecard")}</div>
      <div class="sub">What the plan said, what happened, and what Nimbus learned from it</div></div>
      ${this._steps(p, !!sw && sw.state === "on")}
      <div class="two">${this._night(a)}${this._why(a)}</div>
      <div class="two low">${this._worth(p, sw)}${this._settings(p)}</div>${this._days(p)}${this._lessons(p)}</ha-card>`;
    for (const b of this.shadowRoot.querySelectorAll("[data-e]")) {
      b.addEventListener("click", () => this._hass.callService("switch", "toggle", { entity_id: b.dataset.e }));
    }
    for (const b of this.shadowRoot.querySelectorAll("[data-d]")) {
      b.addEventListener("click", () => {
        const d = this._hass.states[this._id("days")], a = d.attributes || {};
        const v = Math.min(Math.max(Number(d.state) + Number(b.dataset.d), a.min || 10), a.max || 30);
        if (v !== Number(d.state)) this._hass.callService("number", "set_value", { entity_id: this._id("days"), value: v });
      });
    }
  }

  _escape(t) {
    return String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }

  _status(p, on) {
    const needed = p.days_needed || 14, left = Math.max(needed - (p.days || 0), 0);
    const days = `${left} more ${left === 1 ? "day" : "days"}`;
    switch (p.status) {
      case "off": return ["wait", "Off", "Price learning is off: nothing is learned, tested or used. What it knew is kept."];
      case "too_slow": return ["wait", "Paused", "This machine needs too long for the plan itself, so the test is left out."];
      case "learning": return ["wait", "Collecting", "Nimbus is collecting price forecasts and what the prices then were. The test starts by itself after three days."];
      case "watching": return ["wait", `Testing, day ${p.days || 0} of ${needed}`,
        `Your plan doesn't use them yet. ${days[0].toUpperCase() + days.slice(1)} of testing to go${on ? "; then they start by themselves if they are proved." : "."}`];
      case "proven": case "unproven":
        if (p.using) return ["good", "In use", "Your plan uses the learned prices. Nimbus leaves them by itself if they stop earning."];
        return p.status === "proven"
          ? ["good", "Proven here", on ? "Your plan uses them from the next solve." : "They earned money on your own days. Switch on Automatic to use them."]
          : ["wait", "Not proven yet", `They earned money, but not clearly enough: it takes twice as many good days as bad, and a gain without the two best.${on ? " They start by themselves when they get there." : ""}`];
      case "no_gain": return ["bad", "Not worth it here", `They earned nothing over the last ${needed} days, so your plan uses the forecast as it is.${on ? " The test goes on, and they start by themselves once they are proved." : ""}`];
      default: return ["wait", "Starting", "Filled in after the next plan."];
    }
  }

  // The four things that happen by themselves, and the one happening now.
  _steps(p, on) {
    const now = p.status === "off" ? -1 : p.status === "learning" || !p.status ? 0 : p.using ? 2 : 1;
    const steps = [["Collect", "3 days of prices"], ["Test", `${p.days_needed || 14} days, in money`], ["Use", on ? "starts by itself" : "when Automatic is on"], ["Keep watch", "stops by itself"]];
    return `<ol class="steps">${steps.map(([a, b], i) => `<li class="${i === now || (p.using && i === 3) ? "now" : i < now ? "done" : ""}"><b>${i < now ? "✓" : i + 1}</b><span>${a}<small>${b}</small></span></li>`).join("")}</ol>`;
  }

  _settings(p) {
    const st = this._hass.states, sw = (what, label, says) => {
      const e = st[this._id(what)];
      if (!e) return "";
      const on = e.state === "on";
      return `<div class="set"><div><b>${label}</b><p>${says}</p></div><button class="toggle ${on ? "on" : ""}" data-e="${this._id(what)}" role="switch" aria-checked="${on}" aria-label="${label}"><i></i></button></div>`;
    };
    const d = st[this._id("days")];
    const days = d ? `<div class="set"><div><b>Days of proof</b><p>How many of your own days decide. More is surer, and takes longer.</p></div>
      <div class="step"><button data-d="-1" aria-label="Fewer days">−</button><b>${Math.round(Number(d.state)) || "–"}</b><button data-d="1" aria-label="More days">+</button></div></div>` : "";
    return `<section class="panel wide"><div class="ptop"><h3>Settings</h3></div>
      ${sw("switch", "Automatic", "Your plan starts using the learned prices once they are proved, stops when they earn nothing, and starts again when they are proved again. Nimbus tells you each time.")}
      ${days}${sw("learn", "Price learning", "Collects and tests. Off: nothing is learned or used, and what it knew is kept.")}
      <p class="foot">Only prices change. Your P2P blocks, limits and other settings are never touched.</p></section>`;
  }

  _worth(p, sw) {
    const on = !!sw && sw.state === "on";
    const [tone, word, says] = p.problem ? ["bad", "Stopped", `Something went wrong: ${this._escape(p.problem)}. Your plan is not affected.`] : this._status(p, on);
    const has = typeof p.per_day === "number";
    const parts = has ? `<div class="row3">
        <div><b class="good">${p.better}</b><span>better</span></div>
        <div><b>${p.same}</b><span>same</span></div>
        <div><b class="bad">${p.worse}</b><span>worse</span></div></div>` : "";
    const lean = has && p.days >= 5 && typeof p.per_day_without_best_two === "number"
      ? `<p class="note">Without its two best days: ${this._money(p.per_day_without_best_two, true)} a day.</p>` : "";
    const off = p.stopped ? `<p class="note">Left by itself on ${this._day(p.stopped.date)}: they had stopped earning.</p>` : "";
    return `<section class="panel">
      <div class="ptop"><h3>Learned prices</h3><span class="chip ${tone}">${word}</span></div>
      <div class="big ${has ? (p.per_day >= 0.005 ? "good" : p.per_day <= -0.005 ? "bad" : "") : ""}">${has ? this._money(p.per_day, true) : "–"}<small> a day</small></div>
      <p class="under">${has ? (p.using ? "what they earn, measured beside a plan without them" : "what they would have earned, played out day by day") : "nothing measured yet"}</p>
      ${this._pegs(p)}${parts}${this._progress(p)}${lean}${off}<p class="says">${says}</p>
      <p class="foot">Automatic is ${on ? "on" : "off"}. It is under Settings.</p></section>`;
  }

  // The days of proof, one peg each: green earned, red cost, grey made no difference, empty is still to come.
  _pegs(p) {
    const needed = p.days_needed || 14, d = (p.daily || []).slice(-needed);
    const pegs = Array.from({ length: needed }, (_, i) => { const x = d[i];
      return x ? `<i class="${x.saved > 0.02 ? "g" : x.saved < -0.02 ? "b" : "z"}" title="${this._day(x.date)}: ${this._money(x.saved, true)}"></i>` : "<i></i>"; }).join("");
    return `<div class="pegs" role="img" aria-label="${d.length} of ${needed} days tested">${pegs}</div><p class="under">${d.length} of ${needed} days tested</p>`;
  }

  // How far along the collecting is, before the first day can be tested.
  _progress(p) {
    const learning = p.status === "learning";
    if (!learning) return "";
    const of = 72, got = Math.min((p.lessons || {}).hours || 0, of);
    return `<div class="prog"><div class="track"><i style="width:${(100 * got) / of}%"></i></div><span>${got} of ${of} ${learning ? "hours of forecasts" : "days"}</span></div>`;
  }

  // The battery's charge through the recorded night, asked for once a night.
  _readLevel(a, done) {
    const cfg = (this._hass.states["sensor.nimbus_solver_config"] || {}).attributes || {}, id = cfg.solver_battery_soc_sensor;
    if (!id || !a.start || !a.end || !this._hass.callWS || (this._level && this._level.night === a.night)) return;
    const level = (this._level = { night: a.night, points: [] });
    Promise.resolve(this._hass.callWS({ type: "history/history_during_period", start_time: new Date(a.start).toISOString(),
      end_time: new Date(a.end).toISOString(), entity_ids: [id], minimal_response: true, no_attributes: true })).then((r) => {
      level.points = ((r && r[id]) || []).map((x) => [1000 * (x.lu || x.lc), parseFloat(x.s)]).filter((x) => x[0] > 0 && x[1] >= 0 && x[1] <= 100);
      if (level.points.length > 1) done();
    }).catch(() => { this._level = null; });
  }

  // How the battery went down, and where the plan said it would end.
  _curve(a) {
    const pts = this._level && this._level.night === a.night ? this._level.points : [], t0 = +new Date(a.start), t1 = +new Date(a.end);
    if (pts.length < 2 || !(t1 > t0)) return "";
    const W = this._wide || 460, H = 166, L = 32, R = 78, T = 10, B = 22;
    const X = (t) => L + ((W - L - R) * (Math.min(Math.max(t, t0), t1) - t0)) / (t1 - t0), Y = (v) => T + ((H - T - B) * (100 - v)) / 100;
    const f = (v) => v.toFixed(1), last = pts[pts.length - 1];
    // each reading holds until the next one; one point per pixel is plenty
    let line = "", px = -9;
    pts.forEach(([t, v], i) => { const x = X(t); if (i && x - px < 1 && i < pts.length - 1) return; line += `${line ? "L" : "M"}${f(x)} ${f(Y(v))}`; px = x; });
    line += `L${f(X(t1))} ${f(Y(last[1]))}`;
    const grid = [0, 25, 50, 75, 100].map((v) => `<line class="gl" x1="${L}" x2="${W - R}" y1="${f(Y(v))}" y2="${f(Y(v))}"/><text x="${L - 6}" y="${f(Y(v) + 3.5)}" text-anchor="end">${v}</text>`).join("");
    const first = new window.NimbusHouseDate(t0); first.setMinutes(0, 0, 0);
    let hours = "";
    for (let t = +first; t <= t1; t += 36e5) { const h = new window.NimbusHouseDate(t).getHours(); if (t >= t0 && t <= t1 && h % (t1 - t0 > 12 * 36e5 && W < 600 ? 6 : 3) === 0) hours += `<text x="${f(X(t))}" y="${H - 6}" text-anchor="middle">${String(h).padStart(2, "0")}:00</text>`; }
    const e = a.plan.level_end, r = typeof a.real.level_end === "number" ? a.real.level_end : last[1], has = typeof e === "number";
    // the two labels at the end never sit on each other
    let ye = has ? Y(e) : 0, yr = Y(r);
    if (has && Math.abs(ye - yr) < 14) { const up = yr <= ye, mid = Math.min((ye + yr) / 2, H - B - 7); yr = mid + (up ? -7 : 7); ye = mid + (up ? 7 : -7); }
    const say = `Battery through the night, from ${Math.round(pts[0][1])} % to ${Math.round(r)} %${has ? `; the plan said ${Math.round(e)} %` : ""}`;
    return `<svg class="draw" viewBox="0 0 ${W} ${H}" role="img" aria-label="${say}">${grid}${hours}
      <path class="area" d="${line}L${f(X(t1))} ${f(Y(0))}L${f(X(pts[0][0]))} ${f(Y(0))}Z"/><path class="line" d="${line}"/>
      ${has ? `<circle class="ring" cx="${f(X(t1))}" cy="${f(Y(e))}" r="5"/><text x="${W - R + 10}" y="${f(ye + 4)}">plan ${Math.round(e)} %</text>` : ""}
      <circle class="dot" cx="${f(X(t1))}" cy="${f(Y(r))}" r="4.5"/><text class="strong" x="${W - R + 10}" y="${f(yr + 4)}">real ${Math.round(r)} %</text></svg>`;
  }

  // Why it ended there: each cause's kWh, one after the other, from the plan to what happened.
  _bridge(a) {
    const c = a.causes_kwh, total = a.miss_kwh;
    if (!c || typeof total !== "number") return "";
    const words = { starting_level: ["Started fuller", "Started emptier"], house: ["House used less", "House used more"], export: ["Less was sold", "More was sold"],
      solar: ["More sun", "Less sun"], cars: ["Cars took less", "Cars took more"], battery_and_losses: ["Battery and losses", "Battery and losses"] };
    const rows = Object.keys(c).filter((k) => typeof c[k] === "number" && Math.abs(c[k]) >= 0.05)
      .map((k) => [(words[k] || [k.replace(/_/g, " "), k.replace(/_/g, " ")])[c[k] < 0 ? 1 : 0], c[k]]).sort((x, y) => Math.abs(y[1]) - Math.abs(x[1]));
    if (!rows.length) return "";
    let at = 0;
    const bars = rows.map(([name, v]) => { const from = at; at += v; return [name, v, from, at]; });
    bars.push([total < 0 ? "Worse than planned" : "Better than planned", total, 0, total]);
    const lo = Math.min(0, ...bars.map((b) => Math.min(b[2], b[3]))), hi = Math.max(0, ...bars.map((b) => Math.max(b[2], b[3]))), span = hi - lo || 1;
    const W = this._wide || 460, L = 146, R = 52, row = 25, H = bars.length * row + 4, X = (v) => L + ((W - L - R) * (v - lo)) / span, f = (v) => v.toFixed(1);
    const num = (v) => (v < 0 ? "−" : "+") + Math.abs(v).toFixed(1);
    return `<svg class="draw" viewBox="0 0 ${W} ${H}" role="img" aria-label="Why the night differed from the plan, in kWh"><line class="zero" x1="${f(X(0))}" x2="${f(X(0))}" y1="0" y2="${H}"/>
      ${bars.map(([name, v, from, to], i) => { const y = 3 + i * row, sum = i === bars.length - 1, x = Math.min(X(from), X(to)), w = Math.max(Math.abs(X(to) - X(from)), 2);
        return `<text class="${sum ? "strong" : ""}" x="0" y="${y + 13}">${name}</text><rect class="${v < 0 ? "wb" : "wg"}${sum ? " sum" : ""}" x="${f(x)}" y="${y}" width="${f(w)}" height="18"/>
          ${!sum ? `<line class="link" x1="${f(X(to))}" x2="${f(X(to))}" y1="${y + 18}" y2="${y + row}"/>` : ""}<text class="strong" x="${f(x + w + 7)}" y="${y + 13}">${num(v)}</text>`; }).join("")}</svg>`;
  }

  _why(a) {
    if (!a.plan || !a.real) return "";
    const n = (v, d = 1) => (typeof v === "number" ? v.toFixed(d) : "–");
    const rows = [["House used", "house"], ["Sun gave", "solar"], ["Sold", "grid_out"], ["Bought", "grid_in"]]
      .map(([label, k]) => {
        const x = a.plan[k], y = a.real[k], d = typeof x === "number" && typeof y === "number" ? y - x : null;
        return `<tr><td>${label}</td><td>${n(x)}</td><td><b>${n(y)}</b></td><td>${d === null ? "–" : (Math.abs(d) < 0.05 ? "0.0" : (d > 0 ? "+" : "−") + Math.abs(d).toFixed(1))}</td></tr>`;
      }).join("");
    const bridge = this._bridge(a);
    return `<section class="panel"><div class="ptop"><h3>Why it ended there</h3><span class="when">kWh</span></div>${bridge}
      <table><tr><th>kWh</th><th>Planned</th><th>Real</th><th>Off by</th></tr>${rows}</table>
      <p class="foot">${bridge ? "Green left more energy than planned, red left less. " : ""}Sold includes your P2P blocks.</p></section>`;
  }

  _night(a) {
    const n = (v, d = 1) => (typeof v === "number" ? v.toFixed(d) : "–");
    if (!a.plan || !a.real) {
      return `<section class="panel"><div class="ptop"><h3>Last night</h3></div><p class="says">The first night is recorded the morning after updating.</p></section>`;
    }
    const e = a.plan.level_end, f = a.real.level_end, gap = typeof e === "number" && typeof f === "number" ? f - e : null;
    const tone = gap === null ? "" : Math.abs(gap) <= 3 ? "good" : gap < 0 ? "bad" : "";
    return `<section class="panel"><div class="ptop"><h3>Last night</h3><span class="when">${a.night ? this._day(a.night) : ""}</span></div>
      <div class="big ${tone}">${n(f)}<small> % left in the battery</small></div>
      <p class="under">planned ${n(e)} %${gap === null ? "" : `, so ${Math.abs(gap) < 0.5 ? "right on plan" : `${Math.abs(gap).toFixed(1)} points ${gap > 0 ? "more" : "less"}`}`}</p>
      ${this._curve(a)}
      <p class="says">${this._escape(a.summary || "")}</p></section>`;
  }

  _days(p) {
    const d = (p.daily || []).slice(-30);
    if (!d.length) return "";
    const top = Math.max(0.5, ...d.map((x) => Math.abs(x.saved)));
    const crowded = d.length > 16;
    const cols = d.map((x, i) => {
      const h = Math.max((Math.abs(x.saved) / top) * 56, 2).toFixed(1);
      const cls = x.saved > 0.02 ? "g" : x.saved < -0.02 ? "b" : "z";
      const bar = `<i class="${cls}" style="height:${h}px"></i>`, text = crowded ? "" : `<b>${this._money(x.saved)}</b>`;
      const up = x.saved >= 0;
      return `<div class="col${i < d.length - 8 ? " old" : ""}" title="${this._day(x.date)}: ${this._money(x.saved, true)}">
        <div class="up">${up ? text + bar : ""}</div><div class="down">${up ? "" : bar + text}</div>
        <span>${crowded && (d.length - 1 - i) % 3 ? "&nbsp;" : x.date.slice(8)}</span></div>`;
    }).join("");
    return `<section class="panel wide"><div class="ptop"><h3>Day by day</h3><span class="when">what the learned prices were worth</span></div>
      <div class="bars" role="img" aria-label="Saved per day">${cols}</div>
      <p class="foot">Two batteries that don't exist are planned side by side each hour, one on the price forecast as it is and one on the corrected one, and played against your real house, sun and prices. Above the line: the corrected one came out cheaper.</p></section>`;
  }

  _lessons(p) {
    const l = (p.lessons || {}).buy;
    if (!l) return "";
    const bars = SCORE_AHEAD.map((name, i) => {
      const v = Math.max(0, Math.min(l.believe_percent[i], 120));
      return i === 0 ? "" : `<div class="bl"><span>${name}</span><div class="track"><i style="width:${Math.min(v, 100)}%"></i></div><b>${v} %</b></div>`;
    }).join("");
    const lean = l.lean_cents.map((c, i) => [c, i]).sort((a, b) => Math.abs(b[0]) - Math.abs(a[0]))[0];
    const hour = (h) => `${String(h % 24).padStart(2, "0")}:00`;
    const leans = lean && Math.abs(lean[0]) >= 0.3
      ? `Between ${hour(lean[1] * 3)} and ${hour(lean[1] * 3 + 3)} the forecast usually says ${Math.abs(lean[0]).toFixed(1)}${this._m.cent.length > 1 ? " " : ""}${this._m.cent} too ${lean[0] > 0 ? "little" : "much"}.` : "The forecast doesn't lean either way.";
    const miss = l.miss_cents ? `<div class="miss"><div><b>${l.miss_cents[0].toFixed(1)}</b><span>${this._m.cent} off, as forecast</span></div><div class="arrow">→</div><div><b class="${l.miss_cents[1] < l.miss_cents[0] ? "good" : ""}">${l.miss_cents[1].toFixed(1)}</b><span>${this._m.cent} off, corrected</span></div></div><p class="under">12 to 24 hours ahead, last two weeks</p>` : "";
    return `<section class="panel wide"><div class="ptop"><h3>What it learned about buying prices</h3></div><div class="learn">
      <div><p class="says">How much of a surprising price came true, by how far ahead it was said:</p>${bars}</div>
      <div>${miss}<p class="says">${leans}</p></div></div>
      <p class="foot">A surprising price is one far from what that time of day usually costs. A low share means: wait and see before planning on it.</p></section>`;
  }
}

const SCORE_STYLE = `
  :host { display: block; }
  ha-card { display: block; padding: 18px; color: var(--primary-text-color, #E7EBEF); container-type: inline-size; }
  .title { font-size: 1.35rem; font-weight: 600; }
  .sub, .when, .foot, .under { color: var(--secondary-text-color, #9AA5B1); }
  .sub { font-size: .85rem; margin: 2px 0 14px; }
  .two { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .panel { border: 1px solid var(--divider-color, #2A323D); border-radius: 12px; padding: 14px 16px; display: flex; flex-direction: column; min-width: 0; }
  .wide { margin-top: 12px; } .low { margin-top: 12px; } .low .wide { margin-top: 0; }
  .draw { display: block; width: 100%; height: auto; margin-top: 12px; overflow: visible; }
  .draw text { font-size: 12.5px; fill: var(--secondary-text-color, #9AA5B1); font-variant-numeric: tabular-nums; } .draw .strong { fill: var(--primary-text-color, #E7EBEF); font-weight: 600; }
  .draw .gl { stroke: var(--divider-color, #2A323D); stroke-width: 1; } .draw .zero, .draw .link { stroke: var(--secondary-text-color, #9AA5B1); stroke-width: 1; opacity: .6; } .draw .link { stroke-dasharray: 2 3; }
  .draw .line { fill: none; stroke: var(--primary-color, #03a9f4); stroke-width: 2.4; stroke-linejoin: round; } .draw .area { fill: var(--primary-color, #03a9f4); opacity: .16; }
  .draw .dot { fill: var(--primary-color, #03a9f4); } .draw .ring { fill: none; stroke: var(--secondary-text-color, #9AA5B1); stroke-width: 2; }
  .draw .wg { fill: var(--score-good); } .draw .wb { fill: var(--score-bad); } .draw rect { opacity: .72; } .draw .sum { opacity: 1; }
  .pegs { display: flex; gap: 5px; margin-top: 12px; } .pegs i { flex: 1 1 0; height: 26px; border-radius: 4px; border: 1px solid var(--divider-color, #2A323D); box-sizing: border-box; }
  .pegs .g, .pegs .b, .pegs .z { border-color: transparent; }
  .ptop { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  h3 { margin: 0; font-size: 1rem; font-weight: 600; }
  .when { font-size: .85rem; }
  .chip { font-size: .78rem; font-weight: 600; padding: 3px 10px; border-radius: 999px; white-space: nowrap; background: var(--divider-color, #2A323D); }
  .chip.good { background: rgba(46, 160, 110, .18); color: var(--score-good); }
  .chip.bad { background: rgba(214, 96, 77, .18); color: var(--score-bad); }
  :host { --score-good: #2f9e6e; --score-bad: #d4604d; }
  .good { color: var(--score-good); } .bad { color: var(--score-bad); }
  .big { font-size: 2.3rem; font-weight: 600; line-height: 1.15; margin-top: 10px; font-variant-numeric: tabular-nums; }
  .big small { font-size: 1rem; font-weight: 400; color: var(--secondary-text-color, #9AA5B1); }
  p { margin: 6px 0 0; line-height: 1.4; font-size: .9rem; }
  .under { font-size: .85rem; margin-top: 2px; }
  .foot { font-size: .8rem; margin-top: auto; padding-top: 12px; }
  .note { font-size: .85rem; }
  .row3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 12px; text-align: center; }
  .row3 div { background: var(--secondary-background-color, rgba(127,127,127,.1)); border-radius: 8px; padding: 6px 4px; }
  .row3 b { display: block; font-size: 1.25rem; font-variant-numeric: tabular-nums; } .row3 span { font-size: .78rem; opacity: .75; }
  .prog { display: grid; grid-template-columns: 1fr auto; gap: 10px; align-items: center; margin-top: 12px; font-size: .82rem; color: var(--secondary-text-color, #9AA5B1); }
  .steps { list-style: none; display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 0 0 12px; padding: 0; }
  .steps li { display: flex; align-items: center; gap: 10px; padding: 9px 12px; border-radius: 10px; border: 1px solid var(--divider-color, #2A323D); font-size: .92rem; opacity: .6; }
  .steps li b { flex: none; width: 22px; height: 22px; border-radius: 50%; display: grid; place-items: center; font-size: .78rem; background: rgba(127,127,127,.3); }
  .steps small { display: block; font-size: .78rem; color: var(--secondary-text-color, #9AA5B1); }
  .steps .now { opacity: 1; border-color: var(--primary-color, #03a9f4); } .steps .now b { background: var(--primary-color, #03a9f4); color: #fff; }
  .steps .done { opacity: .9; } .steps .done b { background: var(--score-good); color: #fff; }
  .set { display: flex; justify-content: space-between; align-items: center; gap: 18px; padding: 10px 0; border-bottom: 1px solid var(--divider-color, #2A323D); }
  .set b { font-weight: 600; font-size: .95rem; } .set p { margin: 2px 0 0; font-size: .85rem; color: var(--secondary-text-color, #9AA5B1); }
  .step { display: flex; align-items: center; gap: 10px; } .step b { min-width: 1.6em; text-align: center; font-variant-numeric: tabular-nums; }
  .step button { width: 32px; height: 32px; border-radius: 8px; border: 1px solid var(--divider-color, #2A323D); background: none; color: inherit; font-size: 1.1rem; cursor: pointer; }
  .toggle { flex: none; padding: 6px; border: 0; background: none; color: inherit; cursor: pointer; border-radius: 12px; }
  .toggle i { display: block; width: 36px; height: 20px; border-radius: 10px; background: rgba(127,127,127,.45); position: relative; transition: background .15s; }
  .toggle i::after { content: ""; position: absolute; top: 2px; left: 2px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: left .15s; }
  .toggle.on i { background: var(--score-good); } .toggle.on i::after { left: 18px; }
  .toggle:focus-visible, .step button:focus-visible { outline: 2px solid var(--primary-color, #03a9f4); }
  table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: .92rem; font-variant-numeric: tabular-nums; }
  th { font-weight: 500; font-size: .8rem; color: var(--secondary-text-color, #9AA5B1); }
  td { color: var(--primary-text-color, #E7EBEF); }
  th, td { text-align: right; padding: 6px 4px; border-bottom: 1px solid var(--divider-color, #2A323D); }
  th:first-child, td:first-child { text-align: left; }
  .bars { display: flex; gap: 6px; margin-top: 10px; }
  .col { flex: 1 1 0; min-width: 0; max-width: 72px; text-align: center; font-size: .78rem; font-variant-numeric: tabular-nums; }
  .col b { font-weight: 500; white-space: nowrap; } .col span { color: var(--secondary-text-color, #9AA5B1); }
  .up, .down { display: flex; flex-direction: column; align-items: center; gap: 3px; }
  .up { height: 80px; justify-content: flex-end; border-bottom: 1px solid var(--divider-color, #2A323D); } .down { min-height: 40px; }
  .col i { width: 62%; max-width: 28px; border-radius: 3px; }
  .g { background: var(--score-good); } .b { background: var(--score-bad); } .z { background: rgba(127,127,127,.5); }
  .learn { display: grid; grid-template-columns: 3fr 2fr; gap: 20px; margin-top: 4px; }
  .bl { display: grid; grid-template-columns: 7.5em 1fr 3.2em; gap: 10px; align-items: center; font-size: .88rem; margin-top: 8px; }
  .bl b { text-align: right; font-variant-numeric: tabular-nums; }
  .track { height: 8px; border-radius: 4px; background: rgba(127,127,127,.22); overflow: hidden; } .track i { display: block; height: 100%; background: var(--primary-color, #03a9f4); border-radius: 4px; }
  .miss { display: flex; align-items: center; gap: 14px; margin-top: 8px; } .miss b { font-size: 1.6rem; display: block; line-height: 1.1; font-variant-numeric: tabular-nums; } .miss span { font-size: .8rem; opacity: .75; } .arrow { font-size: 1.3rem; opacity: .5; }
  @container (max-width: 620px) { .two, .learn { grid-template-columns: 1fr; } .big { font-size: 2rem; } .old { display: none; } .steps { grid-template-columns: 1fr 1fr; } }
`;

// nimbus #1601: Home Assistant swaps the element registry just after the page
// starts, so register now and check again.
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

nimbusRegisterCard("nimbus-scorecard-card", NimbusScorecardCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "nimbus-scorecard-card",
  name: "Nimbus Scorecard",
  description: "Last night's plan against what happened, and what the learned prices are worth.",
});
