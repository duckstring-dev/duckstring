---
title: duckstring catchment
description: Create, register and manage Catchments.
sidebar_label: catchment
---

# duckstring catchment

Commands for creating, registering, starting and maintaining [Catchments](../../concepts/catchments.md). Registrations are stored in `~/.duckstring/config.toml`.

`-c` / `--catchment` selects a registered Catchment; see [Choosing a Catchment](index.md#choosing-a-catchment).

## Registering and starting

### `init`

```bash
duckstring catchment init --name NAME [options]
```

Creates a Catchment on this machine, registers it under `NAME`, offers to make it the default, and starts the server in the foreground. Running it again with an existing name updates the registration.

| Option | Default | Description |
|---|---|---|
| `--name`, `-n` | prompted | Name to register the Catchment under. |
| `--host` | `127.0.0.1` | Address to bind. |
| `--port`, `-p` | `7474` | Port to listen on. The web UI is served at the same address. |
| `--root` | `~/.duckstring/{name}` | Directory for the Catchment's state (its database, run ledgers and working databases). Must be a local path. |
| `--data-root` | under `--root` | Where published tables are stored: a local path or an object-store URI (`s3://`, `gs://`, `az://`, `abfss://`, `/Volumes/...`). Credentials go in the URI query as `${env:NAME}`. See [Formats](../formats.md#data-root-uris). |
| `--state-backup` | none | An object-store URI or path to copy state checkpoints to, so a Catchment on a disposable machine can recover its state. |
| `--checkpoint-every` | `60s` | How often the state database is copied to `--state-backup`. |
| `--key` | none | A single full-access API key the server requires. The registration stores it so the CLI sends it. |
| `--generate-key` | off | Generate three API keys (read, demand, full), print them once, and store the full key in the registration. Can't be combined with `--key`. |
| `--header` | none | A header sent with every request to this Catchment, as `'Name: value'`. Repeatable. |
| `--yes`, `-y` | off | Make it the default Catchment without asking. |
| `--no-start` | off | Register (and generate keys) without starting the server, for when a process supervisor will run `catchment start`. |

Without `--key` or `--generate-key`, the Catchment requires no authentication.

### `start`

```bash
duckstring catchment start NAME
```

Starts the server for a Catchment registered on this machine, with the settings it was registered with.

### `connect`

```bash
duckstring catchment connect --name NAME --path URL [--key KEY] [--header 'Name: value']
                             [--header-command 'Name: command'] [--yes]
```

Registers a Catchment running elsewhere.

| Option | Description |
|---|---|
| `--name`, `-n` | Name to register it under. |
| `--path` | The Catchment's URL. |
| `--key` | An API key to send with every request. |
| `--header` | A header to send with every request, as `'Name: value'`. Repeatable. Use it when a hosting platform authenticates requests, for example `'Authorization: Bearer ...'`. |
| `--header-command` | A header whose value a shell command prints, as `'Name: command'`. Repeatable. For a platform whose tokens expire, such as a Databricks App or a private Cloud Run service. JSON with an `access_token` (as `databricks auth token` prints) is sent as `Bearer <token>`, and so is a bare token for an `Authorization` header. The value is kept until shortly before the token expires (read from a JWT's `exp` or the JSON's `expiry`), then the command runs again; a token the Catchment refuses is fetched again once. Without a known expiry the command runs for every request. A Duct stores only the value at the time it was made. |
| `--yes`, `-y` | Make it the default without asking. |

### `list`

```bash
duckstring catchment list
```

Lists registered Catchments and marks the default.

### `set-default`

```bash
duckstring catchment set-default NAME
```

Makes `NAME` the Catchment used when `-c` is omitted.

### `disconnect`

```bash
duckstring catchment disconnect NAME [--purge]
```

Removes a registration. For a Catchment on this machine, asks whether to delete its data directory; `--purge` deletes it without asking.

## Configuration

### `settings`

```bash
duckstring catchment settings [-c NAME] [--data-root URI] [--share-store URI] [--shared-secrets NAMES]
                              [--run-slots N] [--memory-budget SIZE]
```

Shows the Catchment's cloud configuration, including whether cloud compute is enabled. With `--data-root`, sets where published tables are stored (`s3://`, `gs://`, `az://`, `abfss://` or a shared path). The data root can only be changed before any Pond has published data. The data root's scheme picks the Catchment's cloud (`s3://` AWS, `az://` or `abfss://` Azure, `gs://` Google Cloud), and cloud compute is enabled once that cloud's credentials are available to the Catchment. The output's `compute` line says whether it is, and why not.

With `--share-store`, sets where [Shares](#shares) live by default: a Share made without `--store` is kept at the share store followed by its name. Existing Shares keep their stores, and an empty value removes the setting. The output's `shares` line shows it.

With `--shared-secrets`, names secrets every Pond and App gets without declaring them in [`[pond] secrets`](../pond_toml.md#pond), separated by commas, such as `--shared-secrets API_BASE_URL,API_KEY`. Each is set in the environment of every Run and App instance as a declared secret is: from the [secret store](secret.md), else the Catchment's own environment. Names can't start with `DUCKSTRING_`, and an empty value removes the setting. The output's `secrets` line lists them and marks any set in neither place.

With `--run-slots` and `--memory-budget`, sets how the Ducks on the Catchment's own machine share its memory: the budget, such as `12GB`, divided into that many [memory slots](../environment.md#ducks) (`0` turns them off). `default` for either reverts to the environment variable or the built-in default. The settings persist across restarts and apply to Runs that start after the change. The output's `memory` line shows them.

### `rotate-keys`

```bash
duckstring catchment rotate-keys [-c NAME] [--level LEVEL]... [--yes]
```

Replaces the Catchment's API keys and prints the new ones once. The old key for each replaced level stops working. Running Ducks are unaffected, since they use a separate internal token. Needs a full-access key in the registration, which is updated with the new full key.

| Option | Description |
|---|---|
| `--level` | `read`, `demand` or `full`. Repeatable. Defaults to all three. |
| `--yes`, `-y` | Skip the confirmation. |

## Records and Media

Where Apps' [Records and Media](../../guides/records_and_media.md) live. Both settings can only change while no App line holds data there; after that, `move` copies everything to a new place. Showing the settings needs read access, and changing them or moving needs full access.

### `records`

```bash
duckstring catchment records [-c NAME] [--use TARGET] [--memory SIZE] [--listen ADDRESS] [--host NAME]
                             [--tls-cert PATH --tls-key PATH] [--reader-url]
```

Shows where Records live and, for the Catchment's own PostgreSQL, whether it's running, its PostgreSQL version, memory, listen address and TLS certificate. With options, changes them.

| Option | Description |
|---|---|
| `--use` | `managed`, a PostgreSQL the Catchment runs (the default, started the first time an App needs it; install it with [`duckstring install postgres`](install.md)), or a `postgres://` URI whose user has `CREATEROLE` and `CREATEDB`. Credentials as `${secret:NAME}` or `${env:NAME}`. |
| `--memory` | The managed PostgreSQL's memory, such as `1GB`, set aside from the memory Pond Runs share. Default 128 MB on a machine of up to about 2 GB, 256 MB on about 4 GB, 512 MB from 8 GB. |
| `--listen` | The managed PostgreSQL's listen address. Default `127.0.0.1`. Connections from beyond the Catchment's machine must use TLS. |
| `--host` | The address other machines reach it at, used in their connection URLs and the self-signed certificate. For an external PostgreSQL, the address other machines use when it differs from the Catchment's own (a private address for the Catchment, a public one for App instances elsewhere). |
| `--tls-cert`, `--tls-key` | A certificate and key to serve TLS with, as paths on the Catchment's machine. Without them, a self-signed certificate is made, whose SHA-256 fingerprint the command shows. |
| `--reader-url` | Print a read-only connection URL for a client on another machine, such as a BI tool. Needs full access. |

### `records move`

```bash
duckstring catchment records move TARGET [-c NAME] [--postgres-version N] [--yes]
```

Moves every App line's Records to `TARGET`, `managed` or a `postgres://` URI. Apps with Records answer `503`, and Spouts into Records wait, while the database is copied with `pg_dump` and restored. Row counts are compared, the Catchment switches, and the old store is deleted. A failure before the switch leaves the old store as it was. With `--postgres-version`, moves the managed PostgreSQL to that major version, installed first with `duckstring install postgres --postgres-version N`. Asks for confirmation unless `--yes` is given, and prints progress until it finishes.

### `media`

```bash
duckstring catchment media [-c NAME] [--use TARGET]
```

Shows where Media lives. `--use` sets it: `local`, the Catchment's own state directory (the default), or an object-store prefix (`s3://`, `gs://`, `az://` or `abfss://`), with credentials as for a [data root](../formats.md#data-root-uris).

### `media move`

```bash
duckstring catchment media move TARGET [-c NAME] [--yes]
```

Moves every App line's Media to `TARGET`. Files are copied while Apps run; then Apps with Media stop while what changed is copied, the listings are compared, the Catchment switches, and the old files are deleted. Asks for confirmation unless `--yes` is given.

## State

### `download`

```bash
duckstring catchment download [-c NAME] [--path DIR] [--yes]
```

Downloads the Catchment's state directory: its database, deployed code, run ledgers and working databases. Use it to back up a Catchment, or to carry its state across a platform redeploy. Shows the size and asks for confirmation first. Secrets are never included, nor are Pond environments, which are rebuilt when needed. When the Catchment has an external data root, the published tables are not included, since they're already stored there. An App's state is included only as its [`download`](../pond_toml.md#app) command writes it, and its logs aren't included. Records are included as a `pg_dump`, which a new Catchment's own PostgreSQL restores when it first starts, and Media is included as files.

Download while nothing is running: the working databases are copied as they are.

| Option | Default | Description |
|---|---|---|
| `--path` | `./.duckstring` | Where to write the state. The default is the path a platform-hosted Catchment reads on start, so the download can go straight into a deploy bundle. |
| `--yes`, `-y` | off | Skip the size confirmation. |

### `restore`

```bash
duckstring catchment restore --from URI [--path DIR] [--yes]
```

Restores state from a `--state-backup` location into a local directory, to seed a new machine by hand. A Catchment started with a state backup configured does this automatically when its state directory is empty.

| Option | Default | Description |
|---|---|---|
| `--from` | | The backup location. |
| `--path` | `./.duckstring` | The state directory to restore into. |
| `--yes`, `-y` | off | Skip the overwrite confirmation. |

### `reset`

```bash
duckstring catchment reset [-c NAME] [--clear-history] [--yes]
```

Returns every Pond to its freshly deployed state: deletes all published data and working databases and resets freshness. Keeps deployed code, Refreshes, windows, Spouts, alerts, secrets and keys. Every Duck restarts.

| Option | Description |
|---|---|
| `--clear-history` | Also delete all run history. |
| `--yes`, `-y` | Skip the confirmation. |

## Shares

A Share keeps some of this Catchment's Pond lines in a store that other Catchments read, so they can draw the lines with a [Share Duct](#duct-share) without calling this Catchment or keeping it awake. After every Run of a line, its published tables are copied into the store, sending only the files that changed. The store's layout is described in [Formats](../formats.md#shares).

### `share add`

```bash
duckstring catchment share add SHARE POND[@MAJOR]... [-c CATCHMENT] [--store URI] [--edge EDGE] [--keep D]
                               [--requests --fresh-within D]
```

Defines a Share, or changes one, replacing its lines and settings. A Pond named without a major version means its highest deployed major. A line that isn't deployed yet is copied once it is. Needs full access.

| Option | Description |
|---|---|
| `--store`, `-s` | Where the Share lives: an object-store URI (`s3://`, `gs://`, `az://`, `abfss://`) or an absolute path, with credentials as [references](../formats.md#credential-references). Defaults to the [share store](#settings) followed by `/NAME`. |
| `--edge`, `-e` | Offer it on this [Edge](edge.md), making it an Edge Share. After every Run, the Share is also copied to the Edge's storage, under `shares/NAME`, for Catchments anywhere to read. |
| `--keep` | How long the store keeps a file the Pond no longer publishes, for readers still copying it. Default `1h`. |
| `--requests` | The Share takes requests for fresher data from the Catchments drawing it. A request runs this Catchment's pipeline as a [Refresh](refresh.md) of the line does. The first time a Share takes requests, its key is printed, once: only a hash of it is kept. |
| `--fresh-within`, `-f` | Needed with `--requests`: caps how fresh a request can ask for, so requests never ask for data fresher than this age (and never make the pipeline run more often than this). `0` lets every request ask for data as fresh as it wants. |

Without `--requests`, a Share holds whatever its lines' own Refreshes produce. Changing a Share to take no requests discards its key.

### `share ls`

```bash
duckstring catchment share ls [-c NAME]
```

Lists the Shares, with their stores and each line's freshness as copied. Store URIs show credential references, never values. Needs read access.

### `share rm`

```bash
duckstring catchment share rm SHARE [-c CATCHMENT]
```

Removes a Share and deletes its files from its store, and from its Edge for an Edge Share, so Catchments drawing it stop receiving data. Needs full access.

### `share rotate`

```bash
duckstring catchment share rotate SHARE [-c CATCHMENT]
```

Replaces the key of a Share that takes requests and prints the new one, once. The old key stops working at once. Needs full access.

## Ducts

A duct lets a Catchment consume Ponds from another Catchment. Each consumed Pond appears locally as a Pond Draw, which copies its data across when it changes and passes demand back upstream. Ducts are configured on the consuming Catchment, and the upstream Catchment must be registered with the CLI.

A duct holds the upstream Catchment's credentials, so only connect Catchments that trust each other fully. A Share Duct reads a [Share](#shares) instead, and holds only credentials to read the Share's store and, optionally, the Share's key.

### `duct create`

```bash
duckstring catchment duct create UPSTREAM [-c NAME] [--sync]
```

Creates a duct from the registered Catchment `UPSTREAM` into the consuming Catchment. `--sync` also draws every Pond the upstream exposes.

### `duct share`

```bash
duckstring catchment duct share DUCT STORE [-c CATCHMENT] [--via URI] [--request URL --key REF] [--sync]
```

Creates a Share Duct, which draws from a [Share](#shares) instead of a Catchment. `STORE` is the Share's store, as an object-store URI (such as `s3://bucket/shares/open?key_id=${secret:KEY}&secret=${secret:SECRET}`) or an absolute path, with credentials as [references](../formats.md#credential-references). The Share is read straight from there, so the Catchment that shares it is never called and neither side keeps the other awake. `NAME` is how the other duct commands refer to it, and `--sync` draws every line the Share holds.

`--via` names a store near this Catchment where it keeps a copy of the Share, for a Share whose store is in another region or cloud. The copy is brought up to date only when a Draw needs newer data than it holds, and is shared with other Catchments naming the same store, each of which can write to it. A file is taken from the copy only when it matches the checksum the sharing Catchment recorded; otherwise it is read from the Share's store. For an [Edge Share](#share-add), `STORE` can be the Share's location in the Edge's storage.

A Draw from a Share Duct is as fresh as the Share. When local Ponds need fresher data, `--request` sends the request to the Catchment sharing it, with the Share's key from `--key` (a `${secret:NAME}` or `${env:NAME}` reference). Without them, the request waits until the Share catches up.

The Share is read every 10 seconds while a Draw waits on it, and otherwise every 5 minutes.

### `duct check`

```bash
duckstring catchment duct check DUCT [-c CATCHMENT]
```

Reads a Share Duct's Share now, rather than at its next check. For a notification that the Share has changed, such as an object store's write event.

### `duct add`

```bash
duckstring catchment duct add UPSTREAM POND [-c NAME] [--major N]
```

Draws one upstream Pond over the duct. `--major` (default `1`) picks its major line.

### `duct remove`

```bash
duckstring catchment duct remove UPSTREAM POND [-c NAME] [--major N]
```

Stops drawing a Pond and removes its Pond Draw.

### `duct sync`

```bash
duckstring catchment duct sync UPSTREAM [-c NAME]
```

Draws every Pond the upstream currently exposes, or every line a Share holds.

### `duct ls`

```bash
duckstring catchment duct ls [-c NAME]
```

Lists ducts and the Ponds each one draws.

### `duct destroy`

```bash
duckstring catchment duct destroy UPSTREAM [-c NAME]
```

Removes a duct and every Pond Draw it created.

### `duct open` and `duct close`

```bash
duckstring catchment duct open POND [-c NAME] [-m N | -v VERSION]
duckstring catchment duct close POND [-c NAME] [-m N | -v VERSION]
```

Run on the upstream Catchment. `open` marks a Pond as accepting demand from other Catchments, and `close` removes the mark.
