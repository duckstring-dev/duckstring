"""A reader's side of a Share (plans/shares.md): landing a line, and keeping a replica of it in a nearer store.

:func:`land` brings a Draw's landing up to a line's published files. The sidecar always comes from the Share's own
store, where only the source writes. With a ``replica``, each data file is taken from it when its MD5 matches the
one the source recorded in the store (``_duckstring_sums.json``), and from the store otherwise: a replica may be
written by other readers, so nothing in it is taken on trust.

:func:`replicate` brings a replica (the line in a via store) up to the store's current publish, holding a lease so
that readers sharing the via store make one copy between them. The copy is idempotent (same names, same sizes) and
never sets the replica back (:func:`~duckstring.shares.copy.deliver`), so the lease saves transfers, never
correctness.
"""

from __future__ import annotations

import json
import secrets
import time
from datetime import datetime, timedelta, timezone

from . import FRESHNESS, line, line_data, line_freshness
from .copy import BOOKKEEPING, GRACE_S, SIDECAR, SUMS, deliver, files, md5_of

LANDED = "_duckstring_landed.json"  # {relative path: size} of every file landed, so a pruned one isn't fetched again
LEASE = ".duckstring-lease.json"     # a dot name: never copied, listed or landed as data
ATTEMPTS = 3
LEASE_S = 5 * 60          # a lease not renewed for this long is void
LEASE_RENEW_S = 60        # renewed this often while copying
LEASE_SETTLE_S = 1.0      # written, then read back after this long: the last writer holds it
LEASE_POLL_S = 10.0       # a reader waiting on another's copy checks this often
LEASE_WAIT_S = 60 * 60    # and gives up waiting (and copies itself) after this long


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _f(fresh: dict | None) -> datetime | None:
    try:
        return datetime.fromisoformat(fresh["freshness"]) if fresh and fresh.get("freshness") else None
    except ValueError:
        return None


def holds(replica_fresh: dict | None, wanted: datetime | None) -> bool:
    """Whether a replica's ``freshness.json`` is at least ``wanted``."""
    have = _f(replica_fresh)
    return have is not None and (wanted is None or have >= wanted)


# ─── landing ───────────────────────────────────────────────────────────────────


def land(source, dest, *, replica=None, attempts: int = ATTEMPTS) -> dict:
    """Land a Share line's published files (``source``, the line's data in the Share's store) into a Draw's landing
    (``dest``), taking each file from ``replica`` (the line's data in a via store) when it is the source's. A file
    the store removed mid-landing (its copy keeps removed files for a grace period, which a slow landing can
    outlast) restarts the landing from the newer sidecar, up to ``attempts`` times. Returns ``{"files", "bytes",
    "from_store"}``: ``from_store`` counts the files a replica couldn't supply."""
    last: Exception | None = None
    for _ in range(attempts):
        try:
            return _land_once(source, dest, replica)
        except FileNotFoundError as exc:
            last = exc
    raise RuntimeError(f"the Share's files kept changing while they were landed: {last}")


def _land_once(source, dest, replica) -> dict:
    sidecar = source.read_text(SIDECAR)  # first: every file it names was delivered before it
    if sidecar is None:
        raise LookupError("the Share holds nothing for this line yet")
    want = files(source)
    sums: dict = {}
    near: dict = {}
    if replica is not None:
        try:
            sums = json.loads(source.read_text(SUMS) or "{}")
        except ValueError:
            sums = {}
        near = files(replica)
    try:
        landed = json.loads(dest.read_text(LANDED) or "{}")
    except ValueError:
        landed = {}
    count = sent = far = 0
    for rel, size in sorted(want.items()):
        if rel in BOOKKEEPING or rel == LANDED or landed.get(rel) == size:
            continue
        parts = tuple(rel.split("/"))
        data = None
        if near.get(rel) == size and rel in sums:
            try:
                got = replica.read_bytes(*parts)
                data = got if md5_of(got) == sums[rel] else None
            except FileNotFoundError:
                data = None
        if data is None:
            data = source.read_bytes(*parts)
            far += 1 if replica is not None else 0
        dest.write_bytes(data, *parts)
        landed[rel] = size
        count += 1
        sent += size
    landed = {rel: size for rel, size in landed.items() if rel in want}
    dest.write_text(json.dumps(landed, sort_keys=True), LANDED)
    dest.write_text(sidecar, SIDECAR)  # last: the landing's commit point
    return {"files": count, "bytes": sent, "from_store": far}


# ─── the lease ─────────────────────────────────────────────────────────────────


class Lease:
    """Who is bringing a replica up to date: ``{holder, until}`` in the line's directory of the via store. Written,
    then read back after a moment, so of two writers the later holds it. A best effort that saves duplicate
    transfers; nothing depends on it for correctness."""

    def __init__(self, where, holder: str) -> None:
        self.where = where
        self.holder = f"{holder}:{secrets.token_hex(4)}"
        self._renewed = 0.0

    def _read(self) -> dict | None:
        try:
            return json.loads(self.where.read_text(LEASE) or "null")
        except ValueError:
            return None

    def _write(self) -> None:
        until = _now() + timedelta(seconds=LEASE_S)
        self.where.write_text(json.dumps({"holder": self.holder, "until": until.isoformat()}), LEASE)
        self._renewed = time.monotonic()

    def held_by_another(self) -> bool:
        held = self._read()
        if not held or held.get("holder") == self.holder:
            return False
        try:
            return datetime.fromisoformat(held["until"]) > _now()
        except (KeyError, ValueError, TypeError):
            return False

    def acquire(self) -> bool:
        if self.held_by_another():
            return False
        self._write()
        time.sleep(LEASE_SETTLE_S)
        held = self._read()
        return bool(held) and held.get("holder") == self.holder

    def renew(self) -> None:
        if time.monotonic() - self._renewed >= LEASE_RENEW_S:
            self._write()

    def release(self) -> None:
        held = self._read()
        if held and held.get("holder") == self.holder:
            try:
                self.where.remove(LEASE)
            except FileNotFoundError:
                pass


# ─── replicas ──────────────────────────────────────────────────────────────────


def replicate(store, via, pond: str, major: int, *, holder: str, wanted: datetime | None = None,
              keep_s: float = GRACE_S) -> dict:
    """Bring the line's replica in ``via`` up to the Share's store, unless it already holds ``wanted`` (default:
    the store's current freshness). Waits while another reader holds the lease, and finds the replica made when it
    is released; copies itself once the lease is void. The store's ``freshness.json`` is read first and written to
    the replica last. Returns ``{"copied": bool, "files", "bytes"}``."""
    fresh = line_freshness(store, pond, major)  # first: the data is at least this fresh
    if fresh is None:
        raise LookupError("the Share holds nothing for this line yet")
    wanted = wanted or _f(fresh)
    lease = Lease(line(via, pond, major), holder)
    started = time.monotonic()
    while True:
        if holds(line_freshness(via, pond, major), wanted):
            return {"copied": False, "files": 0, "bytes": 0}
        if time.monotonic() - started >= LEASE_WAIT_S or lease.acquire():
            break
        time.sleep(LEASE_POLL_S)
    try:
        if holds(line_freshness(via, pond, major), wanted):  # made while the lease changed hands
            return {"copied": False, "files": 0, "bytes": 0}
        fresh = line_freshness(store, pond, major) or fresh
        out = deliver(line_data(store, pond, major), line_data(via, pond, major), grace_s=keep_s, tick=lease.renew)
        held = line_freshness(via, pond, major)
        if not out["behind"] and not (_f(held) and _f(fresh) and _f(held) > _f(fresh)):
            line(via, pond, major).write_text(json.dumps(fresh, sort_keys=True), FRESHNESS)  # last
        return {"copied": True, "files": out["files"], "bytes": out["bytes"]}
    finally:
        lease.release()
