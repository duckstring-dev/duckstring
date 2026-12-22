---
title: Serving Apps from an Edge
description: Run an App's instances on machines you choose, near its users, from files the Catchment publishes.
---

# Serving Apps from an Edge

An App normally runs on the Catchment, or on compute the Catchment starts for it, and every request passes through the Catchment. That suits most Apps, but an App with users far from the Catchment pays the distance on every request, and the Catchment has to be up for anyone to use the App.

An [Edge](../reference/cli/edge.md) moves the App out. It's object storage where the Catchment publishes each App's code and Python environment at deploy, along with a copy of the App's Sources that it brings up to date after every Run. An instance of the App can start from that storage alone, on any machine, and read its data there. This guide covers running those instances yourself: where they run, how visitors reach them and what the Catchment still does for them.

## Defining the Edge

The Edge needs storage that both the Catchment and the machines running the App can reach, a token they share, and the address visitors will use:

```bash
duckstring secret set EDGE_TOKEN
duckstring edge add apps --storage 'gs://acme-edge/apps' \
    --url https://apps.example.com --compute external --token '${secret:EDGE_TOKEN}'
```

`--compute external` tells the Catchment that the Edge runs the Apps' instances and that you start them. From then on the Catchment runs no instance of any App itself. It publishes every App to the Edge, keeps a copy of each App's Sources in the Edge's storage, and redirects a visitor who asks it for an App to the same path under `--url`.

The App's Python environment is built on the Catchment for the machines that run it. By default those run Python 3.13 on 64-bit x86 Linux (glibc 2.28 or later), which is what the official image has. Set `--python` and `--platform` on `edge add` if yours differ.

## Running an instance

Each instance is started by the boot command, with the Edge's token in `DUCKSTRING_EDGE_TOKEN`. It needs the same version of Duckstring as the Catchment:

```bash
export DUCKSTRING_EDGE_TOKEN=...   # the value of the EDGE_TOKEN secret
python -m duckstring.edge.boot 'gs://acme-edge/apps' sales_dashboard@1 \
    --catchment https://catchment.example.com --edge apps --follow --port 8501
```

The boot asks the Catchment which build of `sales_dashboard@1` to run and what environment it needs: the secrets the App declares in [`[pond] secrets`](../reference/pond_toml.md#pond), and for an App with [Records or Media](records_and_media.md), where to reach them. It unpacks the build's code and environment, fetches the App's Source data into a local cache, and starts `[app] command` with `PORT` set to `--port`. In the App, [`duckstring.app.pond()`](../reference/python/app.md) reads the copies in the Edge's storage, and `freshness()` reports the freshness of those copies.

With `--follow`, the boot stays running beside the App and checks the Catchment every 30 seconds. When the App is redeployed, it unpacks the new build next to the running one and then replaces the App with it. `duckstring app restart` restarts the App the same way, and a Kill stops it until the App is woken. If the Catchment can't be reached, the App keeps running the build it has. The boot exits when the App does, with the App's exit code, so run it under something that restarts it, such as systemd or a container platform.

The storage URI takes credentials as a [data root](../reference/formats.md#data-root-uris) does, with `${env:NAME}` references resolved on the machine running the boot. Without credentials in the URI, the machine's own are used, such as a Google Cloud VM's service account.

The official image has Duckstring and runs `python -m` with its arguments, so a container runs the boot directly. For `gs://` storage, use the image with Google Cloud's libraries:

```bash
docker run -d --restart unless-stopped --network host -e DUCKSTRING_EDGE_TOKEN \
    ghcr.io/duckstring-dev/duckstring:0.11.0-gcp \
    duckstring.edge.boot 'gs://acme-edge/apps' sales_dashboard@1 \
    --catchment https://catchment.example.com --edge apps --follow --port 8501
```

An App command that listens on `127.0.0.1` is only reachable from the same network namespace, hence `--network host` here. On a platform that routes to the container, make the App listen on `0.0.0.0`.

## Routing requests

Visitors reach an App at `{url}/apps/{name}/v{major}/`, the same path the Catchment serves it at, so the server behind `--url` sends each App's path to its instance. Strip the `/apps/{name}/v{major}` prefix for an App with `strip_path = true` (the default), and pass the whole path for one with `strip_path = false`, as the Catchment does (see [Addresses and paths](building_apps.md#addresses-and-paths)). With Caddy, for a FastAPI App and a Streamlit App:

```text
apps.example.com {
    handle_path /apps/sales_api/v1/* {
        reverse_proxy 127.0.0.1:8000
    }
    handle /apps/sales_dashboard/v1/* {
        reverse_proxy 127.0.0.1:8501
    }
}
```

`handle_path` strips the matched prefix and `handle` keeps it. An App with `state = "none"` can run as several instances behind the same route, with any load balancer in front.

## What the Edge doesn't do

The boot starts the App and keeps it on the current build. Everything else the Catchment does when it serves an App is left to you or isn't available:

- Nobody is signed in at the Edge. Anyone who can reach `--url` can use the App, so put access control in the App or in the server in front of it.
- [Taps](serving_apps_with_taps.md) don't run, because requests at the Edge never reach the Catchment. The App's data still follows every Run of its Sources; for data fresher than they run, give the App a [recurring Refresh](scheduling.md).
- Files in `[app] static`, the loading page and [Media links](../reference/python/app.md#media_link) are served by the Catchment and are not available at an external Edge. An App whose command serves its own static files is unaffected.
- Instances aren't started on request or scaled by load. Run as many as you need.
- Records and Media must be reachable from the Edge's machines: Records through [`catchment records --host`](../reference/cli/catchment.md#records), and Media in object storage. An App with Media on the Catchment's own disk can't run at the Edge; the boot stops with that reason.

An Edge that implements the [Edge compute](../reference/formats.md#edge-compute) contract can handle sign-in, Taps, static files, Media links and scaling itself: the Catchment sends it every App's state as it changes, and it reports requests back so Taps run.
