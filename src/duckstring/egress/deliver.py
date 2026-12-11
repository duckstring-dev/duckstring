"""Delivering a Spout: one run of a Pond's published output into its destination, through the scheme's driver.

Shared by the Catchment's egress worker and a Source's Duck, which delivers its own Spouts from its local publish
when it is alive (lean-catchment part 2): the destination's watermark makes either place exactly-once.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

PARALLEL_TABLES = 4  # tables delivered at once to a destination that takes them in parallel


def deliver_spout(root: Path, job: dict, data_root: str | None = None) -> None:
    """Deliver one Spout (blocking). Reads the Source's published tables via the data plane, from ``root``'s local
    publish when it has one (a Source's own Duck) else ``data_root``, and writes each to the destination. Raises on
    any failure (the caller records it). Run by the Catchment's egress worker, or by the Source's Duck.

    A **transactional, delta-capable** destination (Postgres, DuckLake, Databricks) syncs *incrementally*:
    read the delta over ``(destination watermark, f]`` and ``apply_delta`` (upserts + deletes), falling back
    to a full reload on a full read (bootstrap / coverage-miss / a changed overwrite source). A lake does it
    inside one batch per run. ``mode=changes`` reads the same window from the
    destination's own watermark and lands it as change files with a manifest. Others snapshot."""
    from datetime import datetime

    import duckdb

    from ..catchment.registry import resolve_data_dir
    from ..dataplane import get_data_plane
    from ..trickle.context import NEVER
    from ..trickle_io import base_table_name, load_sidecar, read_delta
    from .base import get_egress

    driver = get_egress(job["destination"])  # resolves the scheme's driver (+ validates the URI)
    caps = driver.capabilities()
    data_dir = resolve_data_dir(Path(root), job["pond_name"], job["major"], data_root)
    dp = get_data_plane()
    # The data + the CDC cursor ride the **source's** real freshness; the Spout's run freshness (job["f"])
    # is only the engine/throttle clock (the window end, when windowed) — used for completion, not the data.
    # A real job (take_spout_jobs) carries ISO strings; the delta/as-of machinery needs datetimes.
    raw_f = job.get("source_f") or job["f"]
    f = datetime.fromisoformat(raw_f) if isinstance(raw_f, str) else raw_f
    # The source's overwrite tables are read at the version this Spout run was pinned to at dispatch.
    pin = datetime.fromisoformat(job["pin"]) if job.get("pin") else None

    con = duckdb.connect()  # in-memory: reads the exported snapshot, never the live registry
    try:
        con.execute("SET TimeZone='UTC'")
        data_dir.duckdb_setup(con)  # object store → httpfs + credentials (no-op local)
        sidecar = load_sidecar(data_dir)
        # An explicit table ships just that one; else the source's serviceable set (resolved by
        # take_spout_jobs), falling back to every published table only when serving isn't in play.
        if job["table"]:
            tables = [job["table"]]
        elif job.get("tables") is not None:
            tables = [t for t in job["tables"] if t in set(dp.list_tables(data_dir))]
        else:
            tables = dp.list_tables(data_dir)
        # A Trickle's companions (its changelog parts, bands) are how it publishes, not tables of their own:
        # the main carries their rows, and the mirror (mode=append) copies them with it.
        tables = [t for t in tables if t == job["table"] or base_table_name(t) == t]
        mode = (job.get("mode") or "auto").lower()
        # A driver that can deliver a run's tables together (a lake: one snapshot per run) does so.
        batch = getattr(driver, "batch", None)

        landing = getattr(driver, "landing", None)
        if mode == "changes" and landing is None:
            raise ValueError("mode=changes lands change files: it needs a file://, object-store or /Volumes "
                             "destination")

        def deliver(table: str, c) -> None:
            pk = sidecar.get(table, {}).get("pk") or None
            if mode == "changes":
                previous_f = NEVER if job.get("resync") else land.delivered or NEVER
                if previous_f >= f:
                    return  # already delivered (a replay)
                delta = read_delta(c, data_dir, table, previous_f, f, dp=dp, pin=pin)
                if delta.is_full:
                    land.land_full(c, c.sql(dp.read_select(data_dir, table, pin=pin)), table=table, pk=pk)
                else:
                    land.land_delta(c, delta, table=table, pk=pk)
            elif mode == "append" and getattr(caps, "mirrors_layout", False):
                # The incremental object-store path (opt-in — `mode=append`): mirror the table's
                # published collection to the destination, syncing only new/changed artifacts. The
                # destination stays a readable Duckstring layout (parts + tiers + sidecar).
                entry = sidecar.get(table)
                if entry is None:
                    raise ValueError(
                        f"mode=append mirrors a published Duckstring collection, but table {table!r} "
                        f"has no sidecar entry at the source — use mode=full for a plain snapshot"
                    )
                driver.mirror(data_dir, table, entry, f=f)
            elif caps.supports_delta and caps.transactional:
                # The in-destination cursor (exactly-once); a resync reads from the beginning instead.
                previous_f = NEVER if job.get("resync") else driver.watermark(c, table) or NEVER
                if previous_f >= f:
                    return  # already delivered (a replay): nothing to write, not even the watermark
                delta = read_delta(c, data_dir, table, previous_f, f, dp=dp, pin=pin)
                if delta.is_full:  # bootstrap / coverage-miss / changed overwrite source → reload
                    driver.write_full(c, c.sql(dp.read_select(data_dir, table, pin=pin)), table=table, pk=pk, f=f)
                else:
                    driver.apply_delta(c, delta, table=table, pk=pk, f=f)
            else:
                driver.write_full(c, c.sql(dp.read_select(data_dir, table, pin=pin)), table=table, pk=pk, f=f)

        if mode == "changes":
            scope = landing(con, pond=job["pond_name"], major=job["major"], f=f)
        elif batch:
            scope = batch(con, pond=job["pond_name"], major=job["major"], f=f)
        else:
            scope = nullcontext()
        with scope as land:
            if (getattr(driver, "parallel_tables", False) or mode == "changes") and len(tables) > 1:
                # A destination whose every statement is a network round trip (a Databricks warehouse) takes the
                # run's tables at once, each on its own cursor of the in-memory connection.
                from concurrent.futures import ThreadPoolExecutor

                cursors = [con.cursor() for _ in tables]
                try:
                    with ThreadPoolExecutor(max_workers=min(len(tables), PARALLEL_TABLES)) as pool:
                        futures = [pool.submit(deliver, t, c) for t, c in zip(tables, cursors, strict=True)]
                    errors = [fut.exception() for fut in futures if fut.exception() is not None]
                finally:
                    for c in cursors:
                        c.close()
                if errors:
                    raise errors[0]
            else:
                for table in tables:
                    deliver(table, con)
    finally:
        con.close()
