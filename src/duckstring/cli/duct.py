"""Cross-Catchment commands, ``duckstring catchment duct …``:

* ``open`` / ``close``: producer side, run on the upstream Catchment: open a Pond to demand from others.
* ``create/destroy/sync/ls/add/remove``: consumer side: open a conduit into an upstream Catchment and choose
  which of its Ponds to draw.
* ``share/check``: consumer side: a Share Duct, drawing from a Share's store (plans/shares.md).

A duct lives on the *consuming* Catchment (``-c`` / default). ``duct create {upstream}`` forwards the
upstream's registration (URL + auth headers) so the consumer can dial it. See
plans/cross-catchment-ducts.md.
"""

from __future__ import annotations

from typing import Optional

import typer

_CATCHMENT = typer.Option(None, "--catchment", "-c", help="The consuming Catchment (default if omitted).")
_UPSTREAM = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted).")
_MAJOR = typer.Option(None, "--major", "-m", help="Major version to target (default: latest).")
_VERSION = typer.Option(None, "--version", "-v", help="Specific semver to target, e.g. 1.2.3.")


# ─── Producer side: open / close ──────────────────────────────────────────────


def open_pond(
    pond: str = typer.Argument(..., help="Pond to open to demand from other Catchments."),
    catchment: Optional[str] = _UPSTREAM,
    major: Optional[int] = _MAJOR,
    version: Optional[str] = _VERSION,
) -> None:
    """Open a Pond to demand from other Catchments."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.post(
        f"{cfg['url']}/api/ponds/{pond}/open", auth=cfg,
        params=_http.pond_params(major, version), json={},
    )
    typer.echo(f"Opened '{pond}'.")


def close_pond(
    pond: str = typer.Argument(..., help="Pond to close."),
    catchment: Optional[str] = _UPSTREAM,
    major: Optional[int] = _MAJOR,
    version: Optional[str] = _VERSION,
) -> None:
    """Close a Pond to demand from other Catchments."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.post(f"{cfg['url']}/api/ponds/{pond}/close", auth=cfg, params=_http.pond_params(major, version))
    typer.echo(f"Closed '{pond}'.")


# ─── Consumer side: ducts ─────────────────────────────────────────────────────

app = typer.Typer(help="Draw Ponds from other Catchments, or open yours to them.", no_args_is_help=True)


def _resolve_pair(upstream: str, consumer: Optional[str]):
    """The consuming Catchment's name+config (where the duct lives) and the upstream's registration
    (URL + forwarded creds)."""
    from .config import auth_headers, resolve_catchment

    consumer_name, consumer_cfg = resolve_catchment(consumer)
    _, up_cfg = resolve_catchment(upstream)
    if up_cfg.get("header_commands"):
        typer.echo(f"Warning: the duct stores the current value of {', '.join(up_cfg['header_commands'])}; the "
                   "consuming Catchment can't run the command again when that token expires.", err=True)
    return consumer_name, consumer_cfg, up_cfg["url"], auth_headers(up_cfg)


@app.command("create")
def create(
    upstream: str = typer.Argument(..., help="Registered upstream Catchment to draw from."),
    catchment: Optional[str] = _CATCHMENT,
    sync: bool = typer.Option(False, "--sync", help="Also draw every Pond the upstream currently exposes."),
) -> None:
    """Create a duct from an upstream Catchment into this one."""
    from . import _http

    consumer_name, consumer_cfg, up_url, up_headers = _resolve_pair(upstream, catchment)
    # Record the upstream's stable identity (resolves cross-mesh edges + cuts cycles in the lineage
    # view). Reachability at create time is reasonable to require for a duct.
    upstream_id = _http.get(f"{up_url}/api/catchment/identity", auth={"headers": up_headers}).json().get("id")
    _http.post(
        f"{consumer_cfg['url']}/api/duct", auth=consumer_cfg,
        json={"origin": upstream, "remote_url": up_url, "auth_headers": up_headers or None,
              "upstream_id": upstream_id},
    )
    typer.echo(f"Duct created: '{upstream}' → '{consumer_name}'.")
    if sync:
        _sync(consumer_cfg, upstream, consumer_name)


@app.command("share")
def share(
    name: str = typer.Argument(..., help="A name for the Share Duct, used by the other duct commands."),
    store: str = typer.Argument(..., help="The Share's store: an object-store URI such as "
                                          "'gs://bucket/prefix/NAME?credentials=${secret:KEY}', or an absolute path. "
                                          "Credentials are ${env:NAME} or ${secret:NAME} references."),
    via: Optional[str] = typer.Option(
        None, "--via",
        help="A store nearer this Catchment, where it keeps a copy of the Share (made when it needs newer data, "
             "and shared with other Catchments naming the same store). Use it when the Share's store is in "
             "another region or cloud."),
    request: Optional[str] = typer.Option(None, "--request", help="Where requests for fresher data go: the source "
                                                                  "Catchment's address. Only for a Share that takes "
                                                                  "requests."),
    key: Optional[str] = typer.Option(None, "--key", help="The Share's key, as a ${secret:NAME} or ${env:NAME} "
                                                          "reference. Goes with --request."),
    catchment: Optional[str] = _CATCHMENT,
    sync: bool = typer.Option(False, "--sync", help="Also draw every line the Share holds."),
) -> None:
    """Create a Share Duct: draw Pond lines from a Share into this Catchment.

    The Share is read straight from its store, never through the Catchment that shares it, so neither side needs
    the other awake. Without --request, a Refresh here waits for the Share to catch up.
    """
    from . import _http
    from .config import resolve_catchment

    consumer_name, cfg = resolve_catchment(catchment)
    _http.post(
        f"{cfg['url']}/api/duct", auth=cfg,
        json={"origin": name, "remote_url": store, "kind": "share", "via_url": via, "request_url": request,
              "request_key": key},
    )
    typer.echo(f"Share Duct created: '{name}' → '{consumer_name}'.")
    if sync:
        _sync(cfg, name, consumer_name)


@app.command("check")
def check(
    upstream: str = typer.Argument(..., help="The Share Duct to read now."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Read a Share Duct's Share now, rather than at its next check."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.post(f"{cfg['url']}/api/duct/{upstream}/check", auth=cfg)
    typer.echo(f"Checking '{upstream}'.")


@app.command("destroy")
def destroy(
    upstream: str = typer.Argument(..., help="Upstream the duct draws from."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Remove a duct and every Pond Draw it created."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.delete(f"{cfg['url']}/api/duct/{upstream}", auth=cfg)
    typer.echo(f"Duct from '{upstream}' destroyed.")


@app.command("sync")
def sync(
    upstream: str = typer.Argument(..., help="Upstream the duct draws from."),
    catchment: Optional[str] = _CATCHMENT,
) -> None:
    """Draw every Pond the upstream Catchment exposes, or every line a Share holds."""
    from .config import resolve_catchment

    consumer_name, cfg = resolve_catchment(catchment)
    _sync(cfg, upstream, consumer_name)


def _sync(consumer_cfg: dict, upstream: str, consumer_name: str) -> None:
    from . import _http

    resp = _http.post(f"{consumer_cfg['url']}/api/duct/{upstream}/sync", auth=consumer_cfg)
    added = resp.json().get("added", [])
    typer.echo(f"Synced '{upstream}' → '{consumer_name}' — drawing {len(added)} pond(s): "
               f"{', '.join(added) or '(none)'}.")


@app.command("ls")
def ls(catchment: Optional[str] = _CATCHMENT) -> None:
    """List ducts and the Ponds each one draws."""
    from rich.console import Console
    from rich.table import Table

    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    ducts = _http.get(f"{cfg['url']}/api/duct", auth=cfg).json().get("ducts", [])
    if not ducts:
        typer.echo("No ducts.")
        return
    table = Table(show_header=True, header_style="bold dim")
    table.add_column("Upstream", style="bold")
    table.add_column("Kind")
    table.add_column("URL", style="dim")
    table.add_column("Draws")
    for d in ducts:
        draws = ", ".join(f"{p['pond']}@{p['major']}" for p in d["ponds"]) or "(none)"
        table.add_row(d["origin"], d.get("kind", "catchment"), d["remote_url"], draws)
    Console().print(table)


@app.command("add")
def add(
    upstream: str = typer.Argument(..., help="Upstream the duct draws from."),
    pond: str = typer.Argument(..., help="Upstream Pond to draw."),
    catchment: Optional[str] = _CATCHMENT,
    major: int = typer.Option(1, "--major", "-m", help="Major line of the upstream Pond."),
    incremental: bool = typer.Option(False, "--incremental", help="Reserved; not implemented yet."),
) -> None:
    """Draw one upstream Pond over the duct."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.post(
        f"{cfg['url']}/api/duct/{upstream}/ponds", auth=cfg,
        json={"pond": pond, "major": major, "incremental": incremental},
    )
    typer.echo(f"Drawing '{pond}@{major}' from '{upstream}'.")


@app.command("remove")
def remove(
    upstream: str = typer.Argument(..., help="Upstream the duct draws from."),
    pond: str = typer.Argument(..., help="Drawn Pond to stop drawing."),
    catchment: Optional[str] = _CATCHMENT,
    major: int = typer.Option(1, "--major", "-m", help="Major line of the drawn Pond."),
) -> None:
    """Stop drawing a Pond and remove its Pond Draw."""
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    _http.delete(f"{cfg['url']}/api/duct/{upstream}/ponds/{pond}", auth=cfg, params={"major": major})
    typer.echo(f"Stopped drawing '{pond}@{major}' from '{upstream}'.")


app.command("open")(open_pond)
app.command("close")(close_pond)
