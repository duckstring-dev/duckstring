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
        self.agent_id = None
        self.during_stop = None  # called inside stop(), as a request arriving while a VM is being deleted

    def start(self):
        if not self.up:
            self.up, self.starts = True, self.starts + 1
            self.agent_id = f"agent-{self.starts}"

    def is_up(self):
        return self.up

    def check(self):
        return self.up

    def stop(self):
        if self.during_stop:
            self.during_stop()
        self.up, self.stops, self.agent_id = False, self.stops + 1, None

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


def test_an_agent_on_a_stopped_machine_gets_no_work_and_isnt_heard():
    """A deleted VM's agent lives on for a while. When the next Run started a new machine, the old agent took its
    jobs, its Ducks died with it, and the launcher went on thinking them running (0.10.0rc1 on Compute Engine)."""
    m = _Machine()
    pl = PoolLauncher("heavy", m, idle_timeout_s=60)
    pl.ensure("a@1", "1.0.0", "ponds/a")
    old = m.agent_id
    pl.take_jobs(old)
    pl.on_event({"kind": "duck_started", "pond": "a", "major": 1}, old)
    pl.on_event({"kind": "duck_exit", "pond": "a", "major": 1}, old)
    assert pl.stop_if_idle(now=pl._busy_at + 61) and not m.up
    pl.ensure("a@1", "1.0.0", "ponds/a")  # the next Run: a new machine
    assert m.up and m.agent_id != old
    assert pl.take_jobs(old) == [{"kind": "shutdown"}]  # the old agent, still up while its VM goes
    pl.on_event({"kind": "duck_started", "pond": "a", "major": 1}, old)
    assert pl._state["a@1"] == "pending"  # not taken as running
    assert [j["kind"] for j in pl.take_jobs(m.agent_id)] == ["ensure"]  # the new machine's agent gets the work
    assert [j["kind"] for j in pl.take_jobs(None)] == []  # an agent sending no id is the current one


def test_a_machine_whose_agent_never_dials_back_is_given_up_and_replaced():
    """A Pool machine whose boot failed (a package install) stayed the Pool's machine: every Duck sent to it failed
    as lost contact, it was never replaced, and it billed on (0.10.0rc2 on Compute Engine)."""
    m = _Machine()
    m.boot_grace_s = 100
    m.console = lambda: "error: No solution found when resolving dependencies"
    pl = PoolLauncher("heavy", m, idle_timeout_s=60)
    pl.ensure("a@1", "1.0.0", "ponds/a")
    assert not pl.check_boot(now=0)  # the new machine's agent is first seen booting
    assert not pl.check_boot(now=99) and pl.is_running("a@1")
    assert pl.check_boot(now=101)
    assert not m.up and m.stops == 1 and not pl.is_running("a@1")  # deleted; its Duck counts as gone
    reason = pl.launch_error("a@1")
    assert "never dialled back" in reason and "No solution found" in reason  # the Pond fails with why
    pl.ensure("a@1", "1.0.0", "ponds/a")  # the next run: a new machine, and only its own job
    assert m.up and m.starts == 2 and [j["kind"] for j in pl.take_jobs(m.agent_id)] == ["ensure"]
    assert pl.launch_error("a@1") is None  # heard from: the old reason no longer applies
    assert not pl.check_boot(now=10**6)  # a machine whose agent dialled back is never given up


def test_a_machine_whose_agent_dials_back_in_time_is_kept():
    m = _Machine()
    m.boot_grace_s = 100
    pl = PoolLauncher("heavy", m, idle_timeout_s=60)
    pl.ensure("a@1", "1.0.0", "ponds/a")
    assert not pl.check_boot(now=0)
    pl.take_jobs(m.agent_id)
    assert not pl.check_boot(now=1000) and m.up and m.stops == 0


def test_a_spawn_while_the_machine_stops_waits_and_starts_a_new_one():
    m = _Machine()
    pl = PoolLauncher("heavy", m, idle_timeout_s=60)
    pl.ensure("a@1", "1.0.0", "ponds/a")
    old = m.agent_id
    pl.take_jobs(old)
    pl.on_event({"kind": "duck_started", "pond": "a", "major": 1}, old)
    pl.on_event({"kind": "duck_exit", "pond": "a", "major": 1}, old)
    seen = {}

    def arrives():
        pl.ensure("b@1", "1.0.0", "ponds/b")
        seen["starts"], seen["jobs"] = m.starts, pl.take_jobs(old)

    m.during_stop = arrives
    assert pl.stop_if_idle(now=pl._busy_at + 61)
    assert seen == {"starts": 1, "jobs": []}  # neither a start nor the job for the machine being stopped
    assert m.up and m.starts == 2 and m.agent_id != old
    assert [j["pond"] for j in pl.take_jobs(m.agent_id)] == ["b"]
