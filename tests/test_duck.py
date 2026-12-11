"""Tests for the Duck core: it drives a Pond Run to completion, persists to the ledger, and — the
headline — keeps running and buffers events when the Catchment is offline, replaying them on
reconnect. Uses a fake executor (no real DuckDB/ripple code); real execution is covered end-to-end in
test_runtime.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from trickle.io import first_row

from duckstring.duck.core import DuckCore
from duckstring.engine import pond as ledger

UTC = timezone.utc
T0 = datetime(2026, 1, 1, tzinfo=UTC)
STEP = timedelta(milliseconds=100)
SALES = {"daily": [], "tiers": [], "join": ["daily", "tiers"]}
DURS = {"daily": timedelta(seconds=2), "tiers": timedelta(seconds=1), "join": timedelta(seconds=3)}


class FakeRun:
    """Schedules ripple completions after fixed durations and feeds them back to a DuckCore, standing
    in for the executor. ``export_calls`` counts parquet exports (run completions)."""

    def __init__(self, core: DuckCore):
        self.core = core
        self.now = T0
        self.inflight: dict[str, datetime] = {}
        self.export_calls = 0

    def _export(self, f=None, contract=None):
        self.export_calls += 1

    def launch(self, names):
        for n in names:
            self.inflight[n] = self.now + DURS[n]

    def begin(self, f):
        self.launch(self.core.begin_run(f, self.now))

    def run(self, seconds: float):
        for _ in range(int(seconds / 0.1)):
            for name in [n for n, t in self.inflight.items() if t <= self.now]:
                del self.inflight[name]
                self.launch(self.core.ripple_completed(name, self.now, export=self._export))
            self.now += STEP


@pytest.mark.timeout(5)
def test_duck_completes_pond_run(tmp_path):
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    sim = FakeRun(core)
    sim.begin(T0)
    sim.run(10)
    # Run completed: leaf fresh to F, ledger reflects it, parquet exported once.
    assert core.state.states["join"].end_f == T0
    assert ledger.read_pond_end_f(con) == T0
    assert sim.export_calls == 1
    # A run_completed event was buffered for the Catchment.
    assert any(e.kind == "run_completed" and e.f == T0 for e in core.events)


@pytest.mark.timeout(5)
def test_duck_carries_previous_f_then_drops_it(tmp_path):
    """begin_run carries the prior run's freshness (for pond.previous_f) keyed by the run's f; it is
    available while the run is in flight and dropped once the run completes. An unknown run (e.g. a
    ledger-recovered Run with no live begin_run) reports NEVER."""
    from duckstring.engine import NEVER

    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    sim = FakeRun(core)

    prev = T0 - timedelta(seconds=30)
    sim.launch(core.begin_run(T0, sim.now, previous_f=prev))
    assert core.previous_f_for(T0) == prev
    assert core.previous_f_for(T0 + timedelta(seconds=1)) == NEVER  # unknown run → NEVER

    sim.run(10)
    assert core.state.states["join"].end_f == T0  # run completed
    assert core.previous_f_for(T0) == NEVER  # dropped on completion


@pytest.mark.timeout(5)
def test_pipelined_runs_read_disjoint_windows(tmp_path):
    """Two Pond Runs dispatched before the first completes are both sent the Pond's end_f as previous_f.
    The Ripple runs them in order, so the second must read from the first's freshness: otherwise both
    read the same Source changes and a Ripple applying them (the Trickle builder) applies them twice. A
    Rebuild still reads everything."""
    from duckstring.engine import NEVER

    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("src", con, {"event": []})
    f0, f1, f2, f3 = (T0 + timedelta(seconds=s) for s in (0, 1, 2, 3))

    assert core.begin_run(f1, f1, previous_f=f0) == ["event"]
    assert core.previous_f_for(f1, "event") == f0
    assert core.begin_run(f2, f2, previous_f=f0) == []  # pipelined: waits for the Ripple's f1 run
    assert core.ripple_completed("event", f2) == ["event"]  # f1 done, f2 launches
    assert core.previous_f_for(f2, "event") == f1
    assert core.previous_f_for(f2) == f0  # the Pond-level value, as sent

    core.ripple_completed("event", f3)
    assert core.begin_run(f3, f3, previous_f=NEVER, rebuild=True) == ["event"]
    assert core.previous_f_for(f3, "event") == NEVER


@pytest.mark.timeout(5)
def test_duck_contract_violation_aborts_publish(tmp_path):
    """When the output breaks the contract, the Duck's publish (export) raises ContractViolation: the
    Run is NOT completed (last-good stays published), a contract_failed event is buffered for the
    Catchment, and the ledger records the Run failed (so a restart doesn't re-run it)."""
    from duckstring.schema_contract import ContractViolation

    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("src", con, {"event": []})  # single-ripple Pond
    core.begin_run(T0, T0, contract={"event": {"id": "INTEGER", "val": "VARCHAR"}})

    def bad_export(f, contract):
        raise ContractViolation("column 'event.val' was dropped")

    core.ripple_completed("event", T0, export=bad_export)

    assert any(e.kind == "contract_failed" and e.f == T0 and e.ripple == "event" and "val" in (e.error or "")
               for e in core.events)
    assert not any(e.kind == "run_completed" for e in core.events)
    # Nor does it report the Ripple a success: the Catchment would count the Run done and drop the failure.
    assert not any(e.kind == "ripple" for e in core.events)
    assert first_row(con.execute("SELECT status FROM pond_run WHERE f = ?", (T0.isoformat(),)))[0] == "failed"


@pytest.mark.timeout(5)
def test_duck_contract_satisfied_publishes_and_reports_schema(tmp_path):
    """A compatible (superset) output publishes and the published schema rides the run_completed event."""
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("src", con, {"event": []})
    core.begin_run(T0, T0, contract={"event": {"id": "INTEGER"}})
    schema = {"event": {"id": "INTEGER", "val": "VARCHAR"}}  # additive — id kept, val new
    core.ripple_completed("event", T0, export=lambda f, contract: schema)

    rc = next(e for e in core.events if e.kind == "run_completed")
    assert rc.schema == schema


@pytest.mark.timeout(5)
def test_duck_immediate_retry_then_failed_event(tmp_path):
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    # Budget 1: start a Run, finish the roots, then `join` errors.
    core.begin_run(T0, T0, retry_immediately=1)
    core.ripple_completed("daily", T0)
    core.ripple_completed("tiers", T0)
    relaunch = core.ripple_failed("join", T0)
    assert relaunch == ["join"]  # within budget → join is relaunched, the Run continues
    assert any(e.kind == "ripple" and e.ripple == "join" and e.status == "failed" for e in core.events)
    assert not any(e.kind == "failed" for e in core.events)

    # It errors again with the budget spent → the Run gives up and a `failed` event is buffered at F.
    assert core.ripple_failed("join", T0) == []
    failed = [e for e in core.events if e.kind == "failed"]
    assert len(failed) == 1 and failed[0].f == T0 and failed[0].ripple == "join"
    assert ledger.read_pond_end_f(con) is None  # the Run never completed
    # The two attempts carry distinct, ascending retry indices (the trace).
    join_attempts = [e.retry for e in core.events if e.ripple == "join" and e.status == "failed"]
    assert join_attempts == [0, 1]


# a → b → c, a → side, and opt reads a (required) and b (optional).
CHAIN = {"a": [], "b": ["a"], "c": ["b"], "side": ["a"], "opt": ["a", "b"]}


@pytest.mark.timeout(5)
def test_a_run_that_gives_up_leaves_nothing_waiting_on_it(tmp_path):
    """A Ripple failing for good gives up its Run, so the Ripples below it can never reach that freshness. Their
    demand for it went too: otherwise the Duck never went idle, and 30 s later its watchdog reported the Run as
    "stuck", which replaced the Ripple's own error on the Pond (attention FINDINGS 17)."""
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("p", con, CHAIN, optional={"opt": {"b"}})
    assert core.begin_run(T0, T0) == ["a"]
    assert sorted(core.ripple_completed("a", T0)) == ["b", "opt", "side"]  # opt waits on a only
    assert core.ripple_failed("b", T0) == []
    assert core.state.states["c"].demand == []  # c can't reach T0 without b
    core.ripple_completed("side", T0)
    core.ripple_completed("opt", T0)  # a Ripple reading b optionally still runs
    assert core.idle()
    assert [e.kind for e in core.events if e.kind in ("failed", "run_completed")] == ["failed"]

    # The next Run asks every Ripple again and completes.
    assert core.begin_run(T0 + STEP, T0) == ["a"]
    for name in ("a", "b", "side", "opt", "c"):
        core.ripple_completed(name, T0)
    assert core.events[-1].kind == "run_completed" and core.events[-1].f == T0 + STEP


@pytest.mark.timeout(5)
def test_a_run_giving_up_keeps_the_runs_pipelined_behind_it(tmp_path):
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("p", con, CHAIN, optional={"opt": {"b"}})
    t1 = T0 + STEP
    core.begin_run(T0, T0)
    core.ripple_completed("a", T0)
    core.begin_run(t1, T0)  # a second Run, dispatched while the first is in flight
    assert core.ripple_failed("b", T0) == []
    assert core.state.states["c"].demand == [t1]  # only the failed Run's demand went
    for name in ("side", "opt", "a"):
        core.ripple_completed(name, T0)
    for name in ("b", "side", "opt", "c"):
        core.ripple_completed(name, T0)
    assert core.idle() and core.events[-1].kind == "run_completed" and core.events[-1].f == t1


@pytest.mark.timeout(5)
def test_a_replaced_duck_gives_up_without_retrying(tmp_path):
    """A Duck told its version was replaced (a redeploy) doesn't spend immediate retries on the old code: the Run
    gives up at once and the Catchment runs it again on the new version (attention FINDINGS 8)."""
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    core.begin_run(T0, T0, retry_immediately=2)
    core.ripple_completed("daily", T0)
    core.ripple_completed("tiers", T0)
    core.replaced = True
    assert core.ripple_failed("join", T0) == []
    assert [e.kind for e in core.events if e.ripple == "join"] == ["failed"] and core.idle()


@pytest.mark.timeout(5)
def test_a_replaced_duck_hands_back_the_runs_it_has_not_started(tmp_path):
    """A redeploy left a busy Duck working through every Run it had taken, on the old code (attention FINDINGS 5).
    Told it was replaced, it keeps the Run in progress and hands back the ones no Ripple has started."""
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    fs = [T0 + timedelta(minutes=i) for i in range(4)]
    for f in fs:
        core.begin_run(f, T0)
    core.ripple_completed("daily", T0)
    core.ripple_completed("tiers", T0)  # the Run at fs[0] is in progress (join); fs[1] has started daily and tiers
    started = {s.start_f for s in core.state.states.values()}
    assert fs[1] in started and fs[2] not in started
    core.events.clear()
    assert core.release_unstarted(T0) == fs[2:]
    assert [(e.kind, e.f) for e in core.events] == [("released", f) for f in fs[2:]]
    assert all(t <= fs[1] for s in core.state.states.values() for t in s.demand)
    core.ripple_completed("join", T0)  # fs[0] done; fs[1] goes on to the end, and then the Duck is idle
    for name in ("daily", "tiers", "join"):
        if core.state.states[name].is_running:
            core.ripple_completed(name, T0)
    core.ripple_completed("join", T0) if core.state.states["join"].is_running else None
    assert core.idle()
    assert [e.f for e in core.events if e.kind == "run_completed"] == fs[:2]
    # A restarted old Duck doesn't pick the handed-back Runs up from its ledger.
    assert not [f for f in fs[2:] if f in ledger.load_state(con, SALES).states["daily"].demand]


@pytest.mark.timeout(5)
def test_retry_on_lock_queues_then_raises():
    import duckdb

    from duckstring.core import retry_on_lock

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise duckdb.TransactionException("write-write conflict")
        return "ok"

    assert retry_on_lock(flaky, attempts=5, base=0.001) == "ok" and calls["n"] == 3

    def always():
        raise duckdb.IOException("Could not set lock on file")

    with pytest.raises(duckdb.IOException):
        retry_on_lock(always, attempts=3, base=0.001)


@pytest.mark.timeout(5)
def test_duck_retry_then_success_indexes_attempts(tmp_path):
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    core.begin_run(T0, T0, retry_immediately=1)
    core.ripple_completed("daily", T0)
    core.ripple_completed("tiers", T0)
    core.ripple_failed("join", T0)  # attempt 0 fails, retried
    core.ripple_completed("join", T0)  # attempt 1 succeeds
    join = [(e.status, e.retry) for e in core.events if e.ripple == "join"]
    assert join == [("failed", 0), ("success", 1)]  # full trace: attempt 0 failed, attempt 1 succeeded


@pytest.mark.timeout(5)
def test_duck_survives_offline_catchment_and_replays(tmp_path):
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    sim = FakeRun(core)
    sim.begin(T0)
    sim.run(10)  # Catchment offline the whole time: never flushed.

    # The run still completed and is durable in the ledger despite no Catchment contact.
    assert ledger.read_pond_end_f(con) == T0
    # Every ripple + the run completion are buffered, in order, awaiting delivery.
    assert [e.kind for e in core.events] == ["ripple", "ripple", "ripple", "run_completed"]

    # Reconnect: a flaky sink that fails once then accepts everything → buffer drains fully.
    delivered: list[dict] = []
    state = {"first": True}

    def sink(payload):
        if state["first"]:
            state["first"] = False
            return False  # one transient failure
        delivered.append(payload)
        return True

    core.flush(sink)  # first event fails, rest deliver
    core.flush(sink)  # retry delivers the straggler
    assert not core.events
    assert [d["kind"] for d in delivered] == ["ripple", "ripple", "ripple", "run_completed"]


@pytest.mark.timeout(5)
def test_duck_recovery_reruns_only_incomplete(tmp_path):
    # First Duck dies after daily+tiers complete but before join.
    con = ledger.connect(tmp_path / "pond.db")
    core = DuckCore("sales", con, SALES)
    sim = FakeRun(core)
    sim.begin(T0)
    sim.run(2.5)  # daily (2s) + tiers (1s) done; join (3s) still running
    assert core.state.states["daily"].end_f == T0
    assert core.state.states["join"].end_f != T0  # not yet complete

    # New Duck boots from the same ledger and is re-sent begin_run(T0) by the Catchment.
    con2 = ledger.connect(tmp_path / "pond.db")
    core2 = DuckCore("sales", con2, SALES)
    sim2 = FakeRun(core2)
    launched = core2.begin_run(T0, sim2.now)
    # Only join re-runs; daily/tiers are already complete for F.
    assert launched == ["join"]
    sim2.launch(launched)
    sim2.run(4)
    assert ledger.read_pond_end_f(con2) == T0


@pytest.mark.timeout(5)
def test_a_new_version_reruns_ripples_an_earlier_version_completed(tmp_path):
    """The ledger is the major line's, so it outlives a redeploy. A Run that failed at its last Ripple and was
    dispatched again after a fix: the Catchment starts every Ripple of the new version, but the new Duck found
    the roots complete for that freshness (written by the broken version) and ran only the last one. The roots
    never reported, so the Pond showed running for good, and the last Ripple ran on the broken version's output
    (plans/showcase-fixes.md item 17)."""
    parents = {"daily": [], "tiers": [], "join": ["daily", "tiers"]}
    con = ledger.connect(tmp_path / "pond.db")
    old = DuckCore("sales@1", con, parents, version="1.0.1")
    assert sorted(old.begin_run(T0, T0)) == ["daily", "tiers"]
    old.ripple_completed("daily", T0)
    assert old.ripple_completed("tiers", T0) == ["join"]
    old.ripple_failed("join", T0)  # no retries: the Run fails at join

    new = DuckCore("sales@1", con, parents, version="1.0.2")
    assert sorted(new.begin_run(T0, T0)) == ["daily", "tiers"]  # every Ripple, as the Catchment expects

    again = DuckCore("sales@1", con, parents, version="1.0.2")  # a restart of the same version resumes
    assert sorted(again.begin_run(T0, T0)) == ["daily", "tiers"]  # interrupted mid-run: launched again
    again.ripple_completed("daily", T0)
    assert again.ripple_completed("tiers", T0) == ["join"]
    restarted = DuckCore("sales@1", con, parents, version="1.0.2")
    assert restarted.begin_run(T0, T0) == ["join"]  # only what this version hasn't completed


@pytest.mark.timeout(5)
def test_a_ledger_from_before_versions_were_recorded_still_resumes(tmp_path):
    parents = {"a": [], "b": ["a"]}
    con = ledger.connect(tmp_path / "pond.db")
    old = DuckCore("p@1", con, parents)  # no version, as before the column existed
    old.begin_run(T0, T0)
    old.ripple_completed("a", T0)
    assert DuckCore("p@1", con, parents, version="1.0.0").begin_run(T0, T0) == ["b"]


def test_a_duck_ends_at_once_on_sigterm():
    """A launcher stops a Duck with SIGTERM, and in a container the Duck is often PID 1, which no signal without a
    handler ends: the Duck installs one, and it doesn't wait for work in flight (a busy pool thread here)."""
    import signal
    import subprocess
    import sys
    import time

    code = (
        "import threading, time\n"
        "from duckstring.duck.__main__ import _stop_on_sigterm\n"
        "_stop_on_sigterm()\n"
        "threading.Thread(target=time.sleep, args=(60,)).start()\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "ready"
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=10) == 128 + signal.SIGTERM
    assert time.monotonic() - started < 5
    assert "stopped (signal 15)" in proc.stderr.read()
