"""The egress worker — delivers a Spout's source output to its external destination.

A Spout is a real engine node (the egress dual of a Pond Draw): the engine decides when it runs (a
standing Wake) and dispatches the run here instead of to a Duck — this worker is "the Spout's Duck". One
async task in the Catchment process (outbound I/O, like the duct poller): each pass it drains the runs the
engine dispatched (:meth:`Driver.take_spout_jobs`), delivers each via its scheme's driver, and reports
completion (:meth:`Driver.complete_spout_run` / :meth:`Driver.fail_spout_run`). Because completion flows
through the normal pond_run path, a Spout gets the same run history + traceback + /api/runs as any Pond.

A delivery failure fails *only the Spout's* run (with the traceback) and never the source — a Spout is
terminal, so it blocks nothing.
"""

from __future__ import annotations

import asyncio
import traceback
from pathlib import Path

from fastapi.concurrency import run_in_threadpool

_RECONCILE_INTERVAL = 5.0  # self-healing tick (also catches anything a missed wake left pending)
_PER_SPOUT_TIMEOUT = 60.0  # ceiling on one Spout's delivery, so a slow destination can't starve others
_PER_COPY_TIMEOUT = 1800.0  # a copy's first delivery sends the Source's whole published state


def _egress_spout(root: Path, job: dict, data_root: str | None = None) -> None:
    """Deliver one Spout here (blocking: runs in the thread pool). See :func:`duckstring.egress.deliver.deliver_spout`."""
    from ..egress.deliver import deliver_spout

    deliver_spout(root, job, data_root)


def _copy(root: Path, job: dict, data_root: str | None = None) -> dict:
    """Deliver one copy of a Source line into an Edge's storage for an Edge App (plans/edge-apps.md), or into a
    Share's store (plans/shares.md): under ``job["dest"]``, laid out as a data root. Blocking."""
    from ..edge import parts
    from ..shares.copy import GRACE_S, deliver
    from ..storage import get_storage
    from .registry import resolve_data_dir

    source = resolve_data_dir(Path(root), job["source"], job["source_major"], data_root, expected_f=job.get("expected_f"))
    dest = get_storage(job["storage"]).child(*parts(job["dest"]), job["source"], f"m{job['source_major']}", "data")
    keep = job.get("keep_s")
    return deliver(source, dest, grace_s=GRACE_S if keep is None else keep, sums=bool(job.get("sums")))


def _write_freshness(job: dict, freshness: dict) -> None:
    import json

    from ..edge import parts
    from ..storage import get_storage

    get_storage(job["storage"]).write_text(json.dumps(freshness, sort_keys=True), *parts(job["freshness_path"]))


_copy_tasks: set = set()
_copy_locks: dict[str, asyncio.Lock] = {}


async def _one_copy(driver, root: Path, job: dict) -> None:
    lock = _copy_locks.setdefault(job["copy_key"], asyncio.Lock())
    async with lock:  # one delivery of a copy at a time: a later one's sidecar must land last
        try:
            await asyncio.wait_for(run_in_threadpool(_copy, root, job, getattr(driver, "data_root", None)),
                                   timeout=_PER_COPY_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - fails the copy's run, never its Source
            driver.fail_copy_run(job["copy_key"], job["f"], f"{type(exc).__name__}: {exc}", traceback.format_exc())
            return
        freshness = driver.complete_copy_run(job["copy_key"], job["f"])
        if freshness is not None:
            try:
                await run_in_threadpool(_write_freshness, job, freshness)
            except Exception as exc:  # noqa: BLE001 - the next delivery writes it again
                print(f"[catchment] writing freshness for {job['copy_key']}: {exc}", flush=True)


def _drain_copies(driver, root: Path) -> None:
    """Start each copy run the engine dispatched as its own task: a first copy sends a Source's whole published
    state, which mustn't hold up Spouts or other copies."""
    for job in driver.take_copy_jobs():
        task = asyncio.ensure_future(_one_copy(driver, root, job))
        _copy_tasks.add(task)
        task.add_done_callback(_copy_tasks.discard)


async def _drain(driver, root: Path) -> None:
    if hasattr(driver, "take_copy_jobs"):
        _drain_copies(driver, root)
    for job in driver.take_spout_jobs():
        try:
            await asyncio.wait_for(
                run_in_threadpool(_egress_spout, root, job, getattr(driver, "data_root", None)),
                timeout=_PER_SPOUT_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 — any delivery error fails the Spout's run, never the source
            driver.fail_spout_run(job["spout_key"], job["f"], f"{type(exc).__name__}: {exc}", traceback.format_exc())
        else:
            driver.complete_spout_run(job["spout_key"], job["f"])


async def run_egress_worker(driver, root, wake: asyncio.Event) -> None:
    """Drain the Spout runs the engine dispatched, on each wake (a Pond published / a control verb) or
    on the reconcile tick. Cancelled on shutdown."""
    root = Path(root)
    while True:
        try:
            await asyncio.wait_for(wake.wait(), timeout=_RECONCILE_INTERVAL)
        except asyncio.TimeoutError:
            pass  # periodic reconcile
        wake.clear()
        try:
            await _drain(driver, root)
        except Exception as exc:  # keep the loop alive
            print(f"[catchment] egress worker error: {exc}", flush=True)
