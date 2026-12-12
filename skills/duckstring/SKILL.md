---
name: duckstring
description: Build, test, deploy and run Duckstring pipelines on DuckDB with the duckstring CLI. Use when writing or changing a Pond (pond.toml, src/pond.py, SQL Ripples, Puddles), incremental append or merge tables and the Trickle builder, or an App served by a Catchment, and when deploying, refreshing, querying or debugging Ponds on a Catchment.
---

# Duckstring {{version}}

This skill matches Duckstring {{version}}. Check `duckstring --version` first. If it differs, use the skill
for that version (`https://github.com/duckstring-dev/duckstring/releases/download/v<version>/duckstring-skill-<version>.zip`),
since the API and CLI change between versions.

The `references/` folder is Duckstring's documentation for this version, and it is the source of truth.
Before writing code for a task, read the guide for it below. Read a parameter's reference entry, or a
command's `--help`, before relying on what you think it does. Don't design from Duckstring's source code:
it says how things work, not how to use them.

## The words

Read [Ponds](references/concepts/ponds.md), [Ripples](references/concepts/ripples.md) and
[Orchestration](references/concepts/orchestration.md) before building anything. In short:

- A **Pond** is a versioned project of transformations (`pond.toml` plus Python or SQL), deployed as a unit.
  Each step inside it is a **Ripple**.
- The Ponds a Pond reads are its **Sources**, declared with a version in `pond.toml`'s `[sources]`. An
  **Inlet** has no Sources and reads from outside; an **Outlet** is read by no other Pond.
- An **App** is an Outlet that serves a web app on top of its Sources.
- A **Catchment** is the server that holds deployed Ponds, runs them and keeps the catalog of their tables.
- A **Refresh** asks for fresh data, usually on an Outlet, and travels upstream. Nothing runs until something asks for its output.
- A **Trickle** is an incremental table: append or merge. See [Trickles](references/concepts/trickles.md).
- A **Puddle** is a local stand-in for a Source, for testing a Pond before deploying it.

## The working loop

1. **Decide the Ponds.** Each Pond is a deploy, a version and a Run to wait for. Read the guidance on Pond
   types in [Ponds](references/concepts/ponds.md) and on splitting a Pond's work in
   [Splitting work into Ripples](references/guides/writing_ripples.md#splitting-work-into-ripples).
2. **Scaffold** each Pond in its own empty directory with `duckstring pond init`
   ([Starting a Pond](references/guides/writing_ripples.md#starting-a-pond)). SQL-only work can be
   [SQL Ripples](references/guides/sql_ripples.md).
3. **Declare dependencies** in `pyproject.toml` with a `uv.lock` beside it, or none at all
   ([Python dependencies](references/guides/writing_ripples.md#python-dependencies)).
4. **Test locally** with Puddles and `duckstring pond run`
   ([Testing with Puddles](references/guides/testing_with_puddles.md)).
5. **Deploy** with `duckstring pond deploy -y -c NAME` ([`pond deploy`](references/reference/cli/pond.md#deploy)).
   Redeploying the version a line is running is refused: bump `version` in `pond.toml` for every change
   (an App is the exception).
6. **Refresh** the Outlet: `duckstring refresh now POND -c NAME`, then a recurring Refresh for the schedule
   the work needs ([Scheduling](references/guides/scheduling.md)).
7. **Check** the outcome: the exit code, `duckstring runs POND --ripples -c NAME` for errors, and
   `duckstring query POND.TABLE -c NAME` for the data
   ([`runs`](references/reference/cli/data.md#runs), [Querying](references/guides/querying.md)). For an App,
   `duckstring app logs APP -c NAME` ([`app`](references/reference/cli/app.md)).

## Running the CLI without a terminal

[CLI Overview](references/reference/cli/index.md) has the rules. The ones that matter most to an agent:

- Without a terminal, `refresh now`, `control wake` and `control force` wait for the outcome and exit 0
  (succeeded), 1 (a Run failed, or the Pond is failed, killed or blocked) or 2 (`--timeout` passed). `status`
  and `refresh add` print once and exit
  ([Following a request](references/reference/cli/index.md#following-a-request)).
- Name the Catchment with `-c NAME` on every command when more than one is registered
  ([Choosing a Catchment](references/reference/cli/index.md#choosing-a-catchment)). `catchment connect`
  asks whether to make the new one the default: pass `--yes` to make it the default, or pipe `n` into it to
  decline
  ([`connect`](references/reference/cli/catchment.md#connect)).
- Keep each command's output and exit code, and confirm the result (a new Run, the rows you expected)
  instead of assuming the command did what you meant.

## Easy to get wrong

- **Reading query results.** Read to the end with `fetchall()`; `fetchone()` breaks on DuckDB 2.0
  ([DuckDB versions](references/guides/writing_ripples.md#duckdb-versions)).
- **Sources that shouldn't hold a Pond back.** A Source marked optional is read but never waited for, and
  needs its own Refresh to stay current ([Optional Sources](references/guides/scheduling.md#optional-sources)).
- **Where Refreshes go.** On the Outlets that consume the data; Inlets run as often as those need
  ([When it runs](references/guides/ingesting_data.md#when-it-runs)). A continuous Refresh runs back to back
  for good, so remove one you added to catch something up.
- **A merge table's own name is a view** over its current state. A table check against `duckdb_tables()`
  misses it ([Reading Trickles within the Pond](references/guides/append_and_merge.md#reading-trickles-within-the-pond)).
- **Change windows.** `read_delta` reads the window `(previous_f, f]`, where `previous_f` is the freshness of
  the previous successful Run ([`Pond`](references/reference/python/pond.md)). So a Ripple added to a Pond
  that has already run sees only the changes since that Run, not the whole table.
- **Memory.** Most Ponds declare none. Read what `memory` means before setting it
  ([decorators](references/reference/python/decorators.md)).
- **Upgrades.** A breaking change to a Pond's output is a new major version
  ([Upgrades and Breaking Changes](references/guides/upgrades.md)).

## Guides by task

| Task | Read |
|---|---|
| A first Pond end to end | [Quickstart](references/quickstart.md) |
| Python Ripples, Objects, side effects, dependencies | [Writing Ripples](references/guides/writing_ripples.md) |
| Ripples as SQL files | [SQL Ripples](references/guides/sql_ripples.md) |
| Moving existing scripts or SQL into Ponds | [Migrating a Project](references/guides/migrating_a_project.md) |
| Testing before deploying | [Testing with Puddles](references/guides/testing_with_puddles.md) |
| A dbt project as a Pond | [dbt Projects](references/guides/dbt_projects.md) |
| Reading APIs, files and warehouses | [Ingesting Data](references/guides/ingesting_data.md) |
| Incremental tables | [Append and Merge Tables](references/guides/append_and_merge.md) |
| Incremental joins | [Joins with the Builder](references/guides/joins_with_the_builder.md) |
| Incremental aggregates and running values | [Aggregation and Accumulation](references/guides/aggregation_and_accumulation.md) |
| Changing a deployed Pond | [Upgrades and Breaking Changes](references/guides/upgrades.md) |
| Schedules, windows, optional Sources | [Scheduling](references/guides/scheduling.md) |
| Failures, retries, alerts | [Monitoring and Failures](references/guides/monitoring_and_failures.md) |
| Reading results, SQL clients, BI tools | [Querying](references/guides/querying.md) |
| Freshness that follows an app's use | [Serving Apps with Taps](references/guides/serving_apps_with_taps.md) |
| Delivering to Postgres, object stores, lakes | [Delivering with Spouts](references/guides/delivering_with_spouts.md) |
| A web app on the Catchment | [Building Apps](references/guides/building_apps.md) |
| Data an App's users enter, and files | [Records and Media](references/guides/records_and_media.md) |
| More than one App instance | [Scaling Apps](references/guides/scaling_apps.md) |
| Apps served from machines you run, near their users | [Serving Apps from an Edge](references/guides/serving_apps_from_an_edge.md) |
| A Catchment on a server | [Running on a Server](references/guides/running_on_a_server.md) |
| A Catchment on a hosting platform | [Hosting on a Platform](references/guides/hosting_on_a_platform.md) |
| A Catchment on Databricks | [Running on Databricks](references/guides/running_on_databricks.md) |
| Cloud compute for Ponds | [AWS](references/guides/cloud_compute_on_aws.md), [Azure](references/guides/cloud_compute_on_azure.md), [Google Cloud](references/guides/cloud_compute_on_google_cloud.md) |
| Large recomputes on another engine | [Offloading Large Recomputes](references/guides/offloading_large_recomputes.md) |
| Reading another Catchment's Ponds | [Connecting Catchments](references/guides/connecting_catchments.md) |

## Concepts

[Ponds](references/concepts/ponds.md), [Ripples](references/concepts/ripples.md),
[Catchments](references/concepts/catchments.md), [Orchestration](references/concepts/orchestration.md),
[Trickles](references/concepts/trickles.md), [Management and Execution](references/concepts/management_and_execution.md).

## Reference

- Python API: [decorators](references/reference/python/decorators.md), [`Pond`](references/reference/python/pond.md),
  [Trickle I/O](references/reference/python/trickle_io.md), [the builder](references/reference/python/trickle_builder.md),
  [`agg`](references/reference/python/agg.md), [`acc`](references/reference/python/acc.md),
  [Puddles](references/reference/python/puddle.md), [`Catchment`](references/reference/python/catchment.md),
  [Apps](references/reference/python/app.md), [Databricks](references/reference/python/databricks.md),
  [change files](references/reference/python/landing.md).
- [`pond.toml`](references/reference/pond_toml.md).
- CLI: [overview](references/reference/cli/index.md), [`status`, `runs`, `query`, `get`, `data`](references/reference/cli/data.md),
  [`refresh`](references/reference/cli/refresh.md), [`window`](references/reference/cli/window.md),
  [`control`](references/reference/cli/control.md), [`pond`](references/reference/cli/pond.md),
  [`catchment`](references/reference/cli/catchment.md), [`duck`](references/reference/cli/duck.md),
  [`spout`](references/reference/cli/spout.md), [`secret`](references/reference/cli/secret.md),
  [`alert`](references/reference/cli/alert.md), [`app`](references/reference/cli/app.md),
  [`edge`](references/reference/cli/edge.md),
  [`install`](references/reference/cli/install.md).
- [HTTP API](references/reference/http_api.md), [formats](references/reference/formats.md),
  [environment variables](references/reference/environment.md).
