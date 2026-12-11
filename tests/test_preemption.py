"""Preemptible machines (lean-catchment part 6): a Duck whose machine the provider took back isn't a failure. Its Runs
go again at their recorded read positions, spending no retry budget; a provider that keeps taking it fails the Run
after a limit, as a lost Duck."""

from __future__ import annotations

import pytest

from duckstring.catchment import driver as driver_mod
from duckstring.catchment.driver import _now
from duckstring.catchment.launcher import NoopLauncher
from tests.test_status_api import _complete_run, _inlet_driver

pytestmark = pytest.mark.timeout(10)


class _Preemptible(NoopLauncher):
    manages_processes = True

    def __init__(self):
        super().__init__()
        self.running = True
        self.taken = False
        self.ensured = 0
        self.terminated = 0

    def is_running(self, pond_key):
        return self.running

    def ensure(self, pond_key, version, source_path, duck=None):
        self.ensured += 1
        self.running = True

    def terminate(self, pond_key, wait=False):
        self.terminated += 1

    def preempted(self, pond_key):
        return self.taken


def _begin_runs(d):
    return [j for j in d.jobs.get("src@1", []) if j["kind"] == "begin_run"]


def test_a_preempted_ducks_run_goes_again_without_failing(tmp_path):
    launcher = _Preemptible()
    d = _inlet_driver(tmp_path, "duck.db", launcher)
    d.refresh_now("src@1")
    [first] = _begin_runs(d)
    d.jobs["src@1"] = []  # the Duck took it
    budget = (d.state.ponds["src@1"].retry_immediately, d.state.ponds["src@1"].retry_on_change)
    launcher.running, launcher.taken = False, True  # the provider took the machine back
    d._check_liveness(_now())
    ps = d.state.pond_states["src@1"]
    assert not ps.is_failed and ps.failures == 0
    [again] = _begin_runs(d)
    assert again["f"] == first["f"] and again["read_positions"] == first["read_positions"]
    assert launcher.terminated == 1 and launcher.ensured == 2
    assert (d.state.ponds["src@1"].retry_immediately, d.state.ponds["src@1"].retry_on_change) == budget
    launcher.taken = False
    _complete_run(d, "src@1")  # the new Duck finishes it
    assert d.run_history("src@1", lineage=False, ripples=False, limit=5)[0]["status"] == "success"


def test_a_duck_lost_otherwise_still_fails(tmp_path):
    launcher = _Preemptible()
    d = _inlet_driver(tmp_path, "duck.db", launcher)
    d.refresh_now("src@1")
    launcher.running = False  # gone, and the provider says nothing of preemption
    d._check_liveness(_now())
    assert d.state.pond_states["src@1"].is_failed


def test_a_run_preempted_again_and_again_fails_in_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(driver_mod, "_PREEMPTION_LIMIT", 2)
    launcher = _Preemptible()
    d = _inlet_driver(tmp_path, "duck.db", launcher)
    d.refresh_now("src@1")
    for _ in range(2):
        launcher.running, launcher.taken = False, True
        d._check_liveness(_now())
        assert not d.state.pond_states["src@1"].is_failed
    launcher.running = False
    d._check_liveness(_now())
    assert d.state.pond_states["src@1"].is_failed
