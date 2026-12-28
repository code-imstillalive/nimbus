// nimbus-regret-card.js
//
// 2026-09-01: reconstructs Mark Purcell's own regret-attribution analysis
// (nimbus issue #273, the row-major hourly reconstruction from #297/#310)
// as a live dashboard card, matching the shape of the standalone report
// built the same night -- three trajectories (Reference/idle, Achieved/
// real, Star/oracle) over one real calendar day, plus an hourly regret
// bar chart highlighting exactly where the day's dollar gap came from.
//
// Still calls nimbus_load.compute_quality_report (issue #316/#317) for the
// hourly trajectory arrays (j_ref_hourly/j_ach_hourly/j_star_hourly,
// hourly_regret) -- sensor.nimbus_solver_quality_report (the standalone
// retrospective writer's own table, "the bible" per direct household
// instruction 2026-09-05) only ever stores DAILY totals per date in its
// own `history` attribute, never an hourly breakdown, so the live service
// call is still the only source for the two charts' own line/bar shapes.
//
// Real bug, 2026-09-05: the live service's own _compute_report_for_window()
// genuinely diverges from the table's own numbers for the same real day
// (EPR 71.5% vs the table's 89.9% on 2026-09-04, real root cause not yet
// found; tracked in the reference household's own notes). Household's own
// directive: "the table for EPR and trend is the bible... charts should
// just display it." Fixed by pulling the 5 headline stat numbers (EPR,
// J_ref, J_ach, J_star, Regret) from sensor.nimbus_solver_quality_report's
// own `history[dateKey]` entry instead of the service response's matching
// top-level fields -- the hourly charts below them still come from the
// live service call and are a genuine, disclosed approximation of shape
// only; only a date not yet present in the table's own history (today, or
// a real gap) falls back to the live service's own totals, flagged as
// such in the sub-header.
//
// Follows the same plain-HTMLElement/shadow-DOM pattern as this
// project's own nimbus-topology-card (nimbus-topology-card.js) rather
// than a framework, for consistency with the household's established
// custom-card style.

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
function nimbusRegretMoney(hass) {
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

class NimbusRegretCard extends HTMLElement {
  // nimbus issue #551 (Mark Purcell): this card's own setConfig() below
  // already tolerates a missing config (`config || {}`) -- no config
  // key is actually required -- but HA's card picker still checks for
  // a getStubConfig() before inserting a bare `{ type: ... }`, so this
  // is here for parity with the other two shipped cards and to make
  // that "nothing required" contract explicit.
  static getStubConfig() {
    return {};
  }

  setConfig(config) {
    this._config = config || {};
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._cache = null; // { dateKey, data }
    this._loading = false;
    this._error = null;
    this._buildStaticShell();
    // Redraws at the container's own current width on resize -- without
    // this, resizing the browser after the initial render (e.g. sidebar
    // toggle, window resize) leaves the canvas's fixed internal
    // resolution mismatched against its new CSS width, reintroducing
    // the exact blur _setupCanvas()'s own fix addresses at draw time.
    if (!this._resizeObserver) {
      this._resizeObserver = new ResizeObserver(() => {
        if (this._cache) this._drawCharts(this._cache.data);
      });
      this._resizeObserver.observe(this);
    }
  }

  disconnectedCallback() {
    if (this._resizeObserver) this._resizeObserver.disconnect();
  }

  set hass(hass) {
    window.NimbusHouseDate.zone = hass && hass.config && hass.config.time_zone;
    this._hass = hass;
    const dateKey = this._targetDateKey();
    // Real incident, 2026-09-01: fetching on every hass tick whenever
    // there's no successful cache for dateKey turned one bad request
    // (a timezone bug, since fixed) into an unbounded retry storm --
    // hass updates many times a minute, and a permanently-failing
    // fetch never populated _cache, so this fired again and again,
    // each one surfacing its own error toast. _attemptedDateKey tracks
    // "have I already tried this date, success or failure" separately
    // from _cache ("did it succeed") -- only a genuine day rollover or
    // the manual refresh button clears it and allows a new attempt.
    if (this._attemptedDateKey !== dateKey) {
      this._attemptedDateKey = dateKey;
      this._fetch(dateKey);
    }
  }

  getCardSize() {
    return 14;
  }

  _defaultTitle() {
    const daysAgo = Number.isFinite(this._config.days_ago) ? this._config.days_ago : 1;
    if (daysAgo === 1) return "Dispatch Regret — Yesterday";
    return `Dispatch Regret — ${daysAgo} days ago`;
  }

  // config.days_ago (default 1 = "yesterday") lets several instances of
  // this same card, each configured with a different offset, tile a
  // multi-day trend dashboard (2026-09-01 direct ask: "a set of 3 day
  // cards going back 3 days"). Computed in the browser viewer's own
  // local time -- matches the scoring engine's own "most recently
  // fully-elapsed calendar day" semantics closely enough for a display
  // card (the real scorer uses Brisbane time server-side; a viewer in a
  // different timezone would occasionally be off by the tail end of one
  // day right around local midnight -- an acceptable, disclosed
  // tradeoff for a display card, not a metric this project reports
  // numbers from).
  // Real bug, 2026-09-01: toISOString() always converts to UTC before
  // formatting. For a positive UTC offset (Brisbane is +10), "local
  // midnight of the next day" still falls on the PREVIOUS UTC calendar
  // date -- slicing that string silently produced the same date as
  // `start`, tripping the service's own "end must be after start"
  // validation on every card, every time. getFullYear/getMonth/getDate
  // read the LOCAL calendar date directly, with no UTC conversion at
  // all -- the only correct way to do date-only arithmetic here.
  _formatLocalDate(d) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  _targetDateKey() {
    const daysAgo = Number.isFinite(this._config.days_ago) ? this._config.days_ago : 1;
    const y = new window.NimbusHouseDate();
    y.setDate(y.getDate() - daysAgo);
    return this._formatLocalDate(y);
  }

  async _fetch(dateKey) {
    if (this._loading) return;
    this._loading = true;
    this._error = null;
    this._render();
    try {
      // Local midnight to local midnight, with NO offset: compute_quality_report
      // anchors an offset-less time to Home Assistant's own time zone
      // (services._coerce_datetime). The card once sent "+10:00" here
      // (2026-09-01, before that anchoring existed), which scored every
      // install outside Brisbane, or on daylight saving, on Brisbane's
      // midnight.
      const start = `${dateKey}T00:00:00`;
      const endDateObj = new window.NimbusHouseDate(`${dateKey}T00:00:00`);
      endDateObj.setDate(endDateObj.getDate() + 1);
      const end = `${this._formatLocalDate(endDateObj)}T00:00:00`;
      const result = await this._hass.callService(
        "nimbus_load",
        "compute_quality_report",
        { start, end, allow_partial: false },
        undefined,
        false,
        true
      );
      const payload = result && result.response ? result.response : null;
      if (!payload) throw new Error("no response payload");
      this._cache = { dateKey, data: payload };
    } catch (e) {
      this._error = (e && e.message) || String(e);
      this._retryLater(dateKey, this._error);
    } finally {
      this._loading = false;
      this._render();
    }
  }

  // nimbus #2289 item 3: a restart while the cards waited left them on
  // "Service nimbus_load.compute_quality_report not found" for good, since
  // a day gets one attempt (the 2026-09-01 retry-storm rule). An error that
  // passes once Nimbus is back (not found, a lost connection, a timeout)
  // is tried again after 15 s, 30 s, then 60 s, and then left; any other
  // error is left at once. A new day starts the count again.
  _retryLater(dateKey, message) {
    const MAX_RETRIES = 3;
    // "not configured yet" too: in the first minute after a restart the
    // Solver's config is not yet published (seen live on the test box,
    // 7 Nov 2026, as the first retry's answer). A truly unconfigured
    // install still stops after MAX_RETRIES.
    const _TRANSIENT = /not found|not_found|connection|disconnected|timeout|timed out|unavailable|not configured yet/i;
    if (this._retriesFor !== dateKey) {
      this._retriesFor = dateKey;
      this._retries = 0;
    }
    if (!_TRANSIENT.test(message) || this._retries >= MAX_RETRIES) return;
    const wait = 15000 * 2 ** this._retries;
    this._retries += 1;
    setTimeout(() => {
      if (this._attemptedDateKey === dateKey && !this._cache) this._fetch(dateKey);
    }, wait);
  }

  // "yesterday" for the default card, the date itself for the others.
  _dayLabel() {
    const daysAgo = Number.isFinite(this._config.days_ago) ? this._config.days_ago : 1;
    return daysAgo === 1 ? "yesterday" : this._targetDateKey();
  }

  _buildStaticShell() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card {
          padding: 16px 16px 12px;
          background: var(--card-background-color, #181D25);
          color: var(--primary-text-color, #E7EBEF);
          font-family: var(--paper-font-body1_-_font-family, sans-serif);
        }
        .head {
          display: flex;
          justify-content: space-between;
          align-items: baseline;
          gap: 12px;
          margin-bottom: 10px;
          flex-wrap: wrap;
        }
        .title { font-size: 1.3rem; font-weight: 600; }
        .sub { font-size: 0.8rem; opacity: 0.65; }
        .stats {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(90px, 1fr));
          gap: 1px;
          background: var(--divider-color, #2A323D);
          border: 1px solid var(--divider-color, #2A323D);
          border-radius: 6px;
          overflow: hidden;
          margin-bottom: 12px;
        }
        .stat {
          background: var(--card-background-color, #181D25);
          padding: 8px 10px;
        }
        .stat .l { font-size: 0.8rem; text-transform: uppercase; opacity: 0.6; letter-spacing: 0.04em; }
        .stat .v { font-size: 1.6rem; font-variant-numeric: tabular-nums; }
        .legend { display: flex; gap: 12px; flex-wrap: wrap; font-size: 0.72rem; opacity: 0.75; margin-bottom: 4px; }
        .legend span { display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; }
        .sw { width: 12px; height: 3px; border-radius: 2px; display: inline-block; }
        .sw.dashed { background: repeating-linear-gradient(90deg, #6B7482 0 4px, transparent 4px 7px); }
        .chart-wrap { overflow-x: auto; margin-bottom: 6px; }
        canvas { display: block; width: 100%; }
        .msg { padding: 20px 4px; opacity: 0.7; font-size: 0.9rem; }
        /* nimbus issue #1162: the report can declare its own EPR
           untrustworthy, and this card used to render it anyway. Amber
           rather than red -- the figure is caveated, not an error, and
           the numbers still bound the answer. */
        .caveat {
          margin: 0 0 10px; padding: 8px 10px; border-radius: 6px;
          border-left: 3px solid #E8A33D;
          background: rgba(232, 163, 61, 0.12);
          font-size: 0.78rem; line-height: 1.35;
        }
        .caveat b { font-weight: 600; }
        .refresh {
          background: none; border: 1px solid var(--divider-color, #2A323D);
          color: inherit; border-radius: 5px; padding: 4px 10px; font-size: 0.75rem;
          cursor: pointer; opacity: 0.8;
        }
        .refresh:hover { opacity: 1; }
        .repair { margin-top: 6px; }
        /* The on-demand control is deliberately QUIETER than the amber
           caveat's own button: it is available, not recommended. #1200's
           reasoning -- "a button that is always there invites a household to
           buy oracle solves on a day that is already correct" -- is honoured
           by weight rather than by hiding it. */
        .ondemand {
          display: flex; align-items: center; gap: 8px;
          margin-top: 10px; padding-top: 8px;
          border-top: 1px solid var(--divider-color, #2A323D);
        }
        .ondemand .cost { font-size: 0.72rem; opacity: 0.55; }
      </style>
      <ha-card>
        <div class="head">
          <div>
            <div class="title">${this._escape(this._config.title || this._defaultTitle())}</div>
            <div class="sub" id="sub"></div>
          </div>
          <button class="refresh" id="refreshBtn">Refresh</button>
        </div>
        <div id="body"></div>
      </ha-card>
    `;
    this.shadowRoot.getElementById("refreshBtn").addEventListener("click", () => {
      this._cache = null;
      const dateKey = this._targetDateKey();
      this._attemptedDateKey = dateKey;
      this._fetch(dateKey);
    });
  }

  // nimbus issue #1200: whether the day on screen was scored before its
  // own P2P settlement existed, and is therefore under-reporting itself.
  //
  // Reads the ROW's own flag first, for the same reason #1162 ask 2 moved
  // the reliability verdict into the row: the headline
  // `real_p2p_settlement_status` describes `latest_date` alone, and this
  // card can be pointed at any scored day. The headline is consulted only
  // when the displayed day IS the published one -- which also keeps this
  // working on an install whose rows predate the flag.
  _provisionalFor(dateKey, attrs) {
    if (!attrs) return false;
    const row = (attrs.history || {})[dateKey];
    if (row && row.p) return true;
    if (attrs.latest_date === dateKey) {
      return (
        attrs.real_p2p_settlement_status === "no_settlement_entry_for_this_date" ||
        attrs.real_p2p_settlement_status === "settlement_sensor_unreadable"
      );
    }
    return false;
  }

  // Whether the published table has no row for the day on screen.
  //
  // Distinct from `_provisionalFor()` and a strictly worse state: a
  // provisional row is present but priced P2P-blind, whereas a missing row
  // means the card is showing a LIVE estimate that can disagree with the table
  // outright -- measured at EPR 117.8% live against 103.66% in the table on the
  // same day, which is the disagreement this card was built to expose.
  //
  // Returns false when the entity or its history is unreadable rather than
  // guessing: "I cannot see the table" is not "the row is missing", and
  // offering a repair on the strength of a failed read would spend an oracle
  // solve to fix nothing.
  _missingFromTable(dateKey, attrs) {
    if (!attrs || !attrs.history) return false;
    return !attrs.history[dateKey];
  }

  // Whether this date is one the service will actually accept.
  //
  // `_async_handle_rescore_history()` raises ServiceValidationError unless the
  // date is 1..30 days back -- a day still in progress has no full-day score,
  // and 30 is the service's own MILP ceiling. Offering a button that can only
  // fail is worse than offering none, so every re-score affordance below is
  // gated on this.
  _isRescorable(dateKey) {
    const target = new window.NimbusHouseDate(`${dateKey}T00:00:00`);
    if (Number.isNaN(target.getTime())) return false;
    const today = new window.NimbusHouseDate();
    today.setHours(0, 0, 0, 0);
    const back = Math.round((today - target) / 86400000);
    return back >= 1 && back <= 30;
  }

  // One place binds the re-score click, for both the caveat's button and the
  // footer's. The body is rebuilt via innerHTML on every render, which
  // discards listeners, so this is called per render rather than once.
  _bindRescore(buttonId, msgId) {
    const btn = this.shadowRoot.getElementById(buttonId);
    if (!btn) return;
    btn.addEventListener("click", async () => {
      const msgEl = this.shadowRoot.getElementById(msgId);
      const dateKey = this._cache ? this._cache.dateKey : null;
      if (!dateKey || !this._hass) return;
      btn.disabled = true;
      if (msgEl) msgEl.textContent = " re-scoring…";
      try {
        // nimbus issue #1208 (Mark Purcell): ask for the DAY, not a
        // look-back. `days: N` re-scores every day from today back to N, so
        // repairing a row ten days old cost ten oracle MILPs in one
        // synchronous call -- the executor-starvation shape the automatic
        // sweep is gated against, re-entering through this button. One date
        // is one solve, however old the row is.
        await this._hass.callService("nimbus_load", "rescore_history", {
          date: dateKey,
        });
        if (msgEl) msgEl.textContent = " done — reloading";
        // Drop the cache so the next render reads the REWRITTEN row rather
        // than the figures the click was complaining about.
        this._cache = null;
        const target = this._targetDateKey();
        this._attemptedDateKey = target;
        this._fetch(target);
      } catch (e) {
        btn.disabled = false;
        if (msgEl) {
          msgEl.textContent = " failed: " + (e && e.message ? e.message : String(e));
        }
      }
    });
  }

  _render() {
    if (!this.shadowRoot) return;
    const subEl = this.shadowRoot.getElementById("sub");
    const bodyEl = this.shadowRoot.getElementById("body");
    if (!subEl || !bodyEl) return;

    if (this._loading && !this._cache) {
      subEl.textContent = "";
      bodyEl.innerHTML = `<div class="msg">Scoring the day…</div>`;
      return;
    }
    if (this._error && !this._cache) {
      subEl.textContent = "";
      bodyEl.innerHTML = `<div class="msg">Couldn't score ${this._dayLabel()}: ${this._escape(this._error)}</div>`;
      return;
    }
    if (!this._cache) {
      bodyEl.innerHTML = `<div class="msg">No data yet.</div>`;
      return;
    }

    const d = this._cache.data;
    // Table-first stats (2026-09-05): sensor.nimbus_solver_quality_report's
    // own `history[dateKey]` is the authoritative source -- see this file's
    // own top-of-file comment for why the live service's matching fields
    // can genuinely disagree with it. Falls back to the service response's
    // own totals (flagged in the sub-header) only when this date hasn't
    // been scored into the table yet.
    const tableEntity = this._hass && this._hass.states
      ? this._hass.states["sensor.nimbus_solver_quality_report"]
      : null;
    const tableDay = tableEntity && tableEntity.attributes && tableEntity.attributes.history
      ? tableEntity.attributes.history[this._cache.dateKey]
      : null;
    const stats = tableDay
      ? {
          epr_pct: tableDay.epr * 100,
          j_ref: tableDay.j_ref,
          j_ach: tableDay.j_ach,
          j_star: tableDay.j_star,
          regret_dollars: tableDay.regret_dollars,
        }
      : {
          epr_pct: d.epr_pct,
          j_ref: d.j_ref,
          j_ach: d.j_ach,
          j_star: d.j_star,
          regret_dollars: d.regret_dollars,
        };
    subEl.textContent = this._cache.dateKey
      + (tableDay ? "" : " — not yet in table, showing live estimate");

    const caveat = this._caveatFor(
      this._cache.dateKey,
      tableEntity ? tableEntity.attributes : null
    );
    // nimbus issue #1200: offer the repair right where the figures are,
    // and ONLY when there is something to repair -- a button that is
    // always there invites a household to buy oracle solves on a day
    // that is already correct.
    const provisional = this._provisionalFor(
      this._cache.dateKey,
      tableEntity ? tableEntity.attributes : null
    );
    // nimbus issue #1248: a row missing from the table is a strictly worse
    // state than a provisional one, and #1200's gate did not cover it because
    // the case did not exist yet. Measured on the reference household
    // 2026-09-26: a degraded recorder window truncated the table from 10 rows
    // to 1, and the card showed a live estimate for all nine lost days with no
    // way to rebuild any of them.
    const missing = this._missingFromTable(
      this._cache.dateKey,
      tableEntity ? tableEntity.attributes : null
    );
    // Both affordances below are gated on the service actually accepting this
    // date -- see _isRescorable().
    const rescorable = this._isRescorable(this._cache.dateKey);

    const money = nimbusRegretMoney(this._hass);
    bodyEl.innerHTML = `
      ${caveat ? `<div class="caveat">${caveat}</div>` : ""}
      ${provisional && rescorable ? `<div class="caveat">
        <b>Waiting on settlement.</b> This day was scored before its P2P
        settlement existed, so export is priced at plain spot and
        J_ach/J_ref/J_star are all P2P-blind together — the EPR above reads
        far lower than the day actually was.
        <div class="repair">
          <button class="refresh" id="repairBtn">Re-score with settlement</button>
          <span class="sub" id="repairMsg"></span>
        </div>
      </div>` : ""}
      ${missing && !provisional && rescorable ? `<div class="caveat">
        <b>Not in the published table.</b> The quality report's own history
        table has no row for this day, so every figure here is a live estimate
        rather than the stored score — and the two can genuinely disagree.
        Scoring it in writes the row the Regret card and the sensor both read.
        <div class="repair">
          <button class="refresh" id="repairBtn">Score this day into the table</button>
          <span class="sub" id="repairMsg"></span>
        </div>
      </div>` : ""}
      <div class="stats">
        <div class="stat"><div class="l">EPR</div><div class="v">${stats.epr_pct.toFixed(1)}%</div></div>
        <div class="stat"><div class="l">J_ref</div><div class="v">${money.amount}${stats.j_ref.toFixed(2)}</div></div>
        <div class="stat"><div class="l">J_ach</div><div class="v">${money.amount}${stats.j_ach.toFixed(2)}</div></div>
        <div class="stat"><div class="l">J_star</div><div class="v">${money.amount}${stats.j_star.toFixed(2)}</div></div>
        <div class="stat"><div class="l">Regret</div><div class="v">${money.amount}${stats.regret_dollars.toFixed(2)}</div></div>
      </div>
      <div class="sub" style="margin-bottom:8px;">Charts below show hourly shape only (live solver re-run) -- may not sum exactly to the table totals above.</div>
      <div class="legend">
        <span><i class="sw dashed"></i> Reference</span>
        <span><i class="sw" style="background:#E8A33D"></i> Achieved</span>
        <span><i class="sw" style="background:#4FC3C7"></i> Star (oracle)</span>
      </div>
      <div class="chart-wrap"><canvas id="dispatchCanvas" width="1600" height="380"></canvas></div>
      <div class="chart-wrap"><canvas id="regretCanvas" width="1600" height="220"></canvas></div>
      ${rescorable && !provisional && !missing ? `<div class="ondemand">
        <button class="refresh" id="onDemandBtn">Re-score this day</button>
        <span class="cost">costs 1 oracle solve</span>
        <span class="sub" id="onDemandMsg"></span>
      </div>` : ""}
    `;

    // Re-attached on every render because the body is rebuilt via innerHTML,
    // which discards listeners -- the same reason the header's own Refresh
    // button is bound in the static shell instead.
    //
    // Exactly one of these exists at a time: the caveat's button when
    // something is wrong, the footer's when nothing is. Binding both is safe
    // regardless -- _bindRescore() returns early on a missing id.
    this._bindRescore("repairBtn", "repairMsg");
    this._bindRescore("onDemandBtn", "onDemandMsg");

    this._drawCharts(d);
  }

  // nimbus issue #1162: turn the report's own reliability verdict into a
  // sentence a household can act on.
  //
  // Gated on the displayed date being the one the verdict DESCRIBES. The
  // reliability attributes are top-level and describe `latest_date`
  // only, while this card can be pointed at any scored day -- showing
  // the latest day's caveat above an older day's figures would be the
  // same cross-day confusion #1167 was about, one layer up.
  // nimbus issue #1162 ask 2: the verdict a scored row carries about
  // its own EPR.
  //
  // The headline reliability attributes describe `latest_date` ONLY, so
  // for every other day this card used to render the EPR bare -- 59 of
  // 60 rows unqualified. `_carry_forward_quality_history()` now stamps a
  // one-character verdict into each row, which is the only reliability
  // signal that travels WITH the numbers it qualifies.
  //
  // Deliberately reads the row and nothing else. Reaching for a headline
  // attribute here is exactly the cross-day confusion the `latest_date`
  // gate was added to prevent -- the caveat and the figures it qualifies
  // have to describe the same day.
  _rowCaveatFor(dateKey, attrs) {
    const row = (attrs.history || {})[dateKey];
    if (!row) return null;
    const code = row.r;
    // Absent means the row was written before this existed -- genuinely
    // nothing known, not "fine". Say nothing rather than imply either.
    if (!code || code === "y") return null;
    if (code === "u") {
      return "<b>This day's EPR could not be verified:</b> the SoC comparison "
        + "that qualifies it was not available when this day was scored.";
    }
    let why;
    if (code === "s") {
      why = "the reconstructed battery SoC disagrees with the real sensor";
    } else if (code === "o") {
      why = "the achieved dispatch priced out better than perfect foresight, "
        + "which means the comparison itself is invalid";
    } else if (code === "d") {
      why = "EPR's denominator is not a positive quantity";
    } else if (code === "m") {
      // nimbus #1465
      why = "the grid import and export it was priced on do not match the grid meter";
    } else if (code === "f") {
      // nimbus #1825
      why = "it was priced from a price source that had stopped updating";
    } else {
      // An unrecognised code still has to surface. A newer writer with a
      // cause this card has no sentence for must not read as a clean day.
      why = "the report did not say why";
    }
    return `<b>This day's EPR is not a reliable measurement:</b> ${this._escape(why)}.`;
  }

  _caveatFor(dateKey, attrs) {
    if (!attrs) return null;
    if (attrs.latest_date !== dateKey) return this._rowCaveatFor(dateKey, attrs);
    const parts = [];
    if (attrs.epr_reliable === false) {
      const reason = String(attrs.epr_reason || "");
      let why;
      if (reason === "price_source_stale" || attrs.price_stale_unusable === true) {
        // nimbus #1825
        why = attrs.price_stale_repriced
          ? "the price source had stopped updating for too much of the day to re-price"
          : "the price source had stopped updating and AEMO prices were not available to re-price it";
      } else if (reason.startsWith("achieved_soc_unreliable")) {
        const verdict = reason.split(":")[1];
        why = "the reconstructed battery SoC disagrees with the real sensor"
          + (verdict ? ` (${verdict})` : "");
      } else if (reason === "achieved_soc_unverifiable") {
        why = "the SoC comparison could not be made for this day";
      } else if (reason.startsWith("oracle_beaten")) {
        why = "the achieved dispatch priced out better than perfect foresight, "
          + "which means the comparison itself is invalid";
      } else if (attrs.epr_denominator_reason) {
        why = `EPR's denominator is not a positive quantity (${attrs.epr_denominator_reason})`;
      } else if (attrs.meter_reconciliation && attrs.meter_reconciliation.status === "disagrees") {
        // nimbus #1465
        why = "the grid import and export it was priced on do not match the grid meter ("
          + (attrs.meter_reconciliation.reason || "outside the allowed difference") + ")";
      } else {
        why = reason || "the report did not say why";
      }
      parts.push(`<b>This day's EPR is not a reliable measurement:</b> ${this._escape(why)}.`);
    }
    // nimbus #1825: re-priced periods are said, even on a reliable day, so a
    // figure that is partly an estimate never reads as wholly measured.
    const staleMin = Number(attrs.price_stale_minutes);
    if (attrs.price_stale_repriced === true && Number.isFinite(staleMin) && staleMin > 0) {
      const windows = (attrs.price_stale_windows || []).join(", ");
      parts.push(
        `<b>${staleMin} min re-priced</b> from AEMO plus your learned markup: the `
        + `price source had stopped updating`
        + (windows ? ` (${this._escape(windows)})` : "") + `.`
      );
    }
    // nimbus issue #1172: there is deliberately no capacity sentence
    // here any more.
    //
    // v0.94.408 rendered "configured usable capacity is N kWh, X% above
    // the M kWh this day's own charge measures". The measurement behind
    // it divided energy at the POWER sensor by SoC points gained, which
    // is `capacity x sensor_error`, not capacity -- so on the reference
    // household, whose configured 119.8 kWh is right to within 0.04 kWh
    // of its own BMS counter, this card told the household their pack
    // was ~9% too large. Retracted in v0.94.412 along with the field it
    // read. Do not restore it without an instrument that reports pack
    // ENERGY directly.
    // nimbus issue #1162 ask 3: a regret dominated by the pricing-path
    // delta is not a dispatch finding, and reads as one.
    const share = Number(attrs.regret_path_delta_share);
    if (Number.isFinite(share) && share >= 0.5) {
      parts.push(
        `<b>${Math.round(share * 100)}% of this regret</b> is the two pricing paths `
        + `disagreeing about the oracle's own plan, not the household having `
        + `dispatched differently.`
      );
    }
    return parts.length ? parts.join("<br>") : null;
  }

  _escape(s) {
    const div = document.createElement("div");
    div.textContent = s;
    return div.innerHTML;
  }

  _hourlyToArrays(hourlyDict, field) {
    const keys = Object.keys(hourlyDict).sort();
    return keys.map((k) => hourlyDict[k][field]);
  }

  _drawCharts(d) {
    const hours = Array.from({ length: 24 }, (_, i) => i);
    const priceImport = this._hourlyToArrays(d.j_ach_hourly, "import_price_aud_per_kwh");
    const refBatt = this._hourlyToArrays(d.j_ref_hourly, "battery_kw");
    const achBatt = this._hourlyToArrays(d.j_ach_hourly, "battery_kw");
    const starBatt = this._hourlyToArrays(d.j_star_hourly, "battery_kw");
    const regret = hours.map((h) => (d.hourly_regret && d.hourly_regret[String(h)]) || 0);

    const dispatchCanvas = this.shadowRoot.getElementById("dispatchCanvas");
    const regretCanvas = this.shadowRoot.getElementById("regretCanvas");
    if (!dispatchCanvas || !regretCanvas) return;

    const styles = getComputedStyle(this);
    const textDim = styles.getPropertyValue("--secondary-text-color") || "#8B95A3";
    const gridColor = styles.getPropertyValue("--divider-color") || "#2A323D";
    const achievedColor = "#E8A33D";
    const oracleColor = "#4FC3C7";
    const referenceColor = "#6B7482";
    const badColor = "#E8615F";
    const goodColor = "#6FCF97";

    // Explicit logical heights (matching each canvas's own original HTML
    // height="..." attribute) -- see _setupCanvas()'s own comment for why
    // these can no longer be read back from canvas.height itself.
    this._setupCanvas(dispatchCanvas, 380);
    this._setupCanvas(regretCanvas, 220);

    // --- dispatch chart ---
    {
      const ctx = dispatchCanvas.getContext("2d");
      const w = dispatchCanvas._logicalW, h = dispatchCanvas._logicalH;
      // padL widened 46->72: at 18px font, right-aligned "+44kW"-style
      // labels run ~55-60px wide -- anchored at padL-6 with the old,
      // narrower padL left no room before the canvas's own x=0 edge,
      // clipping everything but the last digit. 72 gives real margin.
      const padL = 72, padR = 12, padT = 18, padB = 52;
      const plotW = w - padL - padR, plotH = h - padT - padB;
      const kwAbsMax = Math.max(42, ...refBatt.concat(achBatt, starBatt).map(Math.abs)) * 1.05;
      const priceMax = Math.max(...priceImport) * 1.15 || 1;
      const x = (i) => padL + (plotW * i) / 23;
      const yK = (v) => padT + plotH * (1 - (v + kwAbsMax) / (2 * kwAbsMax));
      const yP = (v) => padT + plotH * (1 - v / priceMax);

      ctx.clearRect(0, 0, w, h);

      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, yK(0));
      ctx.lineTo(w - padR, yK(0));
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(x(0), yP(0));
      hours.forEach((i) => ctx.lineTo(x(i), yP(priceImport[i])));
      ctx.lineTo(x(23), yP(0));
      ctx.closePath();
      ctx.fillStyle = "rgba(232,163,61,0.10)";
      ctx.fill();

      const line = (data, color, dashed) => {
        ctx.beginPath();
        hours.forEach((i, idx) => (idx === 0 ? ctx.moveTo(x(i), yK(data[i])) : ctx.lineTo(x(i), yK(data[i]))));
        ctx.strokeStyle = color;
        ctx.lineWidth = 2;
        if (dashed) ctx.setLineDash([5, 4]);
        ctx.stroke();
        ctx.setLineDash([]);
      };
      line(refBatt, referenceColor, true);
      line(starBatt, oracleColor, false);
      line(achBatt, achievedColor, false);

      // Real ticks (a short line down from the plot's own bottom edge at
      // each labelled hour), not just floating text -- 2026-09-01 direct
      // ask, matching a real axis rather than unanchored labels.
      const tickY0 = padT + plotH;
      const tickY1 = tickY0 + 8;
      ctx.strokeStyle = textDim;
      ctx.lineWidth = 1.5;
      [0, 6, 12, 18, 23].forEach((i) => {
        ctx.beginPath();
        ctx.moveTo(x(i), tickY0);
        ctx.lineTo(x(i), tickY1);
        ctx.stroke();
      });
      ctx.fillStyle = textDim;
      ctx.font = "18px sans-serif";
      // Edge ticks (00:00 / 23:00) sit exactly on the plot's own left/
      // right boundary -- centered text there spills half its own
      // width off the canvas edge. Left-align the first tick and
      // right-align the last so every label stays fully inside the
      // canvas; the three interior ticks stay centered on their mark.
      [0, 6, 12, 18, 23].forEach((i) => {
        ctx.textAlign = i === 0 ? "left" : i === 23 ? "right" : "center";
        ctx.fillText(String(i).padStart(2, "0") + ":00", x(i), h - 6);
      });
      ctx.textAlign = "right";
      ctx.fillText("+" + Math.round(kwAbsMax) + "kW", padL - 6, yK(kwAbsMax) + 4);
      ctx.fillText("-" + Math.round(kwAbsMax) + "kW", padL - 6, yK(-kwAbsMax) + 4);
    }

    // --- regret chart ---
    {
      const ctx = regretCanvas.getContext("2d");
      const w = regretCanvas._logicalW, h = regretCanvas._logicalH;
      const padL = 46, padR = 12, padT = 14, padB = 48;
      const plotW = w - padL - padR, plotH = h - padT - padB;
      const maxAbs = Math.max(0.5, ...regret.map(Math.abs)) * 1.2;
      const barW = (plotW / 24) * 0.6;
      const x = (i) => padL + (plotW * i) / 23;
      const yZero = padT + plotH / 2;
      const scale = plotH / 2 / maxAbs;

      ctx.clearRect(0, 0, w, h);
      ctx.strokeStyle = gridColor;
      ctx.beginPath();
      ctx.moveTo(padL, yZero);
      ctx.lineTo(w - padR, yZero);
      ctx.stroke();

      hours.forEach((i) => {
        const v = regret[i];
        const bh = Math.abs(v) * scale;
        ctx.fillStyle = v >= 0 ? badColor : goodColor;
        if (v >= 0) ctx.fillRect(x(i) - barW / 2, yZero - bh, barW, bh);
        else ctx.fillRect(x(i) - barW / 2, yZero, barW, bh);
      });

      const tickY0 = padT + plotH;
      const tickY1 = tickY0 + 8;
      ctx.strokeStyle = textDim;
      ctx.lineWidth = 1.5;
      [0, 6, 12, 18, 23].forEach((i) => {
        ctx.beginPath();
        ctx.moveTo(x(i), tickY0);
        ctx.lineTo(x(i), tickY1);
        ctx.stroke();
      });
      ctx.fillStyle = textDim;
      ctx.font = "18px sans-serif";
      [0, 6, 12, 18, 23].forEach((i) => {
        ctx.textAlign = i === 0 ? "left" : i === 23 ? "right" : "center";
        ctx.fillText(String(i).padStart(2, "0") + ":00", x(i), h - 6);
      });
    }
  }

  // Real bug, 2026-09-01: the canvas always drew at a fixed internal
  // resolution (the HTML width="..." attribute, e.g. 1600) while its
  // CSS width was "100%" -- fine on a narrow card where the container
  // is close to that fixed width, but once cards went full-width
  // (max_columns: 1) the browser started stretching the ALREADY-
  // rendered pixels to fill a much wider container, producing exactly
  // the blurry/stretched text this was reported as. Fix: measure the
  // canvas's own actual, current CSS-computed width (after the "100%"
  // stylesheet rule has already applied to it, since it's inserted
  // into the same shadow root the style lives in) and set the internal
  // pixel resolution to genuinely match that, every render -- the
  // canvas is only ever asked to stretch by exactly devicePixelRatio,
  // never by an arbitrary, unrelated CSS width.
  //
  // Second real bug, 2026-09-03 (household report: "regret views
  // collapse onto each other when viewing scale is not 100%, lose all
  // content but the top table row"). `logicalH` used to be read back
  // from `canvas.height` -- but that property holds this SAME
  // function's own previous output (already multiplied by `dpr` below),
  // not a stable source value. At exactly 100% zoom (dpr=1) that's
  // harmless (1*1=1 forever), but at any other zoom this function is
  // called more than once (a ResizeObserver firing, the refresh button,
  // a second render), each call re-multiplied the ALREADY-scaled height
  // by `dpr` again -- a runaway compounding loop, not a one-time scale.
  // Zoomed below 100% (dpr<1) this shrinks the canvas toward zero over a
  // few redraws, exactly matching "collapses, loses all content but the
  // static HTML table above it" (the .stats grid isn't a canvas, so it
  // never collapsed). Zoomed above 100% it would instead blow the
  // canvas up without bound. Width never had this problem because
  // `getBoundingClientRect().width` re-measures real DOM layout fresh
  // every call, independent of any earlier scaling -- it was only
  // height that fed its own output back in as if it were new input.
  // Fix: height is now an explicit parameter (each call site passes its
  // canvas's own fixed design height, matching the original HTML
  // height="..." attribute), never re-derived from the canvas's own,
  // already-mutated `.height` property -- making this function
  // idempotent no matter how many times it's called or what `dpr` is.
  _setupCanvas(canvas, logicalH) {
    const dpr = window.devicePixelRatio || 1;
    const logicalW = Math.round(canvas.getBoundingClientRect().width) || canvas.width;
    canvas._logicalW = logicalW;
    canvas._logicalH = logicalH;
    canvas.style.width = "100%";
    canvas.style.height = logicalH + "px";
    canvas.width = Math.round(logicalW * dpr);
    canvas.height = Math.round(logicalH * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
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

nimbusRegisterCard("nimbus-regret-card", NimbusRegretCard);

// Card picker registration -- matches nimbus-topology-card's own
// convention in this same directory.
window.customCards = window.customCards || [];
window.customCards.push({
  type: "nimbus-regret-card",
  name: "Nimbus Dispatch Regret",
  description: "Yesterday's battery dispatch vs. a perfect-foresight oracle, hour by hour.",
});
