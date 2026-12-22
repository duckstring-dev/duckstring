"""The Catchment driver: the freshness brain + Duck coordinator.

Holds the in-memory :class:`~duckstring.engine.EngineState` (full Ponds and Ripples, demand and
Refreshes), loaded from SQLite at startup and write-through-persisted per event. It is event-driven:

* Refreshes (``refresh_now``, recurring ones via ``add_refresh``) and control calls mutate the engine, then
  ``_process`` runs ``sentinel`` and dispatches each emitted ``BeginRun`` to the target Pond's Duck
  (spawning one if needed) as a queued job.
* Duck events (``on_event``) feed ``complete_ripple``, which advances freshness and starts what that
  enables → more ``BeginRun``s; run history is written to ``pond_run`` / ``ripple_run``.
* ``scheduler_tick`` (called on a timer) runs ``tick`` for the recurring Refreshes and window clocks.

Ponds are keyed by ``"{name}@{major}"`` in the engine — each deployed major line is an independent
Pond instance — and Ripples by ``"{pond_key}.{ripple}"``. A ``threading.RLock`` guards all state;
SQLite is the durable mirror, the per-Pond ``pond.db`` ledgers the fallback.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..app import app_stop_message
from ..egress.credentials import secret_value
from ..engine import (
    NEVER,
    EngineState,
    Pond,
    PondState,
    Refresh,
    Ripple,
    RippleState,
    Window,
    block_on_missing_asset,
    clear_missing_asset,
    clear_pond,
    complete_ripple,
    derive_blocked,
    drain_begin_runs,
    drain_passes,
    fail_pond,
    fail_ripple,
    force_pond,
    kill_pond,
    next_wake,
    rebuild_pond,
    record_persist,
    refresh_next_due,
    refresh_now,
    repair_pond,
    resend_held_demand,
    restore_slots,
    sentinel,
    sleep_pond,
    tick,
    wake_pond,
)
from ..flock import job_settings as flock_job_settings
from ..keys import pond_key
from ..trickle_io import first_row
from . import app_scaling, providers
from .edges import EdgesMixin
from .puddles import PuddlesMixin
from .secrets import check_secret_names
from .shares import SharesMixin
from .taps import TapsMixin

_log = logging.getLogger("duckstring.catchment")

# Memory slots (plans/memory-budget.md): the Ducks on the Catchment's own machine share its memory budget as
# DUCKSTRING_RUN_SLOTS slots (0 turns the gate off), each worth budget / slots. The budget is
# DUCKSTRING_MEMORY_BUDGET, else 80% of physical memory less 2 GB for the Catchment and the OS. A Duck with
# nothing in flight drops to DUCKSTRING_IDLE_MEMORY, which releases DuckDB's cache.
SHARED_SECRETS_KEY = "shared_secrets"  # catchment_setting: a JSON list of names every Pond and App gets
_DEFAULT_RUN_SLOTS = 4
_DEFAULT_IDLE_MEMORY = "256MB"
_MIN_DUCKDB_GRANT = 256 * 10**6  # never set DuckDB below this
# An App's memory (plans/apps.md): while its instance runs, an App on the Catchment's machine sets aside its
# `[pond] memory`, the whole App's, DuckDB included, and the slots divide the budget that is left. Running Apps may
# set aside at most this share of the budget, so Pond Runs always keep the rest. An App that declares nothing sets
# nothing aside; its DuckDB is held to _MIN_DUCKDB_GRANT, small enough for the headroom outside the budget.
_APP_SHARE = 0.5
# Idle Ducks under memory pressure (2026-12-15, bench/memory_alloc in duckstring-blog): an idle Duck on the
# Catchment's machine holds about 200 MB (its process and its idle-limited cache) until it is reaped, outside the
# slots. Many of them beside full slots passed the machine's memory and the kernel killed Runs, over and over.
# Counting them against the slots instead cost whole slots on big machines. So they yield: when the Runs in
# flight (their grants and their Ducks' processes) and the idle Ducks would pass the machine's memory, less
# what the OS and the Catchment keep, the longest idle Ducks are stopped first, as the reaper would.
_IDLE_DUCK_BYTES = 200 * 10**6
_DUCK_PROCESS_BYTES = 150 * 10**6
_PRESSURE_STOP_AGAIN = timedelta(seconds=30)  # a stopped Duck still exiting isn't sent another shutdown sooner
_RECORDS_KEY = "#records"  # the managed Records PostgreSQL's entry in app_reserved (never a Pond key)


def _out_of_memory(error: str | None) -> bool:
    """Whether a Ripple's error is DuckDB running out of memory (``OutOfMemoryException``)."""
    return bool(error) and ("Out of Memory Error" in error or "OutOfMemoryException" in error)


def _run_slots() -> int:
    raw = os.environ.get("DUCKSTRING_RUN_SLOTS")
    try:
        return max(0, int(raw)) if raw not in (None, "") else _DEFAULT_RUN_SLOTS
    except ValueError:
        return _DEFAULT_RUN_SLOTS


def _physical_memory() -> int:
    """The machine's memory, or its container's limit when lower (16 GB when neither can be read)."""
    try:
        physical = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        physical = 16 * 10**9
    limit = _container_memory_limit()
    if limit is not None:
        physical = min(physical, limit)
    return physical


def _memory_budget() -> int:
    from ..core import parse_size

    raw = os.environ.get("DUCKSTRING_MEMORY_BUDGET")
    if raw:
        return parse_size(raw)
    physical = _physical_memory()
    # What the slots' DuckDB limits don't cover: the Catchment (about 90 MB idle), each Duck's process (about 70 MB
    # before DuckDB holds anything), the OS and the allocators' slack. 2 GB from 8 GB up; a quarter of a smaller
    # machine, where 2 GB left a 2 to 4 GB machine one Duck's worth or less (measured 2026-12-09, plans/memory-budget.md).
    reserve = min(2 * 10**9, physical // 4)
    return max(int(physical * 0.8) - reserve, _MIN_DUCKDB_GRANT)


# Where a container's memory limit is (cgroup v2, then v1). Inside a container sysconf reports the host's memory
# (a Databricks App, Container Apps, Cloud Run), so slots sized from it would let the Ducks outgrow the limit.
_CGROUP_MEMORY_FILES = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")


def _container_memory_limit() -> int | None:
    """The container's memory limit in bytes, or ``None`` when there is none (or it can't be read)."""
    for path in _CGROUP_MEMORY_FILES:
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < 2**60:  # v2 says "max" for no limit; v1 a huge number
            return int(raw)
        return None
    return None


# A Duck is presumed dead if it holds an in-flight Run but hasn't contacted the Catchment within this
# window (the secondary, transport-level signal; process-liveness is the primary one). Comfortably
# above the Duck's long-poll timeout so a healthy hold is never mistaken for death.
_DUCK_DEAD_AFTER = timedelta(seconds=60)

# The window allowed for a Duck's FIRST contact after a spawn, which is a different quantity: a local
# subprocess is talking in a second, a Fargate task pulls an image, and an EC2 instance boots an OS and
# may pip-install before it can dial. 60 s is structurally too short for EC2 — a cold pool's first run
# always failed even when perfectly configured. Applies only until the Duck first speaks; after that the
# steady-state window above governs.
_STARTUP_GRACE = {"catchment": timedelta(seconds=60), "fargate": timedelta(minutes=3),
                  "ec2": timedelta(minutes=8), "containerapps": timedelta(minutes=3),
                  "azurevm": timedelta(minutes=8), "cloudrun": timedelta(minutes=3), "gce": timedelta(minutes=8)}

# Keep an idle Duck warm for this long before reaping it. Reaping the instant a Pond goes idle, then
# respawning on the next run, races: a Pond re-armed in the window between the shutdown being sent and
# the Duck exiting ends up in-flight with a dying Duck → a spurious "Duck not running" failure. The
# grace means a Pond running on any sub-grace cadence is never reaped (so never races); truly idle
# Ponds still reap. A duct exposed this by driving _process — hence _reap_idle — far more often.
_REAP_GRACE = timedelta(seconds=30)
# A Spout delivered by its Source's Duck (lean-catchment part 2): how long the Catchment waits for the report, and
# how long a Spout the Duck failed to deliver is delivered by the Catchment instead.
_DUCK_DELIVERY_TIMEOUT = timedelta(minutes=30)
_SPOUT_HERE_FOR = timedelta(hours=1)
# A Run whose Duck's machine is preempted more times than this fails as a lost Duck (lean-catchment part 6).
_PREEMPTION_LIMIT = 5


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


_DAY_NAMES = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def _normalise_days(days: str | None) -> str | None:
    """A day filter as CSV of MON..SUN in week order; None for no filter (empty, or all seven days). Raises
    ValueError on an unknown day."""
    if not days or not days.strip():
        return None
    picked = {d.strip().upper()[:3] for d in days.split(",") if d.strip()}
    unknown = picked - set(_DAY_NAMES)
    if unknown:
        raise ValueError(f"unknown day(s) {', '.join(sorted(unknown))}: use MON,TUE,WED,THU,FRI,SAT,SUN")
    if len(picked) == 7:
        return None
    return ",".join(d for d in _DAY_NAMES if d in picked)


def _period_name(every: timedelta) -> str:
    """A period as a Refresh name: Hourly, Daily, Weekly, or Every n s/min/h/days/weeks."""
    ms = int(every.total_seconds() * 1000)
    for unit_ms, one, many in ((604800000, "Weekly", "weeks"), (86400000, "Daily", "days"),
                               (3600000, "Hourly", "h"), (60000, None, "min"), (1000, None, "s")):
        if ms % unit_ms == 0:
            n = ms // unit_ms
            return one if n == 1 and one else f"Every {n} {many}"
    return f"Every {ms / 1000:g} s"


def default_refresh_name(every: timedelta, start: datetime | None = None, days: str | None = None) -> str:
    """The name a Refresh gets when none is given: "Continuous", "Every 30 min", "Daily", "Daily at 06:00",
    "Weekdays at 06:00" (times in UTC). Migration 031 named the standing triggers it converted the same way."""
    if start is None:
        return "Continuous" if every <= timedelta(0) else _period_name(every)
    at = start.astimezone(timezone.utc).strftime("%H:%M")
    base = _period_name(every)
    if days == "MON,TUE,WED,THU,FRI" and base == "Daily":
        return f"Weekdays at {at}"
    return f"{base} at {at}" + (f" on {days}" if days else "")


def _row_to_refresh(key: str, row) -> Refresh:
    """A ``pond_refresh`` row (name, every_ms, start_anchor, valid_days, until_time) as an engine Refresh."""
    name, every_ms, start, days, until = row
    return Refresh(
        pond_id=key, name=name, every=timedelta(milliseconds=every_ms),
        start=datetime.fromisoformat(start) if start else None,
        valid_days=frozenset(days.split(",")) if days else None,
        until=datetime.fromisoformat(until) if until else None,
    )


def _refresh_dict(r: Refresh, next_due: datetime | None) -> dict:
    """A recurring Refresh for the API: its definition and when it next asks (None when continuous)."""
    return {
        "name": r.name,
        "every_ms": int(r.every.total_seconds() * 1000),
        "continuous": not r.scheduled and r.every <= timedelta(0),
        "start": _iso(r.start) if r.start else None,
        "days": ",".join(d for d in _DAY_NAMES if d in r.valid_days) if r.valid_days else None,
        "until": _iso(r.until) if r.until else None,
        "next_due": _iso(next_due) if next_due else None,
    }


def _plane_freshness(sidecar: dict) -> str | None:
    """A Pond's freshness as recorded in its data plane — the max ``f`` (ISO string) across the
    ``_trickle.json`` sidecar's table entries and its ``objects`` section (all output of a run shares the
    run's ``f``). ``None`` for an empty plane (no sidecar). The ``state`` section (agg/acc companion
    snapshots) is skipped — it is bounded by its base table's ``f``. ISO-8601 sorts lexically, so ``max``
    over the strings is correct. This is the last *published* freshness (== ``changed_f``), not the
    pass-heartbeat ``end_f`` (a no-change pass writes nothing to the plane) — coherent with the bytes.

    A publish stamps the sidecar's run key (``RUN_KEY``) with its ``f``, which is read first: a table held
    unchanged keeps an older ``f`` (plans/change-detection.md), so the max over entries can understate the
    publish. Sidecars written before the stamp fall back to that max."""
    from ..trickle.io import RUN_KEY

    run = sidecar.get(RUN_KEY)
    if isinstance(run, dict) and run.get("f"):
        return run["f"]
    fs: list[str] = []
    for key, entry in sidecar.items():
        if key == "objects" and isinstance(entry, dict):
            fs += [o["f"] for o in entry.values() if isinstance(o, dict) and o.get("f")]
        elif key == "state":
            continue
        elif isinstance(entry, dict) and entry.get("f"):
            fs.append(entry["f"])
    return max(fs) if fs else None


def _split_scope(scope: str | None) -> tuple[str | None, int | None]:
    """An alert-channel scope string → ``(scope_name, scope_major)``. ``"name@major"`` → one line;
    ``"name"`` → ``(name, None)`` (a bare name — ``add_channel`` resolves it to the highest deployed major);
    ``None``/``""`` → catchment-wide."""
    if not scope:
        return None, None
    base, sep, mj = scope.rpartition("@")
    if sep and base and mj.isdigit():
        return base, int(mj)
    return scope, None


def _format_scope(scope_name: str | None, scope_major: int | None) -> str | None:
    """The inverse of :func:`_split_scope` — ``(name, major)`` → ``"name@major"``; ``(name, None)`` →
    ``"name"``; ``(None, _)`` → ``None`` (catchment-wide)."""
    if scope_name is None:
        return None
    return f"{scope_name}@{scope_major}" if scope_major is not None else scope_name


# ─── Repair scope graph helpers (D3 — see plans/refresh.md) ────────────────────


def _reach(start: str, children: dict[str, set[str]], within: set[str] | None = None) -> set[str]:
    """Forward reachability from ``start`` (excluding itself). ``within`` restricts traversal to a subset
    (edges only into nodes in ``within``) — used to ask "reachable *through the selection*"."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        for c in children.get(stack.pop(), ()):
            if (within is None or c in within) and c not in seen:
                seen.add(c)
                stack.append(c)
    return seen


def _descendants(seeds: list[str], children: dict[str, set[str]]) -> set[str]:
    out: set[str] = set()
    for s in seeds:
        out |= _reach(s, children)
    return out


def _connectivity_gap(scope: set[str], children: dict[str, set[str]]) -> tuple[str, str] | None:
    """The relaxed connectivity rule: any two selected Ponds connected in the full graph must stay
    connected **within the selection**. Returns the first ``(X, Z)`` where ``Z`` is reachable from ``X``
    in the full graph but not via a path inside ``scope`` (a skipped intermediate), else ``None``."""
    for x in scope:
        reachable_in_scope = _reach(x, children, within=scope)
        for z in _reach(x, children):
            if z in scope and z not in reachable_in_scope:
                return (x, z)
    return None


def _topo_order(scope: set[str], parents: dict[str, set[str]]) -> list[str]:
    """A topological order of the induced subgraph (parents = in-scope sources). Deterministic (sorted)."""
    done: list[str] = []
    seen: set[str] = set()
    remaining = set(scope)
    while remaining:
        ready = sorted(k for k in remaining if parents[k] <= seen)
        if not ready:  # a cycle is impossible (the pond graph is a DAG), but guard anyway
            ready = sorted(remaining)
        for k in ready:
            done.append(k)
            seen.add(k)
            remaining.discard(k)
    return done


# The bulk-operation vocabulary (see plans/selector_ui.md), in application-precedence order: quiesce
# (kill/sleep), destroy state (reset), trim history (wipe), retire (remove), then recover (clear/repair/
# rebuild). Reset and Wipe are independent steps (Wipe-only — clear history without a data scrub — is a
# valid case). Repair is a set-op (the connected-set rebuild); every other op is applied per Pond.
BATCH_OPS = ("kill", "sleep", "reset", "wipe", "remove", "clear", "repair", "rebuild")
IRREVERSIBLE_OPS = frozenset({"reset", "wipe", "remove"})

# The Duck preset-size vocabulary (prereqs D5). Presets only — never raw instance shapes; what a
# size means physically is the launcher's business (the local subprocess ignores it).
FLOCK_MODES = ("off", "upgrade", "always")
OOM_POLICIES = ("fail_up", "fail")
# A Spout's default on-change retry budget: a failed delivery is retried on its Pond's next publishes.
# Editable per Spout with `control failure-budget {pond}#{spout}`.
SPOUT_SOURCE_RETRIES = 3
# Built-in preset Duck Pools (plans/cloud-config.md §4b): each cloud backs the same names with its own sizes
# (AWS: Fargate tasks), always available so a `pond.toml duck = "M"` works with zero pool setup, and DSC ships
# the SAME names backed by its own serverless pools, so a project transfers seamlessly. Names are reserved.
PRESET_POOLS = providers.PRESET_NAMES


def _preset_pool(name: str, provider: providers.Provider | None = None) -> dict:
    """A preset on the Catchment's cloud (AWS's sizes where the cloud has none yet: inert without its backends)."""
    p = (provider.presets if provider is not None and provider.presets else providers.get("aws").presets)[name]
    return {"name": name, "provider": p["provider"], "instance_type": None, "cpu": p["cpu"],
            "memory": p["memory"], "min_instances": 0, "max_instances": 1, "idle_timeout": None,
            "keep_warm": 0, "region": None, "deploy_config": None, "managed": True}


def _load_json(s):
    """A stored JSON TEXT column → a dict/None (tolerant of NULL / bad JSON)."""
    if not s:
        return None
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return None


def _accept_value(value) -> str:
    """An acceptance override as stored: comma-separated known names, or ``'none'`` for none at all."""
    from ..flock.translate import ACCEPTANCES

    names = [n.strip() for n in (value.split(",") if isinstance(value, str) else value) if n.strip()]
    if names in ([], ["none"]):
        return "none"
    unknown = [n for n in names if n not in ACCEPTANCES]
    if unknown:
        raise ValueError(f"unknown Flock acceptance {', '.join(unknown)} (any of {', '.join(ACCEPTANCES)}, or none)")
    return ",".join(dict.fromkeys(names))


def _duck_override_row(row) -> dict:
    """A pond_duck row → the nullable override dict (plans/cloud-config.md). Sizing is concrete now
    (a pool / dedicated instance type), so there is no abstract size field. ``deploy_config`` is a Pond's
    dedicated-Duck deployment config (JSON; plans/compute-config-ui.md), carrying its provider + AWS
    image/AMI/VPC/IAM settings."""
    keys = ("duck_target", "dedicated_instance_type", "dedicated_auto_stop",
            "flock_mode", "flock_engine", "oom_policy", "deploy_config", "flock_accept", "memory_bytes")
    if row is None:
        return {k: None for k in keys}
    o = dict(zip(keys, row, strict=True))
    o["dedicated_auto_stop"] = None if o["dedicated_auto_stop"] is None else bool(o["dedicated_auto_stop"])
    o["deploy_config"] = _load_json(o["deploy_config"])
    o["memory_bytes"] = None if o["memory_bytes"] is None else int(o["memory_bytes"])
    return o


# OpenLineage identifiers (plans/lineage.md Phase 4) — the standard event/schema URLs.
_OL_PRODUCER = "https://github.com/duckstring/duckstring"
_OL_SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/definitions/RunEvent"
_OL_SCHEMA_FACET = "https://openlineage.io/spec/facets/1-1-1/SchemaDatasetFacet.json"


def _draw_version_ok(version: str | None, major: int) -> bool:
    """Whether ``version`` is a usable ``MAJOR.MINOR.PATCH`` release of the given major line."""
    if not version:
        return False
    try:
        from ..keys import version_key

        version_key(version)
        return int(version.split(".")[0]) == major
    except (ValueError, TypeError):
        return False


class Driver(EdgesMixin, SharesMixin, TapsMixin, PuddlesMixin):
    def __init__(self, db, root, base_url: str | None, launcher, data_root: str | None = None):
        self.db = db
        self.root = root
        # The data-plane root (object store / Volume / path); None = under the state root. Threaded into
        # every ``pond_data_dir`` lookup the Catchment makes for sidecar reads / table listing / egress.
        self.data_root = data_root
        self._drawn_tables: dict[str, tuple] = {}  # a Draw's landed tables, by line: (landed freshness, tables)
        self.base_url = base_url
        self.launcher = launcher
        self.lock = getattr(db, "lock", None) or threading.RLock()  # the connection's (see db.Connection)
        self._shared_secrets: list[str] | None = None  # the shared_secrets setting, read once (shared_secrets)
        self.state = EngineState()
        # All dicts below are keyed by the pond key "{name}@{major}" — one entry per major line.
        self.meta: dict[str, dict] = {}  # key -> {name, major, version_id, version, source_path, ...}
        self.jobs: dict[str, list[dict]] = {}  # key -> queued Duck commands
        self.last_seen: dict[str, datetime] = {}  # key -> last Duck contact (jobs poll / event)
        # Ponds whose Duck was spawned but has never spoken — they get the provider's (longer) startup
        # grace rather than the steady-state silence window. Cleared on first contact.
        self._awaiting_first_contact: set[str] = set()
        # Ponds whose Duck must hand over: it runs a version a redeploy replaced, or on compute the Pond no longer
        # targets. It gets only a shutdown and the new Duck starts once it has gone (_replace_outdated_ducks).
        self._outdated_ducks: set[str] = set()
        # Ponds whose Duck collected an idle shutdown and is finishing up (its S3 copy) before it exits. A Run
        # dispatched meanwhile finds its process alive, so nothing is spawned: either the Duck collects the Run
        # (and stays) or it exits first and _replace_departed_ducks gives the Run to a fresh Duck.
        self._departing_ducks: set[str] = set()
        # Memory slots (plans/memory-budget.md): how many, the machine's budget, and the memory each Pond's
        # Ripples declare (the largest, DuckDB and Python together; it decides the Pond's slot need).
        # ``_memory_retry``: Ponds retried with every slot after running out of memory, until a Run succeeds.
        from .resources import ResourceTracker

        self.resources = ResourceTracker()
        self._run_slots_override: int | None = None
        self._memory_budget_override: int | None = None
        self.run_slots = _run_slots()
        self.memory_budget = _memory_budget()
        self.physical_memory = _physical_memory()
        self._pressure_stopped: dict[str, datetime] = {}  # key -> when an idle Duck was stopped to free memory
        self.idle_memory = os.environ.get("DUCKSTRING_IDLE_MEMORY") or _DEFAULT_IDLE_MEMORY
        self.declared_memory: dict[str, int] = {}
        self._memory_retry: set[str] = set()
        self.app_reserved: dict[str, int] = {}  # App key -> the memory its running instance sets aside
        # key -> cumulative Flock dispatch counters ({dispatched, failed, last_error}), accumulated from
        # the per-Ripple-Run deltas Ducks report (see _record_flock). Observability only (in-memory; a
        # restart just waits for the next report).
        self.flock_status: dict[str, dict] = {}
        self.persisted: dict[str, str] = {}  # key -> persisted_f ISO (the durable-mirror watermark)
        # Status-poll caches for the published-surface flags, keyed on data_version — see _exported_tables.
        self._tables_cache: dict[str, tuple[int, set]] = {}
        self._objects_cache: dict[str, tuple[int, bool]] = {}
        self._idle_since: dict[str, datetime] = {}  # key -> when the Pond went idle (reap grace clock)
        # Pond Draw transfers awaiting the poller: (pond_key, F). A Draw run is not dispatched to a
        # Duck — the poller performs the parquet fetch out-of-lock, then reports completion.
        self._pending_transfers: list[tuple[str, datetime]] = []
        # An in-progress repair plan (D3) or None: {scope, parents (in-scope), done, released}. The Driver
        # walks it imperatively in topological order, releasing each node once its in-scope parents finish.
        self._repair: dict | None = None
        # Set by the app to a thread-safe callback that wakes the duct poller. Called from _process on
        # demand-bearing operations (Refreshes, Duck events, …) so a Draw solicits its upstream
        # immediately, not on the next poll. NOT called from the poller's own observe/transfer paths.
        self._notify_cb = None
        # Wakes the egress worker (a Pond Run published → its Spouts may have work). Same cross-thread
        # shape as _notify_cb; None when no worker is attached (NoopLauncher tests).
        self._egress_cb = None
        self._jobs_cb = None  # called with a pond key when a job is queued for its Duck (routes/duck.py)
        # Spout runs the engine dispatched (instead of to a Duck), awaiting the egress worker — mirrors
        # _pending_transfers for Draws. (spout_key, f). In-memory: a crash re-dispatches on restart.
        self._pending_egress: list[tuple[str, datetime]] = []
        # Spouts asked to resync: their next job reads from the beginning, past the destination's own
        # watermark (in memory: a restart before the delivery makes it an ordinary Force).
        self._resync_spouts: set[str] = set()
        # Spout deliveries handed to their Source's Duck (lean-catchment part 2): {(spout key, f): {"source", "sent",
        # "job"}} until its ``spout`` event. In memory: a restart re-dispatches the Spout's Run.
        self._duck_deliveries: dict[tuple[str, str], dict] = {}
        # Preemptions of a Pond's Duck machine per Run ({(pond, f): count}): re-run, up to _PREEMPTION_LIMIT.
        self._preemptions: dict[tuple[str, str], int] = {}
        # Spouts a Duck failed to deliver, delivered here for a while after: {spout key: when}. A destination the
        # Duck's network can't reach would otherwise fail on the Duck every Run.
        self._spouts_here: dict[str, datetime] = {}
        # Alerts (see plans/alerts.md): a thread-safe callback that wakes the alert worker when a delivery
        # is enqueued (None = no worker, e.g. NoopLauncher tests). _alerted_failures tracks keys we've fired
        # a failure/contract/spout alert for → their recovery is emitted centrally in _process when they
        # clear; _stale_breached tracks (channel_id, pond_key) currently over their freshness SLA.
        self._alert_cb = None
        self._alerted_failures: dict[str, tuple] = {}  # key → (kind, scope_pond, scope_major, f, title, message)
        self._renotify_channels = False  # any enabled channel with a re-notify interval (refreshed per sweep)
        self._stale_breached: set[tuple[int, str]] = set()
        # Per-Pond compute config (plans/cloud-config.md). The effective value coalesces:
        # override (pond_duck) ?? declared (pond_version, from pond.toml) ?? Catchment default (env).
        # A NULL override field inherits; loaded from pond_duck / pond_version in reload().
        self.duck_overrides: dict[str, dict] = {}   # key → nullable override columns
        self.app_scale_overrides: dict[str, dict] = {}  # App key → its app_scale row (plans/app-scaling.md)
        self.duck_declared: dict[str, dict] = {}    # key → declared columns off the selected pond_version
        self.duck_pool_names: set[str] = set()      # defined Duck Pools (for the unknown-pool→catchment fallback)
        # Monotonic counter bumped on every state change — the UI long-polls /api/status against it, so
        # the display updates the instant the engine state moves rather than on a fixed timer.
        self.state_version = 0
        # Edges (catchment/edges.py): App lines a deploy is publishing (the worker leaves them), and its wake-up.
        self._edge_deploying: set[str] = set()
        self._edge_wake = None
        # Copies of Sources onto Edges (plans/edge-apps.md): runs waiting for the egress worker, each Edge's reported
        # activity per App line ({(edge, key): counts}, in memory) and the last error sending an Edge its state.
        self._pending_copies: list[tuple[str, datetime]] = []
        self.edge_activity: dict[tuple[str, str], dict] = {}
        self._edge_sync_errors: dict[str, str] = {}
        # A counter that bumps ONLY when the published data / served catalog changes (a run publishes, a
        # deploy/reset/remove, a data-root switch) — NOT on every engine tick like state_version. The
        # serving connection cache keys on this so it stays warm across ticks instead of rebuilding (and,
        # for read users, re-materialising the whole catalog from S3) on nearly every query.
        self.data_version = 0
        # In-flight/last data-plane migration progress (None until one runs); see migrate().
        self.migration: dict | None = None
        # Apps (plans/apps.md): the AppSupervisor's synchronous stop, called with (key, reason) when a Kill or
        # a removal must end an App's instance at once (None without a supervisor, e.g. in tests).
        self.on_app_stop = None
        # And its read leases, called with (app key, source key, source name): the Source versions the App's
        # requests in flight and its explicit holds are reading, which _retain_from keeps.
        self.app_leases = None
        # And its instance activity for /api/status, called with (key, idle timeout in seconds).
        self.app_activity = None
        self.app_metrics = None  # the AppSupervisor's per-App scaling numbers, for /metrics
        self.reload()

    def set_notify(self, cb) -> None:
        self._notify_cb = cb

    def set_egress_notify(self, cb) -> None:
        self._egress_cb = cb

    def _signal_egress(self) -> None:
        if self._egress_cb is not None:
            self._egress_cb()

    def set_jobs_notify(self, cb) -> None:
        self._jobs_cb = cb

    def _enqueue_job(self, pond: str, job: dict) -> None:
        """Queue a job for a Duck. It collects on its next poll, and a poll being held for it returns at
        once so the Duck polls again (routes/duck.py explains why delivery is still a poll)."""
        self.jobs.setdefault(pond, []).append(job)
        if self._jobs_cb is not None:
            self._jobs_cb(pond)

    def set_alert_notify(self, cb) -> None:
        self._alert_cb = cb

    def _signal_alert(self) -> None:
        if self._alert_cb is not None:
            self._alert_cb()

    def identity(self) -> dict:
        """This Catchment's stable id + optional display name (see plans/cross-catchment-visibility.md)."""
        with self.lock:
            rows = dict(self.db.execute("SELECT key, value FROM catchment_meta").fetchall())
            return {"id": rows.get("id"), "name": rows.get("name")}

    # ─── Topology load ────────────────────────────────────────────────────────

    def reload(self) -> None:
        """(Re)build the engine + metadata from the database (selected Ponds only)."""
        with self.lock:
            self.data_version = getattr(self, "data_version", 0) + 1  # topology/catalog changed → refresh serving
            db = self.db
            self.sync_copies()  # Edge Apps' copies of their Sources (catchment/edges.py) follow the declarations
            ponds: dict[str, Pond] = {}
            pond_states: dict[str, PondState] = {}
            ripples: dict[str, Ripple] = {}
            ripple_states: dict[str, RippleState] = {}
            refreshes: dict[str, list[Refresh]] = {}
            self.meta = {}
            self._incomplete: list[tuple[str, datetime]] = []  # (pond, F) runs to resume

            self.duck_pool_names = set(PRESET_POOLS) | {r[0] for r in db.execute("SELECT name FROM duck_pool")}
            self._pool_cache = None  # user-pool list cache (invalidated on add/remove) — status()'s per-Pond
            #                          duck_config resolves pools off this instead of a DB query per poll
            self._off_cloud_warned: set[str] = set()  # pools on another cloud, warned about once each
            name_by_pnid = {r[0]: r[1] for r in db.execute("SELECT id, name FROM pond_name")}
            rows = db.execute("""
                SELECT pn.name, p.major, p.id, p.pond_version_id, pv.version, pv.source_path, pn.kind,
                       p.is_draw, p.is_spout, pv.dbt, pv.app, pv.deployed_at, p.exact_ints, pv.external, p.is_copy,
                       pv.secrets
                FROM pond p JOIN pond_name pn ON pn.id = p.pond_name_id
                JOIN pond_version pv ON pv.id = p.pond_version_id
            """).fetchall()
            deployed = {pond_key(name, major) for name, major, *_ in rows}
            pondid_to_key = {pid: pond_key(nm, mj) for nm, mj, pid, *_ in rows}
            # An Edge App reads its Sources through its copies: {app pond id: {source key: [copy keys]}}.
            copies_of: dict[int, dict[str, list[str]]] = {}
            copy_rows = {r[0]: r[1:] for r in db.execute(
                "SELECT ec.pond_id, ec.app_id, ec.edge, ec.source_name, ec.source_major FROM edge_copy ec")}
            # A Share's copies (plans/shares.md): {copy pond id: (share, store, keep_ms, source, major, dest, edge)}.
            share_rows = {r[0]: r[1:] for r in db.execute(
                "SELECT sc.pond_id, sc.share, s.store, s.keep_ms, sc.source_name, sc.source_major, sc.dest, s.edge "
                "FROM share_copy sc JOIN share s ON s.name = sc.share")}
            for (name, major, pond_id, pv_id, version, source_path, kind, is_draw, is_spout, dbt, app, deployed_at,
                 exact_ints, external, is_copy, secrets) in rows:
                self.meta[pond_key(name, major)] = {
                    "name": name, "major": major, "version_id": pv_id, "version": version,
                    "source_path": source_path, "pond_id": pond_id, "kind": kind,
                    "is_draw": bool(is_draw), "is_spout": bool(is_spout), "dbt": bool(dbt), "ripple_ids": {},
                    # An App (plans/apps.md): its validated [app] section, run by the AppSupervisor.
                    "is_app": app is not None, "app": json.loads(app) if app is not None else None,
                    "deployed_at": deployed_at,
                    # Publishes an integer SUM as BIGINT, not DOUBLE (lines first deployed from 0.9 on; 037).
                    "exact_ints": bool(exact_ints),
                    # Declared external sources, drawn on the canvas ([pond] external; visual only).
                    "external": json.loads(external) if external else [],
                    "is_copy": bool(is_copy),
                    # The secrets it reads ([pond] secrets): names, resolved at each Run (pond_secrets).
                    "secrets": json.loads(secrets) if secrets else [],
                }
                if is_copy and pond_id in copy_rows:
                    app_id, edge, sname, smajor = copy_rows[pond_id]
                    copies_of.setdefault(app_id, {}).setdefault(pond_key(sname, smajor), []).append(
                        pond_key(name, major))
            for meta in self.meta.values():
                if meta["is_copy"] and meta["pond_id"] in copy_rows:
                    app_id, edge, sname, smajor = copy_rows[meta["pond_id"]]
                    app_key = pondid_to_key.get(app_id)
                    meta["copy"] = {"app_key": app_key, "edge": edge, "source_name": sname,
                                    "source_key": pond_key(sname, smajor),
                                    "app_name": self.meta[app_key]["name"] if app_key in self.meta else None,
                                    "app_major": self.meta[app_key]["major"] if app_key in self.meta else None}
                elif meta["is_copy"] and meta["pond_id"] in share_rows:
                    share, store, keep_ms, sname, smajor, dest, edge = share_rows[meta["pond_id"]]
                    # To the Edge: "edge" names it and the job's storage is its Edge location (take_copy_jobs).
                    meta["copy"] = {"share": share, "app_key": None, "dest": dest,
                                    "edge": edge if dest == "edge" else None, "store": store,
                                    "keep_s": keep_ms / 1000, "source_name": sname,
                                    "source_key": pond_key(sname, smajor), "source_major": smajor}

            for (name, major, pond_id, pv_id, _version, _source_path, _kind, is_draw, is_spout, _dbt, app, _at, _x, _ext,
                 is_copy, _secrets) in rows:
                is_app = app is not None
                key = pond_key(name, major)
                sources, optional, missing = [], set(), []
                for snid, smajor, required in db.execute(
                    "SELECT source_pond_name_id, source_major, required FROM pond_to_pond WHERE pond_id = ?",
                    (pond_id,),
                ):
                    skey = pond_key(name_by_pnid.get(snid, ""), smajor)
                    if skey in deployed:  # only wire sources whose (name, major) line is deployed
                        sources.append(skey)
                        if not required:
                            optional.add(skey)
                    else:
                        # A declared Source (required or optional) is absent from this Catchment —
                        # not deployed and not drawn over a duct. Hard-block until it is present.
                        missing.append(skey)
                has_missing_source = bool(missing)
                self.meta[key]["missing_sources"] = missing
                if is_app and pond_id in copies_of:  # an Edge App reads its copies, which read the Sources
                    self.meta[key]["app_sources"] = list(sources)
                    via = copies_of[pond_id]
                    sources = [c for sk in sources for c in via.get(sk, [sk])]
                    optional = {c for sk in optional for c in via.get(sk, [sk])}
                windows = [self._row_to_window(r) for r in db.execute(
                    "SELECT start_anchor, duration_seconds, freq_unit, freq_interval, valid_days, until_time "
                    "FROM pond_window WHERE pond_id = ?", (pond_id,)
                )]
                retry = first_row(db.execute(
                    "SELECT immediate_retries, source_retries FROM pond_retry WHERE pond_id = ?", (pond_id,)
                ))
                # A Spout with no budget set retries a failed delivery on its Pond's next few publishes
                # (delivery failures are often transient); a Pond defaults to no retries.
                imm, onc = retry if retry else (0, SPOUT_SOURCE_RETRIES if is_spout or is_copy else 0)
                if is_app:  # an App's failure is its process's, never retried by a Source changing
                    onc = 0
                duck_row = first_row(db.execute(
                    "SELECT duck_target, dedicated_instance_type, dedicated_auto_stop, "
                    "flock_mode, flock_engine, oom_policy, deploy_config, flock_accept, memory_bytes FROM pond_duck "
                    "WHERE pond_id = ?",
                    (pond_id,)
                ))
                self.duck_overrides[key] = _duck_override_row(duck_row)
                if is_app:
                    row = db.execute(f"SELECT {', '.join(_APP_SCALE_COLUMNS)} FROM app_scale WHERE pond_id = ?",
                                     (pond_id,)).fetchone()
                    if row is not None:
                        self.app_scale_overrides[key] = dict(zip(_APP_SCALE_COLUMNS, row, strict=True))
                    else:
                        self.app_scale_overrides.pop(key, None)
                declared = first_row(db.execute(
                    "SELECT duck_pool, flock_mode, flock_engine, oom_policy, flock_accept FROM pond_version "
                    "WHERE id = ?",
                    (pv_id,),
                ))
                self.duck_declared[key] = {
                    "duck_target": declared[0], "flock_mode": declared[1],
                    "flock_engine": declared[2], "oom_policy": declared[3], "flock_accept": declared[4],
                } if declared else {}
                # always_run is a Pond property ORed up from its Ripples: any always_run Ripple means
                # the Pond runs every time (never engine-passed). See plans/no-change-skip.md.
                always_run = bool(first_row(db.execute(
                    "SELECT MAX(always_run) FROM ripple WHERE pond_version_id = ?", (pv_id,)
                ))[0])
                declared = first_row(db.execute(
                    "SELECT MAX(memory_bytes) FROM ripple WHERE pond_version_id = ?", (pv_id,)))[0]
                self.declared_memory[key] = int(declared or 0)
                # Pool identity + persist mode (plans/persist.md): where this Pond's Duck actually runs
                # decides whose Sinks see end_f (same Pool) vs persisted_f (cross-Pool), and whether its
                # own publish is async-mirrored. Draws/Spouts run in the Catchment process → Catchment Pool.
                pool = self._pool_of(key) if not (is_draw or is_spout or is_app) else "catchment"
                if is_copy:  # delivered by the egress worker: no Duck, so no memory slot; it runs every time it can
                    pool, always_run = "edge", True
                ponds[key] = Pond(
                    id=key, name=key, sources=sources, optional_sources=optional, windows=windows,
                    retry_immediately=imm, retry_on_change=onc, is_draw=bool(is_draw),
                    is_spout=bool(is_spout), is_app=is_app, has_missing_source=has_missing_source,
                    always_run=always_run, pool=pool,
                    # Local-first publish + async Persist applies on every SHARED filesystem — the
                    # Catchment Pool and named Pools (whose agent passes --persist-root). Only a
                    # per-Pond remote Duck ("duck:*" — preset/dedicated) publishes the plane directly.
                    async_persist=(self.data_root is not None and not (is_draw or is_spout or is_app or is_copy)
                                   and not pool.startswith("duck:")),
                )
                pond_states[key] = self._load_pond_state(pond_id)
                # An App's freshness follows its Sources (the freshness a Pond Run would adopt now): a
                # standing Wake completes it, in the engine, whenever they advance. It never solicits them.
                pond_states[key].standing_wake = pond_states[key].standing_wake or is_app
                # A copy follows its Source as a Spout does (plans/edge-shares.md, plans/shares.md): a standing Wake delivers
                # after every Source Run, while the Catchment is awake anyway, so a reader never needs it woken.
                # Demand reaching a copy (an Edge App's Refreshes and Taps, a Share's requests) still goes upstream.
                pond_states[key].standing_wake = pond_states[key].standing_wake or bool(is_copy)
                if is_spout:
                    # The egress config + the standing-Wake armed state (Sleep persists as armed=0).
                    cfg = first_row(db.execute(
                        "SELECT table_name, destination, mode, armed FROM pond_spout WHERE pond_id = ?",
                        (pond_id,),
                    ))
                    if cfg:
                        self.meta[key]["spout"] = {"table": cfg[0], "destination": cfg[1], "mode": cfg[2]}
                        self.meta[key]["source_key"] = sources[0] if sources else None
                        pond_states[key].standing_wake = bool(cfg[3])

                rip_rows = db.execute(
                    "SELECT id, name FROM ripple WHERE pond_version_id = ?", (pv_id,)
                ).fetchall()
                rid_to_rname = {rid: rname for rid, rname in rip_rows}
                for rid, rname in rip_rows:
                    self.meta[key]["ripple_ids"][rname] = rid
                for rid, rname in rip_rows:
                    parent_rids = [
                        r[0] for r in db.execute("SELECT source_id FROM ripple_to_ripple WHERE sink_id = ?", (rid,))
                    ]
                    eid = f"{key}.{rname}"
                    parents = [f"{key}.{rid_to_rname[p]}" for p in parent_rids if p in rid_to_rname]
                    ripples[eid] = Ripple(id=eid, pond_id=key, name=rname, parents=parents)
                    ripple_states[eid] = RippleState()

                # Restore execution state from run history: gen (run counts), per-Ripple freshness, and
                # any Pond Run that was still 'running' when the Catchment stopped (resumed below).
                ps = pond_states[key]
                ps.runs_started = first_row(db.execute(
                    "SELECT COUNT(*) FROM pond_run WHERE pond_version_id = ?", (pv_id,)
                ))[0]
                ps.runs_completed = first_row(db.execute(
                    "SELECT COUNT(*) FROM pond_run WHERE pond_version_id = ? AND status = 'success'", (pv_id,)
                ))[0]
                for rid, rname in rip_rows:
                    row = first_row(db.execute(
                        "SELECT MAX(f) FROM ripple_run WHERE pond_version_id = ? AND ripple_id = ? "
                        "AND status = 'success'", (pv_id, rid),
                    ))
                    if row and row[0]:
                        ef = datetime.fromisoformat(row[0])
                        ripple_states[f"{key}.{rname}"].start_f = ef
                        ripple_states[f"{key}.{rname}"].end_f = ef
                for (incf,) in db.execute(
                    "SELECT f FROM pond_run WHERE pond_version_id = ? AND status = 'running'", (pv_id,)
                ):
                    self._incomplete.append((key, datetime.fromisoformat(incf)))

            for row in db.execute(
                "SELECT pond_id, name, every_ms, start_anchor, valid_days, until_time FROM pond_refresh "
                "ORDER BY pond_id, name"
            ):
                key = pondid_to_key.get(row[0])
                if key:
                    refreshes.setdefault(key, []).append(_row_to_refresh(key, row[1:]))

            self.state = EngineState(
                ponds=ponds, pond_states=pond_states, ripples=ripples,
                ripple_states=ripple_states, refreshes=refreshes,
            )
            self._load_resource_settings()
            self._configure_slots()
            self._load_taps(pondid_to_key)
            self._load_puddles()
            self._restore_read_at()
            self._resume_repair()
            self._check_compat()
            # Recompute blocked from the freshly-loaded topology: a Source that is absent now (or has
            # since become present, e.g. a duct was added) flips has_missing_source, so the persisted
            # is_blocked may be stale. Re-derive for every Pond (propagates to Sinks).
            for pid in self.state.pond_states:
                derive_blocked(self.state, pid)
            # The persist watermark (plans/persist.md): the freshness through which each line's published
            # output is mirrored to the durable plane. Restore-then-derive: an async_persist Pond gets its
            # recorded watermark from the DB (NEVER if it has not mirrored yet — conservative: cross-Pool
            # Sinks wait for the next mirror); every other Pond's publish is durable at completion, so its
            # watermark IS end_f. Pool-aware gating (source_visible_f) rides these restored values.
            self.persisted = {}
            for pid, pf in db.execute("SELECT pond_id, persisted_f FROM pond_state WHERE persisted_f IS NOT NULL"):
                key = pondid_to_key.get(pid)
                if key:
                    self.persisted[key] = pf
            for key, st in self.state.pond_states.items():
                if self.state.ponds[key].async_persist:
                    pf = self.persisted.get(key)
                    st.persisted_f = datetime.fromisoformat(pf) if pf else NEVER
                else:
                    st.persisted_f = st.end_f
            self._reconcile_lost_publishes()
            # Demand the throttle was holding is persisted as plain demand, but the soft state that would
            # release it is gone: send each Pond's newest unmet demand on once (plans/throttle.md).
            resend_held_demand(self.state)
            self.jobs = {key: self.jobs.get(key, []) for key in ponds}
            self.state_version += 1  # topology/config (deploy, ducts, windows) changed

    def _load_resource_settings(self, apply_defaults: bool = False) -> None:
        """Load persisted Catchment-level run_slots and memory_budget overrides (if any)."""
        from . import cloud
        from .resources import MEMORY_BUDGET_KEY, RUN_SLOTS_KEY

        raw_slots = cloud.get_setting(self.db, RUN_SLOTS_KEY)
        if raw_slots not in (None, ""):
            try:
                self._run_slots_override = max(0, int(raw_slots))
            except ValueError:
                self._run_slots_override = None
        else:
            self._run_slots_override = None
        raw_budget = cloud.get_setting(self.db, MEMORY_BUDGET_KEY)
        if raw_budget not in (None, ""):
            try:
                self._memory_budget_override = max(_MIN_DUCKDB_GRANT, int(raw_budget))
            except ValueError:
                self._memory_budget_override = None
        else:
            self._memory_budget_override = None
        if self._run_slots_override is not None:
            self.run_slots = self._run_slots_override
        elif apply_defaults:
            self.run_slots = _run_slots()
        if self._memory_budget_override is not None:
            self.memory_budget = self._memory_budget_override
        elif apply_defaults:
            self.memory_budget = _memory_budget()

    def _effective_memory(self, key: str) -> int:
        """A Pond's effective memory need (bytes): operator override ?? declared ripple/pond memory ?? 0."""
        override = (self.duck_overrides.get(key) or {}).get("memory_bytes")
        if override is not None:
            return int(override)
        return int(self.declared_memory.get(key, 0))

    def _memory_status(self, key: str) -> dict | None:
        ps, pond = self.state.pond_states[key], self.state.ponds[key]
        cap = self.state.slot_capacity.get(pond.pool)
        declared = self.declared_memory.get(key) or None
        override = (self.duck_overrides.get(key) or {}).get("memory_bytes")
        effective = self._effective_memory(key) or None
        if pond.is_app:  # an App sets its memory aside outside the slots
            if declared is None and override is None:
                return None
            return {"slots": 0, "of": cap or self.run_slots, "need": 0, "waiting_since": None, "position": None,
                    "declared_bytes": declared, "override_bytes": override, "effective_bytes": effective,
                    "slot_bytes": self._slot_bytes() if self.run_slots > 0 else None}
        if cap is None:
            if declared is None and override is None:
                return None
            return {"slots": 0, "of": 0, "need": 0, "waiting_since": None, "position": None,
                    "declared_bytes": declared, "override_bytes": override, "effective_bytes": effective,
                    "slot_bytes": None}
        position = None
        if ps.slot_wait_since is not None:
            queue = sorted((q for q, qs in self.state.pond_states.items()
                            if qs.slot_wait_since is not None and self.state.ponds[q].pool == pond.pool),
                           key=lambda q: (self.state.pond_states[q].slot_wait_since, q))
            position = queue.index(key) + 1
        return {"slots": round(ps.slots, 3), "of": cap,
                "need": cap if ps.slot_exclusive else round(pond.slot_need, 3),
                "waiting_since": _iso(ps.slot_wait_since) if ps.slot_wait_since else None, "position": position,
                "declared_bytes": declared, "override_bytes": override, "effective_bytes": effective,
                "slot_bytes": self._slot_bytes()}

    def _slot_bytes(self) -> int:
        """One slot's worth: the budget the running Apps leave, divided between the slots."""
        return max(_MIN_DUCKDB_GRANT, (self.memory_budget - sum(self.app_reserved.values())) // max(1, self.run_slots))

    def _configure_slots(self) -> None:
        """Gate the Ducks on the Catchment's own machine on memory slots (plans/memory-budget.md): its pool's
        capacity, each Pond's need (the slots that cover the largest memory its Ripples declare, else one), and,
        after a reload, the slots the Runs still in flight hold."""
        if self.run_slots <= 0:
            self.state.slot_capacity = {}
            return
        self.state.slot_capacity = {"catchment": self.run_slots}
        slot = self._slot_bytes()
        for key, pond in self.state.ponds.items():
            effective = 0 if pond.is_app else self._effective_memory(key)
            if 0 < effective < slot:
                # Less than a slot: it takes only what it declares (its Run's peak), so small Ponds don't
                # each hold a slot's worth (2026-12-15, bench/memory_alloc in duckstring-blog).
                pond.slot_need = min(1.0, max(effective, _MIN_DUCKDB_GRANT) / slot)
            else:
                pond.slot_need = min(self.run_slots, max(1, -(-effective // slot)))
        restore_slots(self.state)

    def _memory_grant(self, pond: str) -> str | None:
        """DuckDB's limit for this Pond's Duck: its slots' worth, all of it (a declared ``memory`` is the whole
        Run's, DuckDB included). ``None`` when the Pond isn't gated (another machine, or no slots configured)."""
        slots = self.state.pond_states[pond].slots
        if not slots:
            return None
        return f"{max(int(slots * self._slot_bytes()), _MIN_DUCKDB_GRANT) // 10**6}MB"

    def _reconcile_lost_publishes(self) -> None:
        """Pool-loss rollback (plans/persist.md phase 4): make each async_persist Pond's freshness claims
        match the bytes that actually survived. The local publish is the handoff and can die with its box
        in the publish→persist window; a Pond then claims content (``changed_f``) that neither the local
        layout nor the durable plane holds — a Sink reading now would get older bytes stamped as newer
        freshness. On every reload (which every boot runs):

        - **healthy** (the overwhelmingly common case, checked with one local file read): the local
          sidecar's freshness backs ``changed_f`` → untouched. A pass advances ``end_f`` but publishes
          nothing, so the comparison is content-anchored on ``changed_f``, never ``end_f``.
        - **suspicious** (local bytes behind the claim): read the durable plane's sidecar (one object-store
          read, rare path). The plane is TRUTH: its freshness advances ``persisted_f`` if ahead (this is
          what un-parks cross-Pool Sinks after an adopt/hand-copy — the recorded watermark is advisory,
          the plane decides). Then the Pond (and its Ripples) REGRESSES to the floor = what local ∪ plane
          actually holds, the failure episode above the floor clears (that world is gone), and normal
          demand re-runs the gap.

        Fate-sharing makes this coherent: a same-Pool Sink that consumed the lost window lost its own
        publishes with the same box and regresses by the same rule; a cross-Pool Sink never saw past
        ``persisted_f`` at all (the gating rule). Deterministic from (DB, disk) — safe to re-run on every
        reload; once the gap re-runs, the claims are backed again and this is a no-op."""
        from pathlib import Path as _Path

        from ..trickle_io import load_sidecar
        from .registry import pond_data_dir

        root = _Path(self.root)
        for key, pond in self.state.ponds.items():
            if not pond.async_persist:
                continue
            ps = self.state.pond_states[key]
            if ps.changed_f == NEVER:
                continue  # nothing ever published — nothing to back
            meta = self.meta[key]
            local_dir = pond_data_dir(root, meta["name"], meta["major"], None)
            try:
                local_f = _plane_freshness(load_sidecar(local_dir))
            except Exception:
                local_f = None
            claimed = _iso(ps.changed_f)
            if local_f is not None and local_f >= claimed:
                continue  # the local publish backs the claim — healthy
            try:
                plane_f = _plane_freshness(
                    load_sidecar(pond_data_dir(root, meta["name"], meta["major"], self.data_root)))
            except Exception:
                plane_f = None
            if plane_f is not None and plane_f > _iso(ps.persisted_f):
                ps.persisted_f = datetime.fromisoformat(plane_f)  # the plane is truth (adopt/hand-copy)
                self.persisted[key] = plane_f
                self.db.execute("UPDATE pond_state SET persisted_f = ? WHERE pond_id = ?",
                                (plane_f, meta["pond_id"]))
            floor = max(ps.persisted_f,
                        datetime.fromisoformat(local_f) if local_f else NEVER)
            if ps.changed_f <= floor:
                continue  # the plane (or what's left locally) covers the claim after all
            print(f"[driver] {key}: published content through {claimed} was lost with its Pool "
                  f"(backed only through {_iso(floor)}) — regressing; demand will re-run the gap",
                  flush=True)
            ps.end_f = ps.start_f = ps.changed_f = floor
            if ps.failed_f > floor:  # a failure episode above the floor belongs to the lost world
                ps.is_failed = False
                ps.failed_f = NEVER
                ps.failures = 0
            ps.demand = [t for t in ps.demand if t > floor]
            for rid in (r for r, rip in self.state.ripples.items() if rip.pond_id == key):
                rs = self.state.ripple_states[rid]
                rs.end_f = min(rs.end_f, floor)
                rs.start_f = min(rs.start_f, floor)
                rs.demand = [t for t in rs.demand if t > floor]
            self.db.execute(
                "UPDATE pond_state SET start_f=?, end_f=?, changed_f=?, is_failed=?, failed_f=?, "
                "failures=? WHERE pond_id=?",
                (_iso(floor), _iso(floor), _iso(floor), int(ps.is_failed), _iso(ps.failed_f),
                 ps.failures, meta["pond_id"]),
            )
        self.db.commit()
        for pid in self.state.pond_states:
            derive_blocked(self.state, pid)

    def _check_compat(self) -> None:
        """Each deployed Pond's uses of APIs this Duckstring removed (compat.py): scanned once per deployed copy (a
        Catchment that starts on a new version scans every Pond again), logged, and listed on its status."""
        from pathlib import Path

        from ..compat import check_project

        cache = self.__dict__.setdefault("_compat", {})
        for key, meta in self.meta.items():
            if meta.get("is_draw") or meta.get("is_spout") or meta.get("is_copy") or not meta.get("source_path"):
                continue
            ident = (meta["source_path"], meta.get("deployed_at"))
            if ident not in cache:
                try:
                    cache[ident] = [f.as_dict() for f in check_project(Path(self.root) / meta["source_path"])]
                except Exception as exc:  # noqa: BLE001 - a check never stops a Catchment
                    _log.warning("[%s] couldn't check for removed APIs: %s", key, exc)
                    cache[ident] = []
                for f in cache[ident]:
                    _log.warning("[%s] %s:%s: %s", key, f["path"], f["line"], f["message"])
            meta["compat"] = cache[ident]

    def _restore_read_at(self) -> None:
        """Where each Pond's Runs at or after its ``end_f`` read their Sources up to (``PondState.read_at``, the
        position-aware pass test), from ``pond_run.read_positions``. A Run recorded without them (before read
        positions) is left out, so the test falls back to its freshness."""
        for key, pond in self.state.ponds.items():
            if not pond.sources or key not in self.meta:
                continue
            ps = self.state.pond_states[key]
            by_name = {self.meta[sk]["name"]: sk for sk in pond.sources if sk in self.meta}
            meta = self.meta[key]
            for f, raw in self.db.execute(
                    "SELECT pr.f, pr.read_positions FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
                    "JOIN pond_name pn ON pn.id = pv.pond_name_id WHERE pn.name = ? AND pv.major = ? AND pr.f >= ? "
                    "AND pr.read_positions IS NOT NULL AND pr.status IN ('success', 'running')",
                    (meta["name"], meta["major"], _iso(ps.end_f))):
                try:
                    positions = json.loads(raw)
                except ValueError:
                    continue
                ps.read_at[datetime.fromisoformat(f)] = {
                    by_name[n]: datetime.fromisoformat(v) for n, v in positions.items() if n in by_name and v}

    def _load_pond_state(self, pond_id: int) -> PondState:
        row = first_row(self.db.execute(
            "SELECT start_f, end_f, d_ms, is_failed, is_blocked, failed_f, failures, is_killed, rebuild_pending, "
            "repairing, changed_f FROM pond_state WHERE pond_id = ?",
            (pond_id,),
        ))
        ps = PondState()
        if row:
            (sf, ef, d_ms, is_failed, is_blocked, failed_f, failures, is_killed, rebuild_pending,
             repairing, changed_f) = row
            ps.is_killed = bool(is_killed)
            ps.rebuild_pending = bool(rebuild_pending)
            ps.repairing = bool(repairing)
            ps.start_f = datetime.fromisoformat(sf) if sf else NEVER
            ps.end_f = datetime.fromisoformat(ef) if ef else NEVER
            # changed_f defaults to end_f (the migration backfill) for rows predating the column.
            ps.changed_f = datetime.fromisoformat(changed_f) if changed_f else ps.end_f
            ps.d = timedelta(milliseconds=d_ms or 0)
            ps.is_failed = bool(is_failed)
            ps.is_blocked = bool(is_blocked)
            ps.failed_f = datetime.fromisoformat(failed_f) if failed_f else NEVER
            ps.failures = failures or 0
            ps.demand = [
                datetime.fromisoformat(r[0])
                for r in self.db.execute("SELECT demand_f FROM pond_demand WHERE pond_id = ?", (pond_id,))
            ]
        return ps

    # ─── Pond resolution ──────────────────────────────────────────────────────

    def resolve(self, name: str, major: int | None = None, version: str | None = None) -> str:
        """Resolve a Pond reference to its engine key ``"{name}@{major}"``.

        Default is the highest deployed major line. ``version`` targets that version's major line
        and must be the currently *selected* artifact for it (only selected versions execute).
        Raises KeyError (unknown pond / major line) or ValueError (conflicting / unselected version).
        """
        with self.lock:
            majors = {m["major"]: k for k, m in self.meta.items() if m["name"] == name}
            if not majors:
                raise KeyError(f"Pond '{name}' not found")
            if version is not None:
                vmajor = int(version.split(".")[0])
                if major is not None and major != vmajor:
                    raise ValueError(f"major {major} conflicts with version {version} (major {vmajor})")
                key = majors.get(vmajor)
                if key is None:
                    raise KeyError(f"No deployed major {vmajor} of Pond '{name}'")
                selected = self.meta[key]["version"]
                if selected != version:
                    raise ValueError(
                        f"Version {version} of '{name}' is not the selected version for major {vmajor} "
                        f"(selected: {selected}) — deploy it to select it"
                    )
                return key
            if major is not None:
                key = majors.get(major)
                if key is None:
                    raise KeyError(f"No deployed major {major} of Pond '{name}'")
                return key
            return majors[max(majors)]

    # ─── Refreshes ────────────────────────────────────────────────────────────

    def refresh_now(self, pond: str, at: datetime | None = None, fresh_within: timedelta | None = None) -> datetime:
        """Refresh now: ask for the Pond's data at least as fresh as ``at`` (a duct forwarding the downstream's
        request), or no older than ``fresh_within`` (Ponds upstream already that fresh don't run); defaults to
        now. Returns the freshness asked for."""
        with self.lock:
            self.refuse_puddle_refresh(pond)
            now = _now()
            t = at or (now - fresh_within if fresh_within else now)
            self.state = refresh_now(self.state, pond, t)
            self._process(now)
            return t

    def add_refresh(self, pond: str, every: timedelta, *, start: datetime | None = None,
                    days: str | None = None, until: datetime | None = None, name: str | None = None) -> dict:
        """Add a recurring Refresh to a Pond and return it. A floating one (no ``start``) replaces the Pond's
        floating one, if any; a scheduled one is added beside the others (one of the same name is replaced).
        ``every`` of zero is continuous. Raises ValueError on a schedule without a period, a negative
        period or bad days."""
        if every < timedelta(0):
            raise ValueError("a Refresh's period can't be negative")
        if start is not None and every <= timedelta(0):
            raise ValueError("a scheduled Refresh (--start) needs a period (--every)")
        days = _normalise_days(days)
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        with self.lock:
            self.refuse_puddle_refresh(pond)
            pond_id = self.meta[pond]["pond_id"]
            final = (name or "").strip() or default_refresh_name(every, start, days)
            if start is None:  # one floating Refresh per Pond: a new one replaces it silently
                for r in self.state.refreshes.get(pond, []):
                    if not r.scheduled:
                        self.db.execute("DELETE FROM pond_refresh WHERE pond_id = ? AND name = ?", (pond_id, r.name))
            self.db.execute(
                "INSERT INTO pond_refresh (pond_id, name, every_ms, start_anchor, valid_days, until_time) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(pond_id, name) DO UPDATE SET every_ms = excluded.every_ms, "
                "start_anchor = excluded.start_anchor, valid_days = excluded.valid_days, "
                "until_time = excluded.until_time",
                (pond_id, final, int(every.total_seconds() * 1000), _iso(start) if start else None, days,
                 _iso(until) if until else None),
            )
            self.db.commit()
            self._load_refreshes(pond)
            self._tick_process(_now())
            return next(r for r in self.list_refreshes(pond) if r["name"] == final)

    def list_refreshes(self, pond: str) -> list[dict]:
        """A Pond's recurring Refreshes (scheduled first, then the floating one), with when each next asks."""
        with self.lock:
            now = _now()
            refs = sorted(self.state.refreshes.get(pond, []), key=lambda r: (not r.scheduled, r.name))
            return [_refresh_dict(r, refresh_next_due(self.state, r, now)) for r in refs]

    def remove_refresh(self, pond: str, name: str | None = None) -> bool:
        """Remove a recurring Refresh by name, or (``name`` None) the floating one. In-flight work drains;
        demand already sent stays. Returns whether one was removed."""
        with self.lock:
            refs = self.state.refreshes.get(pond, [])
            gone = [r for r in refs if (r.name == name if name is not None else not r.scheduled)]
            for r in gone:
                self.db.execute("DELETE FROM pond_refresh WHERE pond_id = ? AND name = ?",
                                (self.meta[pond]["pond_id"], r.name))
            self.db.commit()
            self._load_refreshes(pond)
            self._process(_now())
            return bool(gone)

    def _load_refreshes(self, pond: str) -> None:
        """Re-read one Pond's recurring Refreshes from the DB into the engine."""
        rows = self.db.execute(
            "SELECT name, every_ms, start_anchor, valid_days, until_time FROM pond_refresh WHERE pond_id = ? "
            "ORDER BY name", (self.meta[pond]["pond_id"],),
        ).fetchall()
        refreshes = dict(self.state.refreshes)
        if rows:
            refreshes[pond] = [_row_to_refresh(pond, row) for row in rows]
        else:
            refreshes.pop(pond, None)
        self.state.refreshes = refreshes
        self.state_version += 1

    def wake(self, pond: str) -> None:
        """Wake — run once on input already fresher, without asking upstream (clears failure/kill)."""
        with self.lock:
            self.state = wake_pond(self.state, pond, _now())
            self._process(_now())
        if self.meta.get(pond, {}).get("is_app"):
            self.signal_edges()  # an Edge App serving again (plans/edge-apps.md)

    def force(self, pond: str) -> None:
        """Force — recompute now at the current freshness, even with no upstream change."""
        with self.lock:
            self.state = force_pond(self.state, pond, _now())
            self._process(_now())

    def rebuild(self, pond: str, clear: bool = False) -> None:
        """Rebuild — flag the Pond so its next run is a cold wipe-and-rebuild. Lazy: persists the flag
        but starts nothing; the rebuild happens on the next natural run. ``clear`` un-sets it."""
        with self.lock:
            self.state = rebuild_pond(self.state, pond, clear=clear)
            self._persist_state()
            self.state_version += 1

    def delete_table(self, pond: str, table: str) -> None:
        """Delete one table — its published data **and** its registry collection — from a Pond, **now**.
        No run and no freshness change: the table is simply gone, and reappears only if the Pond's code
        recreates it on a genuine future run (where the builder's absent⇒comprehensive trigger rebuilds it
        whole). Requires the Pond to be idle. See plans/deletes.md."""
        from pathlib import Path

        from ..dataplane import unpublish_table
        from ..trickle_io import base_table_name, drop_table
        from .registry import pond_connect, pond_data_dir

        with self.lock:
            ps = self.state.pond_states.get(pond)
            if ps is not None and ps.start_f > ps.end_f:
                raise ValueError("the Pond is running — delete a table when it is idle")
            # A Trickle companion (changelog/band/droplog/base) resolves to its base — the collection is one
            # deletable unit; deleting a changelog alone would corrupt the reconstructable main.
            table = base_table_name(table)
            meta = self.meta[pond]
            name, major = meta["name"], meta["major"]
            # An idle Duck still holds registry.duckdb open, so free it before dropping (it respawns on the
            # next run). Then drop the table's registry collection + its published data — no run, no rebuild.
            self.launcher.terminate(pond, wait=True)
            self._idle_since.pop(pond, None)
            con = pond_connect(Path(self.root), name, major)
            try:
                drop_table(con, table)
            finally:
                con.close()
            # Local-first publish (plans/persist.md): the table may exist BOTH locally and on the persist
            # layer — unpublish from both, or the stale local copy would shadow the deletion on reads.
            unpublish_table(pond_data_dir(Path(self.root), name, major, None), table)
            if self.data_root is not None:
                unpublish_table(pond_data_dir(Path(self.root), name, major, self.data_root), table)
            self.state_version += 1

    def reset_pond(self, pond: str, clear_history: bool = False) -> None:
        """Reset one Pond to a fresh-deploy state — scrub its registry, published data, and ledger, and
        rewind its freshness/fault to ``NEVER`` — while **keeping** its deployed artifact, operational
        config, and **demand**. Lazy: it forces nothing; preserved demand + recurring Refreshes re-drive the
        rebuild when next eligible (the data dir is empty, so no downstream reads a gap — nobody reads a
        ``NEVER`` Source). Requires the Pond idle. See plans/reset.md."""
        import shutil
        from pathlib import Path

        from .registry import pond_data_dir, pond_major_dir

        with self.lock:
            ps = self.state.pond_states.get(pond)
            if ps is not None and ps.start_f > ps.end_f:
                raise ValueError("the Pond is running — reset it when idle")
            meta = self.meta[pond]
            name, major = meta["name"], meta["major"]
            # 1. Free + scrub the on-disk runtime: registry.duckdb, pond.db ledger, and the published data.
            self.launcher.terminate(pond, wait=True)
            self._idle_since.pop(pond, None)
            shutil.rmtree(pond_major_dir(Path(self.root), name, major), ignore_errors=True)
            if self.data_root is not None:  # published data lives outside the state root (bucket/Volume)
                pond_data_dir(Path(self.root), name, major, self.data_root).rmtree()
            # 2. Rewind freshness/fault in duck.db (keep demand + operational config). persisted_f rewinds
            #    too — the durable mirror was just scrubbed, so a surviving watermark would let cross-Pool
            #    Sinks read a gap (plans/persist.md).
            self.db.execute(
                "UPDATE pond_state SET start_f=?, end_f=?, changed_f=?, d_ms=0, is_failed=0, is_blocked=0, "
                "failed_f=?, failures=0, is_killed=0, rebuild_pending=0, persisted_f=NULL WHERE pond_id=?",
                (_iso(NEVER), _iso(NEVER), _iso(NEVER), _iso(NEVER), meta["pond_id"]),
            )
            if clear_history:
                self.db.execute("DELETE FROM ripple_run WHERE pond_version_id=?", (meta["version_id"],))
                self.db.execute("DELETE FROM pond_run WHERE pond_version_id=?", (meta["version_id"],))
                self.db.execute("DELETE FROM ripple_run_lineage WHERE pond_version_id=?", (meta["version_id"],))
            self.db.commit()
            # 3. Rewind the in-memory engine state (keep demand and standing_wake).
            if ps is not None:
                ps.start_f = ps.end_f = ps.changed_f = NEVER
                ps.persisted_f = NEVER
                ps.d = timedelta()
                ps.is_failed = ps.is_blocked = ps.is_killed = False
                ps.failed_f = NEVER
                ps.failures = 0
                ps.missing_asset = None
                ps.missing_asset_f = NEVER
                ps.rebuild_pending = ps.repairing = False
                ps.runs_started = ps.runs_completed = 0
                for rid, rip in self.state.ripples.items():
                    if rip.pond_id == pond:
                        rs = self.state.ripple_states[rid]
                        rs.start_f = rs.end_f = NEVER
                        rs.is_running = False
                        rs.started_at = None
                        rs.runs_completed = 0
                derive_blocked(self.state, pond)  # re-derive this Pond + propagate to its Sinks
            self.persisted.pop(pond, None)
            self.data_version += 1  # the published surface changed → drop the has_tables/objects caches
            self.state_version += 1
            self._process(_now())

    def reset_catchment(self, clear_history: bool = False) -> dict:
        """Reset the **whole Catchment** to a fresh-deploy state — the sanctioned replacement for
        ``rm -rf .duckstring``. Stop-the-world: terminate every Duck, scrub every line's registry, ledger,
        and published data, rewind every Pond's freshness/fault to ``NEVER`` — keeping the deployed
        artifacts, operational config, secrets, and keys. Rebuilds lazily (recurring Refreshes + demand from
        the Inlets down). See plans/reset.md. Returns ``{"ponds": n}``."""
        import shutil
        from pathlib import Path

        from .registry import pond_data_dir

        with self.lock:
            # 1. Quiesce: stop every Duck (wait, so registry.duckdb handles are free) and drop pending work.
            for key in list(self.state.ponds):
                self.launcher.terminate(key, wait=True)
            self.jobs.clear()
            self._pending_transfers.clear()
            self._pending_egress.clear()
            self._duck_deliveries.clear()
            self._pending_copies.clear()
            self._idle_since.clear()
            lines = [(m["name"], m["major"]) for m in self.meta.values()
                     if not m.get("is_draw") and not m.get("is_spout") and not m.get("is_copy")]
            # 2. Scrub each line's runtime: registry.duckdb + pond.db + local data/ (keep the {version}/ artifacts).
            ponds_root = Path(self.root) / "ponds"
            if ponds_root.exists():
                for name_dir in ponds_root.iterdir():
                    if name_dir.is_dir():
                        for m in name_dir.glob("m*"):
                            if m.is_dir() and m.name[1:].isdigit():
                                shutil.rmtree(m, ignore_errors=True)
            if self.data_root is not None:  # published data outside the state root
                for name, major in lines:
                    try:
                        pond_data_dir(Path(self.root), name, major, self.data_root).rmtree()
                    except Exception:
                        pass
            # 3. Rewind all runtime rows in duck.db (keep demand + topology + operational config + secrets).
            #    persisted_f rewinds with the rest — the mirror was scrubbed with the data.
            self.db.execute(
                "UPDATE pond_state SET start_f=?, end_f=?, changed_f=?, d_ms=0, is_failed=0, is_blocked=0, "
                "failed_f=?, failures=0, is_killed=0, rebuild_pending=0, persisted_f=NULL",
                (_iso(NEVER), _iso(NEVER), _iso(NEVER), _iso(NEVER)),
            )
            self.db.execute("DELETE FROM alert_delivery")  # the notification outbox is runtime, not config
            if clear_history:
                self.db.execute("DELETE FROM ripple_run")
                self.db.execute("DELETE FROM pond_run")
                self.db.execute("DELETE FROM ripple_run_lineage")
            self.db.commit()
            # 4. Rebuild the engine from the scrubbed DB — a fresh-deploy engine (Spouts and Refreshes re-armed).
            self.reload()
            self.state_version += 1
            self._process(_now())
            return {"ponds": len(lines)}

    def switch_data_root(self, new_root: str | None, *, mode: str = "empty") -> dict:
        """Re-point the data plane to ``new_root`` (``None`` = local, under the state root). Stop-the-world
        (quiesce every Duck) and **NON-destructive** — the OLD location is never scrubbed, so it stays a
        readable backup / hand-migration source. Two modes (plans/data-root-switch.md):

        - ``"empty"`` (default): leave every Pond **as if its data were deleted** and **dormant** — rewind
          all freshness to ``NEVER`` (cold rebuild pending) and clear ALL demand (and the recurring
          Refreshes). Nothing auto-runs; the operator drives the rebuild (or hand-copies data in first).
        - ``"adopt"``: **pick up whatever data already sits in the target plane** (a bucket you copied into,
          or one you're returning to) and resume with **no rebuild** — read each Pond's freshness from its
          ``_trickle.json`` sidecar in the target, set the ledger to match, drop the local hot state
          (registry + ledger) so the next run re-hydrates from the target, and **keep** demand + Refreshes.

        (The **copy+adopt** move is :meth:`migrate`, which reports progress and runs the copy off-lock.)
        Returns ``{"ponds": n}``."""
        if mode not in ("empty", "adopt"):
            raise ValueError(f"unknown switch mode {mode!r} (expected 'empty' or 'adopt')")
        with self.lock:
            # 1. Quiesce: stop every Duck (wait, so the registry handles are free) and drop pending work.
            for key in list(self.state.ponds):
                self.launcher.terminate(key, wait=True)
            self.jobs.clear()
            self._pending_transfers.clear()
            self._pending_egress.clear()
            self._duck_deliveries.clear()
            self._pending_copies.clear()
            self._idle_since.clear()
            lines = [(m["name"], m["major"], m["pond_id"]) for m in self.meta.values()
                     if not m.get("is_draw") and not m.get("is_spout") and not m.get("is_copy")]
            # Local-first publish (plans/persist.md): while a data root is attached, the local layout is a
            # PUBLISH CACHE of that plane (mirrored to it by the Persist) — and reads resolve local-first.
            # On a switch away from a non-local plane, that cache belongs to the OLD plane: left in place it
            # would shadow the new plane's (empty or adopted) truth. Scrub it — the old plane itself remains
            # intact as the backup. When the old plane IS local (old_root None), the local layout is the old
            # location and is kept untouched, exactly per the backup contract above.
            if self.data_root is not None:
                from pathlib import Path as _Path

                from .registry import pond_data_dir as _pdd
                for name, major, _pid in lines:
                    try:
                        _pdd(_Path(self.root), name, major, None).rmtree()
                    except Exception:
                        pass
            # 2. Re-point future spawns (publish + read) at the new plane. NOTE: the OLD location is not
            #    touched — no scrub — so it remains a hand-migration source / switch-back backup.
            self.data_root = new_root
            self._pool_cache = None  # a NULL pool provider means the (possibly new) cloud's default backend
            self._off_cloud_warned.clear()
            if hasattr(self.launcher, "set_data_root"):
                self.launcher.set_data_root(new_root)
            else:
                self.launcher.data_root = new_root
            if mode == "empty":
                # "Delete the data": rewind freshness + flag a cold rebuild, and clear demand and the recurring
                # Refreshes so the pipeline stays idle.
                self.db.execute(
                    "UPDATE pond_state SET start_f=?, end_f=?, changed_f=?, d_ms=0, is_failed=0, is_blocked=0, "
                    "failed_f=?, failures=0, is_killed=0, rebuild_pending=1, "
                    "persisted_f=NULL",  # the watermark belonged to the OLD plane — the new one starts empty
                    (_iso(NEVER), _iso(NEVER), _iso(NEVER), _iso(NEVER)),
                )
                self.db.execute("DELETE FROM pond_demand")
                self.db.execute("DELETE FROM pond_refresh")
            else:
                self._adopt_plane(lines, new_root)
            self.db.commit()
            # 4. Rebuild the engine from the DB. empty → dormant (no kick); adopt/migrate → resumes on
            #    its own demand from the adopted freshness.
            self.reload()
            self.state_version += 1
            return {"ponds": len(lines)}

    def migration_status(self) -> dict:
        """The current/last data-plane migration's progress (``status`` ∈ copying/adopting/done/failed,
        + file/byte counts + the pond in flight), or ``{"status": "idle"}`` if none has run."""
        m = self.migration
        return dict(m) if m else {"status": "idle"}

    def migrate(self, new_root: str | None) -> dict:
        """**Copy** the current plane's data to ``new_root``, then ``adopt`` it — a one-action move that
        carries the data across with no rebuild. Blocking (run it in a thread for a live migration); the
        long **copy runs off-lock** (so ``/api/status`` stays responsive), bracketed by two short locked
        phases: quiesce+plan, then re-point+adopt. Progress is published on ``self.migration`` throughout.
        The old location is left intact. Raises (and marks the migration ``failed``) on error."""
        from pathlib import Path

        from ..storage import copy_tree, tree_size
        from .registry import pond_data_dir, resolve_data_dir

        root = Path(self.root)
        # Phase 1 (locked): quiesce, plan the copy, seed progress totals.
        with self.lock:
            old_root = self.data_root
            for key in list(self.state.ponds):
                self.launcher.terminate(key, wait=True)
            self.jobs.clear()
            self._pending_transfers.clear()
            self._pending_egress.clear()
            self._duck_deliveries.clear()
            self._pending_copies.clear()
            self._idle_since.clear()
            lines = [(m["name"], m["major"], m["pond_id"]) for m in self.meta.values()
                     if not m.get("is_draw") and not m.get("is_spout") and not m.get("is_copy")]
            total_files = total_bytes = 0
            plan = []
            for name, major, _pid in lines:
                # Copy from the LOCAL-FIRST source (plans/persist.md): a locally-publishing line's local
                # layout is complete and at end_f — the old plane's mirror may lag behind it (persisted_f
                # ≤ end_f), so copying from the plane could miss the un-persisted tail. resolve gives the
                # local layout when it publishes here, the old plane otherwise (a remote-Duck line).
                src = resolve_data_dir(root, name, major, old_root)
                dst = pond_data_dir(root, name, major, new_root)
                if src.uri() == dst.uri():  # same physical location — nothing to copy
                    continue
                f, b = tree_size(src)
                total_files += f
                total_bytes += b
                plan.append((name, src, dst))
            self.migration = {"status": "copying", "target": new_root, "pond": None,
                              "total_files": total_files, "total_bytes": total_bytes,
                              "copied_files": 0, "copied_bytes": 0, "error": None}
        try:
            # Phase 2 (off-lock): the actual copy. The engine is paused (see _process) + Ducks quiesced, so
            # nothing writes the old plane meanwhile. Single writer of self.migration → no lock for updates.
            def _on(nbytes: int) -> None:
                self.migration["copied_files"] += 1
                self.migration["copied_bytes"] += nbytes
            for name, src, dst in plan:
                self.migration["pond"] = name
                copy_tree(src, dst, on_file=_on)
            # Phase 3 (locked): re-point. The target now holds a VERBATIM copy of the current data, so the
            # freshness ledger + registries already match it — just move the pointer. No adopt/re-read of
            # the target sidecar (which could come back empty and wrongly reset freshness), no rewind: a
            # migration is faithful, so the pipeline resumes exactly where it was, at the new location.
            with self.lock:
                self.migration["pond"] = None
                self.data_root = new_root
                if hasattr(self.launcher, "set_data_root"):
                    self.launcher.set_data_root(new_root)
                else:
                    self.launcher.data_root = new_root
                self.state_version += 1
                self.migration["status"] = "done"
            return {"ponds": len(lines)}
        except Exception as exc:
            with self.lock:
                if self.migration is not None:
                    self.migration["status"] = "failed"
                    self.migration["error"] = str(exc)
            raise

    def _adopt_plane(self, lines, new_root: str | None) -> None:
        """Set each line's freshness to what the *target* plane actually holds (read from its sidecar) and
        drop its local hot state so the next run re-hydrates from that plane. Demand and Refreshes are kept, so
        the pipeline resumes incrementally instead of rebuilding. Empty target → NEVER (a cold start)."""
        from pathlib import Path

        from ..trickle_io import load_sidecar
        from .registry import pond_data_dir, pond_major_dir

        root = Path(self.root)
        for name, major, pond_id in lines:
            try:
                sidecar = load_sidecar(pond_data_dir(root, name, major, new_root))
            except Exception:
                sidecar = {}
            f_iso = _plane_freshness(sidecar) or _iso(NEVER)
            self.db.execute(
                "UPDATE pond_state SET start_f=?, end_f=?, changed_f=?, d_ms=0, is_failed=0, is_blocked=0, "
                "failed_f=?, failures=0, is_killed=0, rebuild_pending=0 WHERE pond_id=?",
                (f_iso, f_iso, f_iso, _iso(NEVER), pond_id),
            )
            # Drop the (old-plane) hot state → the executor re-hydrates the registry from the target plane
            # on the next run (registry-loss recovery). Keep the OLD data dir (backup) untouched.
            major_dir = pond_major_dir(root, name, major)
            for fname in ("registry.duckdb", "pond.db"):
                try:
                    (major_dir / fname).unlink(missing_ok=True)
                except Exception:
                    pass

    def remove_pond(self, name: str, major: int, wipe: bool = False) -> dict:
        """Remove (retire) one deployed major line ``name@major`` — delete its live ``pond`` selection, its
        ``pond(id)``-keyed config, its on-disk runtime, and its **own** Spouts + alert channels — while
        **keeping** its deployment record and run history (a redeploy un-retires it). Downstream sinks that
        pin it re-derive ``has_missing_source`` and hard-block. Requires the line idle + demand-free (per the
        thesis it never checks or refuses on dependents).

        With ``wipe=True`` this is a **purge**, not a retire: after the retire steps it also deletes the
        line's deployment record (every ``pond_version`` of the major + its ``ripple``/``ripple_to_ripple``/
        ``pond_version_schema`` rows), its run history (``pond_run``/``ripple_run``), and the ``{version}/``
        artifact dirs on disk — and drops the ``pond_name`` if the last major is gone and nothing sources it,
        so the line is as if it had never been deployed (its ``/api/runs`` history vanishes too, and it is
        **not** reversible by a redeploy). See plans/remove-pond.md."""
        import shutil
        from pathlib import Path

        from .registry import pond_data_dir, pond_major_dir

        key = pond_key(name, major)
        with self.lock:
            meta = self.meta.get(key)
            if meta is None or meta.get("is_draw") or meta.get("is_spout") or meta.get("is_copy"):
                if meta is not None and meta.get("is_puddle"):
                    return self.remove_puddle(key)  # catchment/puddles.py
                raise ValueError(f"no removable Pond '{key}'")
            ps = self.state.pond_states.get(key)
            if ps is not None:  # guard: idle + demand-free (the whole op is atomic under the lock)
                if ps.start_f > ps.end_f:
                    raise ValueError("the Pond is running — sleep it first, then remove")
                if ps.demand or (ps.standing_wake and not meta.get("is_app")) or self.state.refreshes.get(key):
                    raise ValueError("the Pond has demand — clear it first (duckstring control sleep)")
            pond_id = meta["pond_id"]
            (pn_id,) = first_row(self.db.execute("SELECT pond_name_id FROM pond WHERE id = ?", (pond_id,)))
            # Blast radius: sinks that pin this line (they'll block on the missing Source) + its own Spouts.
            now_blocked = sorted({r[0] for r in self.db.execute(
                "SELECT pn.name FROM pond_to_pond ptp JOIN pond p ON p.id = ptp.pond_id "
                "JOIN pond_name pn ON pn.id = p.pond_name_id "
                "WHERE ptp.source_pond_name_id = ? AND ptp.source_major = ? AND p.is_spout = 0",
                (pn_id, major))})  # Spouts of this line are removed with it, not left blocked
            spouts = sorted(k for k, m in self.meta.items() if m.get("is_spout") and m.get("source_key") == key)

            # 1. Quiesce + scrub the on-disk runtime (registry + pond.db ledger + local data). Keep the
            #    {version}/ artifacts + the deployment/history rows.
            self.launcher.terminate(key, wait=True)
            if meta.get("is_app"):
                if self.on_app_stop is not None:
                    self.on_app_stop(key, "removed")
                self.unpublish_app_edges(name, major, meta["pond_id"])  # off every Edge (plans/edge-storage.md)
                from .app_supervisor import app_state_dir

                shutil.rmtree(app_state_dir(Path(self.root), name, major), ignore_errors=True)
            self._idle_since.pop(key, None)
            shutil.rmtree(pond_major_dir(Path(self.root), name, major), ignore_errors=True)
            if self.data_root is not None:  # published data outside the state root
                pond_data_dir(Path(self.root), name, major, self.data_root).rmtree()
            # 2. Remove its attachments: its Spouts (full purge) + its name@major alert channels
            #    (alert_delivery cascades via the FK).
            for skey in spouts:
                self._destroy_spout(skey)
            for (copy_id,) in self.db.execute("SELECT pond_id FROM edge_copy WHERE app_id = ?", (pond_id,)).fetchall():
                self._destroy_copy(copy_id)  # an Edge App's copies go with it (catchment/edges.py)
            self.db.execute("DELETE FROM alert_channel WHERE scope_name = ? AND scope_major = ?", (name, major))
            # 3. Delete the pond(id)-keyed config + the pond selection row. Keep pond_version / ripple /
            #    ripple_run / pond_run / pond_version_schema / pond_name (the retained record).
            for tbl in ("pond_state", "pond_demand", "pond_open", "pond_refresh", "pond_tap", "pond_retry",
                        "pond_window", "pond_spout", "pond_duck", "pond_to_pond", "pond_serve_override", "app_edge"):
                self.db.execute(f"DELETE FROM {tbl} WHERE pond_id = ?", (pond_id,))
            self.db.execute("DELETE FROM pond WHERE id = ?", (pond_id,))
            # 3b. --wipe: purge the deployment record + run history + {version}/ artifacts for this major,
            #     so the line is as if never deployed (not reversible by a redeploy). FK order: children first.
            if wipe:
                versions = self.db.execute(
                    "SELECT id, source_path FROM pond_version WHERE pond_name_id = ? AND major = ?",
                    (pn_id, major)).fetchall()
                vids = [v[0] for v in versions]
                if vids:
                    ph = ",".join("?" * len(vids))
                    self.db.execute(f"DELETE FROM ripple_run WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(f"DELETE FROM pond_run WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(f"DELETE FROM pond_version_schema WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(f"DELETE FROM pond_version_serve WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(f"DELETE FROM ripple_run_lineage WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(
                        f"DELETE FROM pond_version_column_lineage WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(
                        f"DELETE FROM ripple_to_ripple WHERE sink_id IN "
                        f"(SELECT id FROM ripple WHERE pond_version_id IN ({ph}))", vids)
                    self.db.execute(f"DELETE FROM ripple WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(f"DELETE FROM app_instance WHERE pond_version_id IN ({ph})", vids)
                    self.db.execute(f"DELETE FROM pond_version WHERE id IN ({ph})", vids)
                # Drop the pond_name once its last major is gone and no live sink still sources it —
                # its served-major pointer (pond_serve, an FK on pond_name) goes with it.
                self.db.execute(
                    "DELETE FROM pond_serve WHERE pond_name_id = ? "
                    "AND NOT EXISTS (SELECT 1 FROM pond_version WHERE pond_name_id = ?)",
                    (pn_id, pn_id))
                self.db.execute(
                    "DELETE FROM pond_name WHERE id = ? "
                    "AND NOT EXISTS (SELECT 1 FROM pond_version WHERE pond_name_id = ?) "
                    "AND NOT EXISTS (SELECT 1 FROM pond_to_pond WHERE source_pond_name_id = ?)",
                    (pn_id, pn_id, pn_id))
                for _vid, source_path in versions:  # the {version}/ artifact dirs
                    shutil.rmtree(Path(self.root) / source_path, ignore_errors=True)
                pond_root = Path(self.root) / "ponds" / name  # tidy an now-empty ponds/{name}/
                if pond_root.is_dir() and not any(pond_root.iterdir()):
                    pond_root.rmdir()
            self.db.commit()
            # 4. Rebuild the engine — the line is gone; sinks re-derive has_missing_source.
            self.reload()
            self.state_version += 1
            self._process(_now())
            return {"removed": key, "spouts_removed": spouts, "now_blocked": now_blocked, "wiped": wipe}

    def is_pond_running(self, pond: str) -> bool:
        """Whether a Pond has a Run in flight (start_f advanced past end_f) — the idle gate for an Object
        delete (which must not race a run's commit_objects). Best-effort: unknown Pond ⇒ not running."""
        with self.lock:
            ps = self.state.pond_states.get(pond)
            return ps is not None and ps.start_f > ps.end_f

    def repair(self, ponds: list[tuple[str, int | None]], downstream: bool = False) -> dict:
        """Repair — force-rebuild a **connected** set of Ponds now, in topological order (steps out of
        the demand model; see ``plans/refresh.md``). Each node is wiped and rebuilt (rebuild + force) once
        its in-scope parents finish, so it reads their freshly-rebuilt output. The scope is marked
        ``repairing`` (blocked from normal demand) until each node's turn. Rejects a disconnected set."""
        with self.lock:
            now = _now()
            if self._repair is not None:
                retried = self._retry_failed_repair_steps(now)
                if retried:
                    return {"scope": _topo_order(self._repair["scope"], self._repair["parents"]),
                            "downstream": downstream, "retried": retried}
                raise ValueError("a repair is already in progress on this Catchment")
            seeds = [self.resolve(n, m, None) for n, m in ponds]
            children = self._children_graph()
            scope = set(seeds)
            if downstream:
                scope |= _descendants(seeds, children)
            gap = _connectivity_gap(scope, children)
            if gap is not None:
                raise ValueError(
                    f"disconnected repair set: '{gap[0]}' reaches '{gap[1]}' only through unselected Ponds "
                    f"— include the connecting Pond(s) or pass downstream=true"
                )
            order = self._start_repair(scope, now)
            self._process(now)
            return {"scope": order, "downstream": downstream}

    def _start_repair(self, scope: set[str], now: datetime) -> list[str]:
        """Plan and start a repair over ``scope``: mark it repairing, abandon its Runs in flight, and release the
        Ponds with no parent in it. Returns the scope in dependency order."""
        parents = {k: {p for p in self.state.ponds[k].sources if p in scope} for k in scope}
        order = _topo_order(scope, parents)
        for k in scope:  # quiesce: block normal demand, abandon any in-flight run cleanly
            ps = self.state.pond_states[k]
            if ps.start_f > ps.end_f:
                self.launcher.terminate(k)
                self.jobs[k] = []
                ps.start_f = ps.end_f
            ps.repairing = True
        for k in scope:
            derive_blocked(self.state, k)
        self._repair = {"scope": scope, "parents": parents, "done": set(), "released": set()}
        for k in scope:  # release the roots (no in-scope parent)
            if not parents[k]:
                self._release_repair(k, now)
        return order

    def _resume_repair(self) -> None:
        """A restart keeps each Pond's ``repairing`` mark but not the plan, so the Ponds a repair hadn't finished
        waited as repairing for good. Repair them again: the ones still marked, each once its marked parents are
        done (a parent that finished before the restart is no longer marked)."""
        scope = {k for k, ps in self.state.pond_states.items() if ps.repairing}
        if scope and self._repair is None:
            for k in scope:
                self.state.pond_states[k].is_failed = False
            self._start_repair(scope, _now())

    def _retry_failed_repair_steps(self, now: datetime) -> list[str]:
        """Release again the steps of the repair in progress that failed (or were killed), and return them (``[]``
        when none has: the repair is making progress). Steps still running carry on. Before, a failed step left the
        repair in progress for good, its scope waiting as repairing and every other repair refused (the attention
        showcase, 2026-11-22: a Rebuild that ran out of disk)."""
        r = self._repair
        stuck = [k for k in r["released"] - r["done"]
                 if self.state.pond_states[k].is_failed or self.state.pond_states[k].is_killed]
        if not stuck:
            return []
        for k in sorted(stuck):
            self.state = clear_pond(self.state, k, now)
            self._release_repair(k, now)
        self._process(now)
        return sorted(stuck)

    def _release_repair(self, key: str, now: datetime) -> None:
        self.state = repair_pond(self.state, key, now)  # force + rebuild: a cold rebuild at current f
        self._repair["released"].add(key)

    def _advance_repair(self, pond: str, now: datetime) -> None:
        """A scope Pond's repair run completed: mark it done, unblock it, and release any child whose
        in-scope parents are now all done. When the whole scope is done, the plan ends."""
        r = self._repair
        if r is None or pond not in r["released"] or pond in r["done"]:
            return
        r["done"].add(pond)
        self.state.pond_states[pond].repairing = False
        derive_blocked(self.state, pond)
        for k in r["scope"]:
            if k not in r["released"] and r["parents"][k] <= r["done"]:
                self._release_repair(k, now)
        if r["done"] >= r["scope"]:
            self._repair = None  # the repair plan is complete
        self._process(now)

    def _children_graph(self) -> dict[str, set[str]]:
        children: dict[str, set[str]] = {k: set() for k in self.state.ponds}
        for k, pond in self.state.ponds.items():
            for sp in pond.sources:
                if sp in children:
                    children[sp].add(k)
        return children

    def wipe_history(self, pond: str) -> None:
        """Clear a Pond's run history (its ``pond_run``/``ripple_run`` rows) — a log trim only, with **no**
        data scrub, freshness rewind, or state change. Distinct from ``reset_pond``, which also scrubs."""
        with self.lock:
            version_id = self.meta[pond]["version_id"]
            self.db.execute("DELETE FROM ripple_run WHERE pond_version_id = ?", (version_id,))
            self.db.execute("DELETE FROM pond_run WHERE pond_version_id = ?", (version_id,))
            self.db.execute("DELETE FROM ripple_run_lineage WHERE pond_version_id = ?", (version_id,))
            self.db.commit()
            self.state_version += 1

    def batch(
        self, ponds: list[tuple[str, int | None]], operations: list[str], confirm: str | None = None,
    ) -> dict:
        """Apply a set of operations to a set of Ponds in precedence order (``BATCH_OPS``) — the engine
        behind the UI Selector and ``duckstring control wipe``. Validates the op-set (unknown op, or Repair combined
        with Remove/Reset → ValueError → 422) and, when any irreversible op (reset/wipe/remove) is present,
        requires ``confirm`` to equal this Catchment's name. Remove implies (and subsumes) Reset, and is
        **terminal per Pond** — later ops skip an already-removed line. Repair runs once over the live
        scope (its own connectivity check rejects a gappy manual selection). Per-Pond execution errors are
        collected, not fatal. Holds the lock across the whole batch, so it is atomic w.r.t. the scheduler."""
        selected = list(dict.fromkeys(operations))
        unknown = [o for o in selected if o not in BATCH_OPS]
        if unknown:
            raise ValueError(f"unknown operation(s): {', '.join(unknown)}")
        ops = [o for o in BATCH_OPS if o in selected]
        if not ops:
            raise ValueError("no operations selected")
        if "repair" in ops and ("remove" in ops or "reset" in ops):
            raise ValueError("repair cannot be combined with remove or reset")
        if "remove" in ops:  # Remove already scrubs — the standalone Reset step is redundant.
            ops = [o for o in ops if o != "reset"]

        with self.lock:
            if any(o in IRREVERSIBLE_OPS for o in ops):
                expected = self.identity().get("name") or "confirm"
                if confirm != expected:
                    raise ValueError(
                        f"irreversible operation(s) — type the catchment name ('{expected}') to confirm"
                    )
            keys = list(dict.fromkeys(self.resolve(n, m, None) for n, m in ponds))
            removed: set[str] = set()
            errors: list[dict] = []

            def _run(op: str, key: str, fn) -> None:
                try:
                    fn()
                except Exception as exc:  # best-effort per Pond — collect, don't abort the batch
                    errors.append({"pond": key, "op": op, "error": str(exc)})

            def _rebuilds(k: str) -> bool:  # an App has no data to rebuild (and is terminal, so no gap)
                return not self.meta.get(k, {}).get("is_app")

            for op in ops:
                if op == "repair":
                    live = [k for k in keys if k not in removed and _rebuilds(k)]
                    if live:
                        _run("repair", None, lambda live=live: self.repair(
                            [(k.rpartition("@")[0], int(k.rpartition("@")[2])) for k in live]))
                    continue
                for key in [k for k in keys if k not in removed]:
                    if op == "kill":
                        _run(op, key, lambda k=key: self.kill(k))
                    elif op == "sleep":
                        _run(op, key, lambda k=key: self.sleep(k))
                    elif op == "reset":
                        _run(op, key, lambda k=key: self.reset_pond(k))
                    elif op == "wipe":
                        _run(op, key, lambda k=key: self.wipe_history(k))
                    elif op == "clear":
                        _run(op, key, lambda k=key: self.clear(k))
                    elif op == "rebuild" and _rebuilds(key):
                        _run(op, key, lambda k=key: self.rebuild(k))
                    elif op == "remove":
                        n, _, mj = key.rpartition("@")

                        def _rm(k=key, n=n, mj=mj):
                            self.remove_pond(n, int(mj), wipe=False)
                            removed.add(k)
                        _run(op, key, _rm)
            return {"operations": ops, "ponds": keys, "removed": sorted(removed), "errors": errors}

    def kill(self, pond: str) -> None:
        """Kill — terminate the Duck and park the Pond in a terminal killed state (cancels its Run)."""
        with self.lock:
            now = _now()
            ps = self.state.pond_states[pond]
            in_flight = ps.start_f if ps.start_f > ps.end_f else None
            self.state = kill_pond(self.state, pond, now)
            self.launcher.terminate(pond)  # cancel the Duck's running Ripples (kills the process)
            if self.meta.get(pond, {}).get("is_app") and self.on_app_stop is not None:
                self.on_app_stop(pond, "killed")
            self.jobs[pond] = []
            if in_flight is not None:
                self._kill_pond_run(pond, _iso(in_flight), now)
            self._process(now)
        if self.meta.get(pond, {}).get("is_app"):
            self.signal_edges()  # an Edge App stops serving (plans/edge-apps.md)

    def clear(self, pond: str) -> None:
        """Operator acknowledgement: clear a Pond's failure/block (no run). Downstream Ponds blocked
        only by this failure re-derive and unblock on their own."""
        with self.lock:
            now = _now()
            # Clearing rolls start_f back to end_f so liveness won't re-fail the halted Run — which also
            # means liveness can never CLOSE it either. Close it here, or it sits at 'running' for good.
            ps = self.state.pond_states.get(pond)
            in_flight = ps.start_f if ps is not None and ps.start_f > ps.end_f else None
            self.state = clear_pond(self.state, pond, now)
            if in_flight is not None:
                self._abandon_pond_run(pond, _iso(in_flight), now)
            self._process(now)
        if self.meta.get(pond, {}).get("is_app"):
            self.signal_edges()

    def _abandon_pond_run(self, pond: str, f: str, now: datetime) -> None:
        """Close a specific still-``running`` row an operator action abandoned. Never creates a row and
        never overwrites a finished one — a Run the Duck already reported keeps its own outcome."""
        cur = self.db.execute(
            "UPDATE pond_run SET finished_at = ?, status = 'failed', "
            "error = COALESCE(error, 'abandoned by an operator clear before the Run completed') "
            "WHERE pond_version_id = ? AND f = ? AND status = 'running'",
            (_iso(now), self._run_version_id(pond, f), f),
        )
        if cur.rowcount:
            self.db.commit()

    def clear_on_redeploy(self, name: str, major: int) -> None:
        """Called after a (re)deploy: if the Pond was failed, clear it — a fresh artifact presumably
        fixes the cause — so it (and anything blocked downstream) can resume without a manual clear.
        Only clears a Pond's *own* failure; one merely blocked by a still-failed Source stays blocked."""
        with self.lock:
            ps = self.state.pond_states.get(pond_key(name, major))
            if ps is not None and ps.is_failed:
                self.state = clear_pond(self.state, pond_key(name, major), _now())
                self._process(_now())

    def set_retry(self, pond: str, immediate_retries: int, source_retries: int) -> None:
        """Set the live retry budgets on a Pond (persisted to pond_retry; owned by the operator)."""
        with self.lock:
            pond_id = self.meta[pond]["pond_id"]
            self.db.execute(
                "INSERT INTO pond_retry (pond_id, immediate_retries, source_retries) VALUES (?, ?, ?) "
                "ON CONFLICT(pond_id) DO UPDATE SET immediate_retries = excluded.immediate_retries, "
                "source_retries = excluded.source_retries",
                (pond_id, immediate_retries, source_retries),
            )
            self.db.commit()
            p = self.state.ponds[pond]
            p.retry_immediately = immediate_retries
            p.retry_on_change = source_retries
            self.state_version += 1  # budgets show in /api/status

    def retry_config(self, pond: str) -> dict:
        p = self.state.ponds[pond]
        return {"immediate_retries": p.retry_immediately, "source_retries": p.retry_on_change}

    @staticmethod
    def duck_defaults() -> dict:
        """The Catchment-wide compute defaults, from env. Inert for the classic subprocess Duck (the
        Flock is off with no engine configured); the Flock posture matters for remote launchers."""
        mode = (os.environ.get("DUCKSTRING_FLOCK_MODE") or "off").lower()
        return {
            "duck_target": "catchment",
            "flock_mode": mode if mode in FLOCK_MODES else "off",
            "flock_engine": os.environ.get("DUCKSTRING_FLOCK_ENGINE") or None,
            "oom_policy": (os.environ.get("DUCKSTRING_FLOCK_OOM_POLICY") or "fail_up").lower(),
            "flock_accept": os.environ.get("DUCKSTRING_FLOCK_ACCEPT") or None,
        }

    _DUCK_OVERRIDE_FIELDS = ("duck_target", "dedicated_instance_type", "dedicated_auto_stop", "deploy_config",
                             "flock_mode", "flock_engine", "oom_policy", "flock_accept", "memory_bytes")

    def set_duck(self, pond: str, clear: bool = False, clear_memory: bool = False, **fields) -> None:
        """Set (or with ``clear`` drop) a Pond's compute override (persisted to pond_duck; operator-owned,
        like retry budgets). Only the fields passed are changed, and a field passed as ``None`` drops that one
        override; the rest keep theirs. ``clear`` reverts the Pond to its DECLARED config (pond.toml), else the
        Catchment default; ``clear_memory`` is ``memory_bytes=None``."""
        fields = {k: v for k, v in fields.items() if k in self._DUCK_OVERRIDE_FIELDS}
        if fields.get("flock_mode") is not None and fields["flock_mode"] not in FLOCK_MODES:
            raise ValueError(f"flock_mode must be one of {', '.join(FLOCK_MODES)}")
        if fields.get("oom_policy") is not None and fields["oom_policy"] not in OOM_POLICIES:
            raise ValueError(f"oom_policy must be one of {', '.join(OOM_POLICIES)}")
        if fields.get("flock_accept") is not None:
            fields["flock_accept"] = _accept_value(fields["flock_accept"])
        if "memory_bytes" in fields and fields["memory_bytes"] is not None:
            mem = int(fields["memory_bytes"])
            if mem < 0:
                raise ValueError("memory_bytes must be non-negative")
            fields["memory_bytes"] = mem if mem > 0 else None
        if clear_memory:
            fields["memory_bytes"] = None
        with self.lock:
            pond_id = self.meta[pond]["pond_id"]
            if clear:
                self.db.execute("DELETE FROM pond_duck WHERE pond_id = ?", (pond_id,))
                self.duck_overrides[pond] = _duck_override_row(None)
            else:
                cur = self.duck_overrides.get(pond) or _duck_override_row(None)
                new = dict(cur)
                new.update(fields)
                # A dedicated Duck is a remote Duck of one — when its deployment config (provider + AWS
                # image/AMI/VPC/IAM) is being set via the UI, it must be adequate to launch (validated over
                # the env defaults). A dedicated target with NO blob keeps relying on the env (the CLI /
                # hosted-platform path), surfacing a clear launch error if the env is also unset.
                if new["duck_target"] == "dedicated" and new.get("deploy_config"):
                    dc = new["deploy_config"]
                    provider = dc.get("provider") or self._default_backend()
                    from . import cloud_deploy
                    miss = cloud_deploy.missing_fields(provider, dc)
                    if miss:
                        raise ValueError(
                            f"dedicated {provider} Duck is missing required deployment config: "
                            f"{', '.join(miss)} — set them (or the DUCKSTRING_{provider.upper()}_* env)")
                    # The size travels in the same blob (cpu/memory, or instance_type; region): keep it.
                    size = {k: dc[k] for k in ("cpu", "memory", "instance_type", "region") if dc.get(k) not in (None, "")}
                    new["deploy_config"] = {"provider": provider, **cloud_deploy.clean(provider, dc), **size}
                self.db.execute(
                    "INSERT INTO pond_duck (pond_id, duck_target, dedicated_instance_type, "
                    "dedicated_auto_stop, flock_mode, flock_engine, oom_policy, deploy_config, flock_accept, "
                    "memory_bytes) "
                    "VALUES (:id, :duck_target, :dedicated_instance_type, :dedicated_auto_stop, "
                    ":flock_mode, :flock_engine, :oom_policy, :deploy_config, :flock_accept, :memory_bytes) "
                    "ON CONFLICT(pond_id) DO UPDATE SET duck_target = excluded.duck_target, "
                    "dedicated_instance_type = excluded.dedicated_instance_type, "
                    "dedicated_auto_stop = excluded.dedicated_auto_stop, flock_mode = excluded.flock_mode, "
                    "flock_engine = excluded.flock_engine, oom_policy = excluded.oom_policy, "
                    "deploy_config = excluded.deploy_config, flock_accept = excluded.flock_accept, "
                    "memory_bytes = excluded.memory_bytes",
                    {"id": pond_id, "duck_target": new["duck_target"],
                     "dedicated_instance_type": new["dedicated_instance_type"],
                     "dedicated_auto_stop": (None if new["dedicated_auto_stop"] is None
                                             else int(new["dedicated_auto_stop"])),
                     "flock_mode": new["flock_mode"], "flock_engine": new["flock_engine"],
                     "oom_policy": new["oom_policy"], "flock_accept": new.get("flock_accept"),
                     "deploy_config": (json.dumps(new["deploy_config"]) if new.get("deploy_config") else None),
                     "memory_bytes": new.get("memory_bytes")},
                )
                self.duck_overrides[pond] = new
            self.db.commit()
            self._refresh_pool_identities()  # the target moved → the engine's Pool/persist model follows
            self._configure_slots()
            self.state_version += 1  # the config shows in /api/status
            self._process(_now())

    def _refresh_pool_identities(self) -> None:
        """Recompute each Pond's Pool identity + persist mode in the live engine after a compute-config
        change (a duck override, a pool created/removed) — cheaper than a full reload, and demand-safe
        (freshness/demand state untouched; only the visibility/persist model updates)."""
        for key, pond in self.state.ponds.items():
            if pond.is_draw or pond.is_spout or pond.is_app or self.meta.get(key, {}).get("is_copy"):
                continue
            pond.pool = self._pool_of(key)
            pond.async_persist = (self.data_root is not None
                                  and not pond.pool.startswith("duck:"))
            ps = self.state.pond_states.get(key)
            if ps is not None and not pond.async_persist:
                ps.persisted_f = ps.end_f  # durable at completion — the watermark tracks end_f

    def _pool_of(self, pond: str) -> str:
        """The Pool (one shared filesystem — plans/persist.md) this Pond's Duck runs on, mirroring the
        DispatchingLauncher's actual routing: the Catchment Pool unless the Pond both TARGETS remote
        compute and a remote backend is attached to take it (with none, the dispatcher degrades the spawn
        to local — the Pool identity must follow the real box, not the configured wish). A remote spawn
        is one machine per Pond in v1 → a Pool-of-one keyed by the pond key (named-Pool sharing is
        plans/persist.md phase 5). Misclassification is fail-safe: a wrongly-remote identity only makes
        gating conservative (waits for persisted_f), never premature."""
        try:
            duck = self.duck_config(pond)
        except Exception:
            return "catchment"
        if not duck.get("remote"):
            return "catchment"
        # A named, non-preset pool the dispatcher would route to a shared machine → the SHARED Pool
        # identity: every Pond on it sees the others at end_f (plans/pool-agent.md).
        pool_identity = getattr(self.launcher, "pool_identity", None)
        if pool_identity is not None:
            shared = pool_identity(duck)
            if shared is not None:
                return f"pool:{shared}"
        remote_for = getattr(self.launcher, "_remote_for", None)
        if remote_for is None or remote_for(duck) is None:
            return "catchment"  # no backend to take it — the dispatcher runs it locally
        return f"duck:{pond}"

    def duck_config(self, pond: str) -> dict:
        """The Pond's EFFECTIVE compute config = override ?? declared ?? Catchment default (coalesce;
        plans/cloud-config.md). An effective ``duck_target`` naming a pool this Catchment doesn't have
        falls back to ``catchment`` (pond.toml stays portable)."""
        o = self.duck_overrides.get(pond) or _duck_override_row(None)
        decl = self.duck_declared.get(pond, {})
        d = self.duck_defaults()

        def pick(field):
            return o.get(field) if o.get(field) is not None else (
                decl.get(field) if decl.get(field) is not None else d.get(field))

        # duck_target: override wins; else the declared pool name; else the Catchment default.
        target = o["duck_target"] or decl.get("duck_target") or d["duck_target"]
        if target not in ("catchment", "dedicated") and target not in self.duck_pool_names:
            target = "catchment"  # an undefined pool → run locally (portable pond.toml)
        # Embed the resolved pool spec so the dispatching launcher can act without DB access; `remote`
        # is the routing signal (anything but the Catchment's own box).
        pool = self.get_pool(target) if target not in ("catchment", "dedicated") else None
        if pool is not None and not self._backend_on_cloud(pool["provider"]):
            # A pool on another cloud (the data root moved clouds): Ducks run next to their data, so it runs
            # on the Catchment's box, as an undefined pool does.
            if target not in self._off_cloud_warned:
                self._off_cloud_warned.add(target)
                _log.warning("pool %r runs on %s, but this Catchment's data root is on %s: its Ponds run on "
                             "the Catchment's own machine", target, pool["provider"], self._cloud().title)
            target, pool = "catchment", None
        return {
            "duck_target": target,
            "remote": target != "catchment",
            "preset": target in PRESET_POOLS,  # presets are isolated task-per-Pond, never a shared Pool
            "pool": pool,
            "dedicated_instance_type": o["dedicated_instance_type"],
            "dedicated_auto_stop": o["dedicated_auto_stop"],
            "deploy_config": o["deploy_config"],  # dedicated Duck's provider deployment config (JSON dict)
            "flock_mode": pick("flock_mode"),
            "flock_engine": pick("flock_engine"),
            "oom_policy": pick("oom_policy"),
            # 'none' (an override accepting nothing over a declaration) reads as no acceptances.
            "flock_accept": None if pick("flock_accept") in (None, "none") else pick("flock_accept"),
            "memory_bytes": self._effective_memory(pond) or None,
            "declared": {**decl, "memory_bytes": self.declared_memory.get(pond) or None},
            "override": {k: o[k] for k in self._DUCK_OVERRIDE_FIELDS},
            "defaults": d,
        }

    # ─── Catchment & Pond resource settings + telemetry ───────────────────────

    def set_resources(
        self,
        *,
        run_slots: int | None = None,
        reset_run_slots: bool = False,
        memory_budget: int | str | None = None,
        reset_memory_budget: bool = False,
    ) -> dict:
        """Persist and apply live Catchment concurrency (run_slots) and memory_budget overrides."""
        from ..core import parse_size
        from . import cloud
        from .resources import MEMORY_BUDGET_KEY, RUN_SLOTS_KEY

        parsed_budget: int | None = None
        if memory_budget is not None and not reset_memory_budget:
            parsed_budget = parse_size(memory_budget) if isinstance(memory_budget, str) else int(memory_budget)
            if parsed_budget < _MIN_DUCKDB_GRANT:
                raise ValueError(f"memory_budget must be at least {_MIN_DUCKDB_GRANT // 10**6} MB")
        if run_slots is not None and not reset_run_slots:
            run_slots = int(run_slots)
            if run_slots < 0:
                raise ValueError("run_slots must be non-negative (0 disables the gate)")

        with self.lock:
            if reset_run_slots:
                cloud.set_setting(self.db, RUN_SLOTS_KEY, None)
            elif run_slots is not None:
                cloud.set_setting(self.db, RUN_SLOTS_KEY, str(run_slots))
            if reset_memory_budget:
                cloud.set_setting(self.db, MEMORY_BUDGET_KEY, None)
            elif parsed_budget is not None:
                cloud.set_setting(self.db, MEMORY_BUDGET_KEY, str(parsed_budget))
            self._load_resource_settings(apply_defaults=True)
            self._configure_slots()
            self.state_version += 1
            self._process(_now())
        return self.catchment_resources()

    def record_process_sample(self, scope: str, session_id: str, memory_bytes: int, cpu_percent: float) -> None:
        with self.lock:
            self.resources.record_process_sample(self.db, scope, session_id, memory_bytes, cpu_percent)
            self.db.commit()

    def clear_active_resource(self, scope: str) -> None:
        with self.lock:
            self.resources.clear_active(scope)

    def _run_place(self, pond: str) -> str:
        p = self.state.ponds.get(pond)
        if p is None or p.pool == "catchment":
            return "catchment"
        return p.pool

    def _record_duck_run_resources(self, pond: str, f: str | None, now: datetime, resources: dict | None) -> None:
        """A Run's resource summary (observability only: a fault here is logged, never raised into the event).
        Committed with the rest of the event's writes."""
        try:
            self._record_duck_run_resources_unsafe(pond, f, now, resources)
        except Exception:
            _log.warning("recording the resources of %s at %s failed", pond, f, exc_info=True)

    def _record_duck_run_resources_unsafe(self, pond: str, f: str | None, now: datetime,
                                          resources: dict | None) -> None:
        if not f or pond not in self.meta:
            self.resources.clear_active(pond)
            return
        meta = self.meta[pond]
        pv_id = self._run_version_id(pond, f)
        row = first_row(self.db.execute(
            "SELECT started_at FROM pond_run WHERE pond_version_id = ? AND f = ?", (pv_id, f),
        ))
        duration_s = 0.0
        if row and row[0]:
            try:
                duration_s = max(0.0, (now - datetime.fromisoformat(row[0].replace("Z", "+00:00"))).total_seconds())
            except ValueError:
                duration_s = 0.0
        self.resources.record_duck_run_finish(
            self.db, pond, meta["name"], meta["major"], pv_id, f, now, resources,
            place=self._run_place(pond), duration_s=duration_s,
        )

    def catchment_resources(self) -> dict:
        """Catchment-level resource settings, live slot/host snapshot, recent timeline, and period rollups."""
        from .resources import CATCHMENT_SCOPE, RECORDS_SCOPE, live_host_snapshot

        host = live_host_snapshot()
        with self.lock:
            slots_used = sum(
                ps.slots for k, ps in self.state.pond_states.items()
                if k in self.state.ponds and self.state.ponds[k].pool == "catchment"
            )
            waiting = sorted(
                (
                    {"pond": self.meta[k]["name"], "id": k, "need": (
                        self.run_slots if ps.slot_exclusive else round(self.state.ponds[k].slot_need, 3)),
                     "waiting_since": _iso(ps.slot_wait_since)}
                    for k, ps in self.state.pond_states.items()
                    if ps.slot_wait_since is not None and k in self.state.ponds and self.state.ponds[k].pool == "catchment"
                ),
                key=lambda x: (x["waiting_since"], x["id"]),
            )
            records_reserved = int(self.app_reserved.get(_RECORDS_KEY, 0))
            apps_reserved = sum(int(v) for k, v in self.app_reserved.items() if k != _RECORDS_KEY)
            active_local = self.resources.active_local()
            records_running = bool(getattr(self, "records", None) and self.records.managed_pid() is not None)
            recent = self.resources.recent_catchment_timeline(self.db)
            rollups = self.resources.rollups_for(self.db, CATCHMENT_SCOPE)
            records_rollups = self.resources.rollups_for(self.db, RECORDS_SCOPE)
            return {
                "run_slots": self.run_slots,
                "default_run_slots": _run_slots(),
                "run_slots_overridden": self._run_slots_override is not None,
                "memory_budget_bytes": self.memory_budget,
                "auto_memory_budget_bytes": _memory_budget(),
                "memory_budget_overridden": self._memory_budget_override is not None,
                "slot_bytes": self._slot_bytes() if self.run_slots > 0 else None,
                "slots_used": round(slots_used, 3),
                "slots_free": round(max(0, self.run_slots - slots_used), 3) if self.run_slots > 0 else None,
                "apps_reserved_bytes": apps_reserved,
                "records_reserved_bytes": records_reserved,
                "records_running": records_running,
                "waiting": waiting,
                "host": host,
                "active_local": {
                    k: {"memory_bytes": int(v["memory_bytes"]), "cpu_percent": round(float(v["cpu_percent"]), 2)}
                    for k, v in active_local.items()
                },
                "recent": recent,
                "rollups": rollups,
                "records_rollups": records_rollups,
            }

    def pond_resources(self, key: str) -> dict:
        """Per-Pond memory config, last-3-runs 15s traces, and daily/monthly/annual rollups."""
        with self.lock:
            meta = self.meta[key]
            pond = self.state.ponds[key]
            mem_status = self._memory_status(key)
            traces = (self.resources.process_traces(self.db, key) if pond.is_app
                      else self.resources.pond_traces(self.db, meta["name"], meta["major"]))
            rollups = self.resources.rollups_for(self.db, key)
            return {
                "id": key,
                "name": meta["name"],
                "major": meta["major"],
                "is_app": pond.is_app,
                "place": self._run_place(key),
                "memory": mem_status,
                "memory_budget_bytes": self.memory_budget,
                "run_slots": self.run_slots,
                "slot_bytes": self._slot_bytes() if self.run_slots > 0 else None,
                "traces": traces,
                "rollups": rollups,
            }

    # ─── Duck Pools (Catchment-level named remote compute; plans/cloud-config.md) ──

    _POOL_FIELDS = ("provider", "instance_type", "cpu", "memory", "min_instances", "max_instances",
                    "idle_timeout", "keep_warm", "region")

    def _cloud(self) -> providers.Provider | None:
        """The Catchment's cloud: its data root's provider (None for a local root)."""
        return providers.for_data_root(self.data_root)

    def _default_backend(self) -> str:
        cloud = self._cloud()
        return cloud.default_backend if cloud is not None and cloud.default_backend else "fargate"

    def _backend_on_cloud(self, backend: str | None) -> bool:
        """Whether a pool's backend can run here: ``local`` always; a cloud backend on the Catchment's cloud,
        or any while the data root is local (no cloud chosen yet: such a pool waits for one)."""
        cloud = self._cloud()
        return backend == providers.LOCAL_BACKEND or (backend in cloud.backends if cloud is not None
                                                      else backend in providers.all_backends())

    def _user_pools(self) -> list[dict]:
        # Cached: rebuilt only when a pool is added/removed (or on reload), so status()'s per-Pond
        # duck_config resolution doesn't run a DB query per Pond per ~1 s poll.
        if self._pool_cache is not None:
            return self._pool_cache
        rows = self.db.execute(
            "SELECT name, provider, instance_type, cpu, memory, min_instances, max_instances, "
            "idle_timeout, keep_warm, region, deploy_config FROM duck_pool ORDER BY name"
        ).fetchall()
        cols = ("name", *self._POOL_FIELDS, "deploy_config")
        pools = [dict(zip(cols, r, strict=True)) for r in rows]
        for p in pools:
            p["provider"] = p["provider"] or self._default_backend()  # NULL → the cloud's default backend
            p["deploy_config"] = _load_json(p["deploy_config"])
            p["managed"] = False
        self._pool_cache = pools
        return pools

    def list_pools(self) -> list[dict]:
        """The presets (built-in S/M/L/XL on the Catchment's cloud, `managed`) followed by user-defined pools."""
        return [_preset_pool(n, self._cloud()) for n in PRESET_POOLS] + self._user_pools()

    def add_pool(self, name: str, **fields) -> dict:
        """Create or update a user Duck Pool. Its provider (a backend) defaults to the cloud's default and must
        be on the Catchment's cloud (or ``local``); a preset name is reserved."""
        if not name or not name.strip():
            raise ValueError("a pool name is required")
        if name in PRESET_POOLS:
            raise ValueError(f"'{name}' is a built-in preset pool — pick another name")
        vals = {k: fields.get(k) for k in self._POOL_FIELDS}
        vals["provider"] = vals["provider"] or self._default_backend()
        if not self._backend_on_cloud(vals["provider"]):
            cloud = self._cloud()
            allowed = [*cloud.backends, providers.LOCAL_BACKEND] if cloud is not None else [
                *providers.all_backends(), providers.LOCAL_BACKEND]
            where = f" on {cloud.title}, this Catchment's cloud" if cloud is not None else ""
            raise ValueError(f"provider must be one of {', '.join(allowed)}{where}")
        for k in ("min_instances", "max_instances", "keep_warm"):
            if vals[k] is not None and int(vals[k]) < 0:
                raise ValueError(f"{k} must be >= 0")
        mn, mx = vals["min_instances"], vals["max_instances"]
        if mn is not None and mx is not None and int(mn) > int(mx):
            raise ValueError("min_instances must be <= max_instances")
        # When deployment config is supplied via the UI, it must be adequate to launch (validated over the
        # env defaults). A pool created with NO blob keeps relying on the env (the CLI / hosted-platform
        # path) — a clear launch error surfaces if the env is also unset.
        from . import cloud_deploy
        provided = fields.get("deploy_config")
        deploy_config = cloud_deploy.clean(vals["provider"], provided)
        if provided:
            miss = cloud_deploy.missing_fields(vals["provider"], deploy_config)
            if miss:
                raise ValueError(
                    f"{vals['provider']} pool is missing required deployment config: {', '.join(miss)} — set "
                    f"them (or the DUCKSTRING_{vals['provider'].upper()}_* env)")
        with self.lock:
            self.db.execute(
                "INSERT INTO duck_pool (name, provider, instance_type, cpu, memory, min_instances, "
                "max_instances, idle_timeout, keep_warm, region, deploy_config) VALUES (:name, :provider, "
                ":instance_type, :cpu, :memory, COALESCE(:min_instances, 0), COALESCE(:max_instances, 1), "
                ":idle_timeout, COALESCE(:keep_warm, 0), :region, :deploy_config) "
                "ON CONFLICT(name) DO UPDATE SET provider = excluded.provider, "
                "instance_type = excluded.instance_type, cpu = excluded.cpu, memory = excluded.memory, "
                "min_instances = excluded.min_instances, max_instances = excluded.max_instances, "
                "idle_timeout = excluded.idle_timeout, keep_warm = excluded.keep_warm, "
                "region = excluded.region, deploy_config = excluded.deploy_config",
                {"name": name, **vals, "deploy_config": (json.dumps(deploy_config) if deploy_config else None)},
            )
            self.db.commit()
            self.duck_pool_names.add(name)
            self._pool_cache = None
            self._refresh_pool_identities()
            self.state_version += 1
        return self.get_pool(name)

    def get_pool(self, name: str) -> dict | None:
        if name in PRESET_POOLS:
            return _preset_pool(name, self._cloud())
        for p in self._user_pools():
            if p["name"] == name:
                return p
        return None

    def remove_pool(self, name: str) -> None:
        """Drop a user pool. Ponds pinned to it fall back to the Catchment Duck (the same unknown-pool
        rule as a portable pond.toml), so removal never strands a Pond. Presets can't be removed."""
        if name in PRESET_POOLS:
            raise ValueError(f"'{name}' is a built-in preset pool and can't be removed")
        with self.lock:
            self.db.execute("DELETE FROM duck_pool WHERE name = ?", (name,))
            self.db.commit()
            self.duck_pool_names.discard(name)
            self._pool_cache = None
            self._refresh_pool_identities()
            self.state_version += 1

    # ─── Data serving: the exposure model + the served-major pointer (plans/data-serving.md) ──

    def _pond_ids(self, pond_key: str) -> tuple[int, int, int, str, int]:
        """(pond_id, pond_version_id, pond_name_id, name, major) for a pond key."""
        m = self.meta[pond_key]
        row = first_row(self.db.execute(
            "SELECT p.id, p.pond_version_id, p.pond_name_id, p.major FROM pond p WHERE p.id = ?",
            (m["pond_id"],),
        ))
        return (row[0], row[1], row[2], m["name"], row[3])

    def _output_tables(self, pond_version_id: int) -> set[str]:
        return {r[0] for r in self.db.execute(
            'SELECT DISTINCT "table" FROM pond_version_schema WHERE pond_version_id = ?',
            (pond_version_id,))}

    def catalog_names(self) -> list[str]:
        """The Ponds the serving catalog presents: every line with data of its own here, Draws included (drawn data
        is read like any Pond's: before, catalog SQL on a consumer Catchment couldn't see it); not Spouts, nor the
        copies Edges and Shares get (their data is elsewhere)."""
        return sorted({m["name"] for m in self.meta.values() if not m.get("is_spout") and not m.get("is_copy")})

    def line_tables(self, pond_key: str) -> set[str]:
        """The tables a line publishes: the schema its versions' Runs recorded, or for a Draw, which records none,
        the tables its landing holds (listed once per landed freshness)."""
        m = self.meta[pond_key]
        tables = self._output_tables(self._pond_ids(pond_key)[1])
        if tables or not m.get("is_draw"):
            return tables
        landed = self.published_f(m["name"], m["major"])
        cached = self._drawn_tables.get(pond_key)
        if cached is not None and cached[0] == landed:
            return set(cached[1])
        from ..dataplane import get_data_plane
        from .registry import resolve_data_dir

        try:
            data_dir = resolve_data_dir(Path(self.root), m["name"], m["major"], self.data_root, expected_f=landed)
            found = set(get_data_plane().list_tables(data_dir))
        except Exception:  # noqa: BLE001 - nothing landed yet, or the landing unreachable: no tables to present
            _log.debug("%s: could not list its landed tables", pond_key, exc_info=True)
            found = set()
        self._drawn_tables[pond_key] = (landed, frozenset(found))
        return found

    def serve_detail(self, pond_key: str) -> list[dict]:
        """Per output table: its effective exposure + source (declared/override/hidden) — the Catalog
        table list. Effective = override ?? (table ∈ declared serviceable)."""
        pond_id, pv_id, _, _, _ = self._pond_ids(pond_key)
        declared = {r[0] for r in self.db.execute(
            "SELECT table_name FROM pond_version_serve WHERE pond_version_id = ?", (pv_id,))}
        overrides = {r[0]: bool(r[1]) for r in self.db.execute(
            "SELECT table_name, exposed FROM pond_serve_override WHERE pond_id = ?", (pond_id,))}
        tables = self.line_tables(pond_key) | set(overrides)
        out = []
        for t in sorted(tables):
            if t in overrides:
                exposed, source = overrides[t], "override"
            else:
                exposed, source = (t in declared), ("declared" if t in declared else "hidden")
            out.append({"table": t, "exposed": exposed, "source": source})
        return out

    def serviceable(self, pond_key: str) -> set[str]:
        """The effective exposed (serviceable) tables for a pond line — the serving core's allowlist."""
        return {d["table"] for d in self.serve_detail(pond_key) if d["exposed"]}

    def set_exposed(self, pond_key: str, table: str, exposed: bool | None) -> None:
        """Toggle the operational eye override for a table: True/False sets an explicit override,
        None clears it (reverts to the pond.toml-declared default). Persists on the pond line (survives
        a minor redeploy; a new major line starts fresh)."""
        pond_id = self.meta[pond_key]["pond_id"]
        with self.lock:
            if exposed is None:
                self.db.execute("DELETE FROM pond_serve_override WHERE pond_id = ? AND table_name = ?",
                                (pond_id, table))
            else:
                self.db.execute(
                    "INSERT INTO pond_serve_override (pond_id, table_name, exposed) VALUES (?, ?, ?) "
                    "ON CONFLICT(pond_id, table_name) DO UPDATE SET exposed = excluded.exposed",
                    (pond_id, table, int(exposed)))
            self.db.commit()
            self.state_version += 1
            # The serving connections are cached on data_version: before, a hidden table stayed readable (and an
            # exposed one unreadable) to read users until the line next published.
            self.data_version += 1

    def served_major(self, name: str) -> int | None:
        row = first_row(self.db.execute(
            "SELECT ps.served_major FROM pond_serve ps JOIN pond_name pn ON pn.id = ps.pond_name_id "
            "WHERE pn.name = ?", (name,)))
        return row[0] if row else None

    def deployed_majors(self, name: str) -> list[int]:
        return [r[0] for r in self.db.execute(
            "SELECT p.major FROM pond p JOIN pond_name pn ON pn.id = p.pond_name_id "
            "WHERE pn.name = ? ORDER BY p.major", (name,))]

    def promote(self, name: str, major: int) -> None:
        """Flip the served-major pointer (blue-green). Validated: the target major must publish every
        table currently exposed on the served major, so a promotion never 404s a live query."""
        from ..keys import pond_key
        majors = self.deployed_majors(name)
        if major not in majors:
            raise ValueError(f"'{name}@{major}' is not deployed")
        current = self.served_major(name)
        if current is not None and current in majors:
            exposed_now = self.serviceable(pond_key(name, current))
            target_out = self._output_tables(self._pond_ids(pond_key(name, major))[1])
            missing = exposed_now - target_out
            if missing:
                raise ValueError(
                    f"'{name}@{major}' doesn't publish currently-served table(s): {', '.join(sorted(missing))}")
        with self.lock:
            (pn_id,) = first_row(self.db.execute("SELECT id FROM pond_name WHERE name = ?", (name,)))
            self.db.execute(
                "INSERT INTO pond_serve (pond_name_id, served_major) VALUES (?, ?) "
                "ON CONFLICT(pond_name_id) DO UPDATE SET served_major = excluded.served_major",
                (pn_id, major))
            self.db.commit()
            self.state_version += 1

    def sleep(self, pond: str, upstream: bool = False) -> None:
        with self.lock:
            self.state = sleep_pond(self.state, pond, _now(), upstream=upstream)
            # Remove the recurring Refreshes on every Pond the sleep reached, so they can't ask again.
            for name in self._stop_set(pond, upstream):
                if self.state.refreshes.get(name):
                    self.db.execute("DELETE FROM pond_refresh WHERE pond_id = ?", (self.meta[name]["pond_id"],))
                    self._load_refreshes(name)
            self.db.commit()
            self._process(_now())

    def _stop_set(self, pond: str, upstream: bool) -> set[str]:
        """The Ponds a stop reaches: just the target, or the whole upstream ancestry."""
        seen: set[str] = set()
        queue = [pond]
        while queue:
            cur = queue.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            if upstream:
                queue.extend(sp for sp in self.state.ponds[cur].sources if sp not in seen)
        return seen

    # ─── Windows (batch-availability on Inlets) ─────────────────────────────────

    def _row_to_window(self, row) -> Window:
        sa, dur, unit, interval, days, until = row
        return Window(
            start_anchor=datetime.fromisoformat(sa),
            duration=timedelta(seconds=dur),
            freq_unit=unit,
            freq_interval=interval,
            valid_days=frozenset(days.split(",")) if days else None,
            until=datetime.fromisoformat(until) if until else None,
        )

    def add_window(self, pond: str, name: str, start_anchor: str, duration_seconds: int,
                   freq_unit: str, freq_interval: int, valid_days: str | None = None,
                   until_time: str | None = None) -> None:
        """Add a recurring window to a Pond. Raises ValueError on a duplicate name or an overlap with
        an existing window (windows on a Pond must form a non-overlapping supply timeline)."""
        with self.lock:
            pond_id = self.meta[pond]["pond_id"]
            if first_row(self.db.execute(
                "SELECT 1 FROM pond_window WHERE pond_id = ? AND name = ?", (pond_id, name)
            )):
                raise ValueError(f"A window named '{name}' already exists on '{pond}'")
            new_w = self._row_to_window(
                (start_anchor, duration_seconds, freq_unit, freq_interval, valid_days, until_time)
            )
            self._assert_no_overlap(pond, name, new_w)
            self.db.execute(
                "INSERT INTO pond_window (pond_id, name, start_anchor, duration_seconds, freq_unit, "
                "freq_interval, valid_days, until_time) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (pond_id, name, start_anchor, duration_seconds, freq_unit, freq_interval, valid_days, until_time),
            )
            self.db.commit()
            self.reload()

    def _assert_no_overlap(self, pond: str, name: str, new_w: Window) -> None:
        h0 = new_w.start_anchor
        h1 = h0 + timedelta(days=366)
        new_wins = new_w.occurrences(h0, h1, cap=500)
        for ew in self.state.ponds[pond].windows:
            for es, ee in ew.occurrences(h0, h1, cap=500):
                for ns, ne in new_wins:
                    if max(ns, es) < min(ne, ee):
                        raise ValueError(
                            f"Window '{name}' overlaps an existing window on '{pond}' "
                            f"({ns.isoformat()} – {ne.isoformat()})"
                        )

    def list_windows(self, pond: str) -> list[dict]:
        with self.lock:
            pond_id = self.meta[pond]["pond_id"]
            rows = self.db.execute(
                "SELECT name, start_anchor, duration_seconds, freq_unit, freq_interval, valid_days, "
                "until_time FROM pond_window WHERE pond_id = ? ORDER BY name", (pond_id,)
            ).fetchall()
            return [
                {"name": n, "start_anchor": sa, "duration_seconds": d, "freq_unit": u,
                 "freq_interval": i, "valid_days": vd, "until_time": ut}
                for (n, sa, d, u, i, vd, ut) in rows
            ]

    def remove_window(self, pond: str, name: str) -> bool:
        with self.lock:
            pond_id = self.meta[pond]["pond_id"]
            cur = self.db.execute(
                "DELETE FROM pond_window WHERE pond_id = ? AND name = ?", (pond_id, name)
            )
            self.db.commit()
            self.reload()
            return cur.rowcount > 0

    # ─── Spouts (egress bindings) ──────────────────────────────────────────────

    def _default_spout_name(self, source_name: str, scheme: str, table: str | None) -> str:
        """A friendly, unique-per-source name when the operator gives none: the table (or the scheme for
        an all-tables Spout), suffixed ``-2``, ``-3`` on collision."""
        base = table or scheme
        existing = {
            n.split("#", 1)[1]
            for (n,) in self.db.execute("SELECT name FROM pond_name WHERE name LIKE ?", (f"{source_name}#%",))
            if "#" in n
        }
        if base not in existing:
            return base
        i = 2
        while f"{base}-{i}" in existing:
            i += 1
        return f"{base}-{i}"

    def add_spout(self, pond: str, name: str | None, table: str | None,
                  destination: str, mode: str = "auto") -> str:
        """Bind a Spout to a Pond (its source): a real engine node (the egress dual of a Draw) that
        delivers ``table`` (or all tables) to ``destination`` in ``mode`` via the egress worker. Returns
        the Spout's (possibly generated) name. Raises ValueError on a bad destination/mode/duplicate."""
        from ..egress.destination import OBJECT_STORE_SCHEMES, parse_destination, validate_mode
        from ..keys import split_pond_key

        dest = parse_destination(destination)
        validate_mode(mode)
        if dest.scheme == "records":  # the Catchment's own Records, in the Pond line's schema (egress/records.py)
            from ..app import RECORDS_NAME
            from ..egress.records import schema_of
            from ..keys import split_pond_key as _split

            src, src_major = _split(pond)
            if not RECORDS_NAME.fullmatch(src):
                raise ValueError("a Records Spout delivers into a schema named after the Pond, which needs a name of "
                                 "lower-case letters, digits and underscores")
            if destination.strip() not in ("records:", f"records:{src}_v{src_major}"):
                raise ValueError(f"a Records Spout's destination is records: (it delivers into {src}_v{src_major})")
            destination = f"records:{src}_v{src_major}"
            schema_of(destination)
            if mode == "changes":
                raise ValueError("mode=changes lands change files: not into Records")
        if mode == "changes" and dest.scheme not in (None, *OBJECT_STORE_SCHEMES):
            raise ValueError("mode=changes lands change files: it needs a file://, object-store or /Volumes "
                             f"destination, not {dest.scheme}")
        with self.lock:
            src_name, major = split_pond_key(pond)
            final = name or self._default_spout_name(src_name, dest.scheme or "spout", table)
            if self.meta.get(pond_key(f"{src_name}#{final}", major), {}).get("is_spout"):
                raise ValueError(f"A spout named '{final}' already exists on '{pond}'")
            self._create_spout(src_name, major, final, destination, table, mode)
            self.db.commit()
            self.reload()
        self._signal_egress()
        return final

    def _resolve_spout(self, pond: str, name: str) -> str | None:
        from ..keys import split_pond_key

        src_name, major = split_pond_key(pond)
        skey = pond_key(f"{src_name}#{name}", major)
        return skey if self.meta.get(skey, {}).get("is_spout") else None

    def list_spouts(self, pond: str) -> list[dict]:
        with self.lock:
            out = []
            for skey, sm in self.meta.items():
                if not sm.get("is_spout") or sm.get("source_key") != pond:
                    continue
                ps = self.state.pond_states[skey]
                cfg = sm.get("spout", {})
                err = None
                if ps.is_failed:
                    row = first_row(self.db.execute(
                        "SELECT error FROM pond_run WHERE pond_version_id = ? AND status = 'failed' "
                        "ORDER BY f DESC LIMIT 1", (sm["version_id"],),
                    ))
                    err = row[0] if row else None
                out.append({
                    "name": sm["name"].split("#", 1)[1], "table": cfg.get("table"),
                    "destination": cfg.get("destination"), "mode": cfg.get("mode"),
                    "watermark": _iso(ps.end_f) if ps.end_f != NEVER else None,
                    "is_failed": ps.is_failed, "is_killed": ps.is_killed, "failures": ps.failures,
                    "error": err, "standing_wake": ps.standing_wake, "running": ps.start_f != ps.end_f,
                })
            out.sort(key=lambda s: s["name"])
            return out

    def remove_spout(self, pond: str, name: str) -> bool:
        with self.lock:
            skey = self._resolve_spout(pond, name)
            if skey is None:
                return False
            self._destroy_spout(skey)
            self.db.commit()
            self.reload()
        return True

    # The Control set on a Spout's standing Wake. Refreshes do NOT apply — a
    # Spout never solicits and never takes demand. The Spout is a real node, so these mutate its engine
    # state (and persist the armed flag); failure/history flow through the normal pond_run path.
    def _spout_ctl(self, pond: str, name: str, fn) -> bool:
        with self.lock:
            skey = self._resolve_spout(pond, name)
            if skey is None:
                return False
            fn(skey, self.meta[skey]["pond_id"])
            self.db.commit()
            self._process(_now())
        self._signal_egress()
        return True

    def _arm(self, skey: str, pid: int, armed: bool) -> None:
        self.db.execute("UPDATE pond_spout SET armed = ? WHERE pond_id = ?", (1 if armed else 0, pid))
        self.state.pond_states[skey].standing_wake = armed

    def spout_wake(self, pond: str, name: str) -> bool:
        """Re-arm the standing Wake + clear any failure/kill — deliver on the next source advance."""
        def fn(skey, pid):
            self.state = clear_pond(self.state, skey, _now())  # roll the phantom + clear failed/killed
            self._arm(skey, pid, True)
        return self._spout_ctl(pond, name, fn)

    def spout_force(self, pond: str, name: str) -> bool:
        """Re-arm + re-deliver the current state now (reset the delivered freshness)."""
        def fn(skey, pid):
            self.state = clear_pond(self.state, skey, _now())
            self._arm(skey, pid, True)
            ps = self.state.pond_states[skey]
            ps.start_f = ps.end_f = NEVER  # re-fire from scratch (idempotent for the destination)
        return self._spout_ctl(pond, name, fn)

    def spout_sleep(self, pond: str, name: str) -> bool:
        """Disarm the standing Wake — no new deliveries (an in-flight one finishes)."""
        return self._spout_ctl(pond, name, lambda skey, pid: self._arm(skey, pid, False))

    def spout_kill(self, pond: str, name: str) -> bool:
        """Disarm + park (killed) until Wake/Force/Clear."""
        def fn(skey, pid):
            self.state = kill_pond(self.state, skey, _now())
            self._arm(skey, pid, False)
        return self._spout_ctl(pond, name, fn)

    def spout_clear(self, pond: str, name: str) -> bool:
        """Clear a failed/killed Spout (leaves its armed state unchanged)."""
        return self._spout_ctl(pond, name, lambda skey, pid: setattr(
            self, "state", clear_pond(self.state, skey, _now())))

    def resync_spout(self, pond: str, name: str) -> bool:
        """Force a full re-egress of the current state, also to a destination that keeps its own watermark
        (Postgres, DuckLake), which a Force alone would find already delivered."""
        with self.lock:
            skey = self._resolve_spout(pond, name)
            if skey is not None:
                self._resync_spouts.add(skey)
        return self.spout_force(pond, name)

    # ─── Egress worker support (node dispatch) ──────────────────────────────────

    def take_spout_jobs(self) -> list[dict]:
        """Drain the Spout runs the engine dispatched (instead of sending them to a Duck). Each job
        carries the **source** Pond to read + the destination to write; the worker delivers out-of-lock
        and reports completion via complete_spout_run / fail_spout_run."""
        moves = getattr(self, "moves", None)
        with self.lock:
            jobs = []
            waiting = []  # records: Spouts while Records are being moved, delivered after
            for skey, f in self._pending_egress:
                sm = self.meta.get(skey)
                if (moves is not None and moves.moving("records") and sm is not None
                        and str(sm.get("spout", {}).get("destination", "")).startswith("records:")):
                    waiting.append((skey, f))
                    continue
                src_key = sm.get("source_key") if sm else None
                if src_key is None or src_key not in self.meta:
                    continue
                src, cfg = self.meta[src_key], sm.get("spout", {})
                # `f` is the Spout's run freshness (= the window end when windowed — the throttle clock);
                # `source_f` is the source's actual published freshness, which the data + CDC cursor ride.
                src_ps = self.state.pond_states.get(src_key)
                source_f = _iso(src_ps.end_f) if src_ps and src_ps.end_f > NEVER else _iso(f)
                # A table-less Spout egresses the source's SERVICEABLE set (its declared public products;
                # plans/data-serving.md) when serving is in play — resolved live per delivery. With NO
                # serviceable declaration it falls back to every table (the pre-serving behaviour, so an
                # existing egress isn't silently stopped). An explicit `table` still ships just that one.
                serviceable = set() if cfg.get("table") else self.serviceable(src_key)
                tables = sorted(serviceable) if serviceable else None
                jobs.append({
                    "spout_key": skey, "f": _iso(f), "source_f": source_f,
                    # The source's overwrite version this delivery reads (pinned at dispatch).
                    "pin": (self._run_positions(skey, _iso(f)) or {}).get(src["name"]),
                    "pond_name": src["name"], "major": src["major"],
                    "table": cfg.get("table"), "tables": tables,
                    "destination": cfg.get("destination"), "mode": cfg.get("mode"),
                    "resync": skey in self._resync_spouts,
                })
                self._resync_spouts.discard(skey)
                if self._delivers_on_duck(skey, src_key, cfg):
                    self._send_delivery(jobs.pop(), src_key)
            self._pending_egress = waiting
            return jobs

    def _delivers_on_duck(self, skey: str, src_key: str, cfg: dict) -> bool:
        """Whether the Source's Duck delivers this Spout (lean-catchment part 2): it is alive and staying, from
        its local publish and on its own machine, so a large delivery neither runs on the Catchment nor reads the
        data root. Not: ``DUCKSTRING_SPOUTS_ON_DUCKS=never``; a ``records:`` destination (the Catchment's own
        PostgreSQL); a ``file://`` one unless the Duck shares this machine's disk; a Spout a Duck failed to
        deliver within the last hour."""
        if (os.environ.get("DUCKSTRING_SPOUTS_ON_DUCKS") or "auto").strip().lower() == "never":
            return False
        dest = str(cfg.get("destination") or "")
        if dest.startswith("records:"):
            return False
        here = self._spouts_here.get(skey)
        if here is not None and _now() - here < _SPOUT_HERE_FOR:
            return False
        if (not self.launcher.manages_processes or src_key in self._outdated_ducks
                or src_key in self._departing_ducks or not self.launcher.is_running(src_key)):
            return False
        seen = self.last_seen.get(src_key)
        if seen is None or _now() - seen > _DUCK_DEAD_AFTER:
            return False
        if dest.startswith("file:") or dest.startswith("/"):
            on_this_machine = getattr(self.launcher, "on_this_machine", None)
            if on_this_machine is not None and not on_this_machine(self.duck_config(src_key)):
                return False
        return True

    def _send_delivery(self, job: dict, src_key: str) -> None:
        """Queue ``job`` for the Source's Duck, with the values of the references its destination names resolved
        here (``credentials.resolve_for``): a Duck has no secret store, and ``${env:}`` means this Catchment's
        environment. A queued shutdown is cancelled: the Duck stays for the delivery."""
        from ..egress.credentials import resolve_for

        self.jobs[src_key] = [j for j in self.jobs.get(src_key, []) if j.get("kind") != "shutdown"]
        self._idle_since.pop(src_key, None)
        self._duck_deliveries[(job["spout_key"], job["f"])] = {"source": src_key, "sent": _now(), "job": job}
        self._enqueue_job(src_key, {"kind": "deliver", "job": job,
                                    "credentials": resolve_for(str(job.get("destination") or ""))})

    def _duck_delivered(self, src_key: str, payload: dict, now: datetime) -> None:
        """A Source's Duck reports a Spout delivery. Success completes the Spout's Run; a failure hands the delivery
        to the egress worker (the Duck's network may not reach the destination) and keeps the Spout here for
        ``_SPOUT_HERE_FOR``, so a destination that is down fails the Run with the Catchment's own error."""
        key = (payload.get("spout"), payload.get("f"))
        rec = self._duck_deliveries.pop(key, None)
        if rec is None:
            return  # a replay, or a delivery taken back (the Duck went silent, or the Spout was removed)
        skey, f = key
        if skey not in self.meta:
            return  # removed meanwhile
        if payload.get("status", "success") == "success":
            self.complete_spout_run(skey, f)
            return
        _log.warning("Spout %s: its Source's Duck couldn't deliver (%s); delivering from the Catchment", skey,
                    payload.get("error"))
        self._spouts_here[skey] = now
        self._take_back_delivery(skey, f, rec)

    def _take_back_delivery(self, skey: str, f: str, rec: dict) -> None:
        """Deliver ``(skey, f)`` from the Catchment after all (the egress worker)."""
        if rec["job"].get("resync"):
            self._resync_spouts.add(skey)
        if skey in self.meta and (skey, datetime.fromisoformat(f)) not in self._pending_egress:
            self._pending_egress.append((skey, datetime.fromisoformat(f)))
        self._signal_egress()

    def _check_duck_deliveries(self, now: datetime) -> None:
        """Take back a delivery whose Duck went silent (it exited or died: delivering again is replay-safe), and fail
        one not reported within ``_DUCK_DELIVERY_TIMEOUT`` (the Duck still answers, so delivering again here could
        run beside it)."""
        for (skey, f), rec in list(self._duck_deliveries.items()):
            src = rec["source"]
            seen = self.last_seen.get(src)
            if seen is None or now - seen > _DUCK_DEAD_AFTER:
                del self._duck_deliveries[(skey, f)]
                self.jobs[src] = [j for j in self.jobs.get(src, [])
                                  if not (j.get("kind") == "deliver" and j["job"]["spout_key"] == skey
                                          and j["job"]["f"] == f)]
                self._take_back_delivery(skey, f, rec)
            elif now - rec["sent"] > _DUCK_DELIVERY_TIMEOUT:
                del self._duck_deliveries[(skey, f)]
                self._spouts_here[skey] = now
                self.fail_spout_run(skey, f, "its Source's Duck didn't report the delivery within "
                                             f"{int(_DUCK_DELIVERY_TIMEOUT.total_seconds() // 60)} minutes")

    def complete_spout_run(self, spout_key: str, f: str) -> None:
        """The egress worker delivered freshness ``f``: complete the Spout's run (advances its freshness;
        records a success pond_run/ripple_run — the same history a Pond gets)."""
        with self.lock:
            now = _now()
            eid = f"{spout_key}.egress"
            rs = self.state.ripple_states.get(eid)
            started = _iso(rs.started_at) if rs and rs.started_at else _iso(now)
            if rs is not None:
                rs.start_f = datetime.fromisoformat(f)
                self.state = complete_ripple(self.state, eid, now)
                self._record_ripple_run(spout_key, "egress", f, "success",
                                        started_at=started, finished_at=_iso(now))
            self._finish_pond_run(spout_key, f, now)
            self._process(now, notify=False)

    def fail_spout_run(self, spout_key: str, f: str, error: str, tb: str | None = None) -> None:
        """The egress worker could not deliver: fail the Spout's run (a failed pond_run with the
        traceback — surfaced in /api/runs like any Pond — never touching the source)."""
        with self.lock:
            now = _now()
            eid = f"{spout_key}.egress"
            rs = self.state.ripple_states.get(eid)
            started = _iso(rs.started_at) if rs and rs.started_at else _iso(now)
            if rs is not None:
                rs.start_f = datetime.fromisoformat(f)
                self.state = fail_ripple(self.state, eid, now)
                self._record_ripple_run(spout_key, "egress", f, "failed",
                                        started_at=started, finished_at=_iso(now), error=error)
            self._fail_pond_run(spout_key, f, now, error, tb)
            # A Spout key is "{source}#{spout}@{major}": alert against the source Pond's name (so a
            # pond-scoped channel catches its spout failures too), naming the spout in the message.
            sm = self.meta.get(spout_key, {})
            src_key = sm.get("source_key")
            src_name = self.meta.get(src_key, {}).get("name") if src_key else None
            spout_label = sm.get("name", spout_key)
            self._alert_failure(
                spout_key, "spout", scope_pond=src_name,
                scope_major=self.meta.get(src_key, {}).get("major"), f=f,
                title=f"Spout '{spout_label}' delivery failed",
                message=f"Egress delivery for spout '{spout_label}' failed: {error or 'unknown error'}",
            )
            self._process(now, notify=False)

    # ─── Alerts (failure & freshness notifications — see plans/alerts.md) ────────

    def add_channel(self, name: str, destination: str, scope: str | None,
                    events: str = "all", stale_ms: int | None = None,
                    renotify_ms: int | None = None) -> None:
        """Create a notification channel (operational config, like a Spout). ``scope`` is ``"name@major"``
        (one line) or ``None`` (catchment-wide) — a Pond-scoped channel is always a specific major. A bare
        ``"name"`` resolves to the Pond's **highest deployed major** (like every other CLI/API surface); an
        explicit ``"name@major"`` may precede deployment. Validates the destination URI + the event list."""
        from ..alerts import normalise_events, parse_notifier_destination

        parse_notifier_destination(destination)  # scheme + ${...} syntax (does not resolve credentials)
        events = ",".join(normalise_events(events)) if events else "all"
        scope_name, scope_major = _split_scope(scope)
        if scope_name is not None and scope_major is None:  # bare name → its highest deployed major
            row = first_row(self.db.execute(
                "SELECT MAX(p.major) FROM pond p JOIN pond_name pn ON pn.id = p.pond_name_id WHERE pn.name = ?",
                (scope_name,),
            ))
            if row is None or row[0] is None:
                raise ValueError(f"Pond '{scope_name}' is not deployed — give a major, e.g. '{scope_name}@1'")
            scope_major = row[0]
        with self.lock:
            existing = first_row(self.db.execute("SELECT 1 FROM alert_channel WHERE name = ?", (name,)))
            if existing:
                raise ValueError(f"An alert channel named '{name}' already exists")
            self.db.execute(
                "INSERT INTO alert_channel (name, destination, scope_name, scope_major, events, stale_ms, "
                "renotify_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, destination, scope_name, scope_major, events, stale_ms, renotify_ms),
            )
            self.db.commit()

    def list_channels(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT name, destination, scope_name, scope_major, events, stale_ms, enabled, created_at, "
                "renotify_ms FROM alert_channel ORDER BY name"
            ).fetchall()
            return [
                {"name": r[0], "destination": r[1], "scope": _format_scope(r[2], r[3]), "events": r[4],
                 "stale_ms": r[5], "enabled": bool(r[6]), "created_at": r[7], "renotify_ms": r[8]}
                for r in rows
            ]

    def remove_channel(self, name: str) -> bool:
        with self.lock:
            cur = self.db.execute("DELETE FROM alert_channel WHERE name = ?", (name,))
            self.db.commit()
            return cur.rowcount > 0

    def channel_destination(self, name: str) -> str | None:
        with self.lock:
            row = first_row(self.db.execute("SELECT destination FROM alert_channel WHERE name = ?", (name,)))
            return row[0] if row else None

    def deliveries(self, limit: int = 100) -> list[dict]:
        """Recent alert deliveries (the audit log) — newest first."""
        with self.lock:
            rows = self.db.execute(
                "SELECT c.name, d.event_kind, d.pond_name, d.severity, d.status, d.attempts, d.error, "
                "d.created_at, d.sent_at FROM alert_delivery d JOIN alert_channel c ON c.id = d.channel_id "
                "ORDER BY d.id DESC LIMIT ?", (min(int(limit), 1000),),
            ).fetchall()
            return [
                {"channel": r[0], "kind": r[1], "pond": r[2], "severity": r[3], "status": r[4],
                 "attempts": r[5], "error": r[6], "created_at": r[7], "sent_at": r[8]}
                for r in rows
            ]

    def take_alert_deliveries(self, limit: int = 50) -> list[dict]:
        """Pending deliveries for the alert worker to send: each carries its channel's destination + the
        rendered payload. The worker delivers out-of-lock and reports via mark_delivery_sent/failed."""
        with self.lock:
            rows = self.db.execute(
                "SELECT d.id, c.destination, d.payload, d.attempts FROM alert_delivery d "
                "JOIN alert_channel c ON c.id = d.channel_id WHERE d.status = 'pending' "
                "ORDER BY d.id LIMIT ?", (int(limit),),
            ).fetchall()
            return [{"id": r[0], "destination": r[1], "payload": json.loads(r[2]), "attempts": r[3]} for r in rows]

    def mark_delivery_sent(self, delivery_id: int) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE alert_delivery SET status = 'sent', sent_at = ?, error = NULL WHERE id = ?",
                (_iso(_now()), delivery_id),
            )
            self.db.commit()

    def mark_delivery_failed(self, delivery_id: int, error: str, max_attempts: int) -> None:
        """Record a failed send: bump attempts, park 'failed' at the cap (stop retrying a dead channel,
        but keep the row auditable), else leave 'pending' for the next worker tick."""
        with self.lock:
            row = first_row(self.db.execute("SELECT attempts FROM alert_delivery WHERE id = ?", (delivery_id,)))
            if row is None:
                return
            attempts = row[0] + 1
            status = "failed" if attempts >= max_attempts else "pending"
            self.db.execute(
                "UPDATE alert_delivery SET attempts = ?, status = ?, error = ? WHERE id = ?",
                (attempts, status, error, delivery_id),
            )
            self.db.commit()

    def _catchment_display(self) -> str | None:
        name = first_row(self.db.execute("SELECT value FROM catchment_meta WHERE key = 'name'"))
        return name[0] if name and name[0] else None

    def _emit_alert(self, kind: str, *, scope_pond: str | None, scope_major: int | None = None,
                    severity: str, title: str, message: str, f: str | None = None,
                    detail: dict | None = None, match_kinds: tuple[str, ...] | None = None) -> None:
        """Enqueue one ``alert_delivery`` per matching enabled channel (dedup-fenced), then wake the alert
        worker. Matching = the channel's scope (catchment-wide, or this Pond's name) AND its ``events``
        including any of ``match_kinds`` (default: just ``kind``). A ``recovery`` passes the originating kind
        too, so a channel subscribed to ``failure``/``freshness`` also hears when it clears — without having
        to also subscribe to ``recovery``. Wrapped so a bug in alerting can never break a Pond Run."""
        try:
            from ..alerts import AlertEvent, normalise_events

            wanted = match_kinds or (kind,)
            channels = self.db.execute(
                "SELECT id, events, scope_name, scope_major, renotify_ms FROM alert_channel WHERE enabled = 1"
            ).fetchall()
            if not channels:
                return
            enqueued = False
            for cid, events, scope_name, ch_major, renotify_ms in channels:
                # A Pond-scoped channel matches exactly its (name, major); catchment-wide (name NULL) matches all.
                if scope_name is not None and (scope_name != scope_pond or ch_major != scope_major):
                    continue
                subscribed = normalise_events(events)
                if not any(k in subscribed for k in wanted):
                    continue
                event = AlertEvent(
                    kind=kind, pond=scope_pond, title=title, message=message, severity=severity,
                    f=f, catchment=self._catchment_display(), detail=detail or {},
                )
                dedup = f"{kind}:{scope_pond or '-'}:{f or '-'}"
                # Re-notify cadence (opt-in): a channel with renotify_ms fences per TIME BUCKET, not per
                # episode — the tick's re-emission then passes the UNIQUE fence once per interval while
                # the episode persists. A recovery stays once-per-episode (nothing re-fires it).
                if renotify_ms and kind != "recovery":
                    bucket = int(_now().timestamp() * 1000 // int(renotify_ms))
                    dedup = f"{dedup}:r{bucket}"
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO alert_delivery "
                    "(channel_id, dedup_key, event_kind, pond_name, severity, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (cid, dedup, kind, scope_pond, severity, json.dumps(event.to_payload())),
                )
                enqueued = enqueued or cur.rowcount > 0
            self.db.commit()
            if enqueued:
                self._signal_alert()
        except Exception as exc:  # noqa: BLE001 — alerting must never break the engine
            print(f"[catchment] alert emit failed ({kind}): {exc}", flush=True)

    # ─── Apps (plans/apps.md) ────────────────────────────────────────────────────

    def fail_app(self, key: str, message: str) -> None:
        """An App's instance exited unexpectedly or never became ready, with its restarts spent: fail the App
        (it serves nothing until an operator Wake/Clear or a redeploy) and alert."""
        from ..engine import fail_app

        with self.lock:
            if key not in self.state.ponds or self.state.pond_states[key].is_failed:
                return
            now = _now()
            self.state = fail_app(self.state, key, now)
            m = self.meta[key]
            self._alert_failure(key, "failure", scope_pond=m["name"], scope_major=m["major"],
                                f=_iso(self.state.pond_states[key].end_f),
                                title=f"App '{m['name']}' failed", message=message)
            self._process(now)

    def app_view(self, key: str) -> dict | None:
        """What the AppSupervisor needs to run or gate an App: its config, version and Sources, and whether
        it may serve (not failed or killed). ``None`` when ``key`` isn't a deployed App."""
        with self.lock:
            m = self.meta.get(key)
            if m is None or not m.get("is_app"):
                return None
            ps = self.state.pond_states[key]
            pond = self.state.ponds[key]
            return {
                "key": key, "name": m["name"], "major": m["major"], "version": m["version"],
                "version_id": m["version_id"], "deployed_at": m["deployed_at"], "source_path": m["source_path"],
                "app": m["app"],
                "scaling": app_scaling.effective(m["app"], self._live_scale_override(key)),
                "sources": {self.meta[sp]["name"]: self.meta[sp]["major"]
                            for sp in m.get("app_sources", pond.sources) if sp in self.meta},
                "immediate_retries": pond.retry_immediately,
                # The Edge that runs it instead (plans/edge-apps.md), or None when this Catchment does.
                "edge": self.app_compute_edge(key),
                "is_failed": ps.is_failed, "is_killed": ps.is_killed,
            }

    def _live_scale_override(self, key: str) -> dict | None:
        """The App's override row with an expired hold dropped (caller holds the lock)."""
        o = self.app_scale_overrides.get(key)
        if o and o.get("hold_count") and o.get("hold_until") and o["hold_until"] <= _iso(_now()):
            o = {**o, "hold_count": None, "hold_until": None}
        return o

    def set_app_scale(self, key: str, clear: bool = False, **fields) -> dict:
        """Set (or with ``clear``, remove) the operator's overrides of an App line's scaling settings
        (plans/app-scaling.md); ``None`` leaves a field as it is. Returns the effective settings."""
        unknown = set(fields) - set(_APP_SCALE_COLUMNS)
        if unknown:
            raise ValueError(f"unknown scaling setting(s): {', '.join(sorted(unknown))}")
        with self.lock:
            m = self.meta.get(key)
            if m is None or not m.get("is_app"):
                raise KeyError(key)
            row = {c: None for c in _APP_SCALE_COLUMNS} if clear else dict(
                self.app_scale_overrides.get(key) or {c: None for c in _APP_SCALE_COLUMNS})
            row.update({k: v for k, v in fields.items() if v is not None})
            probe = app_scaling.effective(m["app"], row)
            if row.get("min_instances") is not None and row["min_instances"] > probe["instances"]:
                raise ValueError(f"min_instances ({row['min_instances']}) is more than the maximum "
                                 f"({probe['instances']})")
            if probe["instances"] > 1 and m["app"].get("state") == "local":
                raise ValueError('several instances can\'t share a private state directory: the App needs '
                                 '[app] state = "none"')
            if all(v is None for v in row.values()):
                self.db.execute("DELETE FROM app_scale WHERE pond_id = ?", (m["pond_id"],))
                self.app_scale_overrides.pop(key, None)
            else:
                cols = ", ".join(_APP_SCALE_COLUMNS)
                self.db.execute(
                    f"INSERT INTO app_scale (pond_id, {cols}) VALUES (?, {', '.join('?' * len(_APP_SCALE_COLUMNS))}) "
                    f"ON CONFLICT(pond_id) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in _APP_SCALE_COLUMNS),
                    (m["pond_id"], *(row[c] for c in _APP_SCALE_COLUMNS)))
                self.app_scale_overrides[key] = row
            self.db.commit()
            self.signal_edges()  # an Edge App's settings travel in its Edge's state (plans/edge-apps.md)
            return app_scaling.effective(m["app"], self._live_scale_override(key))

    def set_app_hold(self, key: str, count: int | None, until: str | None = None) -> None:
        """Pin an App line's instance count (``app scale --to``; plans/app-scaling.md): ``until`` an ISO time (the
        count holds, neither grown nor shrunk, until then), or ``None`` for until it is reached. ``count=None``
        releases it."""
        with self.lock:
            m = self.meta.get(key)
            if m is None or not m.get("is_app"):
                raise KeyError(key)
            row = dict(self.app_scale_overrides.get(key) or {c: None for c in _APP_SCALE_COLUMNS})
            row["hold_count"], row["hold_until"] = count, (until if count is not None else None)
            if all(v is None for v in row.values()):
                self.db.execute("DELETE FROM app_scale WHERE pond_id = ?", (m["pond_id"],))
                self.app_scale_overrides.pop(key, None)
            else:
                cols = ", ".join(_APP_SCALE_COLUMNS)
                self.db.execute(
                    f"INSERT INTO app_scale (pond_id, {cols}) VALUES (?, {', '.join('?' * len(_APP_SCALE_COLUMNS))}) "
                    f"ON CONFLICT(pond_id) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in _APP_SCALE_COLUMNS),
                    (m["pond_id"], *(row[c] for c in _APP_SCALE_COLUMNS)))
                self.app_scale_overrides[key] = row
            self.db.commit()

    def prepare_app_restart(self, key: str) -> None:
        """Before an App restarts: clear a failure or a Kill, so the fresh instance may serve."""
        with self.lock:
            ps = self.state.pond_states.get(key)
            halted = ps is not None and (ps.is_failed or ps.is_killed)
        if halted:
            self.clear(key)

    def app_keys(self) -> list[str]:
        with self.lock:
            return [k for k, m in self.meta.items() if m.get("is_app")]

    def app_major(self, name: str) -> int | None:
        """The major a bare App ``name`` resolves to: its served major (``pond promote`` moves it), else the
        highest deployed."""
        with self.lock:
            majors = self.deployed_majors(name)
            if not majors:
                return None
            # An App with Records or Media serves its live line (app_lifecycle.py), whatever else is deployed.
            live = next((r[0] for r in self.db.execute(
                "SELECT major FROM app_data WHERE name = ? AND state = 'live'", (name,)).fetchall()
                if r[0] in majors), None)
            if live is not None:
                return live
            served = self.served_major(name)
            return served if served in majors else max(majors)

    def app_freshness(self, key: str, persisted: bool = False) -> dict:
        """The App's freshness, each Source's, and when each Source's output last changed (``{"freshness": iso |
        None, "sources": {name: iso}, "changed": {name: iso}}``), which the AppSupervisor hands the App's process
        for ``pond.freshness()``. A Source's freshness moves on every Run, passes included; ``changed`` only when
        its data did, which is what an App caching what it built from a Source should watch."""
        with self.lock:
            ps = self.state.pond_states.get(key)
            if ps is None:
                return {"freshness": None, "sources": {}, "changed": {}}
            iso = lambda dt: _iso(dt) if dt != NEVER else None  # noqa: E731
            sources = [sp for sp in self.state.ponds[key].sources if sp in self.meta]
            states = self.state.pond_states
            # An instance on another machine reads the durable layer, which trails the local publish (persisted_f).
            cap = (lambda sp, f: min(f, states[sp].persisted_f)) if persisted else (lambda sp, f: f)  # noqa: E731
            return {"freshness": iso(ps.end_f),
                    "sources": {self.meta[sp]["name"]: iso(cap(sp, states[sp].end_f)) for sp in sources},
                    "changed": {self.meta[sp]["name"]: iso(cap(sp, states[sp].changed_f)) for sp in sources}}

    def app_reserve(self, key: str, slot: str | None = None) -> str:
        """An instance of the App ``key`` is about to start: set its ``[pond] memory`` aside from the budget the
        slots divide (plans/apps.md), and return DuckDB's ``memory_limit`` for its handle, which is that memory
        (at least ``_MIN_DUCKDB_GRANT``). Raises ``ValueError`` when the running Apps would then set aside more
        than ``_APP_SHARE`` of the budget. Runs in flight keep their grants; the next ones get the smaller slots."""
        with self.lock:
            declared = self._effective_memory(key)
            if declared and self.run_slots > 0:
                others = sum(b for k, b in self.app_reserved.items() if k != (slot or key))
                share = int(self.memory_budget * _APP_SHARE)
                if others + declared > share:
                    gb = lambda n: f"{n / 10**9:.1f} GB"  # noqa: E731
                    running = f", and running Apps already hold {gb(others)}" if others else ""
                    raise ValueError(f"the App's memory ({gb(declared)}) doesn't fit: Apps may set aside "
                                     f"{gb(share)}, half of this machine's memory budget{running}")
                # Under the instance's own slot when an App runs several (each sets its memory aside).
                self.app_reserved[slot or key] = declared
                self._configure_slots()
            return f"{max(declared, _MIN_DUCKDB_GRANT) // 10**6}MB"

    def _app_data_locations(self, pond: str | None = None) -> dict | None:
        """The reader's Records URL and the Media base, once an App line holds either (nothing started before).
        Data goes direct wherever it can (plans/app-scaling.md): an external PostgreSQL from anywhere, a managed one
        listening beyond this machine over verified TLS (``records_ca``: the certificate to trust), Media in an
        object store. Only what is this machine's alone, a managed PostgreSQL on loopback and Media on this disk,
        a Duck elsewhere reads through this Catchment (``"catchment"``: its Duck channel)."""
        records, media = getattr(self, "records", None), getattr(self, "media", None)
        if records is None or media is None:
            return None
        here = True
        on_this_machine = getattr(self.launcher, "on_this_machine", None)
        if pond is not None and on_this_machine is not None:
            try:
                here = on_this_machine(self.duck_config(pond))
            except Exception:  # pragma: no cover - a Run never fails for want of App data it may not read
                here = True
        out = {"records": None, "media": None}
        try:
            if records.in_use():
                # From settings: never starts PostgreSQL here.
                if here or not records.managed:
                    out["records"] = records.reader_url(start=False)
                elif _records_on_loopback(records):
                    out["records"] = "catchment"
                else:
                    out["records"] = records.reader_url(start=False, remote=True, verify=True)
                    out["records_ca"] = records.remote_ca()
            if media.in_use():
                if not media.is_local:
                    out["media"] = media.target
                else:
                    out["media"] = str(Path(self.root) / "media") if here else "catchment"
        except Exception as e:  # pragma: no cover - a Run never fails for want of App data it may not read
            _log.warning("Records and Media locations unavailable: %s", e)
        return out

    def note_app_data(self, name: str, major: int, records: bool = False, media: bool = False,
                      state: str = "live") -> None:
        """Record that the App line ``name@major`` holds Records or Media (plans/records-and-media.md): kept, with
        its state (``state`` for a line not seen before; see app_lifecycle.py), until the data is purged, whatever
        happens to the line itself."""
        with self.lock:
            before = self.db.execute("SELECT records, media FROM app_data WHERE name = ? AND major = ?",
                                     (name, int(major))).fetchone()
            if before is None or (records and not before[0]) or (media and not before[1]):
                self.data_version += 1  # the serving catalog gains the line's Records
            self.db.execute(
                "INSERT INTO app_data (name, major, records, media, state, created_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(name, major) DO UPDATE SET records = max(records, excluded.records), "
                "media = max(media, excluded.media)",
                (name, int(major), int(records), int(media), state, _now().isoformat()))
            self.db.commit()

    def app_data(self, name: str | None = None) -> list[dict]:
        """The App lines holding Records or Media, with their state, by name then major."""
        with self.lock:
            sql = "SELECT name, major, records, media, state, created_at FROM app_data"
            rows = (self.db.execute(sql + " WHERE name = ? ORDER BY major", (name,)) if name
                    else self.db.execute(sql + " ORDER BY name, major")).fetchall()
        return [{"name": r[0], "major": r[1], "records": bool(r[2]), "media": bool(r[3]), "state": r[4],
                 "created_at": r[5]} for r in rows]

    def records_reserve(self, memory: int) -> None:
        """The managed Records PostgreSQL is starting: set its memory aside as an App's is (plans/records-and-
        media.md), under the same share. Raises ``ValueError`` when it doesn't fit."""
        with self.lock:
            if self.run_slots > 0:
                others = sum(b for k, b in self.app_reserved.items() if k != _RECORDS_KEY)
                share = int(self.memory_budget * _APP_SHARE)
                if others + memory > share:
                    raise ValueError(f"Records' memory ({memory / 10**9:.1f} GB) doesn't fit: Apps and Records may "
                                     f"set aside {share / 10**9:.1f} GB, half of this machine's memory budget")
            self.app_reserved[_RECORDS_KEY] = memory
            self._configure_slots()

    def records_release(self) -> None:
        self.app_release(_RECORDS_KEY)

    def app_release(self, key: str, process: bool = True) -> None:
        """The App's instance stopped (or never started): give its memory back to the slots, and start what a
        Pond's smaller need now admits, unless the caller processes the engine itself (``process=False``)."""
        with self.lock:
            if self.app_reserved.pop(key, None) is None:
                return
            self._configure_slots()
            if process:
                self._process(_now())

    def app_sources_now(self, key: str, persisted: bool = False) -> dict[str, datetime]:
        """Each Source line's published freshness (``changed_f``) right now: what a read lease taken at this
        moment holds (plans/apps.md). A read can only resolve to that version or a newer one. Read without the
        lock: the state is replaced, never mutated in place, by the engine's functions."""
        state = self.state
        pond = state.ponds.get(key)
        if pond is None:
            return {}
        states = state.pond_states
        if persisted:  # an instance elsewhere: the version it can read is the newest in the durable layer
            return {sp: min(states[sp].changed_f, states[sp].persisted_f) for sp in pond.sources
                    if sp in states and min(states[sp].changed_f, states[sp].persisted_f) > NEVER}
        return {sp: states[sp].changed_f for sp in pond.sources if sp in states and states[sp].changed_f > NEVER}

    def app_has_taps(self, key: str) -> bool:
        """Whether the App ``key`` has a Tap (read without the lock: the Taps are replaced whole on change)."""
        return any(p == key for p, _ in list(getattr(self, "_taps", {})))

    def app_request(self, key: str) -> None:
        """A request reached the App ``key``'s process: run each of its Taps (plans/apps.md), which may send the
        App a Refresh. Free when the App has no Taps."""
        taps = [t for (p, _), t in list(getattr(self, "_taps", {}).items()) if p == key]
        for tap in taps:
            try:
                self.tap_query(tap.scope)
            except KeyError:
                pass  # removed meanwhile

    def _app_status(self, key: str) -> dict:
        m = self.meta[key]
        from ..app import base_path

        row = first_row(self.db.execute(
            "SELECT id, started_at, ready_at FROM app_instance WHERE pond_version_id = ? AND stopped_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (m["version_id"],)))
        instance = None
        if row:
            instance = {"id": row[0], "started_at": row[1], "ready_at": row[2], "active": 0, "idle_at": None}
            held = (self._live_scale_override(key) or {}).get("hold_until")  # a timed hold suspends idle stops
            idle_s = 0 if held else m["app"]["idle_timeout_s"]
            activity = self.app_activity(key, idle_s) if self.app_activity else None
            instance.update(activity or {})
        data = first_row(self.db.execute("SELECT records, media, state FROM app_data WHERE name = ? AND major = ?",
                                         (m["name"], m["major"])))
        cfg = m["app"]
        return {"path": base_path(m["name"], m["major"]) + "/", "deployed_at": m["deployed_at"],
                "idle_timeout_s": cfg["idle_timeout_s"], "instance": instance,
                # Its Records and Media (plans/records-and-media.md): declared, and the line's state once it has run.
                "records": bool(cfg.get("records")), "media": bool(cfg.get("media")),
                "data_state": data[2] if data else None,
                # What each Edge holds of it (plans/edge-storage.md).
                "edges": self.app_edges_status(key), "edge": self.edge_status(key)}

    def _app_error(self, key: str) -> str | None:
        """Why an App failed, from its last instance (survives a restart with no extra state)."""
        row = first_row(self.db.execute(
            "SELECT stop_reason, exit_code FROM app_instance WHERE pond_version_id = ? AND stopped_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1", (self.meta[key]["version_id"],)))
        if row is None:
            return None
        return app_stop_message(row[0], row[1])

    def _alert_failure(self, key: str, kind: str, *, scope_pond: str | None, scope_major: int | None,
                       f: str | None, title: str, message: str) -> None:
        """Fire a failure/contract/spout alert and remember the key so its recovery is emitted when it
        clears (in _process). ``scope_pond``/``scope_major`` are the Pond name@major a channel scopes
        against."""
        blocked = sorted(
            self.meta[k]["name"] for k, ps in self.state.pond_states.items()
            if ps.is_blocked and k in self.meta and not self.meta[k].get("is_spout") and not self.meta[k].get("is_copy")
        )
        detail = {"blocked_downstream": blocked} if blocked else {}
        self._emit_alert(kind, scope_pond=scope_pond, scope_major=scope_major, severity="error",
                         title=title, message=message, f=f, detail=detail)
        # Remember the episode (for the recovery on clear, and for _check_renotify's re-emission —
        # title/message ride along so a re-notify repeats the original alert verbatim).
        self._alerted_failures[key] = (kind, scope_pond, scope_major, f, title, message)

    def _emit_recoveries(self) -> None:
        """Emit a `recovery` for any Pond/Spout that was alerted as failed and has since cleared. Called
        from _process, so every clear path (a fresher run, wake/force/clear, redeploy) is covered once."""
        for key in list(self._alerted_failures):
            ps = self.state.pond_states.get(key)
            if ps is not None and (ps.is_failed or ps.is_killed):
                continue  # still down (or killed — a kill is intentional, not a recovery)
            kind, scope_pond, scope_major, _f, _title, _message = self._alerted_failures.pop(key)
            label = self.meta.get(key, {}).get("name", key)
            self._emit_alert(
                "recovery", scope_pond=scope_pond, scope_major=scope_major, severity="info",
                title=f"Recovered: {label}", message=f"'{label}' recovered from a {kind} failure.",
                f=_iso(ps.end_f) if ps is not None and ps.end_f != NEVER else None,
                match_kinds=("recovery", kind),  # also reaches channels that only asked for the failure kind
            )

    def _check_freshness(self, now: datetime) -> None:
        """The tick-driven freshness-SLA sweep (alongside _check_liveness). For each enabled channel with a
        ``stale_ms`` bound, alert a scoped Pond whose staleness exceeds it, and recover it when it advances."""
        channels = self.db.execute(
            "SELECT id, scope_name, scope_major, events, stale_ms FROM alert_channel "
            "WHERE enabled = 1 AND stale_ms IS NOT NULL"
        ).fetchall()
        if not channels:
            return
        self._renotify_channels = self._any_renotify()  # computed once per sweep
        for cid, scope_name, ch_major, events, stale_ms in channels:
            from ..alerts import normalise_events
            if "freshness" not in normalise_events(events):
                continue
            bound = timedelta(milliseconds=stale_ms)
            for key, ps in self.state.pond_states.items():
                m = self.meta.get(key)
                if m is None or m.get("is_spout") or m.get("is_draw") or m.get("is_copy"):
                    continue
                name, major = m["name"], m["major"]
                if scope_name is not None and (scope_name != name or ch_major != major):
                    continue
                if ps.end_f == NEVER:  # never run → nothing to be stale about yet
                    continue
                stale = (now - ps.end_f) > bound
                token = (cid, key)
                if stale:
                    first = token not in self._stale_breached
                    self._stale_breached.add(token)
                    # Emitted on the transition AND on every later tick while breached: for a channel
                    # without renotify_ms the dedup fence swallows the repeats (once per episode); with
                    # it, the bucketed key re-fires once per interval (the re-notify cadence).
                    age = int((now - ps.end_f).total_seconds())
                    if first or self._renotify_channels:
                        self._emit_alert(
                            "freshness", scope_pond=name, scope_major=major, severity="warning",
                            title=f"'{name}' is stale", f=_iso(ps.end_f),
                            message=f"'{name}' has not been fresh for {age}s (SLA {int(stale_ms / 1000)}s).",
                            detail={"stale_seconds": age},
                        )
                elif not stale and token in self._stale_breached:
                    self._stale_breached.discard(token)
                    self._emit_alert(
                        "recovery", scope_pond=name, scope_major=major, severity="info", f=_iso(ps.end_f),
                        title=f"'{name}' is fresh again",
                        message=f"'{name}' advanced back within its freshness SLA.",
                        match_kinds=("recovery", "freshness"),
                    )

    def _any_renotify(self) -> bool:
        return first_row(self.db.execute(
            "SELECT 1 FROM alert_channel WHERE enabled = 1 AND renotify_ms IS NOT NULL LIMIT 1"
        )) is not None

    def _check_renotify(self, now: datetime) -> None:
        """The tick-driven re-notify sweep (alongside _check_freshness): while a **failure episode
        persists** (the Pond is still failed), re-emit the original alert. Channels without
        ``renotify_ms`` swallow the repeat at their once-per-episode dedup fence; channels with it
        re-fire once per interval via the time-bucketed key (see _emit_alert). Freshness re-notify rides
        _check_freshness's own sweep. No-op without a renotify channel — zero cost on the default path."""
        if not self._alerted_failures or not self._any_renotify():
            return
        for key, (kind, scope_pond, scope_major, f, title, message) in list(self._alerted_failures.items()):
            ps = self.state.pond_states.get(key)
            if ps is None or not ps.is_failed or ps.is_killed:
                continue  # cleared (recovery handles it) or killed (intentional — never re-notified)
            self._emit_alert(kind, scope_pond=scope_pond, scope_major=scope_major, severity="error",
                             title=title, message=message, f=f)

    # ─── Duck events ──────────────────────────────────────────────────────────

    def on_event(self, pond: str, payload: dict) -> None:
        with self.lock:
            now = _now()
            self.last_seen[pond] = now  # any event proves the Duck is alive
            self._awaiting_first_contact.discard(pond)  # it spoke — steady-state liveness from here
            kind = payload.get("kind")
            f = payload.get("f")
            status = payload.get("status", "success")
            if kind == "resource_sample":
                # Observability only: never refuse the event (a refused event stops the Duck's ordered flush).
                res = payload.get("resources") or {}
                if f and pond in self.meta and res.get("sampled_at") and res.get("memory_bytes") is not None:
                    try:
                        self.resources.record_duck_sample(
                            self.db, pond, self._run_version_id(pond, f), f,
                            res["sampled_at"], res["memory_bytes"], res.get("cpu_percent", 0.0),
                            place=self._run_place(pond),
                        )
                        self.db.commit()
                    except Exception:
                        _log.warning("recording a resource sample of %s at %s failed", pond, f, exc_info=True)
            elif kind == "ripple":
                rname = payload["ripple"]
                eid = f"{pond}.{rname}"
                if eid in self.state.ripple_states:
                    # Trust the Duck's run freshness: stamp start_f from the event so the completion is
                    # recorded correctly even for a resumed run the Catchment didn't model the start of.
                    if f:
                        self.state.ripple_states[eid].start_f = datetime.fromisoformat(f)
                    if status == "success":
                        # changed=False on the Run-completing ripple event holds this Pond's changed_f
                        # (a pass: pond.skip() / empty delta) so downstream skips. See no-change-skip.md.
                        self.state = complete_ripple(self.state, eid, now, changed=payload.get("changed", True))
                    # A "failed" ripple event is a within-budget immediate retry: record the attempt for
                    # history; the engine keeps modelling the Ripple as in-flight (the Duck relaunched it).
                    self._record_ripple_run(
                        pond, rname, f, status,
                        started_at=payload.get("started_at"),
                        finished_at=payload.get("finished_at") or _iso(now),
                        retry=payload.get("retry", 0),
                        error=payload.get("error"), traceback=payload.get("traceback"),
                    )
                    if payload.get("lineage"):
                        self._record_lineage(pond, rname, f, payload.get("retry", 0), payload["lineage"])
                    if payload.get("flock"):
                        self._record_flock(pond, payload["flock"])
                    self._process(now)
            elif kind == "failed":
                # The Pond Run gave up at this Ripple's freshness: fail the Pond (and block downstream), unless
                # it was a Run of a version since redeployed, or it ran out of memory and gets one retry with
                # every slot (plans/memory-budget.md).
                if self._rerun_on_new_version(pond, payload, now):
                    pass
                elif not (_out_of_memory(payload.get("error")) and self._retry_for_memory(pond, payload, now)):
                    if _out_of_memory(payload.get("error")) and self._memory_gated(pond):
                        payload = {**payload, "error": f"{payload.get('error')} (it ran out of memory with every "
                                                      "memory slot on the machine to itself)"}
                    self._fail_at_ripple(pond, payload, now)
            elif kind == "released":
                self._hand_to_new_version(pond, f, now)
            elif kind == "missing_source":
                # A Ripple read a Source asset that isn't published (deleted, or not produced yet). Park the
                # Pond blocked-with-a-reason — NOT failed: no retry-budget burn, no failure alert. It
                # recovers when the Source republishes something fresher. See plans/reset.md.
                rname = payload["ripple"]
                eid = f"{pond}.{rname}"
                if eid in self.state.ripple_states:
                    if f:
                        self.state.ripple_states[eid].start_f = datetime.fromisoformat(f)
                    reason = f"{payload.get('source')}.{payload.get('table')}"
                    self.state = block_on_missing_asset(self.state, pond, reason, now)
                    msg = f"waiting for '{reason}' to be published"
                    self._fail_pond_run(pond, f, now, msg, None)  # history: the Run couldn't complete
                    self._record_ripple_run(
                        pond, rname, f, "failed",
                        started_at=payload.get("started_at"),
                        finished_at=payload.get("finished_at") or _iso(now),
                        retry=payload.get("retry", 0), error=msg,
                    )
                    self._process(now)
            elif kind == "run_completed":
                self._memory_retry.discard(pond)  # a Run succeeded: a later memory failure gets its retry again
                self.state = clear_missing_asset(self.state, pond)  # a clean read → the wait (if any) is over
                self.data_version += 1  # the Pond published new output → the serving surface changed
                self._finish_pond_run(pond, f, now, changed=payload.get("changed", True))
                self._record_duck_run_resources(pond, f, now, payload.get("resources"))
                # Freeze the published output schema as the version's contract (the substrate the
                # additive gate and min_version enforcement build on).
                if payload.get("schema"):
                    self._capture_schema(pond, payload["schema"], f)
                self._emit_openlineage(pond, f, payload.get("schema"))  # catalog emission (opt-in channels)
                self._process(now)
                self._advance_repair(pond, now)  # if this Pond was a repair step, release its children
                self._signal_egress()  # the Pond published → wake the egress worker for its Spouts
            elif kind == "spout":  # it delivered one of its Spouts (take_spout_jobs)
                self._duck_delivered(pond, payload, now)
            elif kind == "persist":
                # The Duck mirrored its local publish to the durable layer (plans/persist.md). A separate
                # log item from the Pond Run (which closed at local publish); success advances the
                # persisted_f watermark. Pure observability in phase 2 — no engine state changes.
                self._record_persist(pond, f, payload.get("status", "success"), payload.get("error"), now,
                                     started_at=payload.get("started_at"),
                                     finished_at=payload.get("finished_at"))
            elif kind == "contract_failed":
                # The Duck refused to publish: the output broke the major line's additive contract.
                # Fail the Pond at this Run (keeping last-good data) and block downstream, like any failure.
                # The Duck names the Run's last Ripple, whose success it withheld; an older Duck doesn't.
                if payload.get("ripple"):
                    self._fail_at_ripple(pond, payload, now, alert_kind="contract")
                else:
                    self._fail_whole_pond(pond, now, payload.get("error"), None, alert_kind="contract")
            elif kind == "pond_failed":
                # A Duck-level error (e.g. a failed ledger write): fail the whole Pond at its most
                # recently started Run. The Duck exits after reporting; liveness will not double-fail.
                self._fail_whole_pond(pond, now, payload.get("error"), payload.get("traceback"))

    def _memory_gated(self, pond: str) -> bool:
        return self.state.ponds[pond].pool in self.state.slot_capacity

    def _retry_for_memory(self, pond: str, payload: dict | None, now: datetime, error: str | None = None) -> bool:
        """A Run that ran out of memory (DuckDB couldn't fit something it can't spill, or the kernel killed the
        Duck) is retried once, outside the user's failure budget (it isn't a fault in the Ripple's logic), with
        every memory slot: the attempt is recorded as failed, the Pond cleared and woken, and its next Run
        waits for the machine to itself. Returns False when it doesn't apply (not gated, or this is already the
        retry), and the caller fails the Pond as usual."""
        if not self._memory_gated(pond) or pond in self._memory_retry:
            return False
        note = f"{error or (payload or {}).get('error') or 'out of memory'}; retrying with every memory slot"
        self._abandon_and_wake(pond, payload, now, note)
        self.state.pond_states[pond].slot_exclusive = True
        self._memory_retry.add(pond)
        self._process(now)
        return True

    def _rerun_on_new_version(self, pond: str, payload: dict, now: datetime) -> bool:
        """A Run of a version a redeploy has since replaced gave up (its Duck is finishing on the old code). The
        redeploy already cleared the Pond's failures, so failing it now would leave a fix deployed while the
        broken code retried with the Pond failed (attention FINDINGS 8): the attempt is recorded, and the Pond
        runs again on the new version, without failing or alerting. False for a Run of the selected version."""
        f = payload.get("f")
        meta = self.meta.get(pond)
        if not f or meta is None or self._run_version_id(pond, f) == meta["version_id"]:
            return False
        note = f"{payload.get('error') or 'failed'}; running again on version {meta['version']}"
        self._abandon_and_wake(pond, payload, now, note)
        self._process(now)
        return True

    def _hand_to_new_version(self, pond: str, f: str | None, now: datetime) -> None:
        """A replaced Duck handed back a Run no Ripple of it had started (``DuckCore.release_unstarted``): queue it
        for a Duck on the selected version, at the read positions it was dispatched with, and drop its record on
        the old version (nothing ran there). The new Duck starts once the old one has gone
        (``_replace_outdated_ducks``). Before, the old Duck worked through every Run it had taken on the old code
        (attention FINDINGS 5). A replay, or a Run the engine no longer has in flight, changes nothing."""
        meta = self.meta.get(pond)
        if not f or meta is None:
            return
        old = self._run_version_id(pond, f)
        if old == meta["version_id"]:
            return
        ps = self.state.pond_states[pond]
        at = datetime.fromisoformat(f)
        if ps.is_killed or ps.is_failed or not (ps.end_f < at <= ps.start_f):
            return
        self._dispatch_begin_run(pond, at, now)
        self.db.execute("DELETE FROM pond_run WHERE pond_version_id = ? AND f = ?", (old, f))
        self.db.commit()

    def _abandon_and_wake(self, pond: str, payload: dict | None, now: datetime, note: str) -> None:
        """Record the given-up Run (``payload``, else the Pond's Run in flight) as failed with ``note``, abandon
        it without keeping a failure or blocking anything, and wake the Pond for another Run."""
        ps = self.state.pond_states[pond]
        f = (payload or {}).get("f") or (_iso(ps.start_f) if ps.start_f > ps.end_f else None)
        if f:
            self._fail_pond_run(pond, f, now, note, (payload or {}).get("traceback"))
        if payload is not None and payload.get("ripple"):
            self._record_ripple_run(
                pond, payload["ripple"], f, "failed", started_at=payload.get("started_at"),
                finished_at=payload.get("finished_at") or _iso(now), retry=payload.get("retry", 0),
                error=note, traceback=payload.get("traceback"),
            )
        eid = f"{pond}.{(payload or {}).get('ripple')}"
        if payload is not None and eid in self.state.ripple_states:  # stop the Run where it failed...
            if f:
                self.state.ripple_states[eid].start_f = datetime.fromisoformat(f)
            self.state = fail_ripple(self.state, eid, now)
        else:
            self.state = fail_pond(self.state, pond, now)
        self.state = clear_pond(self.state, pond, now)  # ...then abandon it: no failure kept, nothing blocked
        self.state = wake_pond(self.state, pond, now)

    def _fail_at_ripple(self, pond: str, payload: dict, now: datetime, alert_kind: str = "failure") -> None:
        """A Pond Run gave up at one Ripple (``payload``: a ``failed`` or ``contract_failed`` event): fail
        the Pond at that Run, record the attempt, block downstream and alert."""
        rname = payload["ripple"]
        f = payload.get("f")
        eid = f"{pond}.{rname}"
        if eid not in self.state.ripple_states:
            return
        if f:
            self.state.ripple_states[eid].start_f = datetime.fromisoformat(f)
        self.state = fail_ripple(self.state, eid, now)
        err, tb = payload.get("error"), payload.get("traceback")
        self._fail_pond_run(pond, f, now, err, tb)  # upsert the pond_run row first (ripple_run FK)
        self._record_duck_run_resources(pond, f, now, payload.get("resources"))
        self._record_ripple_run(
            pond, rname, f, "failed",
            started_at=payload.get("started_at"),
            finished_at=payload.get("finished_at") or _iso(now),
            retry=payload.get("retry", 0),
            error=err, traceback=tb,
        )
        self._process(now)  # settle the cascade first, so the blast radius is accurate
        name = self.meta.get(pond, {}).get("name", pond)
        if alert_kind == "contract":
            title, message = f"Pond '{name}' broke its version contract", f"Pond '{name}' broke its version contract: {err}"
        else:
            title, message = f"Pond '{name}' failed", f"Ripple '{rname}' failed: {err or 'unknown error'}"
        self._alert_failure(pond, alert_kind, scope_pond=name, scope_major=self.meta.get(pond, {}).get("major"),
                            f=f, title=title, message=message)

    def resume_incomplete(self) -> None:
        """Re-dispatch Pond Runs that were in flight when the Catchment stopped, and service any
        restored demand. The Duck reconciles each run against its ledger (re-running only the
        incomplete Ripples) and replays the completions the Catchment missed. Call once at startup."""
        with self.lock:
            now = _now()
            for name, f in self._incomplete:
                self._dispatch_begin_run(name, f, now)
            self._incomplete = []
            self._process(now)

    def take_jobs(self, pond: str, version: str | None = None) -> list[dict]:
        """The Duck's queued jobs. ``version`` is the code the polling Duck runs: a Duck still on a version a
        redeploy replaced is told only to shut down, so it finishes the Runs it holds and exits, and the
        queued work waits for a Duck on the selected version (``_replace_outdated_ducks``). Before this a
        warm Duck kept running the old code for as long as a recurring Refresh kept it busy."""
        with self.lock:
            self.last_seen[pond] = _now()  # the Duck is alive — it just polled
            self._awaiting_first_contact.discard(pond)
            selected = self.meta.get(pond, {}).get("version")
            replaced = version is not None and selected is not None and version != selected
            if replaced or pond in self._outdated_ducks:
                self._outdated_ducks.add(pond)
                if hasattr(self.launcher, "release"):
                    self.launcher.release(pond)
                # ``replaced``: its code was redeployed (not just moved), so a failing Ripple gives up its Run at
                # once and the Run goes again on the new version (_rerun_on_new_version).
                return [{"kind": "shutdown", "replaced": True} if replaced else {"kind": "shutdown"}]
            jobs = self.jobs.get(pond, [])
            self.jobs[pond] = []
            if any(j.get("kind") == "begin_run" for j in jobs):
                self._departing_ducks.discard(pond)  # it has work again, so it stays (the Duck clears its shutdown)
            elif any(j.get("kind") == "shutdown" for j in jobs):
                self._departing_ducks.add(pond)
            if any(j.get("kind") == "shutdown" for j in jobs) and hasattr(self.launcher, "release"):
                # The Duck exits once idle. Forget a remote task or instance now, so a Run that arrives
                # after it has gone launches a new Duck instead of waiting on the departed one.
                self.launcher.release(pond)
            return jobs

    # ─── Pond Draws (cross-Catchment) ───────────────────────────────────────────

    def draws(self) -> list[dict]:
        """Every Pond Draw, for the poller: its key/name/major and the newest downstream demand to send to
        the upstream (None when there is none, or the upstream is down)."""
        with self.lock:
            out = []
            for key, m in self.meta.items():
                if not m.get("is_draw") or m.get("is_puddle"):  # a Puddle never asks production for anything
                    continue
                ps = self.state.pond_states[key]
                demand = [t for t in ps.demand if t > NEVER]
                # Forward the Draw's newest demand upstream carrying its epoch, so the upstream Inlet mints
                # the SAME freshness. A blocked upstream is asked for nothing.
                at = _iso(max(demand)) if demand and not ps.remote_down else None
                out.append({"key": key, "name": m["name"], "major": m["major"], "demand": at})
            return out

    def observe_remote(
        self, pond: str, remote_f: datetime | None, *, down: bool = False, version: str | None = None,
    ) -> None:
        """The poller reports an upstream Pond's freshness, reachability and deployed version for a Draw.
        Mirror them and run the cascade — a transfer starts if there is downstream demand and the upstream
        is fresher. The version keeps local ``[sources]`` pins on the Draw checked against the real release."""
        with self.lock:
            ps = self.state.pond_states.get(pond)
            if ps is None or not self.meta.get(pond, {}).get("is_draw"):
                return
            if version is not None and version != self.meta[pond]["version"]:
                self._set_draw_version(pond, version)
            if remote_f is not None:
                ps.remote_f = remote_f
            if ps.remote_down != down:
                ps.remote_down = down
                derive_blocked(self.state, pond)
            self._process(_now(), notify=False)  # poller-driven; transfers handled in this cycle

    def _set_draw_version(self, pond: str, version: str) -> None:
        """Record a Draw's upstream version on its (single) version row, in place, so its run history and
        engine state are untouched. Caller holds the lock. A version from another major line, or one that
        collides with a retired local version row of the same name, is ignored."""
        meta = self.meta[pond]
        if not _draw_version_ok(version, meta["major"]):
            return
        import sqlite3

        try:
            self.db.execute("UPDATE pond_version SET version = ? WHERE id = ?", (version, meta["version_id"]))
            self.db.commit()
        except sqlite3.IntegrityError:
            self.db.rollback()
            return
        meta["version"] = version

    def pond_observation(self, pond: str) -> dict:
        """A Pond's freshness + down-state, for the producer's ``…/wait`` long-poll (a downstream
        Catchment blocks on this until its drawn Pond advances)."""
        with self.lock:
            ps = self.state.pond_states.get(pond)
            if ps is None:
                return {"end_f": None, "down": False}
            down = ps.is_failed or ps.is_killed or ps.is_blocked
            return {"end_f": _iso(ps.end_f) if ps.end_f != NEVER else None, "down": down}

    def take_transfers(self) -> list[dict]:
        """Drain the Pond Draw transfers the poller should perform (fetch + land the parquet)."""
        with self.lock:
            out = []
            for key, f in self._pending_transfers:
                m = self.meta.get(key)
                if m is not None:
                    out.append({"key": key, "name": m["name"], "major": m["major"], "f": _iso(f)})
            self._pending_transfers = []
            return out

    def requeue_transfer(self, pond: str, f: str) -> None:
        """Put back a transfer the poller took but leaves to another of its steps (a Share Duct's pass hands a
        Catchment Duct's transfers back)."""
        with self.lock:
            item = (pond, datetime.fromisoformat(f))
            if item not in self._pending_transfers:
                self._pending_transfers.append(item)

    def complete_draw_transfer(self, pond: str, f: str) -> None:
        """The poller finished landing a Draw's parquet at freshness ``f``: complete its transfer
        ripple (advancing the Draw's freshness, which cascades to downstream Sinks)."""
        with self.lock:
            now = _now()
            eid = f"{pond}.draw"
            rs = self.state.ripple_states.get(eid)
            if rs is None:
                return
            started = _iso(rs.started_at) if rs.started_at else _iso(now)
            rs.start_f = datetime.fromisoformat(f)
            self.state = complete_ripple(self.state, eid, now)
            self._record_ripple_run(pond, "draw", f, "success", started_at=started, finished_at=_iso(now))
            self.data_version += 1  # the Draw landed new data → the serving surface changed
            self._finish_pond_run(pond, f, now)
            self._prune_draw_versions(pond)
            self._process(now, notify=False)  # poller-driven

    def _prune_draw_versions(self, pond: str) -> None:
        """A Draw has no Duck, so its landed overwrite versions and superseded Trickle tiers are trimmed
        here, once the landing has advanced its freshness: Sinks dispatched from now on read what just
        landed, and in-flight ones are covered by ``_retain_from``. Housekeeping: a failure never fails the
        transfer."""
        from pathlib import Path

        from ..dataplane import gc_tiers, prune_versions
        from .registry import landing_root, pond_data_dir

        meta = self.meta[pond]
        try:
            raw = self._retain_from(pond)
            bound = datetime.fromisoformat(raw) if raw else None
            data_dir = pond_data_dir(Path(self.root), meta["name"], meta["major"], landing_root(self.data_root))
            prune_versions(data_dir, bound)
            gc_tiers(data_dir, bound)  # superseded Trickle tiers, as a Duck's publish collects its own
        except Exception as exc:  # noqa: BLE001
            print(f"[catchment] version prune for draw {pond} skipped: {exc}", flush=True)

    def fail_draw_transfer(self, pond: str, f: str, error: str) -> None:
        """The poller could not land a Draw's parquet: fail the transfer (blocks downstream until the
        next successful poll/transfer)."""
        with self.lock:
            now = _now()
            eid = f"{pond}.draw"
            rs = self.state.ripple_states.get(eid)
            if rs is None:
                return
            started = _iso(rs.started_at) if rs.started_at else _iso(now)
            rs.start_f = datetime.fromisoformat(f)
            self.state = fail_ripple(self.state, eid, now)
            self._fail_pond_run(pond, f, now, error, None)
            self._record_ripple_run(pond, "draw", f, "failed", started_at=started,
                                    finished_at=_iso(now), error=error)
            self._process(now, notify=False)  # poller-driven

    # ─── Producer exposure (open) ───────────────────────────────────────────────

    def set_pond_open(self, pond: str) -> None:
        """Mark a Pond open (accepts demand from any source). Under single-level auth this is a no-op gate, a
        placeholder for per-Pond access."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO pond_open (pond_id) VALUES (?)", (self.meta[pond]["pond_id"],))
            self.db.commit()

    def unset_pond_open(self, pond: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM pond_open WHERE pond_id = ?", (self.meta[pond]["pond_id"],))
            self.db.commit()

    # ─── Ducts (consumer side) ───────────────────────────────────────────────────

    def create_duct(
        self, origin: str, remote_url: str, auth_headers: dict | None, upstream_id: str | None = None, *,
        kind: str = "catchment", via_url: str | None = None, request_url: str | None = None,
        request_key: str | None = None,
    ) -> None:
        """Register (or update) a conduit from an upstream Catchment. ``auth_headers`` are the request
        headers to attach when dialling it — a secret at rest (duck.db is 0600). ``upstream_id`` is the
        upstream's stable identity (for cross-mesh edge resolution + cycle cutting).

        A Share Duct (``kind="share"``, plans/shares.md) draws from a Share instead: ``remote_url`` is the
        Share's store URI, ``via_url`` an optional nearer store where this Catchment keeps a replica of it (made on
        request, shared with other readers of that store), and requests for fresher data go to ``request_url``
        with ``request_key`` (a ``${secret:}``/``${env:}`` reference), when given."""
        from ..egress import credentials
        from .shares import check_store

        if kind not in ("catchment", "share"):
            raise ValueError(f"a Duct's kind is catchment or share, not {kind!r}")
        if kind == "share":
            check_store(remote_url)
            via_url = check_store(via_url, "a via store") if (via_url or "").strip() else None
            request_url = (request_url or "").strip().rstrip("/") or None
            request_key = (request_key or "").strip() or None
            if request_key is not None and not credentials.whole_reference(request_key):
                raise ValueError("a Share Duct's key is a ${secret:NAME} or ${env:NAME} reference, never the value")
            if request_key is not None and request_url is None:
                raise ValueError("a Share Duct's key goes with --request, the address its requests go to")
        else:
            via_url = request_url = request_key = None
        with self.lock:
            self.db.execute(
                "INSERT INTO duct (origin_catchment, remote_url, auth_json, upstream_id, kind, via_url, request_url, "
                "request_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(origin_catchment) DO UPDATE SET "
                "remote_url = excluded.remote_url, auth_json = excluded.auth_json, "
                "upstream_id = excluded.upstream_id, kind = excluded.kind, via_url = excluded.via_url, "
                "request_url = excluded.request_url, request_key = excluded.request_key",
                (origin, remote_url, json.dumps(auth_headers) if auth_headers else None, upstream_id, kind,
                 via_url, request_url, request_key),
            )
            self.db.commit()
        if kind == "share":
            self.check_duct(origin)

    def destroy_duct(self, origin: str) -> bool:
        with self.lock:
            row = first_row(self.db.execute("SELECT id FROM duct WHERE origin_catchment = ?", (origin,)))
            if row is None:
                return False
            duct_id = row[0]
            for src_name, major in self.db.execute(
                "SELECT source_pond_name, major FROM duct_to_pond WHERE duct_id = ?", (duct_id,)
            ).fetchall():
                self._destroy_draw(src_name, major)
            self.db.execute("DELETE FROM duct_to_pond WHERE duct_id = ?", (duct_id,))
            self.db.execute("DELETE FROM duct WHERE id = ?", (duct_id,))
            self.db.commit()
            self.reload()
            return True

    def add_duct_pond(self, origin: str, pond_name: str, major: int, incremental: bool = False,
                      version: str | None = None) -> None:
        """Draw ``pond_name@major`` over the duct from ``origin``. ``version`` is the upstream's deployed
        version when the caller knows it, so ``[sources]`` pins are checked against it from the start; the
        poller keeps it current either way (:meth:`observe_remote`)."""
        with self.lock:
            row = first_row(self.db.execute("SELECT id FROM duct WHERE origin_catchment = ?", (origin,)))
            if row is None:
                raise KeyError(f"No duct from '{origin}' — create it first")
            self._create_draw(pond_name, major, version)  # raises ValueError on a local-Pond collision
            self.db.execute(
                "INSERT OR REPLACE INTO duct_to_pond (duct_id, source_pond_name, major, incremental) "
                "VALUES (?, ?, ?, ?)",
                (row[0], pond_name, major, int(incremental)),
            )
            self.db.commit()
            self.reload()

    def remove_duct_pond(self, origin: str, pond_name: str, major: int) -> bool:
        with self.lock:
            row = first_row(self.db.execute("SELECT id FROM duct WHERE origin_catchment = ?", (origin,)))
            if row is None:
                return False
            cur = self.db.execute(
                "DELETE FROM duct_to_pond WHERE duct_id = ? AND source_pond_name = ? AND major = ?",
                (row[0], pond_name, major),
            )
            self._destroy_draw(pond_name, major)
            self.db.commit()
            self.reload()
            return cur.rowcount > 0

    def list_ducts(self) -> list[dict]:
        """Ducts + their drawn Ponds, for the CLI/API (auth redacted)."""
        from .edges import redact_storage

        with self.lock:
            out = []
            for did, origin, url, kind, via_url, request_url in self.db.execute(
                "SELECT id, origin_catchment, remote_url, kind, via_url, request_url FROM duct "
                "ORDER BY origin_catchment"
            ).fetchall():
                members = [
                    {"pond": n, "major": mj, "incremental": bool(inc)}
                    for n, mj, inc in self.db.execute(
                        "SELECT source_pond_name, major, incremental FROM duct_to_pond "
                        "WHERE duct_id = ? ORDER BY source_pond_name, major", (did,)
                    )
                ]
                out.append({"origin": origin, "kind": kind,
                            "remote_url": redact_storage(url) if kind == "share" else url,
                            "via_url": redact_storage(via_url) if via_url else None,
                            "request_url": request_url, "ponds": members})
            return out

    def duct_targets(self) -> list[dict]:
        """Ducts with auth resolved — for the poller only (never serialised to a client)."""
        with self.lock:
            out = []
            for did, origin, url, auth_json, upstream_id, kind, via_url, request_url, request_key in self.db.execute(
                "SELECT id, origin_catchment, remote_url, auth_json, upstream_id, kind, via_url, request_url, "
                "request_key FROM duct"
            ).fetchall():
                members = []
                for n, mj in self.db.execute(
                    "SELECT source_pond_name, major FROM duct_to_pond WHERE duct_id = ?", (did,)
                ):
                    ps = self.state.pond_states.get(pond_key(n, mj))
                    rf = ps.remote_f if ps is not None else NEVER
                    members.append({
                        "name": n, "major": mj,
                        "remote_f": _iso(rf) if rf != NEVER else None,  # the poller's wait baseline
                        "remote_down": ps.remote_down if ps is not None else False,  # last-known down-state
                    })
                out.append({
                    "origin": origin, "remote_url": url, "upstream_id": upstream_id,
                    "auth": json.loads(auth_json) if auth_json else {},
                    "members": members, "kind": kind, "via_url": via_url, "request_url": request_url,
                    "request_key": request_key,
                })
            return out

    def check_duct(self, origin: str | None = None) -> bool:
        """Ask the poller to read a Share Duct's Share now (``None``: every Share Duct), rather than at its next
        idle check: what a Share delivery's notification calls (plans/shares.md). Returns whether the Duct
        exists."""
        with self.lock:
            if origin is not None and first_row(self.db.execute(
                    "SELECT 1 FROM duct WHERE origin_catchment = ?", (origin,))) is None:
                return False
            checks = getattr(self, "_duct_checks", None)
            if checks is None:
                checks = self._duct_checks = set()
            checks.add(origin)
        if self._notify_cb is not None:
            self._notify_cb()
        return True

    def take_duct_checks(self) -> set:
        """The Share Ducts asked to be read now (``None`` in the set: all of them), drained."""
        with self.lock:
            checks, self._duct_checks = getattr(self, "_duct_checks", set()), set()
            return checks

    def _create_draw(self, name: str, major: int, version: str | None = None) -> None:
        """Materialise a Pond Draw's identity rows (caller holds the lock and reloads). Real but
        synthetic: kind='inlet', is_draw=1, a single immutable pond_version + one ``"draw"`` ripple."""
        db = self.db
        db.execute("INSERT OR IGNORE INTO pond_name (name, kind) VALUES (?, 'inlet')", (name,))
        db.execute("UPDATE pond_name SET kind = 'inlet' WHERE name = ?", (name,))
        (pn_id,) = first_row(db.execute("SELECT id FROM pond_name WHERE name = ?", (name,)))

        existing = first_row(db.execute(
            "SELECT is_draw FROM pond WHERE pond_name_id = ? AND major = ?", (pn_id, major)
        ))
        if existing is not None and not existing[0]:
            raise ValueError(f"A local Pond '{name}@{major}' already exists — cannot draw it over a duct")

        existing_pv = first_row(db.execute(
            "SELECT pv.version FROM pond p JOIN pond_version pv ON pv.id = p.pond_version_id "
            "WHERE p.pond_name_id = ? AND p.major = ?", (pn_id, major),
        ))
        if existing_pv is not None:  # re-drawing an existing Draw: keep its version row (and history)
            version = existing_pv[0]
        elif not _draw_version_ok(version, major):
            version = f"{major}.0.0"  # unknown until the poller observes the upstream
        db.execute(
            "INSERT OR IGNORE INTO pond_version (pond_name_id, version, major, source_path) "
            "VALUES (?, ?, ?, ?)",
            (pn_id, version, major, f"draw://{name}@{major}"),
        )
        (pv_id,) = first_row(db.execute(
            "SELECT id FROM pond_version WHERE pond_name_id = ? AND version = ?", (pn_id, version)
        ))
        db.execute("INSERT OR IGNORE INTO ripple (pond_version_id, name) VALUES (?, 'draw')", (pv_id,))
        db.execute(
            "INSERT INTO pond (pond_name_id, major, pond_version_id, is_draw) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(pond_name_id, major) DO UPDATE SET pond_version_id = excluded.pond_version_id, "
            "is_draw = 1",
            (pn_id, major, pv_id),
        )

    def _destroy_draw(self, name: str, major: int) -> None:
        """Remove a Pond Draw's identity + state rows (caller holds the lock and reloads). Leaves the
        ``pond_name`` placeholder so a Sink that still references it keeps its source row."""
        db = self.db
        row = first_row(db.execute("SELECT id FROM pond_name WHERE name = ?", (name,)))
        if row is None:
            return
        pn_id = row[0]
        prow = first_row(db.execute(
            "SELECT id, pond_version_id, is_draw FROM pond WHERE pond_name_id = ? AND major = ?",
            (pn_id, major),
        ))
        if prow is None or not prow[2]:
            return  # not a Draw — never remove a real local Pond here
        pond_id, pv_id = prow[0], prow[1]
        db.execute("DELETE FROM ripple_run WHERE pond_version_id = ?", (pv_id,))
        db.execute("DELETE FROM pond_run WHERE pond_version_id = ?", (pv_id,))
        db.execute("DELETE FROM ripple_run_lineage WHERE pond_version_id = ?", (pv_id,))
        for tbl in ("pond_state", "pond_demand", "pond_open", "pond_refresh", "pond_tap", "pond_retry", "pond_window"):
            db.execute(f"DELETE FROM {tbl} WHERE pond_id = ?", (pond_id,))
        db.execute("DELETE FROM pond WHERE id = ?", (pond_id,))
        rids = [r[0] for r in db.execute("SELECT id FROM ripple WHERE pond_version_id = ?", (pv_id,))]
        if rids:
            marks = ",".join("?" * len(rids))
            db.execute(
                f"DELETE FROM ripple_to_ripple WHERE sink_id IN ({marks}) OR source_id IN ({marks})",
                rids * 2,
            )
        db.execute("DELETE FROM ripple WHERE pond_version_id = ?", (pv_id,))
        db.execute("DELETE FROM pond_version WHERE id = ?", (pv_id,))

    def _create_spout(self, source_name: str, source_major: int, spout: str,
                      destination: str, table: str | None, mode: str) -> str:
        """Materialise a Spout's identity rows (caller holds the lock and reloads). The egress dual of a
        Draw: kind='outlet', is_spout=1, a synthetic pond_version + one 'egress' ripple, wired to its
        source via pond_to_pond. Returns the Spout's pond key. Mirrors :meth:`_create_draw`."""
        db = self.db
        sname = f"{source_name}#{spout}"
        db.execute("INSERT OR IGNORE INTO pond_name (name, kind) VALUES (?, 'outlet')", (sname,))
        (pn_id,) = first_row(db.execute("SELECT id FROM pond_name WHERE name = ?", (sname,)))
        (src_pn_id,) = first_row(db.execute("SELECT id FROM pond_name WHERE name = ?", (source_name,)))

        version = f"{source_major}.0.0"
        db.execute(
            "INSERT OR IGNORE INTO pond_version (pond_name_id, version, major, source_path) VALUES (?, ?, ?, ?)",
            (pn_id, version, source_major, f"spout://{sname}@{source_major}"),
        )
        (pv_id,) = first_row(db.execute(
            "SELECT id FROM pond_version WHERE pond_name_id = ? AND version = ?", (pn_id, version)
        ))
        db.execute("INSERT OR IGNORE INTO ripple (pond_version_id, name) VALUES (?, 'egress')", (pv_id,))
        db.execute(
            "INSERT INTO pond (pond_name_id, major, pond_version_id, is_spout) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(pond_name_id, major) DO UPDATE SET pond_version_id = excluded.pond_version_id, "
            "is_spout = 1",
            (pn_id, source_major, pv_id),
        )
        (spout_pid,) = first_row(db.execute(
            "SELECT id FROM pond WHERE pond_name_id = ? AND major = ?", (pn_id, source_major)
        ))
        db.execute(
            "INSERT OR IGNORE INTO pond_to_pond (pond_id, source_pond_name_id, source_major, required) "
            "VALUES (?, ?, ?, 1)", (spout_pid, src_pn_id, source_major),
        )
        db.execute(
            "INSERT INTO pond_spout (pond_id, table_name, destination, mode, armed) VALUES (?, ?, ?, ?, 1) "
            "ON CONFLICT(pond_id) DO UPDATE SET table_name = excluded.table_name, "
            "destination = excluded.destination, mode = excluded.mode",
            (spout_pid, table, destination, mode),
        )
        return pond_key(sname, source_major)

    def _destroy_spout(self, spout_key: str) -> bool:
        """Remove a Spout's identity + state + history rows (caller holds the lock and reloads)."""
        db = self.db
        meta = self.meta.get(spout_key)
        if meta is None or not meta.get("is_spout"):
            return False
        pond_id, pv_id = meta["pond_id"], meta["version_id"]
        (pn_id,) = first_row(db.execute("SELECT pond_name_id FROM pond WHERE id = ?", (pond_id,)))
        db.execute("DELETE FROM ripple_run WHERE pond_version_id = ?", (pv_id,))
        db.execute("DELETE FROM pond_run WHERE pond_version_id = ?", (pv_id,))
        db.execute("DELETE FROM ripple_run_lineage WHERE pond_version_id = ?", (pv_id,))
        for tbl in ("pond_state", "pond_demand", "pond_open", "pond_refresh", "pond_tap", "pond_retry",
                    "pond_window", "pond_spout", "pond_duck", "pond_to_pond"):
            db.execute(f"DELETE FROM {tbl} WHERE pond_id = ?", (pond_id,))
        db.execute("DELETE FROM pond WHERE id = ?", (pond_id,))
        db.execute("DELETE FROM ripple WHERE pond_version_id = ?", (pv_id,))
        db.execute("DELETE FROM pond_version WHERE id = ?", (pv_id,))
        db.execute("DELETE FROM pond_name WHERE id = ? AND NOT EXISTS "
                   "(SELECT 1 FROM pond_version WHERE pond_name_id = ?)", (pn_id, pn_id))
        return True

    # ─── Scheduling ───────────────────────────────────────────────────────────

    def next_wake(self) -> datetime | None:
        with self.lock:
            return next_wake(_now(), self.state)

    def scheduler_tick(self) -> None:
        with self.lock:
            now = _now()
            self._replace_outdated_ducks(now)  # before liveness, so a handed-off Pond isn't judged Duck-less
            self._replace_departed_ducks(now)  # likewise for a Run that arrived as its Duck was shutting down
            self._check_liveness(now)
            if self._duck_deliveries:
                self._check_duck_deliveries(now)
            self._tick_share_requests(now)
            self._tick_process(now)
            self._check_freshness(now)
            self._check_renotify(now)
            self._check_disk_pressure(now)
            self._flush_tap_counters()
        stop_idle = getattr(self.launcher, "stop_idle_pools", None)
        if stop_idle is not None:  # outside the lock: stopping a remote machine is a provider call
            stop_idle()

    # Registry eviction under disk pressure (plans/persist.md phase 6). Registries (and, once mirrored,
    # local publishes) are reconstructible caches — under pressure the Catchment Pool sheds idle Ponds'
    # hot state, LRU, and they rehydrate on next demand. Free-space floor: DUCKSTRING_MIN_FREE_BYTES
    # (default 1 GiB; 0 disables). Checked cheaply every tick (one statvfs); the eviction scan runs only
    # below the floor.
    _EVICT_CHECK_EVERY = timedelta(seconds=30)

    def _min_free_bytes(self) -> int:
        try:
            return int(os.environ.get("DUCKSTRING_MIN_FREE_BYTES", str(1 << 30)))
        except ValueError:
            return 1 << 30

    def _check_disk_pressure(self, now: datetime) -> None:
        floor = self._min_free_bytes()
        if floor <= 0 or not self.launcher.manages_processes:
            return
        last = getattr(self, "_last_evict_check", None)
        if last is not None and (now - last) < self._EVICT_CHECK_EVERY:
            return
        self._last_evict_check = now
        try:
            st = os.statvfs(str(self.root))
            free = st.f_bavail * st.f_frsize
        except Exception:
            return
        if free >= floor:
            return
        self._evict_idle_registries(now, floor - free)

    def _evict_idle_registries(self, now: datetime, needed: int) -> None:
        """Shed idle Ponds' reconstructible hot state, LRU by last completion, until ``needed`` bytes are
        reclaimed or candidates run out. Two safety-tiered forms per Pond:

        - the **registry** (registry.duckdb) — evictable whenever the Pond's published content survives
          somewhere it can rehydrate from (the local publish, or the durable plane);
        - the **local publish** too — ONLY when the durable plane holds everything (``persisted_f >=
          changed_f``): reads then resolve to the plane and rehydration comes from it. Never evicted
          when un-mirrored content exists — eviction must never lose data.

        Only idle, demand-free, non-running Ponds qualify (their Duck is terminated first). Draws/Spouts
        hold no registry."""
        import shutil
        from pathlib import Path as _Path

        from ..trickle_io import load_sidecar
        from .registry import pond_data_dir, pond_registry_path, readable_root

        root = _Path(self.root)
        candidates = []
        for key, pond in self.state.ponds.items():
            if pond.is_draw or pond.is_spout or pond.is_app or self.meta.get(key, {}).get("is_copy"):
                continue
            ps = self.state.pond_states[key]
            if ps.start_f > ps.end_f or ps.demand or key in self.jobs and self.jobs[key]:
                continue  # running or demanded — never evict live work
            if self.launcher.is_running(key):
                continue  # warm Duck (a recurring Refresh keeps it) — reaping is the reaper's job, not ours
            meta = self.meta[key]
            reg = pond_registry_path(root, meta["name"], meta["major"])
            if not reg.exists():
                continue  # nothing to shed
            local_dir = pond_data_dir(root, meta["name"], meta["major"], None)
            try:
                local_f = _plane_freshness(load_sidecar(local_dir))
            except Exception:
                local_f = None
            claimed = _iso(ps.changed_f) if ps.changed_f != NEVER else None
            # The local publish is shed only where reads can fall through to the durable plane, which DuckDB
            # can't do for a Volume reached through the Files API.
            mirrored = pond.async_persist and claimed is not None and _iso(ps.persisted_f) >= claimed \
                and readable_root(self.data_root)
            backed_local = claimed is None or (local_f is not None and local_f >= claimed)
            if not (backed_local or mirrored):
                continue  # the registry is the only copy of something — never evict
            last_done = ps.completion_times[-1] if ps.completion_times else NEVER
            candidates.append((last_done, key, reg, local_dir, mirrored))
        candidates.sort()  # LRU: oldest completion first
        reclaimed = 0
        for _, key, reg, local_dir, mirrored in candidates:
            if reclaimed >= needed:
                break
            self.launcher.terminate(key, wait=True)
            size = 0
            for p in (reg, reg.with_name(reg.name + ".wal"), reg.with_name(reg.name + ".shm")):
                try:
                    size += p.stat().st_size
                    p.unlink()
                except OSError:
                    pass
            if mirrored:  # tier 2: the plane holds everything — the local publish is shed too
                try:
                    size += sum(f.stat().st_size for f in local_dir.root.rglob("*") if f.is_file())
                    shutil.rmtree(local_dir.root, ignore_errors=True)
                except OSError:
                    pass
            reclaimed += size
            print(f"[driver] disk pressure: evicted {key}'s hot state "
                  f"({size / 1e6:.0f} MB; {'registry+publish' if mirrored else 'registry'}) — "
                  f"rehydrates on next demand", flush=True)

    def _silence_window(self, pond: str) -> timedelta:
        """How long this Pond's Duck may be silent before it counts as dead. Once it has spoken, the
        steady-state window; before that, the provider's startup grace — booting an EC2 instance is
        minutes, and judging it by the steady-state 60 s failed every cold EC2 pool's first run."""
        if pond not in self._awaiting_first_contact:
            return _DUCK_DEAD_AFTER
        provider = "catchment"
        try:
            duck = self.duck_config(pond)
            if duck.get("remote"):
                provider = (duck.get("pool") or {}).get("provider") or self._default_backend()
        except Exception:
            pass
        return max(_STARTUP_GRACE.get(provider, _DUCK_DEAD_AFTER), _DUCK_DEAD_AFTER)

    def _replace_outdated_ducks(self, now: datetime) -> None:
        """Spawn a Duck on the selected version for each Pond whose outdated Duck has exited, if work is
        queued for it (otherwise the next dispatch spawns one as usual)."""
        for pond in list(self._outdated_ducks):
            if pond not in self.meta:
                self._outdated_ducks.discard(pond)
                continue
            if self.launcher.is_running(pond):
                continue
            self._outdated_ducks.discard(pond)
            if any(j.get("kind") == "begin_run" for j in self.jobs.get(pond, [])):
                meta = self.meta[pond]
                self.launcher.ensure(pond, meta["version"], meta["source_path"], duck=self.duck_config(pond))
                self.last_seen[pond] = now
                self._awaiting_first_contact.add(pond)

    def _replace_departed_ducks(self, now: datetime) -> None:
        """Spawn a fresh Duck for each Pond whose departing Duck (one that collected an idle shutdown) exited with
        a Run still queued for it. Before this the Run waited for a Duck that never polled again, and the
        liveness check failed it as a dead Duck (found by the TPC-DS benchmark, 2026-10-25)."""
        for pond in list(self._departing_ducks):
            if pond not in self.meta:
                self._departing_ducks.discard(pond)
                continue
            if self.launcher.is_running(pond):
                continue
            self._departing_ducks.discard(pond)
            if any(j.get("kind") == "begin_run" for j in self.jobs.get(pond, [])):
                meta = self.meta[pond]
                self.launcher.terminate(pond)  # drop the exited process's record so ensure() spawns
                self.launcher.ensure(pond, meta["version"], meta["source_path"], duck=self.duck_config(pond))
                self.last_seen[pond] = now
                self._awaiting_first_contact.add(pond)

    def _rerun_preempted(self, pond: str, now: datetime) -> bool:
        """The Duck's machine was preempted (lean-catchment part 6: a Spot or preemptible VM the provider took
        back, as its launcher's ``preempted`` says): not a failure. Every Run it held goes again at its recorded read
        positions, as after a Catchment restart, spending no retry budget. After ``_PREEMPTION_LIMIT`` in a row for
        one Run it fails as a lost Duck would, so a provider that keeps taking the machine can't stall the Pond for
        good. False when the launcher says nothing of preemption."""
        preempted = getattr(self.launcher, "preempted", None)
        try:
            if preempted is None or not preempted(pond):
                return False
        except Exception:
            _log.warning("asking whether %s's machine was preempted", pond, exc_info=True)
            return False
        meta = self.meta[pond]
        rows = self.db.execute(
            "SELECT pr.f FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
            "JOIN pond p ON p.pond_name_id = pv.pond_name_id AND p.major = pv.major "
            "WHERE p.id = ? AND pr.status = 'running' ORDER BY pr.f", (meta["pond_id"],)).fetchall()
        runs = [f for (f,) in rows]
        if not runs:
            return False
        count = self._preemptions.get((pond, runs[-1]), 0) + 1
        if count > _PREEMPTION_LIMIT:
            return False
        self._preemptions[(pond, runs[-1])] = count
        _log.warning("%s: its Duck's machine was preempted; running %d Run(s) again (preemption %d of this Run)",
                     pond, len(runs), count)
        self.launcher.terminate(pond)  # forget the machine, so the dispatch starts another
        for f in runs:
            self._dispatch_begin_run(pond, datetime.fromisoformat(f), now)
        return True

    def _check_liveness(self, now: datetime) -> None:
        """Fail any Pond whose Duck has died (process gone) or fallen silent (no contact) while a Run
        is in flight, attributing it to that Run (``start_f``). Only for launchers that own real Duck
        processes — the NoopLauncher (tests) has nothing to watch."""
        if not self.launcher.manages_processes:
            return
        for pond in list(self.state.ponds):
            p = self.state.ponds[pond]
            if p.is_draw or p.is_spout or p.is_app or self.meta.get(pond, {}).get("is_copy"):  # no Duck
                continue
            ps = self.state.pond_states[pond]
            if ps.is_blocked or ps.is_killed:  # killed Ponds are intentionally down — don't re-fail
                continue
            # In flight, and fresher than any recorded failure — so a retry-on-change Run draws a fresh
            # liveness check, but an already-failed Run is not re-failed.
            if not (ps.start_f > ps.end_f and ps.start_f > ps.failed_f):
                continue
            last = self.last_seen.get(pond)
            dead = not self.launcher.is_running(pond)
            silent = last is not None and (now - last) > self._silence_window(pond)
            if (dead or silent) and self._rerun_preempted(pond, now):
                continue
            if dead:
                # Prefer the launcher's specific spawn-failure reason (e.g. a remote pool missing its
                # image/AMI/IAM) over the generic crash message, so the operator sees the real cause.
                reason = getattr(self.launcher, "launch_error", lambda _k: None)(pond)
                code = getattr(self.launcher, "exit_code", lambda _k: None)(pond)
                self.launcher.terminate(pond)  # clear any dead record so a retry re-spawns
                if code == -9 and not reason:  # SIGKILL: on Linux, almost always the kernel reclaiming memory
                    killed = "The Duck was killed (SIGKILL), most likely by the kernel for memory"
                    if self._retry_for_memory(pond, None, now, error=killed):
                        continue
                    reason = (f"{killed}. The Run needs more memory than this machine gives it: hold less in "
                              "Python, or run the Pond on a larger machine (duckstring duck set).")
                self._fail_whole_pond(pond, now, reason or "Duck process is not running (it crashed or exited)")
            elif silent:
                # A remote Duck that launched but never (or no longer) dials back: ask its backend what the
                # provider knows (e.g. ECS stoppedReason) — the single most opaque failure otherwise.
                detail = getattr(self.launcher, "diagnose", lambda _k: None)(pond)
                # Tear the Duck down BEFORE failing: _fail_whole_pond's cascade may re-dispatch a
                # retry-on-change Run, and a stale task/instance record would make the backend's ensure()
                # a silent no-op — the Pond then wedges failing this same way forever.
                self.launcher.terminate(pond)
                msg = "Lost contact with the Duck (no events received)"
                self._fail_whole_pond(pond, now, f"{msg}: {detail}" if detail else msg)

    # ─── Core processing ──────────────────────────────────────────────────────

    def _tick_process(self, now: datetime) -> None:
        self.state = tick(now, self.state)
        self._process(now)

    def _process(self, now: datetime, notify: bool = True) -> None:
        # Pause the engine while a data-plane migration copies/adopts — Ducks are quiesced and the old
        # plane must not receive new writes (that a spawned run would produce) before the re-point.
        if self.migration is not None and self.migration.get("status") in ("copying", "adopting"):
            return
        self.state, _started = sentinel(now, self.state)
        for _ in range(16):
            for cmd in drain_begin_runs(self.state):
                self._dispatch_begin_run(cmd.pond_id, cmd.f, now, force=cmd.force, rebuild=cmd.rebuild,
                                         sources_changed=cmd.sources_changed)
            for pid, f in drain_passes(self.state):
                self._record_pass(pid, f, now)
            # A Puddle's Run completes at once; what it lets start, starts in this pass.
            if not self._complete_puddle_runs(now):
                break
            self.state, _started = sentinel(now, self.state)
        self._persist_state()
        self._reap_idle()
        self._emit_recoveries()  # any alerted failure that has cleared → one `recovery` notification
        self.state_version += 1  # state moved → release any /api/status long-poll
        # Wake the poller so a Draw forwards new demand to its upstream at once. The poller's own
        # observe/transfer paths pass notify=False (they're handled in-cycle) to avoid a busy loop.
        if notify and self._notify_cb is not None:
            self._notify_cb()

    def _dispatch_begin_run(
        self, pond: str, f: datetime, now: datetime, force: bool = False, rebuild: bool = False,
        sources_changed: bool = True,
    ) -> None:
        meta = self.meta[pond]
        if meta.get("is_puddle"):  # moves no data: completed in this _process (catchment/puddles.py)
            self._queue_puddle_run(pond, f, now)
            return
        # A Pond Draw is not run by a Duck: record the Run as running and hand the parquet transfer to
        # the poller (it fetches out-of-lock, then reports completion via complete_draw_transfer).
        if meta.get("is_draw"):
            self.db.execute(
                "INSERT OR IGNORE INTO pond_run (pond_version_id, f, started_at, status) "
                "VALUES (?, ?, ?, 'running')",
                (meta["version_id"], _iso(f), _iso(now)),
            )
            self.db.commit()
            if (pond, f) not in self._pending_transfers:
                self._pending_transfers.append((pond, f))
            return
        # A Spout is the egress dual: not run by a Duck either — record the Run and hand the delivery to
        # the egress worker (it reads the source + writes out-of-lock, then reports via complete/fail).
        if meta.get("is_spout"):
            # Pinned like any Sink run: the worker reads the source's overwrite tables at this version, and
            # the source keeps it until the delivery is done.
            self.db.execute(
                "INSERT OR IGNORE INTO pond_run (pond_version_id, f, started_at, status, read_positions) "
                "VALUES (?, ?, ?, 'running', ?)",
                (meta["version_id"], _iso(f), _iso(now), json.dumps(self._source_published_f(pond))),
            )
            self.db.commit()
            if (pond, f) not in self._pending_egress:
                self._pending_egress.append((pond, f))
            self._signal_egress()
            return
        if meta.get("is_copy"):  # an Edge copy of a Source: the egress worker delivers it, as a Spout
            self.db.execute(
                "INSERT OR IGNORE INTO pond_run (pond_version_id, f, started_at, status, read_positions) "
                "VALUES (?, ?, ?, 'running', ?)",
                (meta["version_id"], _iso(f), _iso(now), json.dumps(self._source_published_f(pond))),
            )
            self.db.commit()
            if (pond, f) not in self._pending_copies:
                self._pending_copies.append((pond, f))
            self._signal_egress()
            return
        duck_cfg = self.duck_config(pond)
        placed_elsewhere = getattr(self.launcher, "placed_elsewhere", None)
        if placed_elsewhere is not None and placed_elsewhere(pond, duck_cfg):
            # The Pond's compute changed while its Duck is alive: that Duck may already hold a Run, and replacing
            # it now killed it with that Run taken, so the new Duck waited for a job that never came (the Run
            # showed running for good; found on Azure, 2026-11-07). Hand over as for a redeploy instead.
            self._outdated_ducks.add(pond)
        elif pond not in self._outdated_ducks:  # an outdated Duck's replacement starts once it has gone
            self.launcher.ensure(pond, meta["version"], meta["source_path"], duck=duck_cfg)
        self.last_seen[pond] = now  # grace clock: a freshly (re)spawned Duck isn't immediately stale
        self._awaiting_first_contact.add(pond)  # until it speaks, judge it by the spawn grace (see below)
        self._idle_since.pop(pond, None)  # it's running again — reset its reap grace clock
        # Cancel any not-yet-collected shutdown: this Pond is running again, so the Duck must not exit.
        self.jobs[pond] = [j for j in self.jobs.get(pond, []) if j.get("kind") != "shutdown"]
        # Each Source's read position for this Run: what it had published (its changed_f) now. A re-dispatch of
        # a Run already in flight (a Catchment restart) re-sends the positions it started with; a Force restarts
        # the Run on fresh ones (plans/source-read-positions.md).
        positions = None if force else self._run_positions(pond, _iso(f))
        if positions is None:
            positions = self._source_published_f(pond)
        self._enqueue_job(pond, {
            "kind": "begin_run", "f": _iso(f), "force": force, "rebuild": rebuild,
            "sources_changed": sources_changed,  # backs pond.sources_changed() (for always_run gating)
            "immediate_retries": self.state.ponds[pond].retry_immediately,  # live budget, per Run
            # The prior completed run's freshness (the pond's end_f *before* this run advances it),
            # carried to the Ripples as pond.previous_f. A Rebuild reads its Sources in full, so NEVER.
            "previous_f": _iso(NEVER) if rebuild else _iso(self.state.pond_states[pond].end_f),
            # The major line's additive schema contract this Run must keep (vetted by the Duck before
            # publishing); None for a first run or a deliberate rollback (governed by min_version).
            "contract": self._contract_for(pond),
            # Whether this line publishes an integer SUM as BIGINT (lines first deployed from 0.9 on) or DOUBLE.
            "exact_ints": self.meta[pond].get("exact_ints", False),
            # Each Source's read position ({name: iso}): what it had published when this Run started. Every
            # read of a Source is at it (an overwrite table's version, a Trickle's rows), and it is the bar a
            # LOCAL publish must meet to be read rather than a stale leftover of a Source that moved to a remote
            # Pool (registry.resolve_data_dir).
            "read_positions": positions,
            # Where the previous completed Run read each Source up to: a Source's changes are read from there.
            # None (a Rebuild, a first Run, Runs recorded before read positions): from previous_f.
            "previous_positions": None if rebuild else self._previous_positions(pond, f),
            # How far back this line's own superseded overwrite versions must be kept (prune_versions).
            "retain_from": self._retain_from(pond),
            # The Pond's Flock settings and its engine's credentials, for this run (flock.job_settings).
            # On the job rather than the Duck's environment, so every launcher's Ducks get them.
            "flock": flock_job_settings(duck_cfg, secret=secret_value),
            # The secrets the Pond declares ([pond] secrets), set in the Duck's environment for its Ripples.
            # Resolved per Run, so a rotated secret reaches the next one. Never logged or persisted.
            "secrets": self.pond_secrets(pond),
            # How long the Duck waits, idle, without hearing from this Catchment before it exits. Sent
            # here because a cloud Duck doesn't inherit the Catchment's environment.
            "orphan_minutes": os.environ.get("DUCKSTRING_DUCK_ORPHAN_MINUTES"),
            # DuckDB's memory limit for this Duck's slots (applied when it goes from idle to busy) and the
            # floor it drops to when it has nothing in flight (plans/memory-budget.md). None: not gated.
            "memory_limit": self._memory_grant(pond),
            "idle_memory": self.idle_memory if self._memory_grant(pond) else None,
            # The live Puddles this line reads ({name: {major, queries, kinds}}): read on the Catchment they live on
            # through this Catchment's Duck channel, at their read positions (catchment/puddles.py).
            "puddles": self.live_puddles_of(pond),
            # Where this Catchment keeps Apps' Records and Media, for pond.read_records and pond.media
            # (plans/records-and-media.md).
            "app_data": self._app_data_locations(pond),
        })
        # Write started_at as tz-aware ISO (UTC) to match finished_at; the SQLite `datetime('now')`
        # default is naive and would be misread as local time by the UI. A Force re-opens the Run.
        self.db.execute(
            "INSERT OR REPLACE INTO pond_run (pond_version_id, f, started_at, status, read_positions) "
            "VALUES (?, ?, ?, 'running', ?)"
            if force else
            "INSERT OR IGNORE INTO pond_run (pond_version_id, f, started_at, status, read_positions) "
            "VALUES (?, ?, ?, 'running', ?)",
            (meta["version_id"], _iso(f), _iso(now), json.dumps(positions)),
        )
        self.db.commit()

    def _reap_idle(self) -> None:
        # A Duck stops once its Pond has been idle for the grace, recurring Refreshes or not (lean-catchment part
        # 1, 2026-12-09): before, any recurring Refresh anywhere kept every Duck, and the machines under remote
        # ones, running all day. A Pond refreshed more often than the grace keeps its Duck, since the clock starts
        # again with each Run; a Pool keeps its machine warm for its idle timeout.
        now = _now()
        for name in self.state.ponds:
            ps = self.state.pond_states[name]
            busy = any(
                self.state.ripple_states[rid].is_running
                for rid in self.state.ripples
                if self.state.ripples[rid].pond_id == name
            )
            idle = (not busy and not ps.demand and not self.jobs.get(name)
                    and self.launcher.is_running(name)
                    and not any(d["source"] == name for d in self._duck_deliveries.values()))
            if not idle:
                self._idle_since.pop(name, None)
                continue
            # Reap only after the Pond has been continuously idle for the grace period — so a Pond
            # that re-runs on any sub-grace cadence keeps its Duck and never hits the reap/respawn race.
            since = self._idle_since.setdefault(name, now)
            if now - since >= _REAP_GRACE:
                # Idle: the Duck trims the overwrite versions no Sink still reads before it exits.
                self._enqueue_job(name, {"kind": "shutdown", "retain_from": self._retain_from(name)})
                self._idle_since.pop(name, None)
        self._stop_idle_under_pressure(now)

    def _stop_idle_under_pressure(self, now: datetime) -> None:
        """Stop idle Ducks on the Catchment's machine, longest idle first, while the Runs in flight and the idle
        Ducks would pass the machine's memory (see ``_IDLE_DUCK_BYTES``). Only with slots on: without them every
        Duck may take DuckDB's default share and nothing here would be a fair account."""
        if self.run_slots <= 0 or "catchment" not in self.state.slot_capacity:
            return
        for name, at in list(self._pressure_stopped.items()):
            if now - at >= _PRESSURE_STOP_AGAIN or name not in self.state.ponds:
                self._pressure_stopped.pop(name, None)
        slot = self._slot_bytes()
        held = 0
        idle: list[tuple[datetime, str]] = []
        for name, pond in self.state.ponds.items():
            if pond.pool != "catchment" or pond.is_draw or pond.is_spout or pond.is_app:
                continue
            ps = self.state.pond_states[name]
            if ps.slots:
                held += int(ps.slots * slot) + _DUCK_PROCESS_BYTES
            elif name in self._idle_since and name not in self._pressure_stopped:
                idle.append((self._idle_since[name], name))
        held += sum(self.app_reserved.values())
        limit = self.physical_memory - min(10**9, self.physical_memory // 8)
        held += _IDLE_DUCK_BYTES * len(idle)
        for _, name in sorted(idle):
            if held <= limit:
                break
            self._enqueue_job(name, {"kind": "shutdown", "retain_from": self._retain_from(name)})
            self._idle_since.pop(name, None)
            self._pressure_stopped[name] = now
            held -= _IDLE_DUCK_BYTES

    # ─── History + persistence ────────────────────────────────────────────────

    def _run_version_id(self, pond: str, f: str | None) -> int:
        """The ``pond_version`` the Run at ``f`` belongs to: the one its ``pond_run`` row was started under,
        else the selected version. A redeploy re-points the line at the new version while a Duck may still be
        finishing a Run of the old one. Recording that Run's events against the new version broke
        ``ripple_run``'s foreign key to ``pond_run``; the Duck then replayed the rejected event forever, and
        everything it reported after it queued behind, so the Pond showed as running for good."""
        meta = self.meta[pond]
        if f is None:
            return meta["version_id"]
        row = first_row(self.db.execute(
            "SELECT pr.pond_version_id FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
            "JOIN pond p ON p.pond_name_id = pv.pond_name_id AND p.major = pv.major "
            "WHERE p.id = ? AND pr.f = ? ORDER BY pr.pond_version_id = ? DESC, pr.pond_version_id DESC LIMIT 1",
            (meta["pond_id"], f, meta["version_id"]),
        ))
        return row[0] if row else meta["version_id"]

    def _record_ripple_run(
        self, pond: str, rname: str, f: str, status: str, started_at: str | None, finished_at: str,
        retry: int = 0, error: str | None = None, traceback: str | None = None,
    ) -> None:
        meta = self.meta[pond]
        vid = self._run_version_id(pond, f)
        if vid == meta["version_id"]:
            rid = meta["ripple_ids"].get(rname)
        else:
            row = first_row(self.db.execute("SELECT id FROM ripple WHERE pond_version_id = ? AND name = ?", (vid, rname)))
            rid = row[0] if row else None
        if rid is None:
            return
        # Keyed on (pond_version, f, ripple, retry): each attempt is its own row — the retry trace.
        self.db.execute(
            "INSERT OR REPLACE INTO ripple_run "
            "(pond_version_id, f, ripple_id, retry, started_at, finished_at, status, error, traceback) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (vid, f, rid, retry, started_at, finished_at, status, error, traceback),
        )
        self.db.commit()

    def _finish_pond_run(self, pond: str, f: str, now: datetime, changed: bool = True) -> None:
        self.db.execute(
            "UPDATE pond_run SET finished_at = ?, status = 'success', changed = ? "
            "WHERE pond_version_id = ? AND f = ?",
            (_iso(now), int(changed), self._run_version_id(pond, f), f),
        )
        self.db.commit()
        self._close_abandoned_runs(pond, f, now)

    def _close_abandoned_runs(self, pond: str, through_f: str, now: datetime) -> None:
        """Close any OLDER ``running`` row for this line as ``superseded`` by the Run at ``through_f``, which just
        succeeded: the Pond has demonstrably moved past them, and that Run's publish covers their work. Usually
        a Run another overtook: Ripples keep demand as a set, so one that hadn't started Run f2 when f3 arrived
        runs once, at f3, and f2 never completes. Not a failure (a Run that failed was closed as one when it
        did), so it isn't counted or reported as one (attention FINDINGS 15; before, these rows were ``failed``).

        The invariant: a Pond that is not in flight has no running rows. A row is only closed by the Duck
        reporting *that* Run, so any path where the Pond advances without a report (an operator clear over
        an in-flight Run, a Duck that vanished before its report landed, a replaced spawn) strands one at
        ``running`` forever — liveness will not touch it, because the Pond is no longer in flight. It then
        sits in the history looking like work still in progress, which is what made a live box look like
        it had a stuck Run three separate times.

        Deliberately reconciliation rather than a fix at each call site: it holds for paths not yet
        enumerated, which is the useful property when the exact sequence has resisted reproduction."""
        # Every version of the line: a Run a redeploy overtook is still this Pond's Run.
        cur = self.db.execute(
            "UPDATE pond_run SET finished_at = ?, status = 'superseded', superseded_by = ? "
            "WHERE status = 'running' AND f < ? AND pond_version_id IN ("
            "SELECT pv.id FROM pond_version pv JOIN pond p ON p.pond_name_id = pv.pond_name_id "
            "AND p.major = pv.major WHERE p.id = ?)",
            (_iso(now), through_f, through_f, self.meta[pond]["pond_id"]),
        )
        if cur.rowcount:
            self.db.commit()

    def _record_persist(self, pond: str, f: str | None, status: str, error: str | None, now: datetime,
                        started_at: str | None = None, finished_at: str | None = None) -> None:
        """Record a Duck's persist report (plans/persist.md): upsert the ``pond_persist`` log row and, on
        success, advance the ``persisted_f`` watermark (monotonic — a replayed/stale report never regresses
        it) in the DB **and the engine** — cross-Pool Sinks gate on it (``source_visible_f``), so the
        advance is a demand-relevant event and the cascade is driven (``_process``). Idempotent on
        ``(pond, f)`` so event replay after a reconnect is safe."""
        if not f:
            return
        meta = self.meta.get(pond)
        if meta is None:
            return
        self.db.execute(
            "INSERT OR REPLACE INTO pond_persist (pond_id, f, status, error, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (meta["pond_id"], f, status, error, started_at, finished_at or _iso(now)),
        )
        if status == "success":
            prev = self.persisted.get(pond)
            if prev is None or f > prev:  # ISO-8601 UTC sorts lexically
                self.persisted[pond] = f
                self.db.execute("UPDATE pond_state SET persisted_f = ? WHERE pond_id = ?",
                                (f, meta["pond_id"]))
            if pond in self.state.pond_states:
                record_persist(self.state, pond, datetime.fromisoformat(f))
            # The durable plane just gained this line's output — the readable surface changed: refresh
            # the status-poll caches (a Pool-run Pond's has_tables flips HERE, not at run completion,
            # because the Catchment reads it from the plane) and the warm serving connections.
            self.data_version += 1
        self.db.commit()
        if status == "success":
            self._process(now)  # a cross-Pool Sink waiting on this Source's mirror may now be runnable

    def _record_pass(self, pond: str, f: datetime, now: datetime) -> None:
        """An engine-synthesised pass (no Duck): record an instant, successful no-change pond_run so the
        history is honest and reload's run counts stay correct (see plans/no-change-skip.md). Every Run of an
        App is one, so its rows are the App's freshness history: when it took on its Sources' data, and how old."""
        meta = self.meta[pond]
        fi = _iso(f)
        # A pass reads nothing, so the next Run goes on from where the Run before it read up to.
        previous = self._previous_positions(pond, f)
        self.db.execute(
            "INSERT OR IGNORE INTO pond_run (pond_version_id, f, started_at, finished_at, status, changed, "
            "read_positions) VALUES (?, ?, ?, ?, 'success', 0, ?)",
            (meta["version_id"], fi, _iso(now), _iso(now), json.dumps(previous) if previous is not None else None),
        )
        self.db.commit()

    # ─── Version contract (schema) ───────────────────────────────────────────────

    def shared_secrets(self) -> list[str]:
        """The secrets every Pond and App gets as if it had declared them (the ``shared_secrets`` setting)."""
        if self._shared_secrets is None:
            from .cloud import get_setting

            with self.lock:
                raw = get_setting(self.db, SHARED_SECRETS_KEY)
            self._shared_secrets = json.loads(raw) if raw else []
        return list(self._shared_secrets)

    def set_shared_secrets(self, names: list[str]) -> list[str]:
        """Name the secrets every Pond and App gets, without declaring them in ``[pond] secrets``. Each is
        resolved as a declared one is (the secret store, else this Catchment's environment), so a value set or
        rotated later reaches each Run at its next job and each App instance at its next start. An empty list
        removes the setting."""
        from .cloud import set_setting

        names = check_secret_names(names, "shared secrets")
        with self.lock:
            set_setting(self.db, SHARED_SECRETS_KEY, json.dumps(names) if names else None)
            self._shared_secrets = names
        return names

    def shared_secrets_missing(self) -> list[str]:
        """The shared secrets set neither in the secret store nor in this Catchment's environment."""
        return [n for n in self.shared_secrets() if secret_value(n) is None and n not in os.environ]

    def pond_secrets(self, pond: str) -> dict[str, str]:
        """The values of the secrets ``pond`` declares (``[pond] secrets``) and the shared ones every Pond gets
        (``shared_secrets``): each from the secret store, else this Catchment's environment; a name set in neither
        is left out (``secrets_missing``). **Never log or persist the result.**"""
        meta = self.meta.get(pond) or {}
        out: dict[str, str] = {}
        for name in dict.fromkeys([*(meta.get("secrets") or ()), *self.shared_secrets()]):
            value = secret_value(name)
            if value is None:
                value = os.environ.get(name)
            if value is not None:
                out[name] = value
        return out

    def secrets_missing(self, pond: str) -> list[str]:
        """The secrets ``pond`` declares that are set neither in the secret store nor in this Catchment's
        environment."""
        meta = self.meta.get(pond) or {}
        return [n for n in meta.get("secrets") or () if secret_value(n) is None and n not in os.environ]

    def _contract_for(self, pond: str) -> dict | None:
        """The major line's additive contract this Pond's next Run must remain a superset of, or
        ``None`` when there is nothing to enforce: the first run on the major (no schema captured yet),
        or a deliberate rollback to a version at or below the high-water (``min_version`` governs that —
        the schema gate is **forward-only**). The contract is the schema of the highest accepted version
        on the major."""
        from ..keys import version_key

        meta = self.meta[pond]
        rows = self.db.execute(
            'SELECT pv.version, s."table", s."column", s.type FROM pond_version_schema s '
            "JOIN pond_version pv ON pv.id = s.pond_version_id "
            "JOIN pond_name pn ON pn.id = pv.pond_name_id "
            "WHERE pn.name = ? AND pv.major = ?",
            (meta["name"], meta["major"]),
        ).fetchall()
        if not rows:
            return None
        by_version: dict[str, dict] = {}
        for ver, table, column, type_ in rows:
            by_version.setdefault(ver, {}).setdefault(table, {})[column] = type_
        high_water = max(by_version, key=version_key)
        if version_key(meta["version"]) < version_key(high_water):
            return None  # rollback — governed by min_version, not the forward-only schema gate
        return by_version[high_water]

    def _record_lineage(self, pond: str, ripple: str, f: str, retry: int, lineage: dict) -> None:
        """Persist a Ripple attempt's observed reads/writes (plans/lineage.md Phase 1). Idempotent on
        replay (INSERT OR IGNORE over the full row key); wrapped so a lineage write can never fail a run
        — lineage is observability, not orchestration."""
        try:
            vid = self._run_version_id(pond, f)
            rows = [(vid, ripple, f, retry, "read", s or "", t) for s, t in lineage.get("reads", [])]
            rows += [(vid, ripple, f, retry, "write", "", t) for t in lineage.get("writes", [])]
            self.db.executemany(
                "INSERT OR IGNORE INTO ripple_run_lineage "
                "(pond_version_id, ripple, f, retry, direction, source_name, table_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", rows,
            )
            self.db.commit()
        except Exception as exc:  # noqa: BLE001 — never let bookkeeping break a run
            print(f"[catchment] lineage record failed ({pond}.{ripple}): {exc}", flush=True)

    def lineage(self, pond: str | None = None, major: int | None = None, table: str | None = None,
                columns: bool = False) -> dict:
        """The observed table-level lineage graph (plans/lineage.md Phase 1), from each Ripple's **latest
        recorded run** on each selected version. ``pond`` narrows to one Pond (its selected version on
        ``major``, default the highest deployed); ``table`` narrows to edges touching that table name.
        Returns ``{"ponds": [{"id", "name", "major", "version", "ripples": [{"ripple", "f", "reads":
        [{"source", "table"}], "writes": [table]}]}]}`` — reads with ``source: null`` are own tables."""
        with self.lock:
            keys = [k for k in self.meta if not self.meta[k].get("is_spout") and not self.meta[k].get("is_draw")
                    and not self.meta[k].get("is_copy")]
            if pond is not None:
                keys = [k for k in keys if self.meta[k]["name"] == pond
                        and (major is None or self.meta[k]["major"] == major)]
                if pond is not None and major is None and len(keys) > 1:  # bare name → highest major
                    keys = [max(keys, key=lambda k: self.meta[k]["major"])]
            out = []
            for key in sorted(keys):
                m = self.meta[key]
                rows = self.db.execute(
                    "SELECT l.ripple, l.f, l.direction, l.source_name, l.table_name "
                    "FROM ripple_run_lineage l "
                    "WHERE l.pond_version_id = ? AND l.f = ("
                    "  SELECT MAX(l2.f) FROM ripple_run_lineage l2 "
                    "  WHERE l2.pond_version_id = l.pond_version_id AND l2.ripple = l.ripple) "
                    "ORDER BY l.ripple, l.direction, l.source_name, l.table_name",
                    (m["version_id"],),
                ).fetchall()
                ripples: dict[str, dict] = {}
                for rname, f, direction, source, tname in rows:
                    r = ripples.setdefault(rname, {"ripple": rname, "f": f, "reads": [], "writes": []})
                    if direction == "read":
                        r["reads"].append({"source": source or None, "table": tname})
                    else:
                        r["writes"].append(tname)
                if table is not None:  # narrow to ripples touching this table name
                    ripples = {n: r for n, r in ripples.items()
                               if table in r["writes"] or any(rd["table"] == table for rd in r["reads"])}
                entry = {"id": key, "name": m["name"], "major": m["major"], "version": m["version"],
                         "ripples": sorted(ripples.values(), key=lambda r: r["ripple"])}
                if columns:
                    entry["columns"] = self._column_lineage_of(m["version_id"], table)
                if pond is None and not ripples and not entry.get("columns"):
                    continue  # the catchment-wide view lists only ponds with recorded lineage
                out.append(entry)
            return {"ponds": out}

    def _column_lineage_of(self, version_id: int, table: str | None = None) -> dict:
        """The deploy-captured static column lineage (plans/lineage.md Phase 2) for one version:
        ``{table: {column: [{"ref", "column"}] | "constant" | "opaque"} | "opaque"}``. Absent columns
        were simply not captured (a non-capturable ripple) — absent, never guessed."""
        rows = self.db.execute(
            'SELECT "table", "column", kind, src_ref, src_column FROM pond_version_column_lineage '
            'WHERE pond_version_id = ? ORDER BY "table", "column", src_ref, src_column', (version_id,),
        ).fetchall()
        out: dict = {}
        for tname, col, kind, src_ref, src_col in rows:
            if table is not None and tname != table:
                continue
            if col == "" and kind == "opaque":
                out[tname] = "opaque"  # the whole table is unprovable (a .sql() output)
                continue
            t = out.setdefault(tname, {})
            if not isinstance(t, dict):
                continue
            if kind == "exact":
                t.setdefault(col, []).append({"ref": src_ref, "column": src_col})
            else:
                t[col] = kind  # "constant" | "opaque"
        return out

    def trace_run(self, pond_name: str, major: int, row_f: str) -> dict:
        """Temporal provenance for a row freshness (plans/lineage.md Phase 4): the run that produced it
        (version, timings, status), its input window ``(previous_f, f]`` (the bracket every Source was
        read over — ``previous_f`` is the prior *successful* run), and the declared Sources."""
        with self.lock:
            row = first_row(self.db.execute(
                "SELECT pr.f, pv.version, pr.started_at, pr.finished_at, pr.status "
                "FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
                "JOIN pond_name pn ON pn.id = pv.pond_name_id "
                "WHERE pn.name = ? AND pv.major = ? AND pr.f = ? "
                "ORDER BY pr.finished_at DESC LIMIT 1", (pond_name, major, row_f),
            ))
            prev = first_row(self.db.execute(
                "SELECT MAX(pr.f) FROM pond_run pr JOIN pond_version pv ON pv.id = pr.pond_version_id "
                "JOIN pond_name pn ON pn.id = pv.pond_name_id "
                "WHERE pn.name = ? AND pv.major = ? AND pr.f < ? AND pr.status = 'success'",
                (pond_name, major, row_f),
            ))
            key = f"{pond_name}@{major}"
            sources = sorted(
                self.meta[sk]["name"] for sk in
                (self.state.ponds[key].sources if key in self.state.ponds else [])
                if sk in self.meta
            )
            run = None
            if row is not None:
                run = {"f": row[0], "version": row[1], "started_at": row[2],
                       "finished_at": row[3], "status": row[4]}
            return {"run": run,
                    "window": {"previous_f": prev[0] if prev else None, "f": row_f},
                    "sources": sources}

    def _emit_openlineage(self, pond: str, f: str, schema: dict | None) -> None:
        """Emit a standard OpenLineage RunEvent (COMPLETE) for a finished Pond Run to any channel
        subscribed to the ``openlineage`` kind (plans/lineage.md Phase 4 — the integrate-don't-compete
        move: one emitter slots Duckstring into whatever catalog a team already runs). The event body is
        assembled from facts already in hand — the run identity, the observed table reads/writes
        (``ripple_run_lineage`` at this ``f``), and the captured output schema as facets — and delivered
        through the alert outbox (retries, audit, a catalog outage never touches a run). Deliberately
        NOT in the ``all`` subscription (a Slack channel must not receive raw catalog events); a channel
        opts in with ``--on openlineage``. Wrapped: emission can never break a run."""
        try:
            import uuid

            if not self._openlineage_channels():
                return  # no subscriber — build nothing
            m = self.meta[pond]
            cid = self._catchment_uuid() or "catchment"
            namespace = f"duckstring://{cid}"
            rows = self.db.execute(
                "SELECT DISTINCT direction, source_name, table_name FROM ripple_run_lineage "
                "WHERE pond_version_id = ? AND f = ?", (self._run_version_id(pond, f), f),
            ).fetchall()
            inputs = [{"namespace": namespace, "name": f"{src}.{t}"}
                      for d, src, t in sorted(rows) if d == "read" and src]
            out_names = sorted({t for d, src, t in rows if d == "write"} | set((schema or {}).keys()))
            outputs = []
            for t in out_names:
                ds: dict = {"namespace": namespace, "name": f"{m['name']}.{t}"}
                if schema and t in schema:
                    ds["facets"] = {"schema": {
                        "_producer": _OL_PRODUCER, "_schemaURL": _OL_SCHEMA_FACET,
                        "fields": [{"name": c, "type": ty} for c, ty in schema[t].items()],
                    }}
                outputs.append(ds)
            event = {
                "eventType": "COMPLETE",
                "eventTime": _iso(_now()),
                "producer": _OL_PRODUCER,
                "schemaURL": _OL_SCHEMA_URL,
                "run": {"runId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{cid}:{pond}:{f}"))},
                "job": {"namespace": namespace, "name": pond},
                "inputs": inputs,
                "outputs": outputs,
            }
            self._emit_alert(
                "openlineage", scope_pond=m["name"], scope_major=m["major"], severity="info",
                title=f"OpenLineage: {pond} run complete", message=f"Run at {f} completed.",
                f=f, detail={"event": event},
            )
        except Exception as exc:  # noqa: BLE001 — lineage emission must never break a run
            print(f"[catchment] openlineage emit failed ({pond}): {exc}", flush=True)

    def _openlineage_channels(self) -> bool:
        return first_row(self.db.execute(
            "SELECT 1 FROM alert_channel WHERE enabled = 1 AND events LIKE '%openlineage%' LIMIT 1"
        )) is not None

    def _catchment_uuid(self) -> str | None:
        row = first_row(self.db.execute("SELECT value FROM catchment_meta WHERE key = 'id'"))
        return row[0] if row and row[0] else None

    def _capture_schema(self, pond: str, schema: dict, f: str | None = None) -> None:
        """Freeze a Pond version's published output schema as its contract (idempotent upsert, keyed on
        ``pond_version``: the version that ran ``f``). Only reached for accepted runs — the Duck publishes
        only what passed the gate."""
        vid = self._run_version_id(pond, f)
        self.db.execute("DELETE FROM pond_version_schema WHERE pond_version_id = ?", (vid,))
        for table, columns in schema.items():
            for column, type_ in columns.items():
                self.db.execute(
                    'INSERT INTO pond_version_schema (pond_version_id, "table", "column", type) '
                    "VALUES (?, ?, ?, ?)",
                    (vid, table, column, type_),
                )
        self.db.commit()

    def reset_contract(self, pond: str) -> dict:
        """Drop the captured output schema for this major line, so the NEXT accepted run re-freezes the
        contract from what it actually produces.

        The contract is forward-only by design — that is what makes a Sink's pin safe — but it means a
        genuinely narrowing type change wedges the line permanently: every run fails the gate, and a
        failed run publishes nothing, so nothing can ever re-capture the schema. Without this the only
        way out is editing ``pond_version_schema`` by hand (which is exactly what a live incident
        required). Deliberately explicit and full-gated: it re-opens a Sink's pin, so it belongs with the
        operator, not with a retry.

        Also clears the failure so the line can run again."""
        with self.lock:
            meta = self.meta[pond]
            rows = self.db.execute(
                "DELETE FROM pond_version_schema WHERE pond_version_id IN "
                "(SELECT pv.id FROM pond_version pv JOIN pond_name pn ON pn.id = pv.pond_name_id "
                " WHERE pn.name = ? AND pv.major = ?)",
                (meta["name"], meta["major"]),
            ).rowcount
            self.db.commit()
        self.clear(pond)  # takes the lock itself
        return {"pond": pond, "columns_cleared": max(rows, 0)}

    def _source_published_f(self, pond: str) -> dict[str, str]:
        """``{source name: published freshness}`` for this Pond's Sources — what the Duck's foreign reads
        must at least see. Keyed by NAME (not pond key) because that is how a Ripple refers to a Source
        (``source.table``) and how ``Pond.source_majors`` is keyed."""
        out: dict[str, str] = {}
        for skey in self.state.ponds[pond].sources:
            meta = self.meta.get(skey)
            if meta is None:
                continue
            f = self.published_f(meta["name"], meta["major"])
            if f is not None:
                out[meta["name"]] = f
        return out

    def _run_positions(self, pond: str, f: str) -> dict[str, str] | None:
        """The read positions recorded for this Pond's Run at ``f`` (``None`` if the Run has no row yet)."""
        row = first_row(self.db.execute(
            "SELECT read_positions FROM pond_run WHERE pond_version_id = ? AND f = ?",
            (self._run_version_id(pond, f), f),
        ))
        if row is None or row[0] is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError:
            return None

    def _previous_positions(self, pond: str, f: datetime) -> dict[str, str] | None:
        """Where this line's newest completed Run before ``f`` read each Source up to: the next Run reads each
        Source's changes from there (plans/source-read-positions.md). A pass records the positions of the Run
        before it. ``None`` when there is no such Run, or it was recorded without positions (before read
        positions): the Run then reads from ``previous_f``, as Runs did before."""
        meta = self.meta[pond]
        row = first_row(self.db.execute(
            "SELECT pr.read_positions FROM pond_run pr "
            "JOIN pond_version pv ON pv.id = pr.pond_version_id "
            "JOIN pond_name pn ON pn.id = pv.pond_name_id "
            "WHERE pr.status = 'success' AND pn.name = ? AND pv.major = ? AND pr.f < ? "
            "ORDER BY pr.f DESC LIMIT 1",
            (meta["name"], meta["major"], _iso(f)),
        ))
        if row is None or row[0] is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError:
            return None

    def _retain_from(self, pond: str) -> str | None:
        """The retention bound for ``pond``'s superseded overwrite versions (plans/versioned-overwrite.md):
        the oldest version a reader may still need. That is the oldest pin on this line held by an in-flight
        Sink run, lowered to this line's own published freshness now, since a Sink dispatched before the
        line publishes again is pinned to that, or ``NEVER`` (keep everything) while the line has never published.
        ``None`` (keep only the newest) for a line the engine doesn't know.

        A Sink run with no pin for this line (dispatched before it first published) reads at its own
        freshness, so that bounds it instead. Rows at or below the Sink's ``end_f`` are stranded, not in
        flight, and are ignored. An App Sink has no Runs: its read leases bound it instead (plans/apps.md)."""
        meta = self.meta[pond]
        bounds: list[datetime] = []
        ps = self.state.pond_states.get(pond)
        if ps is not None:
            # Never published: Runs dispatched before the first one finishes publish in turn, and a Sink may be
            # pinned to any of them, so keep them all. None (keep only the newest) deleted the version a Sink was
            # reading, then the newest it fell back to (CI, a continuous Refresh, 2026-11-11).
            bounds.append(ps.changed_f)
        for sink, sp in self.state.ponds.items():
            if pond not in sp.sources or sink not in self.meta:
                continue
            sm = self.meta[sink]
            sink_end = self.state.pond_states[sink].end_f
            for f_raw, pins_raw in self.db.execute(
                "SELECT pr.f, pr.read_positions FROM pond_run pr "
                "JOIN pond_version pv ON pv.id = pr.pond_version_id "
                "JOIN pond_name pn ON pn.id = pv.pond_name_id "
                "WHERE pr.status = 'running' AND pn.name = ? AND pv.major = ?",
                (sm["name"], sm["major"]),
            ).fetchall():
                run_f = datetime.fromisoformat(f_raw)
                if run_f <= sink_end:
                    continue
                try:
                    pins = json.loads(pins_raw) if pins_raw else {}
                except ValueError:
                    pins = {}
                pin = pins.get(meta["name"])
                bounds.append(datetime.fromisoformat(pin) if pin else run_f)
            if sp.is_app and self.app_leases is not None:  # what the App's requests and holds are reading
                bounds.extend(self.app_leases(sink, pond, meta["name"]))
        return _iso(min(bounds)) if bounds else None

    def pond_freshness(self, key: str) -> dict:
        """A Pond line's freshness for ``GET /api/ponds/{name}/freshness``: the point in time its data reflects
        (``end_f``), when its output last changed (``changed_f``; a no-change pass advances only ``end_f``), and
        whether a refresh is under way (a Run in flight, or a request not yet met). Raises KeyError."""
        from ..engine import min_demand

        with self.lock:
            ps = self.state.pond_states[key]
            pending = min_demand(ps.demand)
            return {
                "freshness": _iso(ps.end_f) if ps.end_f != NEVER else None,
                "changed": _iso(ps.changed_f) if ps.changed_f != NEVER else None,
                "refreshing": ps.start_f > ps.end_f or (pending is not None and pending > ps.end_f),
            }

    def published_f(self, name: str, major: int) -> str | None:
        """The freshness this Catchment believes ``name@major`` has PUBLISHED — its ``changed_f`` (the
        content anchor: a pass advances end_f without writing anything). Passed to ``resolve_data_dir``
        so a stale local publish left behind by a move to a remote Pool can't shadow the data root.
        ``None`` when the line is unknown or has never published (nothing to compare against)."""
        key = pond_key(name, major)
        ps = self.state.pond_states.get(key)
        if ps is None or ps.changed_f == NEVER:
            return None
        return _iso(ps.changed_f)

    def _record_flock(self, pond: str, delta: dict) -> None:
        """Accumulate a Duck's Flock dispatch delta (shipped per Ripple Run). Cumulative counters live
        here rather than in the Duck because a Duck is per-run and can be restarted mid-run; the Duck
        only ever reports what it just did. Observability only — a bad payload must never touch a Run,
        hence the defensive coercion."""
        cur = self.flock_status.setdefault(pond, {"dispatched": 0, "failed": 0, "last_error": None})
        try:
            cur["dispatched"] += int(delta.get("dispatched") or 0)
            cur["failed"] += int(delta.get("failed") or 0)
            cur["last_error"] = delta.get("last_error")  # None after a clean dispatch → the warning clears
        except (TypeError, ValueError):
            pass  # a malformed report is dropped, never raised into a Pond Run

    def _fail_whole_pond(
        self, pond: str, now: datetime, error: str | None = None, tb: str | None = None,
        alert_kind: str = "failure",
    ) -> None:
        """Fail a Pond with no single culprit Ripple (dead/silent Duck, or a reported Duck-level
        error): mark its most recently started Run failed and run the cascade (which may re-dispatch a
        retry-on-change Run, respawning a Duck). No-op if nothing is in flight."""
        ps = self.state.pond_states[pond]
        if ps.start_f <= ps.end_f:
            return
        f = _iso(ps.start_f)
        self.state = fail_pond(self.state, pond, now)
        self._fail_pond_run(pond, f, now, error, tb)
        self._process(now)  # settle the cascade first, so the blast radius (blocked downstream) is accurate
        name = self.meta.get(pond, {}).get("name", pond)
        verb = "broke its version contract" if alert_kind == "contract" else "failed"
        self._alert_failure(pond, alert_kind, scope_pond=name,
                            scope_major=self.meta.get(pond, {}).get("major"), f=f,
                            title=f"Pond '{name}' {verb}",
                            message=f"Pond '{name}' {verb}: {error or 'unknown error'}")

    def _fail_pond_run(
        self, pond: str, f: str, now: datetime, error: str | None = None, tb: str | None = None
    ) -> None:
        self.db.execute(
            "INSERT INTO pond_run (pond_version_id, f, started_at, finished_at, status, error, traceback) "
            "VALUES (?, ?, ?, ?, 'failed', ?, ?) ON CONFLICT(pond_version_id, f) DO UPDATE SET "
            "finished_at = excluded.finished_at, status = 'failed', error = excluded.error, "
            "traceback = excluded.traceback",
            (self._run_version_id(pond, f), f, _iso(now), _iso(now), error, tb),
        )
        self.db.commit()

    def _kill_pond_run(self, pond: str, f: str, now: datetime) -> None:
        self.db.execute(
            "INSERT INTO pond_run (pond_version_id, f, started_at, finished_at, status, error) "
            "VALUES (?, ?, ?, ?, 'killed', 'Killed by operator') ON CONFLICT(pond_version_id, f) DO UPDATE SET "
            "finished_at = excluded.finished_at, status = 'killed', error = excluded.error",
            (self._run_version_id(pond, f), f, _iso(now), _iso(now)),
        )
        self.db.commit()
        self.resources.clear_active(pond)

    def _persist_state(self) -> None:
        for name, ps in self.state.pond_states.items():
            pond_id = self.meta[name]["pond_id"]
            self.db.execute(
                "INSERT INTO pond_state (pond_id, start_f, end_f, d_ms, is_failed, is_blocked, failed_f, failures, "
                "is_killed, rebuild_pending, repairing, changed_f) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(pond_id) DO UPDATE SET "
                "start_f = excluded.start_f, end_f = excluded.end_f, d_ms = excluded.d_ms, "
                "is_failed = excluded.is_failed, is_blocked = excluded.is_blocked, "
                "failed_f = excluded.failed_f, failures = excluded.failures, is_killed = excluded.is_killed, "
                "rebuild_pending = excluded.rebuild_pending, repairing = excluded.repairing, "
                "changed_f = excluded.changed_f",
                (
                    pond_id,
                    _iso(ps.start_f) if ps.start_f != NEVER else None,
                    _iso(ps.end_f) if ps.end_f != NEVER else None,
                    int(ps.d.total_seconds() * 1000),
                    int(ps.is_failed),
                    int(ps.is_blocked),
                    _iso(ps.failed_f) if ps.failed_f != NEVER else None,
                    ps.failures,
                    int(ps.is_killed),
                    int(ps.rebuild_pending),
                    int(ps.repairing),
                    _iso(ps.changed_f) if ps.changed_f != NEVER else None,
                ),
            )
            self.db.execute("DELETE FROM pond_demand WHERE pond_id = ?", (pond_id,))
            for t in ps.demand:
                self.db.execute(
                    "INSERT OR IGNORE INTO pond_demand (pond_id, demand_f) VALUES (?, ?)", (pond_id, _iso(t))
                )
        self.db.commit()

    # ─── Status ───────────────────────────────────────────────────────────────

    def _exported_tables(self, key: str) -> set[str]:
        """Names of the tables this major line has published to its data dir. Best-effort — a data-read
        hiccup must never break ``status()``; a Draw has no local output.

        **Cached per ``data_version``** — this runs per Pond on every ~1 s status poll, and for a line
        with no local publish (a Pool/remote-run Pond) the resolve falls to the data root: an object-store
        LIST per Pond per poll (the listings cache is off for cross-process correctness) made /api/status
        take seconds under cloud. The published table set only changes when data does, and every such
        change bumps ``data_version`` (run completion, persist landing, draw, reload)."""
        cached = self._tables_cache.get(key)
        if cached is not None and cached[0] == self.data_version:
            return cached[1]
        from pathlib import Path

        from ..dataplane import get_data_plane
        from .registry import resolve_data_dir

        meta = self.meta.get(key, {})
        if meta.get("is_draw"):
            return set()
        try:
            data_dir = resolve_data_dir(Path(self.root), meta["name"], meta["major"], self.data_root,
                                        expected_f=self.published_f(meta["name"], meta["major"]))
            out = set(get_data_plane().list_tables(data_dir))
        except Exception:
            out = set()
        self._tables_cache[key] = (self.data_version, out)
        return out

    def _has_objects(self, key: str) -> bool:
        """Whether this major line has published any non-tabular Object — gates the viewer's Objects tab.
        Cached per ``data_version``, same reasoning as :meth:`_exported_tables`."""
        cached = self._objects_cache.get(key)
        if cached is not None and cached[0] == self.data_version:
            return cached[1]
        from pathlib import Path

        from ..objects import list_objects
        from .registry import resolve_data_dir

        meta = self.meta.get(key, {})
        if meta.get("is_draw"):
            return False
        try:
            data_dir = resolve_data_dir(Path(self.root), meta["name"], meta["major"], self.data_root,
                                        expected_f=self.published_f(meta["name"], meta["major"]))
            out = bool(list_objects(data_dir))
        except Exception:
            out = False
        self._objects_cache[key] = (self.data_version, out)
        return out

    def status(self) -> dict:
        with self.lock:
            from ..engine import NEVER, min_demand
            ts = lambda dt: _iso(dt) if dt is not None and dt != NEVER else None  # noqa: E731

            def _demand_status(rs, running: bool) -> str:
                if running:
                    return "running"
                if rs.demand:
                    return "queued"
                return "idle"

            ponds = []
            for key in self.state.ponds:
                ps = self.state.pond_states[key]
                # Whether this major line has published any tables — gates the Pond's data viewer.
                has_tables = bool(self._exported_tables(key))
                has_objects = self._has_objects(key)
                # Ripples belonging to this Pond, with their live per-Ripple state and intra-Pond edges.
                ripples = []
                ripple_edges = []
                for rid, rip in self.state.ripples.items():
                    if rip.pond_id != key:
                        continue
                    rs = self.state.ripple_states[rid]
                    # Demand left from pipelined Runs can start a failed or killed Pond's Ripple in the engine's
                    # model, though its Duck runs nothing.
                    running = rs.is_running and not (ps.is_failed or ps.is_killed)
                    ripples.append({
                        "name": rip.name,
                        "status": _demand_status(rs, running),
                        "gen": rs.runs_started,
                        "runs_completed": rs.runs_completed,
                        "demand_f": ts(min_demand(rs.demand)),
                        "start_f": ts(rs.start_f),
                        "end_f": ts(rs.end_f),
                    })
                    for parent in rip.parents:
                        psrc = self.state.ripples.get(parent)
                        if psrc is not None and psrc.pond_id == key:
                            ripple_edges.append([psrc.name, rip.name])

                busy = any(r["status"] == "running" for r in ripples)
                active_runs: list[dict] = []
                if busy:
                    end_iso = _iso(ps.end_f) if ps.end_f != NEVER else None
                    if end_iso is not None:
                        rrows = self.db.execute(
                            "SELECT f, started_at FROM pond_run "
                            "WHERE pond_version_id = ? AND status = 'running' AND f > ? "
                            "ORDER BY started_at ASC, f ASC",
                            (self.meta[key]["version_id"], end_iso),
                        ).fetchall()
                    else:
                        rrows = self.db.execute(
                            "SELECT f, started_at FROM pond_run "
                            "WHERE pond_version_id = ? AND status = 'running' "
                            "ORDER BY started_at ASC, f ASC",
                            (self.meta[key]["version_id"],),
                        ).fetchall()
                    active_runs = [{"f": rf, "started_at": rsa} for rf, rsa in rrows if rsa]
                    if not active_runs:
                        rip_starts = [
                            self.state.ripple_states[rid].started_at
                            for rid, rip in self.state.ripples.items()
                            if rip.pond_id == key and self.state.ripple_states[rid].started_at is not None
                        ]
                        if rip_starts:
                            active_runs = [{"f": ts(ps.start_f) or "", "started_at": _iso(min(rip_starts))}]
                run_started_at = active_runs[0]["started_at"] if active_runs else None
                # Failure/kill/block take precedence over demand state so a stalled Pond reads truthfully.
                if ps.is_failed:
                    st = "failed"
                elif ps.is_killed:
                    st = "killed"
                elif ps.repairing:
                    st = "repairing"
                elif ps.is_blocked:
                    st = "blocked"
                elif ps.slot_wait_since is not None and not busy:
                    st = "waiting"  # ready, but waiting for a memory slot (plans/memory-budget.md)
                else:
                    st = _demand_status(ps, busy)

                # Why is it blocked? Required Sources that are themselves down (failed/killed/blocked).
                pond = self.state.ponds[key]
                blocked_by = [
                    sp for sp in pond.sources if sp not in pond.optional_sources and (
                        self.state.pond_states[sp].is_failed
                        or self.state.pond_states[sp].is_blocked
                        or self.state.pond_states[sp].is_killed
                    )
                ]
                # The failure message (freshest failed Run), shown when failed — plus its sub-reason:
                # a contract failure carries the stable CONTRACT_PREFIX in its stored message, so the
                # kind is derivable here (and after a restart) with no extra state.
                error = None
                failure_kind = None
                if ps.is_failed and self.meta[key].get("is_app"):
                    error, failure_kind = self._app_error(key), "error"
                elif ps.is_failed:
                    from ..schema_contract import CONTRACT_PREFIX

                    row = first_row(self.db.execute(
                        "SELECT error FROM pond_run WHERE pond_version_id = ? AND status = 'failed' "
                        "ORDER BY f DESC LIMIT 1", (self.meta[key]["version_id"],),
                    ))
                    error = row[0] if row else None
                    failure_kind = "contract" if (error or "").startswith(CONTRACT_PREFIX) else "error"

                now = _now()
                refreshes = [
                    _refresh_dict(r, refresh_next_due(self.state, r, now))
                    for r in sorted(self.state.refreshes.get(key, []), key=lambda r: (not r.scheduled, r.name))
                ]

                ponds.append({
                    "id": key,
                    "name": self.meta[key]["name"],
                    "major": self.meta[key]["major"],
                    "kind": self.meta[key]["kind"],
                    "is_draw": self.meta[key].get("is_draw", False),
                    "is_spout": self.meta[key].get("is_spout", False),
                    # An Edge App's copy of a Source (plans/edge-apps.md): delivered by the Catchment, no Duck.
                    "is_copy": self.meta[key].get("is_copy", False),
                    # A Puddle (drawn like a Draw): whose definitions it was deployed from, what it reads and its
                    # position (catchment/puddles.py).
                    "is_puddle": self.meta[key].get("is_puddle", False),
                    "puddle": self.puddle_status(key),
                    # Uses of APIs this Duckstring removed, from a scan of its code (compat.py): they fail when run.
                    "compat": self.meta[key].get("compat") or [],
                    "dbt": self.meta[key].get("dbt", False),  # dbt-mode Pond (models are Ripples) — UI flag
                    # An App (plans/apps.md): where it serves and its running instance, if any.
                    "is_app": self.meta[key].get("is_app", False),
                    "app": self._app_status(key) if self.meta[key].get("is_app") else None,
                    "external": self.meta[key].get("external", []),
                    # Declared secrets ([pond] secrets) set nowhere: a Ripple reading one fails until it is set.
                    "secrets_missing": self.secrets_missing(key) if self.meta[key].get("secrets") else [],
                    # A Spout's egress config + armed state, for the node's control panel.
                    "spout": (
                        {**self.meta[key]["spout"], "armed": ps.standing_wake}
                        if self.meta[key].get("is_spout") and self.meta[key].get("spout") else None
                    ),
                    "version": self.meta[key]["version"],
                    "has_tables": has_tables,
                    "has_objects": has_objects,
                    "status": st,
                    # Memory slots (plans/memory-budget.md): what its Duck holds, and, while it waits for them,
                    # since when and its place in the machine's queue (1 = next).
                    "memory": self._memory_status(key),
                    "gen": ps.runs_started,
                    "runs_completed": ps.runs_completed,
                    "demand_f": ts(min_demand(ps.demand)),
                    "start_f": ts(ps.start_f),
                    "started_at": run_started_at,
                    "active_runs": active_runs,
                    "end_f": ts(ps.end_f),
                    "changed_f": ts(ps.changed_f),  # content freshness: held across a pass (no-change run)
                    # The durable-mirror watermark (plans/persist.md): output persisted to the durable
                    # plane through this freshness (= end_f for a Pond whose publish is durable at
                    # completion). Cross-Pool Sinks gate on it (source_visible_f).
                    "persisted_f": ts(ps.persisted_f),
                    # The Pool (shared filesystem) this Pond's Duck runs on — "catchment", "pool:{name}"
                    # (a shared named Pool), or "duck:{key}" (an isolated preset/dedicated machine).
                    "pool": self.state.ponds[key].pool,
                    "d_ms": int(ps.d.total_seconds() * 1000),
                    "refreshes": refreshes,
                    "taps": self.taps_status(key),
                    "is_failed": ps.is_failed,
                    "is_blocked": ps.is_blocked,
                    "blocked_reason": (f"waiting for '{ps.missing_asset}'" if ps.missing_asset else None),
                    "is_killed": ps.is_killed,
                    "rebuild_pending": ps.rebuild_pending,
                    "repairing": ps.repairing,
                    "failed_f": ts(ps.failed_f),
                    "failures": ps.failures,
                    "missing_sources": self.meta[key].get("missing_sources", []),
                    "blocked_by": blocked_by,
                    "error": error,
                    "failure_kind": failure_kind,  # "contract" | "error" | null — the failed sub-reason
                    "immediate_retries": self.state.ponds[key].retry_immediately,
                    "source_retries": self.state.ponds[key].retry_on_change,
                    # The effective compute config (target/size + Flock posture) + its declared/override
                    # provenance. Draws/Spouts are not run by a Duck, so they carry none.
                    "duck": (None if self.meta[key].get("is_draw") or self.meta[key].get("is_spout")
                             or self.meta[key].get("is_app") or self.meta[key].get("is_copy")
                             else self.duck_config(key)),
                    # The most recent Flock dispatch failure (None while dispatching cleanly / no Flock).
                    # A failed dispatch still completes the run locally, so without this a broken Flock is
                    # indistinguishable from a working one. Sanitised engine message, never a traceback.
                    "flock_error": (self.flock_status.get(key) or {}).get("last_error"),
                    "ripples": ripples,
                    "ripple_edges": ripple_edges,
                })
            # Edge endpoints are pond keys ("name@major") — match entries on their "id". A Spout is a
            # real node now, so it and its source→spout edge fall out of `ponds`/`edges` (dashed in the UI
            # like a Draw, distinguished by `is_spout`).
            edges = [[s, key] for key, pond in self.state.ponds.items() for s in pond.sources]

            rows = dict(self.db.execute("SELECT key, value FROM catchment_meta").fetchall())
            return {
                "catchment": {"id": rows.get("id"), "name": rows.get("name")},
                "version": self.state_version,  # the /api/status long-poll's change token
                "ponds": ponds, "edges": edges,
            }

    def metrics_snapshot(self) -> dict:
        """Raw numbers for the Prometheus ``/metrics`` endpoint (rendered by ``routes/metrics.py``). Per
        engine node: freshness/delivery lag, state flags, and the runs-completed counter — plus cumulative
        failed Pond Runs and alert-delivery counts from the DB (survive restarts, so they read as counters)."""
        with self.lock:
            now = _now()
            nodes = []
            for key in self.state.ponds:
                m = self.meta[key]
                ps = self.state.pond_states[key]
                lag = (now - ps.end_f).total_seconds() if ps.end_f != NEVER else None
                node = {
                    "name": m["name"], "major": m["major"], "kind": m["kind"],
                    "is_spout": bool(m.get("is_spout")), "is_draw": bool(m.get("is_draw")),
                    "lag_seconds": lag, "runs_completed": ps.runs_completed,
                    "is_failed": ps.is_failed, "is_blocked": ps.is_blocked, "is_killed": ps.is_killed,
                }
                # Compute-cost signal (plans/cloud-config.md increment 4): where the Duck runs + its
                # Flock posture, so a scrape can attribute cost. Draws/Spouts have no Duck.
                if not node["is_spout"] and not node["is_draw"] and not m.get("is_app"):
                    dc = self.duck_config(key)
                    node["duck_target"] = dc["duck_target"]
                    node["flock_mode"] = dc["flock_mode"]
                    node["flock_engine"] = dc["flock_engine"] or "none"
                    fs = self.flock_status.get(key)
                    if fs:  # the Duck's dispatch counters — a degrading Flock shows up as failures
                        node["flock_dispatched"] = fs.get("dispatched", 0)
                        node["flock_dispatch_failures"] = fs.get("failed", 0)
                nodes.append(node)
            # Cumulative Duck execution seconds per (name, major) — summed Ripple-Run wall-clock spans
            # (the closest compute-cost proxy without tracking instance uptime). Monotonic across restarts.
            runtimes = {
                (r[0], r[1]): r[2] for r in self.db.execute(
                    "SELECT pn.name, pv.major, "
                    "SUM((julianday(rr.finished_at) - julianday(rr.started_at)) * 86400) "
                    "FROM ripple_run rr JOIN pond_version pv ON pv.id = rr.pond_version_id "
                    "JOIN pond_name pn ON pn.id = pv.pond_name_id "
                    "WHERE rr.started_at IS NOT NULL AND rr.finished_at IS NOT NULL "
                    "GROUP BY pn.name, pv.major"
                ).fetchall() if r[2] is not None
            }
            # Cumulative failed Pond Runs per (name, major) — a monotonic counter across restarts.
            failures = {
                (r[0], r[1]): r[2] for r in self.db.execute(
                    "SELECT pn.name, pv.major, COUNT(*) FROM pond_run pr "
                    "JOIN pond_version pv ON pv.id = pr.pond_version_id "
                    "JOIN pond_name pn ON pn.id = pv.pond_name_id "
                    "WHERE pr.status = 'failed' GROUP BY pn.name, pv.major"
                ).fetchall()
            }
            deliveries = dict(self.db.execute(
                "SELECT status, COUNT(*) FROM alert_delivery GROUP BY status"
            ).fetchall())
            # App instances (plans/app-scaling.md): starts by place and stops by reason, from the DB (counters).
            app_starts = self.db.execute(
                "SELECT pn.name, pv.major, ai.place, COUNT(*) FROM app_instance ai "
                "JOIN pond_version pv ON pv.id = ai.pond_version_id JOIN pond_name pn ON pn.id = pv.pond_name_id "
                "GROUP BY pn.name, pv.major, ai.place").fetchall()
            app_stops = self.db.execute(
                "SELECT pn.name, pv.major, ai.stop_reason, COUNT(*) FROM app_instance ai "
                "JOIN pond_version pv ON pv.id = ai.pond_version_id JOIN pond_name pn ON pn.id = pv.pond_name_id "
                "WHERE ai.stop_reason IS NOT NULL GROUP BY pn.name, pv.major, ai.stop_reason").fetchall()
            return {"nodes": nodes, "failures": failures, "alert_deliveries": deliveries,
                    "runtimes": runtimes, "taps": self.tap_metrics(),
                    "edges": [{"edge": e, "name": k.rpartition("@")[0], "major": int(k.rpartition("@")[2]),
                               "requests": a["requests"], "bytes_out": a["bytes_out"]}
                              for (e, k), a in sorted(self.edge_activity.items())],
                    "apps": self.app_metrics() if self.app_metrics else [],
                    "app_starts": app_starts, "app_stops": app_stops}

    def view_fragment(self, scope: list[str] | None) -> dict:
        """This Catchment's slice of the recursive lineage view (see plans/cross-catchment-visibility.md):
        the in-scope Ponds (``scope`` keys + their ancestors here; all local Ponds when ``scope`` is
        None) with state + intra-Catchment edges, plus the ducts to expand for the next hop. The route
        does the cross-Catchment fan-out + merge; this is the pure local part."""
        with self.lock:
            full = self.status()
            all_keys = {p["id"] for p in full["ponds"]}
            if scope is None:
                in_scope = all_keys
            else:
                in_scope = self._ancestor_keys([k for k in scope if k in all_keys]) & all_keys
            ponds = [p for p in full["ponds"] if p["id"] in in_scope]
            edges = [[s, k] for s, k in full["edges"] if s in in_scope and k in in_scope]
            ducts = []
            for duct in self.duct_targets():
                drawn = [pond_key(m["name"], m["major"]) for m in duct["members"]
                         if pond_key(m["name"], m["major"]) in in_scope]
                if drawn:
                    ducts.append({
                        "upstream_id": duct["upstream_id"], "remote_url": duct["remote_url"],
                        "auth": duct["auth"], "drawn": drawn,
                    })
            return {"catchment": full["catchment"], "ponds": ponds, "edges": edges, "ducts": ducts}

    def _ancestor_keys(self, keys: list[str]) -> set[str]:
        """``keys`` plus all upstream (source) Pond keys reachable from them (BFS over engine sources)."""
        seen: set[str] = set()
        queue = list(keys)
        while queue:
            k = queue.pop()
            if k in seen:
                continue
            seen.add(k)
            pond = self.state.ponds.get(k)
            if pond is not None:
                queue.extend(pond.sources)
        return seen

    def _ancestors(self, name: str) -> set[str]:
        """``name`` plus all upstream (source) Pond names reachable from it (BFS over engine sources)."""
        seen = {name}
        queue = [name]
        while queue:
            n = queue.pop()
            pond = self.state.ponds.get(n)
            if pond is None:
                continue
            for src in pond.sources:
                if src not in seen:
                    seen.add(src)
                    queue.append(src)
        return seen

    def run_history(self, pond: str | None, lineage: bool, ripples: bool, limit: int,
                    after: str | None = None, before: str | None = None) -> list[dict]:
        """Recent Pond Runs (newest first), optionally filtered to ``pond`` (an engine key,
        ``name@major``) and — when ``lineage`` — its upstream sources. History within a major line
        spans every version that ran on it. Ripple Runs are nested only when ``ripples`` is set.
        ``after``/``before`` (UTC ISO) bound the run's ``started_at`` for date-range navigation."""
        with self.lock:
            params: list = []
            conds: list[str] = []
            if pond is not None:
                keys = self._ancestors(pond) if lineage else {pond}
                conds.append(f"(pn.name || '@' || pv.major) IN ({','.join('?' * len(keys))})")
                params.extend(sorted(keys))
            if after is not None:
                conds.append("pr.started_at >= ?")
                params.append(after)
            if before is not None:
                conds.append("pr.started_at <= ?")
                params.append(before)
            where = ("WHERE " + " AND ".join(conds)) if conds else ""
            # Anchor the window: with an ``after`` bound, take the first ``limit`` runs *from* it (ascending
            # — "from → to/now"); otherwise the most recent ``limit`` (descending — the default feed, and
            # the ``before``-only case = the runs just prior to it).
            order = "ASC" if after is not None else "DESC"
            rows = self.db.execute(
                "SELECT pn.name, pv.major, pv.version, pr.pond_version_id, pr.f, pr.started_at, pr.finished_at, "
                "pr.status, pr.error, pr.traceback, pr.superseded_by, "
                "pr.peak_memory_bytes, pr.mean_memory_bytes, pr.min_memory_bytes, "
                "pr.peak_cpu_percent, pr.mean_cpu_percent, pr.min_cpu_percent, pr.run_place "
                "FROM pond_run pr "
                "JOIN pond_version pv ON pv.id = pr.pond_version_id "
                "JOIN pond_name pn ON pn.id = pv.pond_name_id "
                f"{where} ORDER BY pr.started_at {order}, pr.f {order} LIMIT ?",
                (*params, limit),
            ).fetchall()

            # The runs' Persist outcomes (plans/persist.md — a separate log item from the Pond Run: the
            # run closes at local publish; the mirror to the durable plane lands after, with its own
            # timings/status). One query for the whole page, matched by (pond_id, f).
            pond_ids = {self.meta[pond_key(pn, mj)]["pond_id"]
                        for pn, mj, *_ in rows if pond_key(pn, mj) in self.meta}
            persists: dict[tuple[int, str], dict] = {}
            if pond_ids:
                for pid, pf, pst, perr, psa, pfa in self.db.execute(
                    f"SELECT pond_id, f, status, error, started_at, finished_at FROM pond_persist "
                    f"WHERE pond_id IN ({','.join('?' * len(pond_ids))})", tuple(pond_ids),
                ):
                    persists[(pid, pf)] = {"status": pst, "error": perr,
                                           "started_at": psa, "finished_at": pfa}

            runs = []
            for (pname, major, version, pv_id, f, started_at, finished_at, status, error, tb, superseded_by,
                 pk_mem, mn_mem, lo_mem, pk_cpu, mn_cpu, lo_cpu, run_place) in rows:
                key = pond_key(pname, major)
                run = {
                    "pond": pname, "major": major, "id": key, "version": version, "f": f,
                    "started_at": started_at, "finished_at": finished_at, "status": status,
                    "error": error, "traceback": tb,
                    # A ``superseded`` Run: the freshness of the later Run that did its work (see _close_abandoned_runs).
                    "superseded_by": superseded_by,
                    # null = no mirror recorded for this run: no cloud, a remote direct-to-plane Duck,
                    # or the async mirror hasn't completed/coalesced past this f yet.
                    "persist": persists.get((self.meta.get(key, {}).get("pond_id"), f)),
                    "peak_memory_bytes": pk_mem,
                    "mean_memory_bytes": mn_mem,
                    "min_memory_bytes": lo_mem,
                    "peak_cpu_percent": pk_cpu,
                    "mean_cpu_percent": mn_cpu,
                    "min_cpu_percent": lo_cpu,
                    "run_place": run_place,
                }
                if ripples:
                    rrows = self.db.execute(
                        "SELECT r.name, rr.started_at, rr.finished_at, rr.status, rr.retry, rr.error, rr.traceback "
                        "FROM ripple_run rr JOIN ripple r ON r.id = rr.ripple_id "
                        "WHERE rr.pond_version_id = ? AND rr.f = ? "
                        "ORDER BY COALESCE(rr.finished_at, rr.started_at), rr.retry",
                        (pv_id, f),
                    ).fetchall()
                    run["ripples"] = [
                        {"ripple": rn, "started_at": rsa, "finished_at": rfa, "status": rst,
                         "retry": rt, "error": rerr, "traceback": rtb}
                        for (rn, rsa, rfa, rst, rt, rerr, rtb) in rrows
                    ]
                runs.append(run)
            return runs


_APP_SCALE_COLUMNS = ("min_instances", "max_instances", "concurrency", "connections", "requests", "cpu", "memory",
                      "load", "hold_count", "hold_until")


def _records_on_loopback(records) -> bool:
    from .records import is_loopback

    return is_loopback(records.listen)
