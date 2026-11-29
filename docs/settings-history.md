# Settings history

Nimbus keeps a dated record of every change to its settings: the Solver tab, the hub
options, and each part's settings (a load, a battery participant, and so on), including
parts added, removed or renamed (#2656).

## Where to see it

- **The latest changes:** the `settings_changes` attribute of `sensor.nimbus_status`
  (the last 10, newest last). It is not kept in the recorder.
- **All of it:** **Download diagnostics** on the Nimbus integration page, under
  `entry.settings_history` (up to 500 changes, newest last).

Each line says when (UTC), which part (`hub` for the hub's own options and the Solver
tab, otherwise the part's name), the setting's key, and its old and new value. A
long value is shortened to 200 characters.

## How it works

Two paths, so nothing is missed:

- **The Solver tab** (its numbers, selects, switches and times) saves each value to its
  own store without a reload. Each save writes one line the moment the value changes,
  with the part shown as `Solver tab`.
- **Everything else** (the hub's options and each part's settings) makes Nimbus reload.
  At each start Nimbus compares those settings with the copy it saved last time, writes
  one line per difference, and saves the new copy, so a change made while Home Assistant
  was stopped is caught too. The very first start only saves the copy.

## What it does not record

- **Who made the change.** Home Assistant does not pass that to the reload.
- **Why.** Keep the reason in your own notes, next to the dated line.
