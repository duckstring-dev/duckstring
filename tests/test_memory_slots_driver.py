"""The Driver's half of memory slots (plans/memory-budget.md): the budget and slot count from the environment,
DuckDB's limit on each ``begin_run`` job, a Ripple's declared memory, the out-of-memory retry with every slot,
and the waiting status."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from duckstring.catchment.db import connect, migrate
from duckstring.catchment.driver import Driver
from duckstring.catchment.launcher import NoopLauncher
from duckstring.catchment.routes.deploy import _register

pytestmark = pytest.mark.timeout(5)

_CFG = {"sources": {}, "immediate_retries": 0, "source_retries": 0, "windows": [], "kind": "inlet"}
OOM = "OutOfMemoryException: Out of Memory Error: could not allocate block of size 256.0 KiB"


def _driver(tmp_path, monkeypatch, slots="2", budget="8GB", ponds=(("a", None), ("b", None), ("c", None))):
    monkeypatch.setenv("DUCKSTRING_RUN_SLOTS", slots)
    monkeypatch.setenv("DUCKSTRING_MEMORY_BUDGET", budget)
    db = connect(tmp_path / "duck.db")
    migrate(db)
    for name, memory in ponds:
        _register(db, name, "1.0.0", "inlet", f"ponds/{name}/1.0.0", _CFG,
                  [{"func": "f", "name": "r", "parents": [], "memory": memory}])
    return Driver(db, tmp_path, "http://x", NoopLauncher())


def _begin(d, pond):
    return [j for j in d.jobs.get(pond, []) if j.get("kind") == "begin_run"]


def _finish(d, pond):
    f = d.state.pond_states[pond].start_f.isoformat()
    d.on_event(pond, {"kind": "ripple", "f": f, "ripple": "r", "status": "success"})
    d.on_event(pond, {"kind": "run_completed", "f": f})


def test_a_lone_run_gets_its_slots_worth_of_duckdb_memory(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch)
    d.refresh_now("a@1")
    job = _begin(d, "a@1")[0]
    assert job["memory_limit"] == "4000MB"  # one 4 GB slot: the other is kept for b or c
    assert job["idle_memory"] == "256MB"
    d.refresh_now("b@1")
    assert _begin(d, "b@1")[0]["memory_limit"] == "4000MB"  # and b, refreshed later, finds it


def test_the_only_pond_on_the_machine_gets_all_of_it(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch, ponds=(("a", None),))
    d.refresh_now("a@1")
    assert _begin(d, "a@1")[0]["memory_limit"] == "8000MB"


def test_no_slots_configured_sends_no_limit(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch, slots="0")
    d.refresh_now("a@1")
    assert _begin(d, "a@1")[0]["memory_limit"] is None
    assert d.status()["ponds"][0]["memory"] is None


def test_declared_memory_is_the_whole_runs_and_takes_the_slots_that_cover_it(tmp_path, monkeypatch):
    # 4 GB slots: 3 GB takes three quarters of one, 5 GB needs two, more than the machine asks for every slot
    d = _driver(tmp_path, monkeypatch, slots="4", budget="16GB",
                ponds=(("a", 5 * 10**9), ("b", None), ("c", 3 * 10**9), ("d", 40 * 10**9)))
    assert [d.state.ponds[p].slot_need for p in ("a@1", "b@1", "c@1", "d@1")] == [2, 1, 0.75, 4]
    d.refresh_now("b@1")  # b takes one slot... and, alone, the spare ones, less one kept while a has demand
    d.refresh_now("a@1")
    a_job = _begin(d, "a@1")
    if not a_job:  # a waits for its two slots, and says so
        st = {p["id"]: p for p in d.status()["ponds"]}["a@1"]
        assert st["status"] == "waiting" and st["memory"]["need"] == 2 and st["memory"]["position"] == 1
        _finish(d, "b@1")
        a_job = _begin(d, "a@1")
    slots = d.state.pond_states["a@1"].slots
    assert slots >= 2 and a_job[0]["memory_limit"] == f"{slots * 4000}MB"  # DuckDB gets all of it: nothing subtracted


def test_a_pond_waiting_for_memory_reports_it_and_its_place(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch, slots="1")
    for pond in ("a@1", "b@1", "c@1"):
        d.refresh_now(pond)
    st = {p["id"]: p for p in d.status()["ponds"]}
    assert st["a@1"]["status"] == "running" and st["a@1"]["memory"]["slots"] == 1
    assert (st["b@1"]["status"], st["b@1"]["memory"]["position"]) == ("waiting", 1)
    assert (st["c@1"]["status"], st["c@1"]["memory"]["position"]) == ("waiting", 2)
    _finish(d, "a@1")
    st = {p["id"]: p for p in d.status()["ponds"]}
    assert st["b@1"]["status"] == "running" and st["c@1"]["memory"]["position"] == 1


def test_running_out_of_memory_is_retried_once_with_every_slot(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch, slots="2")
    d.refresh_now("a@1")
    d.refresh_now("b@1")
    f = d.state.pond_states["a@1"].start_f.isoformat()
    d.jobs["a@1"] = []
    d.on_event("a@1", {"kind": "failed", "f": f, "ripple": "r", "error": OOM})
    ps = d.state.pond_states["a@1"]
    assert not ps.is_failed and not ps.is_blocked  # not a failure: a retry, outside the failure budget
    assert ps.slot_exclusive or ps.slots == 2  # it asks for every slot (and has them once b is done)
    if not _begin(d, "a@1"):
        _finish(d, "b@1")  # b drains; a gets the machine
    assert _begin(d, "a@1")[0]["memory_limit"] == "8000MB"
    status = db_status(d)
    assert status == [("failed", OOM + "; retrying with every memory slot")]

    f2 = d.state.pond_states["a@1"].start_f.isoformat()
    d.on_event("a@1", {"kind": "failed", "f": f2, "ripple": "r", "error": OOM})  # fails again, alone
    ps = d.state.pond_states["a@1"]
    assert ps.is_failed
    err = {p["id"]: p for p in d.status()["ponds"]}["a@1"]["error"]
    assert "with every memory slot on the machine to itself" in err


def db_status(d):
    return [tuple(r) for r in d.db.execute(
        "SELECT pr.status, pr.error FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
        "JOIN pond_name pn ON pn.id = pv.pond_name_id WHERE pn.name = 'a' AND pr.status = 'failed'").fetchall()]


def test_a_success_resets_the_memory_retry(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch, slots="2")
    d.refresh_now("a@1")
    f = d.state.pond_states["a@1"].start_f.isoformat()
    d.on_event("a@1", {"kind": "failed", "f": f, "ripple": "r", "error": OOM})
    _finish(d, "a@1")  # the retry succeeds
    assert "a@1" not in d._memory_retry
    d.refresh_now("a@1")
    f = d.state.pond_states["a@1"].start_f.isoformat()
    d.on_event("a@1", {"kind": "failed", "f": f, "ripple": "r", "error": OOM})
    assert not d.state.pond_states["a@1"].is_failed  # a later memory failure gets its retry again


@pytest.mark.parametrize("limit,expected", [
    ("4000000000", 4 * 10**9),  # cgroup v2 with a limit
    ("max", None),  # cgroup v2 without one
    ("9223372036854771712", None),  # cgroup v1 without one
])
def test_the_budget_follows_a_containers_memory_limit(tmp_path, monkeypatch, limit, expected):
    from duckstring.catchment import driver

    (tmp_path / "memory.max").write_text(limit + "\n")
    monkeypatch.setattr(driver, "_CGROUP_MEMORY_FILES", (str(tmp_path / "memory.max"),))
    monkeypatch.delenv("DUCKSTRING_MEMORY_BUDGET", raising=False)
    assert driver._container_memory_limit() == expected
    if expected is not None:  # a 4 GB container on a bigger host: 80% less a quarter (2 GB from 8 GB up)
        assert driver._memory_budget() == int(expected * 0.8) - expected // 4


@pytest.mark.parametrize("memory,budget", [
    (8 * 10**9, int(8e9 * 0.8) - 2 * 10**9),  # 8 GB and up: 80% less 2 GB, as before
    (4 * 10**9, int(4e9 * 0.8) - 10**9),  # smaller: less a quarter
    (2 * 10**9, int(2e9 * 0.8) - 5 * 10**8),
    (10**9, int(1e9 * 0.8) - 25 * 10**7),
    (3 * 10**8, 256 * 10**6),  # never below the least DuckDB is given
])
def test_a_small_machine_keeps_more_of_its_memory_for_ducks(tmp_path, monkeypatch, memory, budget):
    from duckstring.catchment import driver

    (tmp_path / "memory.max").write_text(f"{memory}\n")
    monkeypatch.setattr(driver, "_CGROUP_MEMORY_FILES", (str(tmp_path / "memory.max"),))
    monkeypatch.delenv("DUCKSTRING_MEMORY_BUDGET", raising=False)
    assert driver._memory_budget() == budget


def test_no_cgroup_files_leaves_physical_memory(tmp_path, monkeypatch):
    from duckstring.catchment import driver

    monkeypatch.setattr(driver, "_CGROUP_MEMORY_FILES", (str(tmp_path / "absent"),))
    assert driver._container_memory_limit() is None


def test_a_pond_declaring_less_than_a_slot_takes_only_what_it_declares(tmp_path, monkeypatch):
    # 4 GB slots, two of them: four Ponds declaring 1 GB each fit in one slot's worth, all at once, and each
    # DuckDB gets its declaration (no spare: that goes only to Ponds that took whole slots)
    d = _driver(tmp_path, monkeypatch, ponds=tuple((n, 10**9) for n in "abcd") + (("e", None),))
    assert [d.state.ponds[f"{n}@1"].slot_need for n in "abcde"] == [0.25, 0.25, 0.25, 0.25, 1]
    for n in "abcd":
        d.refresh_now(f"{n}@1")
    assert all(_begin(d, f"{n}@1")[0]["memory_limit"] == "1000MB" for n in "abcd")
    d.refresh_now("e@1")  # the slot the four leave is e's
    assert _begin(d, "e@1")[0]["memory_limit"] == "4000MB"
    st = {p["id"]: p for p in d.status()["ponds"]}
    assert st["a@1"]["memory"]["slots"] == 0.25 and st["a@1"]["memory"]["need"] == 0.25


def test_a_small_declaration_never_falls_below_duckdbs_floor(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch, ponds=(("a", 10**6),))
    assert d.state.ponds["a@1"].slot_need == pytest.approx(256 / 4000)
    d.refresh_now("a@1")
    assert _begin(d, "a@1")[0]["memory_limit"] == "256MB"


def test_idle_ducks_are_stopped_longest_idle_first_when_memory_runs_short(tmp_path, monkeypatch):
    d = _driver(tmp_path, monkeypatch)  # two 4 GB slots
    d.refresh_now("a@1")  # one slot, the other kept while b and c could run: 4 GB + its process in flight
    assert d.state.pond_states["a@1"].slots == 1
    now = datetime.now(timezone.utc)
    d._idle_since.update({"b@1": now - timedelta(seconds=20), "c@1": now - timedelta(seconds=5)})
    d.jobs["b@1"], d.jobs["c@1"] = [], []
    d.physical_memory = 9 * 10**9  # room for both idle Ducks
    d._stop_idle_under_pressure(now)
    assert d.jobs["b@1"] == [] and d.jobs["c@1"] == []
    d.physical_memory = 5 * 10**9  # 4.375 GB usable: 4.15 GB in flight and 0.4 GB idle don't fit
    d._stop_idle_under_pressure(now)
    assert [j["kind"] for j in d.jobs["b@1"]] == ["shutdown"]  # the longest idle goes; that's enough
    assert d.jobs["c@1"] == []
    d._stop_idle_under_pressure(now)  # b, still exiting, isn't sent another
    assert len(d.jobs["b@1"]) == 1
