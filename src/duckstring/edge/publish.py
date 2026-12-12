"""Putting an App line's build into Edge storage, from the Catchment (plans/edge-storage.md).

:func:`publish_build` uploads one build (the code, the static files and their index, the environment overlay, the
manifest last) under a name that hashes its contents, so it is never rewritten and a CDN may cache it for good.
:func:`point` makes it the line's current build (``current.json``, the only file that changes), :func:`prune` drops
old builds after a grace, and :func:`unpublish` takes a line off an Edge.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import mimetypes
import os
import shutil
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import (
    CODE,
    FORMAT,
    MANIFEST,
    POINTER,
    STATIC,
    STATIC_INDEX,
    build_dir,
    build_name,
    env_path,
    freshness_path,
    image_packages_path,
    line_dir,
    parts,
    sources_dir,
)

# Builds kept besides the current one: the one before it, and any published within this long, since requests and
# instances in flight at an Edge hold no lease the Catchment can see.
KEEP_FOR = timedelta(hours=1)
_UPLOADERS = 8


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ─── the files ───────────────────────────────────────────────────────────────


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    return info


_SKIP = {"__pycache__"}  # bytecode an App instance on the Catchment writes into its deployed directory


def write_tarball(source: Path, dest: Path, *, skip: set[str] = frozenset()) -> str:
    """``source``'s contents as a gzipped tar at ``dest``, the same bytes for the same files (sorted members, no
    times or owners), so its hash names its contents. Directories named in ``skip`` are left out. Returns the hash
    (sha256, hex)."""
    source = Path(source)
    entries = []
    for dirpath, dirnames, filenames in os.walk(source):
        dirnames[:] = [d for d in dirnames if d not in skip]
        entries.extend(Path(dirpath) / n for n in dirnames + filenames)
    with open(dest, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for path in sorted(entries, key=lambda p: p.relative_to(source).as_posix()):
                    tar.add(path, arcname=path.relative_to(source).as_posix(), recursive=False, filter=_tar_filter)
    return _sha256_file(dest)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def static_index(static_dir: Path) -> dict[str, dict]:
    """``{path: {size, sha256, type}}`` for every file under an App's ``static`` directory: what an Edge needs to
    answer a path (and tell a miss) without a request to storage, with the hash as its ETag."""
    out: dict[str, dict] = {}
    static_dir = Path(static_dir)
    for path in sorted(static_dir.rglob("*")):
        if path.is_file():
            rel = path.relative_to(static_dir).as_posix()
            out[rel] = {"size": path.stat().st_size, "sha256": _sha256_file(path),
                        "type": mimetypes.guess_type(rel)[0] or "application/octet-stream"}
    return out


# ─── a build ─────────────────────────────────────────────────────────────────


def image_packages(storage, version: str) -> str | None:
    """The Edge image's package list for a Duckstring version, when its operator put one in Edge storage."""
    try:
        return storage.read_text(*parts(image_packages_path(version)))
    except Exception:  # noqa: BLE001 - an unreadable list means a complete overlay, never a failed deploy
        return None


def _versions() -> tuple[str, str | None]:
    from importlib import metadata

    from .. import __version__

    try:
        trickle = metadata.version("duckstring-trickle")
    except metadata.PackageNotFoundError:
        trickle = None
    return __version__, trickle


def _overlay(storage, *, root: Path, source_dir: Path, edge: dict, base: str | None) -> str | None:
    """Make sure the App's overlay for this Edge is in Edge storage; its path there, or ``None`` without one. Built
    overlays are kept under ``{root}/edge-envs/`` so several Edges, or a retry, build once."""
    from .overlay import build_overlay, overlay_key

    key = overlay_key(source_dir, python=edge["python"], platform=edge["platform"], base=base, edge=edge["name"])
    if key is None:
        return None
    path = env_path(key)
    if storage.exists(*parts(path)):
        return path
    cache = Path(root) / "edge-envs"
    cache.mkdir(parents=True, exist_ok=True)
    tarball = cache / f"{key}.tar.gz"
    if not tarball.is_file():
        work = Path(tempfile.mkdtemp(prefix=f".{key}-", dir=cache))
        try:
            build_overlay(source_dir, work / "env", python=edge["python"], platform=edge["platform"], base=base)
            write_tarball(work / "env", work / "env.tar.gz")
            (work / "env.tar.gz").replace(tarball)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    storage.put_file(tarball, *parts(path))
    return path


def publish_build(storage, *, root: Path, edge: dict, name: str, major: int, version: str, source_dir: Path,
                  app: dict, sources: dict[str, int]) -> dict:
    """Upload one build of the App line ``name@major`` (its deployed directory ``source_dir`` and validated ``[app]``
    config ``app``) to an Edge's ``storage``, the manifest last, and return the manifest. Nothing is uploaded
    again for a build that is already there. Raises on any failure, with the build left unreferenced."""
    source_dir = Path(source_dir)
    duckstring_version, trickle_version = _versions()
    base = image_packages(storage, duckstring_version)
    env = _overlay(storage, root=root, source_dir=source_dir, edge=edge, base=base)
    work = Path(tempfile.mkdtemp(prefix=".edge-build-", dir=root))
    try:
        code = work / CODE
        code_sha = write_tarball(source_dir, code, skip=_SKIP)
        digest = hashlib.sha256(json.dumps(
            [code_sha, env, duckstring_version, trickle_version, edge["python"], edge["platform"]]).encode()
        ).hexdigest()
        build = build_name(version, digest)
        prefix = build_dir(name, major, build)
        existing = storage.read_text(*parts(prefix), MANIFEST)
        if existing:
            return json.loads(existing)
        static = app.get("static")
        index = static_index(source_dir / static) if static else None
        storage.put_file(code, *parts(prefix), CODE)
        if index is not None:
            static_root = source_dir / static
            with ThreadPoolExecutor(_UPLOADERS) as pool:
                list(pool.map(lambda rel: storage.put_file(static_root / rel, *parts(prefix), STATIC, *parts(rel)),
                              index))
            storage.write_bytes(json.dumps(index, sort_keys=True).encode(), *parts(prefix), STATIC_INDEX)
        manifest = {
            "format": FORMAT, "name": name, "major": major, "version": version, "build": build,
            "published_at": _now().isoformat(),
            "duckstring": duckstring_version, "trickle": trickle_version,
            "python": edge["python"], "platform": edge["platform"],
            "code": f"{prefix}/{CODE}", "env": env,
            "static": f"{prefix}/{STATIC}" if index is not None else None,
            "static_index": f"{prefix}/{STATIC_INDEX}" if index is not None else None,
            "path": f"/apps/{name}/v{major}",
            "app": {"command": app.get("command"), "health": app.get("health"), "strip_path": app.get("strip_path", True),
                    "splash": app.get("splash", True),
                    "idle_timeout_s": app.get("idle_timeout_s"), "memory": app.get("memory"),
                    "state": app.get("state"), "records": app.get("records", False), "media": app.get("media", False),
                    "instances": app.get("instances", 1), "min_instances": app.get("min_instances", 0),
                    "concurrency": app.get("concurrency"), "stop_grace_s": app.get("stop_grace_s")},
            "sources": dict(sources),
            # Where the line's copies of its Sources are, and its freshness (plans/edge-apps.md), for its instances.
            "data": sources_dir(name, major), "freshness": freshness_path(name, major),
        }
        storage.write_bytes(json.dumps(manifest, indent=1, sort_keys=True).encode(), *parts(prefix), MANIFEST)
        return manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def point(storage, manifest: dict, *, deployed_at: str | None = None) -> None:
    """Make ``manifest``'s build the line's current one: ``current.json``, a copy of the manifest (plus the deploy's
    ``deployed_at``), so a reader needs one request."""
    pointer = {**manifest, "deployed_at": deployed_at}
    storage.write_bytes(json.dumps(pointer, indent=1, sort_keys=True).encode(),
                        *parts(line_dir(manifest["name"], manifest["major"])), POINTER)


def current(storage, name: str, major: int) -> dict | None:
    text = storage.read_text(*parts(line_dir(name, major)), POINTER)
    return json.loads(text) if text else None


def prune(storage, name: str, major: int, *, now: datetime | None = None) -> list[str]:
    """Remove the line's builds other than the current one, the newest of the rest (the one before it) and any
    published within :data:`KEEP_FOR`. A build without a manifest (an upload that didn't finish, or one in progress)
    is left alone. Returns the builds removed."""
    now = now or _now()
    cur = current(storage, name, major)
    builds = storage.child(*parts(line_dir(name, major)), "builds")
    dated: list[tuple[datetime, str]] = []
    for build in builds.subdir_names():
        text = builds.read_text(build, MANIFEST)
        if not text:
            continue
        try:
            dated.append((datetime.fromisoformat(json.loads(text)["published_at"]), build))
        except (KeyError, ValueError):
            continue
    keep = {cur["build"]} if cur else set()
    rest = sorted((d for d in dated if d[1] not in keep), reverse=True)
    if rest:
        keep.add(rest[0][1])
    removed = []
    for published, build in dated:
        if build in keep or now - published < KEEP_FOR:
            continue
        builds.rmtree(build)
        removed.append(build)
    return removed


def unpublish(storage, name: str, major: int) -> None:
    """Take the line off the Edge: ``current.json`` first, so the Edge stops serving it, then its builds."""
    storage.remove(*parts(line_dir(name, major)), POINTER)
    storage.rmtree(*parts(line_dir(name, major)))
