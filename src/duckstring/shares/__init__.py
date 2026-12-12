"""Shares (plans/shares.md): a Share's layout in its store, and reading it.

A Share is a named set of Pond lines kept in a store (any :class:`~duckstring.storage.Storage`). Its root holds
``share.json``, then each line laid out as a data root: ``{pond}/m{major}/data/`` (the published files) and
``{pond}/m{major}/freshness.json`` (written after each delivery). The source's copies write it (:mod:`.copy`); a
reader lands from it, or first brings a replica in a nearer store up to date (:mod:`.replica`).
"""

from __future__ import annotations

import json

FORMAT = 1
SHARE_MANIFEST = "share.json"
FRESHNESS = "freshness.json"


def line(store, pond: str, major: int):
    """A line's directory in a Share (or a replica of one)."""
    return store.child(pond, f"m{major}")


def line_data(store, pond: str, major: int):
    """A line's published files in a Share, laid out as one Pond's data directory."""
    return store.child(pond, f"m{major}", "data")


def manifest(store) -> dict | None:
    """The Share's ``share.json``, or ``None`` when it has none."""
    text = store.read_text(SHARE_MANIFEST)
    return json.loads(text) if text else None


def line_freshness(store, pond: str, major: int) -> dict | None:
    """A line's ``freshness.json`` (``{freshness, changed, version}``), or ``None`` before its first delivery."""
    text = store.read_text(pond, f"m{major}", FRESHNESS)
    return json.loads(text) if text else None
