"""An App's environment for an Edge (plans/edge-storage.md): an **overlay**, a directory an instance puts first on
``PYTHONPATH`` over the Edge's image, which carries Duckstring.

It is built on the Catchment for the Edge's platform with uv (``--target``, ``--python-platform``,
``--python-version``), so the Catchment's own machine needn't match the Edge's: first exactly what the App's lock
says (without Duckstring and Trickle), then this Catchment's Duckstring and Trickle into the same directory, so where
the lock and Duckstring disagree Duckstring wins, as in :func:`duckstring.environments.ensure_env`. Then every
distribution the image already has at the same version (its ``packages.txt``) is removed, so an instance fetches
only the difference. An App without a ``pyproject.toml`` has no overlay: the image is its environment.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

from ..environments import EnvError, _run_uv, duckstring_requirement, pond_env


def canonical(name: str) -> str:
    """A distribution's name as packaging compares them (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_packages(text: str | None) -> dict[str, str]:
    """``name==version`` lines (``pip freeze``/``uv pip freeze``) → ``{canonical name: version}``; anything else is
    skipped (comments, editable or URL installs, which never match a built distribution)."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line and not line.startswith("-"):
            name, version = line.split("==", 1)
            name = name.split("[", 1)[0].strip()
            if name and version.strip():
                out[canonical(name)] = version.strip()
    return out


def _check_python(spec, python: str, edge: str) -> None:
    if spec.python_version is None:
        return
    pinned = spec.python_version.decode().strip()
    if pinned and not (pinned == python or pinned.startswith(python + ".")):
        raise EnvError(f"the App pins Python {pinned} in .python-version, but the Edge {edge!r} runs Python {python}: "
                       "pin the Edge's version, or define the Edge with --python")


def overlay_key(source_dir: Path, *, python: str, platform: str, base: str | None, edge: str = "") -> str | None:
    """Names an overlay by everything that decides its contents; ``None`` for an App without a ``pyproject.toml``.
    Raises :class:`EnvError` for a missing lock or a Python pin the Edge doesn't run."""
    spec = pond_env(Path(source_dir))
    if spec is None:
        return None
    _check_python(spec, python, edge)
    h = hashlib.sha256()
    for part in (spec.pyproject, spec.lock, python.encode(), platform.encode(),
                 json.dumps(duckstring_requirement()).encode(), (base or "").encode()):
        h.update(hashlib.sha256(part).digest())
    return h.hexdigest()[:24]


def _portable(args: list[str]) -> list[str]:
    """``uv pip install`` arguments without editables: a target directory is copied to another machine, so a
    development checkout is installed as a built copy."""
    return [a for a in args if a != "-e"]


def _requirements(source_dir: Path, dest: Path) -> bool:
    """The App's lock as a requirements file, without the project, Duckstring and Trickle; ``False`` when that
    leaves nothing to install."""
    _run_uv(["export", "--frozen", "--no-hashes", "--no-dev", "--no-emit-project", "--no-emit-package", "duckstring",
             "--no-emit-package", "duckstring-trickle", "--quiet", "--output-file", str(dest)], cwd=source_dir)
    lines = []
    for line in dest.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("-e "):  # a path dependency: installed as a copy
            line = stripped[3:]
        lines.append(line)
    dest.write_text("\n".join(lines) + "\n")
    return any(ln.strip() and not ln.strip().startswith("#") for ln in lines)


def _wheel_tags(dist_info: Path) -> list[str]:
    wheel = dist_info / "WHEEL"
    if not wheel.is_file():
        return []
    return [ln.split(":", 1)[1].strip() for ln in wheel.read_text(errors="replace").splitlines()
            if ln.startswith("Tag:")]


def _fits(tag: str, platform: str) -> bool:
    """Whether a wheel tag runs on ``platform`` (uv's ``--python-platform``). Only Linux targets are judged."""
    if "linux" not in platform:
        return True
    arch = platform.split("-", 1)[0] if "-" in platform else "x86_64"
    plats = tag.rsplit("-", 1)[-1].split(".")
    return any(p == "any" or ("linux" in p and p.endswith(arch)) for p in plats)


def check_platform(target: Path, platform: str) -> None:
    """Raise :class:`EnvError` naming every installed distribution built for another platform: uv builds a source
    distribution with the Catchment's own interpreter, which is right for pure Python and wrong for a compiled
    package."""
    wrong = []
    for dist_info in sorted(Path(target).glob("*.dist-info")):
        tags = _wheel_tags(dist_info)
        if tags and not any(_fits(t, platform) for t in tags):
            wrong.append(f"{dist_info.name.removesuffix('.dist-info')} ({tags[0]})")
    if wrong:
        raise EnvError(f"built for another platform than the Edge's ({platform}): {', '.join(wrong)}. Such a package "
                       "has no wheel for the Edge's platform, so it was compiled here; use a version that publishes one")


def _metadata(dist_info: Path) -> tuple[str, str] | None:
    meta = dist_info / "METADATA"
    if not meta.is_file():
        return None
    name = version = None
    for line in meta.read_text(errors="replace").splitlines():
        if line.startswith("Name:"):
            name = line[5:].strip()
        elif line.startswith("Version:"):
            version = line[8:].strip()
        elif not line.strip():
            break
        if name and version:
            break
    return (name, version) if name and version else None


def remove_provided(target: Path, provided: dict[str, str]) -> list[str]:
    """Remove from ``target`` every distribution ``provided`` has at the same version (files from its ``RECORD``),
    and return their names."""
    target = Path(target).resolve()
    removed = []
    for dist_info in sorted(target.glob("*.dist-info")):
        meta = _metadata(dist_info)
        if meta is None or provided.get(canonical(meta[0])) != meta[1]:
            continue
        record = dist_info / "RECORD"
        dirs: set[Path] = set()
        if record.is_file():
            for line in record.read_text(errors="replace").splitlines():
                rel = line.split(",", 1)[0].strip()
                if not rel:
                    continue
                path = (target / rel).resolve()
                if target not in path.parents:
                    continue
                path.unlink(missing_ok=True)
                dirs.add(path.parent)
        shutil.rmtree(dist_info, ignore_errors=True)
        for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):  # emptied package directories
            while d != target and target in d.parents:
                try:
                    d.rmdir()
                except OSError:
                    break
                d = d.parent
        removed.append(meta[0])
    return removed


def build_overlay(source_dir: Path, target: Path, *, python: str, platform: str, base: str | None) -> None:
    """Build the overlay for an App into ``target`` (emptied first). Raises :class:`EnvError` with uv's output."""
    source_dir, target = Path(source_dir), Path(target)
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    common = ["--quiet", "--target", str(target), "--python-platform", platform, "--python-version", python]
    requirements = target.parent / f"{target.name}.requirements.txt"
    try:
        if _requirements(source_dir, requirements):
            _run_uv(["pip", "install", *common, "--no-deps", "--requirements", str(requirements)], cwd=source_dir)
    finally:
        requirements.unlink(missing_ok=True)
    _run_uv(["pip", "install", *common, *_portable(duckstring_requirement())], cwd=source_dir)
    check_platform(target, platform)
    if base:
        remove_provided(target, parse_packages(base))
