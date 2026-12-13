---
title: Catchments
description: Execution Context.
---

# Catchments

A **Catchment** is the environment Ponds are deployed to. It holds the deployed Ponds, runs them, stores and catalogs their data, and serves its Apps. It works the same way on a laptop during development as on a shared server.

## Structure

A Catchment is a single server process with a directory of state: the deployed Pond code, run history, and each Pond's data. The CLI and web UI both talk to it over HTTP. You can register several Catchments, such as `dev` and `prod`, and choose between them with `--catchment`.

Settings that depend on the environment rather than the code, such as Refreshes, delivery destinations and secrets, are configured on the Catchment instead of in `pond.toml`, and survive redeploys.

## Orchestration

The Catchment decides when each Pond runs, based on the Refreshes set on it (see [Orchestration](orchestration.md)). When a Pond needs to run, the Catchment starts a worker process for it, called a Duck, which runs the Pond's Ripples and reports back. Ducks run on the Catchment's own machine by default, or on separate cloud compute (see [Management and Execution](management_and_execution.md)).

## Data

The Catchment stores each Pond's published tables, either on local disk or in object storage such as S3. Because it knows every Pond, version and table, it also serves as the catalog: each major version of a Pond is a schema, such as `reports_v1`, containing that version's tables. It also records lineage, at four levels:

- which Ponds feed which, from the declared Sources
- which tables each run actually read and wrote
- which source columns each output column is derived from, where this can be determined exactly
- for any published row, the run that produced it and the window of input it read

Lineage can also be sent to other catalogs as OpenLineage events.

Apps that collect data, such as ratings or uploaded files, keep it in the Catchment too, as **Records** (tables in a PostgreSQL database the Catchment runs or connects to) and **Media** (files). Unlike published tables, nothing can recompute them, so each App's major version keeps its own, and Ponds read them back into the pipeline. See [Records and Media](../guides/records_and_media.md).

## Apps

A Catchment also hosts and serves [Apps](../guides/building_apps.md): Ponds (`type = "app"`) that serve a web frontend or service beside the data they read. The Catchment starts an App when someone opens it, proxies traffic to it, and stops it when idle. Apps can scale across multiple instances locally or on cloud compute ([Scaling Apps](../guides/scaling_apps.md)), or publish to an [Edge](../guides/serving_apps_from_an_edge.md).

## Querying

You can run read-only SQL over the catalog from the CLI (`duckstring query`), from the web UI's data viewer, or from Python. Access is controlled by API keys, and a Pond can choose which of its tables are exposed to users with read-only access.

<figure class="ds-figure">
  <img src="/img/docs/data-viewer.webp" alt="The web UI's data viewer showing the monthly_summary table of reports" width="1440" height="900" />
  <figcaption>The data viewer in the web UI, open on <code>reports.monthly_summary</code>.</figcaption>
</figure>

## Ingress and Egress

Data enters through Inlets, which are ordinary Ponds whose Ripples read from an external system. Besides being queried, data can leave through a **Spout**, which delivers a table to an external destination, such as an object store or a Postgres database, whenever the Pond publishes new output. Credentials for these destinations come from environment variables or the Catchment's secret store.

## Ducts

Different teams, or different compute tiers, may run separate Catchments. A **duct** connects two Catchments so that Ponds in one can consume Ponds from the other. The upstream Pond appears in the downstream Catchment as a Pond Draw, which copies its data across when it changes, and demand from downstream travels back up the duct. The package graph can then span Catchments in the same way it spans Ponds.

```mermaid
flowchart LR
    subgraph upstream [Catchment: ingest]
        transactions
    end
    subgraph downstream [Catchment: analytics]
        draw[transactions<br/>Pond Draw] --> sales --> reports
    end
    transactions -. duct .-> draw
```

## See also

- Guides: [Running on a Server](../guides/running_on_a_server.md), [Hosting on a Platform](../guides/hosting_on_a_platform.md), [Building Apps](../guides/building_apps.md), [Querying](../guides/querying.md), [Delivering with Spouts](../guides/delivering_with_spouts.md), [Connecting Catchments](../guides/connecting_catchments.md)
- Reference: [duckstring catchment](../reference/cli/catchment.md), [duckstring query and data](../reference/cli/data.md), [duckstring spout](../reference/cli/spout.md), [HTTP API](../reference/http_api.md), [Formats](../reference/formats.md)
