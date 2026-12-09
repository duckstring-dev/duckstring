"""Edges (plans/edge-storage.md): storage and a CDN, with optional compute, defined on the Catchment as Pools are and
selected by Apps (``[app] edge``). At deploy, an App's static files, its code and its environment go to each Edge it
selects, so an Edge can serve the static files and start instances without the Catchment.

This module is the layout in Edge storage, shared by the Catchment (:mod:`.publish`) and an Edge's instances
(:mod:`.boot`)::

    {storage}/
      apps/{name}/m{major}/
        current.json                  the line's manifest (a copy of the build's), written last
        builds/{version}-{hash12}/
          manifest.json
          code.tar.gz                 the deployed directory
          static/...                  the [app] static directory, file for file
          static.json                 {path: {size, sha256, type}}
      envs/{key}.tar.gz               environment overlays, shared by every App with the same lock
      images/{version}/packages.txt   the Edge image's distributions for a Duckstring version
      data/                           reserved: copies of Sources
      media/                          reserved: Media for an Edge Catchment

Nothing under ``builds/`` or ``envs/`` is rewritten once written; ``current.json`` is the only file that changes.
Paths inside a manifest are relative to the Edge storage's root.
"""

from __future__ import annotations

import re

FORMAT = 1
POINTER = "current.json"
MANIFEST = "manifest.json"
CODE = "code.tar.gz"
STATIC = "static"
STATIC_INDEX = "static.json"

# An Edge's name: as a Pool's or a Tap's, something that reads well on a command line.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# The official image (ghcr.io/duckstring-dev/duckstring): Python 3.13 on x86-64 Linux, which an Edge defaults to.
DEFAULT_PYTHON = "3.13"
DEFAULT_PLATFORM = "x86_64-manylinux_2_28"


def line_dir(name: str, major: int) -> str:
    return f"apps/{name}/m{major}"


def build_dir(name: str, major: int, build: str) -> str:
    return f"{line_dir(name, major)}/builds/{build}"


def env_path(key: str) -> str:
    return f"envs/{key}.tar.gz"


def image_packages_path(version: str) -> str:
    return f"images/{version}/packages.txt"


def build_name(version: str, digest: str) -> str:
    return f"{version}-{digest[:12]}"


def parts(path: str) -> tuple[str, ...]:
    """A manifest path as :class:`~duckstring.storage.Storage` parts."""
    return tuple(p for p in path.split("/") if p)


def app_edges(cfg: dict | None) -> list[str]:
    """The Edges an App's validated ``[app]`` config selects (empty for an App without one, or not an App)."""
    if not cfg:
        return []
    return list(cfg.get("edge") or [])
