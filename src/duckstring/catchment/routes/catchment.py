"""Catchment-level endpoints: health, and the state download (`usage` + `archive`).

The archive is a tar stream of the whole Catchment root — the database, deployed artifacts,
exported data, registries, and ledgers. SQLite files (`duck.db`, the Duck ledgers) are added as
consistent snapshots via the backup API; live WAL sidecars are skipped (the snapshot subsumes
them). DuckDB registries are copied as-is, so download while the Catchment is quiescent if you
need the registries to be coherent.

An App's files are never copied as they are (plans/apps.md): its state is included only as what its
``[app] download`` command writes, run just before the archive streams, and its runtime directory (logs)
not at all.
"""

from __future__ import annotations

import io
import queue
import shutil
import sqlite3
import tarfile
import tempfile
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .. import auth
from ..app_supervisor import AppDownloadError, app_state_dir, is_app_file, snapshot_apps
from ..db import locked
from ..state_sync import REBUILT_DIRS

router = APIRouter()

_SKIP_SUFFIXES = (".db-wal", ".db-shm")  # subsumed by the SQLite snapshot
_SKIP_NAMES = {"secrets.json", "secrets.json.tmp", "google-credentials.json"}  # secrets never travel in a bundle
_SERVING_TMP = ".serving-tmp"  # the sandbox's private spill dir (see serving._temp_dir)
# Top-level dirs rebuilt on demand, never shipped (plans/pond-environments.md): deploys and Ducks rebuild them.
_REBUILT_DIRS = REBUILT_DIRS
# Records' PostgreSQL files can't be copied while it runs: a pg_dump goes in instead (records/records.dump, which
# a fresh Catchment restores). Its key travels with the dump only as the derived passwords it no longer needs.
_DUMPED_DIRS = {"records"}


def _db(request: Request) -> sqlite3.Connection:
    return request.app.state.db


@router.get("/health")
def health(request: Request):
    db = _db(request)
    with locked(db):
        db.execute("SELECT 1")
    return {"status": "ok"}


@router.get("/catchment/identity", dependencies=[auth.read])
def identity(request: Request):
    """This Catchment's stable id + optional display name — how a downstream resolves cross-mesh
    identity (which upstream a duct points at, and cutting cycles in the recursive lineage view)."""
    db = _db(request)
    with locked(db):
        rows = dict(db.execute("SELECT key, value FROM catchment_meta").fetchall())
    return {"id": rows.get("id"), "name": rows.get("name")}


# ─── Catchment resources (concurrency slots, memory budget, active/historical usage) ──


@router.get("/catchment/resources", dependencies=[auth.read])
def get_resources(request: Request):
    """Live concurrency/memory slot settings, on-demand host usage, reconstructed recent timeline,
    and daily/monthly/annual active resource rollups."""
    return request.app.state.driver.catchment_resources()


class _ResourcesBody(BaseModel):
    run_slots: int | None = None
    reset_run_slots: bool = False
    memory_budget: int | str | None = None
    reset_memory_budget: bool = False


@router.put("/catchment/resources", dependencies=[auth.full])
def put_resources(request: Request, body: _ResourcesBody):
    """Persist and apply live Catchment concurrency (run_slots) and memory_budget overrides."""
    try:
        return request.app.state.driver.set_resources(
            run_slots=body.run_slots,
            reset_run_slots=body.reset_run_slots,
            memory_budget=body.memory_budget,
            reset_memory_budget=body.reset_memory_budget,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


# ─── Cloud settings (the data-plane target + the cloud-enable gate) ───────────────


@router.get("/catchment/settings", dependencies=[auth.read])
def get_settings(request: Request):
    """The Catchment's cloud config: the data-plane target + the cloud-enable gate (a data root on a cloud
    with remote Ducks + that cloud's creds) and its reasons, so the UI can grey out remote-compute options and explain why. Also
    ``has_data`` — once true the data root is set-once (see PUT)."""
    from .. import cloud
    from ..cloud_backends import refresh_credential_status

    app = request.app
    refresh_credential_status(app.state)  # TTL-throttled background STS check; reads the cache here
    status = cloud.cloud_status(getattr(app.state, "data_root", None),
                                getattr(app.state, "secret_store", None),
                                getattr(app.state, "cloud_creds", None))
    db = _db(request)
    with locked(db):
        status["has_data"] = cloud.has_published_data(db)
    status["share_store"] = _redacted_share_store(app.state.driver.share_store_setting())
    status["shared_secrets"] = app.state.driver.shared_secrets()
    status["shared_secrets_missing"] = app.state.driver.shared_secrets_missing()
    return status


def _redacted_share_store(uri: str | None) -> str | None:
    from ..edges import redact_storage

    return redact_storage(uri) if uri else None


class _ShareStoreBody(BaseModel):
    share_store: str = ""  # empty: none (every Share then names its --store)


@router.put("/catchment/share-store", dependencies=[auth.full])
def put_share_store(request: Request, body: _ShareStoreBody):
    """Where Shares live by default (plans/shares.md): a Share made without a store is kept at
    ``{share_store}/{share}``. Existing Shares keep their stores."""
    driver = request.app.state.driver
    try:
        driver.set_share_store(body.share_store.strip() or None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"share_store": _redacted_share_store(driver.share_store_setting())}


class _SharedSecretsBody(BaseModel):
    shared_secrets: list[str] = []  # empty: none


@router.put("/catchment/shared-secrets", dependencies=[auth.full])
def put_shared_secrets(request: Request, body: _SharedSecretsBody):
    """The secrets every Pond and App gets as if it had declared them in ``[pond] secrets``: names only, each
    resolved from the secret store, else the Catchment's environment, at each Run and instance start."""
    driver = request.app.state.driver
    try:
        names = driver.set_shared_secrets([n.strip() for n in body.shared_secrets if n.strip()])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"shared_secrets": names, "shared_secrets_missing": driver.shared_secrets_missing()}


def _catchment_name(db) -> str:
    """The catchment's display name (the switch-confirm token), falling back to its id when unnamed."""
    with locked(db):
        rows = dict(db.execute("SELECT key, value FROM catchment_meta").fetchall())
    return rows.get("name") or rows.get("id") or "unknown"


@router.get("/catchment/migration", dependencies=[auth.read])
def get_migration(request: Request):
    """The in-flight/last data-plane migration's progress: ``{status, target, pond, total_files,
    total_bytes, copied_files, copied_bytes, error}`` (``status`` ∈ idle/copying/adopting/done/failed).
    Read-gated so the UI can show a progress bar."""
    return request.app.state.driver.migration_status()


class _SettingsBody(BaseModel):
    data_root: str = ""       # an object-store URI (s3://…, gs://…, abfss://…) / path; empty → local
    confirm: str | None = None  # must equal the catchment name to SWITCH once a root / data already exists
    mode: str = "empty"       # "empty" (reset+dormant) | "adopt" (pick up the target) | "migrate" (copy+adopt)


@router.put("/catchment/settings", dependencies=[auth.full])
def put_settings(request: Request, body: _SettingsBody):
    """Attach or **switch** the data-plane target (empty ``data_root`` → back to local). Switching leaves
    every Pond **as if its data had been deleted** and **dormant** — it does NOT auto-rebuild (so there is
    a window to hand-copy non-rederivable data into the new location before anything runs); the OLD
    location's data is left intact as a backup / hand-migration source. Because it empties + clears demand,
    a switch away from an existing root — or a Catchment that already has published data — requires
    ``confirm`` == the catchment name (so it can't happen by accident). Applied live (future Duck spawns
    use the new root) and persisted. Full-gated (it moves where all data lives)."""
    from ...storage import get_storage
    from .. import cloud
    from ..data_lease import acquire_lease, release_lease

    app = request.app
    db = _db(request)
    if body.mode not in ("empty", "adopt", "migrate"):
        raise HTTPException(status_code=422, detail="mode must be 'empty', 'adopt', or 'migrate'")
    new = (body.data_root or "").strip() or None  # empty → local
    current = getattr(app.state, "data_root", None)
    if new == current:
        return {**cloud.cloud_status(current, app.state.secret_store, getattr(app.state, "cloud_creds", None)),
                "unchanged": True}
    # Guard against a bare/relative value (e.g. a bucket name with no scheme): it would resolve to a LOCAL
    # relative directory (created in the process cwd), not the intended object store. Require a recognised
    # object-store URI (s3://…, gs://…, az://…, abfss://…) or an absolute path.
    if new is not None:
        import os
        from urllib.parse import urlsplit

        from ...storage import is_object_uri

        candidate = urlsplit(new).path if new.startswith("file://") else new
        if not is_object_uri(new) and not os.path.isabs(os.path.expanduser(candidate)):
            raise HTTPException(status_code=422, detail=(
                f"data_root must be an object-store URI (s3://…, gs://…, az://…, abfss://…) or an absolute path, "
                f"not {new!r}. "
                f"A bare name is treated as a LOCAL relative directory; an S3 bucket needs the s3:// prefix."))
    # A switch to a NON-local target is gated behind the catchment name once there's an existing root or
    # published data (so it isn't done by accident). Reverting to local (new is None) is the safe escape
    # hatch — always allowed without confirmation (it needs no creds and keeps the old location intact).
    name = _catchment_name(db)
    with locked(db):
        has_data = cloud.has_published_data(db)
    if new is not None and (current is not None or has_data) and (body.confirm or "") != name:
        raise HTTPException(status_code=422, detail=(
            f"switching the data root empties the data plane (every Pond is left with no data and idle — "
            f"no auto-rebuild; the old location is kept as a backup); confirm by passing the catchment "
            f"name: {name!r}"))
    with locked(db):
        owner_id = dict(db.execute("SELECT key, value FROM catchment_meta").fetchall()).get("id") or "unknown"
    # Take the single-writer lease on the new store (object stores only; local needs none). get_storage
    # validates the scheme.
    new_store = None
    if new is not None:
        try:
            new_store = get_storage(new)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"unusable data root: {exc}") from None
        try:
            acquire_lease(new_store, owner_id)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"data root is in use: {exc}") from None
    old_lease = getattr(app.state, "data_lease", None)

    def _commit_switch() -> None:
        # Persist the new root, release the previous store's lease, and refresh the cloud gate live (a
        # switch can flip cloud enabled if creds are already present) — the backends + the cred banner.
        with locked(db):
            cloud.set_setting(db, cloud.DATA_ROOT_KEY, new)  # None → deletes the setting (back to local)
        if old_lease is not None:
            try:
                release_lease(old_lease[0], old_lease[1])
            except Exception:
                pass
        app.state.data_root = new
        app.state.data_lease = (new_store, owner_id) if new_store is not None else None
        try:
            from ..cloud_backends import refresh_cloud_backends, refresh_credential_status
            refresh_cloud_backends(app)
            refresh_credential_status(app.state, force=True)
        except Exception:
            pass

    # 'migrate' copies the data first, which can be long — run it in the background and report progress via
    # GET /api/catchment/migration; the switch commits only once the copy+adopt succeeds.
    if body.mode == "migrate":
        import threading

        def _run_migration() -> None:
            try:
                app.state.driver.migrate(new)
                _commit_switch()
            except Exception:
                # Migration failed → the old plane stays live; drop the NEW store lease we acquired.
                if new_store is not None:
                    try:
                        release_lease(new_store, owner_id)
                    except Exception:
                        pass

        threading.Thread(target=_run_migration, daemon=True).start()
        return {**cloud.cloud_status(current, app.state.secret_store, getattr(app.state, "cloud_creds", None)),
                "migrating": True}

    # Switch: quiesce, re-point (old location untouched). 'empty' resets + goes dormant; 'adopt' picks up
    # data already in the target (freshness from its sidecars) and resumes with no rebuild.
    app.state.driver.switch_data_root(new, mode=body.mode)
    _commit_switch()
    return cloud.cloud_status(new, app.state.secret_store, getattr(app.state, "cloud_creds", None))


# ─── Duck Pools (Catchment-level named remote compute) ───────────────────────────


class _PoolBody(BaseModel):
    name: str
    provider: str | None = None       # a backend on the Catchment's cloud (AWS: 'fargate', the default, | 'ec2')
    instance_type: str | None = None  # EC2 pools
    cpu: int | None = None            # Fargate task cpu units (256 = 0.25 vCPU)
    memory: int | None = None         # Fargate task memory (MiB)
    min_instances: int | None = None
    max_instances: int | None = None
    idle_timeout: int | None = None   # seconds before scale-down
    keep_warm: int | None = None      # spare capacity beyond current load
    region: str | None = None
    deploy_config: dict | None = None  # the backend's deployment config (AWS: image/AMI/VPC/IAM); validated


@router.get("/catchment/duck-pools", dependencies=[auth.read])
def list_duck_pools(request: Request):
    """The defined Duck Pools. A Pool is inert until a remote (EC2) launcher is configured — this is
    the config a pond.toml `duck = "<pool>"` or an operator override resolves against."""
    return {"pools": request.app.state.driver.list_pools()}


@router.get("/catchment/compute-defaults", dependencies=[auth.read])
def compute_defaults(request: Request):
    """The deployment config each provider's launcher already reads from the environment, plus the field +
    required-field lists — so the UI can show what's inherited from env and validate what's still needed
    (plans/compute-config-ui.md)."""
    from .. import cloud_deploy, providers

    return {b: {"fields": list(cloud_deploy.fields(b)), "env": cloud_deploy.env_defaults(b),
                "missing_without_input": cloud_deploy.missing_fields(b, None)} for b in providers.all_backends()}


@router.post("/catchment/duck-pools", dependencies=[auth.full])
def upsert_duck_pool(request: Request, body: _PoolBody):
    """Create or update a named Duck Pool (it provisions billable infra, so full-gated). Rejected if the
    provider's deployment config (UI ?? env) is inadequate to launch."""
    try:
        return request.app.state.driver.add_pool(
            body.name, provider=body.provider, instance_type=body.instance_type, cpu=body.cpu,
            memory=body.memory, min_instances=body.min_instances, max_instances=body.max_instances,
            idle_timeout=body.idle_timeout, keep_warm=body.keep_warm, region=body.region,
            deploy_config=body.deploy_config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.delete("/catchment/duck-pools/{name}", dependencies=[auth.full])
def delete_duck_pool(request: Request, name: str):
    """Drop a pool. Ponds pinned to it fall back to the Catchment Duck (never stranded)."""
    request.app.state.driver.remove_pool(name)
    return {"ok": True}


# ─── Edges (plans/edge-storage.md) ──────────────────────────────────────────────


class _EdgeBody(BaseModel):
    name: str
    storage: str                  # an object-store URI (credentials as ${env:}/${secret:} references) or a directory
    python: str | None = None     # the Edge's instances' Python (default 3.13, the official image's)
    platform: str | None = None   # uv's --python-platform (default x86_64-manylinux_2_28)
    url: str | None = None        # where the Edge serves Apps (plans/edge-apps.md)
    compute: str | None = None    # an https:// endpoint speaking the contract, or module:Class
    token: str | None = None      # a ${secret:}/${env:} reference both sides present


@router.get("/catchment/edges", dependencies=[auth.read])
def list_edges(request: Request):
    """The defined Edges, with the Apps published to them. Storage URIs show credential references, never values."""
    return {"edges": request.app.state.driver.list_edges()}


@router.post("/catchment/edges", dependencies=[auth.full])
def upsert_edge(request: Request, body: _EdgeBody):
    """Define (or redefine) an Edge, after checking its storage can be written, read and deleted. The App lines
    that select it are published to it in the background."""
    try:
        return request.app.state.driver.add_edge(body.name, body.storage, python=body.python, platform=body.platform,
                                                 url=body.url, compute=body.compute, token=body.token)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.delete("/catchment/edges/{name}", dependencies=[auth.full])
def delete_edge(request: Request, name: str):
    """Drop an Edge's definition, taking the Apps off it. What is in its storage stays."""
    try:
        request.app.state.driver.remove_edge(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no Edge {name!r}") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"ok": True}


class _EdgeReport(BaseModel):
    lines: dict[str, dict] = {}   # {"name@major": {requests, bytes_out, instances, active}}, since the last report


@router.post("/edges/{name}/report", dependencies=[auth.edge])
def edge_report(request: Request, name: str, body: _EdgeReport):
    """An Edge's report of its Apps' activity (plans/edge-apps.md): Taps run for lines that had requests. Answers
    with the hash of the Edge's desired state, so it can tell when to fetch it again."""
    try:
        return request.app.state.driver.edge_report(name, body.lines)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"no Edge {name!r}") from None


@router.get("/edges/{name}/state", dependencies=[auth.edge])
def edge_state(request: Request, name: str):
    """The Edge's desired state, as the Catchment sends it: every App line it runs, with its manifest."""
    state = request.app.state.driver.edge_state(name)
    if state is None:
        raise HTTPException(status_code=404, detail=f"no Edge {name!r} with compute")
    return state


# ─── Instance types + the cloud-enable verification probe ────────────────────────
#
# Both use the control-plane credentials of the Catchment's cloud (AWS where the data root is local, as
# before). Any cloud failure is a 200 result ({available|ok: false, error}), never a 5xx: the UI degrades to
# free-text entry and shows the reason rather than erroring.


def _provider_for(request: Request):
    from .. import providers

    return providers.for_data_root(getattr(request.app.state, "data_root", None)) or providers.get("aws")


@router.get("/catchment/instance-types", dependencies=[auth.full])
def instance_types(request: Request, region: str | None = None):
    """The VM sizes on offer in ``region`` with vCPU/memory/GPU (AWS: current-generation EC2 instance types),
    feeds the compute dropdowns so an operator doesn't type an instance type blind. Full-gated
    (control-plane creds)."""
    return _provider_for(request).instance_types(region)


class _VerifyBody(BaseModel):
    data_root: str | None = None  # optional: also probe this bucket or container is writable (before committing it)


@router.post("/catchment/cloud/verify", dependencies=[auth.full])
def verify_cloud(request: Request, body: _VerifyBody = _VerifyBody()):
    """Probe the control-plane credentials (AWS: STS ``GetCallerIdentity``) and, when a ``data_root`` on the
    same cloud is given, that it's writable (a probe object put+delete), so the UI can confirm before
    committing the set-once data root. The cloud is the given data root's, else the Catchment's. Returns
    ``{ok, account?, arn?, region?, bucket_ok?, bucket_error?, error?}``; a credential/permission problem is a
    200 ``{ok: false, error}``, not a 5xx. Full-gated."""
    from .. import providers
    from ..cloud_backends import set_credential_status

    provider = providers.for_data_root((body.data_root or "").strip()) or _provider_for(request)
    result = provider.verify(body.data_root)
    set_credential_status(request.app.state, bool(result.get("ok")), result.get("error"))  # the banner, now
    return result


class _ResetBody(BaseModel):
    clear_history: bool = False


@router.post("/catchment/reset", dependencies=[auth.full])
def reset_catchment(request: Request, body: _ResetBody = _ResetBody()):
    """Reset the whole Catchment to a fresh-deploy state — scrub every Pond's registry, data, and ledger
    and rewind all freshness, keeping the deployed bundles, operational config, secrets, and keys. The
    sanctioned replacement for ``rm -rf .duckstring``; stop-the-world. See plans/reset.md."""
    return request.app.state.driver.reset_catchment(clear_history=body.clear_history)


class _RotateBody(BaseModel):
    levels: list[str] | None = None  # subset to reroll; None = all three


@router.post("/catchment/keys/rotate", dependencies=[auth.full])
def rotate_keys(request: Request, body: _RotateBody = _RotateBody()):
    """Reroll the API keys for the given access levels (default all), returning the new plaintext keys
    **once** — they are stored only as hashes. The internal Duck token is untouched, so running Ducks
    keep authenticating. Requires full access (so a leaked read/demand key can't escalate)."""
    try:
        keys = auth.generate(_db(request), body.levels)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"keys": keys}


def _root_files(root: Path) -> list[tuple[Path, str]]:
    """Every regular file in the root as (path, root-relative arcname), WAL sidecars skipped."""
    files = []
    paths = []
    for top in root.iterdir():  # not a plain rglob: never descend into the rebuilt dirs' many files
        if top.name in _REBUILT_DIRS and top.is_dir():
            continue
        if top.name in _DUMPED_DIRS and top.is_dir():
            continue
        paths.extend([top, *top.rglob("*")] if top.is_dir() else [top])
    for path in sorted(paths):
        if not path.is_file() or path.name.endswith(_SKIP_SUFFIXES) or path.name in _SKIP_NAMES:
            continue
        if _SERVING_TMP in path.parts:
            continue  # a serving connection's spill scratch: transient, can be huge, and rebuilt on demand
        rel = path.relative_to(root)
        if is_app_file(rel.parts):
            continue  # an App's own files: only what its download command writes is included
        files.append((path, rel.as_posix()))
    return files


def _tar_size(file_sizes: list[int]) -> int:
    """The size of an uncompressed tar of files with these sizes (512-byte header + block-padded
    content per file, 1024-byte end marker) — lets the client show a real progress total."""
    total = sum(512 + ((size + 511) // 512) * 512 for size in file_sizes)
    return total + 1024


@router.get("/catchment/sleep", dependencies=[auth.read])
def sleep_readiness(request: Request):
    """Whether the Catchment could stop now (plans/sleep-readiness.md): ``can_sleep``, what keeps it up (``busy``),
    and when it next acts on its own (``wake_at``, with every reason in ``wakes``)."""
    from .. import egress_worker, poller
    from ..sleep import readiness

    return readiness(request.app.state.driver, getattr(request.app.state, "app_supervisor", None),
                     copy_tasks=len(egress_worker._copy_tasks), share_landings=len(poller.share_landings))


@router.get("/catchment/usage", dependencies=[auth.full])
def usage(request: Request):
    """The root's total state size — what `catchment download` would pull. ``archive_bytes`` is a
    close estimate of the tar the archive endpoint streams (SQLite snapshots and long path headers
    can shift it slightly), good enough for a progress total. An App's download is estimated by its
    state directory's size, since its command only runs for the archive."""
    root = Path(request.app.state.root)
    files = _root_files(root)
    sizes = [p.stat().st_size for p, _ in files]
    driver = request.app.state.driver
    for key in driver.app_keys():
        view = driver.app_view(key)
        if view and view["app"].get("download"):
            state = app_state_dir(root, view["name"], view["major"])
            sizes += [f.stat().st_size for f in state.rglob("*") if f.is_file()] if state.is_dir() else []
    records = driver.records
    if records.managed and records.in_use() and records.pg.running():  # its dump, estimated by the database's size
        try:
            sizes.append(int(records.psql("SELECT pg_database_size(current_database())").strip()))
        except Exception:
            pass
    return {"total_bytes": sum(sizes), "file_count": len(files), "archive_bytes": _tar_size(sizes)}


def _sqlite_snapshot(path: Path, tmpdir: str) -> Path:
    """A consistent point-in-time copy of a (possibly live, WAL-mode) SQLite database."""
    dest = Path(tmpdir) / f"{abs(hash(str(path)))}-{path.name}"
    src = sqlite3.connect(str(path))
    dst = sqlite3.connect(str(dest))
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return dest


class _QueueWriter(io.RawIOBase):
    """File-like adapter: tarfile writes blocks, the response generator drains them."""

    def __init__(self, q: queue.Queue):
        self.q = q

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        self.q.put(bytes(b))
        return len(b)


@router.get("/catchment/archive", dependencies=[auth.full])
def archive(request: Request):
    """Stream the Catchment root as an uncompressed tar (no server-side temp copy of the data;
    SQLite files are snapshotted one at a time). Apps' download commands run first, so a failing one
    is an error response rather than a broken stream."""
    root = Path(request.app.state.root)
    try:
        app_tmp, app_files = snapshot_apps(request.app.state.driver, root)
    except AppDownloadError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    files = _root_files(root)
    q: queue.Queue = queue.Queue(maxsize=64)  # bounded: production blocks until the client drains

    # Records as a dump, taken before the stream starts so a failure is an error response.
    records_tmp = tempfile.mkdtemp(prefix="duckstring-records-")
    records_dump = Path(records_tmp) / "records.dump"
    try:
        dumped = request.app.state.driver.records.dump(records_dump)
    except Exception as exc:
        shutil.rmtree(records_tmp, ignore_errors=True)
        if app_tmp is not None:
            shutil.rmtree(app_tmp, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Records couldn't be dumped: {exc}") from exc
    if dumped:
        app_files = [*app_files, (records_dump, "records/records.dump")]

    def produce() -> None:
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                with tarfile.open(fileobj=_QueueWriter(q), mode="w|") as tar:
                    for path, arcname in files:
                        src = _sqlite_snapshot(path, tmpdir) if path.suffix == ".db" else path
                        tar.add(src, arcname=arcname, recursive=False)
                    for path, arcname in app_files:  # as the App's command wrote them, never snapshotted
                        tar.add(path, arcname=arcname, recursive=False)
        finally:
            if app_tmp is not None:
                shutil.rmtree(app_tmp, ignore_errors=True)
            shutil.rmtree(records_tmp, ignore_errors=True)
            q.put(None)

    threading.Thread(target=produce, daemon=True).start()

    def stream():
        while (chunk := q.get()) is not None:
            yield chunk

    return StreamingResponse(
        stream(),
        media_type="application/x-tar",
        headers={"Content-Disposition": 'attachment; filename="catchment.tar"'},
    )
