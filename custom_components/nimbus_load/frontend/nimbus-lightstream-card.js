// nimbus-lightstream-card.js
//
// Household, 27 Dec 2026: Nimbus has two modes, Standard and Lightstream, side
// by side. Lightstream is the whole of Nimbus on one page of its own; this card
// puts that page on a dashboard and hands it Home Assistant's `hass`, so it
// shows live data and its buttons do what Standard's buttons do.
//
// The page runs in a frame from this same Home Assistant. If something in it
// fails, that page fails: Standard, the plan and the battery are not touched.

// The page beside this file, with this file's own version, so a release's page is never an older one from the browser's store.
function nimbusLightstreamPage() {
  const own = typeof performance !== "undefined" && performance.getEntriesByType
    ? performance.getEntriesByType("resource").find((e) => e.name.includes("/nimbus-lightstream-card.js")) : null;
  return "/nimbus_load/lightstream/index.html" + (own && own.name.includes("?") ? own.name.slice(own.name.indexOf("?")) : "");
}

class NimbusLightstreamCard extends HTMLElement {
  static getStubConfig() { return {}; }

  setConfig(config) { this._config = config || {}; }

  getCardSize() { return 20; }

  getGridOptions() { return { columns: "full", rows: "auto" }; }

  set hass(hass) {
    this._hass = hass;
    if (this.isConnected && !this._frame) this._open();
  }

  connectedCallback() { if (this._hass) this._open(); }

  // Leaving the dashboard ends the page: nothing runs behind another view.
  disconnectedCallback() {
    if (this._frame) this._frame.remove();
    this._frame = null;
  }

  _open() {
    if (this._frame) return;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    const height = this._config.height || "calc(100dvh - var(--header-height, 56px))";
    this.shadowRoot.innerHTML = `<style>:host{display:block}iframe{display:block;width:100%;border:0;background:#020507}</style>`;
    const frame = document.createElement("iframe"), card = this;
    frame.title = "Nimbus Lightstream";
    frame.style.height = height;
    frame.nimbusHost = {
      get hass() { return card._hass; },
      go: (path) => window.location.assign(path),
      moreInfo: (entityId) => card.dispatchEvent(new CustomEvent("hass-more-info", { bubbles: true, composed: true, detail: { entityId } })),
      // `standard`: the dashboard with Nimbus's Standard tabs, as "/dashboard-nimbus"
      standard: (this._config.standard || "").slice(1) === "lovelace" ? null : (this._config.standard || "").slice(1),
      hasStandard: /^\/[\w-]+$/.test(this._config.standard || ""),
      openStandard: (path, why) => {
        const to = card._config.standard || "";
        if (!/^\/[\w-]+$/.test(to)) return false;
        const go = (tab, board = to) => {
          history.pushState(null, "", board + (tab ? "/" + tab : ""));
          window.dispatchEvent(new CustomEvent("location-changed", { bubbles: true, composed: true, detail: { replace: false } }));
          if (why) document.querySelector("home-assistant")?.dispatchEvent(new CustomEvent("hass-notification", { detail: { message: why } }));
        };
        // the same tab over there: at its own path, or at the "-new" one an updated tab was kept at; else the dashboard's first
        card._hass.callWS({ type: "lovelace/config", url_path: to === "/lovelace" ? null : to.slice(1) }).then((config) => {
          const have = ((config && config.views) || []).map((v) => v.path);
          // self-updating tabs are made on opening, each at its own path
          if (config && config.strategy) return go(path);
          go([path + "-new", path].find((p) => path && have.includes(p)));
        }, async () => {
          // That dashboard is gone: open the self-updating tabs, or else tabs of their own.
          const ask = (m) => card._hass.callWS(m).catch(() => null);
          let own = "";
          for (const d of (await ask({ type: "lovelace/dashboards/list" })) || []) {
            const c = await ask({ type: "lovelace/config", url_path: d.url_path });
            if (c && c.strategy && c.strategy.type === "custom:nimbus") return go(path, "/" + d.url_path);
            if (!own && c && JSON.stringify(c.views || []).includes('"custom:nimbus-tabs-card"')) own = "/" + d.url_path;
          }
          if (own) go(path, own); else go("");
        });
        return true;
      },
      // Home Assistant fills in a text's live parts, once
      template: (template) => new Promise((done) => {
        let stop = null;
        const end = (text) => { done(text); if (stop) stop(); else setTimeout(() => stop && stop(), 2000); };
        card._hass.connection.subscribeMessage((m) => { if (m && typeof m.result === "string") end(m.result); else if (m && m.error) end(""); }, { type: "render_template", template })
          .then((u) => { stop = u; }, () => done(""));
      }),
    };
    frame.src = (this._config.page || nimbusLightstreamPage()) + (this._config.tab ? "#" + this._config.tab : "");
    this._frame = frame;
    this.shadowRoot.append(frame);
  }
}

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

nimbusRegisterCard("nimbus-lightstream-card", NimbusLightstreamCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "nimbus-lightstream-card",
  name: "Nimbus Lightstream",
  description: "The whole of Nimbus on one full-screen page. Best alone on a dashboard, in a panel view.",
});
