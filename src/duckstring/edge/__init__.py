"""Edges (plans/edge-storage.md): storage and a CDN, with optional compute, defined on the Catchment as Pools are.
At deploy, an App's static files, its code and its environment go to each Edge the Catchment defines, so an Edge can
serve the static files and start instances without the Catchment.

This module is the layout in Edge storage, shared by the Catchment (:mod:`.publish`), an Edge's instances
(:mod:`.boot`) and the readers of an Edge Share (:mod:`duckstring.shares`)::

    {storage}/
      apps/{name}/m{major}/
        current.json                  the line's manifest (a copy of the build's), written last
        freshness.json                the App's and its Sources' freshness, written by its copies
        sources/{source}/m{major}/data/   each Source's copy (plans/edge-apps.md), laid out as a data root
        builds/{version}-{hash12}/
          manifest.json
          code.tar.gz                 the deployed directory
          static/...                  the [app] static directory, file for file
          static.json                 {path: {size, sha256, type}}
      shares/{share}/                 an Edge Share's replica (plans/shares.md), filled by its readers outside the
                                      source's cloud, laid out as the Share is: {pond}/m{major}/data/ and
                                      {pond}/m{major}/freshness.json
      envs/{key}.tar.gz               environment overlays, shared by every App with the same lock
      images/{version}/packages.txt   the Edge image's distributions for a Duckstring version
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
FRESHNESS = "freshness.json"

# An Edge's name: as a Pool's or a Tap's, something that reads well on a command line.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# The official image (ghcr.io/duckstring-dev/duckstring): Python 3.13 on x86-64 Linux, which an Edge defaults to.
DEFAULT_PYTHON = "3.13"
DEFAULT_PLATFORM = "x86_64-manylinux_2_28"


def line_dir(name: str, major: int) -> str:
    return f"apps/{name}/m{major}"


def sources_dir(name: str, major: int) -> str:
    """Where an App line's copies of its Sources are, laid out as a data root (``{source}/m{major}/data``)."""
    return f"{line_dir(name, major)}/sources"


def freshness_path(name: str, major: int) -> str:
    return f"{line_dir(name, major)}/{FRESHNESS}"


def share_dir(share: str) -> str:
    """An Edge Share's location in Edge storage (plans/shares.md): a second copy of the Share, kept by its source and
    laid out as its store is."""
    return f"shares/{share}"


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

