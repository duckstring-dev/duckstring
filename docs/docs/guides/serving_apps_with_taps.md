---
title: Refreshing on Use with Taps
description: Give an app its own access to a Pond, and keep the Pond fresh while the app is in use.
---

# Refreshing on Use with Taps

A dashboard or internal app usually reads one Outlet. A recurring Refresh keeps that Outlet fresh on a schedule whether or not anyone is looking, and refreshing from the app instead spreads freshness policy through app code and gives every app a key that can refresh anything.

A **Tap** is an access point on a Pond for one app. It has its own key, and a policy for how fresh the data should be. A query through the Tap sends the Pond a Refresh when the data is older than the policy allows, so the pipeline keeps up while the app is in use and goes quiet when it isn't. Queries with any other key, including the web UI's and the CLI's, never send a Refresh.

This guide is for an app that runs somewhere else and queries the Catchment. An app the Catchment serves itself, an [App](building_apps.md), can have a Tap too, without a key (see [Keeping it fresh](building_apps.md#keeping-it-fresh)).

## Adding a Tap

Add a Tap to the Pond the app reads, usually an Outlet:

```bash
duckstring refresh tap add reports --name dashboard --fresh-within 5m
```

```
Tap 'dashboard' added on 'reports@1'.
Key for Tap 'dashboard' on 'reports@1'. Copy this key now - it will only be shown once.
  tap_3vQ0mJp...
```

In the web UI, select the Pond and choose **Taps (Refresh on Request)** at the foot of its Refresh section:

<figure class="ds-figure">
  <img src="/img/docs/tap-add.webp" alt="The add-Tap dialog with the name dashboard and Fresh within 5 minutes" width="420" height="176" />
  <figcaption>Adding a Tap in the web UI.</figcaption>
</figure>

<figure class="ds-figure">
  <img src="/img/docs/tap-key.webp" alt="The new Tap's key, shown once with a Copy button" width="420" height="170" />
  <figcaption>The key is shown once.</figcaption>
</figure>

The Catchment keeps only a hash of the key. Store it where the app keeps its other credentials. If it's lost or leaks, `duckstring refresh tap rotate reports dashboard` prints a new key and the old one stops working at once.

The key reads the tables its Pond exposes to read-only users, like a read-level key (see [What read-only users see](querying.md#what-read-only-users-see)). The demo's `reports` exposes `monthly_summary` in its `pond.toml`.

A Tap belongs to one major version of the Pond, the highest deployed unless you pass `--major`. Removing that major version removes its Taps.

## Choosing how fresh

`--fresh-within` is required: choose the oldest data the app can show. A query through a Tap sends a Refresh if the Pond's data is at least `--fresh-within` old (or, when a Refresh is already waiting on the Pond, if that newest request is at least `--fresh-within` old). This is the clock a recurring `--every` Refresh uses (see [Scheduling](scheduling.md#every-day-or-every-n)), checked when a query arrives instead of on a timer:

- `--fresh-within 1d` refreshes the Pond at most once a day while the app is in use, and not at all while it isn't.
- The Refresh asks for data no older than `--fresh-within`, so it stops at any Pond upstream that is already that fresh. An app on a small Pond that reads from a pipeline refreshed daily, with `--fresh-within 1d`, runs only that small Pond, on the pipeline's latest data.
- Any other refresh of the Pond counts, whether manual, recurring or from a Sink, so a Tap never adds a run that something else already covered.
- `--fresh-within 0` refreshes on every query, back to the pipeline's Inlets, since nothing upstream is ever that fresh. A request already waiting for the Pond to start a run covers the queries after it, and the pacing described in [Orchestration](../concepts/orchestration.md#throttling-to-the-bottleneck) applies as for any frequent Refresh, so a busy app can't make the pipeline run faster than its slowest step allows. While the app is in use, that is a [continuous Refresh](scheduling.md#as-fresh-as-possible).

A query is always answered at once from the data already published, and the Refresh it sends lands for the queries after it. While queries keep coming, the data an app sees is never older than `--fresh-within` plus the pipeline's run time.

<figure class="ds-figure">
  <video autoplay loop muted playsinline poster="/img/docs/tap-refresh.poster.webp" aria-label="An idle Catchment pipeline with a Tap on reports receives a query over /api/query, returns immediately with published data, refreshes the pipeline upstream and downstream, and returns to idle">
    <source src="/img/docs/tap-refresh.webm" type="video/webm" />
    <source src="/img/docs/tap-refresh.mp4" type="video/mp4" />
  </video>
  <figcaption>A query through the <code>dashboard</code> Tap returns immediately from published data and wakes the idle pipeline behind it. Once fresh, every Pond settles back to idle.</figcaption>
</figure>

## Checking freshness

An app can ask how current its data is, for example to show "data as of 06:02" or to reload once a refresh it caused has landed:

```bash
curl -H "Authorization: Bearer $DASHBOARD_KEY" http://catchment.internal:7474/api/ponds/reports/freshness
```

```json
{
  "pond": "reports",
  "major": 1,
  "freshness": "2026-10-17T06:02:11+00:00",
  "changed": "2026-10-17T06:02:11+00:00",
  "refreshing": false,
  "tables": {"monthly_summary": "2026-10-17T06:02:11+00:00"}
}
```

`freshness` is the point in time the Pond's data reflects, and `changed` is when its output last changed (a run that found nothing new advances only `freshness`). `refreshing` is true while a refresh is under way. Each table shows when it last changed. Asking doesn't send a Refresh. In Python, `Catchment.freshness()` returns the same.

## Connecting the app

The key works on every way into the Catchment's data. It implies the Pond, so the app needn't name it, and tables can be referred to by bare name as well as by schema (`reports.monthly_summary` or `reports_v1.monthly_summary`).

Over HTTP, send the key as a bearer token to `/api/query`:

```bash
curl -X POST -H "Authorization: Bearer $DASHBOARD_KEY" -H "content-type: application/json" \
  -d '{"sql": "SELECT * FROM monthly_summary ORDER BY year, month"}' \
  http://catchment.internal:7474/api/query
```

From Python, the [`Catchment`](../reference/python/catchment.md) client takes it as `api_key`:

```python
from duckstring import Catchment

c = Catchment("http://catchment.internal:7474", api_key=DASHBOARD_KEY)
df = c.query("SELECT * FROM monthly_summary WHERE year = 2026").df()
```

Over the Postgres wire protocol, use the key as the password (see [From a BI tool or SQL client](querying.md#from-a-bi-tool-or-sql-client) for enabling it):

```bash
psql "host=catchment.internal port=5433 user=dashboard dbname=duckstring password=$DASHBOARD_KEY"
```

A Catchment without keys never asks a Postgres client for a password, so there a connection can't be recognised as a Tap's. Use HTTP or Arrow Flight with such a Catchment, or give it keys (see [Running on a Server](running_on_a_server.md)). Over Arrow Flight, send the key as the bearer token, as in the [Querying](querying.md#from-a-bi-tool-or-sql-client) example.

The key can do nothing except query its Tap: every other route refuses it.

## Watching and removing Taps

```bash
duckstring refresh tap ls reports
```

```
 Name       Fresh within  Last query  Queries  Refreshes
 dashboard  5m            2m ago      214      9
```

The Queries and Refreshes columns show how often the app reads and how often it actually caused a run. The same counts are on `/metrics` as `duckstring_tap_queries_total` and `duckstring_tap_refreshes_total`, and the web UI lists a Pond's Taps at the foot of its Refresh section, where clicking one shows these details:

<figure class="ds-figure">
  <img src="/img/docs/tap-detail.webp" alt="The dashboard Tap's details: fresh within 5 minutes, its last query, 14 queries and 0 refreshes, with Rotate and Delete" width="420" height="186" />
  <figcaption>A Tap's details in the web UI. Here a continuous Refresh keeps the Pond fresh, so the app's queries haven't needed to refresh it.</figcaption>
</figure>

Remove a Tap when the app no longer needs it:

```bash
duckstring refresh tap rm reports dashboard
```

Its key stops working at once, and runs it already caused finish. `duckstring control sleep` removes a Pond's recurring Refreshes but leaves its Taps, so the next query refreshes the Pond again.
