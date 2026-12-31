"""nimbus #2257: the live site import limit.

The plan keeps battery plus *forecast* load under the Solver's Grid Max
Import, but nothing compared the real meter at the moment the battery was
told what to do. On 4 Nov 2026 the reference household's supply (about
46 kW) tripped: a 30 kW grid charge, the EV charger (10.7 kW), hot water
and pool (5.5 kW), then a toaster. Mark Purcell, on #2257: the guard has to
read the live meter, because Nimbus neither commands nor forecasts every
load that can come on (Cottonwood's EV charger is driven elsewhere).

`allowed_charge_kw` is the most the battery may charge right now without
grid import passing the limit: what it is charging now (negative while it
discharges), plus the headroom the meter shows. Import only in this first slice (Mark: export is a
fast-follow once this is proven).

HA-import-free, like power_units.py, so it is tested directly.
"""

from __future__ import annotations

import math
from collections import deque


def limit_state(limit_kw: float | None, allowed_kw: float | None) -> str:
    """What the allowed-charge sensor says about itself (Mark Purcell,
    Forgejo #26): "off" when the Site Import Limit is 0, a feature switched
    off and not a fault; "on" with a number; "no reading" when the limit or a
    meter is missing while it should be on (the sensor then is unavailable)."""
    if limit_kw is not None and limit_kw <= 0:
        return "off"
    return "on" if allowed_kw is not None else "no reading"


def allowed_charge_kw(
    limit_kw: float | None,
    grid_kw: float | None,
    battery_kw: float | None,
    *,
    battery_positive_is_charge: bool,
    grid_positive_is_import: bool = True,
) -> float | None:
    """The battery's allowed charge power in kW, or None when it cannot be
    known: no limit set (0 = off), or a reading missing. Never a guessed 0.

    `grid_kw` and `battery_kw` are the meters' own readings in kW, in their
    own sign conventions, which the two flags describe."""
    if limit_kw is None or limit_kw <= 0 or grid_kw is None or battery_kw is None:
        return None
    importing = grid_kw if grid_positive_is_import else -grid_kw
    charging = battery_kw if battery_positive_is_charge else -battery_kw
    # `charging` is not clamped: a battery discharging now (negative) stops
    # supplying the house when it switches to charge, so that discharge counts
    # against the room too (Mark Purcell, #2258: discharging 10 kW at 20 kW
    # import against 44 allows 14, not 24).
    return max(0.0, charging + limit_kw - importing)


#: nimbus-issues #41: a grid reading and a battery reading count as a pair
#: when they were reported this close together, in seconds.
PAIR_SETTLED_S = 2.0
#: ... and with no house meter, a figure is published anyway once the readings
#: have gone this long without a settled pair (Mark Purcell, #41).
UNSETTLED_PUBLISH_S = 30.0
#: How long the last figure stands when a reading goes missing, in seconds: a
#: meter's own reload or a lost poll is over in less. After it there is no
#: number, as Forgejo #26 decided.
MISSING_HOLD_S = 120.0


#: Solar counted towards a charge (a tester, 31 Dec 2026): the lowest seen over
#: this many seconds ...
SOLAR_WINDOW_S = 300.0
#: ... and this share of it, so a cloud mostly takes away room not yet given.
SOLAR_SHARE = 0.5
#: With no new solar reading for this long, in seconds, none is counted, and the
#: window starts again.
SOLAR_STALE_S = 60.0


class SolarRoom:
    """The solar the allowance may count on, from readings as they come.

    The house-meter allowance left solar out, because a late solar reading
    could overstate the room (nimbus-issues #41). That held a battery to
    `limit - house` (30.2 kW, for a 36 kW charge under a 32 kW limit) as if all
    of it came from the grid, with 21 kW of solar there. Counting all the solar
    is unsafe when a cloud passes: replayed on six days of one site's readings,
    grid import went up to 7.6 kW over a 44 kW limit. With half the lowest of
    the last five minutes it went 1.5 kW over, for 45 s in all, and the grid
    meter's cut is still the backstop."""

    def __init__(self) -> None:
        # Readings that can still be the lowest: rising values, oldest first.
        self._lows: deque[tuple[float, float]] = deque()
        self._since: float | None = None
        self._last: float | None = None

    def kw(self, now: float, solar_kw: float | None) -> float:
        """Take a reading (None: nothing new) and give the kW to count."""
        if self._last is not None and now - self._last > SOLAR_STALE_S:
            self._lows.clear()
            self._since = self._last = None
        if solar_kw is not None:
            solar_kw = max(0.0, solar_kw)
            while self._lows and self._lows[-1][1] >= solar_kw:
                self._lows.pop()
            self._lows.append((now, solar_kw))
            self._last = now
            if self._since is None:
                self._since = now
        while len(self._lows) > 1 and self._lows[0][0] < now - SOLAR_WINDOW_S:
            self._lows.popleft()
        if self._since is None or now - self._since < SOLAR_WINDOW_S:
            return 0.0
        return SOLAR_SHARE * self._lows[0][1]


def allowance_kw(
    *,
    limit_kw: float | None,
    importing_kw: float | None,
    charging_kw: float | None,
    house_kw: float | None,
    outside_kw: float,
    previous: float | None,
    pair_gap_s: float | None,
    unsettled_for_s: float,
    solar_room_kw: float = 0.0,
) -> tuple[float | None, str]:
    """nimbus-issues #41: the allowance to publish (kW), and which way it was
    worked out.

    The grid meter and the battery's power sensor update at different moments
    (on the reference household's site the grid every 1 to 10 s, the battery
    every 10 to 20 s, while the Logger hands the charge between inverters), so
    `charging + limit - importing` from a fresh grid reading and a stale
    battery reading can read near 0 for a moment (21 Dec 11:31:40: grid 42.6
    kW, battery still at -14.8, so 1.4 kW, then 16.2 and 39.1). A dispatch
    that follows the allowance within seconds then cuts the charge for
    nothing, and chases the meter. Mark Purcell's design (#41, 22 Dec 2026):

    - **With a measured house load** (`house_kw`): `limit - house load - cars
      charging outside that meter (outside_kw) + steady solar (solar_room_kw,
      see `SolarRoom`)`. Nothing in it the battery moves. Cars on Automatic
      count as outside here: a wrong guess costs charge speed, not a trip.
    - **The live grid meter stays the backstop:** while import is over the
      limit, cut at once by the excess (`charging - excess`), whatever the
      house sum says.
    - **Without a house meter:** the grid-and-battery sum, but while import is
      at or under the limit it is published only from a settled pair of
      readings (reported within `PAIR_SETTLED_S`); otherwise the last value
      holds, until `UNSETTLED_PUBLISH_S` has gone by without a settled pair.

    Falls are published at once and rises in steps, as before
    (`stepped_allowed_kw`). None when the limit is off or a reading needed is
    missing; never a guessed 0."""
    if limit_kw is None or limit_kw <= 0 or importing_kw is None:
        return None, "no reading"
    over_kw = importing_kw - limit_kw
    if house_kw is not None:
        solar = max(0.0, solar_room_kw)
        value = max(0.0, limit_kw - house_kw - max(0.0, outside_kw) + solar)
        source = "house meter and solar" if solar > 0 else "house meter"
        if over_kw > 0 and charging_kw is not None:
            backstop = max(0.0, charging_kw - over_kw)
            if backstop < value:
                value, source = backstop, "grid meter over the limit"
        return stepped_allowed_kw(previous, value), source
    if charging_kw is None:
        return None, "no reading"
    value = max(0.0, charging_kw + limit_kw - importing_kw)
    if over_kw > 0:
        return round(value, 2), "grid meter over the limit"
    settled = pair_gap_s is not None and pair_gap_s <= PAIR_SETTLED_S
    if previous is None or settled or unsettled_for_s >= UNSETTLED_PUBLISH_S:
        return stepped_allowed_kw(previous, value), "grid and battery"
    return previous, "grid and battery (held: readings not yet paired)"


# A tester, 26 Nov 2026: the value changed on almost every meter tick and the
# dispatch woke on each change. A rise is published once it reaches this much
# (the dispatch acts only on a 0.5 kW move anyway); a fall is published at once,
# so the value never shows more headroom under the site limit than is real.
#
# 27 Dec 2026 (a tester: 2 million rows of this sensor in the database): the
# figure is rounded down to 0.1 kW and rises by 0.2 kW or more. It is still never
# above the real room. On one real day: 1,440 values instead of 3,380, at most
# 0.2 kW under it.
ALLOWED_CHARGE_STEP_KW = 0.2


def stepped_allowed_kw(
    previous: float | None, new: float | None, step: float = ALLOWED_CHARGE_STEP_KW
) -> float | None:
    """The allowance to publish (kW, rounded down to 0.1): any fall at once; a
    rise only once it reaches `step` above the last published figure. No reading
    publishes none, and a first reading is taken at once."""
    if new is None:
        return None
    # 1e-6: 12.3 * 10 is 122.99999999999999.
    value = math.floor(round(new, 2) * 10 + 1e-6) / 10
    if previous is None or value < previous:
        return value
    # 1e-9: 12.2 - 12.0 is 0.1999... in floating point, still a full step.
    if value - previous < step - 1e-9:
        return previous
    return value
