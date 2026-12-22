"""Tests for Catchment/Pond resource settings, active-only rollups, 3-run traces, and endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from duckstring.catchment.app import create_app
from duckstring.catchment.db import connect, migrate
from duckstring.catchment.driver import Driver
from duckstring.catchment.launcher import NoopLauncher
from duckstring.catchment.resources import RECORDS_SCOPE
from duckstring.catchment.routes.deploy import _register

_CFG = {"sources": {}, "immediate_retries": 0, "source_retries": 0, "windows": [], "kind": "inlet"}


def _deploy_pond(db, name: str, memory_bytes: int | None = None) -> None:
    _register(db, name, "1.0.0", "inlet", f"ponds/{name}/1.0.0", _CFG,
              [{"func": "f", "name": "step", "parents": [], "memory": memory_bytes}])


def test_catchment_and_pond_resource_overrides_persist(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _deploy_pond(db, "alpha", memory_bytes=1 * 10**9)
    d = Driver(db, tmp_path, "http://test", NoopLauncher())

    res = d.set_resources(run_slots=2, memory_budget="4GB")
    assert res["run_slots"] == 2
    assert res["run_slots_overridden"] is True
    assert res["memory_budget_bytes"] == 4 * 10**9
    assert res["memory_budget_overridden"] is True
    assert res["slot_bytes"] == 2 * 10**9
    assert d.state.ponds["alpha@1"].slot_need == 0.5  # 1 GB of a 2 GB slot: it takes only what it declares

    # Override alpha's memory to 3.5 GB -> needs 2 of 2 slots on a 4 GB / 2-slot box
    d.set_duck("alpha@1", memory_bytes=3_500_000_000)
    assert d.state.ponds["alpha@1"].slot_need == 2
    assert d._memory_status("alpha@1")["override_bytes"] == 3_500_000_000
    assert d._memory_status("alpha@1")["effective_bytes"] == 3_500_000_000

    # Reload into a fresh Driver: overrides survive restart
    d2 = Driver(db, tmp_path, "http://test", NoopLauncher())
    assert d2.run_slots == 2
    assert d2.memory_budget == 4 * 10**9
    assert d2.state.ponds["alpha@1"].slot_need == 2

    # Clear just memory override -> reverts to declared 1 GB (half a slot)
    d2.set_duck("alpha@1", clear_memory=True)
    assert d2.state.ponds["alpha@1"].slot_need == 0.5
    assert d2._memory_status("alpha@1")["override_bytes"] is None
    assert d2._memory_status("alpha@1")["declared_bytes"] == 1 * 10**9

    # Reset Catchment overrides
    res2 = d2.set_resources(reset_run_slots=True, reset_memory_budget=True)
    assert res2["run_slots_overridden"] is False
    assert res2["memory_budget_overridden"] is False


def test_last_3_run_traces_concurrent_catchment_rollup_and_records(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _deploy_pond(db, "alpha")
    _deploy_pond(db, "beta")
    d = Driver(db, tmp_path, "http://test", NoopLauncher())

    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    base = now_utc - timedelta(minutes=40)
    # Run 4 runs on alpha so trace pruning keeps only the last 3
    for i in range(4):
        f = (base + timedelta(minutes=i * 10)).isoformat()
        pv_id = d.meta["alpha@1"]["version_id"]
        db.execute(
            "INSERT INTO pond_run (pond_version_id, f, started_at, status) VALUES (?, ?, ?, 'running')",
            (pv_id, f, f),
        )
        db.commit()
        t1 = (base + timedelta(minutes=i * 10, seconds=15)).isoformat()
        t2 = (base + timedelta(minutes=i * 10, seconds=30)).isoformat()
        d.on_event("alpha@1", {
            "kind": "resource_sample", "f": f,
            "resources": {"sampled_at": t1, "memory_bytes": (i + 1) * 200_000_000, "cpu_percent": 20.0 + i * 5},
        })
        if i == 3:
            # Concurrent Records Postgres sample during run #3
            d.resources.record_process_sample(
                db, RECORDS_SCOPE, "pg-1", 300_000_000, 10.0,
                now=base + timedelta(minutes=i * 10, seconds=15),
            )
        d.on_event("alpha@1", {
            "kind": "run_completed", "f": f, "changed": True,
            "resources": {
                "peak_memory_bytes": (i + 1) * 250_000_000,
                "mean_memory_bytes": (i + 1) * 200_000_000,
                "min_memory_bytes": (i + 1) * 150_000_000,
                "peak_cpu_percent": 30.0 + i * 5,
                "mean_cpu_percent": 20.0 + i * 5,
                "min_cpu_percent": 10.0,
                "emitted_samples": 1,
                "samples": [{"t": t2, "memory_bytes": (i + 1) * 250_000_000, "cpu_percent": 30.0 + i * 5}],
            },
        })

    pr = d.pond_resources("alpha@1")
    # Pruned to 3 most recent runs
    assert len(pr["traces"]) == 3
    assert pr["traces"][0]["f"] == (base + timedelta(minutes=30)).isoformat()
    assert pr["traces"][-1]["f"] == (base + timedelta(minutes=10)).isoformat()

    # Run history exposes per-run resource summaries
    hist = d.run_history("alpha@1", lineage=False, ripples=False, limit=10)
    assert hist[0]["peak_memory_bytes"] == 1_000_000_000
    assert hist[0]["mean_cpu_percent"] == 35.0

    # Catchment rollups exist for day, month, year and captured concurrent alpha + #records peak
    cr = d.catchment_resources()
    day_rows = cr["rollups"]["day"]
    assert len(day_rows) >= 1
    assert max(r["max_memory_bytes"] for r in day_rows) >= 1_100_000_000
    assert len(cr["rollups"]["month"]) == 1
    assert len(cr["rollups"]["year"]) == 1
    assert len(cr["records_rollups"]["day"]) == 1

    # Reconstructed recent timeline sums alpha + #records in the overlapping 15s bucket
    overlap = [b for b in cr["recent"] if RECORDS_SCOPE in b["by_scope"] and "alpha@1" in b["by_scope"]]
    assert len(overlap) == 1
    assert overlap[0]["memory_bytes"] == 1_100_000_000


def test_resources_http_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKSTRING_DISABLE_DUCKS", "1")
    app = create_app(tmp_path / "root")
    with TestClient(app) as client:
        r = client.get("/api/catchment/resources")
        assert r.status_code == 200
        body = r.json()
        assert "run_slots" in body
        assert "memory_budget_bytes" in body
        assert "rollups" in body

        r2 = client.put("/api/catchment/resources", json={"run_slots": 3, "memory_budget": "6GB"})
        assert r2.status_code == 200
        assert r2.json()["run_slots"] == 3
        assert r2.json()["memory_budget_bytes"] == 6 * 10**9

        r3 = client.put("/api/catchment/resources", json={"reset_run_slots": True, "reset_memory_budget": True})
        assert r3.status_code == 200
        assert r3.json()["run_slots_overridden"] is False


def _run_row(db, vid: int, f: str) -> None:
    db.execute("INSERT INTO pond_run (pond_version_id, f, started_at, status) VALUES (?, ?, ?, 'running')",
               (vid, f, f))


def test_run_history_can_be_deleted_after_samples_and_samples_go_with_it(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _deploy_pond(db, "alpha")
    d = Driver(db, tmp_path, "http://test", NoopLauncher())
    vid = d.meta["alpha@1"]["version_id"]
    f = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    _run_row(db, vid, f)
    d.resources.record_duck_sample(db, "alpha@1", vid, f, f, 100, 1.0)
    assert db.execute("SELECT COUNT(*) FROM pond_run_sample").fetchall()[0][0] == 1
    d.wipe_history("alpha@1")  # raised a FOREIGN KEY error before
    assert db.execute("SELECT COUNT(*) FROM pond_run_sample").fetchall()[0][0] == 0


def test_a_sample_without_its_run_is_ignored_and_replays_count_once(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _deploy_pond(db, "alpha")
    d = Driver(db, tmp_path, "http://test", NoopLauncher())
    vid = d.meta["alpha@1"]["version_id"]
    f = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    # No pond_run row: neither raised into the event nor recorded.
    d.on_event("alpha@1", {"kind": "resource_sample", "f": f,
                           "resources": {"sampled_at": f, "memory_bytes": 100, "cpu_percent": 1.0}})
    assert db.execute("SELECT COUNT(*) FROM pond_run_sample").fetchall()[0][0] == 0
    _run_row(db, vid, f)
    for _ in range(2):  # a replayed event
        d.resources.record_duck_sample(db, "alpha@1", vid, f, f, 100, 1.0)
    summary = {"peak_memory_bytes": 200, "mean_memory_bytes": 150, "min_memory_bytes": 100,
               "peak_cpu_percent": 50.0, "mean_cpu_percent": 20.0, "min_cpu_percent": 5.0, "emitted_samples": 1}
    for _ in range(2):
        d.resources.record_duck_run_finish(db, "alpha@1", "alpha", 1, vid, f,
                                           datetime(2026, 1, 1, 0, 0, 20, tzinfo=timezone.utc), summary,
                                           duration_s=20.0)
    day = d.resources.rollups_for(db, "alpha@1")["day"][0]
    assert day["samples"] == 2 and day["runs"] == 1
    assert day["active_seconds"] == 20.0  # 15 from the tick, the remaining 5 at the Run's mean
    assert day["max_memory_bytes"] == 200


def test_set_duck_changes_only_the_fields_named_and_null_clears_one(tmp_path):
    db = connect(tmp_path / "duck.db")
    migrate(db)
    _deploy_pond(db, "alpha")
    d = Driver(db, tmp_path, "http://test", NoopLauncher())
    d.set_duck("alpha@1", flock_mode="always", oom_policy="fail")
    d.set_duck("alpha@1", flock_engine="athena")
    o = d.duck_overrides["alpha@1"]
    assert (o["flock_mode"], o["oom_policy"], o["flock_engine"]) == ("always", "fail", "athena")
    d.set_duck("alpha@1", flock_engine=None)
    o = d.duck_overrides["alpha@1"]
    assert (o["flock_mode"], o["oom_policy"], o["flock_engine"]) == ("always", "fail", None)


def test_the_duck_monitor_ends_every_run_it_began():
    from duckstring.duck.__main__ import _RunResourceMonitor
    from duckstring.duck.core import Event

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    f1, f2, f3 = t0, t0 + timedelta(seconds=1), t0 + timedelta(seconds=2)
    m = _RunResourceMonitor()
    for f in (f1, f2, f3):
        m.begin(f)
    done = Event(kind="run_completed", f=f2)
    m.settle([done], idle=False)  # f1 was coalesced into f2: it never completes on its own
    assert done.resources is not None and done.resources["peak_memory_bytes"] > 0
    assert list(m._runs) == [f3]
    m.settle([Event(kind="released", f=f3)], idle=False)
    assert not m.active()
    m.begin(f1)
    m.settle([], idle=True)
    assert not m.active()


def test_catchment_settings_sets_and_resets_the_run_slots_and_budget(live_catchment):
    import httpx
    from typer.testing import CliRunner

    from duckstring.cli import catchment as cli_catchment

    out = CliRunner().invoke(cli_catchment.app, ["settings", "--run-slots", "2", "--memory-budget", "4GB"])
    assert out.exit_code == 0, out.output
    assert "memory:     4.0 GB, 2 run slots of 2.0 GB" in out.output
    got = httpx.get(f"{live_catchment}/api/catchment/resources", timeout=5.0).json()
    assert (got["run_slots"], got["memory_budget_bytes"]) == (2, 4 * 10**9)
    out = CliRunner().invoke(cli_catchment.app, ["settings", "--run-slots", "default"])
    assert out.exit_code == 0, out.output
    assert "(default) run slots" in out.output
    assert CliRunner().invoke(cli_catchment.app, ["settings", "--run-slots", "two"]).exit_code == 1


def test_duck_set_sends_only_the_memory_override(dev_catchment, mock_post, mock_get):
    from typer.testing import CliRunner

    from duckstring.cli import duck as cli_duck

    mock_get.return_value.json.return_value = {
        "duck_target": "catchment", "flock_mode": "off", "memory_bytes": 2 * 10**9,
        "override": {"memory_bytes": 2 * 10**9}, "declared": {}}
    out = CliRunner().invoke(cli_duck.app, ["set", "sales", "--memory", "2GB"])
    assert out.exit_code == 0, out.output
    assert mock_post.call_args.kwargs["json"] == {"memory_bytes": "2GB", "clear": False, "clear_memory": False}
    assert "memory: 2.0 GB (override)" in out.output
    out = CliRunner().invoke(cli_duck.app, ["set", "sales", "--clear-memory"])
    assert out.exit_code == 0, out.output
    assert mock_post.call_args.kwargs["json"] == {"clear": False, "clear_memory": True}
