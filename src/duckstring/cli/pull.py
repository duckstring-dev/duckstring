"""`duckstring pond pull`: a deployed Pond's code back as a project to work on (the opposite of `pond deploy`)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path, PurePosixPath
from typing import Optional

import typer


def _split(ref: str) -> tuple[str, int | None]:
    name, at, major = ref.partition("@")
    if not at:
        return ref, None
    if not major.isdigit():
        raise typer.BadParameter(f"'{ref}' isn't a Pond as name or name@major")
    return name, int(major)


def _extract(data: bytes, dest: Path, force: bool) -> int:
    """Unpack the archive into ``dest``; how many files. Refuses a folder that isn't empty unless ``force``, and any
    name that would land outside ``dest``."""
    if dest.exists() and not dest.is_dir():
        typer.echo(f"Error: {dest} exists and isn't a folder.", err=True)
        raise typer.Exit(1)
    if dest.is_dir() and any(dest.iterdir()) and not force:
        typer.echo(f"Error: {dest} isn't empty. Pull into another folder with --path, or pass --force to write over "
                   "the files the Pond has (others are kept).", err=True)
        raise typer.Exit(1)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        for n in names:
            p = PurePosixPath(n)
            if p.is_absolute() or ".." in p.parts:
                typer.echo(f"Error: the Catchment sent a file outside the project ({n}).", err=True)
                raise typer.Exit(1)
        dest.mkdir(parents=True, exist_ok=True)
        for n in names:
            target = dest / n
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(n))
    return len(names)


def _pull_one(url: str, cfg: dict, name: str, major: int | None, version: str | None, dest: Path, force: bool,
              skip_missing: bool = False) -> bool:
    from . import _http

    resp = _http.get(f"{url}/api/ponds/{name}/source", auth=cfg, params=_http.pond_params(major, version),
                     allow=(404,) if skip_missing else (), timeout=300)
    if resp.status_code == 404:
        return False
    count = _extract(resp.content, dest, force)
    pulled = resp.headers.get("x-duckstring-version") or version or "?"
    typer.echo(f"Pulled {name} {pulled} into {dest} ({count} file{'s' if count != 1 else ''}).")
    return True


def pull(
    pond: Optional[str] = typer.Argument(None, metavar="[POND]", help="The Pond, as name or name@major."),
    catchment: Optional[str] = typer.Option(None, "--catchment", "-c", help="Catchment to pull from (default if omitted)."),
    major: Optional[int] = typer.Option(None, "--major", "-m", help="The major line (default: the highest deployed)."),
    version: Optional[str] = typer.Option(None, "--version", "-v",
                                          help="A version still on the Catchment (default: the one the line runs)."),
    path: Optional[Path] = typer.Option(None, "--path", help="Where to write it (default: ./POND, or with --all the "
                                                            "current directory)."),
    all_ponds: bool = typer.Option(False, "--all", help="Pull every deployed Pond, each into a folder of its own."),
    force: bool = typer.Option(False, "--force", help="Write into a folder that isn't empty, over the files the Pond "
                                                     "has (others are kept)."),
) -> None:
    """Download a deployed Pond's code as a project to work on: what its deploy uploaded, without data.

    The folder gets the Pond's pond.toml, code, pyproject.toml and uv.lock, as deployed (files .pondignore left out
    are not on the Catchment). Bump the version in pond.toml and `pond deploy` from it. With --all, every deployed
    Pond goes into a folder named after it (name_vMAJOR where a Pond has more than one major line); Draws, Spouts
    and Puddles, which have no code of their own, are skipped. Needs a full key.
    """
    from . import _http
    from .config import resolve_catchment

    _, cfg = resolve_catchment(catchment)
    url = cfg["url"]
    if all_ponds:
        if pond or major is not None or version is not None:
            raise typer.BadParameter("--all pulls every Pond: leave out POND, --major and --version")
        ponds = [p for p in _http.get(f"{url}/api/status", auth=cfg).json().get("ponds", [])
                 if not (p.get("is_draw") or p.get("is_spout") or p.get("is_copy") or p.get("is_puddle"))]
        lines: dict[str, list[int]] = {}
        for p in ponds:
            lines.setdefault(p["name"], []).append(int(p["major"]))
        base = path or Path(".")
        pulled = 0
        for name, majors in sorted(lines.items()):
            for m in sorted(majors):
                dest = base / (name if len(majors) == 1 else f"{name}_v{m}")
                pulled += _pull_one(url, cfg, name, m, None, dest, force, skip_missing=True)
        if not pulled:
            typer.echo("No deployed Ponds with code to pull.")
        return
    if not pond:
        raise typer.BadParameter("name the Pond to pull, or pass --all")
    name, ref_major = _split(pond)
    if ref_major is not None and major is not None and ref_major != major:
        raise typer.BadParameter(f"'{pond}' and --major {major} name different major lines")
    _pull_one(url, cfg, name, ref_major if ref_major is not None else major, version, path or Path(name), force)
