---
title: Formats
description: Durations, references and URIs accepted across Duckstring.
---

# Formats

Value formats shared by `pond.toml`, the CLI, the Python API and the HTTP API.

## Table and Pond references

| Form | Used in | Meaning |
|---|---|---|
| `table` | Python API | One of the current Pond's own tables. |
| `source.table` | Python API, `query`, `get`, `data`, `pond puddle show` | A table (or Object) published by the Pond `source`. |
| ``source.`name.with.dots` `` | Python API, `@puddle` targets | Backticks take a part literally, for a table or Object name containing dots. Either part can be quoted. |
| `name@major` | `control`, `/api/status` ids | One major version line of a Pond. |
| `{pond}_v{major}.table` | catalog SQL | A table in a specific major line. |
| `{pond}.table` | catalog SQL | A table in the Pond's served major. |
| `{pond}#{spout}` | `window` | A Spout, which is managed as its own node. |

An unquoted reference is split at its first dot, so `sales.daily.v2` is the table `daily.v2` of `sales`, while `daily.v2` alone is a table of the Source `daily`. Names and columns beginning with `_duckstring_` are reserved for Duckstring.

## Versions

Pond versions are semantic versions, `MAJOR.MINOR.PATCH`. In `[sources]`, a version pins a Source's major line and minimum version, and a trailing `?` makes the Source optional. See [`pond.toml`](pond_toml.md#sources).

## Durations

Used by `refresh add --every`, window `--duration`, `alert --stale` and `--renotify`, and `catchment init --checkpoint-every`.

A duration is one or more number-and-unit pairs with no spaces: `30s`, `45m`, `12h`, `1d`, `2w`, `1h30m`.

| Unit | Meaning |
|---|---|
| `s` | seconds |
| `m` | minutes |
| `h` | hours |
| `d` | days |
| `w` | weeks |

A window's `--every` takes a single pair only, such as `1d` or `12h`.

## Times

Window `--start` and `--until` take ISO 8601 timestamps, such as `2026-10-01T02:00:00+00:00`. `--start` also accepts `HH:MM`, meaning that time today in UTC. Freshness values in the API and run history are ISO 8601 in UTC.

## Credential references

Destination URIs never contain credentials directly. They contain references, resolved on the Catchment only when the credential is used:

| Reference | Resolves to |
|---|---|
| `${env:NAME}` | The environment variable `NAME` on the Catchment process. |
| `${secret:NAME}` | The secret `NAME` from the Catchment's [secret store](cli/secret.md). |

A reference can also be the whole destination, such as `${env:DATABASE_URL}` or `${secret:SLACK_WEBHOOK}`, when the entire URI is sensitive or is provided that way. Its scheme is then checked when it's resolved, at the first delivery or test, rather than when the Spout or channel is added.

A missing variable or secret fails the delivery with an error naming the reference, never its value. Any other `${...}` text is left as it is.

## Data root URIs

Where a Catchment stores published tables (`catchment init --data-root`, `catchment settings --data-root`, `DUCKSTRING_DATA_ROOT`).

| Form | Storage |
|---|---|
| a local path | A directory on the Catchment's machine. The default is under the state directory. |
| `/Volumes/...` | A Unity Catalog Volume: a local path where Volumes are mounted, such as on a cluster, and otherwise reached through the Databricks Files API with `DATABRICKS_HOST` and the Databricks credentials, as in a Databricks App. Through the Files API it holds a durable copy, and every table is read from a copy on the Catchment's own disk, restored when it starts. Needs the `duckstring[databricks]` extra there. |
| `s3://bucket/prefix` | Amazon S3 or an S3-compatible store. Needs the `duckstring[aws]` extra. |
| `gs://bucket/prefix` | Google Cloud Storage. Needs the `duckstring[gcp]` extra. |
| `az://container/prefix` | Azure Blob Storage, in the account given by `account_name`. Needs the `duckstring[azure]` extra. |
| `abfss://container@account.dfs.core.windows.net/prefix` | Azure Data Lake Storage. Needs the `duckstring[azure]` extra. |

Credentials and options are query parameters on the URI. Ducks read the data root as well as the Catchment, so a credential in a data root can only be an `${env:NAME}` reference, and the variable must be set wherever Ducks run. Without credentials in the URI, each cloud's usual credentials are used, such as an instance role, an attached service account or a managed identity.

### S3

| Parameter | Description |
|---|---|
| `key_id` | Access key ID. Without `key_id` and `secret`, the standard AWS credential chain is used. |
| `secret` | Secret access key. |
| `region` | Region. Defaults to `AWS_REGION` or `AWS_DEFAULT_REGION`. |
| `endpoint` | An S3-compatible endpoint such as `http://minio:9000`, using path-style addressing. Also settable as `DUCKSTRING_S3_ENDPOINT`. |

```text
s3://my-lake/duckstring?region=eu-west-2&key_id=${env:AWS_KEY}&secret=${env:AWS_SECRET}
```

### Google Cloud Storage

| Parameter | Description |
|---|---|
| `credentials` | A service-account key: the path to its JSON file, or the JSON itself as a reference. Without it, Google's application default credentials are used: `GOOGLE_APPLICATION_CREDENTIALS`, the service account attached to the machine, or a `gcloud auth application-default login`. `anon` reads a public bucket without credentials. |
| `key_id`, `secret` | HMAC keys. They cover reading and writing tables, but listing and small files still need Google credentials, so a data root can't use HMAC keys alone. |
| `endpoint` | Another endpoint, such as an emulator. |

DuckDB reads and writes with an access token made from the Google credentials, which is renewed while less than 40 minutes of its hour remain.

```text
gs://my-lake/duckstring
gs://my-lake/duckstring?credentials=/etc/duckstring/gcs-key.json
```

### Azure

| Parameter | Description |
|---|---|
| `account_name` | The storage account, for an `az://` URI. Defaults to `AZURE_STORAGE_ACCOUNT_NAME`. An `abfss://` URI names its account. |
| `connection_string` | A connection string. Defaults to `AZURE_STORAGE_CONNECTION_STRING`. |
| `account_key` | An account key. Defaults to `AZURE_STORAGE_ACCOUNT_KEY`. |
| `sas_token` | A shared access signature. Defaults to `AZURE_STORAGE_SAS_TOKEN`. |
| `tenant_id`, `client_id`, `client_secret` | A service principal. Default to `AZURE_STORAGE_TENANT_ID`, `AZURE_STORAGE_CLIENT_ID` and `AZURE_STORAGE_CLIENT_SECRET`. |

The first credential that is set is used, in the order of the table. With none, the Azure default credential chain is used: the `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET` variables, workload identity, a managed identity, or the Azure CLI's login.

```text
abfss://lake@acmedata.dfs.core.windows.net/duckstring
az://lake/duckstring?account_name=acmedata&account_key=${env:AZURE_KEY}
```

## Destination URIs

Where a [Spout](cli/spout.md) delivers. The scheme picks the writer.

### `file://`

```text
file:///srv/exports/sales
```

Writes `{table}.parquet` into the directory, replacing each file atomically.

A Unity Catalog Volume path, `/Volumes/catalog/schema/volume/prefix` (or `file:///Volumes/...`), is written the same way where Volumes are mounted, and through the Databricks Files API elsewhere, as for a [data root](#data-root-uris). Through the Files API a file is visible, and empty, until its upload finishes, so a reader there should follow [change files](#change-files) rather than whole-table files.

### Object storage

```text
s3://bucket/prefix?region=eu-west-2
gs://bucket/prefix
abfss://exports@acmedata.dfs.core.windows.net/duckstring?client_id=${secret:SP_ID}&tenant_id=${secret:SP_TENANT}&client_secret=${secret:SP_SECRET}
```

`s3://`, `gs://`, `az://` and `abfss://` write `{prefix}/{table}.parquet`, or with `--mode append`, the table's per-run files, older ones combined into larger files as they accumulate (each row keeps its `_duckstring_f`). They take the parameters of a [data root](#data-root-uris) in the same store, and credentials can also be `${secret:NAME}` references, since Spouts deliver from the Catchment. A `gs://` Spout that writes whole tables can use HMAC keys alone; one with `--mode append` also needs Google credentials. `s3://` also takes:

| Parameter | Description |
|---|---|
| `session_token` | An S3 session token. |
| `url_style`, `use_ssl` | Override the addressing style (`path` or `vhost`) and TLS for an `endpoint`. |

### Change files

With `--mode changes`, a `file://`, `/Volumes/...` or object-storage Spout lands each delivery as files: for each table, the delivery's changes (or the whole table), then a manifest naming those files. The manifest is the commit, so read the manifests rather than listing the table folders.

```text
orders/2026-11-09T01_00_00+00_00.parquet          changes
totals/2026-11-09T01_00_00+00_00.full.parquet     the whole table (.full.{i}.parquet when chunked)
_duckstring/manifests/2026-11-09/01/2026-11-09T01_00_00+00_00.json
_duckstring/latest.json                           the Spout's progress; leave it in place
```

Every file has the table's columns plus `_duckstring_f`, the delivery's freshness, and one more column:

| Column | When | Meaning |
|---|---|---|
| `_duckstring_op` | the table has a primary key | One row per changed key: `1` with its new row (insert or update), `-1` with its old row (delete). Across deliveries, the newest row for a key wins. |
| `_duckstring_d` | it has none | The changes as weighted rows: `1` added, `-1` removed. Across deliveries, weights add up per row. |

A whole-table file replaces what a reader holds. One arrives on the first delivery, on a `spout resync`, and when the Spout fell behind the Pond's retained history. A plain (non-Trickle) table arrives whole on every delivery.

A manifest records the delivery's position, the files per table, each table's kind (`changes` or `full`), primary key and row count. Positions order deliveries: a freshness, with `#n` added for a repeat delivery at the same freshness (a resync). The Python functions `duckstring.landing.deliveries(path, after=)` and `duckstring.landing.changes(con, path, table, after=)` read them, the second combining one table's deliveries into a single DuckDB relation.

### `postgres://`

```text
postgres://loader:${secret:PG_PASSWORD}@db.internal:5432/analytics?schema=duckstring
```

A standard libpq connection URI (`postgresql://` also works). Tables are created in the `schema` query parameter (default `public`), and delivery progress is recorded in a `_duckstring_egress` table there. Any table can be delivered: a merge Trickle by its primary key, an append Trickle's new rows, and a plain table replaced whole.

### `records:`

```text
records:
```

The Catchment's own [Records](../guides/records_and_media.md). Tables are created in a schema named after the Pond's line, `{name}_v{major}`, readable by every App. Delivery is as for `postgres://`. The Pond's name must be lower-case letters, digits and underscores, starting with a letter or underscore, and `mode=changes` isn't available.

### `ducklake:`

```text
ducklake:sqlite:/srv/lake/meta.sqlite?data_path=s3://lakehouse/files/&schema=sales
ducklake:postgres:dbname=lake host=pg.internal user=loader password=${secret:LAKE_PG}?data_path=s3://lakehouse/files/
ducklake:/srv/lake/meta.ducklake
```

The string DuckDB's `ATTACH` takes for a [DuckLake](https://ducklake.select), followed by Duckstring's parameters. Any other query parameter stays on the attach string, such as `sslmode` for a Postgres catalog written as a URI.

| Parameter | Description |
|---|---|
| `data_path` | Where a new lake keeps its data files. An existing lake uses the path it was created with. |
| `schema` | The schema tables are delivered to (default `main`). Delivery progress is recorded in a `_duckstring_egress` table there. |
| store credentials | Credentials for an object-store `data_path`, with the same parameters as an [object-storage destination](#object-storage). |

Any table can be delivered: a merge Trickle by its primary key, an append Trickle's new rows, and a plain table replaced whole. Each delivery is one transaction, so it adds one snapshot to the lake, with author `duckstring` and the Pond as `{name}@{major}` in the commit message. The catalog is never migrated. A lake created under DuckDB 2.0 uses DuckLake 1.1, which DuckDB 1.5 can't read. It needs DuckDB's `ducklake` extension, downloaded on first use.

### `databricks://`

```text
databricks://adb-1234567890123456.7.azuredatabricks.net/main.sales?warehouse=1a2b3c4d5e6f7a8b&volume=/Volumes/main/sales/staging
databricks:///main.sales?warehouse=1a2b3c4d5e6f7a8b&volume=/Volumes/main/sales/staging
```

Delivers to Unity Catalog tables in the `catalog.schema` named by the path. Without a host, it's taken from `DATABRICKS_HOST`, which a Databricks App sets.

| Parameter | Description |
|---|---|
| `warehouse` | The SQL warehouse that applies each delivery. Required unless the Catchment has `DATABRICKS_WAREHOUSE_ID`. |
| `volume` | A Unity Catalog Volume, `/Volumes/<catalog>/<schema>/<volume>`, where each delivery is staged and removed after. Required. |
| `token` | A personal access token, as a `${secret:NAME}` reference. |
| `client_id`, `client_secret` | A Databricks service principal's OAuth credentials, as references. |

Without credentials in the destination, the Catchment's `DATABRICKS_TOKEN`, or `DATABRICKS_CLIENT_ID` and `DATABRICKS_CLIENT_SECRET`, are used, and on Azure Databricks without those, a Microsoft Entra token from the Catchment's identity. The identity needs to use the warehouse, write the Volume, and create and modify tables in the schema. No external location or storage credential is needed.

Any table can be delivered: a merge Trickle as one `MERGE` by its primary key, an append Trickle's new rows, and a plain table replaced whole. An append table's rows carry the freshness of the delivery that wrote them in a `_duckstring_f` column, so a delivery repeated after a crash replaces its own rows rather than adding them again. Delivery progress is recorded in a `_duckstring_egress` table in the schema. A column the source gains is added to the table.

## Notification URIs

Where an [alert channel](cli/alert.md) sends.

### `https://` and `http://`

Posts a JSON message to the URL. The message has a top-level `text` summary alongside structured fields, so a Slack incoming webhook URL works directly.

### `mailto:`

```text
mailto:oncall@example.com,data@example.com?smtp=smtp.example.com:587&user=alerts&password=${secret:SMTP_PASSWORD}
```

Sends an email to each comma-separated address.

| Parameter | Default | Description |
|---|---|---|
| `smtp` | `DUCKSTRING_SMTP_HOST` | SMTP server as `host:port`. The port defaults to 587. Required one way or the other. |
| `from` | `DUCKSTRING_SMTP_FROM`, else `duckstring@localhost` | Sender address. |
| `user` | `DUCKSTRING_SMTP_USER` | SMTP username. |
| `password` | `DUCKSTRING_SMTP_PASSWORD` | SMTP password. |
| `tls` | `DUCKSTRING_SMTP_TLS`, else on | STARTTLS. `0`, `false` or `no` turns it off. |

## Edge storage

What a Catchment writes to an [Edge](cli/edge.md)'s storage when it publishes an App, for whatever serves the Edge. Paths are relative to the storage URI given to `edge add`.

```text
apps/{name}/m{major}/
  current.json                  the line's manifest, the only file that changes
  builds/{version}-{hash}/
    manifest.json
    code.tar.gz                 the App's deployed files
    static/...                  the [app] static directory, file for file
    static.json                 an index of static/
envs/{key}.tar.gz               Python environments, shared by Apps with the same lock
images/{version}/packages.txt   what the Edge's image installs, for a Duckstring version
```

Each deploy of an App is a build, named by its version and a hash of its contents, so a redeploy of the same version makes a new build. Nothing in a build or in `envs/` is rewritten once written, so it can be cached indefinitely. A reader resolves a line through `current.json`, which is written after everything it names. The build before the current one, and any published in the last hour, are kept for requests and instances still using them; older builds are removed at the next publish.

`manifest.json` and `current.json` are JSON objects. `current.json` is a copy of the current build's manifest, plus `deployed_at`.

| Key | Description |
|---|---|
| `format` | `1`. |
| `name`, `major`, `version` | The App line and the version deployed. |
| `build` | The build's name, as in its folder. |
| `published_at` | When the build was published, as a UTC ISO 8601 time. |
| `duckstring`, `trickle` | The versions of Duckstring and its Trickle engine the Catchment runs, which the image must match. |
| `python`, `platform` | The Edge's Python and platform the environment was built for. |
| `code` | The path of `code.tar.gz`. |
| `env` | The path of the App's environment in `envs/`, or `null` for an App without a `pyproject.toml`, which runs on the image's own environment. |
| `static`, `static_index` | The paths of the static folder and `static.json`, or `null` without `[app] static`. |
| `path` | The App's base path, `/apps/{name}/v{major}`. |
| `app` | The App's `[app]` settings: `command`, `health`, `strip_path`, `idle_timeout_s`, `memory`, `state`, `records`, `media`, `instances`, `min_instances`, `concurrency` and `stop_grace_s`. |
| `sources` | The App's Sources, as `{name: major}`. |

`static.json` maps each file's path below `static/` to its `size` in bytes, `sha256` (usable as an ETag) and `type` (a media type guessed from its extension). A directory's path is answered with its `index.html`, as the Catchment does.

An environment holds the packages the App's `uv.lock` installs, with Duckstring, built for the Edge's platform and meant to be put first on `PYTHONPATH` over the image's own environment. When `images/{version}/packages.txt` exists for the Catchment's Duckstring version, the packages it lists at the same version are left out. The official image writes this list at `/opt/duckstring/packages.txt`; an Edge's operator copies it into Edge storage.

An instance starts from Edge storage alone, on an image with the Catchment's version of Duckstring (the official image has it):

```bash
python -m duckstring.edge.boot STORAGE NAME@MAJOR [--build BUILD] [--dir DIR] [--port PORT]
```

`STORAGE` is the storage URI, a directory or an `https://` URL that serves the storage's files. It unpacks the App's code and environment under `--dir` (default `/tmp/duckstring-app`), sets `PORT` (default `$PORT`, else `8080`), `DUCKSTRING_APP_PATH` and `DUCKSTRING_APP`, and runs `[app] command` in the code's directory.
