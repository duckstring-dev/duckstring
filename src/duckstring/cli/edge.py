"""``duckstring edge``: the Catchment's Edges (plans/edge-storage.md). An Edge is storage and a CDN, with optional
compute, where an App's static files, code and environment go at deploy. Every App goes to every Edge defined.
``duckstring edge share`` defines Edge Shares (plans/edge-shares.md): Pond lines kept in an Edge's storage for other
Catchments to draw."""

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
                                                                  "the Catchment sends it their state at. One Edge at "
                                                                  "most has compute."),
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


# ─── Edge Shares (plans/edge-shares.md) ──────────────────────────────────────

share_app = typer.Typer(help="Share Pond lines with other Catchments through an Edge's storage.", no_args_is_help=True)
app.add_typer(share_app, name="share")


def _fmt_share(s: dict) -> str:
    lines = []
    for ln in s["lines"]:
        state = "not deployed" if not ln["deployed"] else ("failed" if ln["failed"] else
                                                           f"fresh to {ln['freshness']}" if ln["freshness"]
                                                           else "not delivered")
        lines.append(f"{ln['pond']}@{ln['major']} ({state})")
    requests = (f"takes requests, no fresher than {int(s['fresh_within_s'])}s" if s["requests"]
                else "takes no requests")
    return f"{s['name']:<16} on Edge {s['edge']} at {s['path']}   {requests}\n{'':<16} {', '.join(lines)}"


def _print_share_key(key: str, share: str) -> None:
    typer.echo(f"Key for Share '{share}'. Copy this key now - it will only be shown once.")
    typer.echo(f"  {key}")


@share_app.command("add")
def share_add(
    name: str = typer.Argument(..., help="The Share's name: letters, digits, '_' and '-'."),
    ponds: list[str] = typer.Argument(..., help="The Pond lines it holds, as POND@MAJOR, or POND for its highest "
                                                "deployed major."),
    edge: str = typer.Option(..., "--edge", "-e", help="The Edge whose storage holds the Share."),
    requests: bool = typer.Option(False, "--requests", help="Take requests for fresher data from the Catchments "
                                                            "drawing the Share. They run this Catchment's pipeline."),
    fresh_within: Optional[str] = typer.Option(
        None, "--fresh-within", "-f",
        help="Needed with --requests. A request asks for data no older than this at most, so requests never make "
             "the pipeline run more often than this. 0 lets every request ask for data as fresh as it wants."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Define an Edge Share, or change one, replacing its lines and settings.

    Each line's published files are copied into the Edge's storage after every Run, for other Catchments to draw
    with `duckstring catchment duct edge`. Reading the Share never involves this Catchment. With --requests the
    Share takes requests for fresher data, and the first time it does, its key is printed, once.
    """
    from . import _http
    from .config import resolve_catchment
    from .tap import _seconds

    if requests and fresh_within is None:
        raise typer.BadParameter("--requests needs --fresh-within: how fresh a request may ask for", param_hint="-f")
    if fresh_within is not None and not requests:
        raise typer.BadParameter("--fresh-within goes with --requests", param_hint="-f")
    _, cfg = resolve_catchment(catchment)
    body = {"name": name, "edge": edge, "lines": ponds,
            "fresh_within_s": _seconds(fresh_within) if requests else None}
    resp = _http.post(f"{cfg['url']}/api/shares", auth=cfg, json=body).json()
    typer.echo(_fmt_share(resp["share"]))
    if resp.get("key"):
        _print_share_key(resp["key"], name)


@share_app.command("ls")
def share_ls(catchment: Optional[str] = _CATCHMENT) -> None:
    """List the Edge Shares, their lines and how fresh each is."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    shares = _http.get(f"{cfg['url']}/api/shares", auth=cfg).json().get("shares", [])
    if not shares:
        typer.echo("No Shares defined.")
    for s in shares:
        typer.echo(_fmt_share(s))


@share_app.command("rm")
def share_rm(
    name: str = typer.Argument(..., help="The Share to remove."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Remove an Edge Share. Its files are deleted from the Edge, so Catchments drawing it stop receiving data."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.delete(f"{cfg['url']}/api/shares/{name}", auth=cfg)
    typer.echo(f"Removed Share '{name}'.")


@share_app.command("rotate")
def share_rotate(
    name: str = typer.Argument(..., help="The Share whose key to replace."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Replace a Share's key. The old key stops working at once."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _print_share_key(_http.post(f"{cfg['url']}/api/shares/{name}/rotate", auth=cfg).json()["key"], name)
