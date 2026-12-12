"""The copy (plans/edge-apps.md, plans/shares.md): one store's published files kept in another, as one publish
would leave them.

:func:`deliver` reads the source's sidecar first (the snapshot), sends every file the destination lacks or holds at
another size, and writes the sidecar last, so a reader never sees half a Run. Only what changed travels. A file the
source no longer has stays for a grace period (``grace_s``), since readers in flight hold no lease the writer can
see; the files waiting to go are kept in ``_duckstring_copy.json``. It never sets the destination back: a sidecar
whose run stamp is older than the one there isn't written.

Used three ways: an Edge App's copy of a Source (the Catchment's publish to its Edge), a Share's copy (the Catchment's
publish to the Share's store, with ``sums``: each file's MD5 in ``_duckstring_sums.json``, which readers check a
replica's files against), and a replica (one store to another, by a reader; see :mod:`.replica`).
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone

SIDECAR = "_trickle.json"
LEDGER = "_duckstring_copy.json"
SUMS = "_duckstring_sums.json"
RUN_KEY = "_duckstring_run"
GRACE_S = 15 * 60
# Every name a copy writes besides the published files: never copied, landed or summed as data.
BOOKKEEPING = frozenset({SIDECAR, LEDGER, SUMS})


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


def md5_of(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _md5_file(store, rel: str) -> str:
    h = hashlib.md5(usedforsecurity=False)
    if store.is_local:
        with open(store._abs(*_parts(rel)), "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    return md5_of(store.read_bytes(*_parts(rel)))


def run_f(sidecar: str | None) -> datetime | None:
    """The run stamp's freshness in a sidecar's text (the publish it is), or ``None`` without one."""
    try:
        f = (json.loads(sidecar or "{}").get(RUN_KEY) or {}).get("f")
        return datetime.fromisoformat(f) if f else None
    except (ValueError, AttributeError, TypeError):
        return None


def deliver(source, dest, *, now: datetime | None = None, grace_s: float = GRACE_S, sums: bool = False,
            tick=None) -> dict:
    """Bring ``dest`` up to the published state at ``source`` (both :class:`~duckstring.storage.Storage`).
    ``sums`` also keeps each file's MD5 in ``_duckstring_sums.json`` (written before the sidecar). ``tick`` is called
    after each file sent (a lease's renewal). Returns ``{"files", "bytes", "removed", "sidecar", "behind"}``: what was
    sent and removed, the sidecar written, and whether ``dest`` already held a newer publish (then nothing is
    written). Raises when the source has published nothing."""
    from ..storage import copy_object

    now = now or _now()
    sidecar = source.read_text(SIDECAR)  # first: every file it names was written before it
    if sidecar is None:
        raise FileNotFoundError("the Source has published nothing yet")
    held_f, new_f = run_f(dest.read_text(SIDECAR)), run_f(sidecar)
    if held_f is not None and new_f is not None and held_f > new_f:
        return {"files": 0, "bytes": 0, "removed": 0, "sidecar": None, "behind": True}
    have = files(dest)
    want = files(source)
    copied = sent = 0
    sent_names = set()
    for rel, size in sorted(want.items()):
        if rel in BOOKKEEPING or have.get(rel) == size:
            continue
        copy_object(source, dest, *_parts(rel))
        sent_names.add(rel)
        copied += 1
        sent += size
        if tick is not None:
            tick()
    if sums:
        try:
            known = json.loads(dest.read_text(SUMS) or "{}")
        except ValueError:
            known = {}
        table = {rel: known[rel] if rel in known and rel not in sent_names else _md5_file(source, rel)
                 for rel in sorted(want) if rel not in BOOKKEEPING}
        if table != known:
            dest.write_text(json.dumps(table, sort_keys=True), SUMS)
    try:
        ledger = json.loads(dest.read_text(LEDGER) or "{}")
    except ValueError:
        ledger = {}
    removed = 0
    gone = {rel for rel in have if rel not in want and rel not in BOOKKEEPING}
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
    return {"files": copied, "bytes": sent, "removed": removed, "sidecar": sidecar, "behind": False}
