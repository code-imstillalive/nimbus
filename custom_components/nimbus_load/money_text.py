"""Money on the Nimbus tabs in the home's own currency (nimbus #2872).

The tabs are written with `$` and `¢`. For a home whose currency is a dollar
they stay exactly as written; for any other, the signs are replaced when the
tab is made. HA-import-free, like solver_tab.py: the caller passes Home
Assistant's currency code.
"""

from __future__ import annotations

import re
from typing import Any

#: code -> (sign before an amount, name of its hundredth). A currency not listed
#: is shown by its code, and its hundredth as `¢`.
_SIGNS = {
    "EUR": ("€", "ct"),
    "GBP": ("£", "p"),
    "JPY": ("¥", "¢"),
    "INR": ("₹", "p"),
    "CHF": ("CHF ", "Rp"),
    "SEK": ("kr ", "öre"),
    "NOK": ("kr ", "øre"),
    "DKK": ("kr ", "øre"),
    "ISK": ("kr ", "¢"),
    "PLN": ("zł ", "gr"),
    "CZK": ("Kč ", "hal"),
    "HUF": ("Ft ", "¢"),
    "RON": ("lei ", "bani"),
    "BRL": ("R$", "¢"),
    "ZAR": ("R", "c"),
}
_DOLLARS = frozenset(
    {
        "USD",
        "AUD",
        "NZD",
        "CAD",
        "SGD",
        "HKD",
        "TWD",
        "FJD",
        "BBD",
        "BMD",
        "BSD",
        "BZD",
        "GYD",
        "JMD",
        "KYD",
        "LRD",
        "NAD",
        "SBD",
        "SRD",
        "TTD",
        "XCD",
        "CLP",
        "COP",
        "MXN",
        "ARS",
        "UYU",
    }
)

# A `$` that isn't money: a placeholder `${@key}`, a card-mod selector or a
# regular expression ending (`_forecast$`), and three Australian market figures
# the Help tab quotes.
_MAJOR = re.compile(r"(?<!_forecast)\$(?!\{@)(?!23\.20|5,000/MWh|5/kWh\. )")
_MINOR = re.compile(r"¢|\bc(?=/kWh)")
_WORD = re.compile(r"\bdollars\b")


def placeholders(hass: Any) -> dict[str, str]:
    """`{money}` and `{cent}` in the setup forms' texts (strings.json)."""
    currency = getattr(getattr(hass, "config", None), "currency", None)
    return {
        "money": localise("$/", currency).removesuffix("/"),
        "cent": localise("c/kWh", currency).removesuffix("/kWh"),
    }


def localise(text: str, currency: str | None) -> str:
    """`text` with its dollar and cent signs in `currency`."""
    code = str(currency or "").strip().upper()
    if not code or code in _DOLLARS:
        return text
    major, minor = _SIGNS.get(code, (f"{code} ", "¢"))

    def before(match: re.Match[str]) -> str:
        return match.string[match.start() - 1] if match.start() else ""

    def sign(match: re.Match[str]) -> str:
        # The space of "kr 2.50" belongs before an amount only: "kr/kWh".
        after = match.string[match.end() : match.end() + 1]
        said = major if after.isdigit() or after in ("{", "'") else major.strip()
        return f" {said}" if before(match).isalpha() and said[0].isalpha() else said

    def hundredth(match: re.Match[str]) -> str:
        return f" {minor}" if before(match).isalpha() and minor != "¢" else minor

    return _MINOR.sub(hundredth, _WORD.sub(code, _MAJOR.sub(sign, text)))
