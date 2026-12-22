"""DuckCore — the transport-free heart of a Duck.

Wires the :class:`~duckstring.engine.worker.WorkerState` to the run ledger and an outgoing
event buffer. It is driven by two inputs — ``begin_run(F)`` from the Catchment and ``ripple_completed``
from the executor — and produces two outputs — the list of Ripple **names to launch** and buffered
**events** to report. Threads, the executor, and HTTP live in :mod:`.executor` / :mod:`.client` /
``__main__`` so this stays deterministically testable.

Resilience: every state change is persisted to the ledger before it is reported, and events are
buffered until the Catchment acknowledges them — so a Pond Run completes (and is recoverable) with no
Catchment involvement.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..changes import ChangeLedger
from ..engine import NEVER, worker
from ..engine import pond as ledger
from ..schema_contract import ContractViolation


@dataclass
class Event:
    """A buffered report to the Catchment. ``kind`` is ``"ripple"`` or ``"run_completed"``; idempotent
    on ``(kind, ripple, f)`` so replay after a reconnect is safe. ``started_at``/``finished_at`` are
    the Ripple's wall-clock execution span (telemetry for the run-history duration)."""

    kind: str
    f: datetime
    ripple: str | None = None
    status: str = "success"
    retry: int = 0  # attempt index for a ripple/failed event (0 = first try); the retry trace
    error: str | None = None  # failure message (for a failed ripple/run), surfaced in the UI + DB
    traceback: str | None = None  # full traceback for the failure, if any
    started_at: datetime | None = None
    finished_at: datetime | None = None
    schema: dict | None = None  # published output schema (run_completed) — captured as the version contract
    changed: bool = True  # did this Pond Run change its output? False = a pass (pond.skip() / empty delta).
                          # Set on the Run-completing ripple event + run_completed; holds changed_f at the
                          # Catchment so downstream skips. See plans/no-change-skip.md.
    source: str | None = None  # missing_source event: the Source + table the Ripple couldn't read (it is
    table: str | None = None   # not published) — the Catchment parks the Pond blocked-with-a-reason.
    lineage: dict | None = None  # the Ripple's observed reads/writes ({"reads": [[source|None, table]…],
                                 # "writes": [name…]}) — persisted per attempt at the Catchment
                                 # (plans/lineage.md Phase 1).
    spout: str | None = None  # spout event: the Spout this Duck delivered (its key), at ``f`` (lean-catchment part 2)
    flock: dict | None = None  # Flock dispatches during THIS Ripple Run ({dispatched, failed, last_error}
                               # — a delta, see flock.take_stats), accumulated Catchment-side so a
                               # degrading Flock is visible (/metrics + /api/status): a failed dispatch
                               # still runs local, so it is otherwise indistinguishable from a working
                               # one. Observability only — never engine state.
    resources: dict | None = None  # per-run resource summary / 15s sample telemetry (observability only)

    def payload(self) -> dict:
        d = {"kind": self.kind, "f": self.f.isoformat(), "status": self.status, "retry": self.retry,
             "changed": self.changed}
        if self.ripple is not None:
            d["ripple"] = self.ripple
        if self.error is not None:
            d["error"] = self.error
        if self.traceback is not None:
            d["traceback"] = self.traceback
        if self.started_at is not None:
            d["started_at"] = self.started_at.isoformat()
        if self.finished_at is not None:
            d["finished_at"] = self.finished_at.isoformat()
        if self.schema is not None:
            d["schema"] = self.schema
        if self.spout is not None:
            d["spout"] = self.spout
        if self.source is not None:
            d["source"] = self.source
        if self.table is not None:
            d["table"] = self.table
        if self.lineage is not None:
            d["lineage"] = self.lineage
        if self.flock is not None:
            d["flock"] = self.flock
        if self.resources is not None:
            d["resources"] = self.resources
        return d


class DuckCore:
    def __init__(self, pond_name: str, con, parents: dict[str, list[str]], optional=None,
                 version: str | None = None):
        self.pond_name = pond_name
        self.con = con
        self.version = version  # the code this Duck runs: its ledger rows are its own (ledger.load_state)
        self.state = ledger.load_state(con, parents, optional, version=version)
        # Read positions (plans/source-read-positions.md): each Run's, from its job (first job wins unless a
        # Force), each Run's previous ones (where the previous completed Run read up to; None: from
        # previous_f), and each Ripple's at its last completed Run (kept in the ledger).
        self._positions: dict[datetime, dict[str, str] | None] = {}
        self._previous_positions: dict[datetime, dict[str, str] | None] = {}
        self._ripple_positions = ledger.load_positions(con, version=version)
        self.events: list[Event] = []  # buffered, awaiting delivery to the Catchment
        self.attempts: dict[str, int] = {}  # ripple name → attempt index of its current in-flight run
        self.last_begin_f: datetime = NEVER  # freshness of the most recently started Pond Run
        self._previous_f: dict[datetime, datetime] = {}  # Pond Run freshness → the prior run's freshness
        self._rebuilds: set[datetime] = set()  # Pond Runs that read their Sources in full (a Rebuild)
        self.contract: dict | None = None  # the major line's additive schema contract (gated at publish)
        self.replaced = False  # a redeploy replaced this Duck's version (a shutdown job's ``replaced``)
        # No-change tracking (plans/no-change-skip.md), keyed by Pond Run freshness so concurrent Runs
        # don't cross-contaminate. ``_skipped`` holds Runs a Ripple marked no-change via ``pond.skip()``;
        # ``_sources_changed`` is the engine's verdict (exposed to Ripples as ``pond.sources_changed()``).
        self._skipped: set[datetime] = set()
        self._holding_all: set[datetime] = set()  # skipped Runs being published: they hold every table
        self._sources_changed: dict[datetime, bool] = {}
        # Per-object change (plans/change-detection.md): what each Ripple of each Run wrote, checked or
        # held. Consulted by Ripple code (``pond.changed``) and by the publish (held tables keep their
        # published copy). In memory only: lost with the Duck, which republishes rather than misses.
        self.changes = ChangeLedger()

    def change_sink(self, f: datetime, ripple: str):
        """The change sink for a launch of ``ripple`` in the Run at ``f``. A relaunch (an immediate retry,
        a forced restart) clears what the earlier attempt recorded."""
        return self.changes.begin(f, ripple)

    def held_for(self, f: datetime) -> frozenset[str]:
        """The tables and Objects the Run at ``f`` holds unchanged (checked, not written): all of them for a Run
        a Ripple marked with ``pond.skip()`` (:data:`~duckstring.dataplane.HOLD_ALL`)."""
        if f in self._holding_all:
            from ..dataplane import HOLD_ALL

            return HOLD_ALL
        return self.changes.held(f)

    def mark_skipped(self, f: datetime) -> None:
        """A Ripple called ``pond.skip()`` for the Run at ``f`` — report it as a pass (changed=False)."""
        self._skipped.add(f)

    def sources_changed_for(self, f: datetime) -> bool:
        """The engine's "did any Source change" verdict for the Run at ``f`` (default True if unknown,
        e.g. a Run recovered from the ledger with no live begin_run)."""
        return self._sources_changed.get(f, True)

    def begin_run(
        self, f: datetime, now: datetime, retry_immediately: int = 0, force: bool = False,
        previous_f: datetime = NEVER, contract: dict | None = None, sources_changed: bool = True,
        rebuild: bool = False, read_positions: dict[str, str] | None = None,
        previous_positions: dict[str, str] | None = None,
    ) -> list[str]:
        """Start a Pond Run at freshness ``f`` (idempotent — completed Ripples are not re-stamped, unless
        ``force``, which recomputes every Ripple). ``retry_immediately`` is the Run's Ripple-retry budget
        (the Catchment's live setting); ``previous_f`` is the prior completed run's freshness (the
        Catchment computes it at dispatch), carried through to the Ripples as ``pond.previous_f``;
        ``contract`` is the major line's additive schema contract, vetted at publish; ``rebuild`` marks a
        Run that reads its Sources in full (``previous_f`` is ``NEVER``, whatever the Ripples last ran at).
        ``read_positions`` is where this Run reads each Source up to, and ``previous_positions`` where the
        previous completed Run did (``None``: unknown, read from ``previous_f``).
        Returns the Ripple names the caller must launch."""
        self.contract = contract
        self.state = worker.begin_run(self.state, f, retry_immediately, force=force)
        self.last_begin_f = max(self.last_begin_f, f)
        self._previous_f[f] = previous_f
        if force or f not in self._positions:  # a re-dispatch keeps the positions the Run started with
            self._positions[f] = dict(read_positions) if read_positions is not None else None
            self._previous_positions[f] = None if rebuild or previous_positions is None else dict(previous_positions)
        if rebuild:
            self._rebuilds.add(f)
        self._sources_changed[f] = sources_changed
        ledger.record_pond_run_start(self.con, f, now)
        return self._advance(now)

    def previous_f_for(self, f: datetime, ripple: str | None = None) -> datetime:
        """The prior run's freshness for the in-flight Pond Run at ``f`` (``NEVER`` if unknown — e.g.
        a Run recovered from the ledger after a Duck restart, with no live ``begin_run`` to carry it).

        Given the ``ripple`` about to run, it is that Ripple's own last completed freshness when that is
        later. The Catchment sends the Pond's ``end_f`` at dispatch, and Pond Runs pipeline: a Run
        dispatched while an earlier one is in flight is sent the same ``end_f`` as that earlier Run, but
        each Ripple runs its Pond Runs in order, so by the time it starts this one it has finished the
        earlier one. Without this, both Runs read the same Source changes, and a Ripple that applies
        them (the Trickle builder, an incremental aggregate) applies them twice."""
        if f not in self._previous_f:
            return NEVER
        carried = self._previous_f[f]
        if ripple is None or f in self._rebuilds:
            return carried
        own = self.state.states[ripple].end_f
        return own if carried < own < f else carried

    def previous_positions_for(self, f: datetime, ripple: str | None = None) -> dict[str, str] | None:
        """Where the Run before the in-flight Pond Run at ``f`` read each Source up to: its Sources' changes are
        read from there (``None``: unknown, read from :meth:`previous_f_for`). Moves with
        :meth:`previous_f_for`: when ``ripple`` goes on from its own later Run, the positions that Run read."""
        if f not in self._previous_f:
            return None
        carried = self._previous_f[f]
        if ripple is not None and f not in self._rebuilds:
            own = self.state.states[ripple].end_f
            if carried < own < f:
                return self._ripple_positions.get(ripple)
        return self._previous_positions.get(f)

    def pond_failed(self, error: str | None = None, traceback: str | None = None) -> None:
        """Buffer a Pond-level failure (a Duck error not tied to a Ripple — e.g. a failed ledger
        write). Attributed to the most recently started Pond Run; the Catchment fails the whole Pond."""
        self.events.append(Event(
            kind="pond_failed", f=self.last_begin_f, status="failed", error=error, traceback=traceback,
        ))

    def ripple_completed(
        self, name: str, now: datetime, started_at=None, finished_at=None, export=None, lineage=None,
    ) -> list[str]:
        """Record a finished Ripple, buffer a report, and (if a Pond Run just completed) export +
        buffer the run completion. ``started_at``/``finished_at`` are the Ripple's wall-clock span
        (run-history duration telemetry); ``lineage`` is the Ripple's observed reads/writes
        (plans/lineage.md). Returns any newly launchable Ripple names."""
        end_f = self.state.states[name].start_f
        positions = self._positions.get(end_f)
        ledger.record_ripple_complete(self.con, name, end_f, positions)
        self._ripple_positions[name] = positions
        self.state, rc = worker.complete_ripple(self.state, name, now)
        from .. import flock as _flock  # the Flock dispatch delta for THIS Ripple Run (None if it never ran)

        ripple_event = Event(kind="ripple", ripple=name, f=end_f, retry=self.attempts.pop(name, 0),
                             started_at=started_at, finished_at=finished_at, lineage=lineage,
                             flock=_flock.take_stats())
        self.events.append(ripple_event)
        if rc is not None:
            # The Run completed at this Ripple — decide whether its output changed and stamp it on this
            # (Run-completing) ripple event so the Catchment holds changed_f *before* it triggers
            # downstream, plus on run_completed for the pond_run flag (see plans/no-change-skip.md).
            changed = rc.f not in self._skipped
            self._skipped.discard(rc.f)
            self._sources_changed.pop(rc.f, None)
            ripple_event.changed = changed
            schema = None
            if export is not None:
                if not changed:
                    self._holding_all.add(rc.f)  # a skipped Run publishes no new copy of anything (held_for)
                try:
                    # Publish stamped with the run freshness. The contract is vetted here, before the
                    # live tables are overwritten — a violation aborts the publish (last-good intact).
                    try:
                        schema = export(rc.f, self.contract)
                    finally:
                        self._holding_all.discard(rc.f)
                except ContractViolation as exc:
                    self._previous_f.pop(rc.f, None)
                    self._positions.pop(rc.f, None)
                    self._previous_positions.pop(rc.f, None)
                    self._rebuilds.discard(rc.f)
                    self.changes.drop(rc.f)
                    ledger.record_pond_run_finish(self.con, rc.f, now, status="failed")  # don't re-run on restart
                    # The Run didn't complete, so the Catchment must not hear that its last Ripple succeeded:
                    # it would count the Run done (and wake downstream for data never published), and the
                    # contract failure that followed would find nothing in flight to fail. Report the Ripple
                    # as the one the Run failed at instead.
                    self.events.remove(ripple_event)
                    self.events.append(Event(
                        kind="contract_failed", ripple=name, f=rc.f, status="failed", error=str(exc),
                        retry=ripple_event.retry, started_at=started_at, finished_at=finished_at,
                    ))
                    return self._advance(now)
            ledger.record_pond_run_finish(self.con, rc.f, now)
            self._previous_f.pop(rc.f, None)  # the Run is done; drop its carried previous_f
            self._positions.pop(rc.f, None)
            self._previous_positions.pop(rc.f, None)
            self._rebuilds.discard(rc.f)
            self.changes.drop(rc.f)
            self.events.append(Event(kind="run_completed", f=rc.f, schema=schema, changed=changed))
        return self._advance(now)

    def ripple_failed(
        self, name: str, now: datetime, started_at=None, finished_at=None,
        error: str | None = None, traceback: str | None = None,
    ) -> list[str]:
        """A Ripple errored. Spend one of the Pond Run's immediate retries (relaunching the Ripple) if
        any remain; otherwise the Run gives up — record it and buffer a ``failed`` event for the
        Catchment. ``error``/``traceback`` are the failure message + stack (surfaced in the UI).
        Returns any Ripple names to (re)launch."""
        # A replaced Duck (its version redeployed) gives up at once: retrying the old code is wasted time, and the
        # Catchment runs the Run again on the new version (attention FINDINGS 8).
        self.state, rf = worker.fail_ripple(self.state, name, now, retry=not self.replaced)
        ledger.record_ripple_failed(self.con, name)
        attempt = self.attempts.get(name, 0)
        if rf is None:  # retried within budget — log the failed attempt, the Run continues
            self.events.append(Event(
                kind="ripple", ripple=name, f=self.state.states[name].start_f, status="failed",
                retry=attempt, error=error, traceback=traceback, started_at=started_at, finished_at=finished_at,
            ))
            self.attempts[name] = attempt + 1  # next launch of this Ripple is the next attempt
        else:  # immediate budget exhausted — this Pond Run failed at the Ripple's freshness
            ledger.record_pond_run_finish(self.con, rf.f, now, status="failed")
            self.changes.drop(rf.f)
            self.events.append(Event(
                kind="failed", ripple=name, f=rf.f, status="failed",
                retry=attempt, error=error, traceback=traceback, started_at=started_at, finished_at=finished_at,
            ))
            self.attempts.pop(name, None)  # the Run is done; reset for any future run
        return self._advance(now)

    def ripple_missing_source(
        self, name: str, source: str, table: str, now: datetime, started_at=None, finished_at=None,
    ) -> list[str]:
        """A Ripple read a Source asset that isn't published (:class:`~duckstring.core.MissingSourceAsset`).
        Give up the Run at this Ripple **without** spending immediate retries (the Source won't republish
        mid-Run) and buffer a ``missing_source`` event — the Catchment parks the Pond blocked-with-a-reason,
        not failed. See plans/reset.md."""
        self.state, rf = worker.fail_ripple(self.state, name, now, retry=False)
        ledger.record_ripple_failed(self.con, name)
        f = rf.f if rf is not None else self.state.states[name].start_f
        ledger.record_pond_run_finish(self.con, f, now, status="failed")  # don't re-run on restart
        self.changes.drop(f)
        self.events.append(Event(
            kind="missing_source", ripple=name, f=f, status="failed", source=source, table=table,
            started_at=started_at, finished_at=finished_at,
        ))
        self.attempts.pop(name, None)
        return self._advance(now)

    def _advance(self, now: datetime) -> list[str]:
        self.state, launched = worker.sentinel(now, self.state)
        for name in launched:
            ledger.record_ripple_start(self.con, name, self.state.states[name].start_f, self.version)
        return launched

    def release_unstarted(self, now: datetime) -> list[datetime]:
        """Hand back the Pond Runs no Ripple has started: a replaced Duck (its version redeployed) finishes only the
        Run in progress, and the Catchment gives the rest to a Duck on the new version. Before this it worked
        through every Run it had taken, on the old code (attention FINDINGS 5: five Runs of several minutes each).

        A Ripple runs its Runs in order, so a Run is untouched exactly when it is newer than every Ripple's start;
        those are the Runs handed back, each reported as ``released``. Returns their freshnesses, oldest first."""
        started = max((s.start_f for s in self.state.states.values()), default=NEVER)
        released = sorted({t for s in self.state.states.values() for t in s.demand if t > started})
        if not released:
            return []
        s = self.state.clone()
        for rs in s.states.values():
            rs.demand = [t for t in rs.demand if t <= started]
        for f in released:
            s.immediate_left.pop(f, None)
            ledger.forget_pond_run(self.con, f)
            for held in (self._previous_f, self._positions, self._previous_positions, self._sources_changed):
                held.pop(f, None)
            self._rebuilds.discard(f)
            self.events.append(Event(kind="released", f=f))
        self.state = s
        return released

    def idle(self) -> bool:
        """True when no Ripple is running and no demand is outstanding — the Pond has quiesced and the
        Duck may shut down (once its event buffer has drained)."""
        return all(not s.is_running and not s.demand for s in self.state.states.values())

    def flush(self, send) -> None:
        """Try to deliver buffered events in order via ``send(payload) -> bool``, **stopping at the
        first failure** so causal order is preserved (ripples before their run completion). A failure
        usually means the Catchment is unreachable, so the rest would fail too. Safe to call
        repeatedly; events are idempotent on the Catchment side."""
        while self.events:
            if not send(self.events[0].payload()):
                return
            self.events.pop(0)
