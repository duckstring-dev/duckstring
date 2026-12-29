from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from ..trickle_io import first_row

app = typer.Typer(help="Create, register, start and manage Catchments.", add_completion=False, no_args_is_help=True)


def _offer_default(name: str, yes: bool) -> None:
    """Prompt to set name as the default catchment, unless it already is."""
    from .config import get_default_catchment, set_default_catchment

    if get_default_catchment() == name:
        return
    if yes or typer.confirm(f"Set '{name}' as default catchment?", default=True):
        set_default_catchment(name)
        typer.echo(f"Default catchment set to '{name}'.")


def _is_loopback(host: str) -> bool:
    import ipaddress

    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a hostname: assume it's reachable from elsewhere


def _has_key_ladder(root: Path) -> bool:
    """Whether tiered read/demand/full keys are stored in this Catchment's database."""
    from duckstring.catchment.db import connect

    db = root / "duck.db"
    if not db.exists():
        return False
    con = connect(db)
    try:
        row = first_row(con.execute(
            "SELECT 1 FROM catchment_key LIMIT 1"
        ))
    except Exception:  # table not migrated yet
        row = None
    finally:
        con.close()
    return row is not None


def _generate_ladder(root: Path) -> dict[str, str]:
    """Mint the three-tier key ladder into a Catchment's database, returning the plaintext once."""
    from duckstring.catchment import auth
    from duckstring.catchment.db import connect, migrate

    root.mkdir(parents=True, exist_ok=True)
    con = connect(root / "duck.db")
    try:
        migrate(con)
        return auth.generate(con)
    finally:
        con.close()


_LEVEL_BLURB = {
    "full": "deploy, control, ducts, rotate",
    "demand": "read + create demand + downstream duct",
    "read": "read & query only",
}


def _print_keys_panel(name: str, keys: dict[str, str], url: str | None = None) -> None:
    from rich.console import Console
    from rich.panel import Panel

    rows = "\n".join(
        f"  [bold]{lvl:<6}[/bold] [cyan]{keys[lvl]}[/cyan]   [dim]{_LEVEL_BLURB[lvl]}[/dim]"
        for lvl in ("full", "demand", "read")
        if lvl in keys
    )
    connect_hint = (
        f"\n\n  Give the [bold]demand[/bold] key to a downstream operator:\n"
        f"  [dim]duckstring catchment connect --name {name} --path {url} --key {keys['demand']}[/dim]"
        if url and "demand" in keys else ""
    )
    stored = (
        f"\n\n  The [bold]full[/bold] key is stored against '{name}' in [dim]~/.duckstring/config.toml[/dim]; "
        "the others are not — copy them now."
        if "full" in keys else ""
    )
    Console().print(
        Panel(
            "[bold white]Access keys[/bold white]  [dim](shown once — store them now)[/dim]\n\n"
            f"{rows}{connect_hint}{stored}",
            border_style="cyan",
            padding=(1, 2),
        )
    )


def _launch(
    name: str, url: str, root: Path, key: str | None = None, *, data_root: str | None = None,
    state_backup: str | None = None, checkpoint_every: str | None = None,
) -> None:
    from urllib.parse import urlparse

    import uvicorn
    from rich.console import Console
    from rich.panel import Panel

    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 7474

    keyed = bool(key or _has_key_ladder(root))
    auth_line = "API key required" if keyed else "open (no API key)"
    extra = ""
    if not keyed and not _is_loopback(host):
        # An open Catchment accepts deploys, and a deploy is code that runs on this machine.
        extra += (f"\n\n  [bold yellow]Warning:[/bold yellow] [yellow]open to anyone who can reach {host}:{port}, "
                  "and a deploy runs code on this machine. Use --generate-key, bind to 127.0.0.1, or put "
                  "an authenticating proxy in front.[/yellow]")
    if data_root:
        extra += f"\n  [dim]data: {data_root}[/dim]"
    if state_backup:
        extra += f"\n  [dim]state backup: {state_backup} (every {checkpoint_every or '60s'})[/dim]"
    console = Console()
    console.print(
        Panel(
            f"[bold white]duckstring catchment[/bold white] [bold cyan]{name}[/bold cyan]\n\n"
            f"  [dim]url:  {url}[/dim]\n"
            f"  [dim]root: {root}[/dim]{extra}\n"
            f"  [dim]auth: {auth_line}[/dim]\n\n"
            f"  Press [bold]Ctrl-C[/bold] to stop.",
            border_style="bright_black",
            padding=(1, 2),
        )
    )
    from duckstring.catchment.app import create_app

    # Ducks dial back to the actual bind address (a wildcard bind is dialled via loopback).
    dial_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    uvicorn.run(
        create_app(
            root, api_key=key, base_url=f"http://{dial_host}:{port}", name=name,
            data_root=data_root, state_backup=state_backup, checkpoint_every=checkpoint_every,
        ),
        host=host, port=port, reload=False, log_level="warning",
    )


def _register_or_abort(
    name: str, url: str, kind: str, root: str | None = None, key: str | None = None,
    headers: dict[str, str] | None = None, data_root: str | None = None,
    state_backup: str | None = None, checkpoint_every: str | None = None,
    header_commands: dict[str, str] | None = None,
) -> None:
    """Call register_catchment, printing a friendly error on conflict."""
    from .config import CatchmentConflict, register_catchment

    try:
        register_catchment(
            name, url=url, kind=kind, root=root, key=key, headers=headers,
            data_root=data_root, state_backup=state_backup, checkpoint_every=checkpoint_every,
            header_commands=header_commands,
        )
    except CatchmentConflict as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _validate_data_uri(value: str, *, flag: str) -> None:
    """Validate a ``--data-root`` / ``--state-backup`` URI at establish time: its ``${env:NAME}`` /
    ``${secret:NAME}`` credential references must parse (resolved only at runtime). The scheme is left
    open (local path or any object-store URI); an unknown scheme surfaces at first use, not here."""
    from duckstring.egress import credentials

    try:
        credentials.references(value)
    except credentials.CredentialError as exc:
        typer.echo(f"Error: invalid {flag} {value!r} — {exc}", err=True)
        raise typer.Exit(1) from exc


def _warn_if_object_state_root(root: Path) -> None:
    """Loudly warn if the **state** root is an object-store/Volume URI — the SQLite-on-FUSE corruption
    footgun. Hot state (duck.db, ledgers, registries) must be a local POSIX path; only the *data* root
    and the backup URI may be object-store-class."""
    from duckstring.storage import is_object_uri

    if is_object_uri(str(root)):
        typer.secho(
            f"Warning: --root {root} looks like an object store. The state root holds SQLite/DuckDB "
            "files that need POSIX semantics — put it on a LOCAL disk (e.g. /local_disk0) and use "
            "--data-root for the bucket/Volume.",
            fg="yellow", err=True,
        )


def _parse_headers(values: Optional[list[str]]) -> Optional[dict[str, str]]:
    """``["Name: value", ...]`` → a headers dict; friendly error on a malformed entry."""
    if not values:
        return None
    headers: dict[str, str] = {}
    for raw in values:
        hname, sep, hval = raw.partition(":")
        if not sep or not hname.strip() or not hval.strip():
            typer.echo(f"Error: invalid --header {raw!r} — use 'Name: value'.", err=True)
            raise typer.Exit(1)
        headers[hname.strip()] = hval.strip()
    return headers


_HEADER_HELP = (
    "A header sent with every request to this Catchment, as 'Name: value'. Repeatable. For a hosting "
    "platform that authenticates requests, e.g. 'Authorization: Bearer ...'."
)
_HEADER_COMMAND_HELP = (
    "A header whose value a shell command prints, as 'Name: command', run again when the token it gives "
    "expires. Repeatable. For a platform with short-lived tokens, e.g. "
    "'Authorization: databricks auth token --host https://adb-....azuredatabricks.net' for a Databricks App."
)


def _parse_header_commands(values: Optional[list[str]]) -> Optional[dict[str, str]]:
    """``["Name: command", ...]`` → ``{name: command}``; friendly error on a malformed entry."""
    if not values:
        return None
    commands: dict[str, str] = {}
    for raw in values:
        hname, sep, command = raw.partition(":")
        if not sep or not hname.strip() or not command.strip():
            typer.echo(f"Error: invalid --header-command {raw!r} — use 'Name: command'.", err=True)
            raise typer.Exit(1)
        commands[hname.strip()] = command.strip()
    return commands


@app.command()
def init(
    name: str = typer.Option(..., "--name", "-n", prompt="Catchment name", help="Name to register this Catchment under."),
    host: str = typer.Option("127.0.0.1", "--host", help="Host to bind to."),
    port: int = typer.Option(7474, "--port", "-p", help="Port to listen on."),
    root: Optional[Path] = typer.Option(
        None, "--root", help="Directory for the Catchment's state. Must be a local path. "
                             "Defaults to ~/.duckstring/{name}."
    ),
    data_root: Optional[str] = typer.Option(
        None, "--data-root", help="Where published tables are stored: a local path, or a URI such as "
                                  "s3://, gs://, az://, abfss:// or /Volumes/. Credentials as ${env:NAME} in "
                                  "the URI query. Defaults to under --root."
    ),
    state_backup: Optional[str] = typer.Option(
        None, "--state-backup", help="Where to copy state checkpoints (object store or path), so a "
                                     "Catchment on disposable storage can recover. Default: none."
    ),
    checkpoint_every: Optional[str] = typer.Option(
        None, "--checkpoint-every", help="How often to copy state to --state-backup, e.g. 30s. Default 60s."
    ),
    key: Optional[str] = typer.Option(
        None, "--key", help="A single full-access API key the server requires. The CLI stores and sends it."
    ),
    generate_key: bool = typer.Option(
        False, "--generate-key",
        help="Generate read, demand and full API keys and print them once. The full key is stored "
             "for the CLI. Can't be combined with --key.",
    ),
    header: Optional[list[str]] = typer.Option(None, "--header", help=_HEADER_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Make it the default Catchment without asking."),
    no_start: bool = typer.Option(
        False, "--no-start",
        help="Register (and generate keys) without starting the server, for when a process "
             "supervisor will run `catchment start`.",
    ),
) -> None:
    """Create a Catchment on this machine, register it, and start the server.

    Running it again with an existing name updates the registration. Use --no-start to register without
    starting.
    """
    from .config import CONFIG_DIR, list_catchments

    if generate_key and key:
        typer.echo("Error: --generate-key and --key are mutually exclusive — the generated full key IS the key.",
                   err=True)
        raise typer.Exit(1)

    headers = _parse_headers(header)
    root_dir = Path(root) if root else CONFIG_DIR / name
    url = f"http://{host}:{port}"

    if root:
        _warn_if_object_state_root(root)
    if data_root:
        _validate_data_uri(data_root, flag="--data-root")
    if state_backup:
        _validate_data_uri(state_backup, flag="--state-backup")

    if generate_key:
        keys = _generate_ladder(root_dir)
        key = keys["full"]  # the operator's own CLI gets full access; the others are handed out
        _print_keys_panel(name, keys, url)

    existing = dict(list_catchments()).get(name)
    if existing:
        existing_root = existing.get("root", str(CONFIG_DIR / name))
        key = key or existing.get("key")
        headers = headers or existing.get("headers")
        # Inherit storage config from the registration when not re-specified on this invocation.
        data_root = data_root or existing.get("data_root")
        state_backup = state_backup or existing.get("state_backup")
        checkpoint_every = checkpoint_every or existing.get("checkpoint_every")
    store_kw = dict(data_root=data_root, state_backup=state_backup, checkpoint_every=checkpoint_every)
    header_commands = existing.get("header_commands") if existing else None

    if existing:
        if existing_root == str(root_dir):
            typer.echo(f"Catchment '{name}' already registered at {root_dir}.")
            _register_or_abort(name, url=url, kind="local", root=str(root_dir), key=key, headers=headers,
                           header_commands=header_commands, **store_kw)
        else:
            typer.echo(f"Catchment '{name}' is already registered with data at: {existing_root}")
            if not typer.confirm(f"Update root to {root_dir}?", default=False):
                raise typer.Exit(0)
            root_dir.mkdir(parents=True, exist_ok=True)
            _register_or_abort(name, url=url, kind="local", root=str(root_dir), key=key, headers=headers,
                           header_commands=header_commands, **store_kw)
    else:
        root_dir.mkdir(parents=True, exist_ok=True)
        _register_or_abort(name, url=url, kind="local", root=str(root_dir), key=key, headers=headers,
                           header_commands=header_commands, **store_kw)
        _offer_default(name, yes)

    if no_start:
        typer.echo(f"Registered '{name}' (not started). Start it with:  duckstring catchment start {name}")
        return
    _launch(name, url, root_dir, key, **store_kw)


@app.command()
def start(
    name: str = typer.Argument(..., help="Name of a Catchment registered on this machine."),
) -> None:
    """Start the server for a Catchment registered on this machine."""
    from .config import list_catchments

    registered = dict(list_catchments())
    if name not in registered:
        typer.echo(f"Error: no catchment '{name}' registered.", err=True)
        typer.echo(f"  duckstring catchment init --name {name}", err=True)
        raise typer.Exit(1)

    cfg = registered[name]
    if cfg.get("type") != "local":
        typer.echo(f"Error: '{name}' is a remote catchment and cannot be started locally.", err=True)
        raise typer.Exit(1)

    url = cfg["url"]
    root_dir = Path(cfg["root"]) if cfg.get("root") else Path.home() / ".duckstring" / name
    _launch(
        name, url, root_dir, cfg.get("key"),
        data_root=cfg.get("data_root"), state_backup=cfg.get("state_backup"),
        checkpoint_every=cfg.get("checkpoint_every"),
    )


@app.command(name="rotate-keys")
def rotate_keys(
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to rotate (default if omitted)."),
    level: Optional[list[str]] = typer.Option(
        None, "--level", help="Level to replace: read, demand or full. Repeatable. Default: all three."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
) -> None:
    """Replace the Catchment's API keys and print the new ones once.

    The old key for each replaced level stops working. Running Ducks are unaffected. Needs a full-access
    key in the registration, which is updated with the new full key.
    """
    from . import _http
    from .config import resolve_catchment, update_catchment_key

    cname, cfg = resolve_catchment(catchment)
    levels = list(level) if level else None
    target = ", ".join(levels) if levels else "all (read, demand, full)"
    if not yes:
        typer.confirm(f"Reroll the {target} key(s) for '{cname}'? Old keys stop working.", default=False, abort=True)

    resp = _http.post(f"{cfg['url']}/api/catchment/keys/rotate", auth=cfg, json={"levels": levels}).json()
    keys = resp["keys"]
    # Keep the operator's own CLI working: if the full key was rerolled, update the stored registration.
    if "full" in keys:
        update_catchment_key(cname, keys["full"])
    _print_keys_panel(cname, keys)


@app.command()
def settings(
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
    data_root: Optional[str] = typer.Option(
        None, "--data-root", help="Set where published tables are stored: s3://, gs://, az://, abfss:// or a "
                                  "shared path."),
    share_store: Optional[str] = typer.Option(
        None, "--share-store", help="Set where Shares live by default: a Share made without --store is kept at "
                                    "this URI followed by /SHARE. An empty value removes it."),
    shared_secrets: Optional[str] = typer.Option(
        None, "--shared-secrets", help="Name the secrets every Pond and App gets without declaring them in "
                                       "[pond] secrets, separated by commas. An empty value removes them."),
    run_slots: Optional[str] = typer.Option(
        None, "--run-slots", help="How many Runs share the memory budget by default on the Catchment's machine "
                                  "(0 turns the gate off), or 'default'."),
    memory_budget: Optional[str] = typer.Option(
        None, "--memory-budget", help="The memory the Catchment's own Ducks share, such as 12GB, or 'default'."),
) -> None:
    """Show the Catchment's settings, or set where published tables are stored, where Shares live, the secrets
    every Pond and App gets, and how its Ducks share the machine's memory.

    The data root can only be changed before any Pond has published data. Its scheme picks the Catchment's
    cloud (s3:// AWS, az:// or abfss:// Azure, gs:// Google Cloud), and cloud compute is enabled once that
    cloud's credentials are available. A shared secret is set in every Pond's and App's environment as a
    declared one is, from the secret store, else the Catchment's environment. The memory budget is split into
    run slots; a Pond declaring more memory than a slot takes the slots that cover it, and one declaring less
    takes only what it declares.
    """
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    if data_root is not None:
        _http.put(f"{cfg['url']}/api/catchment/settings", auth=cfg, json={"data_root": data_root})
        typer.echo(f"Data root set to {data_root}.")
    if share_store is not None:
        _http.put(f"{cfg['url']}/api/catchment/share-store", auth=cfg, json={"share_store": share_store})
        typer.echo(f"Share store set to {share_store}." if share_store else "Share store removed.")
    if shared_secrets is not None:
        names = [n.strip() for n in shared_secrets.split(",") if n.strip()]
        _http.put(f"{cfg['url']}/api/catchment/shared-secrets", auth=cfg, json={"shared_secrets": names})
        typer.echo(f"Shared secrets set to {', '.join(names)}." if names else "Shared secrets removed.")
    if run_slots is not None or memory_budget is not None:
        body: dict = {}
        if run_slots is not None:
            if run_slots == "default":
                body["reset_run_slots"] = True
            elif run_slots.isdigit():
                body["run_slots"] = int(run_slots)
            else:
                typer.echo("Error: --run-slots takes a whole number or 'default'.", err=True)
                raise typer.Exit(1)
        if memory_budget is not None:
            body.update({"reset_memory_budget": True} if memory_budget == "default" else {"memory_budget": memory_budget})
        _http.put(f"{cfg['url']}/api/catchment/resources", auth=cfg, json=body)
    got = _http.get(f"{cfg['url']}/api/catchment/settings", auth=cfg).json()
    title = got.get("provider_title")
    typer.echo(f"data root:  {got.get('data_root') or '(local)'}")
    typer.echo(f"cloud:      {title or '(none)'}")
    if title and got.get("compute_available"):
        typer.echo(f"creds:      {'yes' if got.get('credentials_configured') else 'no'}")
    if got.get("cloud_enabled"):
        reason = ""
    elif not title:
        reason = "  (needs a data root on a cloud, such as s3://)"
    elif not got.get("compute_available"):
        reason = f"  (remote Ducks on {title} aren't available yet; Catchment Ducks read this data root)"
    else:
        reason = f"  (needs {title} credentials)"
    typer.echo(f"compute:    {'enabled' if got.get('cloud_enabled') else 'disabled'}{reason}")
    typer.echo(f"shares:     {got.get('share_store') or '(no share store: each Share names its --store)'}")
    shared = got.get("shared_secrets") or []
    unset = set(got.get("shared_secrets_missing") or [])
    typer.echo(f"secrets:    {', '.join(n + (' (not set)' if n in unset else '') for n in shared) or '(none shared)'}")
    if got.get("has_data"):
        typer.echo("note:       the data root is now set-once (the Catchment has published data).")
    from .duck import size_text

    res = _http.get(f"{cfg['url']}/api/catchment/resources", auth=cfg).json()
    budget = f"{size_text(res['memory_budget_bytes'])}{'' if res.get('memory_budget_overridden') else ' (default)'}"
    if res.get("run_slots"):
        slots = f"{res['run_slots']}{'' if res.get('run_slots_overridden') else ' (default)'}"
        typer.echo(f"memory:     {budget}, {slots} run slots of {size_text(res['slot_bytes'])}")
    else:
        typer.echo(f"memory:     {budget}, run slots off (every Duck takes DuckDB's default)")


records_app = typer.Typer(help="Show or set where Apps' Records live, or move them.", invoke_without_command=True)
media_app = typer.Typer(help="Show or set where Apps' Media lives, or move it.", invoke_without_command=True)


@records_app.callback()
def records(
    ctx: typer.Context,
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
    use: Optional[str] = typer.Option(
        None, "--use", help="Where Records live: managed (a PostgreSQL the Catchment runs) or a postgres:// URI "
                            "(credentials as ${secret:NAME} or ${env:NAME})."),
    memory: Optional[str] = typer.Option(None, "--memory", help="A managed PostgreSQL's memory, such as 1GB "
                                            "(default by the machine: 128 MB up to 2 GB, 512 MB from 8 GB)."),
    listen: Optional[str] = typer.Option(
        None, "--listen", help="A managed PostgreSQL's listen address (127.0.0.1 unless something on another "
                               "machine needs it; beyond this machine connections must use TLS)."),
    host: Optional[str] = typer.Option(
        None, "--host", help="The address another machine reaches it at (for an external PostgreSQL too, when "
                             "other machines reach it at another address than the Catchment does)."),
    tls_cert: Optional[str] = typer.Option(
        None, "--tls-cert", help="A certificate to serve TLS with (a path on the Catchment's machine); without one a "
                                 "self-signed certificate is made."),
    tls_key: Optional[str] = typer.Option(None, "--tls-key", help="The certificate's key."),
    reader_url: bool = typer.Option(
        False, "--reader-url", help="Print a read-only connection URL for a client on another machine (a BI tool)."),
) -> None:
    """Show or set where Apps' Records live.

    Records are each App line's tables, in PostgreSQL. By default the Catchment runs its own (install it with
    `duckstring install postgres`), started the first time an App needs it. Where Records live can't change once
    an App line holds Records.
    """
    if ctx.invoked_subcommand is not None:
        return
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    if reader_url:
        typer.echo(_http.get(f"{cfg['url']}/api/catchment/records/reader", auth=cfg).json()["url"])
        return
    changes = {"target": use, "memory": memory, "listen": listen, "host": host, "tls_cert": tls_cert,
               "tls_key": tls_key}
    if any(v is not None for v in changes.values()):
        body = {k: v for k, v in changes.items() if v is not None}
        got = _http.put(f"{cfg['url']}/api/catchment/records", auth=cfg, json=body).json()
    else:
        got = _http.get(f"{cfg['url']}/api/catchment/records", auth=cfg).json()
    if got["target"] == "managed":
        state = "running" if got.get("running") else ("stopped" if got.get("initialised") else "not started yet")
        version = f", PostgreSQL {got['postgres_major']}" if got.get("postgres_major") else ""
        typer.echo(f"records:  managed ({state}{version})")
        typer.echo(f"memory:   {got['memory'] / 10**6:.0f} MB")
        typer.echo(f"listen:   {got['listen']}" + (f":{got['port']}" if got.get("port") else ""))
        tls = got.get("tls") or {}
        if tls.get("on"):
            typer.echo(f"host:     {got.get('host')}")
            typer.echo(f"tls:      {tls.get('certificate')}" +
                       (f", SHA-256 {tls['fingerprint']}" if tls.get("fingerprint") else ""))
    else:
        typer.echo(f"records:  {got['host']}:{got['port']}/{got['database']}")
    if got.get("in_use"):
        typer.echo("note:     App lines hold Records here, so where they live is now fixed.")


@media_app.callback()
def media(
    ctx: typer.Context,
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
    use: Optional[str] = typer.Option(
        None, "--use", help="Where Media lives: local (the Catchment's own directory) or an object store "
                            "(s3://, gs://, az://, abfss://)."),
) -> None:
    """Show or set where Apps' Media (their files) lives. Once an App line holds Media, `move` changes it."""
    if ctx.invoked_subcommand is not None:
        return
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    if use is not None:
        got = _http.put(f"{cfg['url']}/api/catchment/media", auth=cfg, json={"target": use}).json()
    else:
        got = _http.get(f"{cfg['url']}/api/catchment/media", auth=cfg).json()
    typer.echo(f"media:    {got['target']}")
    if got.get("in_use"):
        typer.echo("note:     App lines hold Media here, so where it lives is now fixed.")


def _move(kind: str, target: str, catchment: Optional[str], postgres_version: Optional[int], yes: bool) -> None:
    import time

    from . import _http
    from .config import resolve_catchment

    cname, cfg = resolve_catchment(catchment)
    ident = _http.get(f"{cfg['url']}/api/catchment/identity", auth=cfg).json()
    if not yes:
        typer.confirm(f"Move {kind.title()} on '{cname}' to {target}? Apps with {kind.title()} stop while it copies, "
                      f"and the old store is deleted once the copy is verified.", default=False, abort=True)
    body = {"target": target, "postgres_version": postgres_version, "confirm": ident.get("name") or ident.get("id")}
    _http.post(f"{cfg['url']}/api/catchment/{kind}/move", auth=cfg, json=body)
    last = None
    while True:
        got = _http.get(f"{cfg['url']}/api/catchment/move", auth=cfg).json()
        line = f"{got['state']}" + (f": {got['detail']}" if got.get("detail") else "")
        if line != last:
            typer.echo(line)
            last = line
        if got["state"] in ("done", "failed"):
            break
        time.sleep(1)
    if got["state"] == "failed":
        typer.echo(f"Error: {got.get('error')}", err=True)
        raise typer.Exit(1)
    typer.echo(f"{kind.title()} moved to {target}.")


@records_app.command("move")
def records_move(
    target: str = typer.Argument(..., help="managed (a PostgreSQL the Catchment runs) or a postgres:// URI."),
    postgres_version: Optional[int] = typer.Option(
        None, "--postgres-version", help="Move a managed PostgreSQL to this major (install it first with "
                                         "`duckstring install postgres --postgres-version N`)."),
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
) -> None:
    """Move every App line's Records to another PostgreSQL, or a managed one to another major.

    Apps with Records answer 503 and Spouts into Records wait while the database is copied (dump and restore);
    row counts are compared, the Catchment switches, and the old store is deleted. A failure before the switch
    leaves the old store as it was.
    """
    _move("records", target, catchment, postgres_version, yes)


@media_app.command("move")
def media_move(
    target: str = typer.Argument(..., help="local (the Catchment's own directory) or an object store (s3://, gs://, "
                                           "az://, abfss://)."),
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
) -> None:
    """Move every App line's Media to another place.

    Files are copied while Apps run; then Apps with Media stop while what changed is copied, the listings are
    compared, the Catchment switches, and the old files are deleted.
    """
    _move("media", target, catchment, None, yes)


@app.command()
def reset(
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to reset (default if omitted)."),
    clear_history: bool = typer.Option(False, "--clear-history", help="Also delete all run history."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
) -> None:
    """Return every Pond to its freshly deployed state.

    Deletes all published data and working databases and resets freshness. Keeps deployed code, Refreshes,
    windows, Spouts, alerts, secrets and keys. Every Duck restarts.
    """
    from . import _http
    from .config import resolve_catchment

    cname, cfg = resolve_catchment(catchment)
    if not yes:
        typer.confirm(
            f"Reset ALL Ponds on '{cname}' to a fresh-deploy state? Scrubs data + state; keeps deploys, "
            f"config, and secrets.", default=False, abort=True,
        )
    resp = _http.post(f"{cfg['url']}/api/catchment/reset", auth=cfg, json={"clear_history": clear_history}).json()
    typer.echo(f"Reset {resp.get('ponds', 0)} Pond(s). They rebuild from scratch when next demanded.")


@app.command()
def connect(
    name: str = typer.Option(..., "--name", "-n", help="Name to register this Catchment under."),
    path: str = typer.Option(..., "--path", help="The Catchment's URL."),
    key: Optional[str] = typer.Option(
        None, "--key", help="An API key to send with every request to this Catchment."
    ),
    header: Optional[list[str]] = typer.Option(None, "--header", help=_HEADER_HELP),
    header_command: Optional[list[str]] = typer.Option(None, "--header-command", help=_HEADER_COMMAND_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Make it the default Catchment without asking."),
) -> None:
    """Register a Catchment running elsewhere."""
    from rich.console import Console

    _register_or_abort(name, url=path, kind="remote", key=key, headers=_parse_headers(header),
                       header_commands=_parse_header_commands(header_command))
    console = Console()
    console.print(f"[green]Registered[/green] catchment [bold]{name}[/bold] → {path}")
    _offer_default(name, yes)


@app.command(name="list")
def list_cmd() -> None:
    """List registered Catchments."""
    from rich.console import Console
    from rich.table import Table

    from .config import get_default_catchment, list_catchments

    items = list_catchments()
    if not items:
        typer.echo("No catchments registered.")
        typer.echo("  duckstring catchment init")
        typer.echo("  duckstring catchment connect --name <name> --path <url>")
        return

    default = get_default_catchment()
    # If no explicit default but only one catchment, that one is implicitly default.
    if default is None and len(items) == 1:
        default = items[0][0]

    console = Console()
    table = Table(show_header=True, header_style="bold dim")
    table.add_column("", width=1)
    table.add_column("Name", style="bold")
    table.add_column("Type")
    table.add_column("URL")
    table.add_column("Root", style="dim")

    for n, cfg in items:
        marker = "[green]●[/green]" if n == default else ""
        table.add_row(marker, n, cfg.get("type", "?"), cfg.get("url", "?"), cfg.get("root", ""))

    console.print(table)


@app.command()
def disconnect(
    name: str = typer.Argument(..., help="Name of the registered Catchment to remove."),
    purge: bool = typer.Option(False, "--purge", help="Delete the local data directory without prompting."),
) -> None:
    """Remove a registered Catchment, optionally deleting its local data directory."""
    from .config import list_catchments, unregister_catchment

    registered = dict(list_catchments())
    if name not in registered:
        typer.echo(f"Error: no catchment '{name}' registered.", err=True)
        raise typer.Exit(1)

    cfg = registered[name]
    root = cfg.get("root")

    if root:
        import shutil
        from pathlib import Path as _Path

        root_path = _Path(root)
        delete = purge or typer.confirm(f"Delete data directory at {root}?", default=False)
        if delete:
            if root_path.exists():
                shutil.rmtree(root_path)
                typer.echo(f"Deleted data directory: {root_path}")
            else:
                typer.echo(f"Data directory not found (skipping): {root_path}")
        else:
            typer.echo(f"Data directory retained: {root_path}")

    unregister_catchment(name)
    typer.echo(f"Disconnected catchment '{name}'.")


def _fmt_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


@app.command()
def download(
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to download (default if omitted)."),
    path: Path = typer.Option(
        Path(".duckstring"), "--path",
        help="Where to write the state. The default, ./.duckstring, is where a platform-hosted "
             "Catchment reads it on start.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the size confirmation."),
) -> None:
    """Download the Catchment's state directory: its database, deployed code, run ledgers and working databases.

    Use it for a backup, or to carry state across a platform redeploy. Secrets are never included, and
    neither are published tables held in an external data root. Download while nothing is running.
    An App's state is included only as its [app] download command writes it.
    """
    import tarfile
    import tempfile

    import httpx
    from rich.console import Console
    from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TransferSpeedColumn

    from . import _http
    from .config import auth_headers, resolve_catchment

    cname, cfg = resolve_catchment(catchment)
    url = cfg["url"]

    use = _http.get(f"{url}/api/catchment/usage", auth=cfg).json()
    size_str = _fmt_bytes(use["total_bytes"])
    console = Console()
    console.print(
        f"Catchment [bold]{cname}[/bold] holds [bold]{size_str}[/bold] "
        f"({use['file_count']} files) → [bold]{path}[/bold]"
        + (" [yellow](exists — contents will be overwritten where names collide)[/yellow]"
           if path.exists() and any(path.iterdir()) else "")
    )
    if not yes:
        typer.confirm("Download?", default=True, abort=True)

    # Stream to a temp tar with a progress bar, then extract — so a broken transfer never leaves a
    # half-written root.
    with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            with httpx.stream(
                "GET", f"{url}/api/catchment/archive", headers=auth_headers(cfg),
                timeout=httpx.Timeout(None, connect=5.0),
            ) as resp:
                if resp.status_code >= 400:  # an App's download command failed, say: show why
                    resp.read()
                    try:
                        detail = resp.json().get("detail") or resp.text
                    except ValueError:
                        detail = resp.text
                    typer.echo(f"Error: {resp.status_code} from Catchment\n{detail}", err=True)
                    raise typer.Exit(1)
                with Progress(
                    TextColumn("[progress.description]{task.description}"), BarColumn(),
                    DownloadColumn(), TransferSpeedColumn(), console=console,
                ) as progress:
                    task = progress.add_task("Downloading", total=use["archive_bytes"])
                    for chunk in resp.iter_raw():
                        tmp.write(chunk)
                        progress.update(task, advance=len(chunk))
            tmp.close()
            path.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tmp_path, mode="r") as tar:
                try:
                    tar.extractall(path, filter="data")
                except TypeError:  # Python without the extraction-filter backport
                    tar.extractall(path)
        except httpx.HTTPStatusError as exc:
            typer.echo(f"Error: {exc.response.status_code} from Catchment", err=True)
            raise typer.Exit(1) from None
        except httpx.HTTPError as exc:
            typer.echo(f"Error: download failed — {exc}", err=True)
            raise typer.Exit(1) from None
        finally:
            tmp_path.unlink(missing_ok=True)

    console.print(f"[green]Downloaded[/green] catchment [bold]{cname}[/bold] → {path}")


@app.command()
def restore(
    from_uri: str = typer.Option(..., "--from", help="The state backup location to restore "
                                                     "from, as given to --state-backup."),
    path: Path = typer.Option(
        Path(".duckstring"), "--path", help="State directory to restore into (default ./.duckstring)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the overwrite confirmation."),
) -> None:
    """Restore state from a --state-backup location into a local directory, to seed a new machine by hand.

    A Catchment with a state backup configured does this automatically when its state directory is empty.
    """
    from duckstring.catchment.state_sync import restore_state

    _validate_data_uri(from_uri, flag="--from")
    if path.exists() and any(path.iterdir()) and not yes:
        typer.confirm(f"{path} is not empty — overwrite where names collide?", default=False, abort=True)
    try:
        ok = restore_state(path, from_uri)
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"Error: restore failed — {exc}", err=True)
        raise typer.Exit(1) from exc
    if ok:
        typer.secho(f"Restored state from {from_uri} → {path}", fg="green")
    else:
        typer.echo(f"No state found at {from_uri} (nothing to restore).")


@app.command(name="set-default")
def set_default(
    name: str = typer.Argument(..., help="Name of the registered Catchment to use as default."),
) -> None:
    """Set the Catchment used when -c is omitted."""
    from .config import list_catchments, set_default_catchment

    registered = {n for n, _ in list_catchments()}
    if name not in registered:
        typer.echo(f"Error: no catchment '{name}' registered.", err=True)
        raise typer.Exit(1)
    set_default_catchment(name)
    typer.echo(f"Default catchment set to '{name}'.")


app.add_typer(records_app, name="records")
app.add_typer(media_app, name="media")
