"""``duckstring catchment share``: Shares (plans/shares.md), Pond lines kept in a store for other Catchments to draw
with ``duckstring catchment duct share``."""

from __future__ import annotations

from typing import Optional

import typer

app = typer.Typer(help="Share Pond lines with other Catchments through a store they can read.",
                  no_args_is_help=True)

_CATCHMENT = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted).")


def _fmt_share(s: dict) -> str:
    lines = []
    for ln in s["lines"]:
        state = "not deployed" if not ln["deployed"] else ("failed" if ln["failed"] else
                                                           f"fresh to {ln['freshness']}" if ln["freshness"]
                                                           else "not delivered")
        lines.append(f"{ln['pond']}@{ln['major']} ({state})")
    requests = (f"takes requests, no fresher than {int(s['fresh_within_s'])}s" if s["requests"]
                else "takes no requests")
    edge = f"   Edge Share on {s['edge']} ({s['edge_path']})" if s.get("edge") else ""
    return f"{s['name']:<16} {s['store']}{edge}   {requests}\n{'':<16} {', '.join(lines)}"


def _print_share_key(key: str, share: str) -> None:
    typer.echo(f"Key for Share '{share}'. Copy this key now - it will only be shown once.")
    typer.echo(f"  {key}")


@app.command("add")
def share_add(
    name: str = typer.Argument(..., help="The Share's name: letters, digits, '_' and '-'."),
    ponds: list[str] = typer.Argument(..., help="The Pond lines it holds, as POND@MAJOR, or POND for its highest "
                                                "deployed major."),
    store: Optional[str] = typer.Option(
        None, "--store", "-s",
        help="Where the Share lives: an object-store URI (s3://, gs://, az://, abfss://) or an absolute path. "
             "Credentials are ${env:NAME} or ${secret:NAME} references. Default: the Catchment's share store "
             "(`duckstring catchment settings --share-store`) followed by /SHARE."),
    edge: Optional[str] = typer.Option(
        None, "--edge", "-e",
        help="Offer it on this Edge, making it an Edge Share: after every Run it is also copied to the Edge's "
             "storage, under shares/SHARE, for Catchments anywhere to read."),
    keep: Optional[str] = typer.Option(
        None, "--keep",
        help="How long the store keeps a file the Pond no longer publishes, for readers still copying it "
             "(default 1h)."),
    requests: bool = typer.Option(False, "--requests", help="Take requests for fresher data from the Catchments "
                                                            "drawing the Share. They run this Catchment's pipeline."),
    fresh_within: Optional[str] = typer.Option(
        None, "--fresh-within", "-f",
        help="Needed with --requests. A request asks for data no older than this at most, so requests never make "
             "the pipeline run more often than this. 0 lets every request ask for data as fresh as it wants."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Define a Share, or change one, replacing its lines and settings.

    Each line's published files are copied into the Share's store after every Run, for other Catchments to draw
    with `duckstring catchment duct share`. Reading the Share never involves this Catchment. With --requests the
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
    body = {"name": name, "lines": ponds, "store": store, "edge": edge,
            "keep_s": _seconds(keep) if keep is not None else None,
            "fresh_within_s": _seconds(fresh_within) if requests else None}
    resp = _http.post(f"{cfg['url']}/api/shares", auth=cfg, json=body).json()
    typer.echo(_fmt_share(resp["share"]))
    if resp.get("key"):
        _print_share_key(resp["key"], name)


@app.command("ls")
def share_ls(catchment: Optional[str] = _CATCHMENT) -> None:
    """List the Shares, their lines and how fresh each is."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    shares = _http.get(f"{cfg['url']}/api/shares", auth=cfg).json().get("shares", [])
    if not shares:
        typer.echo("No Shares defined.")
    for s in shares:
        typer.echo(_fmt_share(s))


@app.command("rm")
def share_rm(
    name: str = typer.Argument(..., help="The Share to remove."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Remove a Share. Its files are deleted from its store (and its Edge), so Catchments drawing it stop
    receiving data."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.delete(f"{cfg['url']}/api/shares/{name}", auth=cfg)
    typer.echo(f"Removed Share '{name}'.")


@app.command("rotate")
def share_rotate(
    name: str = typer.Argument(..., help="The Share whose key to replace."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Replace a Share's key. The old key stops working at once."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _print_share_key(_http.post(f"{cfg['url']}/api/shares/{name}/rotate", auth=cfg).json()["key"], name)
