# Shares: a store next to the source, replicas on request

Status: agreed 2026-12-11 (the author's answers folded in), building. Reworks `plans/edge-shares.md` (built 2026-12-11 on branch
`edge-storage`, unreleased): the requests, the copy node, the layout and landing stay; where a Share lives, and how
its data reaches readers elsewhere, change. Cloud's half (regions, buckets, scoped credentials, Records) is
`private/duckstring-cloud/plans/shares-regions.md`.

## Why change Edge Shares

- **Every delivery leaves the source's cloud.** An Edge Share's copy writes into an Edge's storage after every Source
  Run. On a cloud that charges for egress, each delivery is paid for whether anyone reads it or not. A daily source
  with a monthly reader pays for thirty deliveries to serve one read.
- **Sharing needs an Edge.** The main pattern for a team is several Catchments on one cloud, none with an Edge.
- **What we want instead**: the source writes once into a store next to it (same cloud, same region: no transfer
  charge). A copy anywhere further away is made only when a reader there asks for data, by that reader, once for
  every reader in that place.

The principles of `edge-shares.md` stay: pull; the source pays in proportion to its data and the consumer in
proportion to its use; reading isn't requesting; nobody is woken to be read. One is added: **data crosses a boundary
(a region, a cloud) only when a reader on the other side asks for it.**

## The model

- A **Share** is a named set of Pond lines kept in a **store**: an object-store location (`s3://`, `gs://`, `az://`,
  `abfss://`, `file://`) or an Edge's storage. The source's copies follow each Source Run into it, as they do now.
  Usually the store is on the source's own cloud and region.
- A **Share Duct** (was Edge Duct) reads a Share's store. It may name a **via store** nearer to itself. Before landing,
  it brings the Share's **replica** in the via store up to date from the Share's store, then lands from the replica.
  Readers naming the same via store share one replica: the first to need newer data copies it, the others find it
  there.
- Open source knows stores, never regions, Organisations or providers. Which store a Share uses and which via store a
  reader names is configuration; on Cloud, the site's.
- An **Edge Share** is a Share offered on an Edge: kept in its store like any Share, and copied by its source to its
  Edge location (`{edge storage}/shares/{share}`) after every Run too, as a separate copy node, for readers anywhere
  to read with read-only credentials. On an Edge with no egress charge (R2) one copy serves every reader.
- **Revised 2026-12-11** (the author): readers filling a replica that other readers read is a trust problem (any of
  them can write it) and a cost one for the source's owner. A via store is shared only by readers that trust each
  other (one team; on Cloud, one Organisation). Readers you don't run, in other regions, read the Edge Share, which
  only its source writes. Per-reader-Organisation replicas were considered and dropped: they cross the region once
  per Organisation, which saves little.

## When data moves

| Hop | When | Done by | Cost |
|---|---|---|---|
| Source → the Share's store | after every Source Run (the copy's standing Wake, as now) | the source's copy node | none in-region; changed files only |
| The Share's store → a replica | when a reader's Draw needs fresher data than the replica holds | that reader | one transfer of the files the replica lacks |
| Replica (or store) → the reader's landing | when the Draw transfers, as now | the reader | none in-region |

This suits every pair of cadences. Appended data (Trickle parts, change logs, bands) costs the same copied eagerly or
lazily, since each part travels once either way. Replaced data (a plain table's versions, a merge base rewritten at
compaction) is where eager copying loses: a daily source with a monthly reader in another region would send thirty
versions to read one. On request, one travels.

The source never wakes to deliver. It wakes only when a request asks for data it hasn't computed, as now.

## Source side

```
duckstring catchment share add SHARE POND[@MAJOR]... [--store URI] [--edge EDGE] [--keep D] [--requests --fresh-within D]
duckstring catchment share ls | rm SHARE | rotate SHARE
```

- **Where it lives.** `--store URI` names the Share's root; without it, the Catchment setting `share_store` plus
  `/{share}` (`catchment settings --share-store URI`; `add` refuses when neither is set). Cloud sets `share_store` on
  every Catchment, so a Share there needs no options.
- **`--edge EDGE`** makes it an Edge Share: `share.json` names the Edge location (`{"edge": {"name", "path"}}`, the
  path relative to the Edge's storage), `ls` and the UI show it as one, and removing the Share (or the Edge from it)
  deletes that location too, since it is the source's own Edge. The source writes nothing else there: readers fill it.
- **`--keep D`** (default 1 h): how long the store keeps a file the Source no longer publishes (the copy's grace,
  `GRACE_S`, today 15 minutes; an Edge App's copies keep 15). It has to outlast the slowest replica a reader makes
  of a large rewritten base. When it doesn't, the replica restarts from the newer sidecar (three attempts, as `land`
  does); the cost of too short a `keep` is a slower replica, never a wrong one.
- **Tables** (migration `047` rewritten in place: it has never been released): `share (name, store, edge, keep_ms,
  fresh_within_ms, key_hash, created_at)`, `edge` NULL for a plain Share; `share_line (share, pond_name, major,
  deferred_at)`; `share_copy` unchanged. `remove_edge` 409s while an Edge Share names that Edge.
- **Layout** under the store's root is unchanged: `share.json`, `{pond}/m{major}/data/`, `{pond}/m{major}/
  freshness.json`.
- **Requests** are unchanged: `POST /api/shares/{share}/refresh`, `auth.share`, the `fresh_within` bound and the
  deferral.
- **Removing** a Share deletes its files in its store. Replicas belong to whoever owns their via store: the source
  doesn't know where they are, and shouldn't need to. A replica whose Share has gone is
  left to its store's owner (Cloud's site deletes them).

## Reader side

```
duckstring catchment duct share NAME STORE [--via URI] [--request URL --key REF] [--sync]
```

- `duct.kind = 'share'` (was `'edge'`), and a new column `via_url`.
- **Observing** is unchanged: the poller reads the Share store's `freshness.json` (one small object; reading it
  across regions costs nothing worth counting), every 10 s while a Draw waits, otherwise every 5 minutes or on
  `duct check`.
- **Transfer** without `--via`: land from the Share's store, as now. With `--via`, for each line:
  1. Read the replica's `freshness.json`. If it meets the transfer's `f`, land from the replica.
  2. Otherwise take the replica's lease, then **replicate**: read the store's `freshness.json` first; bring the
     replica's `data/` up to the store's (`deliver`: the store's sidecar first, the files the replica lacks, the
     sidecar last, files the store no longer has removed after `keep`); write the replica's `freshness.json` last,
     with the value read first. Release the lease.
  3. Land from the replica, checked against the store (below).
- **Server-side copy.** `Storage.copy_from(other, *parts)`: when both stores are on one filesystem (same scheme and
  the same credentials), the provider copies the object itself (`fs.copy`: S3 CopyObject, GCS rewrite, Azure Copy
  Blob), so the bytes never pass through the reader. GCS and S3 both copy across regions this way. Otherwise the
  reader reads and writes each file (provider to provider, for example GCS to R2, always does). `deliver` uses it;
  the Edge App copy keeps uploading from local files.
- **The lease** (`.duckstring-lease.json` in the replica's line; a dot name, so `files()` never copies or lands it):
  `{holder, until}`, written then read back after a second, renewed every minute while copying, void five minutes
  after its last renewal. A reader finding it held re-checks every 10 s and lands once the replica's freshness meets
  it. The lease saves duplicate transfers; correctness never depends on it, since a copy is idempotent (same names,
  same sizes) and the guard below keeps a replica from going back.
- **Trusting a replica.** A replica may be written by readers other than this one, so a lander takes nothing from
  it on trust: the sidecar comes from the Share's store (only the source writes there; one small object), and each
  data file from the replica only when its checksum in the replica's listing equals the store's (GCS `md5Hash`, an
  S3 or R2 `ETag` from a single-part upload, which is an MD5; `replicate` uploads every file in one part). A file
  missing, different or without a comparable checksum is fetched from the store, and the replica's copy replaced
  when the lander may write it. Listing the store costs one listing per landing. A local (`file://`) store has no
  checksums and is trusted: it is the operator's.
- **No going back.** `deliver` writes a sidecar only when the one it replaces carries no newer run stamp
  (`_duckstring_run`), and the replica's `freshness.json` likewise. Two copiers racing (a lease that lapsed under a
  slow copy) leave the newer.
- **Sleep.** A replica in progress holds the Catchment awake, as a landing does.
- Freshness and version are the Share's, as now: the Draw takes them from the store's `freshness.json`.

## Credentials from a URL, for every store

- `credentials_url` works on `s3://` today (`storage._fetched_s3_credentials`). It is extended to:
  - `gs://`: the endpoint answers `{token, expires_at}`, an OAuth access token. gcsfs gets it as its token; DuckDB
    gets a `BEARER_TOKEN` secret, as `_google_token` already gives it.
  - `az://`, `abfss://`: `{sas, expires_at}` (adlfs `sas_token`; DuckDB through a SAS connection string). An
    access-token shape was considered and left out (as built): a SAS is what Azure scopes to a prefix.
- **One credential for two stores.** A store and its via store with the same `credentials_url` and token share one
  fetched credential (the cache is keyed by both), so a server-side copy between them works with credentials scoped
  to just those two prefixes. That is what Cloud relies on.
- The response shapes go in the reference (Formats), with the refresh rule: fetched again when 10 minutes of life are
  left.

## Edges

- Sharing needs no Edge. An Edge Share is a Share offered on an Edge (see The model): its source copies it to the
  Edge after every Run (one egress per Run, changed files only), and with R2 every read is free. Whether a Share is
  on the Edge is configuration: on Cloud, the site turns it on while the Share is public or has readers that need
  it.
- **Edge App copies are unchanged.** They are the Catchment's own lines, copied while it is awake after each Source
  Run, and an App's start can't wait on a cross-cloud copy. Service Ponds keep what they send to deltas.

## Renames (all unreleased)

- CLI: `edge share …` → `catchment share …` (no new top-level group: Shares sit beside Ducts);
  `catchment duct edge` → `catchment duct share`.
- Code: `edge/share.py` and the Share half of `edge/copy.py` move to `shares/` (`deliver`, `land`, `replicate`, the
  lease, `copy_from`'s use); the Edge App copy imports `deliver` from there. `poller._poll_edge` → `_poll_share`.
- Tables and the duct kind as above; `catchment/shares.py` keeps its name.
- Docs: `guides/connecting_catchments.md`, `reference/cli/edge.md` and `cli/catchment.md`, `reference/formats.md`,
  `reference/http_api.md`; `AGENT_REFERENCE.md` ("Edge Shares and Edge Ducts" becomes "Shares and Share Ducts");
  frontend labels. Old docs paths, if any were published, get redirects (none were: unreleased).

## Not in this plan

- Regions, Organisations, which store a Catchment uses and which via store a reader names: configuration (Cloud's
  plan).
- Choosing between several replicas automatically: a reader names one via store.
- Deleting replicas when a Share is removed: their store's owner's job.
- Edge App copies on request.

## Tests

- `tests/test_shares.py` (renamed from `test_edge_shares.py`): a Share in a store URI, in the `share_store` setting,
  in an Edge; `keep`; a replica between two local stores; two readers on one via store make one copy (the lease); a
  lapsed lease; the no-going-back guard; a file removed mid-replica restarts it; a replica holds sleep.
- `tests/test_object_store.py`: a server-side copy between two moto buckets; a streamed copy from a local store to
  moto.
- `credentials_url` for `gs://` (a fake token endpoint; DuckDB's half against moto with a GCS secret, as
  `test_object_store_gcs.py` does; gcsfs against fake-gcs-server under `DUCKSTRING_TEST_GCS`) and Azure (Azurite
  under `DUCKSTRING_TEST_AZURE`).
- Live: Cloud's staging runs (Cloud's plan).
