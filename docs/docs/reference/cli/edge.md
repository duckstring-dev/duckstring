---
title: duckstring edge
description: Define the Edges that Apps' files are published to.
sidebar_label: edge
---

# duckstring edge

An Edge is object storage, usually with a CDN in front of it, where an [App](../pond_toml.md#app)'s files are published when it's deployed: its static files, its code and its Python environment. With those in Edge storage, whatever serves the Edge can answer requests for static files, and start the App's instances, without the Catchment. Edges are defined on the Catchment, as [Duck pools](duck.md#pool) are. How Apps are served is the Catchment's choice, so an App doesn't name an Edge: every App is published to every Edge the Catchment defines. What goes where in Edge storage, and how an instance starts from it, is described in [Formats](../formats.md#edge-storage).

Without compute, the App keeps running on the Catchment as well, which serves it at the same paths. An Edge defined with `--compute` runs the Apps' instances itself, and the Catchment runs none: it keeps a copy of each of the App's Sources in the Edge's storage, sends the Edge the state its Apps should be in, and redirects requests for the App to the Edge's `--url`. How the Catchment and the Edge talk is described in [Edge compute](../formats.md#edge-compute). With `--compute external` you start the instances yourself, as described in [Serving Apps from an Edge](../../guides/serving_apps_from_an_edge.md).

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
| `--compute` | The Edge runs Apps' instances: the `https://` address the Catchment sends their state to, or `external` when you start them with `python -m duckstring.edge.boot`, which then fetches their state itself. Only one Edge on a Catchment can have compute. |
| `--token` | The token the Edge and the Catchment send each other, as a `${secret:NAME}` or `${env:NAME}` [reference](../formats.md#credential-references). Required with `--compute`. It opens only the Edge's own routes. With `--compute external`, the boot sends it from `DUCKSTRING_EDGE_TOKEN`. |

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

Removes an Edge's definition. Each App is taken off it, so the Edge no longer serves it, and Apps the Edge ran run on the Catchment again. The files in the Edge's storage are left there. An Edge that [Shares](catchment.md#shares) are offered on can't be removed until those Shares are removed. Needs full access.
