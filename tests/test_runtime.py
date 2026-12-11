"""End-to-end runtime tests: a live Catchment + real Duck subprocesses on the demo ponds.

Proves the whole two-tier wiring — trigger → engine cascade → begin_run dispatched over the job
long-poll → Duck executes ripples → events reported → freshness advances → run ledger + history
written → Duck idle-exits. Crash/replay + incomplete-only recovery are unit-tested in test_duck.py;
here we verify the pieces compose against real processes.

Uses the session-wide DUCKSTRING_SLEEP_MULTIPLIER=0.01 so the demo ripples run fast.
"""

from __future__ import annotations

import io
import socket
import threading
import time
import zipfile
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn
from trickle.io import first_row

pytestmark = pytest.mark.timeout(60)

_DEMO = Path(__file__).parent.parent / "src" / "duckstring" / "demo"
_PONDS = ("transactions", "products", "sales", "reports")


def _zip_dir(path: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(path.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(path))
    return buf.getvalue()


def _read_toml(path: Path) -> dict:
    import sys
    if sys.version_info >= (3, 11):
        import tomllib
        return tomllib.loads(path.read_text())
    import tomli
    return tomli.loads(path.read_text())


def _serve(root, port):
    """Start a Catchment uvicorn server on (root, port); return (server, thread) once healthy."""
    from duckstring.catchment.app import create_app

    config = uvicorn.Config(create_app(root), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            httpx.get(f"{url}/api/health", timeout=1.0)
            break
        except Exception:
            time.sleep(0.05)
    else:
        raise RuntimeError("Catchment did not start")
    return server, thread


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def runtime(tmp_path_factory, monkeypatch):
    """A real uvicorn Catchment with Duck spawning ENABLED, reachable by the spawned subprocesses."""
    root = tmp_path_factory.mktemp("runtime_root")
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.delenv("DUCKSTRING_DISABLE_DUCKS", raising=False)  # enable real Ducks
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", url)

    server, thread = _serve(root, port)
    yield url, root
    server.should_exit = True
    thread.join(timeout=5)


_TRICKLE_PONDS = ("orders", "catalog", "priced", "revenue")


def _deploy(url: str, ponds) -> None:
    for name in ponds:
        info = _read_toml(_DEMO / name / "pond.toml")["pond"]
        r = httpx.post(
            f"{url}/api/deploy",
            files={"pond": ("pond.zip", _zip_dir(_DEMO / name), "application/zip")},
            data={"name": info["name"], "version": info["version"], "type": info.get("type", "pond")},
            timeout=15.0,
        )
        assert r.status_code == 200, r.text


def _deploy_demo(url: str) -> None:
    _deploy(url, _PONDS)


def _pond_status(url: str, name: str) -> dict | None:
    r = httpx.get(f"{url}/api/status", timeout=5.0)
    assert r.status_code == 200 and "ponds" in r.text, f"/api/status answered {r.status_code}: {r.text[:500]}"
    return next((p for p in r.json()["ponds"] if p["name"] == name), None)


def _wait(predicate, timeout=45.0, interval=0.25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_refresh_runs_chain_end_to_end(runtime):
    url, root = runtime
    _deploy_demo(url)

    httpx.post(f"{url}/api/ponds/reports/refresh", timeout=5.0)

    # The whole chain runs and reports reaches a freshness (end_f).
    assert _wait(lambda: (_pond_status(url, "reports") or {}).get("end_f") is not None), \
        "reports never became fresh"

    # Every pond produced a run ledger recording a successful Pond Run.
    from duckstring.engine import pond as ledger
    for name in _PONDS:
        db_path = root / "ponds" / name / "m1" / "pond.db"
        assert db_path.exists(), f"no ledger for {name}"
        con = ledger.connect(db_path)
        assert ledger.read_pond_end_f(con) is not None, f"{name} recorded no completed run"
        con.close()

    # Coherent: under a Refresh the outlet and its source both reach a freshness.
    reports = _pond_status(url, "reports")
    sales = _pond_status(url, "sales")
    assert reports["end_f"] is not None and sales["end_f"] is not None


def _write_eligible_pond(root: Path) -> Path:
    """A Pond whose builder terminal is on the Flock's engine-equivalence whitelist: a join projecting
    BARE COLUMNS only. The demo's `priced` deliberately is not — its `CAST(round(qty * price, 2))` is
    exactly the arithmetic whose decimal result type engines disagree about, so the semantic gate
    (correctly) keeps it local. Dispatch needs something provably equivalent to exercise."""
    d = root / "flockable"
    (d / "src").mkdir(parents=True, exist_ok=True)
    (d / "pond.toml").write_text(
        '[pond]\nname = "flockable"\nversion = "1.0.0"\n\n'
        '[sources]\norders = "1.0.0"\ncatalog = "1.0.0"\n'
    )
    (d / "src" / "pond.py").write_text(
        "from duckstring import ripple\n\n\n"
        "@ripple\n"
        "def flat(pond):\n"
        "    (\n"
        '        pond.trickle("orders.order_line")\n'
        '        .join(pond.trickle("catalog.product"), on="product_id")\n'
        '        .select("s0.order_id, s0.product_id, s0.quantity, s1.unit_price")\n'
        '        .merge("flat_line", pk="order_id")\n'
        "    )\n"
    )
    return d


def _use_fake_flock(monkeypatch, **extra):
    """Point Ducks at the fake Flock engine (tests/flock_fake_engine.py). Ducks are spawned per run and
    inherit the current environment, so setting this before the run is enough; PYTHONPATH carries tests/
    into the subprocess so the module is importable there."""
    monkeypatch.setenv("DUCKSTRING_FLOCK_ENGINE", "flock_fake_engine:FakeFlockEngine")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parent))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def _metric(metrics: str, prefix: str) -> float | None:
    for line in metrics.splitlines():
        if line.startswith(prefix):
            return float(line.rsplit(" ", 1)[1])
    return None


@pytest.mark.parametrize("failing", ["none", "returns-none", "raises"])
def test_flock_dispatch_is_reported_not_silent(runtime, monkeypatch, failing):
    """The Flock's reporting surface, through real Duck subprocesses — the path that only a live cloud
    box could exercise before the engine seam opened.

    All three outcomes are indistinguishable without a report: a dispatch that SUCCEEDS should show as
    work that ran remotely; one that FAILS — whether the engine returns None per the protocol or breaks
    its contract and raises — still completes the run on local compute while quietly paying full local
    cost. The Duck ships the delta on each ripple event; the Catchment accumulates it onto /metrics and
    (for a failure) the pond's flock_error."""
    url, _root = runtime
    modes = {"returns-none": {"FAKE_FLOCK_FAIL": "1"}, "raises": {"FAKE_FLOCK_RAISE": "1"}}
    _use_fake_flock(monkeypatch, **modes.get(failing, {}))

    _deploy(url, ("orders", "catalog"))
    pond_dir = _write_eligible_pond(Path(_root) / "src")
    r = httpx.post(f"{url}/api/deploy",
                   files={"pond": ("pond.zip", _zip_dir(pond_dir), "application/zip")},
                   data={"name": "flockable", "version": "1.0.0", "type": "outlet"}, timeout=15.0)
    assert r.status_code == 200, r.text
    assert httpx.post(f"{url}/api/ponds/flockable/duck", json={"flock_mode": "always"},
                      timeout=10.0).status_code == 200

    httpx.post(f"{url}/api/ponds/flockable/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "flockable") or {}).get("end_f") is not None, timeout=90.0), \
        "the Pond never became fresh — a Flock dispatch (even a failing one) must still complete the run"

    priced = _pond_status(url, "flockable")
    metrics = httpx.get(f"{url}/metrics", timeout=5.0).text
    ok = _metric(metrics, 'duckstring_flock_dispatched_total{pond="flockable",major="1"}')
    bad = _metric(metrics, 'duckstring_flock_dispatch_failures_total{pond="flockable",major="1"}')
    if failing == "none":
        assert ok and ok >= 1, f"a successful dispatch must be counted; got:\n{metrics}"
        assert priced["flock_error"] is None
    else:
        assert bad and bad >= 1, f"the degrade must be counted; got:\n{metrics}"
        assert priced["flock_error"], "a failed dispatch must surface as flock_error, not silence"


def test_trickle_chain_runs_end_to_end(runtime):
    """The incremental-Trickle demo on real Duck subprocesses: a refresh on the revenue Outlet cascades
    up through the builder Pond to the append + merge inlets, every Pond runs, and the published layout
    carries the Trickle sidecar + a changelog for the merge lines."""
    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)

    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None), \
        "revenue never became fresh"

    # The append inlet published an order_line history (a per-run parts directory) + the mode/PK sidecar.
    orders_dir = root / "ponds" / "orders" / "m1" / "data"
    assert (orders_dir / "_trickle.json").exists()
    import json
    assert json.loads((orders_dir / "_trickle.json").read_text())["order_line"]["mode"] == "append"
    assert list((orders_dir / "order_line").glob("*.parquet")), "orders: no append history parts"

    # The merge lines are log-structured: their main is the __changelog parts directory (the base
    # `{table}.parquet` only appears once a checkpoint folds it, which this small run never reaches), and the
    # current state is reconstructed on read.
    import duckdb

    from duckstring.dataplane import ParquetDataPlane
    rcon = duckdb.connect()
    for name, table in (("catalog", "product"), ("priced", "priced_line"), ("revenue", "revenue_by_product")):
        data_dir = root / "ponds" / name / "m1" / "data"
        assert list((data_dir / f"{table}__changelog").glob("*.parquet")), f"{name}: no changelog parts"
        assert json.loads((data_dir / "_trickle.json").read_text())[table]["mode"] == "merge"
        # The reconstructed main is readable (non-empty current state) even without a checkpointed base.
        n = first_row(rcon.sql(f"SELECT count(*) FROM ({ParquetDataPlane().read_select(data_dir, table)})"))[0]
        assert n > 0, f"{name}: empty reconstructed main"


@pytest.mark.timeout(120)
def test_local_first_publish_persists_to_data_root(runtime, tmp_path_factory):
    """Local-first publish + async Persist (plans/persist.md phase 2), on real Duck subprocesses: with a
    data root attached, a chain still PUBLISHES to the local layout (the fast handoff — co-located Sinks
    and the viewer never wait on the durable mirror), and the Persist then mirrors every line's output to
    the data root and reports ``persisted_f``. This is the 'attached a bucket and everything got slow'
    fix: the durable copy is off the run's critical path."""
    import json

    url, root = runtime
    durable = tmp_path_factory.mktemp("durable_root")
    # Attach the data root BEFORE anything publishes (fresh catchment → no confirm needed).
    r = httpx.put(f"{url}/api/catchment/settings",
                  json={"data_root": str(durable), "mode": "empty"}, timeout=10.0)
    assert r.status_code == 200, r.text

    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None), \
        "revenue never became fresh"

    # 1. The publish is LOCAL — the catchment-root layout, exactly as with no cloud attached.
    for name in _TRICKLE_PONDS:
        assert (root / "ponds" / name / "m1" / "data" / "_trickle.json").exists(), \
            f"{name}: no local publish (local-first violated)"

    # 2. The async Persist mirrors each line to the data root and advances its persisted_f watermark.
    def _persisted(name):
        st = _pond_status(url, name) or {}
        return st.get("persisted_f") is not None
    for name in _TRICKLE_PONDS:
        assert _wait(lambda n=name: _persisted(n)), f"{name}: persisted_f never advanced"
        mirrored = durable / name / "m1" / "data" / "_trickle.json"
        assert mirrored.exists(), f"{name}: no durable mirror at the data root"
    # The mirrored layout is a readable flat publish (parts travel by name).
    sidecar = json.loads((durable / "orders" / "m1" / "data" / "_trickle.json").read_text())
    assert sidecar["order_line"]["mode"] == "append"
    assert list((durable / "orders" / "m1" / "data" / "order_line").glob("*.parquet")), \
        "orders: no mirrored history parts"

    # 3. The persist log exists per line (a separate item from the pond_run — plans/persist.md).
    import sqlite3
    db = sqlite3.connect(root / "duck.db")
    try:
        n = first_row(db.execute("SELECT count(*) FROM pond_persist WHERE status = 'success'"))[0]
        assert n >= len(_TRICKLE_PONDS), f"expected a persist row per line, got {n}"
    finally:
        db.close()

    # 4. The data viewer reads (local-first) still work with the root attached.
    r = httpx.post(f"{url}/api/query/count", json={"pond": "orders", "table": "order_line"}, timeout=10.0)
    assert r.status_code == 200, r.text
    assert r.json()["count"] > 0

    # 5. The Persist surfaces in RUN HISTORY as its own log item on the run it covered — status +
    #    wall-clock timings (the run itself closed at local publish; the mirror landed after).
    runs = httpx.get(f"{url}/api/runs?pond=orders", timeout=10.0).json()["runs"]
    persisted = [x for x in runs if x.get("persist")]
    assert persisted, "no run carries its persist outcome in /api/runs"
    p = persisted[0]["persist"]
    assert p["status"] == "success" and p["started_at"] and p["finished_at"], p


@pytest.mark.timeout(120)
def test_named_pool_runs_co_resident_ducks(runtime, tmp_path_factory):
    """Phase 5 offline e2e (plans/pool-agent.md): a named Pool with provider 'local' is ONE shared
    machine — a real Pool-agent subprocess with its OWN root — hosting every targeted Pond's Duck as a
    co-resident child. The whole chain runs on the Pool (publishes land under the AGENT'S root, not the
    Catchment's — the shared-filesystem handoff), the engine models the shared Pool identity, and each
    line async-persists to the durable plane, which is where the Catchment (a different Pool) reads it.
    This exercises every seam of the agent protocol except the ~30 lines that start a Fargate/EC2
    machine — the real-AWS gate run's job."""
    url, root = runtime
    durable = tmp_path_factory.mktemp("pool_durable")
    r = httpx.put(f"{url}/api/catchment/settings",
                  json={"data_root": str(durable), "mode": "empty"}, timeout=10.0)
    assert r.status_code == 200, r.text
    r = httpx.post(f"{url}/api/catchment/duck-pools",
                   json={"name": "devpool", "provider": "local"}, timeout=10.0)
    assert r.status_code == 200, r.text

    _deploy_demo(url)
    for name in _PONDS:
        r = httpx.post(f"{url}/api/ponds/{name}/duck", json={"duck_target": "devpool"}, timeout=10.0)
        assert r.status_code == 200, r.text

    # The engine models every Pond on the SHARED Pool identity (same-Pool end_f gating between them).
    for p in httpx.get(f"{url}/api/status", timeout=5.0).json()["ponds"]:
        assert p["pool"] == "pool:devpool", f"{p['name']} not on the shared Pool: {p['pool']}"

    httpx.post(f"{url}/api/ponds/reports/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "reports") or {}).get("end_f") is not None, timeout=90.0), \
        "the chain never completed on the Pool"

    agent_root = root / "pools" / "devpool"
    for name in _PONDS:
        # Published on the POOL's filesystem (the co-resident handoff), not the Catchment's.
        assert (agent_root / "ponds" / name / "m1" / "data" / "_trickle.json").exists(), \
            f"{name}: no publish under the Pool agent's root"
        assert not (root / "ponds" / name / "m1" / "data" / "_trickle.json").exists(), \
            f"{name}: published under the Catchment root — it did not run on the Pool"
    # Each line persists to the durable plane (a Pool Duck is async_persist, like a Catchment-Pool one).
    for name in _PONDS:
        assert _wait(lambda n=name: (_pond_status(url, n) or {}).get("persisted_f") is not None,
                     timeout=45.0), f"{name}: persisted_f never advanced"
        assert (durable / name / "m1" / "data" / "_trickle.json").exists(), \
            f"{name}: no durable mirror"
    # The Catchment (a different Pool) reads the output from the durable plane.
    r = httpx.post(f"{url}/api/query/count", json={"pond": "reports", "table": "daily_summary"}, timeout=10.0)
    if r.status_code != 200:  # table name differs per demo — fall back to the table list
        tables = httpx.get(f"{url}/api/ponds/reports/tables", timeout=10.0).json()["tables"]
        assert tables, "reports published no readable tables to the durable plane"


_TPCDS_PONDS = ("tpcds_sales", "tpcds_items", "tpcds_stores", "tpcds_priced",
                "tpcds_category_revenue", "tpcds_store_revenue")
_GHARCHIVE_PONDS = ("gh_events", "gh_actors", "gh_pushes", "gh_repo_activity", "gh_stars", "gh_trending")
_GHARCHIVE_FIXTURES = Path(__file__).parent / "fixtures" / "gharchive"


@pytest.mark.timeout(120)
def test_tpcds_demo_chain_runs_end_to_end(runtime, monkeypatch):
    """The TPC-DS real-data demo on real Duck subprocesses: two independent Outlets off one builder, over a
    dsdgen-generated (offline, deterministic) fact + dimensions, shrunk to a tiny scale factor. A second
    refresh exercises the emulated-stream batch-append + price-drift path (not just bootstrap)."""
    url, root = runtime
    monkeypatch.setenv("DUCKSTRING_TPCDS_SF", "0.01")  # inherited by the Duck subprocesses
    monkeypatch.setenv("DUCKSTRING_TPCDS_BATCH", "1000")
    monkeypatch.setenv("DUCKSTRING_TPCDS_PRICE_CHANGES", "10")
    _deploy(url, _TPCDS_PONDS)

    for outlet in ("tpcds_category_revenue", "tpcds_store_revenue"):
        httpx.post(f"{url}/api/ponds/{outlet}/refresh", timeout=5.0)
    assert _wait(lambda: all((_pond_status(url, o) or {}).get("end_f") is not None
                             for o in ("tpcds_category_revenue", "tpcds_store_revenue"))), \
        "TPC-DS Outlets never became fresh"
    assert not any((_pond_status(url, n) or {}).get("is_failed") for n in _TPCDS_PONDS), \
        "a TPC-DS Pond failed"

    import json

    # The append fact published a history + sidecar; the builder + Outlets are merge lines.
    sales_dir = root / "ponds" / "tpcds_sales" / "m1" / "data"
    assert json.loads((sales_dir / "_trickle.json").read_text())["store_sale"]["mode"] == "append"
    for name, table in (("tpcds_priced", "priced_sale"),
                        ("tpcds_category_revenue", "revenue_by_category")):
        data_dir = root / "ponds" / name / "m1" / "data"
        assert json.loads((data_dir / "_trickle.json").read_text())[table]["mode"] == "merge"

    # Second refresh: the emulated stream appends a new batch and re-prices; the chain advances, not fails.
    prev = _pond_status(url, "tpcds_category_revenue")["end_f"]
    time.sleep(1.0)
    httpx.post(f"{url}/api/ponds/tpcds_category_revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "tpcds_category_revenue") or {}).get("end_f") not in (None, prev)), \
        "TPC-DS second run never advanced"
    assert not (_pond_status(url, "tpcds_sales") or {}).get("is_failed"), "TPC-DS batch append failed"


@pytest.mark.timeout(120)
def test_gharchive_demo_chain_runs_end_to_end(runtime, monkeypatch):
    """The GHArchive real-data demo on real Duck subprocesses, over committed fixture hours (no network):
    one Inlet feeding two entirely separate paths (pushes⋈actors→repo_activity, stars→trending). BACKFILL
    loads both fixture hours; a second refresh round exercises the hold-on-gap ingest (the next hour isn't
    published, so the Inlet holds and the chain passes — it must not fail)."""
    url, root = runtime
    monkeypatch.setenv("DUCKSTRING_GHARCHIVE_BASE", str(_GHARCHIVE_FIXTURES))  # offline fixtures
    monkeypatch.setenv("DUCKSTRING_GHARCHIVE_START", "2024-01-15-0")
    monkeypatch.setenv("DUCKSTRING_GHARCHIVE_BACKFILL", "2")  # both committed fixture hours
    _deploy(url, _GHARCHIVE_PONDS)

    outlets = ("gh_repo_activity", "gh_trending")
    for outlet in outlets:
        httpx.post(f"{url}/api/ponds/{outlet}/refresh", timeout=5.0)
    assert _wait(lambda: all((_pond_status(url, o) or {}).get("end_f") is not None for o in outlets)), \
        "GHArchive Outlets never became fresh"
    assert not any((_pond_status(url, n) or {}).get("is_failed") for n in _GHARCHIVE_PONDS), \
        "a GHArchive Pond failed"

    import json

    import duckdb

    from duckstring.dataplane import ParquetDataPlane

    # The Inlet is an append Trickle; both separate paths produced non-empty output.
    events_dir = root / "ponds" / "gh_events" / "m1" / "data"
    assert json.loads((events_dir / "_trickle.json").read_text())["gh_event"]["mode"] == "append"
    rcon = duckdb.connect()
    for name, table in (("gh_events", "gh_event"), ("gh_pushes", "push"),
                        ("gh_repo_activity", "repo_activity"),
                        ("gh_stars", "star"), ("gh_trending", "trending")):
        data_dir = root / "ponds" / name / "m1" / "data"
        n = first_row(rcon.sql(
            f"SELECT count(*) FROM ({ParquetDataPlane().read_select(data_dir, table)})"
        ))[0]
        assert n > 0, f"{name}: empty output"

    # Second refresh round: the next hour isn't published, so the Inlet holds on the gap — the chain runs to
    # freshness as a pass (no new data), and crucially nothing fails.
    prev = _pond_status(url, "gh_repo_activity")["end_f"]
    time.sleep(1.0)
    for outlet in outlets:
        httpx.post(f"{url}/api/ponds/{outlet}/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "gh_repo_activity") or {}).get("end_f") not in (None, prev)), \
        "GHArchive second run never advanced"
    assert not any((_pond_status(url, n) or {}).get("is_failed") for n in _GHARCHIVE_PONDS), \
        "a GHArchive Pond failed on the second run (hold-on-gap)"


_DBT_PONDS = ("shop_orders", "shop_analytics")


@pytest.mark.timeout(120)
def test_dbt_mode_pond_chain_runs_end_to_end(runtime, monkeypatch):
    """A dbt-mode Pond (plans/dbt.md) on real Duck subprocesses: a dbt project deploys as a Pond, each
    model a Ripple. Proves the whole seam — deploy parses the manifest into ripple rows + ref-chain edges,
    a plain @ripple Source feeds it, and the Duck runs each model via dbt against its own registry (after
    materialising the cross-Pond source), publishing the model tables."""
    pytest.importorskip("dbt.cli.main")  # the dbt extra (duckstring[dbt])
    url, root = runtime
    monkeypatch.setenv("DUCKSTRING_DBT_DEMO_SALES", "500")
    _deploy(url, _DBT_PONDS)

    # Deploy translated the dbt models into ripples + the ref() DAG into ripple edges.
    sa = _pond_status(url, "shop_analytics")
    assert {r["name"] for r in sa["ripples"]} == {"orders_clean", "revenue_by_product", "top_products"}
    assert ["orders_clean", "revenue_by_product"] in sa["ripple_edges"]
    assert ["revenue_by_product", "top_products"] in sa["ripple_edges"]

    httpx.post(f"{url}/api/ponds/shop_analytics/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "shop_analytics") or {}).get("end_f") is not None), \
        "shop_analytics never became fresh"
    assert not any((_pond_status(url, n) or {}).get("is_failed") for n in _DBT_PONDS), "a dbt-mode Pond failed"

    import duckdb

    from duckstring.dataplane import ParquetDataPlane

    # Each dbt model published a base table; the source materialisation didn't leak into the output.
    rcon = duckdb.connect()
    for table in ("orders_clean", "revenue_by_product", "top_products"):
        data_dir = root / "ponds" / "shop_analytics" / "m1" / "data"
        n = first_row(rcon.sql(f"SELECT count(*) FROM ({ParquetDataPlane().read_select(data_dir, table)})"))[0]
        assert n > 0, f"dbt model {table}: empty output"

    # A second refresh re-runs the models against the refreshed source without failing.
    prev = _pond_status(url, "shop_analytics")["end_f"]
    time.sleep(1.0)
    httpx.post(f"{url}/api/ponds/shop_analytics/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "shop_analytics") or {}).get("end_f") not in (None, prev)), \
        "dbt-mode second run never advanced"
    assert not any((_pond_status(url, n) or {}).get("is_failed") for n in _DBT_PONDS), \
        "a dbt-mode Pond failed on the second run"


def test_delete_table_removes_now_and_rebuilds_on_next_run(runtime):
    """`delete-table` removes a table (data + registry state) **immediately** — no run, no freshness
    change — and it reappears only when the Pond next genuinely runs, rebuilt whole by the builder's
    absent⇒comprehensive trigger (plans/deletes.md)."""
    import duckdb

    from duckstring.dataplane import ParquetDataPlane

    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)
    time.sleep(1.0)  # let the chain settle to idle

    data_dir = root / "ponds" / "priced" / "m1" / "data"

    def state_count():
        con = duckdb.connect()
        try:
            sql = ParquetDataPlane().read_select(data_dir, "priced_line")
            return first_row(con.sql(f"SELECT count(*) FROM ({sql})"))[0]
        except Exception:
            return None  # not published (removed)
        finally:
            con.close()

    def run_count():
        return len(httpx.get(f"{url}/api/runs", params={"pond": "priced", "limit": 1000}, timeout=5.0).json()["runs"])

    n_before = state_count()
    assert n_before and n_before > 0
    end_f_before = (_pond_status(url, "priced") or {}).get("end_f")
    runs_before = run_count()

    # Delete → gone at once. No run, no freshness bump.
    r = httpx.request("DELETE", f"{url}/api/ponds/priced/tables/priced_line", timeout=10.0)
    assert r.status_code == 200, r.text
    assert state_count() is None, "priced_line was not removed"
    time.sleep(2.0)  # give any (erroneous) run a chance to appear
    assert state_count() is None, "priced_line came back with no genuine run (a rebuild was forced)"
    assert (_pond_status(url, "priced") or {}).get("end_f") == end_f_before, "freshness advanced on a delete"
    assert run_count() == runs_before, "a Pond Run was logged for a delete"

    # A genuine new run (fresh refresh) rebuilds it whole via the absence trigger. The source has grown a
    # batch since, so it comes back at the *current* full state (≥ the old count), not just a delta.
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (state_count() or 0) >= n_before, timeout=45.0), \
        f"priced_line did not rebuild on the next run (count now {state_count()}, was {n_before})"
    time.sleep(1.0)

    # Deleting the *changelog* companion resolves to the base table — the whole merge collection goes,
    # never a changelog stranded from its main.
    assert (root / "ponds" / "priced" / "m1" / "data" / "priced_line__changelog").exists()
    r = httpx.request("DELETE", f"{url}/api/ponds/priced/tables/priced_line__changelog", timeout=10.0)
    assert r.status_code == 200, r.text
    assert state_count() is None, "deleting the changelog left the main"
    assert not (root / "ponds" / "priced" / "m1" / "data" / "priced_line__changelog").exists()


def test_missing_source_asset_blocks_downstream_with_reason(runtime):
    """A downstream that reads a deleted Source table parks **blocked-with-a-reason** — not failed, no
    retry-budget burn (plans/reset.md Mechanism 2) — and recovers when the Source republishes."""
    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)
    time.sleep(1.0)

    # Delete catalog.product — priced reads it. Then force priced to hit the (now missing) read.
    r = httpx.request("DELETE", f"{url}/api/ponds/catalog/tables/product", timeout=10.0)
    assert r.status_code == 200, r.text
    httpx.post(f"{url}/api/ponds/priced/force", timeout=5.0)

    def priced():
        return _pond_status(url, "priced") or {}

    assert _wait(lambda: priced().get("is_blocked") and priced().get("blocked_reason"), timeout=30.0), \
        f"priced never blocked (status={priced()})"
    st = priced()
    assert "catalog.product" in st["blocked_reason"]
    assert st["is_failed"] is False, "a missing Source asset must not fail the Pond"
    assert st["failures"] == 0, "a missing Source asset must not burn the retry budget"

    # Recover: rebuild catalog.product at a fresh freshness → priced re-reads clean → unblocks.
    httpx.post(f"{url}/api/ponds/catalog/refresh", timeout=5.0)
    assert _wait(lambda: not priced().get("is_blocked") and not priced().get("blocked_reason"), timeout=30.0), \
        f"priced never recovered (status={priced()})"


def test_reset_pond_scrubs_and_rebuilds(runtime):
    """`reset {pond}` scrubs a Pond's registry, published data, and ledger and rewinds its freshness —
    keeping code + config + demand — and it rebuilds from scratch when next demanded (plans/reset.md).
    Lazy: nothing runs until re-triggered; the Pond survives (identity/config intact)."""
    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)
    time.sleep(1.0)

    line = root / "ponds" / "catalog" / "m1"
    assert (line / "registry.duckdb").exists() and (line / "data").exists()
    assert (_pond_status(url, "catalog") or {}).get("has_tables") is True

    r = httpx.post(f"{url}/api/ponds/catalog/reset", timeout=15.0)
    assert r.status_code == 200, r.text
    assert not (line / "registry.duckdb").exists(), "registry not scrubbed"
    assert not (line / "data").exists(), "published data not scrubbed"
    st = _pond_status(url, "catalog") or {}
    assert st.get("has_tables") is False and st.get("end_f") is None, f"freshness not rewound ({st})"
    assert st.get("version"), "the Pond (identity/config) must survive a reset"

    # Lazy: it rebuilds from scratch on the next genuine demand.
    httpx.post(f"{url}/api/ponds/catalog/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "catalog") or {}).get("has_tables") is True, timeout=30.0), \
        "catalog did not rebuild after reset + refresh"


def test_reset_catchment_scrubs_all_keeps_artifacts(runtime):
    """`catchment reset` scrubs every line's registry/data/ledger and rewinds all freshness — keeping the
    deployed artifacts + config — and the whole chain rebuilds from the Inlets down (plans/reset.md)."""
    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)
    time.sleep(1.0)
    assert all((root / "ponds" / p / "m1" / "registry.duckdb").exists() for p in _TRICKLE_PONDS)

    r = httpx.post(f"{url}/api/catchment/reset", timeout=30.0)
    assert r.status_code == 200, r.text
    assert r.json()["ponds"] == len(_TRICKLE_PONDS)
    for p in _TRICKLE_PONDS:
        assert not (root / "ponds" / p / "m1").exists(), f"{p} runtime not scrubbed"
        # The deployed artifact ({name}/{version}/) survives.
        assert any(d.is_dir() and d.name[0].isdigit() for d in (root / "ponds" / p).iterdir()), \
            f"{p} artifact was removed"
        assert (_pond_status(url, p) or {}).get("has_tables") is False

    # The whole chain rebuilds from scratch on the next demand.
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None
                 and (_pond_status(url, "priced") or {}).get("has_tables") is True, timeout=45.0), \
        "chain did not rebuild after catchment reset"


def test_reset_pond_rejects_while_running(runtime):
    """A reset requires the Pond idle (409 while a Run is in flight)."""
    url, _ = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/orders/refreshes", json={"continuous": True}, timeout=5.0)  # keeps it busy
    # Catch it mid-run; if we miss the window the Refresh will re-run it, so retry a few times.
    saw_409 = False
    for _ in range(40):
        r = httpx.post(f"{url}/api/ponds/orders/reset", timeout=5.0)
        if r.status_code == 409:
            saw_409 = True
            break
        time.sleep(0.05)
    httpx.post(f"{url}/api/ponds/orders/refreshes/Continuous/remove", timeout=5.0)  # drop the Refresh
    assert saw_409, "reset was allowed mid-run (should 409)"


def test_remove_pond_retires_line(runtime):
    """`pond remove` (a name@major line): scrub its runtime, delete its live selection + its own Spout +
    its name@major alert channel, keep its deployment record + run history, and leave downstream pinning it
    blocked-on-missing-source. A catchment-wide alert survives. See plans/remove-pond.md."""
    import sqlite3

    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)
    time.sleep(1.0)  # settle to idle (a refresh is one-shot → no standing demand)

    # Attach a Spout + a scoped alert + a catchment-wide alert to catalog.
    sp = httpx.post(f"{url}/api/ponds/catalog/spouts", json={
        "destination": f"file://{root}/out", "table": "product", "mode": "auto"}, timeout=5.0).json()
    spout_name = f"catalog#{sp['name']}"       # the Spout's pond name (as it appears in status)
    spout_key = f"{spout_name}@1"              # its pond key (as returned in spouts_removed)
    httpx.post(f"{url}/api/alerts", json={"name": "cat-line", "destination": "https://x/a", "scope": "catalog@1"}, timeout=5.0)
    httpx.post(f"{url}/api/alerts", json={"name": "wide", "destination": "https://x/w", "scope": None}, timeout=5.0)

    def catalog_runs():
        db = sqlite3.connect(root / "duck.db")
        try:
            return first_row(db.execute(
                "SELECT count(*) FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
                "JOIN pond_name pn ON pn.id = pv.pond_name_id WHERE pn.name = 'catalog'"))[0]
        finally:
            db.close()

    runs_before = catalog_runs()
    assert runs_before > 0 and (root / "ponds" / "catalog" / "m1").exists()

    r = httpx.request("DELETE", f"{url}/api/ponds/catalog", params={"major": 1}, timeout=15.0)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"] == "catalog@1"
    assert body["now_blocked"] == ["priced"] and spout_key in body["spouts_removed"]

    # Gone from the live system + its runtime scrubbed; the deployed artifact + run history survive.
    assert _pond_status(url, "catalog") is None
    assert not (root / "ponds" / "catalog" / "m1").exists()
    assert any(d.is_dir() and d.name[0].isdigit() for d in (root / "ponds" / "catalog").iterdir()), "artifact removed"
    assert catalog_runs() == runs_before, "run history was not kept"
    # Its Spout went with it; the scoped alert went, the catchment-wide one survived.
    assert all(p["name"] != spout_name for p in httpx.get(f"{url}/api/status", timeout=5.0).json()["ponds"])
    alert_names = {c["name"] for c in httpx.get(f"{url}/api/alerts", timeout=5.0).json()["channels"]}
    assert "cat-line" not in alert_names and "wide" in alert_names
    # Downstream that pinned catalog@1 blocks on the missing Source.
    assert _wait(lambda: (_pond_status(url, "priced") or {}).get("is_blocked") is True, timeout=10.0)


def test_remove_pond_wipe_purges_history(runtime):
    """`pond remove --wipe` (name@major): the retire, PLUS purge the deployment record + run history +
    {version}/ artifacts and drop the now-orphaned pond_name — as if never deployed. Targets revenue (a
    terminal outlet, so nothing sources it → its pond_name is deletable). See plans/remove-pond.md."""
    import sqlite3

    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)
    time.sleep(1.0)  # settle to idle

    def counts():
        db = sqlite3.connect(root / "duck.db")
        try:
            runs = first_row(db.execute(
                "SELECT count(*) FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
                "JOIN pond_name pn ON pn.id = pv.pond_name_id WHERE pn.name = 'revenue'"))[0]
            versions = first_row(db.execute(
                "SELECT count(*) FROM pond_version pv JOIN pond_name pn ON pn.id = pv.pond_name_id "
                "WHERE pn.name = 'revenue'"))[0]
            names = first_row(db.execute("SELECT count(*) FROM pond_name WHERE name = 'revenue'"))[0]
            return runs, versions, names
        finally:
            db.close()

    runs_before, versions_before, _ = counts()
    assert runs_before > 0 and versions_before > 0 and (root / "ponds" / "revenue").exists()

    r = httpx.request("DELETE", f"{url}/api/ponds/revenue", params={"major": 1, "wipe": "true"}, timeout=15.0)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"] == "revenue@1" and body["wiped"] is True

    # Gone from the live system AND its record purged: history, versions, pond_name, and the on-disk tree.
    assert _pond_status(url, "revenue") is None
    assert counts() == (0, 0, 0), "history / versions / pond_name were not purged"
    assert not (root / "ponds" / "revenue").exists(), "artifact tree was not removed"


def test_remove_pond_rejects_with_demand(runtime):
    """Remove requires the line idle + demand-free — a standing Refresh is demand, so remove 409s until it's
    cleared (sleep)."""
    url, _ = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/catalog/refreshes", json={"continuous": True}, timeout=5.0)  # demand
    time.sleep(0.5)
    r = httpx.request("DELETE", f"{url}/api/ponds/catalog", params={"major": 1}, timeout=5.0)
    assert r.status_code == 409, r.text
    httpx.post(f"{url}/api/ponds/catalog/sleep", timeout=5.0)  # clears demand + the standing trigger
    time.sleep(0.5)
    r = httpx.request("DELETE", f"{url}/api/ponds/catalog", params={"major": 1}, timeout=15.0)
    assert r.status_code == 200, r.text


def test_refresh_flag_rebuilds_and_bumps_floor(runtime):
    """`control rebuild` is lazy: it flags the Pond (rebuild_pending) but runs nothing. The next run is a
    cold wipe-and-rebuild that raises the published changelog floor, so downstream coverage-misses."""
    import json

    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)

    sidecar = root / "ponds" / "catalog" / "m1" / "data" / "_trickle.json"
    floor1 = json.loads(sidecar.read_text())["product"]["floor"]

    # Flag catalog for refresh — lazy: it shows pending, but nothing runs.
    httpx.post(f"{url}/api/ponds/catalog/rebuild", timeout=5.0)
    assert (_pond_status(url, "catalog") or {}).get("rebuild_pending") is True
    assert json.loads(sidecar.read_text())["product"]["floor"] == floor1  # unchanged — no run yet

    # A new refresh runs the chain at a fresh epoch → catalog refreshes (wipe + rebuild), floor bumps,
    # and the pending flag is consumed.
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: json.loads(sidecar.read_text())["product"]["floor"] > floor1), \
        "catalog's floor never advanced after the refresh run"
    assert (_pond_status(url, "catalog") or {}).get("rebuild_pending") is False


@pytest.mark.skip(reason="flaky under load (real-Duck repair timing, ~1-in-3) — revisit; unrelated to trickle")
def test_repair_chain_rebuilds_downstream_in_order(runtime):
    """`/api/repair` with downstream rebuilds a connected scope now, in topological order — each Pond
    wiped and rebuilt once its in-scope parents finish. Every scope Pond's floor advances."""
    import json

    url, root = runtime
    _deploy(url, _TRICKLE_PONDS)
    httpx.post(f"{url}/api/ponds/revenue/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("end_f") is not None)

    def floor(name, table):
        return json.loads((root / "ponds" / name / "m1" / "data" / "_trickle.json").read_text())[table]["floor"]

    def changelog_rows(name, table):
        import duckdb
        pq = root / "ponds" / name / "m1" / "data" / f"{table}__changelog.parquet"
        return first_row(duckdb.connect().execute(f"SELECT count(*) FROM read_parquet('{pq}')"))[0]

    catalog_floor_before = floor("catalog", "product")

    r = httpx.post(f"{url}/api/repair", json={"ponds": [{"name": "catalog"}], "downstream": True}, timeout=5.0)
    assert r.status_code == 200
    assert set(r.json()["scope"]) == {"catalog@1", "priced@1", "revenue@1"}  # orders is a Source, not downstream
    assert r.json()["scope"][0] == "catalog@1" and r.json()["scope"][-1] == "revenue@1"  # topological

    # The inlet (catalog) refreshes at *now*, so its floor advances; the whole scope is rebuilt cold, which
    # for a merge Trickle means an empty changelog (a bootstrap). (priced/revenue's *floor* stays pinned to
    # the un-refreshed `orders` source — repair rebuilds the data, freshness only moves where it genuinely
    # advances; that's expected.)
    assert _wait(lambda: floor("catalog", "product") > catalog_floor_before), "catalog never rebuilt"
    assert _wait(lambda: (_pond_status(url, "revenue") or {}).get("status") != "repairing"), "repair never finished"
    for n, t in (("catalog", "product"), ("priced", "priced_line"), ("revenue", "revenue_by_product")):
        assert changelog_rows(n, t) == 0, f"{n} was not rebuilt cold (changelog not empty)"


def test_continuous_refresh_then_remove(runtime):
    url, root = runtime
    _deploy_demo(url)

    httpx.post(f"{url}/api/ponds/reports/refreshes", json={"continuous": True}, timeout=5.0)

    # A continuous Refresh keeps producing runs: reports completes several times.
    rep_db = root / "ponds" / "reports" / "m1" / "pond.db"
    from duckstring.engine import pond as ledger

    def completed_runs() -> int:
        if not rep_db.exists():
            return 0
        con = ledger.connect(rep_db)
        n = first_row(con.execute("SELECT COUNT(*) FROM pond_run WHERE status = 'success'"))[0]
        con.close()
        return n

    assert _wait(lambda: completed_runs() >= 2), "the Refresh did not produce repeated runs"

    # Removing the standing Refresh halts it; in-flight runs drain, then it stabilises.
    httpx.post(f"{url}/api/ponds/reports/refreshes/Continuous/remove", timeout=5.0)
    time.sleep(2.0)
    settled = completed_runs()
    time.sleep(2.0)
    assert completed_runs() == settled


def test_a_tap_keeps_reports_fresh_while_an_app_queries_it(runtime):
    """An app querying ``reports`` through a Tap (plans/taps.md), with the Python client and the Tap's key: its
    first query sends the pipeline a Refresh, the app watches the freshness route until the data lands, and the
    Tap's later queries ride on that freshness."""
    from duckstring import Catchment

    url, root = runtime
    _deploy_demo(url)
    resp = httpx.post(f"{url}/api/ponds/reports/taps", json={"name": "dashboard", "fresh_within_ms": 3_600_000},
                      timeout=5.0)
    assert resp.status_code == 200, resp.text
    app = Catchment(url, api_key=resp.json()["key"])

    assert app.freshness()["freshness"] is None  # asking how fresh the data is sends nothing
    assert first_row(app.query("SELECT 1 AS x")) == (1,)  # answered at once; the pipeline starts
    assert _wait(lambda: (lambda f: f["freshness"] is not None and not f["refreshing"])(app.freshness())), \
        "reports never became fresh"
    fr = app.freshness()
    assert list(fr["tables"]) == ["monthly_summary"] and fr["changed"] == fr["freshness"]
    assert app.tables() == ["monthly_summary"]
    assert first_row(app.query("SELECT count(*) AS n FROM monthly_summary"))[0] > 0
    reports = _pond_status(url, "reports")
    assert reports["taps"][0]["refresh_count"] == 1

    for _ in range(3):  # fresh within the hour: answered from what is published, with no new Run
        app.get("monthly_summary")
    time.sleep(0.5)
    assert _pond_status(url, "reports")["runs_completed"] == reports["runs_completed"]


def test_overwrite_versions_are_trimmed_once_the_chain_goes_idle(runtime, monkeypatch):
    """Versioned overwrite tables on real Ducks (plans/versioned-overwrite.md): a continuous Refresh publishes a new
    version per run, each publish prunes to its job's retain_from, and once the chain is idle the reap's
    shutdown job trims every table down to its newest version."""
    from duckstring.catchment import driver as driver_mod

    url, root = runtime
    monkeypatch.setattr(driver_mod, "_REAP_GRACE", timedelta(seconds=1))
    _deploy_demo(url)
    httpx.post(f"{url}/api/ponds/reports/refreshes", json={"continuous": True}, timeout=5.0)
    rep_db = root / "ponds" / "reports" / "m1" / "pond.db"
    from duckstring.engine import pond as ledger

    def completed_runs() -> int:
        if not rep_db.exists():
            return 0
        con = ledger.connect(rep_db)
        n = first_row(con.execute("SELECT COUNT(*) FROM pond_run WHERE status = 'success'"))[0]
        con.close()
        return n

    assert _wait(lambda: completed_runs() >= 3), "the Refresh did not produce repeated runs"
    httpx.post(f"{url}/api/ponds/reports/refreshes/Continuous/remove", timeout=5.0)

    def version_counts() -> dict[str, int]:
        return {str(d.relative_to(root)): len(list(d.glob("*.parquet")))
                for d in (root / "ponds").glob("*/m1/data/*__v")}

    assert _wait(lambda: version_counts() and all(n == 1 for n in version_counts().values()), timeout=60.0), \
        f"idle Ducks left superseded versions: {version_counts()}"


def test_sql_demo_chain_runs_end_to_end(runtime):
    """SQL Ripples deployed to real Ducks: discovery checks the declarations, the Duck runs each query with
    its Sources pinned and the static table read from the deployed code, and reports reads sales'
    SQL-written output."""
    url, root = runtime
    _deploy(url, ["transactions", "products", "sql_sales", "sql_reports"])
    httpx.post(f"{url}/api/ponds/reports/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "reports") or {}).get("end_f") is not None), \
        f"reports never became fresh: {_pond_status(url, 'sales')}"
    rows = httpx.post(f"{url}/api/query", json={"pond": "sales", "sql":
                      "SELECT count(*) AS n, count(DISTINCT price_tier) AS tiers FROM sale_line"},
                      timeout=10.0).json()
    assert rows[0]["n"] > 0 and rows[0]["tiers"] >= 1
    summary = httpx.post(f"{url}/api/query", json={"pond": "reports", "sql":
                         "SELECT count(*) AS n FROM monthly_summary"}, timeout=10.0).json()
    assert summary[0]["n"] > 0


def test_a_sql_ripple_reading_an_undeclared_table_is_refused_at_deploy(runtime, tmp_path):
    url, _root = runtime
    d = tmp_path / "bad"
    (d / "sql").mkdir(parents=True)
    (d / "pond.toml").write_text('[pond]\nname = "bad"\nversion = "1.0.0"\n\n'
                                 '[ripples.a]\nsql = "sql/a.sql"\n\n[ripples.b]\nsql = "sql/b.sql"\n')
    (d / "sql" / "a.sql").write_text("SELECT 1 AS x")
    (d / "sql" / "b.sql").write_text("SELECT * FROM a")  # a isn't among b's parents
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip_dir(d), "application/zip")},
                   data={"name": "bad", "version": "1.0.0", "type": "pond"}, timeout=15.0)
    assert r.status_code == 422, r.text
    assert "isn't among its parents" in r.text


_CHANGE_PONDS = {
    "feed": ("inlet", None, """
        import json
        from duckstring import ripple

        @ripple
        def load(pond):
            control = json.loads(open({control!r}).read())
            for t in ("a", "b"):
                pond.write_table(t, pond.con.sql(f"SELECT {{int(control[t])}} AS v"), if_changed=True)

        @ripple(parents=[load])
        def done(pond):
            if not pond.changed():
                pond.skip()
    """),
    "mid": ("pond", "feed", """
        from duckstring import ripple

        def _copy(pond, t):
            if not pond.changed(f"feed.{{t}}"):
                return  # this Ripple's output stays as it was
            pond.read_table(f"feed.{{t}}")
            pond.write_table(f"{{t}}_copy", pond.con.sql(f"SELECT v, '{{pond.f.isoformat()}}' AS at FROM {{t}}"))

        @ripple
        def use_a(pond):
            _copy(pond, "a")

        @ripple
        def use_b(pond):
            _copy(pond, "b")

        @ripple(parents=[use_a, use_b])
        def done(pond):
            if not pond.changed():
                pond.skip()
    """),
    "out": ("outlet", "mid", """
        from duckstring import ripple

        @ripple
        def report(pond):
            pond.write_table("report", pond.read_table("mid.b_copy"))
    """),
}


def test_per_object_change_skips_work_and_downstream_ponds(runtime, tmp_path):
    """plans/change-detection.md end to end on real Ducks: an Inlet holds the table that didn't change, a
    Sink Ripple returns early for it and recomputes the other, and once nothing changes the Inlet's terminal
    ``pond.skip()`` makes the next Pond pass in the engine, with no Duck."""
    import json
    import textwrap

    import duckdb

    from duckstring.dataplane import ParquetDataPlane
    from duckstring.engine import pond as ledger
    from duckstring.trickle.io import load_sidecar

    url, root = runtime
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"a": 1, "b": 1}))
    for name, (kind, source, code) in _CHANGE_PONDS.items():
        d = tmp_path / name
        (d / "src").mkdir(parents=True)
        toml = f'[pond]\nname = "{name}"\nversion = "1.0.0"\ntype = "{kind}"\n'
        if source:
            toml += f'\n[sources]\n{source} = "1.0.0"\n'
        (d / "pond.toml").write_text(toml)
        (d / "src" / "pond.py").write_text(textwrap.dedent(code.format(control=str(control))))
        r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip_dir(d), "application/zip")},
                       data={"name": name, "version": "1.0.0", "type": kind}, timeout=15.0)
        assert r.status_code == 200, r.text

    def runs(name) -> int:  # Pond Runs a Duck completed (an engine pass never reaches the ledger)
        db = root / "ponds" / name / "m1" / "pond.db"
        if not db.exists():
            return 0
        con = ledger.connect(db)
        n = first_row(con.execute("SELECT COUNT(*) FROM pond_run WHERE status = 'success'"))[0]
        con.close()
        return n

    def data(name):
        return root / "ponds" / name / "m1" / "data"

    def rows(name, table):
        return duckdb.sql(ParquetDataPlane().read_select(data(name), table)).fetchall()

    def refresh_and_settle():
        before = (_pond_status(url, "out") or {}).get("end_f")
        httpx.post(f"{url}/api/ponds/out/refresh", timeout=5.0)
        assert _wait(lambda: (_pond_status(url, "out") or {}).get("end_f") not in (None, before), timeout=45.0)
        assert _wait(lambda: all((_pond_status(url, n) or {}).get("status") == "idle" for n in _CHANGE_PONDS))

    refresh_and_settle()
    assert [runs(n) for n in _CHANGE_PONDS] == [1, 1, 1]
    f1 = load_sidecar(data("feed"))["a"]["f"]
    a_at = rows("mid", "a_copy")[0][1]

    control.write_text(json.dumps({"a": 1, "b": 2}))  # only b changes
    refresh_and_settle()
    assert [runs(n) for n in _CHANGE_PONDS] == [2, 2, 2]
    sidecar = load_sidecar(data("feed"))
    assert sidecar["a"]["f"] == f1 and sidecar["b"]["f"] != f1  # a held, b republished
    assert rows("mid", "a_copy")[0][1] == a_at                     # use_a returned early
    assert rows("mid", "b_copy")[0][0] == 2                        # use_b recomputed
    assert rows("out", "report")[0][0] == 2

    refresh_and_settle()  # nothing changes: feed runs (an Inlet always does) and skips
    assert [runs(n) for n in _CHANGE_PONDS] == [3, 2, 2]


def test_restart_restores_state_e2e(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("restart_root")
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.delenv("DUCKSTRING_DISABLE_DUCKS", raising=False)
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", url)

    # First Catchment: deploy + refresh the chain to completion.
    server, thread = _serve(root, port)
    try:
        _deploy_demo(url)
        httpx.post(f"{url}/api/ponds/reports/refresh", timeout=5.0)
        assert _wait(lambda: (_pond_status(url, "reports") or {}).get("end_f") is not None)
        before = _pond_status(url, "reports")
        assert before["gen"] >= 1
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    # Restart on the SAME root + DB: state must be restored, not fresh.
    server2, thread2 = _serve(root, port)
    try:
        after = _pond_status(url, "reports")
        assert after["gen"] == before["gen"], "gen reset on restart"
        assert after["end_f"] is not None, "freshness lost on restart"
    finally:
        server2.should_exit = True
        thread2.join(timeout=5)


def test_status_and_runs_feed_live(runtime):
    """The UI's read surface against a real run: the enriched /api/status (ripple-level state +
    intra-Pond edges, d_ms, trigger) and the /api/runs history (lineage filter + nested Ripple Runs).
    """
    url, root = runtime
    _deploy_demo(url)

    httpx.post(f"{url}/api/ponds/reports/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "reports") or {}).get("end_f") is not None)

    # Enriched status: every Pond carries d_ms + a ripple list; sales has intra-Pond edges
    # (join_lines depends on daily_sales + price_tiers).
    reports = _pond_status(url, "reports")
    assert isinstance(reports["d_ms"], int) and reports["refreshes"] == []
    assert {r["name"] for r in reports["ripples"]}  # non-empty
    sales = _pond_status(url, "sales")
    assert ["daily_sales", "join_lines"] in sales["ripple_edges"]
    assert ["price_tiers", "join_lines"] in sales["ripple_edges"]

    # Global run feed includes reports; nested Ripple Runs appear only when requested.
    runs = httpx.get(f"{url}/api/runs", params={"ripples": True}, timeout=5.0).json()["runs"]
    rep_run = next(r for r in runs if r["pond"] == "reports")
    assert rep_run["status"] == "success"
    assert any(rr["status"] == "success" for rr in rep_run["ripples"])
    # Ripple Runs carry a real execution span (started_at + finished_at) → a duration for the UI.
    rr = rep_run["ripples"][0]
    assert rr["started_at"] is not None and rr["finished_at"] is not None
    assert rr["finished_at"] >= rr["started_at"]

    # Lineage filter: reports + its upstream sources (sales, transactions, products) — not just reports.
    feed = httpx.get(f"{url}/api/runs", params={"pond": "reports", "lineage": True}, timeout=5.0).json()["runs"]
    ponds_seen = {r["pond"] for r in feed}
    assert "sales" in ponds_seen and "transactions" in ponds_seen
    only = httpx.get(f"{url}/api/runs", params={"pond": "reports", "lineage": False}, timeout=5.0).json()["runs"]
    assert {r["pond"] for r in only} == {"reports"}


@pytest.mark.timeout(300)
def test_a_pond_runs_in_its_own_environment(runtime, tmp_path):
    """A Pond whose Ripple imports a package only its own environment has: the Catchment builds the
    environment at deploy, and the Duck runs there (plans/pond-environments.md)."""
    from tests.test_environments import _OFFLINE, _locked_env_pond, _zip

    url, root = runtime
    pond = _locked_env_pond(tmp_path)
    r = httpx.post(
        f"{url}/api/deploy",
        files={"pond": ("pond.zip", _zip(pond), "application/zip")},
        data={"name": "envp", "version": "1.0.0", "type": "inlet"},
        timeout=280.0,
    )
    if r.status_code == 422 and any(s.lower() in r.text.lower() for s in _OFFLINE):
        pytest.skip("uv can't reach the package index")
    assert r.status_code == 200, r.text

    httpx.post(f"{url}/api/ponds/envp/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "envp") or {}).get("end_f") is not None), \
        f"envp never became fresh: {_pond_status(url, 'envp')}"

    import duckdb

    data = next((root / "ponds" / "envp" / "m1" / "data" / "answer__v").glob("*.parquet"))
    assert first_row(duckdb.sql(f"SELECT n FROM '{data}'")) == (42,)


@pytest.mark.timeout(300)
def test_a_pool_duck_builds_its_ponds_environment(runtime, tmp_path, tmp_path_factory):
    """A Duck on a Pool machine (here a local Pool agent with its own root: the same remote-boot path as
    Fargate and EC2) starts with the machine's Python, fetches its code, builds the Pond's environment
    on that machine and switches to it (plans/pond-environments.md, phases 2 and 3)."""
    from tests.test_environments import _OFFLINE, _locked_env_pond, _zip

    url, root = runtime
    durable = tmp_path_factory.mktemp("env_pool_durable")
    r = httpx.put(f"{url}/api/catchment/settings", json={"data_root": str(durable), "mode": "empty"}, timeout=10.0)
    assert r.status_code == 200, r.text
    r = httpx.post(f"{url}/api/catchment/duck-pools", json={"name": "envpool", "provider": "local"}, timeout=10.0)
    assert r.status_code == 200, r.text

    pond = _locked_env_pond(tmp_path)
    r = httpx.post(
        f"{url}/api/deploy",
        files={"pond": ("pond.zip", _zip(pond), "application/zip")},
        data={"name": "envp", "version": "1.0.0", "type": "inlet"},
        timeout=280.0,
    )
    if r.status_code == 422 and any(s.lower() in r.text.lower() for s in _OFFLINE):
        pytest.skip("uv can't reach the package index")
    assert r.status_code == 200, r.text
    r = httpx.post(f"{url}/api/ponds/envp/duck", json={"duck_target": "envpool"}, timeout=10.0)
    assert r.status_code == 200, r.text

    httpx.post(f"{url}/api/ponds/envp/refresh", timeout=5.0)
    assert _wait(lambda: (_pond_status(url, "envp") or {}).get("end_f") is not None, timeout=240.0), \
        f"envp never became fresh on the Pool: {_pond_status(url, 'envp')}"

    import duckdb

    agent_root = root / "pools" / "envpool"
    envs = [p for p in (agent_root / "envs").iterdir() if (p / ".complete").exists()]
    assert envs, "the Pool agent's machine built no environment"
    data = next((agent_root / "ponds" / "envp" / "m1" / "data" / "answer__v").glob("*.parquet"))
    assert first_row(duckdb.sql(f"SELECT n FROM '{data}'")) == (42,)


def test_an_inlet_reads_only_what_databricks_added_since_its_last_run(runtime, tmp_path):
    """duckstring.databricks on a real Duck: an Inlet appends the files a Spark job committed since its previous
    run (``files(...).added()``), skips when nothing changed, and the position survives in the run stamp."""
    import json
    import textwrap
    import uuid

    import duckdb

    from duckstring.dataplane import ParquetDataPlane
    from duckstring.trickle.io import load_sidecar

    url, root = runtime
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    def spark_job(tid, ids):  # what a committed Spark write leaves: data files and _committed_<tid>
        name = f"part-00000-tid-{tid}-{uuid.uuid4()}-1.c000.snappy.parquet"
        duckdb.execute(f"COPY (SELECT unnest({ids}) AS id) TO '{inbox / name}' (FORMAT PARQUET)")
        (inbox / f"_committed_{tid}").write_text(json.dumps({"added": [name], "removed": []}))

    d = tmp_path / "feed"
    (d / "src").mkdir(parents=True)
    (d / "pond.toml").write_text('[pond]\nname = "feed"\nversion = "1.0.0"\ntype = "inlet"\n')
    (d / "src" / "pond.py").write_text(textwrap.dedent(f"""
        from duckstring import databricks, ripple

        @ripple
        def events(pond):
            src = databricks.files(pond, {str(inbox)!r})
            if not src.changed:
                return pond.skip()
            pond.append_table("events", src.added())
    """))
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip_dir(d), "application/zip")},
                   data={"name": "feed", "version": "1.0.0", "type": "inlet"}, timeout=15.0)
    assert r.status_code == 200, r.text
    data = root / "ponds" / "feed" / "m1" / "data"

    def refresh():
        before = (_pond_status(url, "feed") or {}).get("end_f")
        httpx.post(f"{url}/api/ponds/feed/refresh", timeout=5.0)
        assert _wait(lambda: (_pond_status(url, "feed") or {}).get("end_f") not in (None, before)
                     and _pond_status(url, "feed")["status"] == "idle")

    def events():
        return sorted(r[0] for r in duckdb.sql(ParquetDataPlane().read_select(data, "events")).fetchall())

    spark_job("1", [1, 2])
    refresh()
    assert events() == [1, 2]
    spark_job("2", [3])
    refresh()
    assert events() == [1, 2, 3]  # only the new file was appended
    refresh()
    assert events() == [1, 2, 3]
    assert str(inbox) in load_sidecar(data)["_duckstring_run"]["inputs"]


_WINDOW_PONDS = {
    "prices": ("inlet", [], """
        import json
        from duckstring import ripple

        @ripple
        def load(pond):
            prices = json.loads(open({control!r}).read())["prices"]
            body = ", ".join(f"('{{k}}', {{v}})" for k, v in prices.items())
            pond.merge_table("price", pond.con.sql(f"SELECT * FROM (VALUES {{body}}) v(k, price)"), pk="k")
    """),
    "sales": ("inlet", [], """
        import json
        from duckstring import ripple

        @ripple
        def load(pond):
            sales = json.loads(open({control!r}).read())["sales"]
            body = ", ".join(f"({{i}}, '{{k}}')" for i, k in sales)
            pond.append_table("sale", pond.con.sql(f"SELECT * FROM (VALUES {{body}}) v(id, k)"), pk="id",
                              on_conflict="keep_prior")
    """),
    "priced": ("outlet", ["prices", "sales"], """
        from duckstring import ripple

        @ripple
        def join(pond):
            (pond.trickle("sales.sale").join(pond.trickle("prices.price"), on="k")
                 .select("s0.id, s0.k, s1.price").append("priced_sale", pk="id"))
    """),
}


@pytest.mark.timeout(120)
def test_a_windowed_sources_rows_reach_a_sink_with_another_source(runtime, tmp_path):
    """plans/source-read-positions.md end to end on real Ducks (showcase-fixes item 1): ``prices`` has a 6-hour
    window, so its Run is stamped with the window's end and its rows with it. ``priced`` also reads ``sales``,
    which runs at now, so its Runs are stamped at now; it reads ``prices`` at its read position, so the join
    sees the prices on its first Run (before: empty, and the append output froze it), and every sale once."""
    import json
    import textwrap
    from datetime import datetime, timezone

    import duckdb

    from duckstring.dataplane import ParquetDataPlane

    url, root = runtime
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"prices": {"a": 10, "b": 20}, "sales": [[1, "a"], [2, "b"]]}))
    for name, (kind, sources, code) in _WINDOW_PONDS.items():
        d = tmp_path / name
        (d / "src").mkdir(parents=True)
        toml = f'[pond]\nname = "{name}"\nversion = "1.0.0"\ntype = "{kind}"\n'
        if sources:
            toml += "\n[sources]\n" + "".join(f'{s} = "1.0.0"\n' for s in sources)
        (d / "pond.toml").write_text(toml)
        (d / "src" / "pond.py").write_text(textwrap.dedent(code.format(control=str(control))))
        r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip_dir(d), "application/zip")},
                       data={"name": name, "version": "1.0.0", "type": kind}, timeout=15.0)
        assert r.status_code == 200, r.text
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    r = httpx.post(f"{url}/api/ponds/prices/windows", json={
        "name": "six-hourly", "start_anchor": midnight.isoformat(), "duration_seconds": 6 * 3600,
        "freq_unit": "HOUR", "freq_interval": 6}, timeout=5.0)
    assert r.status_code == 200, r.text

    def refresh_and_settle():
        before = (_pond_status(url, "priced") or {}).get("end_f")
        httpx.post(f"{url}/api/ponds/priced/refresh", timeout=5.0)
        assert _wait(lambda: (_pond_status(url, "priced") or {}).get("end_f") not in (None, before), timeout=60.0)
        assert _wait(lambda: all((_pond_status(url, n) or {}).get("status") == "idle" for n in _WINDOW_PONDS))

    def priced():
        sql = ParquetDataPlane().read_select(root / "ponds" / "priced" / "m1" / "data", "priced_sale")
        return sorted(duckdb.sql(f"SELECT id, k, price FROM ({sql})").fetchall())

    refresh_and_settle()
    prices, priced_status = _pond_status(url, "prices"), _pond_status(url, "priced")
    assert prices["end_f"] > priced_status["end_f"]  # prices is fresh to its window's end, past priced's stamp
    assert priced() == [(1, "a", 10), (2, "b", 20)]

    control.write_text(json.dumps({"prices": {"a": 10, "b": 20}, "sales": [[1, "a"], [2, "b"], [3, "a"]]}))
    refresh_and_settle()
    assert priced() == [(1, "a", 10), (2, "b", 20), (3, "a", 10)]  # the prices' rows read once


def test_a_pond_reads_the_secrets_it_declares(runtime, tmp_path):
    """``[pond] secrets``: each Run's Duck gets the declared secrets in its environment from the Catchment's store,
    so a rotated secret reaches the next Run and nothing is written to the machine."""
    url, root = runtime
    d = tmp_path / "shop"
    (d / "src").mkdir(parents=True)
    (d / "pond.toml").write_text('[pond]\nname = "shop"\nversion = "1.0.0"\ntype = "inlet"\n'
                                 'secrets = ["SHOP_TOKEN"]\n')
    (d / "src" / "pond.py").write_text(
        "import os\n\nfrom duckstring import ripple\n\n\n@ripple\ndef load(pond):\n"
        "    token = os.environ.get('SHOP_TOKEN', 'unset')\n"
        "    pond.write_table('seen', pond.con.sql(f\"SELECT '{token}' AS token\"))\n")
    r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", _zip_dir(d), "application/zip")},
                   data={"name": "shop", "version": "1.0.0", "type": "inlet"}, timeout=15.0)
    assert r.status_code == 200, r.text
    assert r.json()["secrets_missing"] == ["SHOP_TOKEN"]
    assert _pond_status(url, "shop")["secrets_missing"] == ["SHOP_TOKEN"]

    def seen():
        got = httpx.post(f"{url}/api/query", json={"pond": "shop", "sql": "SELECT token FROM seen"}, timeout=10.0)
        return got.json()[0]["token"] if got.status_code == 200 and got.json() else None

    def run_and_read(expected):
        before = _pond_status(url, "shop")["end_f"]
        assert httpx.post(f"{url}/api/ponds/shop/refresh", timeout=5.0).status_code == 200
        assert _wait(lambda: _pond_status(url, "shop")["end_f"] != before and seen() == expected), seen()

    assert httpx.post(f"{url}/api/secrets", json={"name": "SHOP_TOKEN", "value": "first"}).status_code == 200
    assert _pond_status(url, "shop")["secrets_missing"] == []
    run_and_read("first")
    assert httpx.post(f"{url}/api/secrets", json={"name": "SHOP_TOKEN", "value": "second"}).status_code == 200
    run_and_read("second")  # the same Duck, warm: the next Run's job carries the new value
    assert httpx.delete(f"{url}/api/secrets/SHOP_TOKEN").status_code == 200
    run_and_read("unset")  # and a removed secret leaves the environment
