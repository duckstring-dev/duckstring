---
title: duckstring edge
description: Define the Edges that Apps' files are published to.
sidebar_label: edge
---

# duckstring edge

An Edge is object storage, usually with a CDN in front of it, where an [App](../pond_toml.md#app)'s files are published when it's deployed: its static files, its code and its Python environment. With those in Edge storage, whatever serves the Edge can answer requests for static files, and start the App's instances, without the Catchment. Edges are defined on the Catchment, as [Duck pools](duck.md#pool) are, and an App selects one by name with [`[app] edge`](../pond_toml.md#app). What goes where in Edge storage, and how an instance starts from it, is described in [Formats](../formats.md#edge-storage).

The App keeps running on the Catchment as well, which serves it at the same paths.

Every command takes `-c` / `--catchment`.

## `add`

```bash
duckstring edge add NAME --storage URI [--python 3.13] [--platform x86_64-manylinux_2_28]
```

Defines an Edge, or changes an existing one. The Catchment first checks that it can write, read and delete a small file in the storage. Every App that selects the Edge is then published to it in the background, including Apps deployed before the Edge was defined. Needs full access.

| Option | Description |
|---|---|
| `--storage` | Where the Edge keeps Apps' files: an object-store URI, as a [data root](../formats.md#data-root-uris) takes it, such as `s3://bucket/prefix?endpoint=https://host&key_id=${secret:EDGE_KEY}&secret=${secret:EDGE_SECRET}`, or an absolute directory. Credentials are [references](../formats.md#credential-references). |
| `--python` | The Python version the Edge's instances run. Defaults to `3.13`, the version in the official image. |
| `--platform` | The platform they run on, in the form uv's `--python-platform` takes. Defaults to `x86_64-manylinux_2_28`. |

An App's Python environment is built on the Catchment for the Edge's Python and platform, whatever machine the Catchment runs on. An App that pins another Python version in `.python-version` can't be deployed to the Edge.

## `ls`

```bash
duckstring edge ls
```

Lists the defined Edges, with their storage, Python and platform, and the Apps that select each. Storage URIs show credential references, never values. Needs read access.

## `rm`

```bash
duckstring edge rm NAME
```

Removes an Edge's definition. It's refused while a deployed App selects the Edge: remove `edge` from the App's `[app]` and deploy it, or remove the App, first. What the Edge's storage holds is left there. Needs full access.
