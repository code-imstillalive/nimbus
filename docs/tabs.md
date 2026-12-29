# Dashboard tabs

There are two ways to have these tabs. The
[self-updating dashboard](dashboards.md#self-updating-tabs) (**Settings →
Dashboards → + Add Dashboard → Nimbus**) takes them from the installed release
each time it opens. Tabs you [paste in](dashboards.md) are yours to arrange: Nimbus
never changes them, and **Help → Check for updates** adds a changed tab beside
yours.

| Tab | What it shows | What it needs before it is not blank |
|---|---|---|
| **Forecaster** | Your load forecast against what really happened, with its confidence band. | A whole-house Power Signal (and optionally Loads). The charts come with Nimbus. |
| **Solver** | The plan: money, battery, prices, the day-by-day summary, and every setting with its live value. | Solver settings (screens 1-3) and your real battery and grid numbers. |
| **Topology** | A diagram of your switchboard, inverters, PV strings, batteries and loads. | Power Sources, PV strings and battery towers added on the integration page. |
| **Control Panel** | What the battery is doing now and next, with the plan's reasons. | Solver settings. |
| **Regret** | Yesterday scored against perfect hindsight: EPR, regret and where they came from. | One full day of real load, solar and battery data. Scored each morning. |
| **Help** | Setup steps with a live tick for each, where everything is, every setting with its formula, a glossary and what's new. | Nothing. |

!!! tip "The Help tab"
    Inside Home Assistant, the **Help** tab is the most complete reference for
    your own install. Its ticks show which steps are done, and it lists every
    Solver-tab setting with its location and formula.
    Under **Start here** it also lists the basic inputs live (State of
    Charge, prices, solar forecast, battery capacity and limits, grid import):
    ✅ when set, ⬜ with "not set" or "placeholder 0.1" when not
    ([#1800](https://github.com/code-imstillalive/nimbus/issues/1800)).

On the **Solver** tab, the Whole Plan table's P2P column shows the matched P2P
rate in gold with the matched share beside it (for example **20.1 · 31%**) in
every period with P2P matched, also when spot pays more; **0** where none is
matched ([#2540](https://github.com/code-imstillalive/nimbus/pull/2540)).

Money is shown in the currency set in Home Assistant (Settings → System → General): `$`
and `¢`, `€` and `ct`, `£` and `p`, and so on.

**Outside Australia** the Solver tab leaves out what only an Australian home can use:
the two P2P cards, figures and column, and the AEMO and P5MIN settings. It goes by the
country set in Home Assistant (Settings → System → General); with none set, everything
is shown. Anything you do use stays: set a P2P block, a bonus price or a P2P or AEMO
sensor (the entities are on the Nimbus device page), then **Help → Check for updates**
gives you the tab with it.
The Control Panel card, the setup forms and the Help tab leave the same things out.

More on each card, and how to build your own dashboard instead:
[Dashboards and cards](dashboards.md). Every setting, field by field:
[Every setting](configuration-reference.md).
