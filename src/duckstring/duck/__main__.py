"""Duck entrypoint: ``python -m duckstring.duck --pond NAME --version V --catchment URL --token T``.

Wires :class:`DuckCore` (engine + ledger) to the :class:`RippleExecutor` and the long-poll
:class:`CatchmentClient`, then serves until the Catchment tells it to shut down (Pond idle). The Duck
keeps draining in-flight Pond Runs and buffering events regardless of Catchment availability.
"""

from __future__ import annotations

import argparse
import logging
import os
import queue
import signal
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from ..engine import NEVER
from ..engine import pond as ledger
from .client import CatchmentClient
from .core import DuckCore, Event
from .executor import RippleExecutor, load_topology


def _now() -> datetime:
    return datetime.now(timezone.utc)


# An active Pond Run (the Duck has outstanding work) must have a Ripple actually executing. If none is
# for this long, the Run is wedged — report it as a Pond failure rather than hang forever. Generous,
# to absorb the momentary gap between one Ripple finishing and the next being launched.
_STUCK_GRACE_S = 30.0

log = logging.getLogger("duckstring.duck")


def _orphan_after_s() -> float | None:
    """How long an idle Duck waits without hearing from its Catchment before it exits
    (``DUCKSTRING_DUCK_ORPHAN_MINUTES``, default 60; 0 never exits). The Catchment's own setting arrives
    on each ``begin_run`` job and replaces this, since a cloud Duck doesn't inherit the Catchment's
    environment. Ducks are spawned automatically, so one whose Catchment is gone for good (deleted, or a
    hard stop that skipped its own cleanup) would otherwise run, and on a cloud machine bill, forever. A
    Duck with a Run in flight keeps going regardless: it finishes and persists, and the clock only
    matters once it is idle."""
    return _orphan_s(os.environ.get("DUCKSTRING_DUCK_ORPHAN_MINUTES"))


_SECRETS_SET: set[str] = set()


def apply_secrets(secrets: dict[str, str] | None) -> None:
    """Set the secrets the Pond declares (``[pond] secrets``, resolved by the Catchment for each Run) in this
    process's environment, where Ripples read them (``os.environ``, dbt's ``env_var``, credential chains), and
    unset the ones an earlier job set that this one no longer carries (removed from the store, or from the
    declaration). One Duck runs one Pond, so the environment is the Pond's."""
    secrets = secrets or {}
    for name in _SECRETS_SET - set(secrets):
        os.environ.pop(name, None)
    for name, value in secrets.items():
        os.environ[name] = value
    _SECRETS_SET.clear()
    _SECRETS_SET.update(secrets)


def _orphan_s(raw) -> float | None:
    """Minutes (a number or its text; blank for the default of 60) as seconds, or None for never."""
    raw = str(raw).strip() if raw is not None else ""
    minutes = float(raw) if raw else 60.0
    return minutes * 60.0 if minutes > 0 else None


# Idle poll backoff. Job delivery is a poll (routes/duck.py explains why it is not a long poll), so the
# interval IS the dispatch latency — keep it short while there is any reason to expect work, and back off
# when there is not. A flat 0.1 s meant ten requests a second forever: unnoticeable beside a local
# Catchment, but continuous network round-trips for a remote Duck, and enough log noise to actively
# hinder debugging one.
_POLL_MIN_S = 0.1
_POLL_MAX_S = 2.0


def _poll_delay(idle_rounds: int) -> float:
    """Back off geometrically from _POLL_MIN_S to _POLL_MAX_S over consecutive empty polls. A Duck that
    has just been told to do something, or is mid-run, resets to the floor — so responsiveness is
    unchanged exactly when it matters."""
    return min(_POLL_MIN_S * (2 ** idle_rounds), _POLL_MAX_S)


class _RunResourceMonitor:
    """Samples the Duck's process tree while Pond Runs are in flight, and only then (observability only).

    Polls RSS and CPU in memory every ~1.5s, so a short Run (<15s) still gets an accurate min/mean/peak, and
    emits a ``resource_sample`` event every 15s during a longer one. A Run's entry ends with its own
    ``run_completed``/``contract_failed``/``failed`` (its summary rides on that event), or without a summary
    when a completion at a later freshness overtakes it (a Ripple's Run coalesces the demand below it, so an
    earlier Run need never complete on its own), when it is ``released`` or parked on a missing Source, and in
    any case once the Duck is idle. The process tree's memory is shared by every Run in flight on this Duck.
    """

    _SAMPLE_EVERY_S = 1.5
    _EMIT_EVERY_S = 15.0

    def __init__(self) -> None:
        self._runs: dict[datetime, dict] = {}
        self._samplers: dict[int, object] = {}
        self._last_sample: float = 0.0

    def active(self) -> bool:
        return bool(self._runs)

    def _read(self) -> tuple[int, float] | None:
        try:
            import psutil

            pid = os.getpid()
            root = self._samplers.get(pid) or psutil.Process(pid)
            procs = [root, *root.children(recursive=True)]
            rss, cpu, seen = 0, 0.0, {}
            for p in procs:
                p = self._samplers.get(p.pid, p)
                seen[p.pid] = p
                try:
                    cpu += p.cpu_percent(None)  # since this process's previous call (0.0 on the first)
                    rss += p.memory_info().rss
                except (psutil.Error, OSError):
                    continue
            self._samplers = seen
            cpu_pct = min(100.0, max(0.0, cpu / (psutil.cpu_count() or 1)))
            return int(rss), round(cpu_pct, 2)
        except Exception:
            return None

    @staticmethod
    def _fold(st: dict, rss: int, cpu: float | None, now_iso: str) -> None:
        st["min_mem"] = rss if st["n_mem"] == 0 else min(st["min_mem"], rss)
        st["max_mem"] = max(st["max_mem"], rss)
        st["sum_mem"] += rss
        st["n_mem"] += 1
        if cpu is not None:
            st["min_cpu"] = cpu if st["n_cpu"] == 0 else min(st["min_cpu"], cpu)
            st["max_cpu"] = max(st["max_cpu"], cpu)
            st["sum_cpu"] += cpu
            st["n_cpu"] += 1
        st["last_point"] = {"t": now_iso, "memory_bytes": rss, "cpu_percent": cpu or 0.0}
        if st["first_point"] is None:
            st["first_point"] = st["last_point"]

    def begin(self, f: datetime) -> None:
        now_m = time.monotonic()
        if f in self._runs:
            return
        self._runs[f] = {
            "min_mem": 0, "max_mem": 0, "sum_mem": 0, "n_mem": 0,
            "min_cpu": 0.0, "max_cpu": 0.0, "sum_cpu": 0.0, "n_cpu": 0,
            "last_emit": now_m, "emitted": 0, "first_point": None, "last_point": None,
        }
        point = self._read()
        self._last_sample = now_m
        if point and point[0] > 0:
            # Memory only: the CPU reading covers the time since the previous sample, which may be idle time
            # before this Run (it primes the counters for the next sample).
            self._fold(self._runs[f], point[0], None, _now().isoformat())

    def tick(self, core: DuckCore) -> None:
        if not self._runs:
            return
        now_m = time.monotonic()
        if now_m - self._last_sample < self._SAMPLE_EVERY_S:
            return
        self._last_sample = now_m
        point = self._read()
        if not point or point[0] <= 0:
            return
        rss, cpu = point
        now_iso = _now().isoformat()
        for f, st in self._runs.items():
            self._fold(st, rss, cpu, now_iso)
            if now_m - st["last_emit"] >= self._EMIT_EVERY_S:
                st["last_emit"] = now_m
                st["emitted"] += 1
                core.events.append(Event(
                    kind="resource_sample", f=f,
                    resources={"sampled_at": now_iso, "memory_bytes": rss, "cpu_percent": cpu},
                ))

    def _finish(self, f: datetime) -> dict | None:
        st = self._runs.pop(f, None)
        if st is None:
            return None
        point = self._read()
        if point and point[0] > 0:
            self._fold(st, point[0], point[1], _now().isoformat())
        if st["n_mem"] == 0:
            return None
        samples: list[dict] = []
        if st["emitted"] == 0 and st["first_point"] is not None:
            samples.append(st["first_point"])
        if st["last_point"] is not None and (not samples or samples[-1]["t"] != st["last_point"]["t"]):
            samples.append(st["last_point"])
        n_cpu = max(1, st["n_cpu"])
        return {
            "peak_memory_bytes": int(st["max_mem"]),
            "mean_memory_bytes": int(round(st["sum_mem"] / st["n_mem"])),
            "min_memory_bytes": int(st["min_mem"]),
            "peak_cpu_percent": round(float(st["max_cpu"]), 2),
            "mean_cpu_percent": round(float(st["sum_cpu"] / n_cpu), 2),
            "min_cpu_percent": round(float(st["min_cpu"]), 2),
            "emitted_samples": int(st["emitted"]),
            "samples": samples,
        }

    def settle(self, events: list[Event], idle: bool) -> None:
        """End the entries the events just buffered close (attaching a Run's summary to its own event), and
        every entry once the Duck is idle."""
        for ev in events:
            if ev.kind in ("run_completed", "contract_failed", "failed"):
                ev.resources = self._finish(ev.f)
                if ev.kind == "run_completed":  # every Ripple is at ev.f or later: older Runs are done too
                    for f in [f for f in self._runs if f < ev.f]:
                        self._runs.pop(f, None)
            elif ev.kind in ("released", "missing_source"):
                self._runs.pop(ev.f, None)
            elif ev.kind == "pond_failed":
                self._runs.clear()
        if idle:
            self._runs.clear()


def serve(core: DuckCore, executor: RippleExecutor, client: CatchmentClient,
          orphan_after: float | None = None) -> None:
    """Single-threaded event loop fed by a poll thread (jobs) and executor callbacks (completions).
    ``orphan_after`` (seconds) overrides :func:`_orphan_after_s`."""
    if orphan_after is None:
        orphan_after = _orphan_after_s()
    q: queue.Queue = queue.Queue()
    stop = threading.Event()
    inflight = 0  # Ripple Runs currently executing in the pool
    last_progress = _now()  # last time a Ripple was launched or finished
    # Async Persist (plans/persist.md): after a run publishes locally (run_completed already buffered —
    # co-located Sinks are NOT delayed), mirror the output to the durable layer off-loop, then buffer a
    # `persist` event. One mirror at a time, COALESCING: runs completing mid-mirror set `pending`, and the
    # finished mirror immediately re-runs at the newest f (a mirror is a reconcile — persisting at f2
    # covers f1, so only the latest pending f matters).
    persist_state = {"running": False, "pending": None}

    def _start_persist(f):
        if getattr(executor, "persist_dir", None) is None:
            return  # no durable layer configured — publish is the only copy (exact pre-persist behaviour)
        if persist_state["running"]:
            persist_state["pending"] = f
            return
        persist_state["running"] = True

        def _run(f=f):
            err = None
            started = _now()
            # One retry after a pause: a persist is a reconcile, so a second attempt is safe, and the first
            # S3 call in a fresh Duck could fail on a half-imported module (a KeyError from botocore or
            # urllib3) when the S3 client was first built concurrently (the 0.7.1rc1 smoke test, two Ducks).
            for attempt in (1, 2):
                try:
                    executor.persist()
                    err = None
                    break
                except Exception as exc:
                    err = _msg(exc)
                    if attempt == 1:
                        time.sleep(1.0)
            q.put(("persisted", (f, err, started, _now())))

        threading.Thread(target=_run, daemon=True).start()

    deliveries: set[tuple[str, str]] = set()  # Spouts being delivered here, (spout key, f)

    def _start_delivery(data):
        """Deliver one of this Pond's Spouts from its local publish (lean-catchment part 2), off-loop, then report
        it as a ``spout`` event. A delivery already running here (re-sent after a Catchment restart) isn't
        started twice: its report answers both."""
        job = data["job"]
        key = (job["spout_key"], job["f"])
        if key in deliveries:
            return
        deliveries.add(key)
        from ..egress.credentials import add_resolved

        add_resolved(data.get("credentials"))

        def _run():
            from ..egress.deliver import deliver_spout

            started, err, tb = _now(), None, None
            try:
                deliver_spout(executor.root, job, getattr(executor, "data_root", None))
            except Exception as exc:  # noqa: BLE001 - any failure is the Catchment's to handle
                err, tb = _msg(exc), _tb(exc)
            q.put(("delivered", (key, err, tb, started, _now())))

        threading.Thread(target=_run, daemon=True).start()

    def _poll_loop():
        idle_rounds = 0
        while not stop.is_set():
            jobs = client.poll_jobs()
            for job in jobs:
                q.put(("job", job))
            if getattr(client, "woken", False):
                idle_rounds = 0        # the Catchment held the poll: a job was queued, or the hold ended
                continue
            if jobs or inflight:
                idle_rounds = 0        # work arrived or is running — stay responsive
                if not jobs:
                    stop.wait(_POLL_MIN_S)
            else:
                stop.wait(_poll_delay(idle_rounds))
                idle_rounds += 1

    def _launch(names):
        nonlocal inflight, last_progress
        for name in names:
            inflight += 1
            last_progress = _now()
            start_f = core.state.states[name].start_f  # the run's freshness, exposed as pond.f
            executor.submit(
                name,
                start_f,
                core.previous_f_for(start_f, name),  # the prior run's freshness, exposed as pond.previous_f
                on_done=lambda n, started, finished, lineage=None: q.put(("done", (n, started, finished, lineage))),
                on_error=lambda n, exc, started, finished: q.put(("error", (n, exc, started, finished))),
                sources_changed=core.sources_changed_for(start_f),  # backs pond.sources_changed()
                skip_sink=(lambda f=start_f: core.mark_skipped(f)),  # backs pond.skip() for this Run
                change_sink=core.change_sink(start_f, name),  # backs pond.changed() and held tables
                # where the previous Run read each Source up to: this Run reads its changes from there
                previous_positions=core.previous_positions_for(start_f, name),
            )

    poller = threading.Thread(target=_poll_loop, daemon=True)
    poller.start()

    shutdown_requested = False
    idle_memory = None  # the floor the Catchment set for this Duck's idle times (begin_run's idle_memory)
    resmon = _RunResourceMonitor()
    try:
        while True:
            try:
                kind, data = q.get(timeout=1.0)
            except queue.Empty:
                kind, data = None, None

            mark = len(core.events)  # the events this round buffers (resmon.settle)
            try:
                if kind == "job":
                    if data.get("kind") == "shutdown":
                        shutdown_requested = True
                        if data.get("replaced"):
                            core.replaced = True  # a failing Ripple gives up its Run rather than retry old code
                            core.release_unstarted(_now())  # the Runs it hasn't started go to the new version
                        # Going idle: trim the overwrite versions no Sink still reads, so a large table
                        # isn't left on disk twice. Only when no Run is in flight (its publish prunes).
                        if "retain_from" in data and core.idle():
                            if executor.prune(_retain_from(data)) and core.last_begin_f > NEVER:
                                _start_persist(core.last_begin_f)  # carry the deletions to the durable layer
                    elif data.get("kind") == "deliver":
                        _start_delivery(data)
                    elif data.get("kind") == "begin_run":
                        # A Run after a shutdown means the Catchment wants this Duck again: stay once it's done.
                        shutdown_requested = False
                        # Memory slots (plans/memory-budget.md): DuckDB's limit is set only when the Duck has
                        # nothing in flight (a running query can't be resized dependably), so a pipelined Run
                        # shares the grant its Duck went busy with.
                        if data.get("memory_limit") and core.idle() and inflight == 0:
                            executor.set_memory_limit(data["memory_limit"])
                        if data.get("idle_memory"):
                            idle_memory = data["idle_memory"]
                        if "orphan_minutes" in data:  # the Catchment's setting (see _orphan_after_s)
                            orphan_after = _orphan_s(data["orphan_minutes"])
                        prev = data.get("previous_f")
                        # Each Source's read position (what it had published when this Run started): every
                        # read of it is at that point, and a stale local publish is rejected
                        # (registry.resolve_data_dir). Plus the retention bound for this line's own overwrite
                        # versions, applied at its publish.
                        executor.begin_run_inputs(
                            datetime.fromisoformat(data["f"]), data.get("read_positions"),
                            _retain_from(data), force=data.get("force", False), flock=data.get("flock"),
                            puddles=data.get("puddles"),
                        )
                        executor.exact_ints = bool(data.get("exact_ints"))  # the line's: see RunInputs
                        if "secrets" in data:  # [pond] secrets, for the Ripples' environment
                            apply_secrets(data["secrets"])
                        if data.get("app_data"):  # where Apps' Records and Media are (app_data.py)
                            from ..app_data import set_locations

                            set_locations(data["app_data"].get("records"), data["app_data"].get("media"),
                                          client.app_data_transport(), records_ca=data["app_data"].get("records_ca"))
                        if data.get("rebuild"):
                            executor.wipe()  # cold reset: the run rebuilds from scratch
                        run_f = datetime.fromisoformat(data["f"])
                        resmon.begin(run_f)
                        _launch(core.begin_run(
                            run_f, _now(),
                            retry_immediately=data.get("immediate_retries", 0),
                            force=data.get("force", False),
                            previous_f=datetime.fromisoformat(prev) if prev else NEVER,
                            contract=data.get("contract"),
                            sources_changed=data.get("sources_changed", True),
                            rebuild=bool(data.get("rebuild")),
                            read_positions=data.get("read_positions"),
                            previous_positions=data.get("previous_positions"),
                        ))
                elif kind == "done":
                    inflight -= 1
                    last_progress = _now()
                    name, started, finished, lineage = data
                    events_before = len(core.events)
                    _launch(core.ripple_completed(
                        name, _now(), started_at=started, finished_at=finished,
                        # the publish keeps the published copy of what the Run held unchanged
                        export=lambda f, contract: executor.export(
                            f, contract, held=core.held_for(f), previous_f=core.previous_f_for(f),
                            previous_positions=core.previous_positions_for(f)),
                        lineage=lineage,
                    ))
                    # A run just completed (locally published) → kick off/queue the async persist for it.
                    for ev in core.events[events_before:]:
                        if ev.kind == "run_completed":
                            _start_persist(ev.f)
                elif kind == "delivered":
                    (spout, df), derr, dtb, dstarted, dfinished = data
                    deliveries.discard((spout, df))
                    if derr:
                        log.error("[%s] delivering Spout %s at %s failed: %s", core.pond_name, spout, df, derr)
                    core.events.append(Event(kind="spout", f=datetime.fromisoformat(df), spout=spout,
                                             status="failed" if derr else "success", error=derr, traceback=dtb,
                                             started_at=dstarted, finished_at=dfinished))
                elif kind == "persisted":
                    pf, perr, pstarted, pfinished = data
                    if perr:
                        log.error("[%s] persist at %s failed: %s", core.pond_name, pf, perr)
                    core.events.append(Event(kind="persist", f=pf,
                                             status="failed" if perr else "success", error=perr,
                                             started_at=pstarted, finished_at=pfinished))
                    persist_state["running"] = False
                    if persist_state["pending"] is not None:
                        nf, persist_state["pending"] = persist_state["pending"], None
                        _start_persist(nf)
                elif kind == "error":
                    inflight -= 1
                    last_progress = _now()
                    name, exc, started, finished = data
                    from ..core import MissingSourceAsset
                    if isinstance(exc, MissingSourceAsset):
                        # A read of an unpublished Source asset — waiting, not broken. Park it (no retry,
                        # no failure); the Catchment blocks the Pond with a reason. See plans/reset.md.
                        log.warning("[%s] ripple %s waiting on %s.%s", core.pond_name, name, exc.source, exc.table)
                        _launch(core.ripple_missing_source(
                            name, exc.source, exc.table, _now(), started_at=started, finished_at=finished,
                        ))
                    else:
                        log.error("[%s] ripple %s failed: %s", core.pond_name, name, exc)
                        _launch(core.ripple_failed(
                            name, _now(), started_at=started, finished_at=finished,
                            error=_msg(exc), traceback=_tb(exc),
                        ))

                resmon.settle(core.events[mark:], idle=core.idle() and inflight == 0)
                resmon.tick(core)
                core.flush(client.post_event)
                if idle_memory and core.idle() and inflight == 0:
                    executor.set_memory_limit(idle_memory)  # nothing in flight: release DuckDB's cache
            except Exception as exc:
                # A Pond-level error (e.g. a failed ledger write): report it against the most recent
                # Pond Run and exit. The Catchment fails the Pond (and may retry it on change).
                log.error("[%s] pond-level failure: %s", core.pond_name, exc)
                _report_pond_failure(core, client, _msg(exc), _tb(exc))
                break

            # Watchdog: outstanding work but nothing running, past the grace period → the Run is stuck.
            if not core.idle() and inflight == 0 and (_now() - last_progress).total_seconds() > _STUCK_GRACE_S:
                log.error("[%s] stuck: active Pond Run with no running Ripple", core.pond_name)
                _report_pond_failure(core, client, "stuck: active Pond Run with no running Ripple")
                break

            # Shutdown only when idle, events drained, AND no persist is in flight or queued — a killed
            # mid-mirror persist is replay-safe but would leave persisted_f needlessly behind.
            if shutdown_requested and core.idle() and not core.events and not deliveries \
                    and not persist_state["running"] and persist_state["pending"] is None:
                break

            # Orphaned: idle, nothing persisting, and no word from the Catchment for orphan_after. Exit
            # rather than wait forever. Buffered events are dropped with the Duck; a Catchment that does
            # come back re-dispatches any Run it never heard finish, and the re-run is idempotent.
            if orphan_after is not None and core.idle() and inflight == 0 and not deliveries \
                    and not persist_state["running"] and persist_state["pending"] is None \
                    and time.monotonic() - client.last_contact > orphan_after:
                log.warning("[%s] no contact with the Catchment for %.0f minutes while idle; exiting",
                            core.pond_name, orphan_after / 60)
                break
    finally:
        stop.set()
        executor.shutdown()
        client.close()


def _retain_from(job: dict):
    """A job's ``retain_from``: a datetime, ``None`` (keep only the newest version), or ``KEEP_ALL`` when
    the job carries none (prune nothing)."""
    from ..dataplane import KEEP_ALL

    if "retain_from" not in job:
        return KEEP_ALL
    raw = job["retain_from"]
    return datetime.fromisoformat(raw) if raw else None


def _msg(exc: BaseException) -> str:
    """A compact, single-line failure message for the UI/DB (type + first line, length-capped)."""
    text = f"{type(exc).__name__}: {exc}".strip().splitlines()[0]
    return text[:500]


def _tb(exc: BaseException) -> str | None:
    """The full formatted traceback for the failure (length-capped), or None if unavailable."""
    if exc.__traceback__ is None:
        return None
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return text[:8000]


def _report_pond_failure(
    core: DuckCore, client: CatchmentClient, error: str | None = None, tb: str | None = None
) -> None:
    """Best-effort: buffer + flush a Pond-level failure for the Catchment (the Duck then exits)."""
    try:
        core.pond_failed(error, tb)
        core.flush(client.post_event)
    except Exception:
        pass


def _stop_on_sigterm() -> None:
    """End at once on SIGTERM, as any process does by default. A launcher stops a Duck with SIGTERM (a Kill, a
    compute move, a preemption, an idle stop), and in a container the Duck is often PID 1, which the kernel never
    ends on a signal it has no handler for: the Duck ran on until the platform's force-kill (Fargate 30 s, longer
    elsewhere), still billed. Nothing is waited for: the Catchment re-dispatches what it never heard finish, and a
    new Duck recovers from its ledger."""
    def _stop(signum, _frame):
        log.warning("stopped (signal %d); exiting", signum)
        logging.shutdown()
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, _stop)


def main() -> None:
    from ..catchment.registry import pond_major_dir

    ap = argparse.ArgumentParser(prog="duckstring.duck")
    ap.add_argument("--pond", required=True)
    ap.add_argument("--major", required=True, type=int)
    ap.add_argument("--version", required=True)
    ap.add_argument("--catchment", required=True)
    ap.add_argument("--token", default="")
    ap.add_argument("--root", required=True)
    ap.add_argument("--source-path", required=True, help="pond source dir relative to root")
    ap.add_argument("--data-root", default="", help="data-plane root URI (object store / Volume / path); "
                                                    "empty = under the state root")
    ap.add_argument("--persist-root", default="", help="durable persist layer (plans/persist.md): publish "
                                                       "locally, async-mirror here; empty = publish to "
                                                       "--data-root directly (remote Duck / no cloud)")
    ap.add_argument("--audience", default="", help="Google identity-token audience for a private Catchment on "
                                                   "Cloud Run behind a custom domain")
    args = ap.parse_args()
    _stop_on_sigterm()
    # Configure logging at entry: without this a Duck has no handler, so INFO is dropped and
    # WARNING+ goes through the bare last-resort handler with no timestamp.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # The Azure SDK and httpx log every HTTP request at INFO (httpx: each job poll, about one a second), which
    # buries the Duck's own lines; a Databricks App's log keeps only its newest lines, so they pushed out the rest.
    logging.getLogger("azure").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    root = Path(args.root)
    data_root = args.data_root or None
    persist_root = args.persist_root or None
    source_dir = root / args.source_path
    client = CatchmentClient(args.catchment, args.pond, args.major, args.token, version=args.version,
                             audience=args.audience or None)
    if not source_dir.is_dir():
        # Remote-Duck boot (prereqs D6): this host doesn't share the Catchment's disk — fetch the
        # deployed source bundle over the duck channel and unpack it where the executor expects it.
        _unpack_artifact(client.fetch_artifact(), source_dir)
        log.info("[%s@%s] fetched source artifact -> %s", args.pond, args.major, source_dir)
    _use_pond_env(root, source_dir, client)
    from ..storage import warm_imports

    warm_imports(data_root, persist_root)  # before serve() starts the persist and Ripple threads
    parents = load_topology(source_dir)
    major_dir = pond_major_dir(root, args.pond, args.major)
    major_dir.mkdir(parents=True, exist_ok=True)
    con = ledger.connect(major_dir / "pond.db")
    core = DuckCore(f"{args.pond}@{args.major}", con, parents, version=args.version)  # name@major for log lines

    # A dbt-mode Pond runs its models via dbt, not @ripple functions — a different executor entirely.
    from ..core import read_pond_toml
    from ..dbt_mode import dbt_project_subpath
    if dbt_project_subpath(read_pond_toml(source_dir)):
        from .dbt_executor import DbtExecutor
        executor = DbtExecutor(args.pond, args.major, args.version, args.source_path, root,
                               data_root=data_root, persist_root=persist_root)
    else:
        executor = RippleExecutor(args.pond, args.major, args.version, args.source_path, root,
                                  data_root=data_root, persist_root=persist_root)
    # Puddle Sources are read through this Catchment, which forwards to the one they live on (catchment/puddles.py).
    executor.puddle_transport = client.puddle_transport()
    serve(core, executor, client)


# While a Duck builds its Pond's environment it hasn't polled for jobs yet, so it reports in on this
# interval: any event counts as contact, and the Catchment would otherwise judge a long build a silent Duck.
_BUILD_HEARTBEAT_S = 15.0


def _use_pond_env(root: Path, source_dir: Path, client: CatchmentClient) -> None:
    """Switch to the Pond's own environment (plans/pond-environments.md), building it on this machine if
    needed, by re-executing this Duck under that environment's Python. A no-op for a Pond on the default
    environment, or when already running in the Pond's. A failed build is reported as a Pond failure
    with uv's output, and the Duck exits."""
    import os

    from ..environments import REEXEC_ENV, EnvError, duck_python, pond_env

    if os.environ.get(REEXEC_ENV):
        return
    try:
        declared = pond_env(source_dir) is not None
    except EnvError:
        declared = True  # a missing lock: duck_python raises it below, and it's reported like a failed build
    if not declared:
        return
    done = threading.Event()

    def _heartbeat():
        while not done.is_set():
            client.post_event({"kind": "booting"})
            done.wait(_BUILD_HEARTBEAT_S)

    threading.Thread(target=_heartbeat, daemon=True).start()
    try:
        python = duck_python(root, source_dir)
    except Exception as exc:
        done.set()
        detail = str(exc).strip()
        last = detail.splitlines()[-1] if detail else type(exc).__name__
        log.error("building the Pond's environment failed: %s", detail)
        client.post_event({"kind": "pond_failed", "status": "failed",
                           "error": f"Building the Pond's environment failed: {last}"[:500],
                           "traceback": detail[-8000:]})
        client.close()
        sys.exit(1)
    done.set()
    if python is None:
        return
    log.info("switching to the Pond's environment: %s", python)
    os.environ[REEXEC_ENV] = "1"
    client.close()
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(str(python), [str(python), "-m", "duckstring.duck", *sys.argv[1:]])


def _unpack_artifact(tar_bytes: bytes, dest: Path) -> None:
    """Unpack a fetched source bundle under ``dest``, refusing member paths that escape it (the
    stdlib data filter where available — 3.12+, and backported 3.10.12/3.11.4 — else a manual check)."""
    import io
    import tarfile

    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:  # pragma: no cover — pre-backport interpreters
            base = dest.resolve()
            for m in tar.getmembers():
                if not (base / m.name).resolve().is_relative_to(base):
                    raise ValueError(f"artifact member escapes destination: {m.name}")
            tar.extractall(dest)


if __name__ == "__main__":
    main()
