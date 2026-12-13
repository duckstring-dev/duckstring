---
title: duckstring refresh
description: Refresh a Pond now, at intervals, at set times, continuously, or when it's queried.
sidebar_label: refresh
---

# duckstring refresh

Commands that ask for a Pond's data to be refreshed: now, on a recurring basis, or whenever an app queries it through a Tap. See [Orchestration](../../concepts/orchestration.md#refreshes) for how a Refresh behaves. Refreshes are meant to be placed on Outlets, though any deployed Pond accepts them.

Every command takes `-c` / `--catchment`, `-m` / `--major` and `-v` / `--version`; see [CLI Overview](index.md#choosing-a-major-version).

## `refresh now`

```bash
duckstring refresh now POND [--fresh-within DURATION] [--silent | --watch | --wait [--timeout D] | --view]
duckstring refresh now POND --hydrate [--from CATCHMENT] [--as-at TIME] [TARGET]
duckstring refresh now POND --rewind [TARGET]
duckstring refresh now POND TARGET    # --next-change | --next-run | --most-recent | --to TIME
```

Asks for data at least as fresh as the moment the command runs. Every Pond upstream that is older runs (an optional Source only if it has never run), and the result flows down to `POND`. Requests that arrive faster than the pipeline can serve them are paced to its slowest step. In a terminal it opens the live status view until the Pond settles; without one, or with `--wait`, it waits until `POND` is that fresh and exits 0 if every Run succeeded. See [Following a request](index.md#following-a-request).

| Option | Default | Description |
|---|---|---|
| `--fresh-within`, `-f` | none | Ask for data no older than this [duration](../formats.md#durations) instead. Only the Ponds older than it run: the request stops at any Pond upstream that is already that fresh. |

### Puddles

On a Catchment where a Pond reads [Puddles](pond.md#puddle-deploy) in place of some of its Sources, a Refresh at now that reaches one is refused: a Puddle stands for a point in production's history, and production may not have reached now. Run from the Puddles' baseline, then move them through their history:

| Option | Description |
|---|---|
| `--rewind` | Go back to the baseline: every Pond the Refresh reaches on this Catchment, `POND` and those upstream of it, is reset (registry, published data and Run history) and runs from each Puddle's baseline, with anything its steps wrote dropped. This is also the first Run after a Puddle is deployed. |
| `--hydrate` | Build each Puddle reached again with the definitions it was deployed with, as of `--as-at` (default now), then reset the Ponds and run from the new baseline as `--rewind` does. |
| `--as-at` | With `--hydrate`: the baseline as of this time (ISO 8601). |
| `--from` | With `--hydrate`: read this registered Catchment instead of the one the Puddles read, and store its address and credentials here. Use it to store new credentials. A Puddle built from its definitions alone is left reading none. |
| `--next-change` | Move the Puddles to the first change after the Pond's last Run, and refresh at it. |
| `--next-run` | Move them to the Pond's own next Run in production (it must be deployed there). |
| `--most-recent` | Move them as far forward as every Puddle can reach. |
| `--to` | Move them to this freshness (ISO 8601). |

Each Puddle moves to its earliest point that reaches the target, and is read as it stood when the last of them got there, as `pond run --incremental` does locally. A live Puddle's points are production's; a copied Puddle's are the history it was copied with. A copied Puddle with [`@puddle.step`](../python/decorators.md#puddlestep) definitions runs them past the end of its history, stamped at the target. A target that can't be reached is refused, naming the Puddle. A target given with `--hydrate` or `--rewind` is sent once the baseline Run has finished.

## `refresh add`

```bash
duckstring refresh add POND --every PERIOD [--start TIME [--on DAYS] [--until TIME]] [--name NAME] [--silent] [--view]
duckstring refresh add POND --continuous [--name NAME] [--silent] [--view]
```

Adds a recurring Refresh, which repeats the request:

- **Every** (`--every` alone): asks once `PERIOD` has passed since the later of the last request and the last refresh of the data, so any other refresh restarts the count. `duckstring refresh add reports --every 1d` refreshes `reports` daily, and the data is at most a day plus the pipeline's run time old.
- **At set times** (`--every` with `--start`): asks at each time on the grid `START + k × PERIOD`, whatever else refreshes the Pond. A Catchment that was down through some of them asks once, for the latest, when it returns.
- **Continuous** (`--continuous`, or `--every 0s`): asks whenever the Pond can take more, paced to the pipeline's slowest step.

A Pond can have any number of scheduled Refreshes and one `--every` or continuous Refresh. Adding another `--every` or continuous Refresh replaces it; adding one with an existing name replaces that one. In a terminal it opens the live status view (a recurring Refresh keeps it open until `Ctrl+C`) unless `--silent`; without one it prints the Refresh's name and exits, unless `--view`.

| Option | Default | Description |
|---|---|---|
| `--every`, `-e` | required unless `--continuous` | The period, a [duration](../formats.md#durations) such as `30s`, `30m`, `12h`, `1d` or `1h30m`. |
| `--continuous` | | As fresh as the pipeline allows. The same as `--every 0s`. |
| `--start`, `-s` | none | Pin the Refresh to a schedule from this time: ISO 8601, or `HH:MM` for today in UTC. Needs a period. |
| `--on`, `-o` | every day | With `--start`: only on these weekdays, such as `MON,TUE,WED,THU,FRI`. |
| `--until`, `-u` | none | With `--start`: when the schedule ends, in ISO 8601. |
| `--name`, `-n` | described from the options | A name, unique on this Pond, such as `Daily at 06:00`, `Weekdays at 06:00`, `Every 30 min` or `Continuous`. |

```bash
duckstring refresh add reports --every 1d --start 06:00 --on MON,TUE,WED,THU,FRI
```

## `refresh ls`

```bash
duckstring refresh ls POND [--json]
```

Lists the Pond's recurring Refreshes, scheduled first, with their details and when each next asks. `--json` prints them as JSON.

## `refresh rm`

```bash
duckstring refresh rm POND NAME
```

Removes a recurring Refresh by name. Runs already in progress finish. `duckstring control sleep` removes them all and clears outstanding demand.


## `refresh tap`

A Tap refreshes a Pond whenever an app queries it. It has its own key, which reads the Pond's exposed tables, and a freshness policy: a query through the Tap sends the Pond a Refresh, for data no older than `--fresh-within`, when the newest waiting request on the Pond (or, if none is waiting, the Pond's freshness) is at least that old. Queries with any other key never send one. See [Refreshing on Use with Taps](../../guides/serving_apps_with_taps.md).

A Tap belongs to one major version of its Pond. Taps are Catchment configuration and survive redeploys; removing the major version removes them. Managing Taps needs a full-access key.

A Tap on an App has no key. Every request the Catchment forwards to the App's process counts as a query, and so does every message from a browser on a WebSocket, at most once a second.

### `refresh tap add`

```bash
duckstring refresh tap add POND --name NAME --fresh-within DURATION
```

Adds a Tap and prints its key. The key is shown once; only a hash of it is kept. A Tap on an App has no key to print.

| Option | Default | Description |
|---|---|---|
| `--name`, `-n` | required | The Tap's name: letters, digits, `.`, `_` and `-`, up to 64 characters. |
| `--fresh-within`, `-f` | required | Send a Refresh on a query when the newest request on the Pond, or the data, is at least this old. The Refresh asks for data no older than this, so Ponds upstream that are already that fresh don't run. `0` refreshes on every query, except while a request is already waiting for the Pond to start a run, so a busy app keeps the pipeline running continuously. |

Durations combine units: `30s`, `5m`, `1h30m`, `1d`.

### `refresh tap ls`

```bash
duckstring refresh tap ls POND
```

Lists the Pond's Taps with their policy, when each was last queried, and how many queries and Refreshes each has had. Keys are never shown.

### `refresh tap rotate`

```bash
duckstring refresh tap rotate POND NAME
```

Prints a new key for the Tap. The old key stops working at once. A Tap on an App has no key, so it can't be rotated.

### `refresh tap rm`

```bash
duckstring refresh tap rm POND NAME
```

Removes the Tap. Its key stops working at once, and runs it already caused finish.
