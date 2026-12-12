# Edges, part 1: an App's files in Edge storage at deploy

Status: agreed 2026-12-09 (the author's answers are under "Decided"), being built on branch `edge-storage`. The first open-source piece of the Edge model: an App's static files, its
code and its environment go to an Edge's storage at deploy, so an Edge can serve the static files and start
instances without the Catchment. Parts that follow: Edges on the Catchment in full (compute, a public address), the
copy of an App's Sources into Edge storage, the App handle reading from it, the Edge compute contract and an App
agent without a control channel.

## Terms

- **Edge**: storage and a CDN, with optional compute, defined on the Catchment as Pools are and selected by Apps.
  Provider neutral: the open-source side only writes a layout into object storage and reads it back.
- **Edge App**: an App that selects an Edge. When Edge compute exists it runs there only; until then it runs on the
  Catchment as now, and only its files go to the Edge.
- **Build**: one deploy of an App line, named by a hash of its contents. Apps are redeployed in place without a new
  version (`deployed_at` tells them apart), so the version alone can't name immutable files.

## Edges on the Catchment (the storage half, now)

- Table `edge` (migration `044`): `name` (PK), `storage` (an object-store URI; credentials as `${env:}`/`${secret:}`
  references in its query, as the `media` setting and Spouts take them: `key_id`, `secret`, `endpoint`, `region`),
  `python` (minor version, default the official image's, 3.13), `platform` (uv's `--python-platform`, default
  `x86_64-manylinux_2_28`; the official image's platform), `created_at`.
  Compute and a public address are added by the next part as new columns.
- `duckstring edge add NAME --storage URI [--python] [--platform]`, `edge ls`, `edge rm` →
  `GET /api/catchment/edges` (read), `POST /api/catchment/edges` and `DELETE .../edges/{name}` (full). `add` checks it can write, read and
  delete a probe. `rm` refuses while a deployed App line selects the Edge, and never deletes what is in storage.
- `[app] edge = "name"` (or a list; the model allows several, and each gets the same files). Stored in the App's
  config on `pond_version.app`. An App naming an undefined Edge deploys and runs as now, with a warning in the
  deploy response, as an undefined Pool falls back to the Catchment; its files go up once the Edge is added.

## The layout in Edge storage

```
{storage}/
  apps/{name}/m{major}/
    current.json                  the line's manifest (a copy of the build's); written last
    builds/{version}-{hash12}/
      manifest.json
      code.tar.gz                 the deployed directory, as the Duck channel's artifact serves it
      static/...                  the [app] static directory, file for file
      static.json                 {path: {size, sha256, type}}
  envs/{hash}.tar.gz              environment overlays, shared by every App with the same lock
  images/{version}/packages.txt   the Edge image's distributions for a Duckstring version (put there by its operator)
  data/                           reserved: the copies of Sources (next parts)
  media/                          reserved: where the `media` setting can point for an Edge Catchment
```

`m{major}` follows the data root and Media. Nothing under `builds/` or `envs/` is ever rewritten, so a CDN may cache
it indefinitely; a reader resolves a request through `current.json`, which is the only file that changes.

The **manifest** is what an Edge reads to serve and start a line, and what later parts extend:
`{format: 1, name, major, version, build, deployed_at, duckstring, trickle, python, platform, code, env (key or
null), static (prefix or null), path ("/apps/{name}/v{major}"), app: {command, health, strip_path, idle_timeout_s,
memory, min_instances, instances, concurrency, stop_grace_s, ...}}`. The copy adds `sources` (where each Source's
data is in `data/`), and the handle reads its data location from it.

## The environment

The Edge's instance image carries Duckstring, its Trickle engine and their dependencies at the Catchment's version
(as Ducks must match their Catchment). An App's own packages come as an **overlay**: a directory put first on
`PYTHONPATH`.

- **Built on the Catchment for the Edge's platform**: `uv export --frozen` of the lock without Duckstring and
  Trickle, then `uv pip install --target {dir} --python-platform {platform} --python-version {python}`, then the
  Catchment's own Duckstring and Trickle into the same directory, so where the lock and Duckstring disagree,
  Duckstring wins exactly as in `ensure_env`. Checked 2026-12-09: on an arm64 Mac this produces Linux x86-64
  binaries (`_duckdb.abi3.so` is ELF), so the Catchment's machine needn't match the Edge's.
- **Minus what the image already has**: when Edge storage holds `images/{duckstring version}/packages.txt` (the
  image's distributions, `name==version` a line; the official image writes it at `/opt/duckstring/packages.txt`),
  every distribution in the overlay at the same version is removed. Without it the overlay is complete (Duckstring
  included), which is correct with any image but larger:
  a full environment measured 2026-12-09 was 118 MB gzipped and added about 4 s to a start.
- **Content-addressed**: the key hashes the exported lock, Duckstring's requirement, `python`, `platform` and the
  base list. An unchanged redeploy, or two Apps with one lock, upload nothing (an existence check first).
- **An App without a `pyproject.toml`** has no overlay: the image is its environment. Packages installed beside the
  Catchment's Duckstring aren't there, so an Edge App declares what it needs in a lock.
- **Console scripts** get the building machine's Python as their `#!` line (seen in the check above); the boot
  rewrites `bin/*` in the overlay to the image's Python as it unpacks.
- **Source distributions**: uv builds them with the Catchment's own interpreter, which is right for pure Python
  (checked: `docopt`) and wrong for a compiled package. Every installed distribution's `WHEEL` tags are checked
  against the Edge's platform, and a mismatch fails the deploy naming the package.

## At deploy

1. As now: staging, `_prepare` (the Catchment's own environment, used if the App also runs here).
2. For each Edge the App selects that is defined: build the overlay (cached by its key), the deterministic code
   tarball (sorted members, zeroed times, so the hash names the contents) and the static index, and upload the
   build, `manifest.json` last. Uploading under a new build name is harmless if a later step fails. A failure here
   fails the deploy (502 with the Edge's name and error), before anything replaces the running version, unless
   the deploy asks to retry instead (`pond deploy --edge-retry`, the form field `edge_retry`): then it goes ahead
   and the Edge is retried in the background as in step 4. (`--force` already means replacing a live version.)
3. As now: swap, `_register`, reload.
4. Write `current.json` and record the line's build in `app_edge (pond_id, edge, build, published_at, error)`. A
   failure here is recorded, shown on `/api/status` (`app.edges`), and retried by a background worker (every 30 s,
   outside the Driver's lock, since builds and uploads take time) until the pointer matches; adding an Edge publishes the lines that already select it the same way. The next part's
   compute contract reads this table to tell an Edge about a new version.
5. Prune the line's builds: keep the current one, the one before it and any written in the last hour (instances and
   requests in flight hold no lease the Catchment can see). Unused `envs/` entries are left for now.

`pond remove` of an Edge App line deletes `current.json` first (the Edge stops serving it), then the line's
`builds/`.

## Starting from storage alone

`python -m duckstring.edge.boot MANIFEST` (an object-store URI or an HTTPS URL, such as a signed one an Edge
hands its instance): read the manifest, fetch and unpack the code and the overlay, rewrite script `#!` lines, set
the environment an App gets on the Catchment (`PORT`, `DUCKSTRING_APP_PATH`, `DUCKSTRING_APP`, `PYTHONPATH`) and
exec `[app] command` in the code directory. Small, and in this part so the format is tested end to end without the
Catchment. The App agent without a control channel (a later part) wraps it, adding holds, logs and reports.

## Static files at an Edge

What an Edge needs, all in storage: `current.json` for whether a line is served there and its `static` prefix and
`strip_path`; `static.json` to answer a path without a request to storage per miss (a directory's `index.html`, as
`app.static_file` resolves it); `sha256` as the ETag and `type` as the Content-Type. A path with no static file goes
to the App's instance (at first, the Catchment). The Catchment serves static files the same way today, so moving
them to an Edge changes no App.

## Not in this part

Edge compute, a public address, sign-in at the Edge, the copy, the handle's data location, Media (the `media`
setting already takes an Edge's object store), garbage collection of `envs/`.

## Tests

- Offline, with a local directory and with moto as Edge storage: an App with static files and a lock deploys; the
  layout, manifest, static index and pointer are as above; a redeploy in place makes a new build and keeps the one
  before; an unchanged lock uploads no overlay; an undefined Edge warns and publishes when added; a failed upload
  fails the deploy and leaves the running version; a failed pointer write is retried; `pond remove` clears the
  line; `edge rm` refuses while in use.
- The boot starts an App from the local-directory Edge with no Catchment running and serves a request.
- One real cross-platform overlay build (Linux target), skipped without index access.

## Decided (the author, 2026-12-09)

1. The overlay leaves out what the image has, and is complete when the image's list isn't there.
2. The official image is the Edge image (`python -m duckstring.edge.boot`); the defaults follow it.
3. The boot is in this part.
4. A failed Edge upload fails the deploy, unless the deploy asks to retry instead (`--edge-retry`), so Cloud can
   manage it differently.
