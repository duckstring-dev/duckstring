"""Sleep readiness (plans/sleep-readiness.md): whether the Catchment could stop now, why not, and when it next has
to run on its own.

A host that stops an idle Catchment (a sleeping machine, a platform scaling to zero) asks ``GET
/api/catchment/sleep``. Requests are the host's to see, at its door: what this answers is the work the Catchment
does without one. ``busy`` lists what would be cut short by stopping now; ``wakes`` lists the moments the
Catchment would act on its own (a recurring Refresh, a window boundary, a freshness alert falling due, a
re-notification), and ``wake_at`` is the earliest. A Catchment started again picks its work up from its database,
so stopping between those moments loses nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..engine import NEVER
from ..engine.catchment import _in_flight, refresh_next_due


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _waiting_on_shares(driver, state) -> set[str]:
    """Ponds whose unmet demand rests on a Share Duct's Draw that its Share hasn't caught up with: nothing here can
    progress it, so it never holds the Catchment awake. The Draw itself, and every Pond downstream of one; a Pond
    with other work still to do holds through that work's own Ponds."""
    edge = {f"{n}@{mj}" for n, mj in driver.db.execute(
        "SELECT dp.source_pond_name, dp.major FROM duct_to_pond dp JOIN duct d ON d.id = dp.duct_id "
        "WHERE d.kind = 'share'")}
    stalled = set()
    for key in edge:
        ps = state.pond_states.get(key)
        if ps is not None and ps.demand and max(ps.demand) > ps.remote_f:
            stalled.add(key)
    if not stalled:
        return set()
    memo: dict[str, bool] = {}

    def downstream_of_stalled(key: str, seen: frozenset = frozenset()) -> bool:
        if key in stalled:
            return True
        if key in memo:
            return memo[key]
        pond = state.ponds.get(key)
        hit = bool(pond) and any(downstream_of_stalled(s, seen | {key}) for s in pond.sources if s not in seen)
        memo[key] = hit
        return hit

    return {k for k in state.pond_states if downstream_of_stalled(k)}


def readiness(driver, supervisor=None, *, now: datetime | None = None, copy_tasks: int = 0,
              share_landings: int = 0) -> dict:
    now = now or datetime.now(timezone.utc)
    busy: list[dict] = []
    wakes: list[dict] = []

    def hold(reason: str, detail: str, ponds: list[str] | None = None, until: datetime | None = None) -> None:
        item = {"reason": reason, "detail": detail}
        if ponds:
            item["ponds"] = sorted(ponds)
        if until is not None:
            item["until"] = _iso(until)
        busy.append(item)

    with driver.lock:
        state, meta = driver.state, driver.meta

        # ─── work under way ───────────────────────────────────────────────────
        running = [k for k in state.pond_states if k in state.ponds and _in_flight(state, k)]
        if running:
            hold("run", "Runs are in flight", running)
        waiting = []
        on_shares = _waiting_on_shares(driver, state)
        for key, ps in state.pond_states.items():
            if key in running or key not in state.ponds or ps.is_failed or ps.is_killed or ps.is_blocked:
                continue
            if ps.demand and max(ps.demand) > ps.start_f and key not in on_shares:
                waiting.append(key)
        if waiting:
            hold("demand", "Ponds have requests they can still run for", waiting)
        if state.pending_begin_runs:
            hold("dispatch", "Runs are waiting to be handed to Ducks", [b.pond_id for b in state.pending_begin_runs])
        deliveries = [p for p, _f in getattr(driver, "_pending_egress", [])]
        deliveries += [p for p, _f in getattr(driver, "_pending_copies", [])]
        deliveries += [p for p, _f in getattr(driver, "_duck_deliveries", {})]  # on their Sources' Ducks
        if deliveries or copy_tasks:
            hold("delivery", "Spout deliveries or Edge copies are queued or running", deliveries)
        pending_alerts = driver.db.execute("SELECT COUNT(*) FROM alert_delivery WHERE status = 'pending'").fetchone()[0]
        if pending_alerts:
            hold("alerts", f"{pending_alerts} alert deliveries are waiting to be sent")
        if share_landings:
            hold("landing", f"{share_landings} Draws are landing from Shares (or bringing a replica up to date)")
        # A Share Duct holds nothing open (plans/shares.md): only a Catchment Duct's long-poll keeps it awake.
        ducts = driver.db.execute("SELECT COUNT(*) FROM duct WHERE kind = 'catchment'").fetchone()[0]
        if ducts:
            hold("ducts", f"{ducts} Ducts poll their origin Catchments")

        # ─── processes that outlive a request ────────────────────────────────
        ducks = []
        launcher = getattr(driver, "launcher", None)
        for key, m in meta.items():
            if m.get("is_draw") or m.get("is_spout") or m.get("is_app") or m.get("is_copy"):
                continue
            try:
                if launcher is not None and launcher.is_running(key):
                    ducks.append(key)
            except Exception:  # noqa: BLE001 - a backend that can't say counts as running
                ducks.append(key)
        if ducks:
            hold("ducks", "Ducks are running", ducks)
        pools = getattr(launcher, "pools", None) or {}
        up = []
        for name, pl in list(pools.items()):
            try:
                if pl.machine.is_up():
                    up.append(name)
            except Exception:  # noqa: BLE001
                up.append(name)
        if up:
            hold("pools", "Pool machines are running", up)
        if getattr(driver, "migration", None) and driver.migration.get("status") in ("copying", "adopting"):
            hold("migration", "the data root is being moved")
        moves = getattr(driver, "moves", None)
        if moves is not None and moves.busy():
            hold("move", "Records or Media are being moved")
        if getattr(driver, "_edge_deploying", None):
            hold("edges", "an App is being published to its Edges", sorted(driver._edge_deploying))

        # ─── what the Catchment does on its own later ────────────────────────
        for key, refs in state.refreshes.items():
            for r in refs:
                if not r.scheduled and r.every <= timedelta(0):
                    hold("continuous", f"'{r.name}' refreshes continuously", [key])
                    continue
                due = refresh_next_due(state, r, now)
                if due is not None:
                    wakes.append({"at": due, "reason": "refresh", "pond": key, "detail": r.name})
        for key, pond in state.ponds.items():
            if (pond.sources and not pond.is_spout) or not pond.windows:
                continue
            for w in pond.windows:
                b = w.next_boundary(now)
                if b is not None:
                    wakes.append({"at": b, "reason": "window", "pond": key, "detail": "a window boundary"})
        _alert_wakes(driver, now, wakes)
        for due, key in driver.share_request_wakes():
            wakes.append({"at": max(due, now), "reason": "share_request", "pond": key,
                          "detail": "a Share request its fresh_within held back"})

    if supervisor is not None:
        for key, m in list(meta.items()):
            if not m.get("is_app"):
                continue
            if supervisor.saving(key):
                hold("app", "an App instance is stopping, saving its state", [key])
                continue
            idle = (m.get("app") or {}).get("idle_timeout_s") or 0
            act = supervisor.activity(key, idle)
            if act is None:
                continue
            idle_at = act.get("idle_at")
            if idle_at:
                hold("app", "an App instance stops once idle", [key],
                     until=datetime.fromisoformat(idle_at) if isinstance(idle_at, str) else idle_at)
            else:
                hold("app", "an App instance is serving, or kept running", [key])

    wakes = sorted((w for w in wakes if w["at"] is not None), key=lambda w: w["at"])
    wake_at = wakes[0]["at"] if wakes else None
    due_now = wake_at is not None and wake_at <= now
    return {"can_sleep": not busy and not due_now, "now": _iso(now), "wake_at": _iso(wake_at), "busy": busy,
            "wakes": [{**w, "at": _iso(w["at"])} for w in wakes[:50]]}


def _alert_wakes(driver, now: datetime, wakes: list[dict]) -> None:
    """When a freshness alert would fall due, and when a re-notification is next sent (caller holds the lock)."""
    from ..alerts import normalise_events

    rows = driver.db.execute("SELECT scope_name, scope_major, events, stale_ms, renotify_ms FROM alert_channel "
                             "WHERE enabled = 1").fetchall()
    renotify = [r[4] for r in rows if r[4]]
    for scope_name, scope_major, events, stale_ms, renotify_ms in rows:
        if not stale_ms or "freshness" not in normalise_events(events):
            continue
        bound = timedelta(milliseconds=stale_ms)
        for key, ps in driver.state.pond_states.items():
            m = driver.meta.get(key)
            if m is None or m.get("is_spout") or m.get("is_draw") or m.get("is_copy") or ps.end_f == NEVER:
                continue
            if scope_name is not None and (scope_name != m["name"] or scope_major != m["major"]):
                continue
            due = ps.end_f + bound
            if due > now:
                wakes.append({"at": due, "reason": "freshness_alert", "pond": key, "detail": "the freshness SLA ends"})
            elif renotify_ms:
                wakes.append({"at": _next_bucket(now, renotify_ms), "reason": "renotify", "pond": key,
                              "detail": "still stale"})
    if renotify and driver._alerted_failures:
        failed = [k for k in driver._alerted_failures
                  if (ps := driver.state.pond_states.get(k)) is not None and ps.is_failed and not ps.is_killed]
        if failed:
            wakes.append({"at": min(_next_bucket(now, ms) for ms in renotify), "reason": "renotify",
                          "pond": sorted(failed)[0], "detail": "still failed"})


def _next_bucket(now: datetime, every_ms: int) -> datetime:
    """The start of the next re-notify bucket (``_emit_alert`` keys repeats by ``now // every``)."""
    ms = int(now.timestamp() * 1000)
    nxt = (ms // int(every_ms) + 1) * int(every_ms)
    return datetime.fromtimestamp(nxt / 1000, tz=timezone.utc)
