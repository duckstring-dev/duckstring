# Changelog

Notable changes per release. Versions before 0.5.0 are recorded in the git history and the `v*` tags.

## 0.11.1 — 2026-12-29

A smoother canvas, a command to get a Pond's code back, and a tested ceiling on DuckDB. Works with
`duckstring-trickle` 0.4.0 or 0.4.1.

- **The canvas stays smooth with many Ponds**: the pipeline is painted as one picture instead of an element per Pond,
  so panning and zooming no longer slow down as a Catchment grows, on phones too. Hovering a Pond still shows its full
  name, a failed Pond's error and what each button does.
- **`duckstring pond pull`**: downloads a deployed Pond's code as a project to work on, without its data: what its
  deploy uploaded, for the version its line runs or any other still on the Catchment. `--all` pulls every Pond.
  Served by `GET /api/ponds/{name}/source` (full key). Before, the only way to get a Pond's code back was
  `catchment download`, which brings the whole Catchment, data included.
- **Records on a small Catchment**: the Catchment's own PostgreSQL sets aside memory by the machine's size: 128 MB up
  to about 2 GB and 256 MB on about 4 GB (512 MB from 8 GB, as before). On a 2 GB machine 512 MB was half the memory
  budget and left Apps almost nothing, and on 1 GB it didn't fit, so an App with Records refused to start.
  `catchment records --memory` still sets it.
- **DuckDB is limited to 1.5 and 2.0** (`duckdb>=1.5,<2.1`, before `<3`): a new DuckDB minor release is added once
  Duckstring has been tested on it, where before an install could pick it up first. Trickle 0.4.1 has the same limit
  and no other change.

## 0.11.0 — 2026-12-22

A redesigned web UI, tracking of what Runs use, and memory that fits many small Ponds. Needs `duckstring-trickle`
0.4.0, as 0.10.0 did.

### The web UI

- **Canvas**: a new look for Ponds, Ripples and the lines between them, which are routed around Ponds instead of
  across them. A toolbar finds a Pond or Ripple by name, shows one pipeline at a time where the Catchment has
  several, lists what is running and waiting, and steps through failed and blocked Ponds. Right-click a Pond for its
  actions.
- **Resources**: Options has a Resources panel with the memory budget and what is using it, and a Pond's sidebar
  charts the memory and CPU of its recent Runs.
- **Sign-in**: the UI keeps its API key in an httponly cookie instead of the browser's localStorage, where an App's
  script on the same address could read it. Existing sign-ins carry over the next time the UI loads. Signing in
  covers the Catchment's Apps too, and Options has Sign out.

### Memory and resources

- **Resource tracking**: Ducks report the memory and CPU of each Run, and the Catchment samples its Apps and its
  PostgreSQL for Records. The last three Runs of each Pond keep their samples, and totals are kept by day, month and
  year. `GET /api/catchment/resources` and `GET /api/ponds/{name}/resources` give both.
- **Small Ponds share a slot**: a Pond declaring less `memory` than a memory slot now takes only what it declares (at
  least 256 MB), so several run in the room one took before. Declare a Run's peak: DuckDB's limit is what's
  declared, and a Run that needs more spills to disk.
- **Overrides without a redeploy**: `duckstring duck set POND --memory 2GB` replaces what a Pond declares, and
  `duckstring catchment settings --run-slots N --memory-budget SIZE` sets how the machine's memory is shared.
- **Idle Ducks give way**: when Runs in flight and idle Ducks would pass the machine's memory, the longest idle Ducks
  stop first.

### Other changes

- **Shared secrets**: `duckstring catchment settings --shared-secrets API_KEY` gives a secret to every Pond and App
  without declaring it in each `[pond] secrets`.
- `/api/status` gives the Duckstring version the Catchment runs, and when each running Pond's Runs started.
- Migration `048` adds resource tracking. It applies on start, and a 0.10.0 Catchment upgrades in place.

### Fixes

- A failed or killed Pond's Ripples no longer show as running in the web UI and `/api/status`, as one could when
  several of the Pond's Runs were in flight.
- `POST /api/ponds/{name}/duck` changes only the fields it's sent. Before, changing one compute setting in the web UI
  cleared the Pond's others.

## 0.10.0 — 2026-12-12

Edges: Apps served away from the Catchment, near the people using them, from files the Catchment publishes. Also
Shares, for data offered to Catchments you don't run, and a Catchment that does less itself, so it fits a small
machine and can sleep. Needs `duckstring-trickle` 0.4.0, as 0.9.0 did.

### Edges

An Edge is object storage, usually with a CDN in front of it, defined on the Catchment as Duck pools are
(`duckstring edge add NAME --storage URI`). Every App is published to every Edge at each deploy:

- **What goes there**: the App's code, its `[app] static` files with an index, and its Python environment built
  for the Edge's Python and platform (default 3.13 on x86_64 Linux, the official image's), whatever machine the
  Catchment runs on. Each deploy is a build named by its contents, and `current.json` points at the current one,
  written last. A failed upload fails the deploy unless `pond deploy --edge-retry`; a background worker publishes
  Apps deployed before the Edge was added and keeps every Edge up to date.
- **Starting from it**: `python -m duckstring.edge.boot STORAGE NAME@MAJOR` starts an App instance from Edge
  storage alone, on any machine with the Catchment's Duckstring (the official image has it). It fetches the App's
  Source data into a local cache while it unpacks, so the App's port opens with its data on disk.
- **Edge compute**: an Edge added with `--compute` runs the Apps' instances, and the Catchment runs none. The
  Catchment keeps a copy of each App's Sources in the Edge's storage, brought up to date after every Run of the
  Source; `duckstring.app.pond()` at the Edge reads the copy, and `freshness()` reports it. Visitors who reach the
  Catchment are redirected to the Edge's `--url`. With `--compute https://...`, the Catchment sends the Edge each
  App's desired state (its build, scaling, environment, Kill) and the Edge reports requests back, so Taps run; the
  contract is in Formats. With `--compute external`, you start the instances yourself: the boot's `--catchment`
  and `--edge` fetch the App's state with the Edge's token, and `--follow` keeps it on the current build through
  redeploys, restarts and Kills. See the new guide, Serving Apps from an Edge.

### Shares

A Share offers Pond lines to Catchments the source doesn't run, without them calling it.
`duckstring catchment share add NAME POND@MAJOR... --store URI` copies the lines to a store (any object-store URI
or directory) after every Run, and consumers draw them with a Share Duct
(`duckstring catchment duct share NAME STORE`). Only changed files are copied, `_trickle.json` last, so a reader
never sees part of a Run.

- **Requests**: with `--requests --fresh-within D`, a consumer can ask the source for fresher data with the Share's
  own key, and is never answered with data the source would have to run more often than `D` for. A request the
  bound holds back is kept and sent once it can be.
- **Replicas**: a consumer's `--via STORE` keeps a replica nearer to it, shared by Catchments that name the same
  one, with a lease so only one copies a line at a time, and checksums so a reader never takes a file that differs
  from the source's.
- **Edge Shares**: with `--edge`, the source keeps a second copy in an Edge's storage, for readers far from the
  store.
- **Short-lived credentials**: any object-store URI takes `credentials_url=` and `credentials_token=`, fetching S3
  keys, a Google token or an Azure SAS from that URL as they expire. Copies between two stores on the same
  credentials are made server side.

`catchment settings --share-store URI` gives every Share a default store under it.

### A leaner Catchment

- **Sleep readiness**: `GET /api/catchment/sleep` says whether the Catchment could stop now without cutting work
  short, what keeps it running, and when it next acts on its own, for a host that stops idle Catchments.
- **Ducks stop when idle**: a Duck stops 30 seconds after its Pond goes idle, whether or not the Pond has a
  recurring Refresh; before, any recurring Refresh kept every Duck running. A pool's machine stops after the pool's
  `--idle-timeout` (default 300 seconds) with no Duck on it, and starts again for the next Run.
- **Spouts delivered by the Duck**: a Spout's delivery runs on the Source Pond's Duck while it's still running,
  reading its own copy of the output, so a large delivery doesn't load the Catchment. The Catchment takes a
  delivery back when the Duck can't make it. `DUCKSTRING_SPOUTS_ON_DUCKS=never` keeps them all on the Catchment.
- **App state kept in the data root**: an App with compute of its own and `state = "local"` saves its state
  directory to the data root when an instance stops, and the next instance restores it wherever it starts.
  `[app] save_state_every` saves while it runs.
- **Small machines**: the memory held back for the Catchment itself is a quarter of the machine's memory under
  8 GB, instead of 2 GB, and the Catchment's own PostgreSQL for Records sizes its settings from the memory it's
  given.
- **Spot capacity**: `DUCKSTRING_EC2_SPOT`, `DUCKSTRING_GCE_SPOT` and `DUCKSTRING_AZUREVM_SPOT` (or Spot on a pool
  in the web UI) run VM Ducks on Spot capacity. A Duck whose machine is taken back has its Runs run again on a new
  one, reading the same Source data, without spending its retry budget. Tested against simulated cloud APIs only.

### Apps and Ponds

- **Pond secrets**: `[pond] secrets = ["NAME", ...]` gives a Pond's code (or an App's) those secrets from the
  store as environment variables, wherever its Duck or instance runs. A name set nowhere is reported at deploy.
- **Media links**: `duckstring.app.media_link(path, expires_in=3600)` makes a link anyone holding it can download a
  Media file from until it expires, without signing in and without the bytes passing through the App.
- **A loading page**: a browser opening an App that isn't running yet gets a loading page after a second and a
  half, which reloads into the App when it's ready. `[app] splash = false` turns it off.

### Tap freshness is required (breaking)

`refresh tap add` (and the API and web UI) now requires `--fresh-within`. Its old default of 0 made every query
through a busy app a Refresh back to the Inlets, so it's now a choice. Existing Taps keep their setting.

### Other changes

- The official image runs its command under `tini`, and a Duck ends at once on `SIGTERM`, so a stopped container
  no longer waits for the platform's force-kill.
- The package carries a skill for coding agents, built from this version's docs, at
  `duckstring/.agents/skills/duckstring/`, and each GitHub Release attaches it as a zip.
- Migrations `044` to `047` add Edges, Edge compute, Pond secrets and Shares. They apply on start, and a 0.9.0
  Catchment upgrades in place.

### Fixes

- A pool machine whose agent doesn't dial back within a few minutes of starting (its boot failed: a package
  install, say) is deleted, and its Ponds fail with that reason and the machine's console output; the next Run
  starts a new machine. Before, it stayed the pool's machine, every Duck sent to it failed as lost contact, and it
  kept running. VM boots retry their package installs, and a machine whose boot fails powers off after 15 minutes.
- The serving catalog includes drawn Ponds (a Duct's or a Share's), so catalog SQL on the Catchment that draws them
  can read them. Full keys see every drawn table; a read key sees one once it's exposed with `data expose`.
- Exposing or hiding a table with `data expose` takes effect at once. Before, a hidden table stayed readable with
  read keys until its Pond next published.
- `duckstring query POND.TABLE` with `--csv`, `--json` or `--parquet` writes every row; it wrote the first 10.
  `--limit` now applies to a table shown, which still shows 10 rows by default.

## 0.9.0 — 2026-11-26

Records and Media, the data Apps keep, and fixes from two showcase pipelines run unattended on 0.8.0: Melbourne's
trains every 31 seconds, and a dozen Ponds over Wikipedia page views, news and Bluesky. Needs `duckstring-trickle`
0.4.0.

### Records and Media for Apps

An App can now keep data the Catchment holds for it, which Ponds can read and the viewer can show:

- **Records** are an App's tables, in PostgreSQL. `[app] records = true` gives each major line its own schema and
  sign-in, `{name}_v{major}`, in a PostgreSQL the Catchment runs itself (started the first time an App needs it, its
  memory set aside like an App's) or one it connects to (`duckstring catchment records --use postgres://...`). The
  App gets `DUCKSTRING_RECORDS_URL`, a standard connection URL for any driver; `duckstring.app.records()` returns a
  psycopg connection, and `duckstring.app.records_pool()` a connection pool sized to what one instance may hold
  (`[app] connections`, default its `concurrency`; given as `DUCKSTRING_APP_CONNECTIONS`). Every App can read
  every other App's Records; only its own are writable.
- **Media** are an App's files. `[app] media = true` gives each line a folder on the Catchment's disk, or under an
  object-store prefix (`duckstring catchment media --use s3://...`). The App gets `DUCKSTRING_MEDIA_URL`;
  `duckstring.app.media()` is a filesystem rooted at it.
- **Ponds read them**: `pond.read_records("feedback@1.ratings")` is a relation, and `pond.media("feedback@1",
  "uploads")` lists the files with what was added or removed since the Ripple's previous Run. Both are outside
  sources: an Inlet reading them always runs when asked. With an App reading the Pond's output (and a Tap on
  itself), an App's writes flow through a pipeline and back.
- **Major versions hand over**: an App with Records or Media has one live major. A new major starts as a trial
  (Manage access only), filled with a copy of the live major's data and migrated by its `[app] migrate` command.
  `pond promote` is the cutover: the App answers 503 while the final migration runs, then the new major is live
  and the old one is retired (read-only; its address redirects). `duckstring app migrate` runs a trial's migration
  again; `duckstring app purge APP@MAJOR` deletes a line's data, which is otherwise kept, even after the App is
  removed.
- **In the web UI**, the Catalog gains an App data section: a line's Records tables in the grid (they are the
  catalog `records`, so SQL can read `records.feedback_v1.ratings` beside Pond tables) and its Media, with
  download, and upload and delete for Manage access. An App node with Records or Media has a table icon. A Pond
  can declare where its data comes from (`[pond] external = ["GDELT events", "app:feedback@1"]`), drawn as nodes.
- **Several instances, on other machines too**: `[app] instances = 3` (with `state = "none"`) lets an App grow to
  more processes as it gets busy, all sharing its Records and Media; a browser stays on the instance it reached. An
  App that declares its own compute (`[pond] duck = "M"`, a Pool, or dedicated) runs its extra instances there:
  each one dials back to the Catchment, which forwards requests to it, while it reads Pond data, Records and Media
  directly. A quiet App stays on the Catchment until it gets busy; `min_instances = 1` keeps one running on its own
  compute and the App off the Catchment entirely. It grows one instance at a time when, for 10 seconds, active
  requests reach 70% of `concurrency`, or CPU, memory or the load the App reports itself
  (`duckstring.app.report_load`, or an `X-Duckstring-Load` header) pass their thresholds (`[app.scale]`), and an
  instance stops after its `idle_timeout`. `duckstring app scale` shows and overrides it all (`--min`, `--max`,
  `--to 4 --hold 2h`), `duckstring app drain` empties one instance, and `DUCKSTRING_APP_SCALER` replaces the
  decision with your own. `/metrics` and an opt-in `app_scale` alert show what it does.
- **Spouts into Records**: a Spout to `records:` delivers a Pond's output into Records (`catalog_v1.prices`), where
  every App reads it with its PostgreSQL driver.
- **Ducks anywhere**: a Pond running on a Pool or other cloud compute reads Records directly when they listen
  beyond the Catchment's machine (verified TLS), and Media directly from an object store; otherwise through the
  Catchment.
- **Beyond this machine**: `duckstring catchment records --listen ADDRESS` lets other machines reach Records over
  TLS only (a self-signed certificate is made, or give your own); `--reader-url` prints a read-only URL for a BI tool.
- **Backups**: `catchment download` and the state backup carry Records as a `pg_dump` (restored by a fresh
  Catchment) and Media (the state backup up to 256 MB).
- **Moving them**: `duckstring catchment records move postgres://...` (or `managed`) moves every App's Records to
  another PostgreSQL, and `--postgres-version 19` moves a managed one to a new PostgreSQL major. `duckstring
  catchment media move s3://...` moves Media. Apps answer 503 while the copy is taken; the copy is verified before
  the switch and the old store is deleted after it.

PostgreSQL comes from the operating system's official packages: `duckstring install postgres` installs it (the
PostgreSQL project's apt or yum repository, or Homebrew), and the image carries it. `duckstring install` also
fetches DuckDB's extensions for a machine without internet access (`extensions`) and installs Duckstring's extras
pinned to the running version (`aws`, `dbt` and the rest).

### Each Source read up to what it had published

A Pond Run is stamped with the oldest of its Sources' freshness, and it read every append or merge table only up to
that stamp. Two things went wrong, silently:

- **A windowed Source's rows were hidden.** A Pond with a window is fresh until the window's end, so its rows are
  stamped with it, in the future. A Pond reading it beside another Source didn't see them until the window ended: in
  the transit showcase, a builder join found an empty timetable and its append output kept 2,568 observations as
  unscheduled.
- **A Sink stamped behind a fast merge Source could lose rows** once that Source folded or compacted its change
  log, which its cleanup did on the Source's own schedule, not the Sink's.

Now each Run reads each Source as it stood when the Run started, as plain tables already were, and the next Run
reads that Source's changes from there, so every change is read once. A Run also sees the rows of the Source Run
that started it, where before they waited for the next one. The Catchment records where each Run read up to
(migration `038`); the first Run after upgrading goes on from its previous Run's freshness, as before. `pond run
--incremental` reads the same way.

A Pond skips a Run when none of its Sources changed after where its last Run read them, rather than after that
Run's freshness. A Run reading a Source past its own stamp used to run once more after that Source went quiet (on
every Refresh, while a windowed Source's window was open), reading empty changes.

### Many small Runs

A Pond that runs often on small tables slowed with every Run: about half a millisecond more per Run in the transit
showcase, so a Run every 31 seconds would have outgrown its cycle within weeks. Now a Run reads what its window
needs, whatever came before:

- **A delta reads only the parts in its window,** chosen by name, where it read every part a Source had published
  and filtered them.
- **Resolving a builder's join keys** binds a Source's newest part, not all of them.
- **The change-fraction check (`p`)** takes a Source's row count from its published size hint.
- **The append fast path** (`.append()` keyed on the first source) looks up only the new rows' keys in the output's
  history. It also no longer drops every row while any key is NULL.
- **No more empty marker parts:** a merge table that loaded once and never changed gained an empty file per Run
  (11,000 a day for one showcase Pond). It keeps one.
- **A Run that calls `pond.skip()` publishes no new copy** of its plain tables or Objects. It wrote a new version of
  each, and they were all kept until the next real change.
- **Trickle's scratch views are temporary.** Every incremental write stored eight in the registry and none was ever
  removed. A Duck drops those an earlier version left.
- **Sizing a published table** for its sidecar hint takes one listing per directory, not a request per file on an
  object store.
- **Small files are combined.** Each Run that changes a Trickle table publishes a file (its new rows, or its change
  log), so a table refreshed every 31 seconds gained 2,800 files a day, and every listing grew with them. Older files
  are now combined into larger ones: 64 small files at a time, in tiers, up to the table's compaction threshold
  (256 MiB by default; `DUCKSTRING_TIER_FILES` sets the count). Nothing is consolidated: each row keeps its
  freshness stamp, so every read and delta returns the same rows, and the oldest freshness a delta can start from
  doesn't move. The files a combined file replaces stay until no Run that might still read them is in flight. A
  table holding a combined file is marked storage format 2 in its sidecar, which earlier versions refuse to read
  by name.

On the benchmark in `bench/small_runs/` (an Inlet appending 200 rows a Run, a builder join and an incremental
aggregate downstream), the downstream Run went from 88 ms at Run 100 and 198 ms at Run 300 to 56 and 66 ms.

### Checking Pond code before an upgrade

A Catchment runs one Duckstring and every Pond deployed to it runs on that version, so upgrading a Catchment upgrades
its Ponds, and code calling an API the new version removed failed only when its Ripple ran.

- **`duckstring pond check [--fix]`** names each use of a removed API with its replacement, and `--fix` rewrites the
  ones it can decide. The code is read, not run.
- **The Catchment runs the same check** on every deployed Pond when it starts (so after an upgrade), logs what it
  finds and lists it on the Pond's status (`compat`). `pond deploy` reports it as a warning.

### Append tables kept once

A Pond keeps its working copy of its tables in its own DuckDB database and publishes them as Parquet. An append
table's whole history was in both: after two days of page views, 3.7 GB in the working copy beside 3.2 GB published.

- **A publish moves an append table's older Runs out of the working copy** by the same rule that compacts a merge
  table: once the Runs still held locally outgrow twice the compaction threshold (`DUCKSTRING_COMPACT_THRESHOLD`,
  256 MiB by default), the oldest go, leaving about one threshold. They are read from their published files.
- **Reads are unchanged.** The table's name is now a view over the published files and the rows still held
  locally, so Ripple SQL, conflict checks (`on_conflict="keep_prior"` and `"fail"`) and recomputes see the whole
  history. A Pond that rebuilds its working copy brings back only the recent Runs.
- An existing append table changes to this layout at its next write.
- **A working copy that is mostly free space is rewritten when its Duck starts.** A DuckDB file never shrinks:
  deleted rows leave space it reuses but doesn't give back. Once its older Runs had moved out, `wa_views`' file
  was 23 GiB, 98% of it free. A Duck opening a working copy of at least 64 MiB that is at least half free copies
  the live data into a new file and swaps it in, before anything else uses it; a failure leaves the file as it was.
- Writing to an append table with your own SQL (`INSERT INTO`) no longer works: write through `append_table`.
- **Checking for an append table with `duckdb_tables()` no longer finds it,** since its name is a view (as a merge
  table's already was). Use `information_schema.tables`, which lists both. `duckstring pond check` and a deploy name
  each use of `duckdb_tables()` in a Pond's code: the attention showcase had it in six Ponds, deciding where to
  resume, and they reloaded data they already had.

### Fixes

- **An App's spill filled the disk.** The App handle's DuckDB spilled into `.tmp` in the deployed version's
  directory, and a stopped App left its files there: 51 GB across one showcase App's versions. Each instance now
  spills in its own directory under the line's runtime, removed when it stops, and the spill earlier processes left
  in the line's version directories is removed when the App next starts.
- **A Ripple's error was replaced by "stuck" 30 seconds after its Run gave up.** The Ripples below the failed one
  kept waiting for the Run, so the Duck never went idle, its watchdog reported the Run as stuck, and that message
  replaced the Ripple's own error on the Pond. They now stop waiting when the Run gives up; Runs pipelined behind
  it carry on.
- **A fix deployed while the broken code was retrying left the Pond failed.** A Duck on a version a redeploy
  replaced kept spending its retries on the old code, then failed the Pond after the redeploy had cleared it. It now
  gives a failing Run up at once, and the Catchment records the attempt and runs the Pond again on the new
  version, without failing it or alerting.
- **A Duck that ran a query before its first memory limit couldn't take one.** It set its spill directory with the
  limit, which DuckDB refuses once anything has spilled, so the Run failed. It is now set as the working copy opens.
- **A repair whose step failed stayed in progress for good.** Its Ponds waited as repairing, and another repair
  was refused. Running `control repair` again now runs the failed steps again, and a Catchment restarted during a
  repair carries it on (its Ponds stayed marked as repairing with nothing to finish them).
- **A redeploy waited for every Run a busy Duck had already taken.** A Duck on the replaced version worked through
  all of them on the old code (five Runs of several minutes each in the attention showcase), and switching at once
  meant a Kill. It now finishes only the Run in progress and hands the others back, and they run on the new
  version.
- **Change points inside combined files were skipped.** Once a Source's small per-Run files were combined, its
  change points (`/api/ponds/{name}/changes`, `--next-change`, a copied Puddle's history) named only each combined
  file's two ends, so a dev Catchment stepped from one end of a week of Runs to the other. The Runs inside are read
  back from their rows' stamps (append histories and change logs; a folded band's steps are gone by design).
- **Upgrading a Catchment now reaches its Ponds' environments.** A Pond with its own `pyproject.toml` ran the
  Duckstring it was deployed with until it was redeployed, so after an upgrade its Ducks ran the old version beside
  the new one and failed reading data the new one wrote. A Duck's environment is now worked out when it starts,
  for the Catchment's current Duckstring, and built then if needed (as a remote Duck already did). An App's
  instance likewise.
- **A relation with bound parameters couldn't be written** (`Values were not provided for the following
  parameters`) by `append_table`, `merge_table` or the builder: since writes name their input as a connection's own
  view, its SQL carried only the placeholders. Found by the attention showcase's `wa_chatter`, which failed every
  Run after reading for four minutes.
- **A Pond's first Run failed when Ripples ran in parallel** (`Catalog write-write conflict on create`): each
  Ripple's first Trickle write created the same table. In the showcase it failed 3 first Runs in 6, and with the
  default retry budgets of 0 the Pond stayed failed.
- **Concurrent reads in an App failed** (`Table with name _duckstring_ds_consol_0 does not exist!`), and two
  Ripples reading the same Source could see each other's version: `read_table` registered the Source's name as a
  view stored in the registry, shared by every connection. It's now a temporary view on the reading connection.
- **A Pond importing numpy at module level failed** ("cannot load module more than once per process"), and builder
  Ripples failed now and then with `KeyError: 'duckstring.trickle_builder'`. Loading a Pond's code evicted every
  module the import added; now only the Pond's own.
- **A Run a later one overtook is `superseded`, not `failed`.** When Runs queue behind a long one, a later Run can
  do the work of one still waiting, which then never finishes. It was recorded as failed ("abandoned"), so run
  history, `duckstring_pond_failures_total` on `/metrics` and a failed Pond's error all counted it as a failure.
  `/api/runs` gives the covering Run's freshness as `superseded_by`. Earlier rows are left as they were.
  Migration `036`.
- **Deploying a fix for a failed Pond left it showing running for good,** and re-ran only the Ripple that had
  failed, on output the broken version wrote. The Duck took the earlier version's completed Ripples as its own
  (the Run ledger is the major line's); a new version now runs every Ripple of the Run.
- **A Pond environment on an Azure or Google Catchment lacked its cloud's storage packages.** It got only the
  Catchment's `aws` and `lineage` extras, so a Ripple or App reaching an `abfss://` or `gs://` location through
  fsspec (an App's Media) failed. It now gets `azure` and `gcp` too.
- **Stopping the Catchment could fail an App**, which the restarted Catchment then showed failed until woken.
- **Less log noise:** with the Flock off, no engine is looked for (`flock: engine 'starrocks' could not be
  checked` repeated through every Run), an engine that can't be checked is reported once, and a first Run's
  `no published base at or below 0001-01-01` is a debug line.
- **`append_table` from Python data** (`con.from_arrow`, a registered DataFrame) failed in a Pond's registry on
  DuckDB 2.0 ("it reads a Python object").
- **`pond run` on an App with both `command` and `static` served no static files**: only the command ran, so every
  file was a 404 locally while a Catchment served it. The files are now served beside the command, as on a
  Catchment.
- **An App with no Sources recorded a Run every second.** Its standing Wake asked for "now" on every tick, so each
  tick passed it as a no-change Run and its run history filled. It now runs only when asked.
- **`pond remove --wipe` on an App that had ever started failed** with a database error, leaving the removal half
  done: its instances' records weren't deleted with its versions.

### Integer sums published exactly

DuckDB's `SUM` over integers is a 128-bit `HUGEINT`, which Parquet can't hold, so it was published as `DOUBLE`: a
count of 9 read as `9.0` downstream, and anything above 2^53 (about 9×10^15) was rounded without a word.

- **A major version first deployed from this release publishes it as `BIGINT`** (`UHUGEINT` as `UBIGINT`), in every
  table and Trickle file. A value outside `BIGINT`'s range fails the Run, naming the column. Lines deployed
  before keep `DOUBLE`, which their Sinks' contracts record; a new major version moves a Pond to `BIGINT`.
  `pond run` publishes `BIGINT`. Migration `037`.
- **An aggregate's state is stored exactly** in what it publishes, so a Duck that rebuilds its working database
  from published state (a fresh cloud Duck, or after losing it) carries on summing exactly. It came back as
  `DOUBLE`, and a sum above 2^53 lost its last digits.

### Declared memory is the whole Run's (breaking)

`@ripple(memory=)` and `[pond] memory` declared the memory a Ripple held outside DuckDB, and the Catchment took
it out of DuckDB's limit. Read as "this Ripple needs 12 GB", which is how it reads, it shrank DuckDB's limit
instead, and a Run that needed more than one memory slot for DuckDB failed the same way.

- **`memory` is now what the Pond's Runs need, DuckDB and Python together.** On the Catchment's own machine the
  Pond waits for the slots that cover it (one by default), and DuckDB's limit is all of them.
- **`[pond] memory` applies to SQL Ripples and dbt models too.** Before, only Python Ripples took it.
- A Pond that declared memory outside DuckDB now takes one slot fewer. Add what DuckDB needs to keep the old size.
- An App's `[pond] memory` already meant the whole App and is unchanged.

### One conflict rule for append tables (breaking)

`fail_on_conflict=False` meant two things: on `append_table` it skipped the key check and appended every row,
duplicates included; on the builder's `.append()` it dropped rows whose key was already in the table. The builder
also had no way to append without checking the table, though speed is the reason to pick an append table.

- **Both now take `on_conflict`, with the same values.** `"skip_check"` (the default) appends without reading the
  table; a declared `pk` is your promise. `"keep_prior"` drops rows whose key is already there. `"fail"` raises
  before writing when one arrives with different values. Without a `pk`, the whole row is the key.
- **The builder's `.append()` defaults to `"skip_check"`.** A change that would alter a written row is left out (and
  logged to `{name}__droplog`), so existing rows keep their values. A Run the builder has to recompute in full adds
  only the rows the table doesn't hold yet. Before, it appended every row again when the output had no `pk`.
- **`fail_on_conflict` is removed.** Passing it raises an error naming the replacement: on `append_table`, `False`
  is `"skip_check"` and `True` is `"fail"`; on `.append()`, `False` is `"keep_prior"` and `True` is `"fail"`.
- `append_table` takes `log_drops`, as `.append()` does.

### A CLI for scripts and agents

- **Without a terminal, nothing opens a live view.** `status` prints one snapshot; `refresh now`, `control wake`
  and `control force` wait for their outcome; `refresh add` prints the Refresh it added. `--view` keeps the view (`status --follow`).
  A `status` in a script used to wait out its caller's timeout.
- **`--wait [--timeout D]`** on `refresh now`, `control wake|force|rebuild` and `pond deploy`: wait until the Pond has
  done what was asked, then exit 0 if every Run it caused succeeded, 1 naming each failed Pond, Ripple and error
  (or why the Pond is failed, killed or blocked), or 2 on the timeout. `rebuild` and `deploy` wait for the next
  Run, which something must ask for.
- **`duckstring runs [POND] [--upstream] [--ripples] [--limit N] [--json]`**: Run history, with each Ripple Run's
  retries and errors.
- **`--json`** on `status` (every field `/api/status` gives), `runs`, `refresh ls` and `data ls`.
- `POST /api/ponds/{name}/refresh` returns the freshness it asked for (`requested`).

### Live and replayable Puddles

Every metric in the showcases was designed against real data outside Duckstring, because Puddles were small
generated samples and each Pond's window of them differed. A Puddle can now be the real Source, read through its
Catchment's query API (never from its files), and a local run can step through the Source's history.

- **`p.read_source(table=None)`** stands for the Source's published table on the Catchment you hydrate from. A
  Puddle can be a filter over it: `return p.read_source().filter("store_id = 7")`. The definition becomes a query
  that runs on the Catchment (`POST /api/query` with `at`), so only the rows it keeps come back. A definition that
  fetches rows into Python before writing them can't be sent there, and is refused.
- **`pond hydrate --live`** copies nothing: each run reads a Source with no definition whole, and one with a
  definition through its query, as it stood at the run's position, and its changes since the last run (`since`).
  The hydration time is recorded, and the baseline reads the Sources as they stood then. Nothing on the Catchment
  changes for a local reader.
- **`pond hydrate --as-at TIME`** copies each Source's state at that time and every change since (through a
  definition's query, so the copy holds only what it keeps). A time a Source holds nothing from is refused.
- **`pond run --incremental`** goes on from the last run, as a Refresh would: every Source reaches a target first
  (`--next-change`, the default, `--next-run`, `--most-recent` or `--to TIME`), the run is stamped with the oldest
  Source freshness, and `pond.previous_f` is the last run's. A plain `pond run` is the baseline again. A Pond with
  Sources must be hydrated before it runs.
- **`@puddle.step(target)`** writes a Source's next window, for a new pipeline with no history or past its end. It
  sees `p.previous_f`, `p.f` and `p.step`.
- **Puddle sets:** `@puddle(target, set="week")` (or a tuple), chosen by `pond hydrate --set` or per Source in a
  `puddles.toml` `[local]` section, falling back to the default set. Two definitions for one target in a set are an
  error, where the last one used to win silently. `puddles.toml` is left out of deploys by default.
- **The handle writes what a Source publishes:** `p.append_table` and `p.merge_table`, and `p.read_table` for the
  Puddle's own table. Puddle tables are published through the data plane as a Pond's are (so
  `puddles/ponds/{source}/data/{table}.parquet` is now a version directory), and a query over `read_source` is
  read as the Source's kind, so deltas over it are the Source's.
- **`GET /api/ponds/{name}/changes`** lists the times a line's published tables changed, which `--next-change`
  steps through.
- `pond puddle ls` shows how each Source is read, its set and the freshness the last run read it at.

### Puddles on a dev Catchment

A change spanning several Ponds can be tested on a Catchment of its own: deploy the Ponds under test there, and
deploy Puddles in place of the Sources that live in production.

- **`pond puddle deploy [SOURCE...] [--set S] [--from PROD [--live] [--as-at TIME]] [--force]`** deploys Puddles
  of a Pond's Sources, built from its Puddle definitions. A Puddle is the Source's line on that Catchment
  (`transactions@1`), and every Pond there reading the Source reads it. Without Sources named, each one not yet on
  the Catchment is deployed, so a second Pond sharing some Sources deploys only the rest. A Puddle already there is
  replaced once confirmed (`--force` skips the question); a Source deployed there as a Pond is refused, and
  `pond deploy` of the Source replaces its Puddle once confirmed. Whichever deploys first wins.
- **A Source can deploy a Puddle of itself:** `pond puddle deploy transactions`, run in `transactions`, builds it
  from definitions against its own name, so the Pond that knows its data best defines its stand-in, and readers
  deploy none of their own.
- **Copied Puddles** hold their data on the Catchment, published where a Draw lands, so every Duck reads them as
  any Source: written by the definitions alone (no `--from`: a wholly synthetic dev Catchment), or copied from
  production with every change after `--as-at`. `@puddle.step` definitions run past the end of a copy's history.
  **Live Puddles** (`--live`) copy nothing: their definitions are compiled to queries when deployed, and Ducks run
  them on production through their Catchment, which forwards them with the credentials stored at deploy. No Duck
  holds production's key, and nothing is read in place.
- **The definitions run in a subprocess** in the deploying Pond's environment (`python -m duckstring.puddle_build`),
  which keeps its own copy of the bundle so a Puddle can be built again. A definition that fails refuses the
  deploy, and nothing changes.
- **`refresh now POND --rewind`** resets the Ponds the Refresh reaches and runs them from the Puddles' baseline
  (also the first Run after a deploy); **`--hydrate [--as-at TIME] [--from PROD]`** builds them again with their
  definitions; **`--next-change`, `--next-run`, `--most-recent`, `--to TIME`** move them through their history as
  `pond run --incremental` does (the two share one module, and a test runs the demo both ways). A plain Refresh, or
  a recurring one, reaching a Puddle is refused.
- Routes: `GET`/`POST /api/puddles`, `POST /api/ponds/{name}/puddles/hydrate|rewind|refresh`; `/api/deploy` takes
  `replace_puddle`. `/api/status` carries `is_puddle` and `puddle` (its owner, set, mode, origin, baseline and
  position). `pond remove` removes a Puddle whole.

### Run reports

A Pond's freshness says when its Inlets last read their sources, not how old the data they read was: the attention
showcase's page views were "fresh as of 20:11" while their newest hour was 17:00. Only the Inlet knows that, so a
Ripple can now say it, and Duckstring carries it downstream.

- **`pond.report({...})`** records facts about the Run as a dict of JSON values (datetimes as ISO strings).
- **`pond.reports()`** returns the reports of every upstream Run whose data this Run read, as
  `{pond: {run_f: reports}}`, so a Pond that runs less often than its Sources sees each Run it caught up on. On an
  App's handle, everything its Sources hold.
- Reports travel with the published data (a hidden append table, `_duckstring_reports`), so they reach Ponds on
  other Catchments through Ducts and survive a lost registry. A dbt-mode Pond passes its Sources' reports on.
  Nothing in orchestration reads them, and a pipeline that never reports writes nothing.
- **Reading them:** `GET /api/ponds/{name}/reports` lists a Pond's own reports, newest Run first, or with `f` gives
  one Run's report and the upstream ones it read. `duckstring runs POND --reports` shows each Run's beside it, and
  the web UI's Run Detail shows them for the selected Run.

### Large tables in the web UI

Opening a merge table in the data viewer consolidated its whole change log for every page: on a 575M-row table
with 246M rows changed since its last compaction, each page took 30 seconds to 3 minutes.

- **The viewer shows a merge table newest first,** as its log: the rows written by recent runs, then the rest, with
  rows a later write replaced in grey and deleted rows in red. A page reads only its own rows and looks up their
  keys, so on the same table it takes under a second, and the row count is instant. A freshness window still shows
  the rows changed in it, and the exact current state is what a query of the table reads.
- **An append table is shown newest run first.**
- **A page is found by file:** each file's row count (from its footer) places the page, and only the file or
  two it falls in are read. A page 400M rows into a 1B-row table took 23 s; it takes 0.01 s.
- **Sorting a table of more than 100M rows asks first,** since a sort reads all of it.
- **A long query can be cancelled.** After a second, the viewer offers Cancel, which stops the query on the
  Catchment as well (`POST /api/query/cancel`).
- **The web UI on a phone:** the data viewer's freshness window and SQL box fold behind one bar (closed to start,
  noting when a window or query is set), its top row wraps, keeping its close button and row count on screen, and
  held landscape, the run panels fold behind a bar and the sidebar into a strip (opening when you select a Pond),
  so the graph has the screen.
- **The web UI is served with caching headers,** so a browser picks up a new UI on its next load. Without them a
  phone kept the old one after an upgrade.
- **A query consolidates a merge table once per published version** of it, where every query did it twice (and
  the viewer sends a count and then each page). The Catchment writes the consolidation beside its data, in
  `.serving-cache` (left out of `catchment download`), and keeps the changed keys apart from the new images, so
  a table that only gains rows reads as its base plus them. On the same table: 8 seconds the first time, then a
  count in under a second and a page in 0.04 s, where each took 8 to 12 seconds.

### Other changes

- **Queries as of a time:** `duckstring query --pond POND --at TIME` (and `at=` on the Python client's `query`,
  `at` on `POST /api/query`) reads a Pond's tables as they stood then: each plain table at its version at or before
  it, each Trickle at its rows up to it. With `--since TIME` as well, the result is the query's change between the
  two times, each row weighted `+1` or `-1` in `_duckstring_d`, so a filter over a large table sends only the rows
  it keeps that changed. A Trickle that holds nothing from before the time is refused; a plain table whose version
  then is gone is read at its newest, with a warning.
- **A failed Ripple is retried once by default** (`immediate_retries = 1`), within the same Run. A transient error,
  such as a race on a Pond's first Run or a fetch that timed out, left the Pond failed until someone cleared it.
  It applies to a Pond line's first deploy; a line already deployed keeps its budget, and `pond.toml` or
  `control failure-budget` can set 0. An App is likewise started once more after its process exits before it fails.
- **`compact_threshold=` on the builder's `.merge()`**, as on `pond.merge_table`: a builder's output can fold its
  change log at its own size, where only the Catchment-wide `DUCKSTRING_COMPACT_THRESHOLD` reached it.
- **A builder can start from a table a parent Ripple wrote:** `pond.trickle("own_table")`, with the table's
  changes read from the Pond's working database, as does `pond.read_delta("own_table")`. Before, a table had to
  reach the builder through another Pond, so a Pond boundary was forced where none was needed.
- **`pond.is_new(name)`** (and `is_new` on Trickle's standalone host): whether one of the Pond's own tables holds
  nothing written before this run. A Ripple that applies changes by hand gets only the latest window when it is
  added to a Pond that has already run, or when its output is deleted to refill it, and wrote a partial table.
  Checking `delta.is_full or pond.is_new("output")` fills it from the Sources' full state; it stays new on a retry
  of the run that first wrote it. The builder already checks its own output.
- **The builder's `.filter()` and `.mutate()` take bare column names** when only one source has the column, as
  `on` and `.aggregate()` do; `alias.col` was needed even with one source. A bare name two sources have raises a
  `BuildError` saying to qualify it.
- **`pond puddle ls|show|query` see append and merge tables,** read as a Sink reads them.
- **An App's static files are sent with `Cache-Control: no-cache`,** so a cache in front of the Catchment
  revalidates them after a redeploy.
- **An App's `pond.freshness()` has `changed`:** when each Source's data last changed. A Source's freshness moves
  on every Run, so an App rebuilding a cache on it rebuilt every Run.

### Documentation

Apps have their own section in the Guides: Building Apps, Records and Media (keeping an App's data, reading it in
Ponds, handing it to a new major version, and running the PostgreSQL behind it) and Scaling Apps. The Reference
covers the new `[app]` keys and `[app.scale]`, the App handle's Records and Media functions, `pond.read_records` and
`pond.media`, `duckstring app scale|drain|migrate|purge`, `duckstring catchment records|media`, the new
`duckstring install`, the `records:` Spout destination, and the new routes, metrics and environment variables.

## 0.8.0 — 2026-11-11

Apps, cloud compute on Azure and Google Cloud, and Databricks and BigQuery in both directions: reading from
Databricks, delivering to it, and sending large recomputes to a Databricks or BigQuery warehouse. Still needs
`duckstring-trickle` 0.3.1.

### Apps

An **App** is an Outlet that serves HTTP from the Catchment: a dashboard, a Streamlit or Dash app, a small API or
static files, next to the data it reads. Declare `[pond] type = "app"` and an `[app]` table (`command` and/or
`static`) in `pond.toml` and deploy it like any Pond.

- The Catchment starts an instance on the first request to `/apps/{name}/v{major}/` (`/apps/{name}/` redirects to
  the newest major), forwards HTTP and WebSockets to it, and stops it after `idle_timeout` (default 30 minutes)
  with no requests, on a redeploy, Kill or removal. Requests need an API key at any level (a bearer token, or a
  sign-in page that sets a cookie) unless the Catchment is open.
- App code reads its Sources with `duckstring.app.pond()`, a read-only Pond handle. A Source keeps the version a
  request may be reading until its response is sent (`pond.hold()` covers reads outside a request).
- Refreshes and Taps work as on any Outlet. An App's Tap has no key: it runs on each request (at most once a
  second), so the App's Sources stay fresh while people use it.
- `[pond] memory` is set aside from the memory budget while an instance runs, and the run slots share the rest.
- An App's state directory reaches `catchment download` and the state backup only through its `[app] download`
  command.
- `duckstring pond run` in an App's directory serves it locally against its Puddles.
- `duckstring app instances|logs|restart`, and the matching routes under `/api/ponds/{name}/app/`. In the web UI an
  App has its own node (state, data age and an Open button), Sidebar panel and instances panel with logs.
- Apps run on the Catchment's machine only. Migrations `034` and `035`.

### Cloud compute on Azure and Google Cloud

Cloud compute was AWS only. A Catchment now runs remote Ducks on the cloud its data root is on:

- **Azure**: an `az://` or `abfss://` data root, Ducks as Container Apps job executions (the default backend, sized
  like Fargate tasks) or one Azure VM per Duck (`azurevm`), under a user-assigned managed identity.
- **Google Cloud**: a `gs://` data root, Ducks as Cloud Run job executions (the default) or one Compute Engine VM
  per Duck (`gce`). A Catchment on Cloud Run can stay private: Ducks send an identity token from their service
  account.
- Azure Blob Storage, ADLS and Google Cloud Storage also work as Spout destinations and DuckLake data paths, and
  both halves of a data root (DuckDB and the file listing) now authenticate the same way. Before, an `abfss://` root
  was accepted but DuckDB never authenticated, and a keyless `gs://` root signed Google requests with AWS keys.
- The Duck image is published per cloud, `ghcr.io/duckstring-dev/duckstring:{version}-aws`, `-azure` and `-gcp`,
  with that cloud's DuckDB extensions built in. Cloud Run can't pull from ghcr.io: use an Artifact Registry image
  or a remote repository proxying ghcr.io (`DUCKSTRING_CLOUDRUN_REGISTRY`).
- VMs on both clouds are deleted by the Catchment once their Duck exits (a stopped VM is still billed).
- The web UI's cloud menu, credentials form, pools and dedicated Ducks follow the Catchment's cloud.
- New guides: Cloud Compute on Azure and on Google Cloud. Extras `azure` and `gcp`.

Upgrading:

- **One cloud per Catchment.** Remote Ducks run only on the data root's cloud: a `gs://` root with AWS credentials
  no longer enables Fargate Ducks, a pool must use a backend on the Catchment's cloud, and a pool left on another
  cloud by a data-root change runs on the Catchment's machine with a warning.
- The bare `:{version}` image tag is the AWS image, as before.

### Databricks and BigQuery

- **Reading from Databricks.** `duckstring.databricks.table()` reads a Unity Catalog table (from its storage with
  credentials Unity Catalog vends, else through a SQL warehouse), and `files()` reads a Delta table or Spark's
  Parquet output from a Volume. Each returns an Input with `version`, `changed`, `read()` and `added()` (only what
  was added since the last run), and the read position survives a Duck rebuilding its registry.
- **A Databricks Spout** (`databricks://HOST/catalog.schema?warehouse=&volume=`) delivers any table to a Delta
  table through a Volume and a SQL warehouse, exactly once, with no external location.
- **Change files** (`mode=changes`) land each delivery as Parquet change files and a manifest on any object
  store, `file://` or Volume path, for a downstream job to apply; `duckstring.landing` reads them back.
- **A Catchment as a Databricks App** keeps its data root and state on a Volume through the Files API (an App
  doesn't mount `/Volumes`), and comes back whole after a compute restart.
- **The Flock** can send large recomputes to BigQuery and Databricks SQL, each measured against a real warehouse.
- Reading a table from its storage, and `files()` of a Delta table, need DuckDB 2.0 (1.5's Delta reader can't
  read a version). On 1.5 a table is read through the warehouse.
- New guide: Running Duckstring on Databricks.

### Other changes

- **A Postgres Spout delivers any table.** It used to need a merge Trickle; an append Trickle's new rows are now
  inserted and a plain table is replaced whole, as for DuckLake.
- **`refresh now --fresh-within D`** (`fresh_within_ms` on the route, a ▾ beside Refresh Now in the web UI) asks for
  data no older than `D`, so Ponds already that fresh don't run. A Tap's Refresh asks the same way with its
  `--fresh-within`, so an app on a small Pond off a daily pipeline no longer re-runs it from its Inlets.
- **An Inlet's freshness is when its Run starts** (a windowed one, its window's end), never the time it was asked
  for. Every request is still met.
- **The Postgres wire works with Npgsql** (the .NET driver many BI tools bundle): type loading, binary results and
  parameters, session commands, and TLS (`DUCKSTRING_SERVE_PG_TLS_CERT`/`_KEY`). Numerics longer than 28 digits are
  no longer rounded.
- **`catchment connect --header-command 'Name: command'`** takes a header's value from a command (`databricks auth
  token`, `gcloud auth print-identity-token`), cached until the token expires and run again on a 401.
- The memory budget takes a container's memory limit when it's lower than the machine's.
- The timing chart plots data age beside the run interval and duration.

### Fixes

- **A Sink could find its Source's table version deleted** while it read it, when a new pipeline's first
  Runs overlapped (as under a continuous Refresh): a Run dispatched before its Pond had ever published kept only
  its own version. Every version is now kept until the Pond has published once.
- **Moving a Pond to other compute while its Duck was running** left a Run showing running for good. The old Duck
  now finishes what it holds and the new one starts once it has gone, as for a redeploy.
- **A dedicated EC2 Duck ran on Fargate,** and saving a dedicated Duck dropped its size.
- **A registry older than its published state** (an older state backup restored under a newer data root) is set
  aside and rebuilt from the published data, rather than publishing stale state.
- `pond run` finds commands a Pond's environment installs.

Upgrading:

- **Redeploying the version a line runs is refused** (409) without `pond deploy --force`: a running Duck kept the
  code it had loaded while its directory was replaced. Bump the version instead. An App is exempt.

## 0.7.1 — 2026-10-27

Faster incremental runs, a machine's memory shared out between its Ducks, and fixes for three ways an incremental
pipeline could publish a wrong answer. Needs `duckstring-trickle` 0.3.1.

### Fixes

- **Overlapping runs applied a change twice.** When a Pond Run started while an earlier one was still running (as
  a continuous Refresh often does), both read the same Source changes, and the Trickle builder and incremental
  aggregates applied them twice. Each Ripple now reads from its own last completed Run.
- **A run with nothing new to do could overtake one still running,** so the Ponds downstream never read that run's
  change. A run that would pass now waits for the run before it to finish. A failed run's retry also no longer
  passes over the change it failed on.
- **A Sink could lose rows while its Source compacted.** A Sink reading a Source as of an earlier run, while the
  Source folded or compacted its tables, missed the rows changed in between, and a Draw taken mid-publish could ship
  part of a run. Every read now names the files of one committed snapshot (the sidecar is written last, as the
  commit), and superseded files are removed only once no reader can still pick them.
- **Aggregate groups with a NULL key** fell out of date in incremental runs.
- **A Run dispatched to a Duck that was shutting down** after going idle waited for a Duck that never polled again,
  and failed as a dead Duck. A fresh Duck now takes it.
- **The first rows of a merge table could hang on DuckDB 2.0.** `duckstring query POND.TABLE`, or any `LIMIT` over a
  merge table, never returned once more than 65,536 changed rows had built up since its last compaction, while the
  whole table read in a second. It's a DuckDB 2.0 deadlock (duckdb/duckdb#27925), which Trickle 0.3.1 avoids.
- **A Duck's first copy to S3 could fail** on a half-imported module when its S3 client was first built
  concurrently; a failed copy is now retried once.

### Memory slots

Each Pond runs in its own DuckDB process, and each sized itself as if it had the machine (DuckDB's default is 80%
of RAM), so several running at once could overcommit memory until the kernel killed one. A machine's memory budget
(`DUCKSTRING_MEMORY_BUDGET`, by default 80% of RAM less 2 GB) is now divided into slots (`DUCKSTRING_RUN_SLOTS`,
default 4). A Duck gets its slots' share as DuckDB's memory limit when it starts work and drops to a small idle
limit when it has none (`DUCKSTRING_IDLE_MEMORY`, default 256 MB), and a Pond that's ready to run with no slot free
waits its turn, first come first served, shown as "Waiting for memory" in the web UI and `waiting` on
`/api/status`. A Pond running alone takes the spare slots too. A Python Ripple that holds data outside DuckDB
declares it, `@ripple(memory="6GB")` or `[pond] memory` in `pond.toml`, and takes the slots that cover it. A Run that
runs out of memory is retried once with every slot. On the TPC-DS benchmark this halved peak memory with no change
in run times.

Upgrading:

- With more than four Ponds running at once on one machine, some now wait for a slot. Set `DUCKSTRING_RUN_SLOTS`
  to the number that run together to avoid that, or to `0` to turn slots off.
- Migration `033` adds the declared memory to each Ripple.

### Faster incremental runs

On the TPC-DS benchmark at 1 TB, a change of new sales now takes 12.9 s (from 21.7), and a mixed change 37.5 s
(from 44.9). The main changes:

- A change that only adds rows (an append Trickle, or a merge window that only inserted new keys) is written without
  consolidating it, and a join whose other side didn't change reads that side once. `Delta.insert_only` reports it.
- A builder run reads only the current states its terms use.
- An incremental min or max rescans a group only when a removed row may have held its extreme.
- An aggregate's published state is written as its change each run, rather than in full.
- A merge table's first load goes straight to its base, and a large append run is published as chunks written in
  parallel.
- A Ripple's windowed Source change is read once per run, and the change-fraction check counts a Source's rows from
  metadata.
- A Duck collects a new job as soon as it's queued, rather than at its next poll, so each pipeline stage starts at
  once.

### Trickle 0.3

`Context.apply_zset` takes `insert_only`, which the builder passes for a change that only adds rows, so a host
must accept it. Duckstring 0.7.1 requires Trickle 0.3.1; 0.7.0 stays on Trickle 0.2. `Delta.insert_only` is new.
0.3.1 fixes a `LIMIT` over `reconstruct_sql` that never finished on DuckDB 2.0 (its consolidation CTE is now
`NOT MATERIALIZED`).

## 0.7.0 — 2026-10-22

A single trigger, Refresh, replaces Tap, Wave, Pulse and Tide, and a Tap is now an app's access point to a
Pond. Also DuckDB 2.0 support and Spouts that deliver to a DuckLake. The old trigger commands and routes are
removed with no compatibility period, so read each section's Upgrading notes. Needs `duckstring-trickle` 0.2.1.

### One trigger: Refresh

Tap, Wave, Pulse and Tide are replaced by a single trigger, **Refresh**, which asks for a Pond's data to be at
least as fresh as now. A recurring Refresh repeats it:

- `duckstring refresh add reports --every 1d`: a day after the later of the last request and the last refresh of
  the data (the old Tide).
- `duckstring refresh add reports --every 1d --start 06:00 [--on MON,TUE,WED,THU,FRI] [--until T]`: at set times,
  on a window's grid, whatever else refreshes the Pond. New. A Catchment that was down asks once, for the latest
  occurrence, when it returns.
- `duckstring refresh add reports --continuous` (or `--every 0s`): as fresh as the pipeline allows, paced to its
  slowest step (the old Wave).

`duckstring refresh now reports` refreshes once (the old Pulse). A Pond can have any number of scheduled Refreshes and
one `--every` or continuous Refresh; `refresh ls` lists them with when each next asks, and `refresh rm` removes
one. In the web UI, a Pond's trigger buttons became a Refresh section (Refresh Now, and Recurring Refresh for
Continuous, Every N and schedules), and its recurring Refreshes and Taps are listed in a strip at the bottom of its
box on the canvas.

Upgrading:

- **Existing Waves become continuous Refreshes and Tides become `--every` Refreshes** (migration `031`).
- **`POST /api/ponds/{name}/refresh` changed meaning.** It used to mark a Pond for a rebuild; it now refreshes the
  Pond (at `demand` level). The rebuild flag moved to `POST /api/ponds/{name}/rebuild`, and the command to
  `duckstring control rebuild` (and the batch operation `refresh` to `rebuild`).
  Scripts that called `/refresh` for a rebuild need updating.
- **Pull is gone from the engine.** A Tap's "anything newer" request no longer exists: a Refresh always asks for
  data as of now. Wake now runs once if the Sources are fresher at that moment, rather than waiting for them.
- `duckstring trigger window POND add|list|remove` is now `duckstring window add|ls|rm POND`.
- **The old commands and routes are removed, with no compatibility period**: `duckstring trigger …`, `control
  refresh`, `do --refresh`, and `POST /tap`, `/pulse`, `/wave`, `/tide` and `/untrigger`. Scripts need the new ones.
- **Both ends of a duct need this release.** A Draw sends no requests to an upstream Catchment older than Refresh
  (there, `/refresh` would mark the Pond for a rebuild) and logs that it needs upgrading.
- **`catchment open --tap-on-get` is removed** (it went with Tap, and fired on every reader, including the web
  UI's data viewer). An open Pond stays open. Taps, below, replace it.
- `/api/status` lists each Pond's `refreshes` (with `next_due`), `demand_f` and `rebuild_pending`, in place of
  `trigger`, `has_pull`, `target_f` and `refresh_pending`.
- The Orchestration Theory page was removed from the docs; the Scheduling guide and the `refresh` and `window`
  CLI reference cover what it said that users need.

### Taps: freshness that follows usage

A **Tap** is an access point on a Pond for one app: `duckstring refresh tap add reports --name dashboard --fresh-within
5m`. It has its own key, shown once, which reads the Pond's exposed tables (as a read-level key does) over HTTP
(`/api/query`, `/api/serve/query`), the Postgres wire or Arrow Flight, and is refused everywhere else. A query through it sends the Pond a Refresh when the newest request on the Pond, or the
data, is at least `--fresh-within` old (the `--every` clock, checked per query; `0`, the default, refreshes on every
query unless a request is already waiting), so the pipeline keeps up while the app is in use and goes quiet when it
isn't. A query is always answered at once from what is published. Queries with any other key never send demand.

- `refresh tap ls|rm|rotate POND`; the routes `/api/ponds/{name}/taps` (full). The web UI lists a Pond's Taps at the
  foot of its Refresh section, adds them in a modal, and shows a Tap's details, Rotate and Delete when clicked.
- `/metrics` gains `duckstring_tap_queries_total` and `duckstring_tap_refreshes_total`; `/api/status` lists each
  Pond's `taps` (never keys).
- **`GET /api/ponds/{name}/freshness`** says how fresh a Pond's data is: `freshness` (the point in time it
  reflects), `changed` (when its output last changed), `refreshing`, and when each table and Object last changed. A
  Tap's key can call it for its own Pond, and `Catchment.freshness()` wraps it. It replaces a route of the same name
  that the HTTP reference described as the Pond's freshness but that listed a Trickle table's run freshnesses for
  the data viewer; that list moved to `/api/ponds/{name}/tables/{table}/runs`.
- The Python `Catchment` client takes a Tap's key as `api_key`, and then needs no `pond`.
- The demo `reports` exposes `monthly_summary` (`[serve] tables`), so a Tap on it works out of the box.
- Migration `032` (`pond_tap`).

### The CLI, regrouped

The top level goes from 21 commands to 13: `status`, `query`, `get`, `refresh`, `window`, `control`, `data`, `pond`,
`catchment`, `duck`, `spout`, `secret` and `alert`. Tables and Objects are named `POND.NAME` everywhere, as in the
Python API. No old forms are kept:

| Before | Now |
|---|---|
| `query POND [TABLE] [--sql SQL]` | `query POND.TABLE`, or `query SQL [--pond POND]` |
| `serve query SQL` | `query SQL` (with `--csv`, `--json` and `--parquet` too) |
| `get POND TABLE [--path]`, `get-object POND NAME [--out]` | `get POND.NAME [--out]` |
| `objects POND`, `serve status` | `data ls [POND]` (with each table's exposure and last change) |
| `delete-table POND TABLE`, `delete-object POND NAME` | `data delete POND.NAME` |
| `serve expose POND TABLE` | `data expose POND.TABLE` |
| `lineage [POND] [--table T]`, `trace POND.TABLE` | `data lineage [POND[.TABLE]]`, `data trace POND.TABLE` |
| `serve promote POND` | `pond promote POND` |
| `puddle ls\|show\|query` | `pond puddle ls\|show\|query` |
| `catchment open\|close` | `catchment duct open\|close` |
| `do PONDS --kill …` | `control kill PONDS …`: every `control` verb takes several Ponds and `--all`, `--tree`, `--between`, `--downstream`; `--wipe` is `control wipe`, `--remove` is `pond remove` |

`POST /api/serve/query` takes a `format` (`csv`, `json` or `parquet`) to return a file.

### Orchestration

- **Requests that arrive faster than the pipeline can serve them are paced to its slowest step** (the throttle),
  always on, with no setting. A step that receives two requests during one run is held there, and one request goes
  upstream each time it starts a new run.
- **A Refresh no longer refreshes an optional Source after its first build.** Demand propagates only to a Pond's
  required Sources: a Pond never waits for an optional Source, so asking it ran it for nothing. An optional Source
  that has never run still gets one request, so its Sink has output to read, and a Pond whose Sources are all
  optional still asks every one of them. If an optional Source needs a cadence of its own, give it its own Refresh.
- **A repeat request for the freshness a Pond is already running is ignored.** It used to start a second
  Run at the same freshness, which the no-change skip then completed as a pass, ending the Run in flight
  early. A duct re-sending its downstream's request could cause it.
- **A join's Sources read together under saturation.** When some of a Pond's Sources are throttled and others
  aren't, its requests reach the faster Sources only once the throttled ones start their next run, so a join
  isn't held back by a fast Source that read early.
- **A Pond already throttled through another Refresh's Source still sends its first request.** It used to hold
  that request until its own first completion, which the request itself was needed for.
- **Sleep keeps other Ponds' demand.** Sleeping a Pond (or a path with `--upstream`) clears its own demand, but a
  pending request from another Pond it was serving is now sent to it again; before, that request stranded.
- **Demand is no longer lost at a halted Source.** A Pond that stops being blocked (after Clear, a recovery or a
  redeploy) re-sends its newest unmet request upstream. Before, a request waiting on a Source whose Run had failed
  or been killed stranded after Clear until something else demanded the path.

### Redeploys and contract failures

- **A redeploy takes effect while a recurring Refresh keeps the Pond busy.** A warm Duck used to keep running the
  code it started with until it went idle, which a continuous Refresh never let it do, so a fix redeploy changed
  nothing. A Duck now says which version it runs when it asks for work; a Duck on a replaced version finishes the
  Runs it holds and exits, and a Duck on the new version picks up the next Run.
- **A Run in flight across a redeploy is recorded against the version that started it.** Its events were recorded
  against the new version, which the database refused, and the Duck retried the refused event forever: the Pond
  showed as running for good, and nothing it did afterwards was recorded.
- **A contract violation fails the Pond.** The Duck reported the Run's last Ripple as a success before it found the
  output broke the version's contract, so the Catchment counted the Run done and dropped the failure that followed:
  the Pond never showed as failed, and its Sinks ran on output that was never published. A Duck from before this
  release still reports the old way, so redeploy Ducks with the Catchment.

### DuckDB 2.0

Duckstring and Trickle support DuckDB 2.0 as well as 1.5 (`duckdb>=1.5,<3`). DuckDB 2.0 needs Python 3.11 or
newer, so on Python 3.10 DuckDB stays at 1.5.

Upgrading:

- **Ripple code may need a change.** In DuckDB 2.0 a query run with `execute()` holds its connection until its rows
  are read to the end, so `pond.con.execute(...).fetchone()` followed by another statement fails, and relations
  no longer have `fetchone()`. Read with `fetchall()`. A Pond whose lock keeps DuckDB 1.5 stays on 1.5 while the
  Catchment runs 2.0, so Ponds can move over one at a time.
- A column that is NULL in every row and has no other type (`SELECT NULL AS note`) is published as `INTEGER`, as
  DuckDB 1.5 typed it. DuckDB 2.0 would give it its own NULL type, which refuses later values.
- Tables written with `if_changed=True` republish once after the upgrade, since change fingerprints are tied to
  the DuckDB version.
- A Pond database written by DuckDB 2.0 can't be opened by 1.5. A Pond moved back to 1.5 rebuilds its database
  from what it published, as it would after losing it.
- On DuckDB 2.0 an integer `//` or `%` by zero raises. A Flock job on StarRocks now fails in the same place and
  runs locally, rather than publishing NULL.
- Trickle 0.2.1 is required.

### DuckLake Spouts

A Spout can deliver to a [DuckLake](https://ducklake.select):
`duckstring spout add reports --to 'ducklake:sqlite:/srv/lake/meta.sqlite?data_path=s3://lakehouse/files/'`. The
destination is DuckDB's own attach string for the lake (SQLite, Postgres or DuckDB catalogs), with `data_path`,
`schema` and the data path's credentials as options. Any table can be delivered: a merge Trickle by its primary
key, an append Trickle's new rows, a plain table replaced whole. A run's tables go in one transaction, so the
lake gains one snapshot per delivery, authored `duckstring`. Delivery is exactly-once. Duckstring never
migrates a lake's catalog, and leaves compaction and snapshot expiry to the lake's owner.

Also for Spouts:

- `spout resync` now re-delivers in full to Postgres too. Before, a destination that keeps its own record of
  what it has received (Postgres) treated a resync as already delivered.
- A Postgres table first filled by a full load no longer gains a `_duckstring_f` column that later deliveries
  left empty, and a column a table gains is added to the destination table.
- A Spout delivering all of a Pond's tables no longer delivers a merge Trickle's changelog as a table of its own.

### Contract checks on remote Ducks

A merge or append Trickle with an integer `SUM` column failed its version contract on the first run of a fresh
Duck (every run on Fargate, EC2 or a pool, after its idle shutdown). `SUM` of an integer is `HUGEINT`, which
Parquet stores as `DOUBLE`, so a Duck that rebuilt its database from what it had published held `DOUBLE` where the
contract had recorded `HUGEINT`. The check now compares types as published. Before this release, contract
failures found at that point were dropped without a trace, which hid it.

### Documentation and Playground

The Concepts and Guides have screenshots and recordings of the web UI and the Playground, and the landing page
leads with the Playground. The Playground has a `chain` example (`?example=chain`), the 1 s → 3 s → 1 s chain the
Orchestration page uses.

## 0.6.1 — 2026-10-08

### Performance

- **Clustering uses a rank-Hilbert order.** Interleaved `cluster_by` columns are now mapped onto a
  Hilbert curve instead of a Morton (Z-order) curve, which on TPC-DS reads 20 to 40% fewer rows for a
  filter on one clustered column at the same cost. Each column's rank is found by binary search over
  quantile boundaries computed in one pass (approximate on tables over ten million rows), replacing
  window functions that sorted every row once per column: on 288 million rows the old encoding filled
  60 GiB of spill and failed, and the new one adds a few seconds to the sort. Equal values now always
  share a bucket, so the order is deterministic for tables under ten million rows (above that, the
  approximate boundaries can shift slightly between rewrites). `cluster_bits` is rounded up to a
  multiple of the number of columns. A table already clustered is reordered at its next compaction.

## 0.6.0 — 2026-10-05

SQL Ripples, clustering, Pond environments and a simpler data plane. The Iceberg plane is gone: every
Catchment now publishes versioned Parquet, which pins each run's Source reads and costs a third of the
export time. See "Upgrading" at the end.

### Building Ponds

- **SQL Ripples**: a Ripple can be one `SELECT` in a file, declared in `pond.toml` under
  `[ripples.NAME]` with its `parents`, the Source tables it `reads`, and how it writes (`overwrite`,
  `merge` or `append`). Nothing is inferred from the SQL; each query is checked against its declaration
  at deploy, so a forgotten parent is refused instead of silently reading the previous run's table. SQL
  and Python Ripples mix freely (`@ripple(parents=...)` now takes names), and column lineage is
  recorded for SQL Ripples too. `duckstring pond demo --sql` shows the default pipeline in SQL.
- **Static tables**: files shipped with a Pond's code, declared under `[static.NAME]`, are read-only
  tables every Ripple can query.
- **Pond environments**: a Pond with a `pyproject.toml` and `uv.lock` runs in its own environment, built
  at deploy on the Catchment and by cloud and Pool Ducks on their own machines. A missing or stale lock,
  or code that won't import, now refuses the deploy with the reason (an import error used to register no
  Ripples).
- **`.pondignore`**: chooses which files a deploy uploads; by default `puddles/`, `.env` files, hidden
  directories and caches stay behind.
- Names containing dots can be referenced with backticks (``sales.`daily.v2` ``).
- A merge Trickle's name is a view over its current state, so plain SQL in later Ripples reads what
  `read_table` returns.

### Performance

- **Clustering**: `cluster_by` on `merge_table`, the builder's `.merge()`, `write_table` and SQL Ripples
  orders a table for reads that filter on those columns. One column sorts; two or more are interleaved
  with a rank-Morton order (each column's quantile ranks, bit-interleaved), so every listed column
  prunes, skewed ones included. A merge table's compacted base is now ordered by its primary key by
  default instead of by freshness, which no read could use.
- A merge table's warm tier is read where it's published instead of being copied into a fresh Duck's
  database, and is no longer also re-published in full on every export.

### Data plane

- **Versioned overwrite tables**: each run publishes a plain table as a new immutable version, and a
  Sink run reads the version its Source had published when the run started, even if the Source publishes
  again meanwhile. Superseded versions are kept only while a running Sink still reads them.
- **The Iceberg plane is removed**, with `pyiceberg`, `DUCKSTRING_DATA_PLANE` and
  `DUCKSTRING_ICEBERG_KEEP_SNAPSHOTS`. It cost about three times the export time, more than twice the
  memory and over three times the disk of the Parquet plane, for interop no external engine could use.
- A registry DuckDB can't open (written by a newer DuckDB, or corrupt) is set aside and rebuilt from
  published state instead of stopping the Duck.

### Cloud and egress

- Flock settings and engine credentials travel with each run, so Fargate and EC2 Ducks can use the
  Flock; they received neither before.
- The **Duck image is published** to GHCR for amd64 and arm64, tagged with the version, so cloud Ducks
  need no image of your own unless Ponds need system libraries.
- The S3 Spout now honours `?endpoint=` and `DUCKSTRING_S3_ENDPOINT`, so it works with MinIO, R2 and
  Ceph; it used to reach only AWS. Tested against MinIO in CI.
- A failed Spout delivery is retried when its source next publishes, and a Spout or alert destination
  can be a single `${env:...}` or `${secret:...}` reference.
- A Pond Draw records its upstream's real version, so a `[sources]` pin above `{major}.0.0` deploys.
- A Duck that lost its local publish restores it from the durable layer before rebuilding, so Ponds on
  the same machine never read it incomplete; the durable copy no longer loses warm bands after such a
  rebuild.

### Correctness and operability

- **DuckDB is bounded** to the tested range, `>=1.5,<2`, and CI tests the floor and the DuckDB 2.0
  pre-release. A change to or from DuckDB 2.0's `VARIANT` type counts as breaking in the version
  contract.
- `catchment init` and `start` warn when an open Catchment binds beyond loopback, since a deploy runs code
  on the machine.
- Querying a missing table says the Pond hasn't run yet, or lists the tables it has.
- A Pool agent stopped with SIGTERM stops its Ducks.
- A Fargate or EC2 Duck shut down for being idle is replaced on the Pond's next run. Before, the Catchment
  kept the departed Duck's record, launched nothing, and failed the run as "Lost contact" three minutes
  later.
- An EC2 Duck's instance terminates when the Duck exits cleanly, instead of running, and billing, after
  the Duck has gone. A Duck that crashes leaves its instance up so its console output can be read.
- SQL Ripples that read a Source work on the DuckDB 2.0 pre-release.
- A Catchment without API keys could answer a request with 401 under load. The Catchment's database
  connection is shared by its threads, and the key check read it without the lock the engine holds,
  so it sometimes saw a key that wasn't there. Every user of the connection now takes that lock, and
  the key check is cached.
- A Duck that has heard nothing from its Catchment for an hour while idle exits, so a Duck left behind by
  a Catchment that was deleted or stopped hard doesn't run, and bill, indefinitely. Set
  `DUCKSTRING_DUCK_ORPHAN_MINUTES` on the Catchment to change the limit, or `0` to turn it off. Pool
  machines aren't affected.

### Documentation

The documentation is rewritten: Quickstart, Concepts, task-led Guides and a full Reference (Python API,
`pond.toml`, every CLI command group, the HTTP API, formats and environment variables), with the README and
landing page repositioned around Duckstring as a data engineering platform for DuckDB.

### Upgrading

- **Published layout**: plain tables are now written as `{table}__v/{version}.parquet`. Readers still read
  a Source's old single `{table}.parquet` until it publishes again, so Ponds can be upgraded in any order.
- **Leftover Iceberg files**: a data directory published by the Iceberg plane keeps a `catalog.json` and a
  `pond/` directory that nothing reads now. Delete them; on a Catchment using local-first publish with an
  S3 data root, the Persist mirror would otherwise upload them.
- **`DUCKSTRING_DATA_PLANE`** is no longer read; remove it from the environment.
- **DuckDB 2.0** isn't supported yet: installing Duckstring keeps DuckDB below 2, including in Pond
  environments that lock a newer one.
- The Catchment database migrates itself on start (one new column).

## 0.5.0 — 2026-08-03

The cloud release: a Catchment can now run its Ducks on AWS, keep its data on S3, and serve that data
over standard wire protocols. Everything below is opt-in — a Catchment with no cloud configuration
behaves exactly as it did in 0.4.0, and a `pond.toml` asking for remote compute still runs anywhere.

### Cloud compute

- **Duck launchers**: a Pond's Duck runs on the Catchment's own box (default), on **Fargate** (the
  default remote backend — serverless containers, task-role IAM), or on **EC2** (the escape hatch, for
  sizes and GPUs Fargate does not offer). Built-in **S/M/L/XL preset pools** resolve with zero setup.
- **Duck Pools**: named remote-compute pools (`duckstring duck pool add`), with per-Pond compute
  declared in `pond.toml` and overridable operationally (`duckstring duck set`).
- **The Pool agent**: one shared machine per named Pool hosting many co-resident Ducks.
- **Auto-relay**: a Catchment on a laptop behind NAT can run cloud Ducks with no manual tunnel — the
  first remote spawn provisions a small always-reachable box and holds a reverse tunnel to it.
- **Remote failures are observable**: boot output is teed to the console (EC2) / CloudWatch (Fargate)
  and the tail is attached to the Pond's failure, so a Duck that dies before dialling back still says
  why. Spawn-failure reasons (missing image, missing AMI, bad IAM) surface on the Pond rather than as a
  generic crash.
- Per-provider **startup grace** so a cold machine is not judged by the steady-state silence window.

### Data plane on S3

- A Catchment's data root can be an object store (`duckstring catchment settings --data-root s3://…`),
  with an S3-compatible **endpoint override** for MinIO/Ceph/R2.
- **Switch, adopt, or migrate** an existing plane, with a background copy and live progress.
- **Local-first publish + async Persist**: a run publishes locally and mirrors durably in the
  background, so compute never waits on the object store; `persisted_f` is the durable watermark and
  freshness gating is Pool-aware.
- **S3-resident state**: a merge base is read as a view rather than hydrated, and retention pruning is
  floor-anchored rather than inferred from absence.

### The Flock — over-envelope compute

A comprehensive `pond.trickle(...)` recompute that exceeds the Duck's memory envelope can be dispatched
to a serverless engine (**Athena** ships first), while the Duck keeps merge/diff/publish.

**DuckDB is the authority.** Dispatch decides *where* work runs, never *what* is published, enforced
structurally: an engine-owned allow-list of expressions proven equivalent on both engines (division and
CAST are excluded — the two engines genuinely disagree), a `conform` step that casts the engine's result
to DuckDB's own schema and rejects a differing column set, and degradation to local compute on any
failure. Dispatch counters ride `/metrics`, since a silently degrading Flock is otherwise invisible.

### Data serving

- A sandboxed, warm, read-only query surface over published data: catalog = catchment, schema = pond.
- **Postgres wire** and **Arrow Flight SQL** adapters, plus `/api/serve` and a CLI.
- A **Catalog UI** unifying the query surface, with role-governed access.

### Lineage

- Table-level (observed per run), column-level (static per version, with a sqlglot upgrade for SQL
  outputs), and row-level temporal provenance (`duckstring trace`).
- **OpenLineage** events emitted on run completion for catalog integration.

### dbt-mode Ponds

Deploy a dbt project as a Pond with no `@ripple` code: each dbt model becomes a Ripple with its own
freshness, failure and retry tracking, and `ref()` becomes the intra-Pond graph. Opt in with the
`duckstring[dbt]` extra.

### Correctness and operability

- **Version contract**: a lossless widening of a column type is accepted (a data-dependent branch could
  legitimately wedge a live Pond permanently); `reset-contract` is the escape hatch for a genuine
  narrowing; contract failures carry a dedicated sub-reason end-to-end.
- **Reads reject a stale local publish** the Catchment knows is behind, rather than serving it.
- Pond Runs the Pond has moved past are closed rather than stranded at `running`.
- A Pool machine that disappears is detected and relaunched, instead of wedging every Pond on it.
- The **serving sandbox** no longer spills into the shared system temp — DuckDB exempts its temp
  directory from the external-access lock, which on Linux exposed everything under `/tmp` to a
  read-level user.
- An idle Duck backs off instead of polling ten times a second.
- Opt-in **re-notify cadence** for alert channels while a failure or freshness episode persists.
- Incremental object-store egress (`mode=append`) mirrors the published collection per delivery.

### Testing

- The object-store data plane runs against a **real S3 API** in CI (MinIO, which rejects unsigned
  requests — the class of bug moto cannot catch).
- Real-data demo sets: **TPC-DS** and **GHArchive** (the latter offline against a committed fixture).
- Python matrix, the dbt extra, real-Postgres egress, and frontend tests in CI.

### Documentation

- A full **AWS guide** (`guides/cloud.md`): the cloud-enable gate, the three IAM roles, security-group
  asymmetry, the AMI Python constraint, the build-your-own-image policy, and the Flock's authority rules.
- New guides for lineage, dbt-mode, and querying data.
