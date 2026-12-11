---
title: duckstring edge
description: Define the Edges that Apps' files are published to, and the Edge Shares other Catchments draw from.
sidebar_label: edge
---

# duckstring edge

An Edge is object storage, usually with a CDN in front of it, where an [App](../pond_toml.md#app)'s files are published when it's deployed: its static files, its code and its Python environment. With those in Edge storage, whatever serves the Edge can answer requests for static files, and start the App's instances, without the Catchment. Edges are defined on the Catchment, as [Duck pools](duck.md#pool) are. How Apps are served is the Catchment's choice, so an App doesn't name an Edge: every App is published to every Edge the Catchment defines. What goes where in Edge storage, and how an instance starts from it, is described in [Formats](../formats.md#edge-storage).

Without compute, the App keeps running on the Catchment as well, which serves it at the same paths. An Edge defined with `--compute` runs the Apps' instances itself, and the Catchment runs none: it keeps a copy of each of the App's Sources in the Edge's storage, sends the Edge the state its Apps should be in, and redirects requests for the App to the Edge's `--url`. How the Catchment and the Edge talk is described in [Edge compute](../formats.md#edge-compute).

Every command takes `-c` / `--catchment`.

## `add`

```bash
duckstring edge add NAME --storage URI [--python 3.13] [--platform x86_64-manylinux_2_28]
                   [--url URL] [--compute URL --token REF]
```

Defines an Edge, or changes an existing one, replacing all of its settings. The Catchment first checks that it can write, read and delete a small file in the storage. Every App is then published to it in the background, including Apps deployed before the Edge was defined. Needs full access.

| Option | Description |
|---|---|
| `--storage` | Where the Edge keeps Apps' files: an object-store URI, as a [data root](../formats.md#data-root-uris) takes it, such as `s3://bucket/prefix?endpoint=https://host&key_id=${secret:EDGE_KEY}&secret=${secret:EDGE_SECRET}`, or an absolute directory. Credentials are [references](../formats.md#credential-references). |
| `--python` | The Python version the Edge's instances run. Defaults to `3.13`, the version in the official image. |
| `--platform` | The platform they run on, in the form uv's `--python-platform` takes. Defaults to `x86_64-manylinux_2_28`. |
| `--url` | Where the Edge serves Apps, such as `https://apps.example.com`. A request to the Catchment for an App the Edge runs is redirected there. Without it, such a request gets a `503` naming the Edge. |
| `--compute` | The Edge runs Apps' instances: the `https://` address the Catchment sends their state to. Only one Edge on a Catchment can have compute. |
| `--token` | The token the Edge and the Catchment send each other, as a `${secret:NAME}` or `${env:NAME}` [reference](../formats.md#credential-references). Required with `--compute`. It opens only the Edge's own routes. |

An App's Python environment is built on the Catchment for the Edge's Python and platform, whatever machine the Catchment runs on. An App that pins another Python version in `.python-version` can't be deployed to the Edge.

## `ls`

```bash
duckstring edge ls
```

Lists the defined Edges, with their storage, Python and platform, address and compute, and the Apps published to each. Storage URIs show credential references, never values. Needs read access.

## `rm`

```bash
duckstring edge rm NAME
```

Removes an Edge's definition. Each App is taken off it, so the Edge no longer serves it, and Apps the Edge ran run on the Catchment again. The files in the Edge's storage are left there. An Edge holding [Shares](#share) can't be removed until they are. Needs full access.

## `share`

An Edge Share keeps some of this Catchment's Pond lines in an Edge's storage, for other Catchments to draw with an [Edge Duct](catchment.md#duct-edge). After every Run of a line, its published tables are copied into the Share, sending only the files that changed. Reading the Share never involves this Catchment, so it can sleep while others read. Its layout is described in [Formats](../formats.md#edge-shares).

### `share add`

```bash
duckstring edge share add NAME POND[@MAJOR]... --edge EDGE [--requests --fresh-within D]
```

Defines a Share, or changes one, replacing its lines and settings. A Pond named without a major version means its highest deployed major. A line that isn't deployed yet is copied once it is. Needs full access.

| Option | Description |
|---|---|
| `--edge`, `-e` | The Edge whose storage holds the Share. |
| `--requests` | The Share takes requests for fresher data from the Catchments drawing it. A request runs this Catchment's pipeline as a [Refresh](refresh.md) of the line does. The first time a Share takes requests, its key is printed, once: only a hash of it is kept. |
| `--fresh-within`, `-f` | Needed with `--requests`. A request asks for data no fresher than this, whatever the requester wants, so requests never make the pipeline run more often than this. `0` lets a request ask for data as fresh as it wants. |

Without `--requests`, a Share holds whatever its lines' own Refreshes produce. Changing a Share to take no requests discards its key.

### `share ls`

```bash
duckstring edge share ls
```

Lists the Shares, with each line's freshness as copied. Needs read access.

### `share rm`

```bash
duckstring edge share rm NAME
```

Removes a Share and deletes its files from the Edge's storage, so Catchments drawing it stop receiving data. Needs full access.

### `share rotate`

```bash
duckstring edge share rotate NAME
```

Replaces the key of a Share that takes requests and prints the new one, once. The old key stops working at once. Needs full access.
