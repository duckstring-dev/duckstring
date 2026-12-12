"""``duckstring edge``: the Catchment's Edges (plans/edge-storage.md). An Edge is storage and a CDN, with optional
compute, where an App's static files, code and environment go at deploy. Every App goes to every Edge defined. A
Share is offered on an Edge with ``duckstring catchment share add --edge`` (plans/shares.md)."""

from __future__ import annotations

from typing import Optional

import typer

app = typer.Typer(help="Where Apps are served from besides the Catchment.", no_args_is_help=True)

_CATCHMENT = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted).")


def _fmt(e: dict) -> str:
    apps = ", ".join(e.get("apps") or []) or "no Apps"
    line = f"{e['name']:<16} {e['storage']}   Python {e['python']} on {e['platform']}   {apps}"
    if e.get("url"):
        line += f"\n{'':<16} served at {e['url']}"
    if e.get("compute"):
        line += f"\n{'':<16} runs instances: {e['compute']}"
    return line


@app.command("ls")
def edge_ls(catchment: Optional[str] = _CATCHMENT) -> None:
    """List the defined Edges and the Apps published to them."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    edges = _http.get(f"{cfg['url']}/api/catchment/edges", auth=cfg).json().get("edges", [])
    if not edges:
        typer.echo("No Edges defined.")
    for e in edges:
        typer.echo(_fmt(e))


@app.command("add")
def edge_add(
    name: str = typer.Argument(..., help="The Edge's name."),
    storage: str = typer.Option(
        ..., "--storage", help="Where the Edge keeps Apps' files: an object-store URI such as "
                               "'s3://bucket/prefix?endpoint=https://host&key_id=${secret:KEY}&secret=${secret:SECRET}', "
                               "or a directory. Credentials are ${env:NAME} or ${secret:NAME} references."),
    python: Optional[str] = typer.Option(None, "--python", help="The Python the Edge's instances run (default 3.13, the "
                                                                 "official image's)."),
    platform: Optional[str] = typer.Option(None, "--platform", help="The platform they run on, as uv's --python-platform "
                                                                     "(default x86_64-manylinux_2_28)."),
    url: Optional[str] = typer.Option(None, "--url", help="Where the Edge serves Apps, such as https://apps.example.com. "
                                                          "The Catchment redirects an App's visitors there."),
    compute: Optional[str] = typer.Option(None, "--compute", help="The Edge runs Apps' instances: the https:// endpoint "
                                                                  "the Catchment sends it their state at, or "
                                                                  "'external' when you start them with python -m "
                                                                  "duckstring.edge.boot. One Edge at most has compute."),
    token: Optional[str] = typer.Option(None, "--token", help="The token the Edge and the Catchment use with each "
                                                              "other, as a ${secret:NAME} or ${env:NAME} reference. "
                                                              "Needed with --compute."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Define an Edge, or change one, replacing all of its settings.

    The Catchment checks it can write to the storage first. Every App is then published to it in the background:
    its static files, its code and its environment, built for the Edge's platform. An Edge with --compute runs the
    Apps' instances, which then never run on the Catchment; only one Edge can have compute.
    """
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    body = {"name": name, "storage": storage, "python": python, "platform": platform, "url": url, "compute": compute,
            "token": token}
    typer.echo(_fmt(_http.post(f"{cfg['url']}/api/catchment/edges", auth=cfg, json=body).json()))


@app.command("rm")
def edge_rm(
    name: str = typer.Argument(..., help="The Edge to remove."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Remove an Edge. Apps are taken off it, and any it ran run on the Catchment again; its storage keeps the files."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.delete(f"{cfg['url']}/api/catchment/edges/{name}", auth=cfg)
    typer.echo(f"Removed Edge '{name}'.")
