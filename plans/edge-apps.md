# Edges, part 2: Apps served from an Edge

Status: being built on branch `edge-storage` (2026-12-09), after `plans/edge-storage.md` (part 1: an App's files in
Edge storage at deploy). This part lets an Edge run an App's instances without the Catchment: the Edge gets a public
address and compute, the App's Sources are copied into Edge storage when the App asks for fresher data, the App
handle reads them there, and a small contract carries settings to the Edge and activity back. Provider neutral: the
open-source side defines the layout and the contract; a provider (Cloud uses Cloudflare) implements the Edge.

## Edges in full

`edge` gains three columns (migration `045`):

- `url`: the Edge's public base URL, where it serves `/apps/{name}/v{major}/` (optional).
- `compute`: where the Catchment reaches the Edge's compute: an `https://` endpoint speaking the contract below, or
  `module:Class` (a Python class with the same two calls, for a provider that would rather run in the Catchment's
  process, and for tests). Optional: an Edge without compute holds files only (static files, Media).
- `token`: a credential reference (`${secret:NAME}` or `${env:NAME}`), required with `compute`. The Catchment sends
  it as a bearer to the Edge, and the Edge presents it to the Catchment. The operator makes it and gives it to both
  sides, so no new key storage is needed.

`edge add NAME --storage URI [--url URL] [--compute URL|module:Class --token REF]`.

**An App selecting an Edge with compute runs there only**, never on the Catchment (the model in Cloud's plan). The
Catchment starts no instance of it. A request for it reaching the Catchment is redirected (307) to the Edge's `url`
when the Edge has one on another host, and otherwise answered 503 naming the Edge. An App selecting only Edges
without compute runs on the Catchment as before.

## The copy

An Edge App reads its Sources from Edge storage, kept there by a **copy**: one engine node per (App line, the Edge
with compute that runs it (its first selected), Source line), named `{app}:{edge}:{source}` at the App's major, wired between the App and the Source. The
App's own `pond_to_pond` rows stay as deployed; `reload` puts the copies in place of the App's Sources.

- **When it runs**: an ordinary Pond with demand, plus a standing Wake (2026-12-11, `plans/edge-shares.md`: as a
  Spout's, at its Source's visible freshness, never sent upstream), so it runs after every Run of its Source,
  whoever asked for it. Before, it ran only on the App's demand, so an App read stale data until a Tap fired, and a
  sleeping Catchment had to be woken to bring its copies up to date. The App's Refreshes and Taps still reach the
  copy and pass on to its Source. Delivery skips what is already there, and the run writes the App's freshness.
- **No Duck and no memory slot**: like a Spout, its Run is recorded and handed to the egress worker, which reports
  completion through the usual `pond_run` path. Pinned at dispatch like any Sink run, so the Source keeps the
  versions it reads until the copy is done.
- **Delivery** (`edge/copy.py`): read the Source line's sidecar first (the snapshot), list the Source's published
  files and the copy's, upload every file the copy lacks (or whose size differs), then write the sidecar, last, as a
  publish does. Files the Source no longer has are deleted once they have been gone for `GRACE_S` (15 minutes):
  requests in flight at the Edge hold no lease the Catchment can see. The ledger of files waiting to go is
  `_duckstring_copy.json` in the copy. Staging names (leading `.`) are skipped. After an idle spell this sends only
  what changed; after one longer than the Source keeps history, the Source's files are all new, which is the full
  copy.
- **Where**: `apps/{name}/m{major}/sources/`, laid out as a data root (`{source}/m{major}/data/`), so the data plane
  reads it unchanged. `apps/{name}/m{major}/freshness.json` holds the App's and each Source's freshness and last
  change, as the Catchment writes it for an App's instances on its own machine. Removing the line removes it all.
- Created and removed with the App line's Edges: at deploy, `edge add` and `edge rm`, and whenever an App stops
  selecting an Edge. Its control verbs, failures, alerts and run history are a Pond's.

## The App handle

`DUCKSTRING_APP` gains `edge`: `{storage, data, freshness, cache}` (the Edge storage's URI or directory, the
manifest's `data` and `freshness` paths, and the cache directory). With it, `duckstring.app.pond()` reads every
Source from `{data}/{source}/m{major}/data` (the copy) and `freshness()` from `freshness.json` (read at most every
10 s). Reads go through `edge/cache.py` `CachedStorage`: a Parquet file is fetched whole, once, into
`DUCKSTRING_EDGE_CACHE` (default `{work}/cache`, at most `DUCKSTRING_EDGE_CACHE_BYTES`, 2 GB, least recently read
out first) and DuckDB reads the local file. Published files are immutable by name, and a same-name rewrite (a
replayed Run) changes the size, which is part of the cache entry's name; a size (from a listing or a HEAD) is
trusted for `SIZE_TTL_S` (10 s). `hold()` is a no-op there (the grace period does its job). The boot sets `edge`
when its storage is an object-store URI or a directory and the manifest has `data`; over `https://` there's no
listing, so reading a Source fails.

## The compute contract

Catchment to Edge, one idempotent call with the whole desired state, sent whenever it changes and retried by the
edge worker until accepted (`edge.synced` holds the hash of what was last accepted):

```
POST {compute}/sync    Authorization: Bearer {token}
{"format": 1, "edge": NAME, "catchment": URL or null,
 "lines": [{"name", "major", "build", "manifest": {current.json}, "state": "running" | "stopped",
            "restart": n, "scale": {instances, min_instances, concurrency, stop_grace_s, hold}}]}
```

`state` is `stopped` while the App is killed (a Sleep only drops demand, as on the Catchment); `restart` counts `app restart`s
(an Edge restarts its instances when it changes); `scale` is the App's settings with `app scale` overrides applied.
A `module:Class` compute is called as `sync(state: dict)`. The Edge serves each line from its manifest and stops
serving lines it no longer gets.

Edge to Catchment, best effort, accepted with the Edge's token (or a full key):

- `POST /api/edges/{edge}/report` with `{"lines": {"name@major": {"requests", "bytes_out", "instances",
  "active"}}}`, counts since the previous report. A line with requests runs its Taps (`Driver.app_request`, once per
  report), and the counts show on `/api/status` (`app.edge`) and
  `/metrics` (`duckstring_edge_requests_total`, `duckstring_edge_bytes_out_total`). The answer carries the state's
  hash, so an Edge can tell it is behind.
- `GET /api/edges/{edge}/state`: the same body as `sync`, for an Edge that was down when it was sent.

The Edge's token is a principal of its own on these two routes (refused elsewhere), like a Tap's key.

## The instance

`python -m duckstring.edge.boot` (part 1) is the whole agent: it starts from storage alone and never contacts the
Catchment, so it keeps serving while the Catchment sleeps. Load is reported with the `X-Duckstring-Load` response
header, which the Edge reads. Logs are the process's output, kept by the Edge.

## Not in this part

Records and Media for Edge instances (their URLs come from the Edge's own configuration for now; Cloud's interim
Records), sign-in at the Edge, an Edge's own scaler (the Edge's: the contract only carries the settings).

## Tests

A fake compute class records syncs; an App with two Sources on an Edge with compute: copies wired, the Catchment
starts no instance and redirects, a Refresh on the App delivers both Sources into Edge storage and its freshness, a
second Refresh with no change uploads nothing, a changed Source uploads only the new parts, superseded files go after
the grace; the boot on that storage serves a request reading a Source through the cache; reports run Taps and are
refused without the token; `edge rm` and unselecting remove the copies; kill and restart reach `sync`.
