"""Frontend asset registration -- bundle this project's Lovelace card
resources with the integration itself, so a fresh HACS install gets every
card wired up automatically with no `www/` file copy and no manual
Settings -> Dashboards -> Resources step (issue #79).

Two responsibilities, done at integration setup, once per card:

1. Serve the card's own JS file over HTTP at a stable, integration-owned
   URL (`/nimbus_load/<filename>`), so it's reachable by the browser
   without living under the user's `www/` folder.
2. Register that URL as an "extra JS module" via
   homeassistant.components.frontend.add_extra_js_url() -- HA's own
   documented mechanism for an integration to inject frontend JS. The
   HA frontend loads every URL in this set at startup, so any dashboard
   (storage-mode or YAML-mode) resolves `type: custom:<card-type>` the
   moment the user drops it in.
   Deliberately NOT the `hass.data["lovelace"].resources` collection --
   that path mutates user-managed Lovelace storage, depends on Lovelace-
   internal data shape, and skips YAML-mode installs; add_extra_js_url
   avoids all three.

Both steps are idempotent -- running through this again on a reload (or
on every subsequent HA startup) does nothing observable: each static
path is guarded by its own flag, and add_extra_js_url stores URLs in a
frozenset. A new nimbus release bumps every URL's `?v=` cache-buster, so
browsers pick up the newer file on the next dashboard load.

Kept deliberately narrow: this module owns ONLY the frontend-asset side
of the integration. Nothing about coordinators, forecasting, or the
solver runs through here -- those all continue to live where they
already do (coordinator.py, ml/, solver/, solver_runtime.py).

2026-09-06 (nimbus issue #364, Mark Purcell): generalized from a single
hardcoded topology-card registration into a small table of (filename,
card type) pairs, to also ship nimbus-dispatch-card-v4.js ("Control
Panel") and nimbus-regret-card.js ("Regret") -- the same real dashboard
views a household already runs, now installable by anyone via HACS
instead of a hand-copied `www/` file. The dispatch card's own household-
specific entity_ids (battery/grid/solar/mode/armed sensors, previously
hardcoded) are resolved from the card's own YAML `config:` block instead
-- see that file's own setConfig() and docs/dashboards.md.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import NamedTuple

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_FRONTEND_DIR = Path(__file__).parent / "frontend"


class _CardAsset(NamedTuple):
    filename: str
    card_type: str


# Every Lovelace card resource this integration ships. Adding a new card
# here is the entire "ship a new dashboard view with nimbus" step -- no
# other wiring needed (see async_register_frontend() below).
_CARDS: tuple[_CardAsset, ...] = (
    # nimbus issue #519: renamed from switchboard-topology-card.js /
    # "switchboard-topology-card" -- the old type had neither "nimbus" in
    # its name nor its picker name, so a user searching the card picker
    # for "nimbus" (having already found the other two cards that way)
    # concluded this one wasn't deployed. The old custom-element tag is
    # kept registered as an alias inside the JS file itself, so an
    # existing dashboard's `type: custom:switchboard-topology-card` keeps
    # rendering -- only the served filename and the card-picker identity
    # change here.
    _CardAsset("nimbus-topology-card.js", "nimbus-topology-card"),
    _CardAsset("nimbus-dispatch-card-v4.js", "nimbus-dispatch-card-v4"),
    _CardAsset("nimbus-regret-card.js", "nimbus-regret-card"),
    # nimbus issue #1529: the Forecaster's own chart. Until this, every
    # shipped card was Solver-side and a household could see its
    # forecasts only as raw sensor attributes.
    _CardAsset("nimbus-forecast-card.js", "nimbus-forecast-card"),
    # Household, 3 Nov 2026: "Nimbus tabs" -- adds a release's updated tabs
    # beside the household's own, from the browser on their click (Nimbus
    # itself writes no dashboard; see the card's header).
    _CardAsset("nimbus-tabs-card.js", "nimbus-tabs-card"),
    # Household, 3 Nov 2026: the Power Flow tab -- a live animated flow
    # through the site Nimbus is set up with, beside the Control Panel's
    # own forecast table.
    _CardAsset("nimbus-flow-card.js", "nimbus-flow-card"),
    # Nimbus's own solar forecast (sensor.nimbus_solar_forecast) on one phone-friendly card.
    _CardAsset("nimbus-solar-card.js", "nimbus-solar-card"),
    # Household, 10 Dec 2026: Nimbus's own chart card, drawn with ECharts, in
    # place of apexcharts-card (HACS) on the Forecaster and Solver tabs.
    _CardAsset("nimbus-chart-card.js", "nimbus-chart-card"),
    # Household, 27 Dec 2026: Nimbus in two modes, Standard and Lightstream.
    # This card opens the Lightstream page (frontend/lightstream/) in a frame.
    _CardAsset("nimbus-lightstream-card.js", "nimbus-lightstream-card"),
    # Household, 27 Dec 2026: last night's plan against what happened, and
    # what the learned prices are worth here, with their switch.
    _CardAsset("nimbus-scorecard-card.js", "nimbus-scorecard-card"),
)

# Served beside the cards but not loaded at startup: the chart card loads
# ECharts (Apache-2.0, ~1.1 MB) itself, the first time a chart is shown.
_LIBRARIES: tuple[str, ...] = ("echarts.min.js",)

# The Lightstream page with its own fonts and 3D library, so it needs nothing
# from the internet. Served whole; only its card is loaded at startup.
_LIGHTSTREAM = "lightstream"


def _file_digest(path: Path) -> str:
    """The first 8 hex digits of the file's SHA-256, for the cache-buster."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _card_digest(filename: str) -> str:
    """A card's digest. The Lightstream card's covers its page and every card
    the page asks for data, since its version is theirs as well."""
    if filename != "nimbus-lightstream-card.js":
        return _file_digest(_FRONTEND_DIR / filename)
    page = [p for p in (_FRONTEND_DIR / _LIGHTSTREAM).rglob("*") if p.is_file()]
    digests = [_file_digest(p) for p in sorted([*page, *_FRONTEND_DIR.glob("*.js")])]
    return hashlib.sha256("".join(digests).encode()).hexdigest()[:8]


async def async_register_frontend(hass: HomeAssistant, version: str) -> None:
    """Serve every shipped card's JS and register each as an extra JS module.

    Called once per HA lifetime from async_setup_entry -- guarded per-card
    so a reload or a second config entry (there is only ever one hub, but
    the guard is cheap and correct) doesn't re-register the same static
    path. add_extra_js_url is safely idempotent on its own via frozenset
    dedup; called unconditionally so a version-bump refreshes the cache-
    buster on every card.
    """
    # Deferred imports -- same reasoning as sensor.py's own deferred
    # `from . import solver_writer` (see that file's own comment) and
    # this module's own earlier StaticPathConfig fix (55e250c0): a
    # module-level import here drags homeassistant.components.http /
    # homeassistant.components.frontend into every test that imports
    # anything from custom_components.nimbus_load (nearly all of them
    # via __init__.py), and tests/_ha_stubs.py has no stub for either
    # -- confirmed live before that fix, this broke the whole local
    # suite at collection time.
    from homeassistant.components.frontend import add_extra_js_url
    from homeassistant.components.http import StaticPathConfig

    for lib in _LIBRARIES:
        lib_flag = f"{DOMAIN}_frontend_registered_{lib}"
        lib_path = _FRONTEND_DIR / lib
        if hass.data.get(lib_flag) or not lib_path.is_file():
            continue
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    url_path=f"/{DOMAIN}/{lib}", path=str(lib_path), cache_headers=True
                )
            ]
        )
        hass.data[lib_flag] = True

    page_flag = f"{DOMAIN}_frontend_registered_{_LIGHTSTREAM}"
    page_dir = _FRONTEND_DIR / _LIGHTSTREAM
    if not hass.data.get(page_flag) and page_dir.is_dir():
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    url_path=f"/{DOMAIN}/{_LIGHTSTREAM}",
                    path=str(page_dir),
                    cache_headers=False,
                )
            ]
        )
        hass.data[page_flag] = True

    for card in _CARDS:
        url_path = f"/{DOMAIN}/{card.filename}"
        registered_flag = f"{DOMAIN}_frontend_registered_{card.filename}"

        # 1) Serve the static file. Guarded by a hass.data flag so a
        # reload doesn't try to re-register the same path (HA raises on
        # that).
        if not hass.data.get(registered_flag):
            card_path = _FRONTEND_DIR / card.filename
            if not card_path.is_file():
                _LOGGER.error(
                    "Nimbus: %s asset missing at %s -- the integration was "
                    "installed incompletely (HACS didn't copy the frontend/ "
                    "folder), skipping frontend registration for this card",
                    card.card_type,
                    card_path,
                )
                continue
            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(
                        url_path=url_path,
                        path=str(card_path),
                        cache_headers=False,
                    )
                ]
            )
            hass.data[registered_flag] = True
            _LOGGER.debug("Nimbus: serving %s from %s", url_path, card_path)

        # 2) Tell HA's frontend to load this URL as a JS module at
        # startup. Public, documented API (frontend.add_extra_js_url); a
        # synchronous call that mutates a frozenset in hass.data -- no
        # storage writes, no dependency on Lovelace's own data shape, and
        # works identically for storage-mode and YAML-mode Lovelace.
        # Household, 6 Nov 2026: a test build carries the release's version,
        # so a browser kept the old card; the file's own digest changes the
        # URL whenever the file does.
        digest = await hass.async_add_executor_job(_card_digest, card.filename)
        versioned_url = f"{url_path}?v={version}-{digest}"
        add_extra_js_url(hass, versioned_url)
        _LOGGER.info(
            "Nimbus: %s registered at %s -- available in every dashboard "
            "as `type: custom:%s`",
            card.card_type,
            versioned_url,
            card.card_type,
        )
