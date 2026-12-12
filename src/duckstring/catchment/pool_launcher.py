"""PoolLauncher — the launcher backend for a NAMED Pool: one shared machine, many co-resident Ducks
(plans/pool-agent.md, plans/persist.md phase 5).

The Catchment side of the Pool-agent protocol: ``ensure``/``terminate`` enqueue supervision jobs the
agent drains over its dial-back channel (``routes/pool.py``); ``is_running`` reflects agent-reported
process state (a pending spawn counts as up, like the other remote backends — the silent-Duck heartbeat
catches a dead machine). The **machine backend** brings up the ONE machine per Pool:

- :class:`LocalPoolMachine` — a subprocess agent with its own root dir: the offline test double AND a
  legitimate second Pool on this box for dev.
- :class:`FargatePoolMachine` / :class:`Ec2PoolMachine` / :class:`ExecutionPoolMachine` /
  :class:`VmPoolMachine`: start one task/instance/execution/VM running the agent command, reusing the
  per-Pond launchers' config resolution (image/roles/networking from the pool's deploy_config over the env
  defaults). Real-cloud validation is the gate run's job.

A Pool never scales out (one filesystem, by definition: plans/persist.md). The machine starts on first need and
stops after the Pool's idle timeout with no Duck on it (``PoolLauncher.stop_if_idle``), or on shutdown_all."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

_PROBE_INTERVAL_S = 30.0


def _new_agent_id() -> str:
    """The id a new Pool machine's agent sends with its polls and events: an agent on a machine the launcher has
    since stopped or replaced (a VM takes a while to go) is told to shut down and not heard, instead of taking
    the jobs meant for the new machine (found by the 0.10.0rc1 smoke test on Compute Engine)."""
    import uuid

    return uuid.uuid4().hex
DEFAULT_IDLE_TIMEOUT_S = 300  # a Pool machine stops this long after its last Duck went (plans: lean-catchment part 1)
# How long a new Pool machine's agent has to dial back before the machine counts as failed: a little under the
# Driver's startup grace for its Ducks (driver._STARTUP_GRACE), so a Pond fails with the machine's reason.
DEFAULT_BOOT_GRACE_S = 420.0


class _RemoteMachine:
    agent_id: str | None = None
    """Liveness for a remote Pool machine — shared by the Fargate and EC2 backends.

    A machine RECORD is not proof the machine exists. An instance/task can vanish underneath the
    Catchment (terminated by hand, reclaimed as spot, retired, stopped by an unrelated tool), and on the
    record alone ``start`` was a permanent no-op: every Pond on that Pool queued work at a machine that
    was gone. Measured on a live box — the Pool never relaunched, and each Pond took the full
    silent-Duck window to fail with a message blaming its own Duck. So a stale record is checked against
    the provider, cleared, and relaunched on the next spawn.

    Probes are throttled: this runs on the scheduler tick, and the cost is one describe per machine per
    :data:`_PROBE_INTERVAL_S` however many Ponds sit on the Pool."""

    _probed_at: float = 0.0

    def check(self) -> bool:
        """Is the machine up? Clears the record — so the next ``start`` relaunches — when it is gone."""
        if self._record() is None:
            return False
        now = time.monotonic()
        if now - self._probed_at < _PROBE_INTERVAL_S:
            return True
        self._probed_at = now
        try:
            alive = self._probe()
        except Exception:
            # A failed describe is not evidence of death (throttling, a transient API error, lost
            # credentials). Never tear down a live machine — and its Ducks — on it.
            log.exception("pool '%s': could not probe the machine; assuming it is still up", self.pool)
            return True
        if alive:
            # Don't let a past machine's epitaph outlive it: launch_error is what a Pond failure is
            # attributed to, so a stale "disappeared" would misattribute every later failure on the Pool.
            self._error = None
            return True
        # Name the machine: the id is what an operator takes to the console, and a probe that is WRONG
        # about a live machine is only diagnosable if we say which one it judged.
        record = self._record()
        log.warning("pool '%s': machine %s is gone; relaunching on the next spawn", self.pool, record)
        self._forget()
        self._error = (f"the '{self.pool}' Pool machine ({record}) disappeared (terminated or stopped "
                       "outside Duckstring); a replacement starts on the next run")
        return False


class LocalPoolMachine:
    """The Pool machine as a local subprocess agent with its OWN root dir — a genuinely separate
    filesystem namespace, so co-residency, local-first publish, and cross-Pool reads all behave exactly
    as on a remote machine."""

    boot_grace_s = 45.0

    def __init__(self, pool: str, root: Path, base_url: str, token: str,
                 data_root: str | None, persist_root: str | None):
        self.pool = pool
        self.root = root
        self.base_url = base_url
        self.token = token
        self.data_root = data_root
        self.persist_root = persist_root
        self._proc: subprocess.Popen | None = None
        self.agent_id: str | None = None

    def start(self) -> None:
        if self.is_up():
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.agent_id = _new_agent_id()
        self._proc = subprocess.Popen([
            sys.executable, "-m", "duckstring.duck.pool_agent",
            "--pool", self.pool,
            "--catchment", self.base_url,
            f"--token={self.token}",
            "--root", str(self.root),
            f"--data-root={self.data_root or ''}",
            f"--persist-root={self.persist_root or ''}",
            f"--machine-id={self.agent_id}",
        ])

    def is_up(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def check(self) -> bool:
        return self.is_up()  # a local process needs no probe — poll() is the truth

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except Exception:
                self._proc.kill()
        self._proc = None
        self.agent_id = None

    def error(self) -> str | None:
        return None


_LIVE_TASK = {"PROVISIONING", "PENDING", "ACTIVATING", "RUNNING"}


class FargatePoolMachine(_RemoteMachine):
    """One Fargate task running the Pool agent. Rides the per-Pond FargateLauncher's config resolution
    (task-def registration, cluster/subnets/roles from the pool's deploy_config over env defaults) with
    the AGENT command as the container override. Sizing = the pool's cpu/memory."""

    boot_grace_s = 150.0

    def __init__(self, pool: str, pool_spec: dict, fargate_launcher):
        self.pool = pool
        self.spec = pool_spec or {}
        self.fl = fargate_launcher  # the existing FargateLauncher (config + boto plumbing)
        self._task_arn: str | None = None
        self._error: str | None = None

    def _agent_command(self) -> list[str] | None:
        from .fargate_launcher import _REMOTE_ROOT

        if self.fl.remote_base_url is None:
            self.fl.dialback.request()  # bring up the auto-relay; the caller re-tries on the next ensure
            return None
        return [
            "duckstring.duck.pool_agent", "--pool", self.pool,
            "--catchment", self.fl.remote_base_url, f"--token={self.fl.token}",
            "--root", _REMOTE_ROOT,
            f"--data-root={self.fl.data_root or ''}",
            f"--persist-root={self.fl.data_root or ''}",  # a Pool Duck persists to the data root
            f"--machine-id={self.agent_id}",
        ]

    def _record(self) -> str | None:
        return self._task_arn

    def _forget(self) -> None:
        self._task_arn = None
        self.agent_id = None

    def _probe(self) -> bool:
        cluster = (self.spec.get("deploy_config") or {}).get("cluster") or self.fl.cluster
        tasks = (self.fl._ecs().describe_tasks(cluster=cluster, tasks=[self._task_arn])
                 .get("tasks") or [])
        if not tasks:
            return False  # ECS drops a stopped task from describe once it ages out
        return (tasks[0].get("lastStatus") or "").upper() in _LIVE_TASK

    def start(self) -> None:
        if self.check():
            return
        self.agent_id = _new_agent_id()
        command = self._agent_command()
        if command is None:
            self._error = "fargate pool: waiting for a reachable Catchment URL (dial-back)"
            return
        dc = self.spec.get("deploy_config") or {}
        region = dc.get("region") or self.fl.region
        task_def = self.fl._task_def(
            image=dc.get("image") or self.fl.image,
            task_definition=dc.get("task_definition") or self.fl.task_definition,
            execution_role=dc.get("execution_role") or self.fl.execution_role,
            task_role=dc.get("task_role") or self.fl.task_role,
            cpu_arch=(dc.get("cpu_arch") or self.fl.cpu_arch or "X86_64").upper(),
            region=region,
        )
        if task_def is None:
            self._error = "fargate pool: no image configured"
            return
        from .fargate_launcher import _CONTAINER, _csv

        kwargs = {
            "cluster": dc.get("cluster") or self.fl.cluster,
            "launchType": "FARGATE", "taskDefinition": task_def, "count": 1,
            "overrides": {
                "cpu": str(self.spec.get("cpu") or dc.get("cpu") or 1024),
                "memory": str(self.spec.get("memory") or dc.get("memory") or 4096),
                "containerOverrides": [{"name": _CONTAINER, "command": command}],
            },
            "networkConfiguration": {"awsvpcConfiguration": {
                "subnets": _csv(dc.get("subnets")) or self.fl.subnets,
                "securityGroups": _csv(dc.get("security_groups")) or self.fl.security_groups,
                "assignPublicIp": dc.get("assign_public_ip") or self.fl.assign_public_ip,
            }},
            "tags": [{"key": "duckstring:pool", "value": self.pool},
                     {"key": "duckstring:role", "value": "pool-agent"}],
        }
        try:
            resp = self.fl._ecs().run_task(**kwargs)
            if resp.get("failures"):
                self._error = f"fargate pool: run_task failed: {resp['failures']}"
                return
            self._task_arn = resp["tasks"][0]["taskArn"]
            self._error = None
            log.info("fargate: started pool machine %s for pool '%s'", self._task_arn, self.pool)
        except Exception as exc:
            log.exception("fargate: failed to start the pool machine for '%s'", self.pool)
            self._error = f"fargate pool: {exc}"

    def is_up(self) -> bool:
        return self._task_arn is not None

    def stop(self) -> None:
        if self._task_arn is None:
            return
        try:
            self.fl._ecs().stop_task(cluster=(self.spec.get("deploy_config") or {}).get("cluster")
                                     or self.fl.cluster, task=self._task_arn,
                                     reason="duckstring pool shutdown")
        except Exception:
            log.exception("fargate: failed to stop the pool machine for '%s'", self.pool)
        self._task_arn = None
        self.agent_id = None

    def error(self) -> str | None:
        return self._error


def _agent_args(pool: str, launcher, agent_id: str | None = None) -> list[str]:
    from ..duck.id_token import audience_args
    from .vm_boot import REMOTE_ROOT

    return [
        "duckstring.duck.pool_agent", "--pool", pool,
        "--catchment", launcher.remote_base_url, f"--token={launcher.token}",
        "--root", REMOTE_ROOT,
        f"--data-root={launcher.data_root or ''}",
        f"--persist-root={launcher.data_root or ''}",  # a Pool Duck persists to the data root
        *audience_args(),
        *([f"--machine-id={agent_id}"] if agent_id else []),
    ]


class ExecutionPoolMachine(_RemoteMachine):
    """One job execution running the Pool agent (Container Apps, Cloud Run), over the per-Pond launcher's job,
    created from the pool's deploy_config over the env defaults. Sizing = the pool's cpu/memory. The launcher
    provides ``name``, ``size``, ``start_execution``, ``execution_live`` and ``stop_execution``; an execution's
    address ends with its name."""

    boot_grace_s = 150.0

    def __init__(self, pool: str, pool_spec: dict, launcher):
        self.pool = pool
        self.spec = pool_spec or {}
        self.cl = launcher
        self._execution: tuple | None = None
        self._error: str | None = None

    def _record(self):
        return self._execution[-1] if self._execution else None

    def _forget(self) -> None:
        self._execution = None
        self.agent_id = None

    def _probe(self) -> bool:
        return self.cl.execution_live(self._execution)

    def start(self) -> None:
        if self.check():
            return
        if self.cl.remote_base_url is None:
            self.cl.dialback.request()
            self._error = f"{self.cl.name} pool: waiting for a reachable Catchment URL (dial-back)"
            return
        dc = self.spec.get("deploy_config") or {}
        self.agent_id = _new_agent_id()
        try:
            self._execution = self.cl.start_execution(dc, _agent_args(self.pool, self.cl, self.agent_id),
                                                      *self.cl.size(self.spec, dc))
            self._error = None
            log.info("%s: started pool machine %s for pool '%s'", self.cl.name, self._execution[-1], self.pool)
        except Exception as exc:
            log.exception("%s: failed to start the pool machine for '%s'", self.cl.name, self.pool)
            self._error = f"{self.cl.name} pool: {exc}"

    def is_up(self) -> bool:
        return self._execution is not None

    def stop(self) -> None:
        if self._execution is None:
            return
        try:
            self.cl.stop_execution(self._execution)
        except Exception:
            log.exception("%s: failed to stop the pool machine for '%s'", self.cl.name, self.pool)
        self._execution = None
        self.agent_id = None

    def error(self) -> str | None:
        return self._error


class VmPoolMachine(_RemoteMachine):
    """One VM running the Pool agent (Azure VMs, Compute Engine), over the per-Pond VM launcher's placement and
    teardown. The launcher provides ``name``, ``default_size``, ``start_vm``, ``vm_live`` and ``delete_vm``; a
    VM's address ends with its name."""

    def __init__(self, pool: str, pool_spec: dict, launcher):
        self.pool = pool
        self.spec = pool_spec or {}
        self.vl = launcher
        self._vm: tuple | None = None
        self._error: str | None = None
        self._lost_preempted = False

    def _record(self):
        return self._vm[-1] if self._vm else None

    def _forget(self) -> None:
        """The machine is gone: judge whether it was preempted while the provider still holds it (an Azure eviction
        is read from the VM), then delete it, since a stopped VM still bills (its disk, on Compute Engine)."""
        lost, self._vm = self._vm, None
        self.agent_id = None
        self._lost_preempted = False
        if lost is None:
            return
        try:
            check = getattr(self.vl, "vm_preempted", None)
            self._lost_preempted = bool(self.spot and check is not None and check(lost))
        except Exception:
            log.warning("%s pool '%s': could not ask whether its machine was preempted", self.vl.name, self.pool,
                        exc_info=True)
        try:
            self.vl.delete_vm(lost)
        except Exception:
            log.warning("%s pool '%s': could not delete its lost machine", self.vl.name, self.pool, exc_info=True)

    def _probe(self) -> bool:
        return self.vl.vm_live(self._vm)

    def start(self) -> None:
        from .vm_boot import vm_name

        if self.check():
            return
        if self.vl.remote_base_url is None:
            self.vl.dialback.request()
            self._error = f"{self.vl.name} pool: waiting for a reachable Catchment URL (dial-back)"
            return
        self.agent_id = _new_agent_id()
        try:
            self._vm = self.vl.start_vm(vm_name(f"pool-{self.pool}"), self.spec.get("deploy_config") or {},
                                        self.spec.get("instance_type") or self.vl.default_size,
                                        _agent_args(self.pool, self.vl, self.agent_id), role="pool-agent")
            self._lost_preempted = False
            self._error = None
            log.info("%s: creating pool machine %s for pool '%s'", self.vl.name, self._vm[-1], self.pool)
        except Exception as exc:
            log.exception("%s: failed to start the pool machine for '%s'", self.vl.name, self.pool)
            self._error = f"{self.vl.name} pool: {exc}"

    def is_up(self) -> bool:
        return self._vm is not None

    def console(self) -> str | None:
        """The tail of the VM's serial console, where its boot script writes."""
        tail = getattr(self.vl, "console_tail", None)
        return tail(self._vm) if tail is not None and self._vm is not None else None

    @property
    def spot(self) -> bool:
        from .vm_boot import spot_requested

        return spot_requested(self.spec.get("deploy_config"), getattr(self.vl, "spot", None))

    def preempted(self) -> bool:
        """Whether the provider took the Pool's machine back (a Spot machine only). Asked once the machine is
        found gone, which :meth:`_forget` has judged."""
        if self._vm is None:
            return self._lost_preempted
        check = getattr(self.vl, "vm_preempted", None)
        return bool(self.spot and check is not None and check(self._vm))

    def stop(self) -> None:
        if self._vm is None:
            return
        try:
            self.vl.delete_vm(self._vm)
        except Exception:
            log.exception("%s: failed to delete the pool machine for '%s'", self.vl.name, self.pool)
        self._vm = None
        self.agent_id = None

    def error(self) -> str | None:
        return self._error


class Ec2PoolMachine(_RemoteMachine):
    """One EC2 instance running the Pool agent via userdata — the escape-hatch provider, same shape as
    :class:`FargatePoolMachine` over the Ec2Launcher's plumbing."""

    def __init__(self, pool: str, pool_spec: dict, ec2_launcher):
        self.pool = pool
        self.spec = pool_spec or {}
        self.el = ec2_launcher
        self._instance_id: str | None = None
        self._lost_id: str | None = None  # the instance found gone, for ``preempted``
        self._error: str | None = None

    def _record(self) -> str | None:
        return self._instance_id

    def _forget(self) -> None:
        self._lost_id, self._instance_id = self._instance_id, None
        self.agent_id = None

    def _probe(self) -> bool:
        try:
            resp = self.el._ec2().describe_instances(InstanceIds=[self._instance_id])
        except Exception as exc:
            # A terminated instance is purged after a while and the id stops resolving at all — that is
            # a definite answer, not a probe failure, so don't let it reach the assume-alive fallback.
            if "NotFound" in str(exc):
                return False
            raise
        for reservation in resp.get("Reservations") or []:
            for instance in reservation.get("Instances") or []:
                return ((instance.get("State") or {}).get("Name")) in ("pending", "running")
        return False

    def start(self) -> None:
        if self.check():
            return
        if self.el.remote_base_url is None:
            self.el.dialback.request()
            self._error = "ec2 pool: waiting for a reachable Catchment URL (dial-back)"
            return
        # The root MUST be the directory the launcher's userdata creates (_REMOTE_ROOT) — a hardcoded
        # "/var/duckstring" here never exists on the box, so the agent died on boot and the Pond just
        # timed out as a silent Duck. The Fargate pool machine above already uses _REMOTE_ROOT.
        from .ec2_launcher import _REMOTE_ROOT as _EC2_ROOT

        self.agent_id = _new_agent_id()
        agent_args = (
            f"--pool {self.pool} --catchment {self.el.remote_base_url} "
            f"--token={self.el.token} --root {_EC2_ROOT} "
            f"--data-root={self.el.data_root or ''} --persist-root={self.el.data_root or ''} "
            f"--machine-id={self.agent_id}"
        )
        try:
            self._instance_id = self.el.start_pool_instance(
                self.pool, self.spec, f"duckstring.duck.pool_agent {agent_args}")
            self._lost_id = None
            self._error = None
        except Exception as exc:
            log.exception("ec2: failed to start the pool machine for '%s'", self.pool)
            self._error = f"ec2 pool: {exc}"

    def is_up(self) -> bool:
        return self._instance_id is not None

    @property
    def spot(self) -> bool:
        from .vm_boot import spot_requested

        return spot_requested(self.spec.get("deploy_config"), getattr(self.el, "spot", None))

    def preempted(self) -> bool:
        """Whether EC2 took the Pool's machine back (a Spot interruption)."""
        instance = self._instance_id or self._lost_id
        return bool(instance is not None and self.spot and self.el.instance_preempted(instance))

    def stop(self) -> None:
        if self._instance_id is None:
            return
        try:
            self.el.terminate_instance(self._instance_id)
        except Exception:
            log.exception("ec2: failed to stop the pool machine for '%s'", self.pool)
        self._instance_id = None
        self.agent_id = None

    def error(self) -> str | None:
        return self._error


class PoolLauncher:
    """The launcher for one named Pool: supervision jobs to the agent, process state from its reports.
    Implements the same seam as every other launcher backend (ensure/terminate/is_running/launch_error/
    shutdown_all); the DispatchingLauncher routes named-Pool spawns here.

    The machine stops once none of its Ducks has been running, and no job has been waiting for it, for the Pool's
    ``idle_timeout`` (default :data:`DEFAULT_IDLE_TIMEOUT_S`; ``0`` keeps it running): :meth:`stop_if_idle`, from
    the Driver's tick. The next spawn starts it again."""

    manages_processes = True

    def __init__(self, pool: str, machine, idle_timeout_s: float | None = None):
        self.pool = pool
        self.machine = machine
        self.idle_timeout_s = DEFAULT_IDLE_TIMEOUT_S if idle_timeout_s is None else idle_timeout_s
        self._lock = threading.Lock()
        self._jobs: list[dict] = []
        self._state: dict[str, str] = {}  # pond_key -> pending | running | exited
        self._busy_at = time.monotonic()  # the last moment a Duck ran on it or a job waited for it
        self._stopping = False  # an idle stop is under way: jobs wait for it, then start a new machine
        self._heard: str | None = None  # the agent id last heard from
        self._booting: tuple[str, float] | None = None  # a new machine's agent id, and when it was first seen
        self._boot_error: str | None = None  # why the last machine was given up, until a new agent is heard

    def _busy(self) -> bool:
        """Caller holds the lock."""
        return bool(self._jobs) or any(v in ("pending", "running") for v in self._state.values())

    def stop_if_idle(self, now: float | None = None) -> bool:
        """Stop the machine when it has been idle for the Pool's timeout. Returns whether it stopped."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._busy():
                self._busy_at = now
                return False
            if not self.idle_timeout_s or now - self._busy_at < self.idle_timeout_s or not self.machine.is_up():
                return False
            self._state.clear()
            self._stopping = True
        log.info("pool '%s': idle for %ss, stopping its machine", self.pool, int(now - self._busy_at))
        try:
            self.machine.stop()
        finally:
            with self._lock:
                self._stopping = False
                if self._jobs:  # a spawn came while it stopped: a new machine for it
                    self.machine.start()
        return True

    def check_boot(self, now: float | None = None) -> bool:
        """Give up a machine whose agent hasn't dialled back within its boot grace (the machine's
        ``boot_grace_s``): delete it, count its Ducks gone (so their Ponds fail with this reason, and the console
        tail where the provider keeps one) and drop the jobs queued for it; the next spawn starts a new machine.
        Before, a machine whose boot failed (a package install, say) stayed the Pool's machine: every Duck sent
        to it failed as lost contact, it was never replaced, and it billed on (the 0.10.0rc2 smoke test).
        Returns whether it gave one up."""
        now = time.monotonic() if now is None else now
        with self._lock:
            agent = getattr(self.machine, "agent_id", None)
            if agent is None or agent == self._heard or self._stopping:
                return False
            if self._booting is None or self._booting[0] != agent:
                self._booting = (agent, now)
                return False
            waited = now - self._booting[1]
            if waited < getattr(self.machine, "boot_grace_s", DEFAULT_BOOT_GRACE_S):
                return False
            self._booting = None
            self._jobs = []
            for key, state in list(self._state.items()):
                if state in ("pending", "running"):
                    self._state[key] = "exited"
            self._stopping = True
        try:
            console = getattr(self.machine, "console", lambda: None)()
        except Exception:  # noqa: BLE001 - the reason stands without the console
            console = None
        reason = (f"the '{self.pool}' Pool machine's agent never dialled back within {int(waited)}s of its start, "
                  "so the machine was deleted; a new one starts on the next run")
        self._boot_error = f"{reason}. Console: {console}" if console else reason
        log.warning("pool '%s': %s", self.pool, self._boot_error)
        try:
            self.machine.stop()
        finally:
            with self._lock:
                self._stopping = False
        return True

    def _hear(self, agent_id: str | None) -> None:
        """Caller holds the lock: the current machine's agent has been heard from."""
        self._heard = agent_id or getattr(self.machine, "agent_id", None)
        self._boot_error = None

    # ── the launcher seam ─────────────────────────────────────────────────────

    def ensure(self, pond_key: str, version: str, source_path: str, duck: dict | None = None) -> None:
        from ..keys import split_pond_key, worker_module

        with self._lock:
            if self._state.get(pond_key) in ("pending", "running"):
                return
            if not self._stopping:  # else the stop starts a new machine once the old one is going
                self.machine.start()
            name, major = split_pond_key(pond_key)
            # The Pond's Flock settings travel on each begin_run job (flock.job_settings), not here.
            self._jobs.append({"kind": "ensure", "pond": name, "major": major,
                               "version": version, "source_path": source_path, "env": {},
                               "module": worker_module(duck)})
            self._state[pond_key] = "pending"

    def terminate(self, pond_key: str, wait: bool = False) -> None:
        from ..keys import split_pond_key

        with self._lock:
            if self._state.get(pond_key) not in ("pending", "running"):
                return
            name, major = split_pond_key(pond_key)
            self._jobs = [j for j in self._jobs
                          if not (j.get("pond") == name and j.get("major") == major)]
            self._jobs.append({"kind": "terminate", "pond": name, "major": major, "wait": wait})
            self._state[pond_key] = "exited"

    def is_running(self, pond_key: str) -> bool:
        with self._lock:
            live = self._state.get(pond_key) in ("pending", "running")
        if not live:
            return False
        # An agent-reported state is only as good as the machine under it: if that is gone, nothing on
        # it is running whatever the agent last said. Answering now fails the Pond promptly with the
        # machine's own reason, instead of every Pond on the Pool waiting out the silent-Duck window and
        # blaming its Duck. (Probed outside the lock — it is a network call.)
        if not self.machine.check():
            with self._lock:
                for key, state in list(self._state.items()):
                    if state in ("pending", "running"):
                        self._state[key] = "exited"
            return False
        return True

    def launch_error(self, pond_key: str) -> str | None:
        return self._boot_error or self.machine.error()

    @property
    def spot(self) -> bool:
        return bool(getattr(self.machine, "spot", False))

    def preempted(self, pond_key: str) -> bool:
        """Whether the Pool's machine was taken back by its provider, so a Duck lost with it was preempted."""
        check = getattr(self.machine, "preempted", None)
        return bool(check is not None and check())

    def shutdown_all(self) -> None:
        with self._lock:
            self._jobs = [{"kind": "shutdown"}]
            self._state.clear()
        self.machine.stop()

    # ── the agent protocol (drained by routes/pool.py) ────────────────────────

    def _stale(self, agent_id: str | None) -> bool:
        """An agent on a machine this launcher has since stopped or replaced (``None``: an agent that sends no id,
        taken as the current one)."""
        return agent_id is not None and agent_id != getattr(self.machine, "agent_id", None)

    def take_jobs(self, agent_id: str | None = None) -> list[dict]:
        with self._lock:
            if self._stale(agent_id):
                return [{"kind": "shutdown"}]
            if self._stopping:
                return []
            self._hear(agent_id)
            jobs, self._jobs = self._jobs, []
            if jobs:
                self._busy_at = time.monotonic()
            return jobs

    def on_event(self, payload: dict, agent_id: str | None = None) -> None:
        kind = payload.get("kind")
        if kind not in ("duck_started", "duck_exit") or self._stale(agent_id):
            return
        key = f"{payload.get('pond')}@{payload.get('major')}"
        with self._lock:
            self._hear(agent_id)
            self._busy_at = time.monotonic()  # a Duck exiting just now counts from now
            if kind == "duck_started":
                self._state[key] = "running"
            else:
                self._state[key] = "exited"
