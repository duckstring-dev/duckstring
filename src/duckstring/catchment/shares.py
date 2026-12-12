"""Shares on the source Catchment (plans/shares.md).

A Share is a named set of Pond lines kept in a store (a URI: the Share's ``--store``, else the ``share_store``
setting plus ``/{share}``), for other Catchments to draw through Share Ducts. Each line is kept there by a copy: the
same engine node an Edge App's Sources get (catchment/edges.py), named ``share:{share}:{pond}`` at the line's major,
which follows its Source with a standing Wake and is delivered by the egress worker. Readers never involve this
Catchment; one in another region brings a replica nearer to it up to date itself, on request, in a store its own
side owns.

An Edge Share is a Share offered on an Edge: a second copy of each line, ``share-edge:{share}:{pond}``, keeps the
Share at its Edge location (``shares/{share}`` in the Edge's storage) too, for readers anywhere. Its readers only
read; a failure there fails that copy alone, never the store's.

A Share may take Refresh requests (``fresh_within`` set): a request carrying the Share's key asks a line's copy for
data at least as fresh as the consumer wants, but never fresher than ``fresh_within`` ago, as a Refresh, so it
propagates up the pipeline and stops at any Pond already that fresh.

The Driver mixes this in.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from ..edge import share_dir
from ..keys import pond_key
from ..shares import FORMAT, SHARE_MANIFEST
from .auth import hash_key

log = logging.getLogger("duckstring.catchment.shares")

SHARE_KEY_PREFIX = "share_"
SHARE_STORE_KEY = "share_store"  # catchment_setting: where Shares live by default ({share_store}/{share})
DEFAULT_KEEP = timedelta(hours=1)
# A Share's name is part of a storage path and a copy's Pond name: kept to what reads well on a command line.
SHARE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


STORE, EDGE = "store", "edge"  # where a Share's copy goes (share_copy.dest)


def copy_name(share: str, pond: str, dest: str = STORE) -> str:
    """A Share copy's Pond name, at the line's major: ``share:`` into the store, ``share-edge:`` to its Edge."""
    return f"{'share-edge' if dest == EDGE else 'share'}:{share}:{pond}"


def mint_share_key() -> str:
    return SHARE_KEY_PREFIX + secrets.token_urlsafe(24)


def _iso(dt) -> str | None:
    from ..engine.core import NEVER

    return dt.isoformat() if dt is not None and dt > NEVER else None


def check_store(uri: str, what: str = "a Share's store") -> str:
    """A store URI as given, refused unless it is an object-store URI, a ``file://`` URI or an absolute path."""
    from ..storage import is_object_uri

    uri = (uri or "").strip()
    path = urlsplit(uri).path if uri.startswith("file://") else uri
    if not uri or not (is_object_uri(uri) or uri.startswith("file://") or os.path.isabs(os.path.expanduser(path))):
        raise ValueError(f"{what} is an object-store URI (s3://, gs://, az://, abfss://) or an absolute path, "
                         f"not {uri!r}")
    return uri


def store_child(uri: str, name: str) -> str:
    """``{uri}/{name}``, keeping the URI's query (its credentials) at the end."""
    parts = urlsplit(uri)
    if parts.scheme and parts.scheme != "file" and "://" in uri:
        base = uri.split("?", 1)[0].rstrip("/")
        return f"{base}/{name}" + (f"?{parts.query}" if parts.query else "")
    return uri.rstrip("/") + "/" + name


class SharesMixin:
    # ─── definitions ─────────────────────────────────────────────────────────

    def share_store_setting(self) -> str | None:
        from .cloud import get_setting

        with self.lock:
            return get_setting(self.db, SHARE_STORE_KEY)

    def set_share_store(self, uri: str | None) -> None:
        """Where Shares live by default: a Share made without ``--store`` is kept at ``{uri}/{share}``. Existing
        Shares keep their stores."""
        from .cloud import set_setting

        uri = check_store(uri, "the share store") if uri else None
        with self.lock:
            set_setting(self.db, SHARE_STORE_KEY, uri)

    def list_shares(self) -> list[dict]:
        from .edges import redact_storage

        with self.lock:
            rows = self.db.execute(
                "SELECT name, store, edge, keep_ms, fresh_within_ms, created_at FROM share ORDER BY name").fetchall()
            out = []
            for name, store, edge, keep, fw, created in rows:
                lines = []
                for pond, major in self.db.execute(
                        "SELECT pond_name, major FROM share_line WHERE share = ? ORDER BY pond_name, major",
                        (name,)):
                    copy = pond_key(copy_name(name, pond), major)
                    ps = self.state.pond_states.get(copy)
                    line = {"pond": pond, "major": major, "deployed": pond_key(pond, major) in self.meta,
                            "copy": copy if copy in self.meta else None,
                            "freshness": _iso(ps.end_f) if ps else None,
                            "failed": bool(ps and ps.is_failed)}
                    if edge:
                        at_edge = pond_key(copy_name(name, pond, EDGE), major)
                        es = self.state.pond_states.get(at_edge)
                        line["edge"] = {"copy": at_edge if at_edge in self.meta else None,
                                        "freshness": _iso(es.end_f) if es else None,
                                        "failed": bool(es and es.is_failed)}
                    lines.append(line)
                out.append({"name": name, "store": redact_storage(store), "edge": edge,
                            "edge_path": share_dir(name) if edge else None, "keep_s": keep / 1000,
                            "requests": fw is not None, "fresh_within_s": fw / 1000 if fw is not None else None,
                            "created_at": created, "lines": lines})
            return out

    def get_share(self, name: str) -> dict | None:
        return next((s for s in self.list_shares() if s["name"] == name), None)

    def add_share(self, name: str, lines: list[tuple[str, int]], *, store: str | None = None,
                  edge: str | None = None, keep: timedelta | None = None,
                  fresh_within: timedelta | None = None) -> tuple[dict, str | None]:
        """Define (or redefine) a Share: the lines it holds, where it lives (``store``, else the ``share_store``
        setting plus ``/{name}``), the Edge it is offered on (an Edge Share), how long its store keeps files the
        source has dropped, and whether it takes Refresh requests (``fresh_within``). Returns the Share and, when it
        takes requests and had no key, its key (shown once). Raises ValueError on a bad name or store, an unknown
        Edge, a line that can't be shared or a name clash."""
        name = (name or "").strip()
        if not SHARE_NAME_RE.fullmatch(name):
            raise ValueError("a Share's name is letters, digits, '_' and '-', starting with a letter or digit")
        if not lines:
            raise ValueError("a Share holds at least one Pond line")
        if fresh_within is not None and fresh_within < timedelta(0):
            raise ValueError("--fresh-within can't be negative")
        if keep is not None and keep < timedelta(0):
            raise ValueError("--keep can't be negative")
        lines = sorted(set(lines))
        key = None
        with self.lock:
            prior = self.db.execute("SELECT store, edge, key_hash FROM share WHERE name = ?", (name,)).fetchone()
            if store:
                store = check_store(store)
            else:
                default = self.share_store_setting()
                if default is None:
                    raise ValueError("where should the Share live? Give --store, or set the Catchment's share "
                                     "store (`duckstring catchment settings --share-store URI`)")
                store = store_child(default, name)
            if edge is not None and self.db.execute("SELECT 1 FROM edge WHERE name = ?", (edge,)).fetchone() is None:
                raise ValueError(f"no Edge {edge!r}: add it with `duckstring edge add` first")
            for pond, major in lines:
                m = self.meta.get(pond_key(pond, major))
                if m is not None and (m.get("is_app") or m.get("is_spout") or m.get("is_copy")):
                    raise ValueError(f"{pond}@{major} has no tables of its own to share")
                for dest in (STORE, EDGE):
                    clash = self.db.execute(
                        "SELECT 1 FROM pond p JOIN pond_name pn ON pn.id = p.pond_name_id "
                        "WHERE pn.name = ? AND p.id NOT IN (SELECT pond_id FROM share_copy)",
                        (copy_name(name, pond, dest),)).fetchone()
                    if clash is not None:
                        raise ValueError(f"a Pond named {copy_name(name, pond, dest)!r} already exists")
            key_hash = prior[2] if prior else None
            if fresh_within is not None and key_hash is None:
                key = mint_share_key()
                key_hash = hash_key(key)
            if fresh_within is None:
                key_hash = None
            fw = int(fresh_within.total_seconds() * 1000) if fresh_within is not None else None
            keep_ms = int((keep if keep is not None else DEFAULT_KEEP).total_seconds() * 1000)
            self.db.execute(
                "INSERT INTO share (name, store, edge, keep_ms, fresh_within_ms, key_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET store = excluded.store, "
                "edge = excluded.edge, keep_ms = excluded.keep_ms, fresh_within_ms = excluded.fresh_within_ms, "
                "key_hash = excluded.key_hash",
                (name, store, edge, keep_ms, fw, key_hash, datetime.now(timezone.utc).isoformat()))
            gone = [r for r in self.db.execute(
                "SELECT pond_name, major FROM share_line WHERE share = ?", (name,)).fetchall()
                if tuple(r) not in lines]
            self.db.execute("DELETE FROM share_line WHERE share = ?", (name,))
            self.db.executemany("INSERT INTO share_line (share, pond_name, major) VALUES (?, ?, ?)",
                                [(name, p, mj) for p, mj in lines])
            self.db.commit()
            self.state_version += 1
        if prior and prior[0] != store:
            self._drop_store(prior[0], None, name)  # moved: the old store's copy goes
        if prior and prior[1] and prior[1] != edge:
            self._drop_edge_location(prior[1], name, None)
        self.reload()  # the Share's copies follow its lines
        self._write_share_manifest(name)
        for pond, major in gone:
            self._drop_store(store, f"{pond}/m{major}", name)
            if edge:
                self._drop_edge_location(edge, name, f"{pond}/m{major}")
        return self.get_share(name), key

    def remove_share(self, name: str) -> None:
        """Remove a Share: its copies stop, and its files are deleted from its store and its Edge location (best
        effort). Replicas elsewhere belong to their stores' owners."""
        with self.lock:
            row = self.db.execute("SELECT store, edge FROM share WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise KeyError(name)
        self._drop_store(row[0], None, name)
        if row[1]:
            self._drop_edge_location(row[1], name, None)
        with self.lock:
            self.db.execute("DELETE FROM share_line WHERE share = ?", (name,))
            self.db.execute("DELETE FROM share WHERE name = ?", (name,))
            self.db.commit()
            self.state_version += 1
        self.reload()

    def rotate_share_key(self, name: str) -> str:
        """A new key for a Share that takes requests; the old one stops working at once."""
        with self.lock:
            row = self.db.execute("SELECT fresh_within_ms FROM share WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise KeyError(name)
            if row[0] is None:
                raise ValueError(f"Share {name!r} takes no requests, so it has no key")
            key = mint_share_key()
            self.db.execute("UPDATE share SET key_hash = ? WHERE name = ?", (hash_key(key), name))
            self.db.commit()
            return key

    def share_key_matches(self, name: str, supplied: str) -> bool:
        if not supplied:
            return False
        with self.lock:
            row = self.db.execute("SELECT key_hash FROM share WHERE name = ?", (name,)).fetchone()
        return bool(row and row[0]) and secrets.compare_digest(row[0], hash_key(supplied))

    # ─── what the Share holds ────────────────────────────────────────────────

    def share_store_uri(self, name: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT store FROM share WHERE name = ?", (name,)).fetchone()
        return row[0] if row else None

    def _write_share_manifest(self, name: str) -> None:
        """``share.json`` at the Share's root, and at its Edge location for an Edge Share: what it holds, how long
        dropped files are kept, the Edge it is offered on, and whether it takes requests, for Share Ducts."""
        from ..storage import get_storage
        from .edges import edge_storage

        share = self.get_share(name)
        uri = self.share_store_uri(name)
        if share is None or uri is None:
            return
        with self.lock:
            meta = dict(self.db.execute("SELECT key, value FROM catchment_meta").fetchall())
        manifest = {"format": FORMAT, "share": name, "catchment": meta.get("name") or meta.get("id"),
                    "lines": [pond_key(ln["pond"], ln["major"]) for ln in share["lines"]],
                    "keep_s": share["keep_s"],
                    "edge": {"name": share["edge"], "path": share["edge_path"]} if share["edge"] else None,
                    "requests": {"fresh_within_s": share["fresh_within_s"]} if share["requests"] else None}
        text = json.dumps(manifest, sort_keys=True, indent=1)
        try:
            get_storage(uri).write_text(text, SHARE_MANIFEST)
        except Exception as exc:  # noqa: BLE001 - written again on the next change
            log.warning("writing Share %s's manifest: %s", name, exc)
        edge = self.get_edge(share["edge"], redact=False) if share["edge"] else None
        if edge is not None:
            try:
                edge_storage(edge).write_text(text, *share_dir(name).split("/"), SHARE_MANIFEST)
            except Exception as exc:  # noqa: BLE001
                log.warning("writing Share %s's manifest at Edge %s: %s", name, share["edge"], exc)

    def _drop_store(self, uri: str, sub: str | None, name: str) -> None:
        from ..edge import parts
        from ..storage import get_storage

        try:
            store = get_storage(uri)
            store.rmtree(*parts(sub)) if sub else store.rmtree()
        except Exception as exc:  # noqa: BLE001
            log.warning("deleting %s from Share %s's store: %s", sub or "everything", name, exc)

    def _drop_edge_location(self, edge_name: str, name: str, sub: str | None) -> None:
        from ..edge import parts
        from .edges import edge_storage

        edge = self.get_edge(edge_name, redact=False)
        if edge is None:
            return
        path = share_dir(name) + (f"/{sub}" if sub else "")
        try:
            edge_storage(edge).rmtree(*parts(path))
        except Exception as exc:  # noqa: BLE001
            log.warning("deleting %s from Edge %s: %s", path, edge_name, exc)

    def _share_plan(self) -> set[tuple[str, str, int, str]]:
        """The copies the Shares call for, ``{(share, pond, major, dest)}``: one into the store per declared line
        that is deployed here, and one to the Edge for an Edge Share's (caller holds the lock; read from the
        database, since it runs before :meth:`reload` builds the metadata)."""
        plan = set()
        for share, pond, major, edge in self.db.execute(
                "SELECT sl.share, sl.pond_name, sl.major, s.edge FROM share_line sl "
                "JOIN share s ON s.name = sl.share "
                "JOIN pond_name pn ON pn.name = sl.pond_name "
                "JOIN pond p ON p.pond_name_id = pn.id AND p.major = sl.major "
                "WHERE p.is_copy = 0 AND p.is_spout = 0"):
            plan.add((share, pond, major, STORE))
            if edge:
                plan.add((share, pond, major, EDGE))
        return plan

    def sync_share_copies(self) -> bool:
        """Create the copies the Shares call for and remove the rest (caller holds the lock). Returns whether
        anything changed."""
        plan = self._share_plan()
        have = {(s, n, mj, d): pid for pid, s, n, mj, d in self.db.execute(
            "SELECT pond_id, share, source_name, source_major, dest FROM share_copy").fetchall()}
        changed = False
        for k, pond_id in have.items():
            if k not in plan:
                self._destroy_copy(pond_id)
                changed = True
        for k in plan:
            if k not in have:
                self._create_share_copy(*k)
                changed = True
        return changed

    def _create_share_copy(self, share: str, source: str, major: int, dest: str = STORE) -> None:
        """A Share copy's identity rows: a synthetic version with one 'copy' Ripple, wired to its line."""
        db = self.db
        name = copy_name(share, source, dest)
        db.execute("INSERT OR IGNORE INTO pond_name (name, kind) VALUES (?, 'pond')", (name,))
        (pn_id,) = db.execute("SELECT id FROM pond_name WHERE name = ?", (name,)).fetchone()
        (src_pn_id,) = db.execute("SELECT id FROM pond_name WHERE name = ?", (source,)).fetchone()
        version = f"{major}.0.0"
        db.execute("INSERT OR IGNORE INTO pond_version (pond_name_id, version, major, source_path) VALUES (?, ?, ?, ?)",
                   (pn_id, version, major, f"copy://{name}@{major}"))
        (pv_id,) = db.execute("SELECT id FROM pond_version WHERE pond_name_id = ? AND version = ?",
                              (pn_id, version)).fetchone()
        db.execute("INSERT OR IGNORE INTO ripple (pond_version_id, name) VALUES (?, 'copy')", (pv_id,))
        db.execute("INSERT INTO pond (pond_name_id, major, pond_version_id, is_copy) VALUES (?, ?, ?, 1) "
                   "ON CONFLICT(pond_name_id, major) DO UPDATE SET pond_version_id = excluded.pond_version_id, "
                   "is_copy = 1", (pn_id, major, pv_id))
        (pond_id,) = db.execute("SELECT id FROM pond WHERE pond_name_id = ? AND major = ?", (pn_id, major)).fetchone()
        db.execute("DELETE FROM pond_to_pond WHERE pond_id = ?", (pond_id,))
        db.execute("INSERT INTO pond_to_pond (pond_id, source_pond_name_id, source_major, required) VALUES (?, ?, ?, 1)",
                   (pond_id, src_pn_id, major))
        db.execute("INSERT INTO share_copy (pond_id, share, source_name, source_major, dest) VALUES (?, ?, ?, ?, ?) "
                   "ON CONFLICT(pond_id) DO UPDATE SET share = excluded.share, source_name = excluded.source_name, "
                   "source_major = excluded.source_major, dest = excluded.dest", (pond_id, share, source, major, dest))

    def _share_line_freshness(self, key: str) -> dict:
        """A Share line's ``freshness.json`` (caller holds the lock): the copy's freshness, which is its Source's as
        delivered, when the Source's data last changed, and the Source's version (a Share Duct's Draw takes it, so
        a consumer's ``[sources]`` pins are checked against the real release)."""
        m = self.meta[key]
        c = m["copy"]
        ps = self.state.pond_states.get(key)
        src = self.state.pond_states.get(c["source_key"])
        changed = min(src.changed_f, ps.end_f) if ps and src else None
        source = self.meta.get(c["source_key"], {})
        return {"format": FORMAT, "freshness": _iso(ps.end_f) if ps else None, "changed": _iso(changed),
                "version": source.get("version")}

    # ─── requests ────────────────────────────────────────────────────────────

    def share_request(self, name: str, pond: str, major: int, at: datetime | None = None) -> dict:
        """A consumer asks a Share's line for data at least as fresh as ``at`` (default now), bounded by the Share's
        ``fresh_within``: the copy is sent a Refresh for ``min(at, now - fresh_within)``, which goes up the
        pipeline. The part of ``at`` the bound holds back is kept (``deferred``) and asked for once the bound
        allows it, at ``at + fresh_within``. Raises KeyError for an unknown Share or line, PermissionError for a
        Share taking no requests."""
        now = datetime.now(timezone.utc)
        with self.lock:
            row = self.db.execute("SELECT fresh_within_ms FROM share WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise KeyError(f"no Share {name!r}")
            if row[0] is None:
                raise PermissionError(f"Share {name!r} takes no requests")
            key = pond_key(copy_name(name, pond), major)
            if key not in self.meta:
                raise KeyError(f"Share {name!r} holds no {pond}@{major}")
            if at is not None and at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            bound = now - timedelta(milliseconds=row[0])
            requested = self._refresh_share_copy(key, min(bound, at) if at is not None else bound, now)
            deferred = None
            if at is not None and at > bound and at > self.state.pond_states[key].end_f:
                prior = self.db.execute(
                    "SELECT deferred_at FROM share_line WHERE share = ? AND pond_name = ? AND major = ?",
                    (name, pond, major)).fetchone()
                if prior is None or prior[0] is None or datetime.fromisoformat(prior[0]) < at:
                    self.db.execute(
                        "UPDATE share_line SET deferred_at = ? WHERE share = ? AND pond_name = ? AND major = ?",
                        (at.isoformat(), name, pond, major))
                    self.db.commit()
                deferred = (at + timedelta(milliseconds=row[0])).isoformat()
            return {"requested": requested, "freshness": _iso(self.state.pond_states[key].end_f),
                    "deferred": deferred}

    def _refresh_share_copy(self, key: str, t: datetime, now: datetime) -> str | None:
        """Refresh a Share's copy for ``t`` if it isn't that fresh (caller holds the lock)."""
        from ..engine import refresh_now as engine_refresh

        if t <= self.state.pond_states[key].end_f:
            return None
        self.state = engine_refresh(self.state, key, t)
        self._process(now)
        return t.isoformat()

    def _deferred_share_requests(self) -> list[tuple[str, str, int, datetime, timedelta]]:
        """(share, pond, major, at, fresh_within) for each request the bound held back (caller holds the lock)."""
        rows = self.db.execute(
            "SELECT sl.share, sl.pond_name, sl.major, sl.deferred_at, s.fresh_within_ms FROM share_line sl "
            "JOIN share s ON s.name = sl.share WHERE sl.deferred_at IS NOT NULL").fetchall()
        return [(r[0], r[1], r[2], datetime.fromisoformat(r[3]), timedelta(milliseconds=r[4] or 0)) for r in rows]

    def share_request_wakes(self) -> list[tuple[datetime, str]]:
        """When each held-back request falls due, with its copy's key (for sleep readiness)."""
        with self.lock:
            return [(at + fw, pond_key(copy_name(share, pond), major))
                    for share, pond, major, at, fw in self._deferred_share_requests()]

    def _tick_share_requests(self, now: datetime) -> None:
        """Ask for each held-back request whose bound has passed, and forget those already met (caller holds the
        lock)."""
        done = []
        for share, pond, major, at, fw in self._deferred_share_requests():
            key = pond_key(copy_name(share, pond), major)
            ps = self.state.pond_states.get(key)
            if ps is None or ps.end_f >= at:
                done.append((share, pond, major))
            elif now >= at + fw:
                self._refresh_share_copy(key, at, now)
                done.append((share, pond, major))
        if done:
            self.db.executemany(
                "UPDATE share_line SET deferred_at = NULL WHERE share = ? AND pond_name = ? AND major = ?", done)
            self.db.commit()
