"""Catchment & Pond resource tracking, active-only rollups, and recent trace reconstruction.

Zero background timer when idle:
- Ducks sample their own process tree while a Pond Run is active (every ~1.5s in memory for accurate
  short-run min/mean/peak, emitting 15s trace ticks + final run summary).
- Local Apps feed their existing AppSupervisor samples in on a 15s cadence while running.
- Managed Records PostgreSQL is sampled on the same 15s cadence while running (each Catchment wake
  session acts as one run).
- Whenever a local Duck, App, or Records reports a sample, we fold both the entity's own stats and
  the instantaneous concurrent Catchment total into ``resource_rollup`` (day / month / year).
- ``pond_run_sample`` retains 15s traces for the last 3 runs per Pond line; ``process_sample`` retains
  the last 3 sessions per local App / ``#records`` (capped at 24h per long-running session).

Observability only: callers wrap these in ``try/except`` so a telemetry fault never refuses a Duck's event
(an event the Catchment refuses stops the Duck's ordered flush for good). Duck events can be replayed after a
reconnect, so every Duck write is idempotent: a sample by its primary key, a run summary by whether its
``pond_run`` row already has one. Rollup means are time-weighted (value x seconds over ``active_seconds``).
The tracker never commits; its callers do.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

from ..keys import pond_key

RUN_SLOTS_KEY = "run_slots"
MEMORY_BUDGET_KEY = "memory_budget"
RECORDS_SCOPE = "#records"
CATCHMENT_SCOPE = "catchment"

SAMPLE_INTERVAL_S = 15.0
_ACTIVE_STALE_S = 60.0
_KEEP_RUN_TRACES = 3
_KEEP_PROCESS_SESSIONS = 3
_MAX_SESSION_TRACE_HOURS = 24
_KEEP_DAYS = 90
_KEEP_MONTHS = 24
_RECENT_BUCKETS_LIMIT = 240


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _periods_for(dt: datetime) -> tuple[tuple[str, str], ...]:
    utc = dt.astimezone(timezone.utc)
    return (
        ("day", utc.strftime("%Y-%m-%d")),
        ("month", utc.strftime("%Y-%m")),
        ("year", utc.strftime("%Y")),
    )


def physical_memory_bytes() -> int:
    """Host/cgroup physical memory in bytes (same detection as Driver._memory_budget)."""
    from .driver import _container_memory_limit

    try:
        physical = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        physical = 16 * 10**9
    limit = _container_memory_limit()
    if limit is not None:
        physical = min(physical, limit)
    return int(physical)


def live_host_snapshot() -> dict:
    """On-demand current host RAM/CPU reading (called only when the UI opens Resources)."""
    physical = physical_memory_bytes()
    out: dict = {"physical_bytes": physical, "cpu_count": os.cpu_count() or 1,
                 "host_used_bytes": None, "host_cpu_percent": None}
    try:
        import psutil

        vm = psutil.virtual_memory()
        out["host_used_bytes"] = int(min(vm.used, physical))
        out["host_cpu_percent"] = round(float(psutil.cpu_percent(interval=None)), 1)
    except Exception:
        pass
    return out


class ResourceTracker:
    """Tracks currently-active local processes and maintains persisted traces + period rollups."""

    def __init__(self) -> None:
        # scope -> {memory_bytes, cpu_percent, mono, place, last_ts}
        self._active: dict[str, dict] = {}
        self._last_pruned_day: str | None = None
        self._last_catchment_tick: float = 0.0

    def active_local(self) -> dict[str, dict]:
        """Fresh active local entries (Ducks on Catchment, local Apps, and managed Records)."""
        now_m = time.monotonic()
        stale = [k for k, v in self._active.items() if now_m - v["mono"] > _ACTIVE_STALE_S]
        for k in stale:
            self._active.pop(k, None)
        return {k: dict(v) for k, v in self._active.items() if v.get("place") == "catchment"}

    def clear_active(self, scope: str) -> None:
        self._active.pop(scope, None)

    def _upsert_rollup(
        self,
        db,
        scope: str,
        at: datetime,
        min_mem: int,
        max_mem: int,
        mean_mem: float,
        min_cpu: float,
        max_cpu: float,
        mean_cpu: float,
        seconds: float,
        sample_count: int = 1,
        run_count: int = 0,
    ) -> None:
        """Fold one observation covering ``seconds`` of activity (its mean weighted by them)."""
        if sample_count <= 0:
            return
        seconds = max(0.0, float(seconds))
        sum_mem, sum_cpu = int(round(mean_mem * seconds)), float(mean_cpu) * seconds
        active_seconds = seconds
        for kind, start in _periods_for(at):
            db.execute(
                "INSERT INTO resource_rollup "
                "(scope, period_kind, period_start, min_memory, max_memory, sum_memory, "
                " min_cpu, max_cpu, sum_cpu, sample_count, active_seconds, run_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope, period_kind, period_start) DO UPDATE SET "
                "min_memory = MIN(resource_rollup.min_memory, excluded.min_memory), "
                "max_memory = MAX(resource_rollup.max_memory, excluded.max_memory), "
                "sum_memory = resource_rollup.sum_memory + excluded.sum_memory, "
                "min_cpu = MIN(resource_rollup.min_cpu, excluded.min_cpu), "
                "max_cpu = MAX(resource_rollup.max_cpu, excluded.max_cpu), "
                "sum_cpu = resource_rollup.sum_cpu + excluded.sum_cpu, "
                "sample_count = resource_rollup.sample_count + excluded.sample_count, "
                "active_seconds = resource_rollup.active_seconds + excluded.active_seconds, "
                "run_count = resource_rollup.run_count + excluded.run_count",
                (scope, kind, start, int(min_mem), int(max_mem), int(sum_mem),
                 float(min_cpu), float(max_cpu), float(sum_cpu),
                 int(sample_count), float(active_seconds), int(run_count)),
            )

    def _maybe_prune_rollups(self, db, now: datetime) -> None:
        today = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
        if self._last_pruned_day == today:
            return
        self._last_pruned_day = today
        day_cutoff = (now.astimezone(timezone.utc) - timedelta(days=_KEEP_DAYS)).strftime("%Y-%m-%d")
        # 24 calendar months back
        utc = now.astimezone(timezone.utc)
        total_months = utc.year * 12 + (utc.month - 1) - _KEEP_MONTHS
        m_year, m_month = divmod(total_months, 12)
        month_cutoff = f"{m_year:04d}-{m_month + 1:02d}"
        db.execute("DELETE FROM resource_rollup WHERE period_kind = 'day' AND period_start < ?", (day_cutoff,))
        db.execute("DELETE FROM resource_rollup WHERE period_kind = 'month' AND period_start < ?", (month_cutoff,))

    def _fold_catchment_concurrent(self, db, at: datetime, active_dt: float, run_inc: int = 0) -> None:
        """Sum all currently active local processes and fold the concurrent point into Catchment's rollup,
        weighted by the wall time since the previous point (so busier periods, which report more often, don't
        weigh more in the mean)."""
        local = self.active_local()
        if not local:
            return
        tot_mem = sum(int(v["memory_bytes"]) for v in local.values())
        tot_cpu = min(100.0, sum(float(v["cpu_percent"]) for v in local.values()))
        # Avoid inflating Catchment active_seconds when multiple processes tick within a few seconds:
        # credit elapsed wall time since the last Catchment tick (clamped to SAMPLE_INTERVAL_S).
        now_m = time.monotonic()
        if self._last_catchment_tick > 0:
            wall_dt = min(SAMPLE_INTERVAL_S, max(0.0, now_m - self._last_catchment_tick))
        else:
            wall_dt = min(SAMPLE_INTERVAL_S, max(0.0, active_dt))
        self._last_catchment_tick = now_m
        self._upsert_rollup(
            db, CATCHMENT_SCOPE, at,
            min_mem=tot_mem, max_mem=tot_mem, mean_mem=tot_mem,
            min_cpu=tot_cpu, max_cpu=tot_cpu, mean_cpu=tot_cpu,
            seconds=wall_dt, run_count=run_inc,
        )

    def record_duck_sample(
        self,
        db,
        pond_key_str: str,
        pond_version_id: int,
        f: str,
        sampled_at: str,
        memory_bytes: int,
        cpu_percent: float,
        place: str = "catchment",
    ) -> None:
        """Record a mid-run 15s trace sample from an active Duck and fold it into the rollups. Written only
        while the Run's ``pond_run`` row exists, and once (a replayed sample is ignored)."""
        at = _parse_iso(sampled_at)
        mem = max(0, int(memory_bytes))
        cpu = max(0.0, min(100.0, float(cpu_percent)))
        new = db.execute(
            "INSERT OR IGNORE INTO pond_run_sample (pond_version_id, f, sampled_at, memory_bytes, cpu_percent) "
            "SELECT ?, ?, ?, ?, ? WHERE EXISTS "
            "(SELECT 1 FROM pond_run WHERE pond_version_id = ? AND f = ?)",
            (pond_version_id, f, _iso(at), mem, round(cpu, 2), pond_version_id, f),
        ).rowcount
        if not new:
            return
        self._active[pond_key_str] = {
            "memory_bytes": mem, "cpu_percent": cpu, "mono": time.monotonic(), "place": place,
        }
        self._upsert_rollup(
            db, pond_key_str, at,
            min_mem=mem, max_mem=mem, mean_mem=mem,
            min_cpu=cpu, max_cpu=cpu, mean_cpu=cpu,
            seconds=SAMPLE_INTERVAL_S,
        )
        if place == "catchment":
            self._fold_catchment_concurrent(db, at, SAMPLE_INTERVAL_S)
        self._maybe_prune_rollups(db, at)

    def record_duck_run_finish(
        self,
        db,
        pond_key_str: str,
        pond_name: str,
        major: int,
        pond_version_id: int,
        f: str,
        now: datetime,
        resources: dict | None,
        place: str = "catchment",
        duration_s: float = 0.0,
    ) -> None:
        """Persist a Run's summary stats and final trace samples, prune to the last 3 runs, and update the
        rollups. Once per Run: a replayed completion (its row already has a summary) changes nothing."""
        self.clear_active(pond_key_str)
        if not resources:
            return
        row = db.execute(
            "SELECT peak_memory_bytes FROM pond_run WHERE pond_version_id = ? AND f = ?", (pond_version_id, f),
        ).fetchall()
        if not row or row[0][0] is not None:
            return
        peak_mem = int(resources.get("peak_memory_bytes") or 0)
        mean_mem = int(resources.get("mean_memory_bytes") or peak_mem)
        min_mem = int(resources.get("min_memory_bytes") or mean_mem)
        peak_cpu = round(max(0.0, min(100.0, float(resources.get("peak_cpu_percent") or 0.0))), 2)
        mean_cpu = round(max(0.0, min(100.0, float(resources.get("mean_cpu_percent") or peak_cpu))), 2)
        min_cpu = round(max(0.0, min(100.0, float(resources.get("min_cpu_percent") or mean_cpu))), 2)
        emitted_ticks = int(resources.get("emitted_samples") or 0)
        samples = resources.get("samples") or []
        if peak_mem <= 0:
            return

        db.execute(
            "UPDATE pond_run SET peak_memory_bytes = ?, mean_memory_bytes = ?, min_memory_bytes = ?, "
            "peak_cpu_percent = ?, mean_cpu_percent = ?, min_cpu_percent = ?, run_place = ? "
            "WHERE pond_version_id = ? AND f = ?",
            (peak_mem, mean_mem, min_mem, peak_cpu, mean_cpu, min_cpu, place, pond_version_id, f),
        )
        for s in samples:
            try:
                sat = _iso(_parse_iso(s["t"]))
                smem = max(0, int(s["memory_bytes"]))
                scpu = round(max(0.0, min(100.0, float(s["cpu_percent"]))), 2)
            except (KeyError, ValueError, TypeError):
                continue
            db.execute(
                "INSERT OR IGNORE INTO pond_run_sample (pond_version_id, f, sampled_at, memory_bytes, cpu_percent) "
                "VALUES (?, ?, ?, ?, ?)",
                (pond_version_id, f, sat, smem, scpu),
            )

        # The 15s ticks already credited ``15 x emitted`` seconds; this covers the rest of the Run (all of a
        # short one) at the Run's mean, and records its true peak and trough.
        dur = max(0.1, float(duration_s or 0.0))
        rest = max(0.0, dur - SAMPLE_INTERVAL_S * emitted_ticks) if emitted_ticks else dur
        self._upsert_rollup(
            db, pond_key_str, now,
            min_mem=min_mem, max_mem=peak_mem, mean_mem=mean_mem,
            min_cpu=min_cpu, max_cpu=peak_cpu, mean_cpu=mean_cpu,
            seconds=rest, run_count=1,
        )
        if place == "catchment":
            self._active[pond_key_str] = {
                "memory_bytes": peak_mem, "cpu_percent": peak_cpu, "mono": time.monotonic(), "place": place,
            }
            self._fold_catchment_concurrent(db, now, rest, run_inc=1)
            self.clear_active(pond_key_str)
        self._prune_pond_run_samples(db, pond_name, major)
        self._maybe_prune_rollups(db, now)

    def _prune_pond_run_samples(self, db, pond_name: str, major: int) -> None:
        """Keep 15s traces only for the most recent 3 runs of this Pond line."""
        keep = db.execute(
            "SELECT DISTINCT s.pond_version_id, s.f, COALESCE(pr.started_at, s.f) AS ord "
            "FROM pond_run_sample s "
            "JOIN pond_version pv ON pv.id = s.pond_version_id "
            "JOIN pond_name pn ON pn.id = pv.pond_name_id "
            "LEFT JOIN pond_run pr ON pr.pond_version_id = s.pond_version_id AND pr.f = s.f "
            "WHERE pn.name = ? AND pv.major = ? "
            "ORDER BY ord DESC, s.f DESC LIMIT ?",
            (pond_name, major, _KEEP_RUN_TRACES),
        ).fetchall()
        keep_keys = {(r[0], r[1]) for r in keep}
        all_runs = db.execute(
            "SELECT DISTINCT s.pond_version_id, s.f "
            "FROM pond_run_sample s "
            "JOIN pond_version pv ON pv.id = s.pond_version_id "
            "JOIN pond_name pn ON pn.id = pv.pond_name_id "
            "WHERE pn.name = ? AND pv.major = ?",
            (pond_name, major),
        ).fetchall()
        for pv_id, f in all_runs:
            if (pv_id, f) not in keep_keys:
                db.execute("DELETE FROM pond_run_sample WHERE pond_version_id = ? AND f = ?", (pv_id, f))

    def record_process_sample(
        self,
        db,
        scope: str,
        session_id: str,
        memory_bytes: int,
        cpu_percent: float,
        now: datetime | None = None,
    ) -> None:
        """Record a 15s sample for a local App instance or managed Records Postgres."""
        at = now or datetime.now(timezone.utc)
        mem = max(0, int(memory_bytes))
        cpu = round(max(0.0, min(100.0, float(cpu_percent))), 2)
        db.execute(
            "INSERT OR REPLACE INTO process_sample (scope, session_id, sampled_at, memory_bytes, cpu_percent) "
            "VALUES (?, ?, ?, ?, ?)",
            (scope, session_id, _iso(at), mem, cpu),
        )
        self._active[scope] = {
            "memory_bytes": mem, "cpu_percent": cpu, "mono": time.monotonic(), "place": "catchment",
        }
        self._upsert_rollup(
            db, scope, at,
            min_mem=mem, max_mem=mem, mean_mem=mem,
            min_cpu=cpu, max_cpu=cpu, mean_cpu=cpu,
            seconds=SAMPLE_INTERVAL_S,
        )
        self._fold_catchment_concurrent(db, at, SAMPLE_INTERVAL_S)
        self._prune_process_samples(db, scope, at)
        self._maybe_prune_rollups(db, at)

    def _prune_process_samples(self, db, scope: str, now: datetime) -> None:
        keep_sessions = [
            r[0] for r in db.execute(
                "SELECT session_id FROM process_sample WHERE scope = ? "
                "GROUP BY session_id ORDER BY MAX(sampled_at) DESC LIMIT ?",
                (scope, _KEEP_PROCESS_SESSIONS),
            ).fetchall()
        ]
        if keep_sessions:
            ph = ",".join("?" * len(keep_sessions))
            db.execute(
                f"DELETE FROM process_sample WHERE scope = ? AND session_id NOT IN ({ph})",
                (scope, *keep_sessions),
            )
        cutoff = _iso(now - timedelta(hours=_MAX_SESSION_TRACE_HOURS))
        db.execute("DELETE FROM process_sample WHERE scope = ? AND sampled_at < ?", (scope, cutoff))

    def rollups_for(self, db, scope: str) -> dict[str, list[dict]]:
        """Daily / monthly / annual rollups for a scope (sorted oldest → newest)."""
        out: dict[str, list[dict]] = {"day": [], "month": [], "year": []}
        rows = db.execute(
            "SELECT period_kind, period_start, min_memory, max_memory, sum_memory, "
            "min_cpu, max_cpu, sum_cpu, sample_count, active_seconds, run_count "
            "FROM resource_rollup WHERE scope = ? ORDER BY period_start ASC",
            (scope,),
        ).fetchall()
        for kind, start, min_m, max_m, sum_m, min_c, max_c, sum_c, cnt, act_s, runs in rows:
            if kind not in out or cnt <= 0:
                continue
            secs = float(act_s or 0.0)
            out[kind].append({
                "period": start,
                "min_memory_bytes": int(min_m),
                "mean_memory_bytes": int(round(sum_m / secs)) if secs > 0 else int(max_m),
                "max_memory_bytes": int(max_m),
                "min_cpu_percent": round(float(min_c), 2),
                "mean_cpu_percent": round(float(sum_c / secs), 2) if secs > 0 else round(float(max_c), 2),
                "max_cpu_percent": round(float(max_c), 2),
                "samples": int(cnt),
                "active_seconds": round(float(act_s), 1),
                "runs": int(runs),
            })
        return out

    def pond_traces(self, db, pond_name: str, major: int) -> list[dict]:
        """15s trace points for the last 3 runs (that recorded samples) of a Pond line, newest run first."""
        rows = db.execute(
            "SELECT s.pond_version_id, s.f, pr.started_at, pr.finished_at, pr.status, "
            "pr.peak_memory_bytes, pr.mean_memory_bytes, pr.min_memory_bytes, "
            "pr.peak_cpu_percent, pr.mean_cpu_percent, pr.min_cpu_percent, pr.run_place, "
            "s.sampled_at, s.memory_bytes, s.cpu_percent "
            "FROM pond_run_sample s "
            "JOIN pond_version pv ON pv.id = s.pond_version_id "
            "JOIN pond_name pn ON pn.id = pv.pond_name_id "
            "LEFT JOIN pond_run pr ON pr.pond_version_id = s.pond_version_id AND pr.f = s.f "
            "WHERE pn.name = ? AND pv.major = ? "
            "ORDER BY COALESCE(pr.started_at, s.f) DESC, s.f DESC, s.sampled_at ASC",
            (pond_name, major),
        ).fetchall()
        grouped: dict[tuple[int, str], dict] = {}
        order: list[tuple[int, str]] = []
        for (pv_id, f, sa, fa, st, pk_m, mn_m, lo_m, pk_c, mn_c, lo_c, place, sat, mem, cpu) in rows:
            rk = (pv_id, f)
            if rk not in grouped:
                if len(order) >= _KEEP_RUN_TRACES:
                    continue
                order.append(rk)
                grouped[rk] = {
                    "f": f, "started_at": sa, "finished_at": fa, "status": st or "running",
                    "place": place or "catchment",
                    "peak_memory_bytes": pk_m, "mean_memory_bytes": mn_m, "min_memory_bytes": lo_m,
                    "peak_cpu_percent": pk_c, "mean_cpu_percent": mn_c, "min_cpu_percent": lo_c,
                    "samples": [],
                }
            grouped[rk]["samples"].append({
                "t": sat, "memory_bytes": int(mem), "cpu_percent": round(float(cpu), 2),
            })
        return [grouped[k] for k in order]

    def process_traces(self, db, scope: str) -> list[dict]:
        """15s trace sessions for an App or #records, newest session first."""
        rows = db.execute(
            "SELECT session_id, sampled_at, memory_bytes, cpu_percent "
            "FROM process_sample WHERE scope = ? ORDER BY sampled_at ASC",
            (scope,),
        ).fetchall()
        grouped: dict[str, list[dict]] = {}
        for sid, sat, mem, cpu in rows:
            grouped.setdefault(sid, []).append({
                "t": sat, "memory_bytes": int(mem), "cpu_percent": round(float(cpu), 2),
            })
        sessions = [
            {
                "f": sid,
                "started_at": pts[0]["t"],
                "finished_at": pts[-1]["t"],
                "status": "active" if scope in self._active else "stopped",
                "place": "catchment",
                "peak_memory_bytes": max(p["memory_bytes"] for p in pts),
                "mean_memory_bytes": int(round(sum(p["memory_bytes"] for p in pts) / len(pts))),
                "min_memory_bytes": min(p["memory_bytes"] for p in pts),
                "peak_cpu_percent": round(max(p["cpu_percent"] for p in pts), 2),
                "mean_cpu_percent": round(sum(p["cpu_percent"] for p in pts) / len(pts), 2),
                "min_cpu_percent": round(min(p["cpu_percent"] for p in pts), 2),
                "samples": pts,
            }
            for sid, pts in grouped.items()
            if pts
        ]
        sessions.sort(key=lambda s: s["finished_at"], reverse=True)
        return sessions[:_KEEP_PROCESS_SESSIONS]

    def recent_catchment_timeline(self, db) -> list[dict]:
        """Reconstruct recent concurrent Catchment load from local Pond traces + Apps + #records."""
        # Map 15s bucket epoch -> scope -> {memory_bytes, cpu_percent}
        buckets: dict[int, dict[str, dict]] = {}

        def add_point(scope: str, ts_iso: str, mem: int, cpu: float) -> None:
            try:
                epoch = int(_parse_iso(ts_iso).timestamp())
            except ValueError:
                return
            b = (epoch // int(SAMPLE_INTERVAL_S)) * int(SAMPLE_INTERVAL_S)
            per_scope = buckets.setdefault(b, {})
            prev = per_scope.get(scope)
            if prev is None:
                per_scope[scope] = {"memory_bytes": int(mem), "cpu_percent": round(float(cpu), 2)}
            else:
                prev["memory_bytes"] = max(prev["memory_bytes"], int(mem))
                prev["cpu_percent"] = max(prev["cpu_percent"], round(float(cpu), 2))

        # Only the window the timeline can show: the last _RECENT_BUCKETS_LIMIT buckets before the newest
        # sample (both tables are indexed on sampled_at), rather than every retained sample on each poll.
        newest = [r[0] for r in db.execute(
            "SELECT MAX(sampled_at) FROM pond_run_sample UNION ALL SELECT MAX(sampled_at) FROM process_sample"
        ).fetchall() if r[0]]
        if not newest:
            return []
        since = _iso(_parse_iso(max(newest)) - timedelta(seconds=SAMPLE_INTERVAL_S * (_RECENT_BUCKETS_LIMIT + 1)))

        for pname, major, sat, mem, cpu in db.execute(
            "SELECT pn.name, pv.major, s.sampled_at, s.memory_bytes, s.cpu_percent "
            "FROM pond_run_sample s "
            "JOIN pond_version pv ON pv.id = s.pond_version_id "
            "JOIN pond_name pn ON pn.id = pv.pond_name_id "
            "LEFT JOIN pond_run pr ON pr.pond_version_id = s.pond_version_id AND pr.f = s.f "
            "WHERE s.sampled_at >= ? AND COALESCE(pr.run_place, 'catchment') = 'catchment'",
            (since,),
        ).fetchall():
            add_point(pond_key(pname, major), sat, mem, cpu)

        for scope, sat, mem, cpu in db.execute(
            "SELECT scope, sampled_at, memory_bytes, cpu_percent FROM process_sample WHERE sampled_at >= ?",
            (since,),
        ).fetchall():
            add_point(scope, sat, mem, cpu)

        keys = sorted(buckets.keys())[-_RECENT_BUCKETS_LIMIT:]
        out: list[dict] = []
        for b in keys:
            by_scope = buckets[b]
            tot_mem = sum(v["memory_bytes"] for v in by_scope.values())
            tot_cpu = round(min(100.0, sum(v["cpu_percent"] for v in by_scope.values())), 2)
            out.append({
                "t": _iso(datetime.fromtimestamp(b, tz=timezone.utc)),
                "memory_bytes": tot_mem,
                "cpu_percent": tot_cpu,
                "by_scope": by_scope,
            })
        return out
