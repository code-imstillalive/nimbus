"""What a home outside Australia is not shown: P2P and AEMO (nimbus #2872).

One rule for the Solver tab, the setup forms and what they leave out, so the
three never disagree. Something in use is always shown, and so is everything
when Home Assistant has no country set.
"""

from __future__ import annotations

from typing import Any

try:
    from .const import (
        CONF_SITE_POSTCODE,
        CONF_SOLVER_AEMO_FORECAST_SENSOR,
        CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
        CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
        CONF_SOLVER_P2P_BLOCK_1_RATE_KW,
        CONF_SOLVER_P2P_BLOCK_2_RATE_KW,
        CONF_SOLVER_P2P_BLOCK_3_RATE_KW,
        CONF_SOLVER_P2P_BONUS_PRICE,
        CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
        CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
        CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
        CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
        CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
        DOMAIN,
    )
except ImportError:  # pragma: no cover - loaded as a top-level module in tests
    from const import (  # type: ignore[no-redef]
        CONF_SITE_POSTCODE,
        CONF_SOLVER_AEMO_FORECAST_SENSOR,
        CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
        CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
        CONF_SOLVER_P2P_BLOCK_1_RATE_KW,
        CONF_SOLVER_P2P_BLOCK_2_RATE_KW,
        CONF_SOLVER_P2P_BLOCK_3_RATE_KW,
        CONF_SOLVER_P2P_BONUS_PRICE,
        CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
        CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
        CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
        CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
        CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
        DOMAIN,
    )

#: The settings of each, as the setup forms name them.
FIELDS: dict[str, frozenset[str]] = {
    "p2p": frozenset(
        {
            CONF_SOLVER_P2P_SETTLEMENT_HISTORY_SENSOR,
            CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR,
            CONF_SOLVER_P2P_MATCHED_RATE_FORECAST_SENSOR_2,
        }
    ),
    "aemo": frozenset(
        {
            CONF_SOLVER_AEMO_FORECAST_SENSOR,
            CONF_SOLVER_REGIONAL_SPOT_FORECAST_SENSOR,
            CONF_SOLVER_REGIONAL_SPOT_CURRENT_PRICE_SENSOR,
            CONF_SOLVER_LOSS_FACTOR_TNI_SENSOR,
            CONF_SOLVER_LOSS_FACTOR_DLF_CODE_SENSOR,
            CONF_SITE_POSTCODE,
        }
    ),
}
#: The live P2P numbers: above 0, P2P is in use.
_P2P_NUMBERS = (
    CONF_SOLVER_P2P_BLOCK_1_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_2_RATE_KW,
    CONF_SOLVER_P2P_BLOCK_3_RATE_KW,
    CONF_SOLVER_P2P_BONUS_PRICE,
)


def unused_abroad(hass: Any, entry: Any) -> set[str]:
    """ "p2p" and "aemo", each where the home is outside Australia and doesn't
    use it."""
    country = getattr(getattr(hass, "config", None), "country", None)
    if not isinstance(country, str) or country.upper() in ("", "AU"):
        return set()
    from homeassistant.helpers import entity_registry as er

    options = entry.options
    registry = er.async_get(hass)

    def number(key: str) -> float:
        # The live entity, and the setting it starts from where that is unread.
        entity_id = registry.async_get_entity_id(
            "number", DOMAIN, f"{entry.entry_id}_{key}"
        )
        state = hass.states.get(entity_id) if entity_id else None
        for value in (getattr(state, "state", None), options.get(key)):
            try:
                return float(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        return 0.0

    hidden = {what for what, keys in FIELDS.items() if not any(map(options.get, keys))}
    if any(number(key) > 0 for key in _P2P_NUMBERS):
        hidden.discard("p2p")
    # An AEMO sensor in another field, for example as the home's own price.
    if any("aemo" in str(value).lower() for value in options.values() if value):
        hidden.discard("aemo")
    return hidden
