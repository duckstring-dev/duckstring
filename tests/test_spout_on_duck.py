"""Spouts delivered by their Source's Duck (lean-catchment part 2): while the Source's Duck is alive, the Catchment
sends it the delivery (with the references' values resolved here), the Duck delivers from its local publish and reports
a ``spout`` event, and the Spout's Run completes through the usual path. A failure falls back to the Catchment, a
silent Duck's delivery is taken back, and one never reported fails the Spout."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import duckdb
import pytest

from duckstring.catchment import driver as driver_mod
from duckstring.catchment.db import connect, migrate
from duckstring.catchment.driver import Driver, _now
from duckstring.catchment.egress_worker import _drain
from duckstring.catchment.launcher import NoopLauncher
from duckstring.catchment.registry import pond_data_dir
from duckstring.catchment.routes.deploy import _register
from duckstring.egress.deliver import deliver_spout

pytestmark = pytest.mark.timeout(20)

UTC = timezone.utc
_CFG = {"sources": {}, "immediate_retries": 0, "source_retries": 0, "kind": "outlet"}
_F = datetime(2026, 6, 1, tzinfo=UTC)
_SKEY = "sales#file@1"


class _LiveDucks(NoopLauncher):
    """Every Duck is running, on this machine."""

    manages_processes = True

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.remote = False

    def is_running(self, pond_key: str) -> bool:
        return True

    def on_this_machine(self, duck) -> bool:
        return not self.remote


def _driver(tmp_path, dest, launcher=None):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _register(db, "sales", "1.0.0", "outlet", "ponds/sales/1.0.0", _CFG, [{"func": "f", "name": "agg", "parents": []}])
    d = Driver(db, tmp_path, "http://x", launcher or _LiveDucks())
    data_dir = pond_data_dir(tmp_path, "sales", 1).root
    data_dir.mkdir(parents=True, exist_ok=True)
    duckdb.connect().execute(f"COPY (SELECT 1 AS id, 10 AS amt) TO '{data_dir / 'revenue.parquet'}' (FORMAT PARQUET)")
    d.add_spout("sales@1", "file", None, dest, "full")
    d.state.pond_states["sales@1"].end_f = _F  # the Source completed a Run
    d.last_seen["sales@1"] = _now()  # and its Duck has just polled
    return d


def _deliveries(d):
    return [j for j in d.jobs.get("sales@1", []) if j["kind"] == "deliver"]


def _dispatch(d):
    d.scheduler_tick()  # the Spout's standing Wake starts its Run
    return d.take_spout_jobs()  # what the egress worker would deliver here


def _history(d):
    return [r["status"] for r in d.run_history(_SKEY, lineage=False, ripples=False, limit=10)]


def test_the_sources_duck_delivers_with_the_catchments_values(tmp_path, monkeypatch):
    from duckstring.egress import credentials

    out = tmp_path / "out"
    monkeypatch.setenv("SPOUT_DIR", str(out))
    d = _driver(tmp_path, "file://${env:SPOUT_DIR}")
    assert _dispatch(d) == []  # not the egress worker's
    [job] = _deliveries(d)
    assert job["credentials"] == {"env:SPOUT_DIR": str(out)}
    d.jobs["sales@1"] = []  # the Duck takes it
    monkeypatch.delenv("SPOUT_DIR")  # the Duck's machine doesn't have it: the Catchment's value is used
    monkeypatch.setattr(credentials, "_resolved", {})
    credentials.add_resolved(job["credentials"])
    deliver_spout(tmp_path, job["job"])
    assert (out / "revenue.parquet").exists()
    assert _history(d) == ["running"]
    payload = {"kind": "spout", "spout": _SKEY, "f": job["job"]["f"], "status": "success"}
    d.on_event("sales@1", payload)
    assert _history(d) == ["success"] and not d._duck_deliveries
    d.on_event("sales@1", payload)  # a replay changes nothing
    assert _history(d) == ["success"]


def test_a_delivery_the_duck_fails_is_delivered_from_the_catchment(tmp_path):
    out = tmp_path / "out"
    d = _driver(tmp_path, f"file://{out}")
    _dispatch(d)
    [job] = _deliveries(d)
    d.jobs["sales@1"] = []
    d.on_event("sales@1", {"kind": "spout", "spout": _SKEY, "f": job["job"]["f"], "status": "failed",
                           "error": "connection refused"})
    assert _history(d) == ["running"]  # not failed: the Catchment tries
    asyncio.run(_drain(d, tmp_path))
    assert (out / "revenue.parquet").exists() and _history(d) == ["success"]
    assert not _deliveries(d)
    # And the next delivery of this Spout stays here for a while.
    d.state.pond_states["sales@1"].end_f = _F + timedelta(days=1)
    assert [j["spout_key"] for j in _dispatch(d)] == [_SKEY] and not _deliveries(d)


def test_a_silent_ducks_delivery_is_taken_back(tmp_path):
    out = tmp_path / "out"
    d = _driver(tmp_path, f"file://{out}")
    _dispatch(d)
    assert _deliveries(d)  # queued for it, never collected
    d.last_seen["sales@1"] = _now() - timedelta(minutes=5)
    d.scheduler_tick()
    assert not _deliveries(d) and not d._duck_deliveries
    asyncio.run(_drain(d, tmp_path))
    assert (out / "revenue.parquet").exists() and _history(d) == ["success"]


def test_a_delivery_never_reported_fails_the_spout(tmp_path, monkeypatch):
    d = _driver(tmp_path, f"file://{tmp_path / 'out'}")
    _dispatch(d)
    d.jobs["sales@1"] = []
    monkeypatch.setattr(driver_mod, "_DUCK_DELIVERY_TIMEOUT", timedelta(0))
    d.scheduler_tick()
    assert _history(d) == ["failed"]
    assert "didn't report the delivery" in d.run_history(_SKEY, lineage=False, ripples=False, limit=1)[0]["error"]


def test_a_duck_delivering_isnt_reaped(tmp_path, monkeypatch):
    monkeypatch.setattr(driver_mod, "_REAP_GRACE", timedelta(0))
    d = _driver(tmp_path, f"file://{tmp_path / 'out'}")
    _dispatch(d)
    d.jobs["sales@1"] = []  # collected
    d.scheduler_tick()
    d.scheduler_tick()
    assert not any(j["kind"] == "shutdown" for j in d.jobs.get("sales@1", []))


@pytest.mark.parametrize("dest, remote, on_duck", [
    ("file:///tmp/x", False, True),
    ("file:///tmp/x", True, False),  # another machine's disk
    ("s3://bucket/p", True, True),
    ("records:", False, False),  # the Catchment's own PostgreSQL
])
def test_which_spouts_a_duck_delivers(tmp_path, dest, remote, on_duck):
    launcher = _LiveDucks()
    launcher.remote = remote
    d = _driver(tmp_path, "file:///tmp/x", launcher)
    assert d._delivers_on_duck(_SKEY, "sales@1", {"destination": dest}) is on_duck


def test_never_and_a_dead_duck_keep_delivery_here(tmp_path, monkeypatch):
    d = _driver(tmp_path, "file:///tmp/x")
    assert d._delivers_on_duck(_SKEY, "sales@1", {"destination": "s3://b/p"})
    monkeypatch.setenv("DUCKSTRING_SPOUTS_ON_DUCKS", "never")
    assert not d._delivers_on_duck(_SKEY, "sales@1", {"destination": "s3://b/p"})
    monkeypatch.delenv("DUCKSTRING_SPOUTS_ON_DUCKS")
    d.last_seen["sales@1"] = _now() - timedelta(minutes=5)
    assert not d._delivers_on_duck(_SKEY, "sales@1", {"destination": "s3://b/p"})
    (tmp_path / "n").mkdir()
    no_ducks = _driver(tmp_path / "n", "file:///tmp/x", NoopLauncher())
    assert not no_ducks._delivers_on_duck(_SKEY, "sales@1", {"destination": "s3://b/p"})


def test_a_real_duck_delivers_its_spout(tmp_path_factory, monkeypatch):
    """A real Catchment and Duck, with the Catchment's own delivery broken: the Spout lands, so the Duck did it."""
    import io
    import time
    import zipfile

    import httpx

    from duckstring.catchment import egress_worker
    from tests.test_runtime import _free_port, _serve

    def broken(*a, **kw):
        raise AssertionError("delivered on the Catchment")

    monkeypatch.setattr(egress_worker, "_egress_spout", broken)
    root = tmp_path_factory.mktemp("root")
    out = tmp_path_factory.mktemp("out") / "landed"
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    monkeypatch.delenv("DUCKSTRING_DISABLE_DUCKS", raising=False)
    monkeypatch.setenv("DUCKSTRING_CATCHMENT_URL", url)
    server, thread = _serve(root, port)
    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("pond.toml", '[pond]\nname = "sales"\nversion = "1.0.0"\ntype = "inlet"\n')
            zf.writestr("src/pond.py", "from duckstring import ripple\n\n@ripple\ndef agg(pond):\n"
                                       "    pond.write_table('revenue', pond.con.sql('SELECT 1 AS id, 42 AS amt'))\n")
        r = httpx.post(f"{url}/api/deploy", files={"pond": ("pond.zip", buf.getvalue(), "application/zip")},
                       data={"name": "sales", "version": "1.0.0", "type": "inlet"}, timeout=15.0)
        assert r.status_code == 200, r.text
        r = httpx.post(f"{url}/api/ponds/sales/spouts", json={"destination": f"file://{out}"}, timeout=5.0)
        assert r.status_code == 200, r.text
        httpx.post(f"{url}/api/ponds/sales/refresh", timeout=5.0)
        landed = out / "revenue.parquet"
        driver = server.config.app.state.driver
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline and not (landed.exists() and _history(driver) == ["success"]):
            time.sleep(0.25)
        assert duckdb.connect().execute(f"SELECT id, amt FROM read_parquet('{landed}')").fetchall() == [(1, 42)]
        assert _history(driver) == ["success"]
    finally:
        server.should_exit = True
        thread.join(timeout=5)
