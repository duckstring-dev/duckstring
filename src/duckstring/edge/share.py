"""The consumer's side of an Edge Share (plans/edge-shares.md): reading a line's freshness and landing its files.

An Edge Duct draws each line of a Share into a local Pond Draw, as a Duct draws an upstream Catchment's, but reads the
Share's storage instead of calling the source Catchment. :func:`line_freshness` reads what the source wrote after its
last delivery; :func:`land` brings the Draw's landing up to the line's published files: the sidecar is read first,
every file not already landed is fetched, and the sidecar is written last, so a Sink never reads half a delivery.
"""

from __future__ import annotations

import json

from . import FRESHNESS, SHARE_MANIFEST
from .copy import LEDGER, SIDECAR, files

LANDED = "_duckstring_landed.json"  # {relative path: size} of every file landed, so a pruned one isn't fetched again
ATTEMPTS = 3


def manifest(share) -> dict | None:
    """The Share's ``share.json`` (``share`` is the Share's root :class:`~duckstring.storage.Storage`), or ``None``
    when it has none."""
    text = share.read_text(SHARE_MANIFEST)
    return json.loads(text) if text else None


def line_freshness(share, pond: str, major: int) -> dict | None:
    """A line's ``freshness.json`` (``{freshness, changed, version}``), or ``None`` before its first delivery."""
    text = share.read_text(pond, f"m{major}", FRESHNESS)
    return json.loads(text) if text else None


def line_data(share, pond: str, major: int):
    return share.child(pond, f"m{major}", "data")


def land(source, dest, *, attempts: int = ATTEMPTS) -> dict:
    """Land a Share line's published files (``source``) into a Draw's landing (``dest``). A file the source removed
    mid-landing (its copy keeps removed files for a grace period, which a slow landing can outlast) restarts the
    landing from the newer sidecar, up to ``attempts`` times. Returns ``{"files", "bytes"}``."""
    last: Exception | None = None
    for _ in range(attempts):
        try:
            return _land_once(source, dest)
        except FileNotFoundError as exc:
            last = exc
    raise RuntimeError(f"the Share's files kept changing while they were landed: {last}")


def _land_once(source, dest) -> dict:
    sidecar = source.read_text(SIDECAR)  # first: every file it names was delivered before it
    if sidecar is None:
        raise LookupError("the Share holds nothing for this line yet")
    want = files(source)
    try:
        landed = json.loads(dest.read_text(LANDED) or "{}")
    except ValueError:
        landed = {}
    count = sent = 0
    for rel, size in sorted(want.items()):
        if rel in (SIDECAR, LEDGER, LANDED) or landed.get(rel) == size:
            continue
        parts = tuple(rel.split("/"))
        dest.write_bytes(source.read_bytes(*parts), *parts)
        landed[rel] = size
        count += 1
        sent += size
    landed = {rel: size for rel, size in landed.items() if rel in want}
    dest.write_text(json.dumps(landed, sort_keys=True), LANDED)
    dest.write_text(sidecar, SIDECAR)  # last: the landing's commit point
    return {"files": count, "bytes": sent}
