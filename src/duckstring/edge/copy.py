"""The copy (plans/edge-apps.md): a Source line's published files, kept in an Edge's storage for an App's instances
there.

:func:`deliver` makes the copy match the Source's published layout as one publish would: the Source's sidecar is read
first (the snapshot), every file the copy lacks, or holds at another size, is uploaded, and the sidecar is written
last, so a reader never sees half a Run. Only what changed travels. A file the Source no longer has stays in the copy
for :data:`GRACE_S`, since requests in flight at an Edge hold no lease the Catchment can see; the files waiting to go
are kept in the copy's ``_duckstring_copy.json``. The data plane reads a copy as it reads any published line.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

SIDECAR = "_trickle.json"
LEDGER = "_duckstring_copy.json"
GRACE_S = 15 * 60


def _now() -> datetime:
    return datetime.now(timezone.utc)


def files(store) -> dict[str, int]:
    """``{relative path: size}`` for every file under ``store``, leaving out staging (any name starting with ``.``)."""
    out: dict[str, int] = {}
    if store.is_local:
        root = store.root
        if not root.is_dir():
            return out
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for n in filenames:
                if n.startswith("."):
                    continue
                path = os.path.join(dirpath, n)
                out[os.path.relpath(path, root).replace(os.sep, "/")] = os.path.getsize(path)
        return out
    fs = store.fs
    key = fs._strip_protocol(store._key()).rstrip("/")  # find() answers without the scheme
    try:
        found = fs.find(key, detail=True)
    except FileNotFoundError:
        return out
    for path, info in found.items():
        if info.get("type") == "directory":
            continue
        rel = path[len(key):].lstrip("/") if path.startswith(key) else path.rsplit("/", 1)[-1]
        if rel and not any(p.startswith(".") for p in rel.split("/")):
            out[rel] = int(info.get("size") or 0)
    return out


def _parts(rel: str) -> tuple[str, ...]:
    return tuple(rel.split("/"))


def deliver(source, dest, *, now: datetime | None = None, grace_s: float = GRACE_S) -> dict:
    """Bring the copy at ``dest`` up to the Source's published state at ``source`` (both
    :class:`~duckstring.storage.Storage`). Returns ``{"files", "bytes", "removed", "sidecar"}``: what was uploaded and
    removed, and the sidecar written. Raises when the Source has published nothing."""
    now = now or _now()
    sidecar = source.read_text(SIDECAR)  # first: every file it names was written before it
    if sidecar is None:
        raise FileNotFoundError("the Source has published nothing yet")
    have = files(dest)
    want = files(source)
    copied = sent = 0
    for rel, size in sorted(want.items()):
        if rel in (SIDECAR, LEDGER) or have.get(rel) == size:
            continue
        p = _parts(rel)
        if source.is_local:
            dest.put_file(source._abs(*p), *p)
        else:
            dest.write_bytes(source.read_bytes(*p), *p)
        copied += 1
        sent += size
    try:
        ledger = json.loads(dest.read_text(LEDGER) or "{}")
    except ValueError:
        ledger = {}
    removed = 0
    gone = {rel for rel in have if rel not in want and rel not in (SIDECAR, LEDGER)}
    waiting = {}
    for rel in sorted(gone):
        since = ledger.get(rel)
        if since is None:
            waiting[rel] = now.isoformat()
        elif (now - datetime.fromisoformat(since)).total_seconds() >= grace_s:
            dest.remove(*_parts(rel))
            removed += 1
        else:
            waiting[rel] = since
    if waiting != ledger:
        dest.write_text(json.dumps(waiting, sort_keys=True), LEDGER)
    dest.write_text(sidecar, SIDECAR)  # last: the copy's commit point
    return {"files": copied, "bytes": sent, "removed": removed, "sidecar": sidecar}
