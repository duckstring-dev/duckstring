"""``duckstring edge``: the Catchment's Edges (plans/edge-storage.md). An Edge is storage and a CDN, with optional
compute, where an App's static files, code and environment go at deploy. An App selects one with ``[app] edge``."""

from __future__ import annotations

from typing import Optional

import typer

app = typer.Typer(help="Where Apps are served from besides the Catchment.", no_args_is_help=True)

_CATCHMENT = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted).")


def _fmt(e: dict) -> str:
    apps = ", ".join(e.get("apps") or []) or "no Apps"
    return f"{e['name']:<16} {e['storage']}   Python {e['python']} on {e['platform']}   {apps}"


@app.command("ls")
def edge_ls(catchment: Optional[str] = _CATCHMENT) -> None:
    """List the defined Edges and the Apps that select each."""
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
    name: str = typer.Argument(..., help="The Edge's name (an App selects it with [app] edge = \"<name>\")."),
    storage: str = typer.Option(
        ..., "--storage", help="Where the Edge keeps Apps' files: an object-store URI such as "
                               "'s3://bucket/prefix?endpoint=https://host&key_id=${secret:KEY}&secret=${secret:SECRET}', "
                               "or a directory. Credentials are ${env:NAME} or ${secret:NAME} references."),
    python: Optional[str] = typer.Option(None, "--python", help="The Python the Edge's instances run (default 3.13, the "
                                                                 "official image's)."),
    platform: Optional[str] = typer.Option(None, "--platform", help="The platform they run on, as uv's --python-platform "
                                                                     "(default x86_64-manylinux_2_28)."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Define an Edge, or change one.

    The Catchment checks it can write to the storage first. Every App that selects the Edge is then published to
    it in the background: its static files, its code and its environment, built for the Edge's platform.
    """
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    body = {"name": name, "storage": storage, "python": python, "platform": platform}
    typer.echo(_fmt(_http.post(f"{cfg['url']}/api/catchment/edges", auth=cfg, json=body).json()))


@app.command("rm")
def edge_rm(
    name: str = typer.Argument(..., help="The Edge to remove."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Remove an Edge. Refused while an App selects it; what is in its storage stays."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.delete(f"{cfg['url']}/api/catchment/edges/{name}", auth=cfg)
    typer.echo(f"Removed Edge '{name}'.")
