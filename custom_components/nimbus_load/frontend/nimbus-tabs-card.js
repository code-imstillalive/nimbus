// nimbus-tabs-card.js
//
// Household, 3 Nov 2026: a release that changes a Nimbus tab (a new setting
// on the Solver tab) must reach every install without hand-typed YAML, and,
// the household's rule, the revised tab goes BESIDE the old one, never in
// place of it, so the household decides.
//
// Nimbus itself writes no dashboard (HACS review, hacs/default#12099:
// "An integration should not write the user's Home Assistant configuration
// on its own"; tests/test_hacs_no_dashboard_writes.py). This card does the
// update in the browser, only when the person viewing it presses the
// button, through the same public `lovelace/config/save` the dashboard
// editor uses, with that person's own login (an admin is needed, as for any
// dashboard edit). So it is the household editing their own dashboard,
// with Nimbus supplying the tabs (`nimbus_load.get_dashboard`, read-only).
//
// What it does, on the dashboard it is placed on:
//   1. "Check for updates": reads this dashboard and the standard tabs from
//      the installed Nimbus, and lists each standard tab as up to date,
//      changed, or missing. A tab is the household's own when it sits at the
//      standard path (solver, help, ...), or at "<path>-new" once a kept
//      "(new)" copy has been renamed, or has no path and the standard title.
//      Names and paths are left out of the comparison.
//   2. "Add updated tabs beside mine": for each changed tab, puts the new
//      version right after the existing one, as "<Title> (new)" at
//      "<path>-new" (or at "<path>" when theirs is the renamed copy at
//      "<path>-new"); a missing tab is added under its own name. An earlier
//      "(new)" copy is replaced, since it was proposed by this card. The
//      household's own tabs are never changed or removed.
//
//   3. "Add Lightstream": makes a dashboard of its own holding the Lightstream
//      card, once, on their click (household, 27 Dec 2026). It knows the
//      dashboard it was made from, so each mode has a way to the other.
//
//   4. "Self-updating tabs": makes a dashboard of its own, once, on their
//      click, that holds no tabs, only `strategy: { type: "custom:nimbus" }`.
//      Home Assistant asks the strategy below for the tabs each time that
//      dashboard opens, and it hands over the installed release's (household,
//      29 Dec 2026). Tabs they already have are not changed.
//
//   5. On that dashboard, and in Lightstream when no other dashboard is left,
//      it says first what the page is, then offers the same choices as
//      anywhere else (household, 30 Dec 2026: with their own dashboard
//      deleted, Help held one button and no way to check or go back):
//      "Check for updates" says what the installed release changed and whether
//      this page shows it; "Tabs of my own" makes, or opens, an ordinary
//      dashboard with the standard tabs.
//
// Storage-mode dashboards only (a YAML dashboard can't be saved this way;
// the card says so).

const NIMBUS_TABS_NEW = "-new";

function nimbusTabsEscape(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function nimbusTabsCanonical(value) {
  // JSON with keys sorted, so a tab equal in content compares equal.
  if (Array.isArray(value)) return "[" + value.map(nimbusTabsCanonical).join(",") + "]";
  if (value && typeof value === "object") {
    return "{" + Object.keys(value).sort()
      .map((k) => JSON.stringify(k) + ":" + nimbusTabsCanonical(value[k]))
      .join(",") + "}";
  }
  return JSON.stringify(value);
}

function nimbusTabsBare(view) {
  // Home Assistant's view editor adds an empty "cards" (and sometimes
  // "badges") list to a sections view when it is renamed or moved; an empty
  // list is no content, so it is not a change (NUC1, 4 Nov 2026).
  const out = { ...view };
  for (const k of ["cards", "badges"]) {
    if (Array.isArray(out[k]) && out[k].length === 0) delete out[k];
  }
  return out;
}

function nimbusTabsSame(view, tab) {
  // Equal in content; the tab's name and path are the household's own to
  // change, so they are left out of the comparison.
  return nimbusTabsCanonical(nimbusTabsBare({ ...view, path: tab.path, title: tab.title })) ===
    nimbusTabsCanonical(nimbusTabsBare(tab));
}

function nimbusTabsFind(views, tab) {
  // The household's own copy of a standard tab, and where a proposed new
  // version of it goes. Theirs is the tab at its standard path; or, once
  // they have kept a "(new)" copy and renamed it, the tab at "<path>-new";
  // or a tab with no path under the standard title (tabs made by hand).
  const alt = tab.path + NIMBUS_TABS_NEW;
  let mine = views.findIndex((v) => v.path === tab.path);
  if (mine < 0) {
    mine = views.findIndex((v) => v.path === alt && !String(v.title || "").endsWith(" (new)"));
  }
  if (mine < 0) mine = views.findIndex((v) => !v.path && v.title === tab.title);
  const offerPath = mine >= 0 && views[mine].path === alt ? tab.path : alt;
  const offered = views.findIndex((v, i) => i !== mine && v.path === offerPath);
  return { mine, offered, offerPath };
}

function nimbusTabsSelfUpdating(config) {
  return !!(config && config.strategy && config.strategy.type === "custom:nimbus");
}

function nimbusTabsOwn(config) {
  // An ordinary dashboard with the Help tab's card on it: tabs of their own.
  return !!(config && config.views && JSON.stringify(config.views).includes('"custom:nimbus-tabs-card"'));
}

function nimbusTabsRelease(hass) {
  // The installed release and what it changed, as the Nimbus Status sensor has it.
  for (const s of Object.values((hass && hass.states) || {})) {
    const list = s && s.attributes && s.attributes.whats_new;
    if (Array.isArray(list) && list.length && list[0].version) return list[0];
  }
  return null;
}

// What the self-updating dashboard was filled in with when this page opened.
let nimbusTabsShown = null;

async function nimbusTabsStandard(hass) {
  const res = await hass.callWS({
    type: "call_service",
    domain: "nimbus_load",
    service: "get_dashboard",
    service_data: {},
    return_response: true,
  });
  return ((res && res.response) || {}).views || [];
}

class NimbusTabsCard extends HTMLElement {
  static getStubConfig() {
    return {};
  }

  setConfig(config) {
    this._config = config || {};
    this._plan = null;
    this._message = "";
    this._busy = false;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (!first) return;
    this._render();
    // On the self-updating dashboard there is nothing to check or add. Asked of
    // the dashboard itself, so it is right after "Take control" as well.
    if (this._nowhere) return;
    hass.callWS({ type: "lovelace/config", url_path: this._urlPath() }).then((config) => {
      this._auto = nimbusTabsSelfUpdating(config);
      if (this._auto) this._render();
    }, () => {
      // Lightstream names a dashboard that has been deleted. (On a dashboard of
      // its own the buttons say why when pressed.)
      if (this._elsewhere) { this._nowhere = true; this._render(); }
    });
  }

  getCardSize() {
    return 3;
  }

  getGridOptions() {
    return { columns: "full", rows: "auto" };
  }

  // Lightstream shows this card inside its own page and sends the browser itself.
  _go(path) { window.location.assign(path); }

  _reload() { window.location.reload(); }

  _urlPath() {
    // The dashboard this card is on: the first path segment. "lovelace" is
    // the default dashboard, which the websocket API names null.
    const seg = (window.location.pathname.split("/")[1] || "").trim();
    return !seg || seg === "lovelace" ? null : seg;
  }

  async _load() {
    const urlPath = this._urlPath();
    const config = await this._hass.callWS({ type: "lovelace/config", url_path: urlPath });
    this._auto = nimbusTabsSelfUpdating(config);
    if (this._auto) return { urlPath, config, standard: [] };
    return { urlPath, config, standard: await nimbusTabsStandard(this._hass) };
  }

  // The self-updating tabs: is this page showing the installed release's, and
  // what did that release change? A page left open over an update still has the
  // tabs it opened with.
  async _checkShown() {
    const standard = await nimbusTabsStandard(this._hass);
    const release = nimbusTabsRelease(this._hass);
    const name = release ? `Nimbus ${release.version}` : "the installed Nimbus";
    const was = this._nowhere || this._elsewhere ? null : nimbusTabsShown;
    const before = (tab) => was.tabs.find((v) => v.path === tab.path);
    const changed = was ? standard.filter((tab) => !before(tab) || !nimbusTabsSame(before(tab), tab)) : [];
    this._stale = !!was && (changed.length > 0 || !!(release && was.version && was.version !== release.version));
    this._news = release;
    // Lightstream can't tell which release its open page came with, so it doesn't claim to.
    this._message = !was ? `${name[0].toUpperCase() + name.slice(1)} is installed. If you updated it while this page was open, refresh the page.`
      : !this._stale ? `You have the latest tabs: they are from ${name}.`
      : `This page still shows the tabs it opened with. ${name} is installed`
        + (changed.length ? ` and changes ${changed.map((t) => t.title).join(", ")}.` : ".");
  }

  async _check() {
    this._busy = true;
    this._message = "Checking...";
    this._render();
    if (this._auto || this._nowhere) {
      try {
        await this._checkShown();
      } catch (e) {
        this._message = "Could not check: " + ((e && e.message) || e);
      }
      this._busy = false;
      this._render();
      return;
    }
    try {
      const { config, standard } = await this._load();
      const views = (config && config.views) || [];
      const items = standard.map((tab) => {
        const { mine, offered } = nimbusTabsFind(views, tab);
        let status;
        if (mine >= 0 && nimbusTabsSame(views[mine], tab)) status = "same";
        else if (offered >= 0 && nimbusTabsSame(views[offered], tab)) status = "offered";
        else if (mine < 0) status = "missing";
        else status = "changed";
        return { title: tab.title, path: tab.path, status };
      });
      this._plan = items;
      const todo = items.filter((i) => i.status === "changed" || i.status === "missing").length;
      this._message = this._auto ? "" : todo
        ? `${todo} tab${todo === 1 ? "" : "s"} can be added beside yours.`
        : "Your Nimbus tabs are up to date.";
    } catch (e) {
      this._plan = null;
      this._message = "Could not check: " + ((e && e.message) || e);
    }
    this._busy = false;
    this._render();
  }

  async _apply() {
    this._busy = true;
    this._message = "Adding...";
    this._render();
    try {
      // Read again so nothing edited since the check is lost.
      const { urlPath, config, standard } = await this._load();
      const views = (config && config.views) ? [...config.views] : [];
      const added = [];
      const addedPaths = [];
      for (const tab of standard) {
        const { mine, offered, offerPath } = nimbusTabsFind(views, tab);
        if (mine >= 0 && nimbusTabsSame(views[mine], tab)) continue;
        if (offered >= 0 && nimbusTabsSame(views[offered], tab)) continue;
        const copy = JSON.parse(JSON.stringify(tab));
        if (mine < 0) {
          // Not on this dashboard: added under its own name and path.
          if (offered >= 0) views[offered] = copy;
          else views.push(copy);
          added.push(copy.title);
          addedPaths.push(copy.path);
          continue;
        }
        copy.path = offerPath;
        copy.title = tab.title + " (new)";
        if (offered >= 0) views[offered] = copy;
        else views.splice(mine + 1, 0, copy);
        added.push(copy.title);
        addedPaths.push(copy.path);
      }
      if (!added.length) {
        this._message = "Nothing to add: your Nimbus tabs are up to date.";
      } else {
        await this._hass.callWS({
          type: "lovelace/config/save",
          url_path: urlPath,
          config: { ...config, views },
        });
        this._message = `Added beside your tabs: ${added.join(", ")}. Opening it now; delete your old tab when you're happy with the new one.`;
        // An open dashboard doesn't always pick up a saved change, so the new
        // tab didn't show until a manual reload (household, NUC1, 18 Dec
        // 2026). Load the page again, on the first new tab.
        const first = addedPaths.find((p) => p);
        this._busy = false;
        this._render();
        setTimeout(() => {
          this._go("/" + (urlPath || "lovelace") + (first ? "/" + first : ""));
        }, 1500);
        return;
      }
      this._plan = null;
    } catch (e) {
      this._message = "Could not add the tabs: " + ((e && e.message) || e)
        + " (a YAML dashboard can't be changed from here).";
    }
    this._busy = false;
    this._render();
  }

  // The first dashboard whose config passes `test`, whatever it is called.
  async _findDashboard(test) {
    const list = await this._hass.callWS({ type: "lovelace/dashboards/list" });
    for (const d of list || []) {
      const config = await this._hass.callWS({ type: "lovelace/config", url_path: d.url_path }).catch(() => null);
      if (config && test(config)) return d.url_path;
    }
    return null;
  }

  async _selfUpdating() {
    this._busy = true;
    this._message = "Opening the self-updating tabs...";
    this._render();
    try {
      let path = await this._findDashboard(nimbusTabsSelfUpdating);
      if (!path) {
        path = "nimbus-standard";
        await this._hass.callWS({
          type: "lovelace/dashboards/create",
          url_path: path, ...NimbusDashboardStrategy.getCreateSuggestions(),
          show_in_sidebar: true, require_admin: false, mode: "storage",
        });
        await this._hass.callWS({
          type: "lovelace/config/save",
          url_path: path,
          config: { strategy: { type: "custom:nimbus" } },
        });
      }
      this._go("/" + path);
      return;
    } catch (e) {
      this._message = "Could not open the self-updating tabs: " + ((e && e.message) || e) + " (adding a dashboard needs an admin).";
    }
    this._busy = false;
    this._render();
  }

  // An ordinary dashboard with the standard tabs: the one they have, or a new one.
  async _ownTabs() {
    this._busy = true;
    this._message = "Opening tabs of your own...";
    this._render();
    try {
      let path = await this._findDashboard(nimbusTabsOwn);
      if (!path) {
        const views = await nimbusTabsStandard(this._hass);
        if (!views.length) throw new Error("Nimbus gave no tabs; it may still be starting");
        const taken = ((await this._hass.callWS({ type: "lovelace/dashboards/list" })) || []).map((d) => d.url_path);
        path = "nimbus-tabs";
        for (let n = 2; taken.includes(path); n++) path = "nimbus-tabs-" + n;
        await this._hass.callWS({
          type: "lovelace/dashboards/create",
          url_path: path, title: "Nimbus", icon: "mdi:view-dashboard-edit-outline",
          show_in_sidebar: true, require_admin: false, mode: "storage",
        });
        await this._hass.callWS({ type: "lovelace/config/save", url_path: path, config: { views } });
      }
      this._go("/" + path);
      return;
    } catch (e) {
      this._message = "Could not open tabs of your own: " + ((e && e.message) || e) + " (adding a dashboard needs an admin).";
    }
    this._busy = false;
    this._render();
  }

  async _lightstream() {
    this._busy = true;
    this._message = "Opening Lightstream...";
    this._render();
    try {
      let path = await this._findDashboard((c) => JSON.stringify(c).includes("custom:nimbus-lightstream-card"));
      if (!path) {
        path = "nimbus-lightstream";
        await this._hass.callWS({
          type: "lovelace/dashboards/create",
          url_path: path, title: "Nimbus Lightstream", icon: "mdi:creation",
          show_in_sidebar: true, require_admin: false, mode: "storage",
        });
        await this._hass.callWS({
          type: "lovelace/config/save",
          url_path: path,
          config: { views: [{
            title: "Lightstream", path: "lightstream", type: "panel",
            cards: [{ type: "custom:nimbus-lightstream-card", standard: "/" + (this._urlPath() || "lovelace") }],
          }] },
        });
      }
      try { localStorage.setItem("nimbus-mode", "lightstream"); } catch (_e) { /* private window: not remembered */ }
      this._go("/" + path);
      return;
    } catch (e) {
      this._message = "Could not open Lightstream: " + ((e && e.message) || e) + " (adding a dashboard needs an admin).";
    }
    this._busy = false;
    this._render();
  }

  _render() {
    if (!this.shadowRoot) return;
    const label = { same: "up to date", changed: "changed", missing: "not on this dashboard", offered: "new version already added" };
    const rows = (this._plan || [])
      .map((i) => `<li><b>${nimbusTabsEscape(i.title)}</b>: ${label[i.status]}</li>`)
      .join("");
    const guided = this._auto || this._nowhere;
    const here = this._auto && !this._elsewhere; // on the self-updating tabs themselves
    const off = this._busy ? "disabled" : "";
    const release = guided ? nimbusTabsRelease(this._hass) : null;
    const from = release ? `Nimbus ${nimbusTabsEscape(release.version)}` : "the installed Nimbus";
    const news = guided && this._news
      ? `<p><b>What ${from} changed</b></p><ul>${this._news.items.map((i) =>
        `<li>${nimbusTabsEscape(i).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/\*(.+?)\*/g, "<i>$1</i>")}</li>`).join("")}</ul>` : "";
    const choices = !guided ? [] : [
      this._stale && ["reload", "Show the updated tabs", "opens this page again with them."],
      ["check", "Check for updates", here ? "what the installed release changed, and whether this page shows it." : "which release is installed, and what it changed."],
      ["own", "Tabs of my own", "an ordinary dashboard with these tabs, to arrange and edit. An update changes nothing there until you say so."],
      !here && ["auto", "Self-updating tabs", "the same tabs on a dashboard that always shows the installed release."],
      !this._elsewhere && ["lightstream", "Lightstream", "the same Nimbus on one full-screen page."],
    ].filter(Boolean);
    const todo = (this._plan || []).some((i) => i.status === "changed" || i.status === "missing");
    this.shadowRoot.innerHTML = `
      <style>
        .card-actions { display: flex; gap: 8px; flex-wrap: wrap; }
        button { background: var(--primary-color); color: var(--text-primary-color, #fff);
                 border: none; border-radius: 4px; padding: 8px 14px; cursor: pointer; font: inherit; }
        button[disabled] { opacity: 0.5; cursor: default; }
      </style>
      <ha-card header="Nimbus tabs">
        <div class="card-content">
          <p>${here
            ? `<b>These tabs update themselves.</b> Nimbus fills them in each time this page opens, now from ${from}. After you update Nimbus, refresh this page. You can't edit tabs here; for that, use tabs of your own.`
            : guided
            ? `<b>This page updates itself.</b> It comes with ${from}; after you update Nimbus, refresh it. The ordinary Nimbus tabs can stand beside it, in either of two ways.`
            : "Compare this dashboard's tabs with the installed Nimbus release. Updated tabs are added beside yours; yours are never changed."}</p>
          ${choices.length ? `<ul>${choices.map(([, name, what]) => `<li><b>${name}:</b> ${what}</li>`).join("")}</ul>` : ""}
          ${rows ? `<ul>${rows}</ul>` : ""}
          ${this._message ? `<p><i>${nimbusTabsEscape(this._message)}</i></p>` : ""}
          ${news}
        </div>
        <div class="card-actions">
          ${guided ? choices.map(([id, name]) => `<button id="${id}" ${off}>${name}</button>`).join("")
            : `<button id="check" ${off}>Check for updates</button>`}
          ${todo ? `<button id="apply" ${this._busy ? "disabled" : ""}>Add updated tabs beside mine</button>` : ""}
          ${guided ? "" : `<button id="auto" title="The same tabs on a dashboard that updates itself with each release. The first time, this adds a dashboard of its own; yours is not changed." ${this._busy ? "disabled" : ""}>Self-updating tabs</button>`}
          ${guided ? "" : `<button id="lightstream" title="The same Nimbus on one full-screen page. The first time, this adds a dashboard of its own; yours is not changed." ${off}>Lightstream</button>`}
        </div>
      </ha-card>`;
    const check = this.shadowRoot.getElementById("check");
    if (check) check.addEventListener("click", () => this._check());
    const apply = this.shadowRoot.getElementById("apply");
    if (apply) apply.addEventListener("click", () => this._apply());
    const auto = this.shadowRoot.getElementById("auto");
    if (auto) auto.addEventListener("click", () => this._selfUpdating());
    const own = this.shadowRoot.getElementById("own");
    if (own) own.addEventListener("click", () => this._ownTabs());
    const reload = this.shadowRoot.getElementById("reload");
    if (reload) reload.addEventListener("click", () => this._reload());
    const lightstream = this.shadowRoot.getElementById("lightstream");
    if (lightstream) lightstream.addEventListener("click", () => this._lightstream());
  }
}

// A Home Assistant dashboard strategy: the standard tabs, asked for each time
// the dashboard opens. It reads and never writes.
class NimbusDashboardStrategy extends HTMLElement {
  static async generate(_config, hass) {
    let views = [], why = "Nimbus may still be starting.";
    try {
      views = await nimbusTabsStandard(hass);
    } catch (e) {
      why = String((e && e.message) || e);
    }
    if (!views.length) {
      return { views: [{ title: "Nimbus", path: "nimbus", cards: [{
        type: "markdown",
        content: "**The Nimbus tabs could not be read.** They come back by themselves once Nimbus is running; or refresh the page.\n\n" + why,
      }] }] };
    }
    const release = nimbusTabsRelease(hass);
    nimbusTabsShown = { version: release && release.version, tabs: JSON.parse(JSON.stringify(views)) };
    return { views };
  }

  // Not on every registry change, which would redraw the tab being read. Only
  // when Nimbus arrives while the dashboard is open (Home Assistant starting).
  static shouldRegenerate(_config, before, now) {
    const has = (h) => !!(h && h.services && h.services.nimbus_load && h.services.nimbus_load.get_dashboard);
    return !has(before) && has(now);
  }

  static getCreateSuggestions() {
    return { title: "Nimbus Standard", icon: "mdi:view-dashboard-outline" };
  }
}

// nimbus #1601: register into whichever registry Home Assistant reads, before
// and after it swaps in its scoped registry (same helper as the other cards).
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

nimbusRegisterCard("nimbus-tabs-card", NimbusTabsCard);
nimbusRegisterCard("ll-strategy-dashboard-nimbus", NimbusDashboardStrategy);

// Home Assistant's own Add Dashboard list.
window.customStrategies = window.customStrategies || [];
window.customStrategies.push({
  type: "nimbus",
  strategyType: "dashboard",
  name: "Nimbus",
  description: "All the Nimbus tabs, filled in for this home. They update themselves with each Nimbus release.",
});

window.customCards = window.customCards || [];
window.customCards.push({
  type: "nimbus-tabs-card",
  name: "Nimbus Tabs",
  description:
    "Checks this dashboard's Nimbus tabs against the installed release and, on your click, adds updated tabs beside yours.",
});
