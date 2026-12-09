"""Edges on the Catchment (plans/edge-storage.md): the storage half. An Edge is defined here as a Pool is
(``edge add|ls|rm``), and an App selects one with ``[app] edge``. At deploy the App's build goes to every Edge it
selects (:func:`upload_builds`, before the deployed copy is replaced) and becomes the line's current build there once
the deploy is registered (:meth:`EdgesMixin.point_app_edges`). What each Edge holds of a line is kept in
``app_edge``; a background worker (:func:`run_edge_worker`) publishes whatever doesn't match the deployed App: a
deploy that asked to retry, a failed pointer, an Edge added after the App, a Catchment on a new Duckstring.

The Driver mixes this in. Publishing builds environments and uploads files, so it never runs under the Driver's lock.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..edge import DEFAULT_PLATFORM, DEFAULT_PYTHON, NAME_RE, app_edges
from ..keys import pond_key, spec_major

log = logging.getLogger("duckstring.catchment.edges")

RETRY_INTERVAL_S = 30.0
_RECONCILING = threading.Lock()  # one pass at a time: two would upload the same build at once
_PROBE = ".duckstring-probe"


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
                "SELECT name, storage, python, platform, created_at FROM edge ORDER BY name").fetchall()
            used: dict[str, list[str]] = {}
            for key, m in self.meta.items():
                for e in app_edges(m.get("app") if m.get("is_app") else None):
                    used.setdefault(e, []).append(key)
        return [{"name": n, "storage": redact_storage(s) if redact else s, "python": py, "platform": pl,
                 "created_at": at, "apps": sorted(used.get(n, []))} for n, s, py, pl, at in rows]

    def get_edge(self, name: str, *, redact: bool = True) -> dict | None:
        return next((e for e in self.list_edges(redact=redact) if e["name"] == name), None)

    def add_edge(self, name: str, storage: str, *, python: str | None = None, platform: str | None = None,
                 probe: bool = True) -> dict:
        """Define (or redefine) an Edge. Its storage is checked by writing, reading and deleting a small file.
        Redefining one publishes every App line that selects it again."""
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
                "INSERT INTO edge (name, storage, python, platform, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET storage = excluded.storage, python = excluded.python, "
                "platform = excluded.platform", (name, storage, python, platform, _now_iso()))
            self.db.execute("DELETE FROM app_edge WHERE edge = ?", (name,))  # all published again
            self.db.commit()
            self.state_version += 1
        self.signal_edges()
        return self.get_edge(name)

    def remove_edge(self, name: str) -> None:
        """Drop an Edge's definition. Refused while a deployed App selects it; never deletes what is in its storage."""
        edge = self.get_edge(name)
        if edge is None:
            raise KeyError(name)
        if edge["apps"]:
            raise ValueError(f"Edge {name!r} is selected by {', '.join(edge['apps'])}: remove [app] edge from them and "
                             "deploy, or remove them, first")
        with self.lock:
            self.db.execute("DELETE FROM edge WHERE name = ?", (name,))
            self.db.execute("DELETE FROM app_edge WHERE edge = ?", (name,))
            self.db.commit()
            self.state_version += 1

    def edges_named(self, names: list[str]) -> tuple[list[dict], list[str]]:
        """The defined Edges among ``names`` (storage unredacted, for publishing) and the names not defined here."""
        defined = {e["name"]: e for e in self.list_edges(redact=False)}
        return [defined[n] for n in names if n in defined], [n for n in names if n not in defined]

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
        """For ``/api/status``: each Edge the App selects, with the build current there or why it isn't (caller
        holds the lock)."""
        m = self.meta[key]
        names = app_edges(m.get("app"))
        if not names:
            return []
        defined = {r[0] for r in self.db.execute("SELECT name FROM edge")}
        rows = {r[0]: r[1:] for r in self.db.execute(
            "SELECT edge, build, deployed_at, published_at, error FROM app_edge WHERE pond_id = ?", (m["pond_id"],))}
        out = []
        for name in names:
            build, deployed_at, published_at, error = rows.get(name, (None, None, None, None))
            current = build is not None and deployed_at == m["deployed_at"] and error is None
            out.append({"edge": name, "defined": name in defined, "build": build, "published_at": published_at,
                        "current": current,
                        "error": error if name in defined else "not defined on this Catchment (duckstring edge add)"})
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

    # ─── the worker's pass ───────────────────────────────────────────────────

    def signal_edges(self) -> None:
        wake = getattr(self, "_edge_wake", None)
        if wake is not None:
            wake()

    def _edge_work(self) -> tuple[list[tuple], list[tuple]]:
        """(lines to publish to an Edge, (pond_id, name, major, edge) an App no longer selects)."""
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
                for e in app_edges(m["app"]):
                    if e not in edges:
                        continue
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
        """Publish every App line an Edge doesn't hold as deployed, and take lines off Edges their App no longer
        selects. Runs in a worker thread, one pass at a time; returns how many publishes were tried."""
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
