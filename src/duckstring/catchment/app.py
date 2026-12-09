from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ..trickle_io import first_row
from . import auth
from .db import connect, ensure_identity, migrate
from .driver import Driver
from .launcher import NoopLauncher, SubprocessLauncher, load_launcher_class
from .routes import router

_STATIC_DIR = Path(__file__).parent / "static"


class _UIFiles(StaticFiles):
    """The web UI's files, with caching browsers can't get wrong. Without a ``Cache-Control`` header a browser
    guesses how long to keep the page, and after an upgrade kept running the old UI. The page and its data files
    are checked on every load (``no-cache``: a 304 when unchanged); the build's assets are content-hashed, so
    they never change under their name and are kept for good."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        immutable = path.replace("\\", "/").startswith("_next/static/")
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return response


async def _scheduler(driver: Driver) -> None:
    """Drive clock processes (recurring Refreshes, window boundaries) at next_wake."""
    while True:
        nw = driver.next_wake()
        now = datetime.now(timezone.utc)
        delay = (nw - now).total_seconds() if nw else 1.0
        await asyncio.sleep(max(0.05, min(delay, 5.0)))
        try:
            driver.scheduler_tick()
        except Exception as exc:  # keep the loop alive
            print(f"[catchment] scheduler error: {exc}", flush=True)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    base_url = app.state.base_url
    if os.environ.get("DUCKSTRING_DISABLE_DUCKS"):
        launcher = NoopLauncher()
    else:
        # Ducks dial back over the duck channel with the internal worker token (decoupled from the user
        # keys, so rotating those never disrupts running Ducks).
        # base_url None = unknown (the platform picked the bind address): the launcher defers spawns
        # until the dial-back middleware learns the address from the first request.
        # DUCKSTRING_DUCK_LAUNCHER=module:Class (prereqs D6) swaps the implementation — same
        # constructor contract, same interface; the Duck still dials back over the duck channel.
        if os.environ.get("DUCKSTRING_DUCK_LAUNCHER"):
            # A fully-custom launcher (D6) takes over entirely — same constructor contract as before.
            launcher_cls = load_launcher_class(os.environ["DUCKSTRING_DUCK_LAUNCHER"])
            launcher = launcher_cls(
                app.state.root, base_url, token=app.state.duck_token, data_root=app.state.data_root
            )
        else:
            # The dispatching launcher: `catchment`-targeted Ponds on this box (subprocess), pool/
            # dedicated ones on the data root's cloud: the same code whether the Catchment is local or
            # hosted. The cloud's backends are only built when cloud is enabled (a data root on a cloud with
            # remote Ducks + its creds); otherwise remote targets degrade to local (plans/cloud-config.md).
            from . import providers
            from .cloud_backends import build_remote_backends
            from .launcher import DispatchingLauncher

            local = SubprocessLauncher(
                app.state.root, base_url, token=app.state.duck_token, data_root=app.state.data_root
            )
            # The remote backends (AWS: Fargate/EC2) + the shared dial-back exist only when cloud is enabled;
            # otherwise remote targets degrade to local. The same builder re-attaches them live when creds /
            # the data root change at runtime (see cloud_backends).
            remotes, dialback = build_remote_backends(
                app.state.root, base_url, app.state.duck_token, app.state.data_root, app.state.secret_store)
            cloud = providers.for_data_root(app.state.data_root)
            launcher = DispatchingLauncher(local, remotes, dialback=dialback,
                                           default_provider=(cloud and cloud.default_backend) or "fargate")
    driver = Driver(app.state.db, app.state.root, base_url, launcher, data_root=app.state.data_root)
    app.state.driver = driver
    app.state.launcher = launcher

    # Boot credential check: the cloud gate is presence-based (deterministic, network-free), so a
    # present-but-rejected key would show "enabled" while every remote launch fails. Validate the creds
    # actually authenticate in the background — the result caches on app.state.cloud_creds (surfaced on
    # /api/status so the UI can persistently warn) and logs a warning. Non-blocking, never fails boot.
    # Validity is surfaced, not folded into the gate (a transient STS blip must not strand a running setup).
    from .cloud_backends import refresh_credential_status
    app.state.cloud_creds = None
    refresh_credential_status(app.state, force=True)

    # Restore: resume any Pond Runs that were in flight when the Catchment last stopped.
    driver.resume_incomplete()

    # Data-serving wire adapters (plans/data-serving.md): the Postgres wire (default) + Arrow Flight SQL,
    # each on its own port when configured, sharing the sandboxed serving core. The password is an API key, so
    # give the Postgres wire a certificate (it then refuses unencrypted clients), or put TLS + a network ACL in front.
    app.state.serve_wires = []
    pg_port = os.environ.get("DUCKSTRING_SERVE_PG_PORT")
    if pg_port:
        from .pg_wire import PgWireServer, tls_context

        pg = PgWireServer(driver, api_key=app.state.api_key,
                          host=os.environ.get("DUCKSTRING_SERVE_HOST", "127.0.0.1"), port=int(pg_port),
                          tls=tls_context(os.environ.get("DUCKSTRING_SERVE_PG_TLS_CERT"),
                                          os.environ.get("DUCKSTRING_SERVE_PG_TLS_KEY")))
        pg.start()
        app.state.serve_wires.append(pg)
    flight_port = os.environ.get("DUCKSTRING_SERVE_FLIGHT_PORT")
    if flight_port:
        try:
            from .flight_sql import FlightSqlServer

            fl = FlightSqlServer(driver, api_key=app.state.api_key,
                                 host=os.environ.get("DUCKSTRING_SERVE_HOST", "127.0.0.1"), port=int(flight_port))
            fl.start()
            app.state.serve_wires.append(fl)
        except ImportError:
            pass  # Flight needs pyarrow.flight; skip if unavailable

    from .alert_worker import run_alert_worker
    from .egress_worker import run_egress_worker
    from .poller import run_poller

    # The poller wakes immediately when a Draw acquires demand (so it solicits its upstream at once),
    # instead of waiting for its next cycle. The driver signals across threads via the running loop.
    wake = asyncio.Event()
    loop = asyncio.get_running_loop()
    driver.set_notify(lambda: loop.call_soon_threadsafe(wake.set))

    # The egress worker wakes when a Pond publishes (its Spouts may have work) or a Spout is resynced.
    egress_wake = asyncio.Event()
    driver.set_egress_notify(lambda: loop.call_soon_threadsafe(egress_wake.set))

    # The alert worker wakes when a failure/freshness event enqueues a notification delivery.
    alert_wake = asyncio.Event()
    driver.set_alert_notify(lambda: loop.call_soon_threadsafe(alert_wake.set))

    # A Duck's held job poll returns as soon as a job is queued for it (routes/duck.py).
    from .routes.duck import wake_job_polls

    driver.set_jobs_notify(lambda key: loop.call_soon_threadsafe(wake_job_polls, app, key))

    # Apps (plans/apps.md): their processes, started on a request and stopped when idle, and the client that
    # forwards requests to them.
    import httpx

    from .app_lifecycle import Lifecycle
    from .app_supervisor import AppSupervisor, run_app_supervisor
    from .media import Media
    from .records import Records
    from .state_sync import checkpoint_full, run_checkpoint_worker

    # Records and Media (plans/records-and-media.md): App lines' data. A managed Records PostgreSQL starts the
    # first time something needs it and stops with the Catchment.
    driver.records = Records(app.state.root, driver.db, reserve=driver.records_reserve,
                             release=driver.records_release)
    driver.media = Media(app.state.root, driver.db)
    from ..egress.records import set_records

    set_records(driver.records)  # Spouts into Records (records:) deliver through it
    driver.lifecycle = Lifecycle(driver, app.state.root)
    from .moves import Moves

    driver.moves = Moves(driver)  # moving Records or Media (catchment records|media move)

    app.state.app_supervisor = AppSupervisor(driver, app.state.root, app.state.data_root)
    app.state.app_supervisor.close_orphans()
    app.state.app_http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0), follow_redirects=False)

    scheduler = asyncio.create_task(_scheduler(driver))
    poller = asyncio.create_task(run_poller(driver, app.state.root, wake))
    egress = asyncio.create_task(run_egress_worker(driver, app.state.root, egress_wake))
    alerts = asyncio.create_task(run_alert_worker(driver, alert_wake))
    # Tier-1 state backup: push a duck.db snapshot to DUCKSTRING_STATE_BACKUP_URI on an interval (no-op
    # when unset). The Tier-2 warm bundle is flushed once below, after the Ducks are stopped (quiescent).
    checkpointer = asyncio.create_task(
        run_checkpoint_worker(app.state.root, app.state.state_backup, app.state.checkpoint_every)
    )
    # Renew the data-root writer lease so a live Catchment's ownership never lapses (external data root only).
    # Edges (plans/edge-storage.md): publishes App builds an Edge doesn't hold as deployed, outside the Driver's lock.
    from .edges import run_edge_worker

    tasks = [scheduler, poller, egress, alerts, checkpointer,
             asyncio.create_task(run_app_supervisor(app.state.app_supervisor)),
             asyncio.create_task(run_edge_worker(driver, asyncio.Event()))]
    if app.state.data_lease is not None:
        from .data_lease import run_lease_renewer

        lease_store, owner_id = app.state.data_lease
        tasks.append(asyncio.create_task(run_lease_renewer(lease_store, owner_id)))
    try:
        yield
    finally:
        # Before the loops stop: the App supervisor's pass may still be running in its thread after its task is
        # cancelled, and must not take the instances shutdown stops for Apps exiting on their own.
        app.state.app_supervisor.closing = True
        for task in tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        launcher.shutdown_all()
        await asyncio.to_thread(app.state.app_supervisor.shutdown)
        await app.state.app_http.aclose()
        for wire in getattr(app.state, "serve_wires", []):
            wire.stop()
        if app.state.data_lease is not None:
            from .data_lease import release_lease

            lease_store, owner_id = app.state.data_lease
            try:
                release_lease(lease_store, owner_id)
            except Exception:  # pragma: no cover - releasing the lease must not break shutdown
                pass
        # Ducks are now stopped → the registries/ledgers are quiescent: flush the warm Tier-1+2 bundle so a
        # scaled-to-zero restart comes back warm (and engine state survives even a hard next crash).
        if app.state.state_backup:
            from fastapi.concurrency import run_in_threadpool

            await run_in_threadpool(checkpoint_full, app.state.root, app.state.state_backup, driver)
        # Last, after the state backup has dumped Records: stop their PostgreSQL.
        await asyncio.to_thread(driver.records.shutdown)


def create_app(
    root: Path, api_key: str | None = None, base_url: str | None = None, name: str | None = None,
    *, data_root: str | None = None, state_backup: str | None = None, checkpoint_every: str | None = None,
) -> FastAPI:
    # Data plane location (object store / Volume / path) and the Tier-1 state-backup target. Explicit
    # arguments (the CLI passes the registration's values) win, else the platform-hosting env vars.
    data_root = data_root or os.environ.get("DUCKSTRING_DATA_ROOT") or None
    state_backup = state_backup or os.environ.get("DUCKSTRING_STATE_BACKUP_URI") or None
    checkpoint_every = checkpoint_every or os.environ.get("DUCKSTRING_CHECKPOINT_INTERVAL") or "60s"

    # Restore Tier-1 state (duck.db, ledgers) from the backup before opening the DB, if the state root is
    # empty (a fresh/scaled-to-zero node) and a backup exists.
    from .state_sync import restore_state_if_empty

    restore_state_if_empty(root, state_backup)

    root.mkdir(parents=True, exist_ok=True)
    con = connect(root / "duck.db")
    migrate(con)
    ensure_identity(con, name or os.environ.get("DUCKSTRING_CATCHMENT_NAME"))

    # The data root can be a persisted Catchment setting (attached via the API after the Catchment is
    # made — plans/cloud-config.md), behind an explicit argument and the env for platform hosting.
    if not data_root:
        from .cloud import DATA_ROOT_KEY, get_setting
        data_root = get_setting(con, DATA_ROOT_KEY)

    # Writer lease on an external data root — refuse to start if a *different* live Catchment owns it (two
    # Catchments publishing and pruning the same lines would break single-writer-per-line). A same-id restart reclaims
    # instantly; only engaged for an external DUCKSTRING_DATA_ROOT, so the local default is untouched.
    data_lease = None
    if data_root:
        from ..storage import get_storage
        from .data_lease import acquire_lease

        cid = first_row(con.execute("SELECT value FROM catchment_meta WHERE key = 'id'"))
        owner_id = cid[0] if cid else "unknown"
        lease_store = get_storage(data_root)
        acquire_lease(lease_store, owner_id)  # raises LeaseConflict → the server does not start
        data_lease = (lease_store, owner_id)
        if not lease_store.duckdb_readable:
            # A Volume through the Files API: reads only take local copies, so a machine that lost its disk
            # gets every line's publish back before any Duck runs or the Driver reconciles against it.
            from ..dataplane import restore_published

            restored = restore_published(root, data_root)
            if restored:
                print(f"[catchment] restored the local publish of {len(restored)} line(s) from {data_root}: "
                      + ", ".join(f"{k} ({n} files)" for k, n in sorted(restored.items())), flush=True)

    app = FastAPI(title="Duckstring Catchment", lifespan=_lifespan)
    app.state.root = root
    app.state.job_polls = {}  # pond key -> the events of the Duck job polls held for it (routes/duck.py)
    app.state.data_lease = data_lease
    app.state.data_root = data_root
    from ..storage import warm_imports

    warm_imports(data_root)  # before request and worker threads do object-store I/O
    app.state.state_backup = state_backup
    app.state.checkpoint_every = checkpoint_every
    app.state.db = con
    # Built-in single API key (legacy / bare self-hosting): explicit argument or the environment. It
    # means full access. The tiered read/demand/full keys live in `catchment_key` (see auth.py); either
    # may gate the API. With neither configured, the Catchment is fully open.
    app.state.api_key = api_key or os.environ.get("DUCKSTRING_API_KEY") or None
    if app.state.api_key and auth.hash_key(app.state.api_key) in auth.key_hashes(con).values():
        # One of the tiered keys (`catchment start` passes the registration's full key): the database is its
        # authority, so `rotate-keys` revokes it. Held here as well, it stayed valid until a restart.
        app.state.api_key = None
    # The internal token Ducks present on the duck channel (persisted, decoupled from the user keys).
    app.state.duck_token = auth.ensure_duck_token(con)
    # The write-only secret store (at the root, archive-excluded). Injected into the egress credential
    # resolver so a ${secret:NAME} reference resolves at egress time.
    from ..egress import credentials
    from .secrets import SecretStore
    app.state.secret_store = SecretStore(root)
    credentials.set_secret_provider(app.state.secret_store.get)
    # Give the cloud credential secrets (AWS_*) teeth: load them into the environment so the cloud SDK's
    # chain uses them (the enable-by-secret cloud flow). Real env wins.
    from . import cloud as _cloud
    _cloud.load_env(app.state.secret_store)
    # The address Ducks dial back to: explicit argument (the CLI passes its bind address), or the
    # environment, or None — unknown, because the host platform picks the bind address (e.g. Posit
    # Connect). When None it is learned from the first request's ASGI scope below.
    app.state.base_url = base_url or os.environ.get("DUCKSTRING_CATCHMENT_URL") or None

    @app.middleware("http")
    async def _learn_dialback_address(request, call_next):
        launcher = getattr(app.state, "launcher", None)
        if launcher is not None and getattr(launcher, "base_url", "") is None:
            server = request.scope.get("server")  # the server's bound (host, port) per the ASGI spec
            if server and server[1]:  # a unix socket has port None — nothing TCP to dial
                host = "127.0.0.1" if server[0] in ("0.0.0.0", "::") else server[0]
                url = f"http://{host}:{server[1]}"
                app.state.base_url = url
                app.state.driver.base_url = url
                launcher.set_base_url(url)  # spawns any Ducks that were waiting on the address
        return await call_next(request)

    app.include_router(router, prefix="/api")
    auth.audit_routes(app)  # fail-closed: every /api route must declare an access level

    # Prometheus scrape endpoint at the ROOT (unauthenticated, the exporter convention) — mounted before
    # the static "/" catch-all so it resolves, and outside "/api" so the access-level audit doesn't cover it.
    from .routes.metrics import router as metrics_router
    app.include_router(metrics_router)
    # Apps at /apps/ (plans/apps.md): outside "/api", gated by the forwarding itself, before the static catch-all.
    from .app_proxy import router as app_proxy_router
    app.include_router(app_proxy_router)

    if _STATIC_DIR.exists():
        app.mount("/", _UIFiles(directory=_STATIC_DIR, html=True), name="frontend")

    return app
