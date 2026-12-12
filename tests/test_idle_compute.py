"""Compute that stops when idle (lean-catchment part 1): a Duck stops after the grace whether or not a recurring
Refresh exists, and a Pool machine stops after its idle timeout and starts again on the next spawn."""

from __future__ import annotations

from datetime import timedelta

from test_status_api import _complete_run, _inlet_driver

from duckstring.catchment.launcher import NoopLauncher
from duckstring.catchment.pool_launcher import DEFAULT_IDLE_TIMEOUT_S, PoolLauncher


class _RecordLauncher(NoopLauncher):
    manages_processes = True

    def __init__(self):
        self.records, self.launches = set(), 0

    def is_running(self, pond_name: str) -> bool:
        return pond_name in self.records

    def ensure(self, pond_name, version, source_path, duck=None) -> None:
        if pond_name not in self.records:
            self.records.add(pond_name)
            self.launches += 1

    def release(self, pond_name: str) -> None:
        self.records.discard(pond_name)


def test_a_recurring_refresh_no_longer_keeps_a_duck_running(tmp_path):
    from duckstring.catchment.driver import _now

    lch = _RecordLauncher()
    d = _inlet_driver(tmp_path, "reap.db", lch)
    d.refresh_now("src@1")
    d.take_jobs("src@1")
    _complete_run(d, "src@1")
    d.add_refresh("src@1", every=timedelta(hours=1), name="Hourly")  # next due in an hour
    d._reap_idle()  # the idle clock starts
    assert d._idle_since.get("src@1") is not None
    d._idle_since["src@1"] = _now() - timedelta(minutes=1)
    d._reap_idle()
    assert [j["kind"] for j in d.take_jobs("src@1")] == ["shutdown"]
    assert not lch.is_running("src@1")
    d.refresh_now("src@1")  # the Refresh coming due spawns a Duck again
    assert lch.launches == 2


class _Machine:
    def __init__(self):
        self.up, self.starts, self.stops = False, 0, 0

    def start(self):
        if not self.up:
            self.up, self.starts = True, self.starts + 1

    def is_up(self):
        return self.up

    def check(self):
        return self.up

    def stop(self):
        self.up, self.stops = False, self.stops + 1

    def error(self):
        return None


def test_a_pool_machine_stops_after_its_idle_timeout_and_starts_again():
    m = _Machine()
    pl = PoolLauncher("heavy", m, idle_timeout_s=60)
    pl.ensure("a@1", "1.0.0", "ponds/a")
    assert m.up and not pl.stop_if_idle(now=10**9)  # a job waits for the agent
    pl.take_jobs()
    pl.on_event({"kind": "duck_started", "pond": "a", "major": 1})
    assert not pl.stop_if_idle(now=10**9)  # a Duck is running
    pl.on_event({"kind": "duck_exit", "pond": "a", "major": 1})
    t = pl._busy_at
    assert not pl.stop_if_idle(now=t + 59)
    assert pl.stop_if_idle(now=t + 60.5) and m.stops == 1 and not m.up  # not t + 60: (t + 60) - t can be 59.999...
    assert not pl.stop_if_idle(now=t + 120)  # already stopped
    pl.ensure("a@1", "1.0.0", "ponds/a")  # the next spawn starts it again
    assert m.up and m.starts == 2


def test_an_idle_timeout_of_zero_keeps_the_machine_and_the_default_is_five_minutes():
    m = _Machine()
    pl = PoolLauncher("p", m, idle_timeout_s=0)
    m.start()
    assert not pl.stop_if_idle(now=10**12)
    assert PoolLauncher("q", _Machine()).idle_timeout_s == DEFAULT_IDLE_TIMEOUT_S == 300


def test_the_dispatcher_stops_idle_pools_with_the_pools_timeout(tmp_path):
    from duckstring.catchment.launcher import DispatchingLauncher

    local = NoopLauncher(root=tmp_path, base_url="http://x")
    dl = DispatchingLauncher(local)
    m = _Machine()
    dl.pools["heavy"] = PoolLauncher("heavy", m)
    dl._pool_backend("heavy", {"pool": {"idle_timeout": 0.0}})  # an edited Pool's timeout reaches its launcher
    assert dl.pools["heavy"].idle_timeout_s == 0
    dl.pools["heavy"].idle_timeout_s = 1e-9
    m.start()
    dl.pools["heavy"]._busy_at -= 1
    assert dl.stop_idle_pools() == ["heavy"] and not m.up
