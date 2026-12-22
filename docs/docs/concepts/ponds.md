---
title: Ponds
description: Versioning and Packaging of Transformations.
---

# Ponds

A **Pond** is a versioned set of data transformations. You can think of a Pond as a package with dependencies, much like software packages. It is the main organisational unit in Duckstring. 

## Structure

A Pond project looks like a small Python package:

```text
sales/
├── src/
│   ├── pond.py      # Ripples containing the transform code
│   └── puddles.py   # Source snapshots for local testing
├── pond.toml        # name, version, type, Sources
├── pyproject.toml   # optional: the Python packages the Ripples import
├── uv.lock          #   ...and their exact versions
├── .gitignore
├── .pondignore      # files left out when deploying
└── README.md
```

`pond.toml` specifies a Pond's identity and its dependencies.

```toml
[pond]
name = "sales"
version = "1.0.0"

[sources]
transactions = "1.0.0"
products = "1.0.0"
```

The pipeline isn't specified anywhere else. Listing Ponds under `[sources]` lets this Pond read from them as long as the major version matches, so upstream Ponds can be upgraded freely until a breaking change.

## Dependencies

A Pond that imports Python packages declares them in a standard `pyproject.toml`, locked with [uv](https://docs.astral.sh/uv/) into `uv.lock`. The Catchment builds that environment when the Pond is deployed and runs the Pond in it, so a deployed Pond runs with exactly the packages it was developed with. Two Ponds can depend on different versions of the same package, and upgrading one Pond's dependencies never touches another's. A Pond without a `pyproject.toml` runs in the Catchment's own environment, which suits Ponds written in SQL.

## Types

Ponds can have **Sources** (parents) and **Sinks** (children). By position in the graph, a transformation Pond is one of three kinds, declared as `type` in `pond.toml`:

- **Inlet**: no Sources. Inlets [ingest from external systems](../guides/ingesting_data.md) (an API, a warehouse export, a file drop).
- **Pond**: both Sources and Sinks.
- **Outlet**: no Sinks. Outlets produce the final data products that applications and analysts consume.

These three are guidelines rather than hard rules. Even so, if another Pond later needs to draw from an Outlet, it is usually worth splitting out a new Pond, since consumer-facing outputs have different design needs from pipeline tables.

A fourth type, **App** (`type = "app"`), changes how the Pond runs: it serves a web app or service instead of running transformations. It declares the Ponds it reads as Sources, and the Catchment starts it when someone opens it and stops it when nobody is using it. Data an App collects is kept by the Catchment as its **Records** (tables) and **Media** (files), which Ponds can read. See [Building Apps](../guides/building_apps.md).

## Ripples

Ponds are the organisational unit; [Ripples](ripples.md) are the operational units inside them, wired into an internal pipeline in the same way. A single Ripple never runs twice at once, though several runs of the same Pond can overlap. Individual Ripples aren't versioned; ownership, versioning and dependencies live at the Pond level. A Pond can hold a single Ripple when that's all it needs.

## Versioning

Ponds are deployed to a [Catchment](catchments.md) by name. If a Pond of that name already exists, it's either:

- Upgraded if the existing Pond is within the same major version
- Added in parallel to the existing Pond if it is a new major version

This allows seamless upgrades for non-breaking changes while keeping the existing Pond running for downstream dependencies on breaking changes. You can deploy changes and move downstream Ponds across on their own schedule, without coordinating simultaneous upgrades.

<figure class="ds-figure">
  <video autoplay loop muted playsinline poster="/img/docs/upgrade.poster.webp" aria-label="reports v2 deployed beside v1 in the web UI; the Refresh moves to v2, which starts running while v1 goes quiet">
    <source src="/img/docs/upgrade.webm" type="video/webm" />
    <source src="/img/docs/upgrade.mp4" type="video/mp4" />
  </video>
  <figcaption>Major version 2 of <code>reports</code>, deployed beside version 1. When the Refresh moves to v2, v2 starts running and v1 goes quiet.</figcaption>
</figure>

Each entry under `[sources]` pins both a major version and a minimum version: `transactions = "1.2.0"` means major version 1, at least 1.2.0.
A deployment that would break a pin is refused. A Sink can't be deployed against a Source older than its minimum, and a Source can't be rolled
back below a version that a deployed Sink requires.

Within a major version, a Pond's output may only grow. New tables, new columns and widening a column's type (such as `INTEGER` to `BIGINT`) are
fine. Removing a table or column, or narrowing a type, is a breaking change and needs a new major version. As a Pond's output is only known once
it runs, this is checked when a run publishes: a run whose output breaks the rule fails without publishing anything, and downstream Ponds keep
reading the last good output.

## Deployment and Execution

Ponds run inside a [Catchment](catchments.md), which handles execution, orchestration, cataloging, querying, cloud compute and serving Apps. Because Refreshes are set on downstream Outlets, a deployed Pond sits idle until something downstream asks for its data.

## Data

Each Pond owns the data it produces, and its name and major version define the schema for its tables. A table `monthly_summary` in the `reports` Pond, under major version 2, may be queried by:

```
SELECT * FROM reports_v2.monthly_summary
```

Each Pond also has a *served* major version, which can be queried without the suffix. This is the first major version deployed, until you promote another one (`duckstring pond promote`), so consumers can be moved to a new major version in a single step:

```
SELECT * FROM reports.monthly_summary
```

It is however safer to be explicit, so it's recommended to always include the major version.

## Puddles

Developing and testing against the entire live dataset is generally slow and wasteful. A Puddle defines queries against the Catchment
for generating a sample snapshot of every Source object used in the Pond. Transformations can then be executed against this locally
for testing.

## See also

- Guides: [Writing Ripples](../guides/writing_ripples.md), [Migrating a Project](../guides/migrating_a_project.md), [Testing with Puddles](../guides/testing_with_puddles.md), [Upgrades and Breaking Changes](../guides/upgrades.md)
- Reference: [pond.toml](../reference/pond_toml.md), [duckstring pond](../reference/cli/pond.md), [Pond Handle](../reference/python/pond.md)
