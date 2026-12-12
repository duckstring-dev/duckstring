"""Cross-Catchment ducts: Pond Draws (synthetic inlet nodes fed by a poller), the consumer-side
duct CRUD, the producer-side open/draw routes, and the poller end-to-end (status mirror → transfer →
completion → soliciting). See plans/cross-catchment-ducts.md.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from trickle.io import first_row

from duckstring.catchment import driver as drv_mod
from duckstring.catchment.db import connect, ensure_identity, migrate
from duckstring.catchment.driver import Driver
from duckstring.catchment.launcher import NoopLauncher
from duckstring.catchment.poller import poll_once
from duckstring.catchment.registry import pond_data_dir
from duckstring.catchment.routes import router
from duckstring.catchment.routes.deploy import _register
from duckstring.engine import NEVER

pytestmark = pytest.mark.timeout(5)

_RIPPLES = [{"func": "f1", "name": "r1", "parents": []}]


def _cfg(sources=None, kind="inlet"):
    return {"sources": sources or {}, "immediate_retries": 0, "source_retries": 0, "kind": kind}


def _driver(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    return Driver(db, tmp_path, "http://x", NoopLauncher())


def _now():
    return datetime.now(timezone.utc)


# ─── Catchment identity ────────────────────────────────────────────────────────


def test_identity_minted_once_and_name_refreshes(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    ensure_identity(db, "main")
    id1 = first_row(db.execute("SELECT value FROM catchment_meta WHERE key = 'id'"))[0]
    ensure_identity(db, "renamed")  # id is stable; name updates
    id2 = first_row(db.execute("SELECT value FROM catchment_meta WHERE key = 'id'"))[0]
    assert id1 and id1 == id2

    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    assert d.identity() == {"id": id1, "name": "renamed"}
    assert d.status()["catchment"] == {"id": id1, "name": "renamed"}


def test_identity_route_and_upstream_id_recorded(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    ensure_identity(db, "consumer")
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    assert _client(d).get("/api/catchment/identity").json()["name"] == "consumer"

    d.create_duct("up", "http://up", None, upstream_id="upstream-uuid")
    assert first_row(db.execute("SELECT upstream_id FROM duct WHERE origin_catchment = 'up'"))[0] == "upstream-uuid"


# ─── Draw materialisation + lifecycle (driver level) ───────────────────────────


def test_add_duct_pond_materialises_a_draw(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", {"Authorization": "Bearer x"})
    d.add_duct_pond("up", "sales", 1)

    assert "sales@1" in d.state.ponds
    assert d.state.ponds["sales@1"].is_draw
    assert "sales@1.draw" in d.state.ripple_states  # the transfer ripple
    assert d.list_ducts() == [
        {"origin": "up", "kind": "catchment", "remote_url": "http://up", "via_url": None, "request_url": None,
         "ponds": [{"pond": "sales", "major": 1, "incremental": False}]}
    ]
    # Auth is never returned to a client, but the poller can resolve it.
    assert d.duct_targets()[0]["auth"] == {"Authorization": "Bearer x"}


def test_draw_transfers_on_demand_and_advances_freshness(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)

    # No demand yet: a fresh upstream alone does not trigger a transfer.
    d.observe_remote("sales@1", _now())
    assert d.take_transfers() == []

    # Demand + an upstream at least as fresh as asked → a transfer is queued, and the draw ripple shows running.
    d.refresh_now("sales@1")
    f = _now()
    d.observe_remote("sales@1", f)
    transfers = d.take_transfers()
    assert [t["key"] for t in transfers] == ["sales@1"]
    assert d.state.ripple_states["sales@1.draw"].is_running

    # Completion advances the draw's freshness to the upstream freshness.
    d.complete_draw_transfer("sales@1", transfers[0]["f"])
    assert d.state.pond_states["sales@1"].end_f == f
    assert not d.state.ripple_states["sales@1.draw"].is_running


def test_unreachable_upstream_blocks_the_draw(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)

    d.observe_remote("sales@1", None, down=True)
    assert d.state.pond_states["sales@1"].is_blocked
    d.observe_remote("sales@1", _now(), down=False)
    assert not d.state.pond_states["sales@1"].is_blocked


def test_draw_freshness_cascades_to_a_local_sink(tmp_path):
    """A local Pond that depends on a drawn upstream sees its source go fresh and runs."""
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "snk", "1.0.0", "pond", "ponds/snk/1.0.0", _cfg(sources={"sales": "1.0.0"}), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)  # wires snk → sales@1

    assert d.state.ponds["snk@1"].sources == ["sales@1"]

    d.refresh_now("snk@1")  # demand cascades up to the draw (solicit)
    assert any(x["key"] == "sales@1" and x["demand"] for x in d.draws())
    f = _now()  # the upstream reaches at least the requested freshness

    d.observe_remote("sales@1", f)
    t = d.take_transfers()[0]
    d.complete_draw_transfer("sales@1", t["f"])
    # snk now has a fresher source and starts a run at that freshness.
    assert d.state.pond_states["snk@1"].start_f == f


def test_pending_draw_demand_survives_reload(tmp_path):
    # A Draw waiting on its upstream holds its demand epoch; it must survive a Catchment restart (persisted in
    # pond_demand), or the Draw would stop asking upstream.
    db = connect(tmp_path / "duck.db")
    migrate(db)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    d.refresh_now("sales@1")  # pending (upstream not yet fresh)
    [epoch] = d.state.pond_states["sales@1"].demand

    d.reload()  # simulate a restart: rebuild engine state from the DB
    assert d.state.pond_states["sales@1"].demand == [epoch]
    assert d.draws()[0]["demand"] == epoch.isoformat()  # still asks with the original epoch


def test_remove_and_destroy_clean_up_draw_rows(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    assert d.remove_duct_pond("up", "sales", 1)
    assert "sales@1" not in d.state.ponds
    assert d.destroy_duct("up")
    assert d.list_ducts() == []


def test_cannot_draw_over_an_existing_local_pond(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "inlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    d.create_duct("up", "http://up", None)
    with pytest.raises(ValueError, match="already exists"):
        d.add_duct_pond("up", "sales", 1)


# ─── Missing-source blocking (a declared Source absent from the Catchment) ─────


def _demo_minus_products(tmp_path):
    """transactions + products → sales → reports, with products NOT deployed locally."""
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "transactions", "1.0.0", "inlet", "ponds/transactions/1.0.0", _cfg(), _RIPPLES)
    _register(db, "sales", "1.0.0", "pond", "ponds/sales/1.0.0",
              _cfg(sources={"transactions": "1.0.0", "products": "1.0.0"}), _RIPPLES)
    _register(db, "reports", "1.0.0", "outlet", "ponds/reports/1.0.0",
              _cfg(sources={"sales": "1.0.0"}), _RIPPLES)
    return Driver(db, tmp_path, "http://x", NoopLauncher())


def test_missing_source_blocks_pond_and_downstream(tmp_path):
    d = _demo_minus_products(tmp_path)
    assert d.state.ponds["sales@1"].has_missing_source
    assert d.state.pond_states["sales@1"].is_blocked       # products absent
    assert d.state.pond_states["reports@1"].is_blocked      # blocked via its required Source sales


def test_refresh_does_not_run_a_pond_with_a_missing_source(tmp_path):
    d = _demo_minus_products(tmp_path)
    d.refresh_now("reports@1")  # the scenario: refresh the set before products is available
    # Nothing downstream of the gap runs, and the demand does not cascade through sales to transactions.
    assert d.state.pond_states["sales@1"].start_f == NEVER
    assert d.state.pond_states["transactions@1"].start_f == NEVER
    assert d.state.pond_states["sales@1"].demand == []


def test_drawing_the_missing_source_unblocks(tmp_path):
    d = _demo_minus_products(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "products", 1)  # products now present (as a Draw) → reload re-derives
    assert not d.state.ponds["sales@1"].has_missing_source
    assert not d.state.pond_states["sales@1"].is_blocked
    assert not d.state.pond_states["reports@1"].is_blocked


def test_status_exposes_block_reason_and_failure_message(tmp_path):
    d = _demo_minus_products(tmp_path)
    by_id = {p["id"]: p for p in d.status()["ponds"]}
    # The Pond with the absent Source reports it (with version line); the downstream reports the cause.
    assert by_id["sales@1"]["status"] == "blocked"
    assert by_id["sales@1"]["missing_sources"] == ["products@1"]
    assert by_id["reports@1"]["status"] == "blocked"
    assert by_id["reports@1"]["blocked_by"] == ["sales@1"]


def test_status_exposes_failure_message(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "src", "1.0.0", "inlet", "ponds/src/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    d.refresh_now("src@1")  # start a run so there is something in flight to fail
    d.on_event("src@1", {"kind": "pond_failed", "error": "boom: ledger write failed"})
    entry = next(p for p in d.status()["ponds"] if p["id"] == "src@1")
    assert entry["status"] == "failed"
    assert entry["error"] == "boom: ledger write failed"


def test_optional_missing_source_also_blocks(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    # "products?" is an optional source — still blocks while absent (every Source must be present).
    _register(db, "sales", "1.0.0", "pond", "ponds/sales/1.0.0",
              _cfg(sources={"products": "1.0.0?"}), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    assert d.state.ponds["sales@1"].has_missing_source
    assert d.state.pond_states["sales@1"].is_blocked


# ─── HTTP routes ───────────────────────────────────────────────────────────────


def _client(driver):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.driver = driver
    app.state.root = driver.root
    app.state.db = driver.db
    return TestClient(app)


def test_open_and_close(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "inlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    client = _client(d)

    def is_open() -> bool:
        return first_row(d.db.execute("SELECT COUNT(*) FROM pond_open"))[0] == 1

    assert client.post("/api/ponds/sales/open").json() == {"ok": True}
    assert is_open()
    assert client.post("/api/ponds/sales/close").json() == {"ok": True}
    assert not is_open()


def test_duct_crud_routes(tmp_path):
    client = _client(_driver(tmp_path))
    assert client.post("/api/duct", json={"origin": "up", "remote_url": "http://up"}).json() == {"ok": True}
    assert client.post("/api/duct/up/ponds", json={"pond": "sales", "major": 1}).json() == {"ok": True}
    ducts = client.get("/api/duct").json()["ducts"]
    assert ducts[0]["origin"] == "up" and ducts[0]["ponds"][0]["pond"] == "sales"
    assert "auth" not in ducts[0]  # creds never leave the server
    assert client.delete("/api/duct/up/ponds/sales", params={"major": 1}).json() == {"ok": True}
    assert client.delete("/api/duct/up").json() == {"ok": True}
    assert client.delete("/api/duct/up").status_code == 404


def test_draw_wait_long_poll(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "inlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    client = _client(d)

    # Not fresh yet → blocks until the (short) timeout, then returns the current observation.
    assert client.get("/api/draw/sales/1/wait", params={"timeout": 0.3}).json() == {"end_f": None, "down": False}

    # Freshness advanced past `after` → returns immediately.
    f = _now()
    d.state.pond_states["sales@1"].end_f = f
    body = client.get("/api/draw/sales/1/wait", params={"timeout": 5}).json()
    assert body["end_f"] == f.isoformat() and body["down"] is False

    # A down Pond returns at once (so a Draw learns of the fault without waiting) — it's a *transition*
    # from the consumer's last-known down=False.
    d.state.pond_states["sales@1"].is_failed = True
    assert client.get("/api/draw/sales/1/wait", params={"timeout": 5, "after": f.isoformat()}).json()["down"]

    # But once the consumer already knows it's down (down=True), a persistent down does NOT return
    # immediately — it holds until the timeout. This is what stops the poller spinning on a durably
    # blocked upstream.
    assert client.get(
        "/api/draw/sales/1/wait", params={"timeout": 0.3, "after": f.isoformat(), "down": True}
    ).json()["down"]


def test_notify_fires_on_demand_not_on_poller_observe(tmp_path):
    # The wake fires when downstream demand arrives (solicit promptly) but NOT from the poller's own
    # observe — otherwise the poller would wake itself in a tight loop.
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    calls: list = []
    d.set_notify(lambda: calls.append(1))

    d.refresh_now("sales@1")          # demand → wake
    assert len(calls) >= 1
    n = len(calls)
    d.observe_remote("sales@1", _now())  # poller-driven → must NOT wake
    assert len(calls) == n


def test_draw_route_streams_all_parquet(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "outlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    data_dir = pond_data_dir(tmp_path, "sales", 1).root
    data_dir.mkdir(parents=True)
    (data_dir / "orders.parquet").write_bytes(b"ORDERS")
    (data_dir / "items.parquet").write_bytes(b"ITEMS")

    resp = _client(d).get("/api/draw/sales/1")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert sorted(zf.namelist()) == ["items.parquet", "orders.parquet"]


def test_draw_route_includes_trickle_sidecar(tmp_path):
    # A Trickle source's mode/PK sidecar must travel with the data — the consuming Catchment has no
    # access to the producer's duck.db, so read_delta resolves the source from this file.
    from duckstring.trickle_io import SIDECAR

    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "outlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    data_dir = pond_data_dir(tmp_path, "sales", 1).root
    data_dir.mkdir(parents=True)
    (data_dir / "order_line.parquet").write_bytes(b"DATA")
    (data_dir / "order_line__changelog.parquet").write_bytes(b"CDC")
    (data_dir / SIDECAR).write_text('{"order_line": {"mode": "merge", "pk": ["order_id"]}}')

    resp = _client(d).get("/api/draw/sales/1")
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
        assert SIDECAR in names
        assert "order_line.parquet" in names and "order_line__changelog.parquet" in names


def test_draw_route_windows_trickle_changelog_with_after(tmp_path):
    # `?after=` makes a Trickle changelog transfer incremental: the changelog is a per-run parts directory,
    # and only the parts newer than `after` ship; the merge main stays wholesale (current state).
    import duckdb

    from duckstring.trickle_io import SIDECAR, part_name

    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "outlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    data_dir = pond_data_dir(tmp_path, "sales", 1).root
    clog_dir = data_dir / "sale__changelog"
    clog_dir.mkdir(parents=True)
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    for hour in (1, 2, 3):  # one per-run part per freshness
        f = datetime(2026, 6, 16, hour, tzinfo=timezone.utc)
        con.execute(
            f"COPY (SELECT {hour} AS id, 1 AS _duckstring_d, TIMESTAMPTZ '{f.isoformat()}' AS _duckstring_f) "
            f"TO '{clog_dir / part_name(f)}' (FORMAT PARQUET)"
        )
    (data_dir / "sale.parquet").write_bytes(b"MAIN")  # wholesale
    (data_dir / SIDECAR).write_text('{"sale": {"mode": "merge", "pk": ["id"]}}')

    resp = _client(d).get("/api/draw/sales/1", params={"after": "2026-06-16T01:00:00+00:00"})
    landed = tmp_path / "landed"
    landed.mkdir()
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert zf.read("sale.parquet") == b"MAIN"  # main shipped wholesale
        parts = [n for n in zf.namelist() if n.startswith("sale__changelog/")]
        for n in parts:
            (landed / n.split("/")[-1]).write_bytes(zf.read(n))
    assert len(parts) == 2  # only the parts newer than `after` ship (excludes the 01:00 part)
    got = sorted(con.sql(f"SELECT id FROM read_parquet('{landed}/*.parquet')").fetchall())
    assert got == [(2,), (3,)]


def test_draw_route_ships_chunked_base_wholesale(tmp_path):
    # A merge main's log-structured base lives in a `{main}__base/` chunk directory. It is wholesale
    # (rewritten at a checkpoint), so the draw ships every chunk regardless of `after` — and it must NOT
    # be treated as an incremental per-run-parts directory (that would window it away).
    from duckstring.trickle_io import SIDECAR

    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "outlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    data_dir = pond_data_dir(tmp_path, "sales", 1).root
    base_dir = data_dir / "sale__base"
    base_dir.mkdir(parents=True)
    (base_dir / "2026-06-16T03_00_00+00_00__0.parquet").write_bytes(b"CHUNK0")
    (base_dir / "2026-06-16T03_00_00+00_00__1.parquet").write_bytes(b"CHUNK1")
    (data_dir / SIDECAR).write_text('{"sale": {"mode": "merge", "pk": ["id"], "f_base": "2026-06-16T03:00:00+00:00"}}')

    # Even with an `after` past the base's freshness, both chunks ship (wholesale, not windowed).
    resp = _client(d).get("/api/draw/sales/1", params={"after": "2026-06-16T09:00:00+00:00"})
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        chunks = sorted(n for n in zf.namelist() if n.startswith("sale__base/"))
    assert chunks == ["sale__base/2026-06-16T03_00_00+00_00__0.parquet",
                      "sale__base/2026-06-16T03_00_00+00_00__1.parquet"]


def test_draw_route_skips_unchanged_cold_base(tmp_path):
    # The cold base is wholesale but rewritten only at a rare compaction, so it ships only when its fold
    # watermark f_base advanced past the consumer's `base_after` — the large base isn't re-sent every draw.
    from duckstring.trickle_io import SIDECAR

    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "outlet", "ponds/sales/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    data_dir = pond_data_dir(tmp_path, "sales", 1).root
    base_dir = data_dir / "sale__base"
    base_dir.mkdir(parents=True)
    (base_dir / "2026-06-16T03_00_00+00_00__0.parquet").write_bytes(b"CHUNK0")
    (data_dir / SIDECAR).write_text('{"sale": {"mode": "merge", "pk": ["id"], "f_base": "2026-06-16T03:00:00+00:00"}}')

    def base_chunks_in(params):
        resp = _client(d).get("/api/draw/sales/1", params=params)
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            return [n for n in zf.namelist() if n.startswith("sale__base/")]

    # Consumer already holds this cold base (base_after == f_base) → it is NOT re-shipped.
    assert base_chunks_in({"base_after": "2026-06-16T03:00:00+00:00"}) == []
    # Consumer behind it (base_after < f_base) → the base ships.
    assert base_chunks_in({"base_after": "2026-06-16T02:00:00+00:00"}) == ["sale__base/2026-06-16T03_00_00+00_00__0.parquet"]
    # Bootstrap (no base_after) → the base ships.
    assert base_chunks_in({}) == ["sale__base/2026-06-16T03_00_00+00_00__0.parquet"]


# ─── Recursive lineage view ────────────────────────────────────────────────────


def test_cyclic_ducts_view_terminates(tmp_path):
    # downstream ⇄ upstream mutual ducts (the A↔B compute split). The visited-set must cut the cycle.
    from duckstring.catchment.routes.view import assemble_view

    def mk(name, ponds):
        db = connect(tmp_path / f"{name}.db")
        migrate(db)
        ensure_identity(db, name)
        for pname, kind, srcs in ponds:
            _register(db, pname, "1.0.0", kind, f"ponds/{pname}/1.0.0", _cfg(sources=srcs, kind=kind), _RIPPLES)
        (tmp_path / name).mkdir(exist_ok=True)
        return Driver(db, tmp_path / name, f"http://{name}", NoopLauncher())

    ds = mk("downstream", [("transactions", "inlet", {}), ("reports", "outlet", {"sales": "1.0.0"})])
    us = mk("upstream", [("products", "inlet", {}), ("sales", "pond", {"transactions": "1.0.0", "products": "1.0.0"})])
    ds_id, us_id = ds.identity()["id"], us.identity()["id"]
    ds.create_duct("upstream", "http://upstream", None, upstream_id=us_id)
    ds.add_duct_pond("upstream", "products", 1)
    ds.add_duct_pond("upstream", "sales", 1)
    us.create_duct("downstream", "http://downstream", None, upstream_id=ds_id)
    us.add_duct_pond("downstream", "transactions", 1)
    us.add_duct_pond("downstream", "reports", 1)

    by_url = {"http://upstream": us, "http://downstream": ds}

    class _Resp:
        def __init__(self, data):
            self._d = data

        def raise_for_status(self):
            pass

        def json(self):
            return self._d

    class _Client:  # routes a /api/view fetch to the target Catchment's assemble_view, recursively
        async def get(self, url, params=None, headers=None, timeout=None):
            target = by_url[url.split("/api/view")[0]]
            scope = (params or {}).get("scope")
            visited = (params or {}).get("visited")
            scope_list = [s for s in scope.split(",") if s] if scope else None
            visited_set = {v for v in visited.split(",") if v} if visited else set()
            return _Resp(await assemble_view(target, scope_list, visited_set, self))

    result = asyncio.run(assemble_view(ds, None, set(), _Client()))
    assert {c["id"] for c in result["catchments"]} == {ds_id, us_id}  # both, once — cycle cut


# ─── Recursive lineage view ────────────────────────────────────────────────────


def _view_consumer(tmp_path, upstream_id="A-uuid"):
    """A consumer 'B' with a local sink drawing 'sales' from upstream 'A' (id=upstream_id)."""
    db = connect(tmp_path / "duck.db")
    migrate(db)
    ensure_identity(db, "B")
    _register(db, "snk", "1.0.0", "outlet", "ponds/snk/1.0.0", _cfg(sources={"sales": "1.0.0"}), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    d.create_duct("A", "http://a", None, upstream_id=upstream_id)
    d.add_duct_pond("A", "sales", 1)  # materialises the sales@1 Draw, wires snk -> sales@1
    return d


def test_view_fragment_scopes_to_ancestors(tmp_path):
    d = _view_consumer(tmp_path)
    frag = d.view_fragment(["snk@1"])  # snk + its ancestor (the sales draw)
    ids = {p["id"] for p in frag["ponds"]}
    assert ids == {"snk@1", "sales@1"}
    assert frag["ducts"] and frag["ducts"][0]["drawn"] == ["sales@1"]


def test_assemble_view_recurses_merges_and_emits_boundary_edge(tmp_path):
    from duckstring.catchment.routes.view import assemble_view

    d = _view_consumer(tmp_path)
    # Mock A's /api/view: A's own pond 'sales' plus a 'C' it draws (transitive — C shows through).
    a_response = {
        "catchments": [
            {"id": "A-uuid", "name": "A", "reachable": True,
             "ponds": [{"id": "sales@1", "name": "sales"}], "edges": []},
            {"id": "C-uuid", "name": "C", "reachable": True,
             "ponds": [{"id": "raw@1", "name": "raw"}], "edges": []},
        ],
        "duct_edges": [{"from": {"catchment": "C-uuid", "pond": "raw@1"},
                        "to": {"catchment": "A-uuid", "pond": "raw@1"}}],
    }
    calls: list = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=a_response)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = asyncio.run(assemble_view(d, None, set(), client))
    asyncio.run(client.aclose())

    cids = {c["id"] for c in result["catchments"]}
    assert cids == {d.identity()["id"], "A-uuid", "C-uuid"}  # B + A + C (transitive)
    # The boundary edge B drew: A.sales@1 -> B.sales@1 (the local Draw node).
    assert {"from": {"catchment": "A-uuid", "pond": "sales@1"},
            "to": {"catchment": d.identity()["id"], "pond": "sales@1"}} in result["duct_edges"]
    assert len(calls) == 1  # fetched A once


def test_assemble_view_cuts_cycle_via_visited(tmp_path):
    from duckstring.catchment.routes.view import assemble_view

    d = _view_consumer(tmp_path)
    calls: list = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"catchments": [], "duct_edges": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # A is already visited (the cycle case) → no fetch, but the boundary edge is still emitted.
    result = asyncio.run(assemble_view(d, None, {"A-uuid"}, client))
    asyncio.run(client.aclose())
    assert calls == []  # cycle cut — did not recurse into A
    assert any(e["from"]["catchment"] == "A-uuid" for e in result["duct_edges"])


def test_assemble_view_unreachable_upstream_stub(tmp_path):
    from duckstring.catchment.routes.view import assemble_view

    d = _view_consumer(tmp_path)

    def handler(request):
        raise httpx.ConnectError("unreachable")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = asyncio.run(assemble_view(d, None, set(), client))
    asyncio.run(client.aclose())
    a = next(c for c in result["catchments"] if c["id"] == "A-uuid")
    assert a["reachable"] is False


# ─── Poller end-to-end (mocked upstream transport) ─────────────────────────────


def _mock_upstream(f_iso: str, *, status="idle", tapped: list | None = None, refreshes: bool = True):
    """An httpx transport standing in for the upstream Catchment (one older than Refresh unless ``refreshes``)."""
    from duckstring.trickle_io import SIDECAR

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("orders.parquet", b"PARQUET-BYTES")
        zf.writestr(SIDECAR, '{"orders": {"mode": "append", "pk": ["id"]}}')  # a Trickle source's sidecar

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/status":
            pond = {"name": "sales", "major": 1, "end_f": f_iso, "status": status}
            pond.update({"refreshes": []} if refreshes else {"trigger": None})
            return httpx.Response(200, json={"ponds": [pond], "edges": []})
        if path == "/api/draw/sales/1":
            return httpx.Response(200, content=zbuf.getvalue(), headers={"content-type": "application/zip"})
        if path == "/api/ponds/sales/refresh":
            if tapped is not None:
                tapped.append(request.url.params.get("major"))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_poller_mirrors_fetches_and_lands_parquet(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    d.refresh_now("sales@1")  # downstream demand
    f = _now()

    transport = _mock_upstream(f.isoformat())
    client = httpx.AsyncClient(transport=transport)
    asyncio.run(poll_once(d, tmp_path, client))
    asyncio.run(client.aclose())

    # Freshness mirrored, transfer landed (data + the Trickle sidecar), draw advanced.
    from duckstring.trickle_io import SIDECAR

    landed = pond_data_dir(tmp_path, "sales", 1).root / "orders.parquet"
    assert landed.read_bytes() == b"PARQUET-BYTES"
    assert (pond_data_dir(tmp_path, "sales", 1).root / SIDECAR).exists()  # sidecar landed → read_delta can resolve
    assert d.state.pond_states["sales@1"].end_f == f


def test_poller_solicits_upstream_when_demand_unmet(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    d.refresh_now("sales@1")  # demand, but the upstream has nothing fresher yet

    tapped: list = []
    transport = _mock_upstream(datetime.min.replace(tzinfo=timezone.utc).isoformat(), tapped=tapped)
    client = httpx.AsyncClient(transport=transport)
    asyncio.run(poll_once(d, tmp_path, client))
    asyncio.run(client.aclose())

    assert tapped == ["1"]  # forwarded the demand upstream for major 1


def test_poller_sends_no_demand_to_an_upstream_older_than_refresh(tmp_path):
    # On a Catchment from before Refresh, POST /refresh is the Rebuild flag: sending demand there would mark the
    # upstream Pond for a cold rebuild. The poller recognises one by its status (no `refreshes`) and sends nothing.
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    d.refresh_now("sales@1")

    tapped: list = []
    transport = _mock_upstream(datetime.min.replace(tzinfo=timezone.utc).isoformat(), tapped=tapped, refreshes=False)
    client = httpx.AsyncClient(transport=transport)
    asyncio.run(poll_once(d, tmp_path, client))
    asyncio.run(client.aclose())

    assert tapped == []


def test_poller_forwards_push_demand_with_its_epoch(tmp_path):
    # Demand at epoch T on the draw is forwarded upstream carrying `at=T`, so the
    # upstream Inlet mints the same freshness (minted-freshness across the duct).
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    T = _now()
    d.refresh_now("sales@1", at=T)

    seen: dict = {}

    def handler(request):
        if request.url.path == "/api/status":  # present upstream, but nothing fresher yet
            return httpx.Response(200, json={
                "ponds": [{"name": "sales", "major": 1, "end_f": None, "status": "idle", "refreshes": []}],
                "edges": []})
        if request.url.path == "/api/ponds/sales/refresh":
            seen["at"] = request.url.params.get("at")
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    asyncio.run(poll_once(d, tmp_path, client))
    asyncio.run(client.aclose())
    assert seen["at"] == T.isoformat()


def test_poller_does_not_resend_the_same_demand(tmp_path):
    # The same demand must be forwarded once, not on every cycle — re-sending it would re-add it on a
    # mid-run upstream and cause a duplicate run.
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)
    d.refresh_now("sales@1", at=_now())  # demand on the draw; upstream not yet fresh

    sent: list = []

    def handler(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json={
                "ponds": [{"name": "sales", "major": 1, "end_f": None, "status": "idle", "refreshes": []}],
                "edges": []})
        if request.url.path == "/api/ponds/sales/refresh":
            sent.append(request.url.params.get("at"))
        return httpx.Response(200, json={"ok": True})

    solicited: dict = {}
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    asyncio.run(poll_once(d, tmp_path, client, solicited))
    asyncio.run(poll_once(d, tmp_path, client, solicited))  # second cycle, same unmet demand
    asyncio.run(client.aclose())
    assert len(sent) == 1  # forwarded once across both cycles


def test_refresh_at_is_met_by_an_inlet_run_stamped_when_it_runs(tmp_path, monkeypatch):
    # The producer side of the duct: a Refresh carrying `at=T` asks for data at least as fresh as T. The Inlet
    # stamps the time it runs, and a T ahead of this Catchment's clock (skew) waits until the clock reaches it.
    clock = [_now()]
    monkeypatch.setattr(drv_mod, "_now", lambda: clock[0])
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "transactions", "1.0.0", "inlet", "ponds/transactions/1.0.0", _cfg(), _RIPPLES)
    d = Driver(db, tmp_path, "http://x", NoopLauncher())
    client = _client(d)
    key = "transactions@1"

    T = clock[0] - timedelta(seconds=5)  # an earlier demand epoch
    assert client.post("/api/ponds/transactions/refresh", params={"at": T.isoformat()}).json() == {
        "ok": True, "requested": T.isoformat()}
    assert d.state.pond_states[key].start_f == clock[0]
    _complete_run(d, key)

    ahead = clock[0] + timedelta(seconds=5)  # the downstream's clock runs ahead of this one
    client.post("/api/ponds/transactions/refresh", params={"at": ahead.isoformat()})
    assert d.state.pond_states[key].start_f < ahead and d.state.pond_states[key].demand == [ahead]
    clock[0] = ahead + timedelta(seconds=1)
    d._process(clock[0])
    assert d.state.pond_states[key].start_f == clock[0]


def _complete_run(d, key):
    """Drive the Pond Run in flight on ``key`` to completion via simulated Duck events."""
    f = d.state.pond_states[key].start_f.isoformat()
    d.on_event(key, {"kind": "ripple", "f": f, "ripple": "r1", "status": "success"})
    d.on_event(key, {"kind": "run_completed", "f": f})


def test_duct_refreshes_are_paced_by_the_upstream_throttle(tmp_path, monkeypatch):
    """The producer side of a duct under saturated demand: each downstream request arrives through
    ``Driver.refresh_now(at=...)``, so the exported Pond is a trigger Pond here and this Catchment's throttle paces
    its own graph. Once the slow Pond has seen two demands in one run, further requests are held instead of
    re-running the Inlet, and the slow Pond sends one request upstream per new run (plans/throttle.md)."""
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "inlet", "1.0.0", "inlet", "ponds/inlet/1.0.0", _cfg(), _RIPPLES)
    _register(db, "slow", "1.0.0", "pond", "ponds/slow/1.0.0", _cfg(sources={"inlet": "1.0.0"}, kind="pond"), _RIPPLES)
    _register(db, "out", "1.0.0", "outlet", "ponds/out/1.0.0", _cfg(sources={"slow": "1.0.0"}, kind="outlet"),
              _RIPPLES)
    t1, t2, t3, t4 = (_now() - timedelta(seconds=n) for n in (40, 30, 20, 10))
    clock = [t1]
    monkeypatch.setattr(drv_mod, "_now", lambda: clock[0])
    d = Driver(db, tmp_path, "http://x", NoopLauncher())

    def refresh(t):  # a downstream request, which carries the downstream's clock (here, this one's)
        clock[0] = t
        d.refresh_now("out@1", at=t)

    refresh(t1)
    _complete_run(d, "inlet@1")  # slow starts at t1
    refresh(t2)  # one demand during slow's run: forwarded, so the Inlet runs at t2
    _complete_run(d, "inlet@1")
    refresh(t3)  # the second in the same run: slow is the bottleneck and holds it
    refresh(t4)  # the Outlet is throttled now and holds it
    inlet = d.state.pond_states["inlet@1"]
    assert inlet.runs_started == 2 and inlet.demand == []
    assert d.state.pond_states["slow@1"].throttle.held == 1
    assert d.state.pond_states["out@1"].throttle.held == 1

    _complete_run(d, "slow@1")  # slow restarts at t2, its turn: one request upstream
    assert d.state.pond_states["slow@1"].start_f == t2
    assert d.state.pond_states["inlet@1"].runs_started == 3


def test_poller_blocks_draw_when_upstream_unreachable(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)

    def handler(request):
        raise httpx.ConnectError("unreachable")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    asyncio.run(poll_once(d, tmp_path, client))
    asyncio.run(client.aclose())
    assert d.state.pond_states["sales@1"].is_blocked


# ─── Repair planner (D3) ───────────────────────────────────────────────────────


def _diamond(tmp_path):
    # A → B, A → C, B → D, C → D
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "A", "1.0.0", "inlet", "ponds/A/1.0.0", _cfg(), _RIPPLES)
    _register(db, "B", "1.0.0", "pond", "ponds/B/1.0.0", _cfg(sources={"A": "1.0.0"}), _RIPPLES)
    _register(db, "C", "1.0.0", "pond", "ponds/C/1.0.0", _cfg(sources={"A": "1.0.0"}), _RIPPLES)
    _register(db, "D", "1.0.0", "outlet", "ponds/D/1.0.0",
              _cfg(sources={"B": "1.0.0", "C": "1.0.0"}), _RIPPLES)
    return Driver(db, tmp_path, "http://x", NoopLauncher())


def test_repair_graph_helpers():
    from duckstring.catchment.driver import _connectivity_gap, _descendants, _topo_order

    children = {"A": {"B", "C"}, "B": {"D"}, "C": {"D"}, "D": set()}
    assert _descendants(["A"], children) == {"B", "C", "D"}
    assert _connectivity_gap({"A", "B", "D"}, children) is None       # path A→B→D inside the set
    assert _connectivity_gap({"A", "D"}, children) == ("A", "D")      # only via unselected B/C → gap
    assert _topo_order({"A", "B", "D"}, {"A": set(), "B": {"A"}, "D": {"B"}}) == ["A", "B", "D"]


def test_repair_rejects_disconnected_set(tmp_path):
    d = _diamond(tmp_path)
    with pytest.raises(ValueError, match="disconnected"):
        d.repair([("A", 1), ("D", 1)])  # B/C skipped → D would rebuild from stale parents


def test_repair_downstream_expands_and_quiesces(tmp_path):
    d = _diamond(tmp_path)
    plan = d.repair([("A", 1)], downstream=True)
    assert set(plan["scope"]) == {"A@1", "B@1", "C@1", "D@1"}
    assert plan["scope"][0] == "A@1" and plan["scope"][-1] == "D@1"  # topological
    # Every scope Pond is marked repairing (blocked from normal demand); the root is released (running).
    assert all(d.state.pond_states[k].repairing for k in ("A@1", "B@1", "C@1", "D@1"))
    assert "A@1" in d._repair["released"] and "B@1" not in d._repair["released"]


def test_repair_releases_children_as_parents_finish(tmp_path):
    d = _diamond(tmp_path)
    d.repair([("A", 1), ("B", 1), ("D", 1)])  # connected: A→B→D
    assert d._repair["released"] == {"A@1"}
    # Simulate A's repair run completing → B is released (D still waits on B).
    d._advance_repair("A@1", _now())
    assert "B@1" in d._repair["released"] and "D@1" not in d._repair["released"]
    assert not d.state.pond_states["A@1"].repairing  # A done → unblocked
    # B completes → D released; D completes → plan done.
    d._advance_repair("B@1", _now())
    assert "D@1" in d._repair["released"]
    d._advance_repair("D@1", _now())
    assert d._repair is None  # the whole scope rebuilt


def test_a_stalled_repair_runs_its_failed_steps_again_when_asked(tmp_path):
    """A repair step that failed (a Rebuild that ran out of disk, in the attention showcase) left the repair "in
    progress" for good: its scope waited as repairing, and another repair was refused. Asking again now retries the
    failed steps; a repair still making progress is refused as before."""
    d = _diamond(tmp_path)
    d.repair([("A", 1)], downstream=True)
    f = d.state.pond_states["A@1"].start_f.isoformat()
    d.on_event("A@1", {"kind": "failed", "f": f, "ripple": "r1", "status": "failed", "error": "No space left"})
    assert d.state.pond_states["A@1"].is_failed
    again = d.repair([("A", 1)], downstream=True)
    assert again["retried"] == ["A@1"]
    ps = d.state.pond_states["A@1"]
    assert not ps.is_failed and ps.repairing and ps.start_f > ps.end_f  # rebuilding again
    with pytest.raises(ValueError, match="in progress"):
        d.repair([("A", 1)], downstream=True)  # nothing has failed: refused
    d._advance_repair("A@1", _now())
    assert d._repair["released"] >= {"B@1", "C@1"}
    # A failed step runs again while another is still going (B failed, C still rebuilding).
    d.state.pond_states["B@1"].is_failed = True
    assert d.repair([("A", 1)], downstream=True)["retried"] == ["B@1"]
    assert not d.state.pond_states["B@1"].is_failed and "C@1" in d._repair["released"]


# ─── Draw versions: [sources] pins on a drawn Pond check against the upstream's real version ──────────


def _draw_version(d, key="sales@1"):
    return next(p["version"] for p in d.status()["ponds"] if p["id"] == key)


def _check_sink_pin(d, pin):
    from duckstring.catchment.routes.deploy import _check_version_contracts

    _check_version_contracts(d.db, -1, "snk", "1.0.0", _cfg({"sales": pin}, kind="outlet"))


def test_draw_records_the_upstream_version_it_was_added_with(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1, version="1.4.0")
    assert _draw_version(d) == "1.4.0"
    _check_sink_pin(d, "1.2.0")  # satisfied by the upstream's 1.4.0
    with pytest.raises(ValueError, match="selected version is 1.4.0"):
        _check_sink_pin(d, "1.5.0")


def test_draw_version_follows_the_upstream_and_survives_reload(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)  # upstream unknown at add time
    assert _draw_version(d) == "1.0.0"
    d.observe_remote("sales@1", _now(), version="1.3.0")
    assert _draw_version(d) == "1.3.0"
    _check_sink_pin(d, "1.3.0")
    d2 = Driver(d.db, tmp_path, "http://x", NoopLauncher())  # restart
    assert _draw_version(d2) == "1.3.0"


def test_draw_version_ignores_another_major(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1, version="2.0.0")  # wrong major → placeholder
    assert _draw_version(d) == "1.0.0"
    d.observe_remote("sales@1", _now(), version="2.1.0")
    assert _draw_version(d) == "1.0.0"


def test_poller_records_the_upstream_version(tmp_path):
    d = _driver(tmp_path)
    d.create_duct("up", "http://up", None)
    d.add_duct_pond("up", "sales", 1)

    def handler(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"ponds": [
                {"name": "sales", "major": 1, "version": "1.6.2", "end_f": None, "status": "idle"}
            ], "edges": []})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    asyncio.run(poll_once(d, tmp_path, client))
    asyncio.run(client.aclose())
    assert _draw_version(d) == "1.6.2"


def test_a_restart_resumes_the_repair_it_interrupted(tmp_path):
    """The repair plan lived only in memory: after a restart its Ponds stayed marked repairing, blocked for good."""
    d = _diamond(tmp_path)
    d.repair([("A", 1)], downstream=True)
    d._advance_repair("A@1", _now())  # A rebuilt; B and C under way, D waiting
    d2 = Driver(d.db, tmp_path, "http://x", NoopLauncher())
    assert d2._repair is not None and d2._repair["scope"] == {"B@1", "C@1", "D@1"}
    assert d2._repair["released"] == {"B@1", "C@1"}
    assert not d2.state.pond_states["A@1"].repairing
