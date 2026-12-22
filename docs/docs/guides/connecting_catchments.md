---
title: Connecting Catchments
description: Consume Ponds from another Catchment over a duct, or through a Share.
---

# Connecting Catchments

Sometimes one Catchment isn't enough: separate teams run their own, a production Catchment feeds an analytics one, or a heavy workload gets a machine of its own. A duct connects two Catchments so that Ponds in one can depend on Ponds in the other, just as they would within one Catchment. See [Ducts](../concepts/catchments.md#ducts) for the concept.

This guide connects an `ingest` Catchment, which runs `transactions` and `products`, to an `analytics` Catchment, which runs `sales` and `reports`.

## How it works

A duct is configured on the consuming Catchment. Each upstream Pond it draws appears locally as a **Pond Draw**, with the same name, which local Ponds use as a Source. The Draw copies the upstream Pond's published tables across whenever they change. When local Ponds need newer data, the Draw passes the request upstream, so the upstream Pond runs as though it had been refreshed locally, and its freshness carries through. Both Catchments need a Duckstring release with Refresh: a Draw sends no requests to an older one, and logs that it needs upgrading.

```mermaid
flowchart LR
    subgraph ingest [Catchment: ingest]
        t[transactions]
        p[products]
    end
    subgraph analytics [Catchment: analytics]
        td[transactions<br/>Pond Draw] --> s[sales] --> r[reports]
        pd[products<br/>Pond Draw] --> s
    end
    t -. duct .-> td
    p -. duct .-> pd
```

## Trust

The consuming Catchment stores the credentials it uses to reach the upstream, and uses them to read data and send demand. Use a key with demand access to the upstream: read access is enough to copy data but not to request new runs. Anyone with full access to the consuming Catchment can act with that key, so only connect Catchments whose operators trust each other.

## Creating a duct

Both Catchments must be registered with your CLI, and the consuming Catchment must be able to reach the upstream's address:

```bash
duckstring catchment connect --name ingest --path https://ingest.example.com --key "$INGEST_DEMAND_KEY"
duckstring catchment connect --name analytics --path https://analytics.example.com --key "$ANALYTICS_FULL_KEY"
```

Create the duct on `analytics`, pulling in the upstream's registered address and key:

```bash
duckstring catchment duct create ingest -c analytics
```

Then choose what to draw, one Pond at a time or everything the upstream has:

```bash
duckstring catchment duct add ingest transactions -c analytics --major 1
duckstring catchment duct add ingest products -c analytics --major 1
# or
duckstring catchment duct sync ingest -c analytics
```

`sync` draws every Pond the upstream currently reports, except any whose name and major version already exist locally. It only adds; Ponds removed upstream stay drawn until you remove them with `duct remove`.

```bash
duckstring catchment duct ls -c analytics
```

## Depending on a Draw

Local Ponds declare a Draw in `[sources]` like any other Pond:

```toml
# sales/pond.toml
[sources]
transactions = "1.0.0"
products = "1.0.0"
```

A Draw carries the version currently deployed upstream, kept up to date on every poll, so pins work as they do locally: `transactions = "1.2.0"` is accepted once the upstream runs 1.2.0 or later. The consuming Catchment can't stop the upstream from rolling back below a pin, so agree on minimum versions with the upstream's owners.

Read the tables as usual, with `pond.read_table("transactions.transaction")`. Trickles keep working across the duct: only new changes are copied on each transfer, so downstream Ponds still read changes rather than whole tables.

Refreshes go on the local Outlets as usual:

```bash
duckstring refresh add reports --every 1d -c analytics
```

The demand travels to `sales`, then to the Draws, and across the duct to `transactions` and `products` in `ingest`.

## Watching and removing

Draws appear in `duckstring status` and the UI with the other Ponds, and their transfers have run history like any Pond. The UI can show the graph across Catchments, following each duct upstream.

```bash
duckstring catchment duct remove ingest products -c analytics   # stop drawing one Pond
duckstring catchment duct destroy ingest -c analytics            # remove the duct and all its Draws
```

Local Ponds that depend on a removed Draw can't run until it's drawn again.

## Sharing with Catchments you don't run

A duct keeps the two Catchments in touch: the consuming one waits on the upstream for changes and sends it requests, so both stay running for as long as the duct exists, and the consumer holds a key to the upstream. That suits Catchments run by one team. When the upstream's owners want to offer data to Catchments they don't run, without being called or kept awake by them, they can put it in a **Share** instead, and each consumer draws it with a **Share Duct**.

A Share is kept in a store: an object-store location, or a directory, that the sharing Catchment writes and consumers can read. After every Run of each Pond it holds, `ingest` copies the files that changed into the store. A Share Duct on `analytics` reads the Share straight from the store, so `ingest` is never called to serve it.

```bash
# On ingest: keep transactions and products in a bucket
duckstring catchment share add open transactions@1 products@1 --store 's3://shared/shares/open' -c ingest

# On analytics: draw them from the Share
duckstring catchment duct share open 's3://shared/shares/open?key_id=${secret:SHARE_KEY}&secret=${secret:SHARE_SECRET}' \
    --sync -c analytics
```

With `duckstring catchment settings --share-store s3://shared/shares -c ingest`, a Share made without `--store` is kept at the share store followed by its name.

The Draws work as they do over a duct: local Ponds declare them in `[sources]`, Trickles stay incremental, and version pins are checked against the version `ingest` runs. Give `analytics` credentials that can only read the Share's prefix.

### Reading a Share from another region

When the store is in another region or cloud from `analytics`, every Draw transfers data across that distance. `--via` names a store near `analytics` where it keeps a copy of the Share, a replica:

```bash
duckstring catchment duct share open 's3://shared/shares/open?...' \
    --via 's3://replicas-sydney/shares/open?...' --sync -c analytics
```

The replica is brought up to date only when a Draw needs newer data than it holds, and another Catchment naming the same `--via` store reuses it instead of making its own. When one credential reaches both stores, the copy runs on the storage service without passing through the Catchment.

Every Catchment drawing through a replica can write to it, so share a `--via` store only between Catchments run by one team. `ingest` also records a checksum of each file it copies into its store, and a consumer takes a file from the replica only when its checksum matches, otherwise reading it from the Share's store. For consumers you don't run, in other regions, use an Edge Share.

### Edge Shares

A Share can also be offered on an [Edge](../reference/cli/edge.md), with `--edge cdn`, which makes it an **Edge Share**. After every Run, `ingest` copies the Share to the Edge's storage (under `shares/open`, in the same layout) as well as to its own store. Consumers anywhere can draw it from there, with credentials that can only read:

```bash
duckstring catchment duct share open 's3://edge-bucket/shares/open?key_id=${secret:EDGE_READ_KEY}&secret=${secret:EDGE_READ_SECRET}' \
    --sync -c partner
```

The copy to the Edge is separate from the copy to the store, so an Edge that can't be written doesn't hold back the store's consumers. Removing the Share deletes both.

### Requests for fresher data

A Draw from a Share Duct is only as fresh as the Share. When `reports` asks for newer data than the Share holds, the request waits until `ingest` runs again for its own reasons. To let consumers request fresher data, enable `--requests` on the Share with a freshness bound; the command prints a key to give them:

```bash
duckstring catchment share add open transactions@1 products@1 --requests --fresh-within 1h -c ingest
duckstring catchment duct share open 's3://shared/shares/open?...' \
    --request https://ingest.example.com --key '${secret:OPEN_SHARE_KEY}' --sync -c analytics
```

A request runs `ingest`'s pipeline as a Refresh would, but never for data fresher than an hour old, however often consumers ask. A request for fresher data than that is kept, and asked for once the hour has passed. If `ingest`'s Inlets have [windows](scheduling.md), once they have run in a window, further requests during that window are already answered by what the Share holds.

The consuming Catchment reads the Share every 10 seconds while a Draw waits on it, and otherwise every 5 minutes; `duckstring catchment duct check open` reads it at once.
