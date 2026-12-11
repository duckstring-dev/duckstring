from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Optional

import typer


def _read_pond_toml(cwd: Path) -> dict:
    from ..core import read_pond_toml

    if not (cwd / "pond.toml").exists():
        typer.echo("Error: no pond.toml found in the current directory.", err=True)
        typer.echo("Are you in a Pond project root? Run 'duckstring pond init <name>' to create one.", err=True)
        raise typer.Exit(1)
    return read_pond_toml(cwd)


def _zip_pond(cwd: Path) -> bytes:
    """The deploy archive: every file ``.pondignore`` (or its defaults) doesn't exclude."""
    from ..pondignore import deployed_files

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in deployed_files(cwd):
            zf.write(cwd / rel, rel)
    return buf.getvalue()


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def _summary(pond_dir: Path) -> tuple[int, int]:
    """(file count, total bytes) of what a deploy of ``pond_dir`` uploads."""
    from ..pondignore import deployed_files

    files = deployed_files(pond_dir)
    return len(files), sum((pond_dir / rel).stat().st_size for rel in files)


def _dry_run(console, pond_dir: Path) -> None:
    """List what a deploy would upload, without contacting a Catchment."""
    from ..pondignore import IGNORE_FILE, deployed_files

    info = _read_pond_toml(pond_dir)
    name = info.get("pond", {}).get("name", pond_dir.name)
    files = deployed_files(pond_dir)
    total = 0
    console.print(f"[bold]{name}[/bold] would upload:")
    for rel in files:
        size = (pond_dir / rel).stat().st_size
        total += size
        console.print(f"  {rel.as_posix():<60} {_size(size):>10}")
    rules = IGNORE_FILE if (pond_dir / IGNORE_FILE).is_file() else "the default .pondignore rules"
    console.print(f"[dim]{len(files)} files, {_size(total)} (excluding files matched by {rules})[/dim]")


# A first deploy of a Pond with its own environment builds that environment on the Catchment.
_DEPLOY_TIMEOUT_S = 900


def _deploy_one(
    console,
    pond_dir: Path,
    url: str,
    cfg: dict,
    catchment_name: str,
    git: Optional[str],
    yes: bool,
    force: bool = False,
    edge_retry: bool = False,
) -> bool:
    """Deploy a single pond directory. Returns True on success, False if skipped."""
    from . import _http

    info = _read_pond_toml(pond_dir)
    pond_section = info.get("pond", {})
    name = pond_section.get("name", "unknown")
    version = pond_section.get("version", "0.0.0")
    pond_type = pond_section.get("type", "pond")

    from ..environments import EnvError, pond_env

    try:
        pond_env(pond_dir)  # a pyproject.toml needs a uv.lock; fail here rather than after the upload
    except EnvError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from None

    try:
        import httpx as _httpx

        from .config import auth_headers
        _r = _httpx.get(f"{url}/api/ponds/{name}/versions/{version}", headers=auth_headers(cfg), timeout=5.0)
        if _r.status_code == 200:
            version_exists: bool | None = True
            version_active = bool(_r.json().get("is_active"))
        elif _r.status_code == 404:
            version_exists = False
            version_active = False
        else:
            version_exists = None
            version_active = False
    except Exception:
        version_exists = None
        version_active = False

    mode = f"git:{git}" if git else "local"
    console.print(f"Deploying [bold]{name}[/bold] v[bold]{version}[/bold] ([dim]{mode}[/dim]) → [bold]{catchment_name}[/bold]")
    if version_exists is True and version_active and pond_type == "app":
        console.print("[yellow]This version is currently deployed. Its running instance will be stopped, and the "
                      "next request starts the new deploy.[/yellow]")
    elif version_exists is True and version_active and not force:
        typer.echo(f"Error: {name} {version} is already deployed. Bump the version in pond.toml, or pass --force "
                   "to replace it in place.", err=True)
        raise typer.Exit(1)
    elif version_exists is True and version_active:
        console.print("[yellow]This version is currently deployed and will be replaced in place. A running Duck "
                      "keeps the code it loaded until it restarts.[/yellow]")
    elif version_exists is True:
        # The version's deployment record + run history survive a removal, but nothing is live against
        # it — redeploying re-activates the retired line rather than overwriting a running one.
        console.print("[yellow]This version was previously removed (history kept); redeploying will restore it.[/yellow]")
    elif version_exists is False:
        console.print("[dim]New version — no conflicts.[/dim]")
    else:
        console.print("[dim]Could not check for conflicts — proceed with care.[/dim]")

    # A Puddle of this line there (pond puddle deploy) is replaced once confirmed.
    puddle = _puddle_there(url, cfg, name, version)
    if puddle is not None:
        console.print(f"[yellow]{name}@{puddle['major']} is a Puddle on {catchment_name} (from {puddle['owner']}'s "
                      f"definitions): this deploy replaces it.[/yellow]")
        if not yes and not typer.confirm("Replace the Puddle?", default=False):
            typer.echo("Not replaced.", err=True)
            raise typer.Exit(1)

    if not yes:
        confirmed = typer.confirm("Do you wish to proceed?", default=True)
        if not confirmed:
            console.print("[dim]Skipped.[/dim]")
            return False

    if git:
        import subprocess

        try:
            repo_url = subprocess.check_output(
                ["git", "remote", "get-url", "origin"], cwd=pond_dir, text=True
            ).strip()
        except subprocess.CalledProcessError:
            typer.echo("Error: could not read git remote 'origin'. Is this a git repo with a remote?", err=True)
            raise typer.Exit(1) from None

        resp = _http.post(
            f"{url}/api/deploy", auth=cfg,
            json={"name": name, "version": version, "type": pond_type, "git_ref": git, "repo_url": repo_url,
                  "force": force, "replace_puddle": puddle is not None, "edge_retry": edge_retry},
            timeout=_DEPLOY_TIMEOUT_S,
        )
    else:
        count, total = _summary(pond_dir)
        console.print(f"[dim]Uploading {count} files ({_size(total)}).[/dim]")
        archive = _zip_pond(pond_dir)
        resp = _http.post(
            f"{url}/api/deploy", auth=cfg,
            files={"pond": ("pond.zip", archive, "application/zip")},
            data={"name": name, "version": version, "type": pond_type, **({"force": "true"} if force else {}),
                  **({"replace_puddle": "true"} if puddle is not None else {}),
                  **({"edge_retry": "true"} if edge_retry else {})},
            timeout=_DEPLOY_TIMEOUT_S,
        )

    console.print(f"[green]Deployed[/green] [bold]{name}@{version}[/bold] to [bold]{catchment_name}[/bold].")
    _print_compat(console, resp)
    _print_secrets(console, resp)
    _print_edges(console, resp)
    _print_puddles_read(console, url, cfg, info)
    return True


def _print_edges(console, resp) -> None:
    """Where an App's build went: each Edge, with the build now current there or why it isn't yet."""
    try:
        edges = resp.json().get("edges") or {}
    except Exception:  # noqa: BLE001 - an older Catchment, or no body
        return
    for edge, outcome in edges.items():
        if outcome.startswith(("retrying", "not defined")):
            console.print(f"[yellow]Edge {edge}: {outcome}[/yellow]")
        else:
            console.print(f"[dim]Edge {edge}: build {outcome}[/dim]")


def _print_secrets(console, resp) -> None:
    """Secrets the Pond declares that the Catchment has nowhere: a Ripple reading one fails until it is set."""
    try:
        missing = resp.json().get("secrets_missing") or []
    except Exception:  # noqa: BLE001 - an older Catchment, or no body
        return
    if missing:
        console.print(f"[yellow]Not set on the Catchment: {', '.join(missing)}[/yellow] "
                      "[dim](duckstring secret set NAME)[/dim]")


def _print_compat(console, resp) -> None:
    """Uses of APIs the Catchment's Duckstring removed: they fail when their Ripple runs (duckstring pond check)."""
    try:
        compat = resp.json().get("compat") or []
    except Exception:  # noqa: BLE001 - an older Catchment, or no body
        return
    if compat:
        console.print(f"[yellow]Uses {len(compat)} removed {'API' if len(compat) == 1 else 'APIs'}, which will fail "
                      "when run (duckstring pond check --fix):[/yellow]")
        for f in compat:
            console.print(f"  {f['path']}:{f['line']}: {f['message']}")


def _puddles(url: str, cfg: dict) -> list[dict]:
    """The Puddles on a Catchment (empty from one that predates them)."""
    import httpx

    from .config import auth_headers

    try:
        r = httpx.get(f"{url}/api/puddles", headers=auth_headers(cfg), timeout=5.0)
        return r.json().get("puddles", []) if r.status_code == 200 else []
    except Exception:  # noqa: BLE001 - only a note
        return []


def _puddle_there(url: str, cfg: dict, name: str, version: str) -> dict | None:
    major = int(str(version).split(".")[0])
    return next((p for p in _puddles(url, cfg) if p["source"] == name and p["major"] == major), None)


def _print_puddles_read(console, url: str, cfg: dict, info: dict) -> None:
    """Name the Sources the Pond reads as Puddles there, so production data never arrives unannounced."""
    from ..keys import spec_major

    wanted = {(s, spec_major(str(v))) for s, v in (info.get("sources") or {}).items()}
    read = [p for p in _puddles(url, cfg) if (p["source"], p["major"]) in wanted]
    if read:
        listed = ", ".join(f"{p['source']}@{p['major']} ({p['mode']})" for p in read)
        console.print(f"[cyan]Reads as Puddles here:[/cyan] {listed}")


def deploy(
    catchment: Optional[str] = typer.Option(
        None, "--catchment", "-c", help="Catchment to deploy to (default if omitted)."
    ),
    git: Optional[str] = typer.Option(None, "--git", help="Deploy from a git ref (branch, commit, or tag)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompts."),
    all_ponds: bool = typer.Option(False, "--all", help="Deploy all Ponds found in subdirectories of the current directory."),
    dry_run: bool = typer.Option(False, "--dry-run", help="List the files a deploy would upload, and upload nothing."),
    force: bool = typer.Option(False, "--force", help="Replace the version a major line is running, in place."),
    edge_retry: bool = typer.Option(False, "--edge-retry", help="For an App on an Edge: deploy even if publishing to "
                                                                "the Edge fails, and retry that in the background."),
    wait: bool = typer.Option(False, "--wait", help="Wait until the new version has completed a Run (something must "
                                                    "ask for one), then exit as for refresh now --wait."),
    timeout: Optional[str] = typer.Option(None, "--timeout", help="With --wait: how long to wait, e.g. 10m or 2h."),
) -> None:
    """Deploy the Pond project in the current directory to a Catchment.

    Deploying a version replaces the running version of its major line. A new major version is deployed
    alongside the existing ones. Redeploying the version a line is running is refused without --force,
    except for an App, whose running instance is replaced. Files matched by .pondignore (or its defaults:
    puddles/, .env, hidden directories, caches) aren't uploaded; --dry-run lists what would be.

    On a Catchment with Edges, an App is published to each as part of the deploy: its static files, its code and
    its environment. If that fails, so does the deploy, unless --edge-retry is given.
    """
    from rich.console import Console

    console = Console()

    if all_ponds:
        cwd = Path.cwd()
        pond_dirs = sorted(
            d for d in cwd.iterdir()
            if d.is_dir() and (d / "pond.toml").exists()
        )
        if not pond_dirs:
            typer.echo("No pond.toml files found in any subdirectory.", err=True)
            raise typer.Exit(1)
    else:
        pond_dirs = [Path.cwd()]

    if dry_run:
        for pond_dir in pond_dirs:
            _dry_run(console, pond_dir)
        return

    from .config import resolve_catchment

    catchment_name, cfg = resolve_catchment(catchment)
    url = cfg["url"]
    if all_ponds:
        console.print(f"Found [bold]{len(pond_dirs)}[/bold] pond(s): {', '.join(d.name for d in pond_dirs)}")
    deployed = []
    for pond_dir in pond_dirs:
        if all_ponds:
            console.rule(pond_dir.name)
        waiter = _version_waiter(cfg, pond_dir) if wait else None
        if _deploy_one(console, pond_dir, url, cfg, catchment_name, git, yes, force, edge_retry) and waiter is not None:
            deployed.append(waiter)
    if deployed:
        from .wait import parse_timeout

        seconds = parse_timeout(timeout)
        for waiter, version in deployed:
            waiter.wait(lambda e, w=waiter, v=version: w.ran_version(v), seconds, f"Version {version}")


def _version_waiter(cfg: dict, pond_dir: Path):
    """A :class:`~duckstring.cli.wait.Waiter` on the line the Pond in ``pond_dir`` deploys to, made before the
    deploy so a Run the new version completes at once still counts."""
    from .wait import Waiter

    section = _read_pond_toml(pond_dir).get("pond", {})
    version = section.get("version", "0.0.0")
    return Waiter(cfg, section.get("name", "unknown"), int(version.split(".")[0])), version


def remove(
    name: str = typer.Argument(..., help="Pond name to remove."),
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
    major: Optional[int] = typer.Option(None, "--major", "-m", help="Major line to remove (default: highest deployed)."),
    wipe: bool = typer.Option(False, "--wipe", help="Also delete the deployment record, run history and "
                              "deployed code, as if never deployed."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Retire a deployed major line: delete its data, live state, Spouts and alert channels.

    The deployment record and run history are kept, and redeploying restores the line. Ponds downstream are
    blocked until then. The line must be idle with no demand, so `control sleep` it first. --wipe also
    deletes the record, history and deployed code.
    """
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    label = f"{name}@{major}" if major is not None else name
    if not yes:
        detail = ("deletes its data + config AND purges its deployment record + run history — as if never "
                  "deployed") if wipe else "deletes its data + config; keeps run history"
        typer.confirm(f"Remove Pond '{label}' ({detail})?", abort=True)
    params = {**_http.pond_params(major, None), **({"wipe": "true"} if wipe else {})}
    resp = _http.delete(f"{cfg['url']}/api/ponds/{name}", auth=cfg, params=params).json()
    typer.echo(f"Removed '{resp['removed']}'{' (wiped)' if resp.get('wiped') else ''}.")
    if resp.get("spouts_removed"):
        typer.echo(f"  Spouts removed with it: {', '.join(resp['spouts_removed'])}")
    if resp.get("now_blocked"):
        typer.echo(f"  Now blocked (missing source): {', '.join(resp['now_blocked'])}")


def promote(
    pond: str = typer.Argument(..., help="The Pond whose served major to change."),
    major: int = typer.Option(..., "--major", "-m", help="Major version to serve under the Pond's bare name."),
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to use (default if omitted)."),
) -> None:
    """Make a major version the one the Pond's bare name refers to in catalog SQL, or the one an App serves.

    Refused if that major doesn't publish every table currently served. For an App with Records or Media this
    is the cutover: the live major stops, its data is copied into this one and `[app] migrate` runs over the
    copy, this major goes live and the old one is retired (read-only until purged). The App answers 503 while
    the migration runs.
    """
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    got = _http.post(f"{cfg['url']}/api/ponds/{pond}/serve/promote", auth=cfg, json={"major": major}).json()
    if got.get("migrated"):
        typer.echo(f"Promoted {pond}: v{major} is live with v{got['retired']}'s data migrated; "
                   f"v{got['retired']} is retired.")
    else:
        typer.echo(f"Promoted {pond}: its bare name now refers to v{major}.")
