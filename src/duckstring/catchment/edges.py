"""Edges on the Catchment (plans/edge-storage.md, plans/edge-apps.md). An Edge is defined here as a Pool is
(``edge add|ls|rm``), and how Apps are served is the Catchment's concern, never an App's: every App goes to every Edge
defined, and runs at the one with compute (at most one). At deploy the App's build goes to every Edge
(:func:`upload_builds`, before the deployed copy is replaced) and becomes the line's current build there once
the deploy is registered (:meth:`EdgesMixin.point_app_edges`). What each Edge holds of a line is kept in
``app_edge``; a background worker (:func:`run_edge_worker`) publishes whatever doesn't match the deployed App: a
deploy that asked to retry, a failed pointer, an Edge added after the App, a Catchment on a new Duckstring.

An Edge with compute (plans/edge-apps.md) runs its Apps' instances itself, so the Catchment never does. Each such App
line reads its Sources from copies in the Edge's storage: one engine node per (App line, Edge, Source line), kept in
step with the Apps' declarations by :meth:`EdgesMixin.sync_copies` (at every reload) and delivered by the egress
worker. The Edge learns what to serve through one idempotent call carrying the whole desired state
(:meth:`EdgesMixin.edge_state`, sent by the same worker until accepted), and sends activity back to
``/api/edges/{edge}/report``.

The Driver mixes this in. Publishing builds environments and uploads files, so it never runs under the Driver's lock.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..edge import DEFAULT_PLATFORM, DEFAULT_PYTHON, FORMAT, NAME_RE
from ..keys import pond_key, spec_major

log = logging.getLogger("duckstring.catchment.edges")

RETRY_INTERVAL_S = 30.0
_RECONCILING = threading.Lock()  # one pass at a time: two would upload the same build at once
_PROBE = ".duckstring-probe"
COPY_RETRIES = 3  # a copy's on-change retry budget, as a Spout's: a failed delivery is retried on the next publishes
_CLASS_SPEC = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*")
# An Edge whose instances its operator runs (``python -m duckstring.edge.boot --catchment ... --follow``, as a service
# on their own platform): the Catchment runs no instance and keeps the copies, but sends no state; each instance
# fetches its line's state itself.
EXTERNAL = "external"
_SYNC_TIMEOUT_S = 30.0
# The PEM an Edge instance trusts to verify a managed PostgreSQL's self-signed certificate; the boot writes it to a
# file and adds it to the Records URL as ``sslrootcert``.
RECORDS_CA_ENV = "DUCKSTRING_RECORDS_CA"


def copy_name(app: str, edge: str, source: str) -> str:
    """A copy's Pond name: ``{app}:{edge}:{source}``, at the App's major."""
    return f"{app}:{edge}:{source}"


def compute_client(edge: dict):
    """The Edge's compute: an object with ``sync(state)``. An ``https://`` endpoint gets the contract over HTTP
    (``POST {compute}/sync`` with the Edge's token as a bearer); ``module:Class`` is instantiated with the Edge's
    definition (its token resolved)."""
    from ..egress import credentials

    spec = edge["compute"]
    token = credentials.resolve(edge["token"]) if edge.get("token") else None
    if _CLASS_SPEC.fullmatch(spec):
        module, _, cls = spec.partition(":")
        return getattr(importlib.import_module(module), cls)({**edge, "token": token})
    return _HttpCompute(spec, token)


class _HttpCompute:
    def __init__(self, url: str, token: str | None):
        self.url, self.token = url.rstrip("/"), token

    def sync(self, state: dict) -> None:
        import httpx

        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        # The state's hash, as the answers to the Edge's reports carry it: an Edge that sees another one there has
        # missed a sync and fetches the state.
        headers["X-Duckstring-State"] = state_hash(state)
        resp = httpx.post(f"{self.url}/sync", json=state, headers=headers, timeout=_SYNC_TIMEOUT_S)
        if resp.status_code >= 300:
            raise RuntimeError(f"the Edge answered {resp.status_code}: {resp.text.strip()[:500]}")


def state_hash(state: dict) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def edge_storage(edge: dict):
    from ..storage import get_storage

    return get_storage(edge["storage"])


def redact_storage(uri: str) -> str:
    """An Edge's storage URI as it may be shown: credential references stay (they name, not hold, a secret), any
    other query value is hidden in case it is a literal credential."""
    parts = urlsplit(uri)
    if not parts.query:
        return uri
    query = [(k, v if v.startswith("${") or k in ("region", "endpoint") else "***")
             for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, safe="${}:/"), parts.fragment))


def upload_builds(root: Path, edges: list[dict], *, name: str, major: int, version: str, source_dir: Path,
                  app: dict, sources: dict[str, int]) -> tuple[dict[str, dict], dict[str, str]]:
    """Upload a build of ``name@major`` to each Edge in ``edges``. Returns ``({edge: manifest}, {edge: error})``;
    never raises for one Edge's failure."""
    from ..edge.publish import publish_build

    manifests, errors = {}, {}
    for edge in edges:
        try:
            manifests[edge["name"]] = publish_build(
                edge_storage(edge), root=Path(root), edge=edge, name=name, major=major, version=version,
                source_dir=Path(source_dir), app=app, sources=sources)
        except Exception as exc:  # noqa: BLE001 - reported per Edge
            detail = str(exc).strip() or type(exc).__name__
            log.warning("publishing %s@%s to Edge %s failed: %s", name, major, edge["name"], detail)
            errors[edge["name"]] = detail[-2000:]
    return manifests, errors


def declared_sources(cfg_sources: dict) -> dict[str, int]:
    """``pond.toml [sources]`` (``{name: "1.2.0"}``) as ``{name: major}``."""
    return {name: spec_major(str(spec)) for name, spec in (cfg_sources or {}).items()}


class EdgesMixin:
    # ─── definitions ─────────────────────────────────────────────────────────

    def list_edges(self, *, redact: bool = True) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT name, storage, python, platform, created_at, url, compute, token, synced FROM edge "
                "ORDER BY name").fetchall()
            apps = sorted(k for k, m in self.meta.items() if m.get("is_app"))
        return [{"name": n, "storage": redact_storage(s) if redact else s, "python": py, "platform": pl,
                 "created_at": at, "url": url, "compute": compute, "token": token, "synced": synced, "apps": apps}
                for n, s, py, pl, at, url, compute, token, synced in rows]

    def get_edge(self, name: str, *, redact: bool = True) -> dict | None:
        return next((e for e in self.list_edges(redact=redact) if e["name"] == name), None)

    def add_edge(self, name: str, storage: str, *, python: str | None = None, platform: str | None = None,
                 url: str | None = None, compute: str | None = None, token: str | None = None,
                 probe: bool = True) -> dict:
        """Define (or redefine) an Edge. Its storage is checked by writing, reading and deleting a small file.
        Every App goes to every Edge, and redefining one publishes them all to it again. With ``compute`` (an
        ``https://`` endpoint or ``module:Class``, with ``token``, a credential reference) the Edge runs the Apps'
        instances itself, so the Catchment doesn't; one Edge at most has compute."""
        from ..egress import credentials
        from ..storage import get_storage, is_object_uri

        if not name or not NAME_RE.fullmatch(name):
            raise ValueError("an Edge's name is letters, digits, '_', '.' and '-', starting with a letter or digit")
        storage = (storage or "").strip()
        if not storage:
            raise ValueError("an Edge needs its storage: an object-store URI such as s3://bucket/prefix, or a directory")
        if not is_object_uri(storage) and not storage.startswith("file://") and not Path(storage).is_absolute():
            raise ValueError(f"an Edge's storage is an object-store URI (s3://, gs://, az://, abfss://) or an absolute "
                             f"directory, not {storage!r}")
        python = (python or DEFAULT_PYTHON).strip()
        if not python.replace(".", "").isdigit() or python.count(".") != 1:
            raise ValueError(f"an Edge's Python is a minor version such as 3.13, not {python!r}")
        platform = (platform or DEFAULT_PLATFORM).strip()
        url = (url or "").strip().rstrip("/") or None
        if url is not None and not re.fullmatch(r"https?://[^/\s?#]+(/[^\s?#]*)?", url):
            raise ValueError(f"an Edge's url is where it serves Apps, such as https://apps.example.com, not {url!r}")
        compute = (compute or "").strip() or None
        token = (token or "").strip() or None
        if compute is not None:
            if not (compute == EXTERNAL or compute.startswith(("https://", "http://")) or _CLASS_SPEC.fullmatch(compute)):
                raise ValueError(f"an Edge's compute is an https:// endpoint, {EXTERNAL!r} or a module:Class, "
                                 f"not {compute!r}")
            if token is None:
                raise ValueError("an Edge with compute needs --token, a ${secret:NAME} or ${env:NAME} reference the "
                                 "Edge also holds")
        if token is not None and not credentials.whole_reference(token):
            raise ValueError("an Edge's token is a ${secret:NAME} or ${env:NAME} reference, never the value itself")
        if compute is not None:
            with self.lock:
                other = self.db.execute("SELECT name FROM edge WHERE compute IS NOT NULL AND name != ?",
                                        (name,)).fetchone()
            if other is not None:
                raise ValueError(f"Edge {other[0]!r} already runs this Catchment's Apps: one Edge has compute")
        if probe:
            try:
                target = get_storage(storage)
                target.write_bytes(b"duckstring", _PROBE)
                if target.read_bytes(_PROBE) != b"duckstring":
                    raise RuntimeError("what was written didn't read back")
                target.remove(_PROBE)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"the Edge's storage can't be used: {str(exc).strip() or type(exc).__name__}") from exc
        with self.lock:
            self.db.execute(
                "INSERT INTO edge (name, storage, python, platform, created_at, url, compute, token, synced) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL) "
                "ON CONFLICT(name) DO UPDATE SET storage = excluded.storage, python = excluded.python, "
                "platform = excluded.platform, url = excluded.url, compute = excluded.compute, "
                "token = excluded.token, synced = NULL",
                (name, storage, python, platform, _now_iso(), url, compute, token))
            self.db.execute("DELETE FROM app_edge WHERE edge = ?", (name,))  # all published again
            self.db.commit()
            self.state_version += 1
        self.reload()  # an Edge with compute gains copies; one without loses them
        self.signal_edges()
        return self.get_edge(name)

    def remove_edge(self, name: str) -> None:
        """Drop an Edge's definition: the App lines it holds are taken off it (best effort: their pointers go, so
        nothing there serves them; builds and data stay in its storage), and the Apps it ran run on the Catchment
        again."""
        from ..edge.publish import unpublish

        edge = self.get_edge(name, redact=False)
        if edge is None:
            raise KeyError(name)
        with self.lock:
            shares = [r[0] for r in self.db.execute("SELECT name FROM share WHERE edge = ? ORDER BY name", (name,))]
        if shares:
            raise ValueError(f"Edge {name!r} offers Shares ({', '.join(shares)}): take it off them first")
        with self.lock:
            held = self.db.execute(
                "SELECT pn.name, p.major FROM app_edge ae JOIN pond p ON p.id = ae.pond_id "
                "JOIN pond_name pn ON pn.id = p.pond_name_id WHERE ae.edge = ?", (name,)).fetchall()
        for app, major in held:
            try:
                unpublish(edge_storage(edge), app, major)
            except Exception as exc:  # noqa: BLE001
                log.warning("taking %s@%s off Edge %s: %s", app, major, name, exc)
        with self.lock:
            self.db.execute("DELETE FROM edge WHERE name = ?", (name,))
            self.db.execute("DELETE FROM app_edge WHERE edge = ?", (name,))
            self.db.commit()
            self.state_version += 1
        self.reload()

    # ─── what an Edge holds of a line ────────────────────────────────────────

    def point_app_edges(self, key: str, manifests: dict[str, dict], errors: dict[str, str]) -> dict[str, str]:
        """After a deploy is registered: make each uploaded build current on its Edge and record what each Edge
        holds (an upload's error is recorded for the worker to retry). Returns the Edges whose pointer failed."""
        from ..edge.publish import point, prune

        with self.lock:
            m = self.meta.get(key)
            if m is None:
                return {}
            pond_id, deployed_at = m["pond_id"], m["deployed_at"]
        failed: dict[str, str] = {}
        edges = {e["name"]: e for e in self.list_edges(redact=False)}
        for name, manifest in manifests.items():
            edge = edges.get(name)
            if edge is None:
                continue
            try:
                storage = edge_storage(edge)
                point(storage, manifest, deployed_at=deployed_at)
            except Exception as exc:  # noqa: BLE001
                failed[name] = (str(exc).strip() or type(exc).__name__)[-2000:]
                continue
            try:
                prune(storage, manifest["name"], manifest["major"])
            except Exception as exc:  # noqa: BLE001 - a later publish prunes again
                log.warning("pruning %s on Edge %s: %s", key, name, exc)
            self._record_edge(pond_id, name, manifest=manifest, deployed_at=deployed_at)
        for name, error in {**errors, **failed}.items():
            self._record_edge(pond_id, name, error=error)
        if errors or failed:
            self.signal_edges()
        return failed

    def _record_edge(self, pond_id: int, edge: str, *, manifest: dict | None = None, deployed_at: str | None = None,
                     error: str | None = None) -> None:
        with self.lock:
            if manifest is not None:
                self.db.execute(
                    "INSERT INTO app_edge (pond_id, edge, build, deployed_at, duckstring, published_at, attempted_at, "
                    "error) VALUES (?, ?, ?, ?, ?, ?, ?, NULL) ON CONFLICT(pond_id, edge) DO UPDATE SET "
                    "build = excluded.build, deployed_at = excluded.deployed_at, duckstring = excluded.duckstring, "
                    "published_at = excluded.published_at, attempted_at = excluded.attempted_at, error = NULL",
                    (pond_id, edge, manifest["build"], deployed_at, manifest["duckstring"], manifest["published_at"],
                     _now_iso()))
            else:
                self.db.execute(
                    "INSERT INTO app_edge (pond_id, edge, attempted_at, error) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(pond_id, edge) DO UPDATE SET attempted_at = excluded.attempted_at, "
                    "error = excluded.error", (pond_id, edge, _now_iso(), error))
            self.db.commit()
            self.state_version += 1

    def app_edges_status(self, key: str) -> list[dict]:
        """For ``/api/status``: each Edge, with the App's build current there or why it isn't (caller holds the
        lock)."""
        m = self.meta[key]
        names = [r[0] for r in self.db.execute("SELECT name FROM edge ORDER BY name")]
        if not names or not m.get("is_app"):
            return []
        rows = {r[0]: r[1:] for r in self.db.execute(
            "SELECT edge, build, deployed_at, published_at, error FROM app_edge WHERE pond_id = ?", (m["pond_id"],))}
        out = []
        for name in names:
            build, deployed_at, published_at, error = rows.get(name, (None, None, None, None))
            current = build is not None and deployed_at == m["deployed_at"] and error is None
            out.append({"edge": name, "build": build, "published_at": published_at, "current": current,
                        "error": error})
        return out

    def unpublish_app_edges(self, name: str, major: int, pond_id: int) -> None:
        """Take a removed App line off every Edge that holds it (best effort; caller holds the lock)."""
        from ..edge.publish import unpublish

        held = [r[0] for r in self.db.execute("SELECT edge FROM app_edge WHERE pond_id = ?", (pond_id,))]
        edges = {r[0]: {"name": r[0], "storage": r[1]} for r in self.db.execute("SELECT name, storage FROM edge")}
        for e in held:
            if e in edges:
                try:
                    unpublish(edge_storage(edges[e]), name, major)
                except Exception as exc:  # noqa: BLE001
                    log.warning("taking %s@%s off Edge %s: %s", name, major, e, exc)
        self.db.execute("DELETE FROM app_edge WHERE pond_id = ?", (pond_id,))

    # ─── Edges with compute: where an App runs, its copies ──────────────────

    def app_compute_edge(self, key: str) -> dict | None:
        """The Edge with compute, which runs the App line ``key``, or ``None`` when the Catchment runs it."""
        with self.lock:
            m = self.meta.get(key)
            if m is None or not m.get("is_app"):
                return None
            row = self.db.execute(
                "SELECT name, url, compute FROM edge WHERE compute IS NOT NULL ORDER BY name").fetchone()
        return {"name": row[0], "url": row[1], "compute": row[2]} if row else None

    def _copy_plan(self) -> dict[tuple[int, str, str], tuple[str, int, str, int]]:
        """What copies the deployed Apps call for: ``{(app pond id, edge, source name): (app name, app major, source
        name, source major)}``, read from the database (it runs before :meth:`reload` builds the metadata)."""
        computes = [r[0] for r in self.db.execute("SELECT name FROM edge WHERE compute IS NOT NULL ORDER BY name")]
        if not computes:
            return {}
        edges = computes[:1]  # only the Edge that runs the Apps
        plan = {}
        for pond_id, name, major in self.db.execute(
                "SELECT p.id, pn.name, p.major FROM pond p JOIN pond_name pn ON pn.id = p.pond_name_id "
                "JOIN pond_version pv ON pv.id = p.pond_version_id WHERE pv.app IS NOT NULL").fetchall():
            for sname, smajor in self.db.execute(
                    "SELECT pn.name, ptp.source_major FROM pond_to_pond ptp "
                    "JOIN pond_name pn ON pn.id = ptp.source_pond_name_id WHERE ptp.pond_id = ?", (pond_id,)):
                for e in edges:
                    plan[(pond_id, e, sname)] = (name, major, sname, smajor)
        return plan

    def sync_copies(self) -> bool:
        """Create the copies the deployed Apps and the Shares call for and remove the rest (caller holds the lock;
        :meth:`reload` calls it first). Returns whether anything changed."""
        plan = self._copy_plan()
        have = {(app_id, edge, sname): (pond_id, smajor) for pond_id, app_id, edge, sname, smajor in self.db.execute(
            "SELECT pond_id, app_id, edge, source_name, source_major FROM edge_copy").fetchall()}
        changed = False
        for (orphan,) in self.db.execute(  # a copy whose App or Share went without taking it along
                "SELECT id FROM pond WHERE is_copy = 1 AND id NOT IN (SELECT pond_id FROM edge_copy) "
                "AND id NOT IN (SELECT pond_id FROM share_copy)").fetchall():
            self._destroy_copy(orphan)
            changed = True
        for k, (pond_id, smajor) in have.items():
            want = plan.get(k)
            if want is None or want[3] != smajor:
                self._destroy_copy(pond_id)
                changed = True
        for k, (app, major, sname, smajor) in plan.items():
            if k in have and have[k][1] == smajor:
                continue
            self._create_copy(k[0], app, major, k[1], sname, smajor)
            changed = True
        changed = self.sync_share_copies() or changed  # catchment/shares.py
        if changed:
            self.db.commit()
        return changed

    def _create_copy(self, app_id: int, app: str, major: int, edge: str, source: str, source_major: int) -> None:
        """A copy's identity rows, as a Spout's: a synthetic version with one 'copy' Ripple, wired to its Source."""
        db = self.db
        name = copy_name(app, edge, source)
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
                   (pond_id, src_pn_id, source_major))
        db.execute("INSERT INTO edge_copy (pond_id, app_id, edge, source_name, source_major) VALUES (?, ?, ?, ?, ?) "
                   "ON CONFLICT(pond_id) DO UPDATE SET app_id = excluded.app_id, edge = excluded.edge, "
                   "source_name = excluded.source_name, source_major = excluded.source_major",
                   (pond_id, app_id, edge, source, source_major))

    def _destroy_copy(self, pond_id: int) -> None:
        """Remove a copy's rows, state and history (what it wrote to the Edge goes with the App's line or Share)."""
        db = self.db
        row = db.execute("SELECT pond_version_id FROM pond WHERE id = ?", (pond_id,)).fetchone()
        if row is not None:
            (pv_id,) = row
            for tbl in ("ripple_run", "pond_run", "ripple_run_lineage"):
                db.execute(f"DELETE FROM {tbl} WHERE pond_version_id = ?", (pv_id,))
        for tbl in ("pond_state", "pond_demand", "pond_open", "pond_refresh", "pond_tap", "pond_retry",
                    "pond_window", "pond_duck", "pond_to_pond", "edge_copy", "share_copy"):
            db.execute(f"DELETE FROM {tbl} WHERE pond_id = ?", (pond_id,))
        db.execute("DELETE FROM pond WHERE id = ?", (pond_id,))

    def take_copy_jobs(self) -> list[dict]:
        """Drain the copy runs the engine dispatched: each names the Source line to read, the storage it goes to
        (an Edge's, or a Share's store), where the copy goes there (``dest``, the directory laid out as a data root)
        and where its freshness is written. The egress worker delivers them and reports through
        :meth:`complete_copy_run` or :meth:`fail_copy_run`."""
        from ..edge import freshness_path, share_dir, sources_dir
        from ..shares import FRESHNESS

        with self.lock:
            pending, self._pending_copies = self._pending_copies, []
            if not pending:
                return []
            edges = {r[0]: r[1] for r in self.db.execute("SELECT name, storage FROM edge")}
            jobs = []
            for key, f in pending:
                m = self.meta.get(key)
                c = (m or {}).get("copy")
                if c is None or c["source_key"] not in self.meta or (c["edge"] is not None and c["edge"] not in edges):
                    continue
                src = self.meta[c["source_key"]]
                if c.get("share"):  # the Share's store or Edge location, laid out as a data root (plans/shares.md)
                    from .shares import store_child

                    storage = c["store"] if c["edge"] is None else store_child(edges[c["edge"]], share_dir(c["share"]))
                    dest = ""
                    fresh = f"{src['name']}/m{src['major']}/{FRESHNESS}"
                    keep, sums = c["keep_s"], True
                else:
                    storage, dest = edges[c["edge"]], sources_dir(c["app_name"], c["app_major"])
                    fresh = freshness_path(c["app_name"], c["app_major"])
                    keep, sums = None, False
                jobs.append({"copy_key": key, "f": f.isoformat(), "edge": c["edge"], "storage": storage,
                             "dest": dest, "freshness_path": fresh, "share": c.get("share"),
                             "keep_s": keep, "sums": sums,
                             "app": c.get("app_name"), "app_major": c.get("app_major"),
                             "source": src["name"], "source_major": src["major"],
                             "expected_f": self.published_f(src["name"], src["major"])})
            return jobs

    def complete_copy_run(self, key: str, f: str) -> dict | None:
        """The worker delivered a copy at ``f``: complete its Run as a Pond's. Returns what the copy's
        ``freshness.json`` should now read: the App line's, or the Share line's (``None`` once the copy is gone)."""
        from datetime import datetime

        from ..engine import complete_ripple

        with self.lock:
            if key not in self.meta:
                return None
            now = datetime.now(timezone.utc)
            eid = f"{key}.copy"
            rs = self.state.ripple_states.get(eid)
            started = rs.started_at.isoformat() if rs and rs.started_at else now.isoformat()
            if rs is not None:
                rs.start_f = datetime.fromisoformat(f)
                self.state = complete_ripple(self.state, eid, now)
                self._record_ripple_run(key, "copy", f, "success", started_at=started, finished_at=now.isoformat())
            self._finish_pond_run(key, f, now)
            self._process(now, notify=False)
            c = self.meta[key]["copy"]
            if c.get("share"):
                return self._share_line_freshness(key)
            return self._edge_freshness(c["app_key"], c["edge"])

    def fail_copy_run(self, key: str, f: str, error: str, tb: str | None = None) -> None:
        from datetime import datetime

        from ..engine import fail_ripple

        with self.lock:
            if key not in self.meta:
                return
            now = datetime.now(timezone.utc)
            eid = f"{key}.copy"
            rs = self.state.ripple_states.get(eid)
            started = rs.started_at.isoformat() if rs and rs.started_at else now.isoformat()
            if rs is not None:
                rs.start_f = datetime.fromisoformat(f)
                self.state = fail_ripple(self.state, eid, now)
                self._record_ripple_run(key, "copy", f, "failed", started_at=started, finished_at=now.isoformat(),
                                        error=error)
            self._fail_pond_run(key, f, now, error, tb)
            c = self.meta[key]["copy"]
            if c.get("share"):
                src = self.meta.get(c["source_key"], {})
                where = f" to Edge {c['edge']}" if c["edge"] else ""
                self._alert_failure(key, "failure", scope_pond=src.get("name"), scope_major=src.get("major"), f=f,
                                    title=f"Share {c['share']}'s copy of {c['source_key']}{where} failed",
                                    message=error)
            else:
                self._alert_failure(key, "failure", scope_pond=c["app_name"], scope_major=c["app_major"], f=f,
                                    title=f"Copy for {c['app_name']}@{c['app_major']} on Edge {c['edge']} failed",
                                    message=error)
            self._process(now, notify=False)

    def _edge_freshness(self, app_key: str, edge: str) -> dict:
        """``freshness.json`` for an App line on an Edge (caller holds the lock): the App's freshness there (its
        oldest copy's) and each Source's freshness and last change as copied."""
        from ..engine.core import NEVER

        iso = lambda dt: dt.isoformat() if dt is not None and dt > NEVER else None  # noqa: E731
        sources, changed = {}, {}
        for key, m in self.meta.items():
            c = m.get("copy")
            if c is None or c["app_key"] != app_key or c["edge"] != edge:
                continue
            ps = self.state.pond_states.get(key)
            src = self.state.pond_states.get(c["source_key"])
            sources[c["source_name"]] = iso(ps.end_f) if ps else None
            changed[c["source_name"]] = iso(min(src.changed_f, ps.end_f)) if ps and src else None
        known = [v for v in sources.values() if v]
        return {"freshness": min(known) if len(known) == len(sources) and known else None,
                "sources": sources, "changed": changed}

    # ─── the contract ────────────────────────────────────────────────────────

    def edge_state(self, name: str) -> dict | None:
        """The desired state of the Edge ``name`` (``None`` for an Edge without compute): every App line it runs,
        with its manifest, whether it should serve, its restart counter and scaling settings."""
        from ..edge.publish import current

        edge = next((e for e in self.list_edges(redact=False) if e["name"] == name), None)
        if edge is None or not edge.get("compute"):
            return None
        with self.lock:
            lines = []
            for key, m in sorted(self.meta.items()):
                if not m.get("is_app"):
                    continue
                if (self.app_compute_edge(key) or {}).get("name") != name:
                    continue
                row = self.db.execute("SELECT build, restarts FROM app_edge WHERE pond_id = ? AND edge = ?",
                                      (m["pond_id"], name)).fetchone()
                if row is None or row[0] is None:
                    continue  # not published there yet
                ps = self.state.pond_states[key]
                scaling = self._app_scaling(key)
                lines.append({"name": m["name"], "major": m["major"], "build": row[0], "restart": row[1] or 0,
                              "state": "stopped" if ps.is_killed else "running",
                              "scale": {k: scaling.get(k) for k in
                                        ("instances", "min_instances", "concurrency", "stop_grace_s", "hold")},
                              "_key": key, "_app": m["app"], "_deployed_at": m["deployed_at"]})
            catchment = os.environ.get("DUCKSTRING_CATCHMENT_PUBLIC_URL") or self.base_url
        storage = edge_storage(edge)
        for line in lines:
            manifest = current(storage, line["name"], line["major"])
            line["manifest"] = manifest if manifest and manifest.get("build") == line["build"] else None
        lines = [ln for ln in lines if ln["manifest"] is not None]
        for line in lines:
            key, app, deployed_at = line.pop("_key"), line.pop("_app"), line.pop("_deployed_at")
            line["taps"] = self.app_has_taps(key)
            line["served"] = self.app_major(line["name"]) == line["major"]
            line["data_state"] = None
            line["error"] = None
            try:
                line["env"], line["data_state"] = self._edge_line_env(key, line["name"], line["major"], app,
                                                                      deployed_at)
            except Exception as exc:  # noqa: BLE001 - the line is sent, with what keeps it from serving
                line["env"] = dict(self.pond_secrets(key))
                line["error"] = str(exc).strip() or type(exc).__name__
        return {"format": FORMAT, "edge": name, "catchment": catchment, "lines": lines}

    def _edge_line_env(self, key: str, name: str, major: int, app: dict, deployed_at: str) -> tuple[dict, str | None]:
        """What an instance of the line at an Edge is given beyond Edge storage: the secrets it declares, and its
        Records and Media as reached from another machine (made ready once per deploy, as an instance on the
        Catchment makes them ready as it starts). Returns the environment and the line's data state (trial, live or
        retired), or ``None`` for an App without Records or Media. **Never log the environment.**"""
        from ..app import MEDIA_ENV, MEDIA_LINK_ENV, RECORDS_ENV
        from .records import line_role

        env: dict[str, str] = dict(self.pond_secrets(key))
        if not (app.get("records") or app.get("media")):
            return env, None
        moves = getattr(self, "moves", None)
        if moves is not None and moves.blocks(app):
            raise RuntimeError("the App's data is being moved")
        if app.get("media") and self.media.is_local:
            raise RuntimeError("an Edge can't reach Media on the Catchment's disk: move it to an object store with "
                               "`duckstring catchment media move URI`")
        ready = getattr(self, "_edge_data_ready", None)
        if ready is None:
            ready = self._edge_data_ready = {}
        view = {"key": key, "name": name, "major": major, "app": app}
        if ready.get(key) != deployed_at:
            state = self.lifecycle.prepare(view)
            if app.get("records"):
                self.records.provision(name, major)
            if app.get("media"):
                self.media.ensure_line(name, major)
            self.note_app_data(name, major, records=bool(app.get("records")), media=bool(app.get("media")),
                               state=state)
            ready[key] = deployed_at
        state = self.lifecycle.state(name, major)
        if app.get("records"):
            env[RECORDS_ENV] = self.records.url(line_role(name, major), remote=True, verify=True)
            ca = self.records.remote_ca()
            if ca:
                env[RECORDS_CA_ENV] = ca
        if app.get("media"):
            env[MEDIA_ENV] = self.media.location(name, major)
            env[MEDIA_LINK_ENV] = self.media.link_key(name, major)
        return env, state

    def _app_scaling(self, key: str) -> dict:
        from . import app_scaling

        m = self.meta[key]
        return app_scaling.effective(m["app"], self._live_scale_override(key))

    def _sync_edges(self) -> None:
        """Send each Edge with compute its desired state when it differs from what it last accepted."""
        for edge in self.list_edges(redact=False):
            if not edge.get("compute") or edge["compute"] == EXTERNAL:
                continue  # an external Edge's instances fetch the state themselves
            try:
                state = self.edge_state(edge["name"])
                digest = state_hash(state)
                if digest == edge.get("synced"):
                    continue
                compute_client(edge).sync(state)
            except Exception as exc:  # noqa: BLE001 - retried on the next pass
                log.warning("syncing Edge %s: %s", edge["name"], exc)
                with self.lock:
                    self._edge_sync_errors[edge["name"]] = (str(exc).strip() or type(exc).__name__)[-500:]
                continue
            with self.lock:
                self.db.execute("UPDATE edge SET synced = ? WHERE name = ?", (digest, edge["name"]))
                self.db.commit()
                self._edge_sync_errors.pop(edge["name"], None)

    def restart_edge_app(self, key: str) -> None:
        """``app restart`` of an Edge App: bump its counter so its Edge restarts its instances."""
        with self.lock:
            m = self.meta[key]
            self.db.execute("UPDATE app_edge SET restarts = restarts + 1 WHERE pond_id = ?", (m["pond_id"],))
            self.db.commit()
        self.signal_edges()

    def edge_token_matches(self, name: str, supplied: str) -> bool:
        """Whether ``supplied`` is the Edge ``name``'s token (its reference resolved now)."""
        import secrets as _secrets

        from ..egress import credentials

        if not supplied:
            return False
        with self.lock:
            row = self.db.execute("SELECT token FROM edge WHERE name = ?", (name,)).fetchone()
        if row is None or not row[0]:
            return False
        try:
            token = credentials.resolve(row[0])
        except Exception:  # noqa: BLE001 - an unset secret matches nothing
            return False
        return bool(token) and _secrets.compare_digest(token.encode(), supplied.encode())

    def edge_report(self, name: str, lines: dict) -> dict:
        """An Edge's report of its Apps' activity since its last one: Taps run for lines that had requests, and the
        counts kept for status and metrics. Returns the desired state's hash, so the Edge can tell it is behind."""
        now = datetime.now(timezone.utc)
        busy = []
        with self.lock:
            if self.db.execute("SELECT 1 FROM edge WHERE name = ?", (name,)).fetchone() is None:
                raise KeyError(name)
            for key, counts in (lines or {}).items():
                m = self.meta.get(key)
                if m is None or not m.get("is_app") or not isinstance(counts, dict):
                    continue
                act = self.edge_activity.setdefault((name, key), {"requests": 0, "bytes_out": 0})
                requests = max(0, int(counts.get("requests") or 0))
                act["requests"] += requests
                act["bytes_out"] += max(0, int(counts.get("bytes_out") or 0))
                act["instances"] = max(0, int(counts.get("instances") or 0))
                act["active"] = max(0, int(counts.get("active") or 0))
                act["reported_at"] = now.isoformat()
                if requests:
                    act["last_request_at"] = now.isoformat()
                    busy.append(key)
        for key in busy:
            if self.app_has_taps(key):
                self.app_request(key)
        state = self.edge_state(name)
        return {"state": state_hash(state) if state is not None else None}

    def edge_status(self, key: str) -> dict | None:
        """The App line's Edge with compute, for ``/api/status`` (caller holds the lock)."""
        edge = self.app_compute_edge(key)
        if edge is None:
            return None
        act = self.edge_activity.get((edge["name"], key), {})
        return {"name": edge["name"], "url": edge["url"], "instances": act.get("instances"),
                "active": act.get("active"), "last_request_at": act.get("last_request_at"),
                "reported_at": act.get("reported_at"), "sync_error": self._edge_sync_errors.get(edge["name"])}

    # ─── the worker's pass ───────────────────────────────────────────────────

    def signal_edges(self) -> None:
        wake = getattr(self, "_edge_wake", None)
        if wake is not None:
            wake()

    def _edge_work(self) -> tuple[list[tuple], list[tuple]]:
        """(lines to publish to an Edge, (pond_id, name, major, edge) of lines an Edge holds that aren't Apps)."""
        from .. import __version__

        with self.lock:
            edges = {r[0]: {"name": r[0], "storage": r[1], "python": r[2], "platform": r[3]}
                     for r in self.db.execute("SELECT name, storage, python, platform FROM edge")}
            rows = {(r[0], r[1]): r[2:] for r in self.db.execute(
                "SELECT pond_id, edge, deployed_at, duckstring, error FROM app_edge")}
            deploying = getattr(self, "_edge_deploying", set())
            todo, stale = [], []
            selected: set[tuple[int, str]] = set()
            for key, m in self.meta.items():
                if not m.get("is_app") or key in deploying:
                    continue
                for e in edges:
                    selected.add((m["pond_id"], e))
                    row = rows.get((m["pond_id"], e))
                    if row is None or row[0] != m["deployed_at"] or row[1] != __version__ or row[2] is not None:
                        sources = {n: mj for n, mj in self.db.execute(
                            "SELECT pn.name, ptp.source_major FROM pond_to_pond ptp "
                            "JOIN pond_name pn ON pn.id = ptp.source_pond_name_id WHERE ptp.pond_id = ?",
                            (m["pond_id"],))}
                        todo.append((key, dict(m), edges[e], sources))
            by_id = {m["pond_id"]: m for m in self.meta.values()}
            for (pond_id, e) in rows:
                m = by_id.get(pond_id)
                if m is not None and (pond_id, e) not in selected and e in edges and m.get("is_app") \
                        and pond_key(m["name"], m["major"]) not in deploying:
                    stale.append((pond_id, m["name"], m["major"], edges[e]))
        return todo, stale

    def reconcile_edges(self) -> int:
        """Publish every App line an Edge doesn't hold as deployed, and take off Edges lines that are no longer
        Apps. Runs in a worker thread, one pass at a time; returns how many publishes were tried."""
        with _RECONCILING:
            return self._reconcile_edges()

    def _reconcile_edges(self) -> int:
        from ..edge.publish import unpublish

        todo, stale = self._edge_work()
        for key, m, edge, sources in todo:
            source_dir = Path(self.root) / m["source_path"]
            if not source_dir.is_dir():
                continue
            manifests, errors = upload_builds(self.root, [edge], name=m["name"], major=m["major"],
                                              version=m["version"], source_dir=source_dir, app=m["app"],
                                              sources=sources)
            with self.lock:
                still = self.meta.get(key)
                if still is None or still["deployed_at"] != m["deployed_at"]:
                    continue  # redeployed meanwhile: the next pass publishes the new one
            self.point_app_edges(key, manifests, errors)
        for pond_id, name, major, edge in stale:
            try:
                unpublish(edge_storage(edge), name, major)
            except Exception as exc:  # noqa: BLE001
                log.warning("taking %s@%s off Edge %s: %s", name, major, edge["name"], exc)
                continue
            with self.lock:
                self.db.execute("DELETE FROM app_edge WHERE pond_id = ? AND edge = ?", (pond_id, edge["name"]))
                self.db.commit()
        self._sync_edges()
        return len(todo)


async def run_edge_worker(driver, wake: asyncio.Event) -> None:
    """Reconcile what Edges hold with the deployed Apps on each wake and every ``RETRY_INTERVAL_S``. Cancelled on
    shutdown."""
    loop = asyncio.get_running_loop()
    driver._edge_wake = lambda: loop.call_soon_threadsafe(wake.set)
    while True:
        try:
            await asyncio.wait_for(wake.wait(), timeout=RETRY_INTERVAL_S)
        except asyncio.TimeoutError:
            pass
        wake.clear()
        try:
            await asyncio.to_thread(driver.reconcile_edges)
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log.warning("edge worker: %s", exc)
