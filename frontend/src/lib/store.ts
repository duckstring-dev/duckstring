import { create } from 'zustand';
import type {
  PondId,
  RippleId,
  Pond,
  Ripple,
  NodeView,
  RefreshView,
  TapView,
  PondInfo,
  ViewPayload,
  PondRun,
  WindowRow,
} from './types';
import {
  fetchCloudSettings,
  fetchStatus,
  fetchView,
  fetchRuns,
  fetchWindows,
  postTrigger,
  refreshNow,
  addRefresh,
  removeRefresh,
  rebuildPond,
  type AddRefreshBody,
  batchPonds,
  BATCH_OPS,
  type BatchOp,
  clearFailure,
  setBudget,
  setDuck,
  addWindow,
  removeWindow,
  controlSpout,
  addSpout as apiAddSpout,
  removeSpout as apiRemoveSpout,
  signIn,
  signOut as apiSignOut,
  UnauthorizedError,
  type AccessLevel,
  type CloudGate,
  type DuckOverrideBody,
  type StatusPayload,
  type RawPond,
  type RawRipple,
  type RawPondRun,
  type RawWindow,
  type AddWindowBody,
} from './api';

// ─── Payload → view-model transforms ─────────────────────────────────────────

// Parse a backend timestamp to ms. Most are tz-aware ISO, but SQLite `datetime('now')` defaults are
// naive UTC ("YYYY-MM-DD HH:MM:SS"); a bare Date.parse would read those as *local* time. Normalise:
// space→T and append 'Z' when no offset is present, so everything is interpreted as UTC.
export function parseTs(ts: string | null): number {
  if (!ts) return 0;
  const s = ts.includes('T') ? ts : ts.replace(' ', 'T');
  const hasTz = /([zZ]|[+-]\d{2}:?\d{2})$/.test(s);
  return Date.parse(hasTz ? s : `${s}Z`);
}

const isoToMs = (iso: string | null): number => parseTs(iso);
const isoToMsOrNull = (iso: string | null): number | null => (iso ? parseTs(iso) : null);

function nodeView(n: RawPond | RawRipple, dMs: number): NodeView {
  const activeRuns = 'active_runs' in n && Array.isArray(n.active_runs)
    ? n.active_runs
        .map((r) => ({ f: r.f, startedAt: parseTs(r.started_at) }))
        .filter((r) => r.startedAt > 0)
    : undefined;
  return {
    status: n.status,
    startF: isoToMs(n.start_f),
    startedAt: 'started_at' in n ? isoToMsOrNull(n.started_at ?? null) : null,
    activeRuns,
    endF: isoToMs(n.end_f),
    demandF: isoToMsOrNull(n.demand_f),
    runsStarted: n.gen,
    runsCompleted: n.runs_completed,
    dMs,
  };
}

export function mapRun(r: RawPondRun): PondRun {
  return {
    pond: r.pond,
    id: r.id,
    major: r.major,
    version: r.version,
    f: r.f,
    startedAt: r.started_at,
    finishedAt: r.finished_at,
    status: r.status,
    error: r.error,
    traceback: r.traceback,
    supersededBy: r.superseded_by ?? null,
    persist: r.persist
      ? { status: r.persist.status, error: r.persist.error,
          startedAt: r.persist.started_at, finishedAt: r.persist.finished_at }
      : r.persist,
    peakMemoryBytes: r.peak_memory_bytes ?? null,
    meanMemoryBytes: r.mean_memory_bytes ?? null,
    minMemoryBytes: r.min_memory_bytes ?? null,
    peakCpuPercent: r.peak_cpu_percent ?? null,
    meanCpuPercent: r.mean_cpu_percent ?? null,
    minCpuPercent: r.min_cpu_percent ?? null,
    runPlace: r.run_place ?? null,
    ripples: r.ripples?.map((rr) => ({
      ripple: rr.ripple,
      startedAt: rr.started_at,
      finishedAt: rr.finished_at,
      status: rr.status,
      retry: rr.retry,
      error: rr.error,
      traceback: rr.traceback,
    })),
  };
}

function mapWindow(w: RawWindow): WindowRow {
  return {
    name: w.name,
    startAnchor: w.start_anchor,
    durationSeconds: w.duration_seconds,
    freqUnit: w.freq_unit,
    freqInterval: w.freq_interval,
    validDays: w.valid_days,
    untilTime: w.until_time,
  };
}

const LEVEL_RANK: Record<AccessLevel, number> = { read: 1, demand: 2, full: 3 };

/** Whether `level` meets `required` on the read ⊂ demand ⊂ full ladder. */
export function atLeast(level: AccessLevel, required: AccessLevel): boolean {
  return LEVEL_RANK[level] >= LEVEL_RANK[required];
}

import { computePipelines } from './pipelines';

const AUTO_COLLAPSE_THRESHOLD = 8;

function collapseStorageKey(catchmentId: string | null | undefined): string {
  return `duckstring.collapsed.${catchmentId || 'default'}`;
}

function loadSavedCollapsed(catchmentId: string | null | undefined): Record<PondId, boolean> | null {
  try {
    const raw = window.localStorage.getItem(collapseStorageKey(catchmentId));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? (parsed as Record<PondId, boolean>) : null;
  } catch {
    return null;
  }
}

const ALL_PIPELINES_SENTINEL = '__all__';

function pipelineStorageKey(catchmentId: string | null | undefined): string {
  return `duckstring.pipeline.${catchmentId || 'default'}`;
}

function loadSavedPipeline(catchmentId: string | null | undefined): string | null {
  try {
    return window.localStorage.getItem(pipelineStorageKey(catchmentId));
  } catch {
    return null;
  }
}

function savePipeline(catchmentId: string | null | undefined, pipelineId: string | null): void {
  try {
    window.localStorage.setItem(
      pipelineStorageKey(catchmentId),
      pipelineId === null ? ALL_PIPELINES_SENTINEL : pipelineId,
    );
  } catch {
    /* ignore storage failures */
  }
}

/**
 * Decide which pipeline to show on first load for a Catchment:
 * - If the user previously chose "All" (`__all__`), honor it (`null`).
 * - If the user previously chose a specific pipeline that still exists, restore it.
 * - Otherwise, when 2+ disconnected pipelines exist, focus the first (largest) pipeline so the
 *   canvas isn't overloaded; when 0 or 1 exists, show all (`null`).
 */
export function resolveInitialPipeline(
  groups: { id: string }[],
  saved: string | null,
): string | null {
  if (groups.length <= 1) return null;
  if (saved === ALL_PIPELINES_SENTINEL) return null;
  if (saved && groups.some((g) => g.id === saved)) return saved;
  return groups[0].id;
}

function saveCollapsed(catchmentId: string | null | undefined, map: Record<PondId, boolean>): void {
  try {
    window.localStorage.setItem(collapseStorageKey(catchmentId), JSON.stringify(map));
  } catch {
    /* ignore storage failures */
  }
}

function shallowEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) if (!shallowEqual(a[i], b[i])) return false;
    return true;
  }
  const ka = Object.keys(a as Record<string, unknown>);
  const kb = Object.keys(b as Record<string, unknown>);
  if (ka.length !== kb.length) return false;
  for (const k of ka) {
    if (!Object.prototype.hasOwnProperty.call(b, k)) return false;
    if (!shallowEqual((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k])) return false;
  }
  return true;
}

function reuseRecord<T>(prev: Record<string, T>, next: Record<string, T>): Record<string, T> {
  const nextKeys = Object.keys(next);
  const prevKeys = Object.keys(prev);
  let allSame = nextKeys.length === prevKeys.length;
  const out: Record<string, T> = {};
  for (const k of nextKeys) {
    if (Object.prototype.hasOwnProperty.call(prev, k) && shallowEqual(prev[k], next[k])) {
      out[k] = prev[k];
    } else {
      out[k] = next[k];
      allSame = false;
    }
  }
  return allSame ? prev : out;
}

interface StatusSlice {
  catchment: { id: string | null; name: string | null } | null;
  accessLevel: AccessLevel;
  signedIn: boolean; // signed in with this browser's session cookie (Options offers Sign out)
  cloud: CloudGate | null; // the cloud-enable gate (remote data root + AWS creds); null until first /status
  ponds: Record<PondId, Pond>;
  ripples: Record<RippleId, Ripple>;
  pondRippleIds: Record<PondId, RippleId[]>; // precomputed ripple ids per Pond (O(1) in PondNode)
  pondViews: Record<PondId, NodeView>;
  rippleViews: Record<RippleId, NodeView>;
  pondInfo: Record<PondId, PondInfo>;
  refreshes: Record<PondId, RefreshView[]>; // recurring Refreshes per Pond (only Ponds that have any)
  taps: Record<PondId, TapView[]>; // Taps per Pond (only Ponds that have any)
}

function transformStatus(
  payload: StatusPayload,
  prev?: Pick<StatusSlice, 'ponds' | 'ripples' | 'pondRippleIds' | 'pondViews' | 'rippleViews' | 'pondInfo' | 'refreshes' | 'taps'>,
): Omit<StatusSlice, 'cloud'> {
  const ponds: Record<PondId, Pond> = {};
  const ripples: Record<RippleId, Ripple> = {};
  const pondRippleIds: Record<PondId, RippleId[]> = {};
  const pondViews: Record<PondId, NodeView> = {};
  const rippleViews: Record<RippleId, NodeView> = {};
  const pondInfo: Record<PondId, PondInfo> = {};
  const refreshes: Record<PondId, RefreshView[]> = {};
  const taps: Record<PondId, TapView[]> = {};

  // A Pond Draw only earns a node if a local Pond actually sources from it — an unconsumed Draw (e.g.
  // from `duct create --sync` drawing more than this Catchment uses) is noise, so hide it.
  const consumed = new Set<PondId>(payload.edges.map(([src]) => src));

  for (const p of payload.ponds) {
    if (p.is_draw && !consumed.has(p.id)) continue;
    ponds[p.id] = {
      id: p.id, name: p.name, kind: p.kind,
      isDraw: p.is_draw ?? false, isSpout: p.is_spout ?? false, isPuddle: p.is_puddle ?? false, dbt: p.dbt ?? false, isApp: p.is_app ?? false,
      isCopy: p.is_copy ?? false, sources: [], external: p.external ?? [],
    };
    pondInfo[p.id] = {
      version: p.version,
      major: p.major,
      kind: p.kind,
      hasTables: p.has_tables ?? false,
      hasObjects: p.has_objects ?? false,
      isFailed: p.is_failed,
      isBlocked: p.is_blocked,
      blockedReason: p.blocked_reason ?? null,
      isKilled: p.is_killed,
      rebuildPending: p.rebuild_pending ?? false,
      repairing: p.repairing ?? false,
      failedF: p.failed_f,
      failures: p.failures,
      missingSources: p.missing_sources ?? [],
      blockedBy: p.blocked_by ?? [],
      error: p.error,
      failureKind: p.failure_kind ?? null,
      memory: p.memory ? {
        slots: p.memory.slots,
        of: p.memory.of,
        need: p.memory.need,
        position: p.memory.position,
        waitingSince: isoToMsOrNull(p.memory.waiting_since ?? null),
        declaredBytes: p.memory.declared_bytes ?? null,
        overrideBytes: p.memory.override_bytes ?? null,
        effectiveBytes: p.memory.effective_bytes ?? null,
        slotBytes: p.memory.slot_bytes ?? null,
      } : null,
      immediateRetries: p.immediate_retries,
      sourceRetries: p.source_retries,
      duck: p.duck ?? null,
      flockError: p.flock_error ?? null,
      spout: p.spout ?? null,
      app: p.app ? {
        path: p.app.path, deployedAt: p.app.deployed_at, idleTimeoutS: p.app.idle_timeout_s,
        records: p.app.records ?? false, media: p.app.media ?? false, dataState: p.app.data_state ?? null,
        instance: p.app.instance ? {
          id: p.app.instance.id, startedAt: p.app.instance.started_at, readyAt: p.app.instance.ready_at,
          active: p.app.instance.active, idleAt: p.app.instance.idle_at, count: p.app.instance.count ?? 1,
          elsewhere: p.app.instance.elsewhere ?? 0, pressed: p.app.instance.pressed ?? null,
        } : null,
      } : null,
    };
    pondViews[p.id] = nodeView(p, p.d_ms);
    if (p.refreshes?.length) {
      refreshes[p.id] = p.refreshes.map((r) => ({
        name: r.name, everyMs: r.every_ms, continuous: r.continuous, start: r.start, days: r.days, until: r.until,
        nextDue: isoToMsOrNull(r.next_due),
      }));
    }
    if (p.taps?.length) {
      taps[p.id] = p.taps.map((t) => ({
        name: t.name, freshWithinMs: t.fresh_within_ms,
        lastQueryAt: isoToMsOrNull(t.last_query_at), queryCount: t.query_count, refreshCount: t.refresh_count,
      }));
    }

    // A Draw's "draw" ripple, a Spout's "egress" ripple and an App's "serve" ripple are internal mechanisms,
    // not worth rendering. Skip them; the node shows bare (its running/idle/failed state is pond-level).
    if (!p.is_draw && !p.is_spout && !p.is_app && !p.is_copy && p.ripples.length > 0) {
      const rids: RippleId[] = [];
      for (const r of p.ripples) {
        const eid = `${p.id}.${r.name}`;
        rids.push(eid);
        ripples[eid] = { id: eid, pondId: p.id, name: r.name, parents: [] };
        rippleViews[eid] = nodeView(r, 0);
      }
      pondRippleIds[p.id] = rids;
      // ripple_edges are [sourceName, sinkName] within the Pond → sink.parents includes source.
      for (const [src, snk] of p.ripple_edges) {
        ripples[`${p.id}.${snk}`]?.parents.push(`${p.id}.${src}`);
      }
    }
  }
  // Pond sources from inter-Pond edges [sourceId, sinkId] (pond keys).
  for (const [src, snk] of payload.edges) {
    ponds[snk]?.sources.push(src);
  }

  return {
    catchment: payload.catchment ?? null,
    // Default to 'full' when absent — keeps an open/unauthed Catchment (and any transitional backend)
    // showing every control, matching pre-ladder behaviour.
    accessLevel: payload.access_level ?? 'full',
    signedIn: payload.signed_in ?? false,
    // Structural sharing: unchanged items reuse prior object references so large DAGs only re-render what moved.
    ponds: prev ? reuseRecord(prev.ponds, ponds) : ponds,
    ripples: prev ? reuseRecord(prev.ripples, ripples) : ripples,
    pondRippleIds: prev ? reuseRecord(prev.pondRippleIds, pondRippleIds) : pondRippleIds,
    pondViews: prev ? reuseRecord(prev.pondViews, pondViews) : pondViews,
    rippleViews: prev ? reuseRecord(prev.rippleViews, rippleViews) : rippleViews,
    pondInfo: prev ? reuseRecord(prev.pondInfo, pondInfo) : pondInfo,
    refreshes: prev ? reuseRecord(prev.refreshes, refreshes) : refreshes,
    taps: prev ? reuseRecord(prev.taps, taps) : taps,
  };
}

// ─── Store ───────────────────────────────────────────────────────────────────

export interface RunFilters {
  lineage: boolean; // include the selected Pond's upstream sources (default on)
  ripples: boolean; // nest Ripple Runs under each Pond Run (default off)
}

export interface LiveState extends StatusSlice {
  now: number;
  connected: boolean;
  error: string | null;
  lineage: ViewPayload | null; // upstream Catchments + duct edges, for the lineage overlay
  statusVersion: number | null; // last seen engine-state version; drives the /api/status long-poll
  needsKey: boolean; // the Catchment answered 401 — show the API-key prompt

  selectedPondId: PondId | null;
  selectedRippleId: RippleId | null;
  hoveredPondId: PondId | null;
  setHoveredPond(id: PondId | null): void;

  // Disconnected subgraph navigator: null = show all pipelines; string = PipelineGroup.id.
  selectedPipelineId: string | null;
  pipelineInitializedFor: string | null;
  setSelectedPipeline(id: string | null): void;

  // Smooth pan/zoom focus trigger (incrementing seq so jumping to the same Pond twice still centers).
  focusRequest: { nodeId: string; seq: number } | null;
  jumpToPond(id: PondId): void;
  jumpToRipple(id: RippleId): void;

  // Collapsed Ponds hide their Ripples/Trickles in the canvas (header-only). Purely client-side view
  // state — keyed by pond id, `true` = collapsed. Auto-collapses above 8 Ponds on first load.
  collapsedPonds: Record<PondId, boolean>;
  collapseInitializedFor: string | null;
  toggleCollapse(id: PondId): void;
  setAllCollapsed(collapsed: boolean): void;

  // The Pond whose exported tables are open in the full-screen data viewer (null = closed). The modal
  // owns its own table-selection / SQL / windowing state; the store just tracks the target.
  catalogOpen: boolean;
  setCatalogOpen(open: boolean): void;
  dataViewerPondId: PondId | null;
  openDataViewer(id: PondId): void;
  closeDataViewer(): void;

  runs: PondRun[]; // run-history feed (filtered by selection + filters)
  selectedRun: PondRun | null; // the run open in the detail pane (enriched with ripples on select)
  runFilters: RunFilters;
  runLimit: number; // size of the live window the feed fetches; grows as the user scrolls
  runsAtEnd: boolean; // the window reached the oldest available run (fewer rows than asked)
  loadingMore: boolean; // a scroll-triggered window growth is in flight
  selectedPondRuns: PondRun[]; // the selected Pond's own runs (with ripples), for the trace charts
  windowsByPond: Record<PondId, WindowRow[]>;

  refresh(): Promise<void>;
  refreshRuns(autoSelectFailed?: boolean): Promise<void>;
  refreshCloud(): Promise<void>;  // the cloud gate on its own slow poll (off the ~1 s status loop)
  submitApiKey(key: string): Promise<void>;
  signOut(): Promise<void>;
  refreshWindows(pond: PondId): Promise<void>;
  refreshRunDetail(): Promise<void>;
  setRunFilter(key: keyof RunFilters, value: boolean): void;
  loadMoreRuns(): void;
  selectRun(run: PondRun | null): void;

  selectPond(id: PondId | null): void;
  selectRipple(id: RippleId | null): void;
  clearSelection(): void;

  refreshNow(pond: PondId, freshWithinMs?: number): Promise<void>;
  addRefresh(pond: PondId, body: AddRefreshBody): Promise<void>;
  removeRefresh(pond: PondId, name: string): Promise<void>;

  wake(pond: PondId): Promise<void>;
  sleep(pond: PondId, upstream?: boolean): Promise<void>;
  force(pond: PondId): Promise<void>;
  kill(pond: PondId): Promise<void>;
  restartApp(pond: PondId): Promise<void>;
  rebuildPond(pond: PondId, clear?: boolean): Promise<void>;
  resetPond(pond: PondId): Promise<void>;

  // Selector: a canvas selection mode that applies a set of operations to a set of Ponds (Pond Actions).
  // Phase 'select' picks the Ponds on the canvas; phase 'ops' picks the operations to apply.
  selectorMode: boolean;
  selectorPhase: 'select' | 'ops';
  selectorScope: PondId[];
  selectorOps: BatchOp[];
  selectorError: string | null;
  enterSelector(): void;
  exitSelector(): void;
  toggleSelect(id: PondId): void;
  selectAll(): void;
  selectTree(): void;
  selectBetween(): void;
  addDownstream(): void;
  clearSelectorScope(): void;
  setSelectorPhase(phase: 'select' | 'ops'): void;
  toggleOp(op: BatchOp): void;
  submitBatch(confirm: string | null): Promise<void>;

  clearFailure(pond: PondId): Promise<void>;
  setBudget(pond: PondId, immediateRetries: number, sourceRetries: number): Promise<void>;
  setDuck(pond: PondId, body: DuckOverrideBody): Promise<void>;

  addWindow(pond: PondId, body: AddWindowBody): Promise<void>;
  removeWindow(pond: PondId, name: string): Promise<void>;

  spoutControl(spoutId: PondId, action: string): Promise<void>;
  removeSpout(spoutId: PondId): Promise<void>;
  addSpout(
    sourceId: PondId,
    body: { destination: string; name?: string | null; table?: string | null; mode?: string },
  ): Promise<{ name: string }>;
}

// Run-history feed window: starts at one page, grows by a page per scroll-to-bottom, hard-capped
// (matches the backend /api/runs clamp). The poll always fetches the current window, so payloads
// stay small until the user scrolls deep.
const RUN_PAGE = 100;
const RUN_MAX = 1000;

// The Pond a run-history / chart query should focus on: an explicitly selected Pond, or the Pond
// owning a selected Ripple.
function focusPond(s: LiveState): PondId | null {
  if (s.selectedPondId) return s.selectedPondId;
  if (s.selectedRippleId) return s.ripples[s.selectedRippleId]?.pondId ?? null;
  return null;
}

// Identity of a Pond Run (newest history can re-fetch the same run to keep the detail pane live).
export function runKey(r: PondRun): string {
  return `${r.id}::${r.version}::${r.f}`;
}

// The pond topology as adjacency lists, for the Selector's expansion helpers (children = ponds that
// list me as a source; parents = my sources).
function graphOf(ponds: Record<PondId, Pond>): { children: Record<string, string[]>; parents: Record<string, string[]> } {
  const children: Record<string, string[]> = {};
  const parents: Record<string, string[]> = {};
  for (const p of Object.values(ponds)) {
    parents[p.id] = [...p.sources];
    for (const src of p.sources) (children[src] ??= []).push(p.id);
  }
  return { children, parents };
}

// The reachable-set closure from `seeds` over adjacency `adj`, including the seeds themselves.
function closure(seeds: PondId[], adj: Record<string, string[]>): Set<string> {
  const out = new Set<string>(seeds);
  const stack = [...seeds];
  while (stack.length) {
    for (const nxt of adj[stack.pop()!] ?? []) if (!out.has(nxt)) { out.add(nxt); stack.push(nxt); }
  }
  return out;
}

export const useLiveStore = create<LiveState>((set, get) => ({
  catchment: null,
  accessLevel: 'full', // until the first /api/status; open Catchments stay 'full'
  signedIn: false,
  cloud: null,
  ponds: {},
  ripples: {},
  pondRippleIds: {},
  pondViews: {},
  rippleViews: {},
  pondInfo: {},
  refreshes: {},
  taps: {},
  now: Date.now(),
  connected: false,
  error: null,
  needsKey: false,

  selectedPondId: null,
  selectedRippleId: null,
  hoveredPondId: null,
  setHoveredPond: (id) => set((s) => (s.hoveredPondId === id ? s : { hoveredPondId: id })),
  selectedPipelineId: null,
  pipelineInitializedFor: null,
  setSelectedPipeline: (id) => {
    const s = get();
    const key = s.catchment?.id || s.catchment?.name;
    savePipeline(key, id);
    let dropSelection = false;
    if (id !== null && s.selectedPondId) {
      const groups = computePipelines(s.ponds);
      const target = groups.find((g) => g.id === id);
      if (target && !target.pondIds.includes(s.selectedPondId)) {
        dropSelection = true;
      }
    }
    set({
      selectedPipelineId: id,
      hoveredPondId: null,
      ...(dropSelection
        ? { selectedPondId: null, selectedRippleId: null, selectedRun: null, selectedPondRuns: [] }
        : {}),
    });
    if (dropSelection) void get().refreshRuns();
  },
  focusRequest: null,
  collapsedPonds: {},
  collapseInitializedFor: null,
  catalogOpen: false,
  setCatalogOpen: (open) => set({ catalogOpen: open }),
  dataViewerPondId: null,

  runs: [],
  selectedRun: null,
  runFilters: { lineage: true, ripples: false },
  runLimit: RUN_PAGE,
  runsAtEnd: false,
  loadingMore: false,
  selectedPondRuns: [],
  windowsByPond: {},
  lineage: null,
  statusVersion: null,

  async refreshCloud() {
    // The cloud gate changes rarely and its backend checks (secret store, env, the TTL-throttled STS
    // refresh) don't belong on the engine-state hot path — so it rides its own slow poll. Failures leave
    // the last good value (and never disturb the status loop).
    try {
      set({ cloud: await fetchCloudSettings() });
    } catch {
      /* keep the last cloud gate */
    }
  },

  async refresh() {
    let payload;
    try {
      // Long-poll: holds until the engine state moves past the version we last saw (or a heartbeat),
      // so this resolves the instant anything changes rather than on a fixed timer.
      payload = await fetchStatus(get().statusVersion ?? undefined);
    } catch (e) {
      if (e instanceof UnauthorizedError) {
        set({ connected: false, needsKey: true, error: null });
      } else {
        set({ connected: false, error: e instanceof Error ? e.message : String(e) });
      }
      return; // if the Catchment is unreachable, skip the dependent fetches this tick
    }

    // The state just changed → fetch the lineage fresh (after the gate, not concurrently, so it
    // reflects the post-change state). Non-critical: keep the last good one on failure.
    let lineage = get().lineage;
    try {
      lineage = await fetchView();
    } catch {
      /* leave the last lineage in place */
    }
    const cur = get();
    const next = transformStatus(payload, cur);
    const catchmentKey = next.catchment?.id || next.catchment?.name || 'default';

    // Initialize collapse state once per Catchment: restore user preference from localStorage,
    // otherwise auto-collapse all Ponds with Ripples when the Catchment has more than 8 Ponds.
    let collapsedPatch: Partial<LiveState> = {};
    if (cur.collapseInitializedFor !== catchmentKey && Object.keys(next.ponds).length > 0) {
      const saved = loadSavedCollapsed(catchmentKey);
      if (saved) {
        collapsedPatch = { collapsedPonds: saved, collapseInitializedFor: catchmentKey };
      } else {
        const auto: Record<PondId, boolean> = {};
        if (Object.keys(next.ponds).length > AUTO_COLLAPSE_THRESHOLD) {
          for (const pid of Object.keys(next.pondRippleIds)) auto[pid] = true;
        }
        collapsedPatch = { collapsedPonds: auto, collapseInitializedFor: catchmentKey };
      }
    }

    // Initialize pipeline selection once per Catchment: restore browser preference (including "All"),
    // otherwise default to the first (largest) pipeline whenever 2+ disconnected pipelines exist.
    let pipelinePatch: Partial<LiveState> = {};
    if (Object.keys(next.ponds).length > 0) {
      const groups = computePipelines(next.ponds);
      if (cur.pipelineInitializedFor !== catchmentKey) {
        const savedPipe = loadSavedPipeline(catchmentKey);
        pipelinePatch = {
          selectedPipelineId: resolveInitialPipeline(groups, savedPipe),
          pipelineInitializedFor: catchmentKey,
        };
      } else if (cur.selectedPipelineId && !groups.some((g) => g.id === cur.selectedPipelineId)) {
        pipelinePatch = {
          selectedPipelineId: groups.length > 1 ? groups[0].id : null,
        };
      }
    }

    // Drop a selection whose Pond has vanished (e.g. it was just removed) so the Sidebar doesn't hold a
    // ghost and the canvas re-frames to what's left.
    const sel = cur.selectedPondId;
    const cleared = sel && !next.ponds[sel]
      ? { selectedPondId: null, selectedRippleId: null }
      : {};
    set({
      ...next, ...collapsedPatch, ...pipelinePatch, ...cleared, lineage, statusVersion: payload.version,
      now: Date.now(), connected: true, error: null, needsKey: false,
    });

    await get().refreshRuns();
  },

  async refreshRuns(autoSelectFailed = false) {
    const s = get();
    const pond = focusPond(s);
    const limit = s.runLimit;
    try {
      const [feed, ownRuns] = await Promise.all([
        fetchRuns({ pond, lineage: s.runFilters.lineage, ripples: s.runFilters.ripples, limit }),
        pond ? fetchRuns({ pond, lineage: false, ripples: true, limit: 60 }) : Promise.resolve([]),
      ]);
      const mappedFeed = feed.map(mapRun);
      const mappedOwn = ownRuns.map(mapRun);
      let nextSelectedRun = get().selectedRun;
      if (autoSelectFailed && pond && get().pondInfo[pond]?.isFailed) {
        const latestFailed = mappedOwn.find((r) => r.status === 'failed');
        if (latestFailed) nextSelectedRun = latestFailed;
      }
      set({
        runs: mappedFeed,
        selectedPondRuns: mappedOwn,
        runsAtEnd: feed.length < limit || limit >= RUN_MAX,
        ...(nextSelectedRun !== get().selectedRun ? { selectedRun: nextSelectedRun } : {}),
      });
    } catch {
      /* history is non-critical; leave the last good feed in place */
    }
    if (get().selectedRun) void get().refreshRunDetail(); // keep the open detail live as it runs/retries
  },

  async submitApiKey(key: string) {
    if (!key.trim()) return;
    try {
      if (!(await signIn(key.trim()))) return; // refused: the prompt stays up
    } catch (e) {
      set({ error: e instanceof Error ? e.message : String(e) });
      return;
    }
    await get().refresh();
  },

  async signOut() {
    try {
      await apiSignOut();
    } finally {
      set({ connected: false, needsKey: true, signedIn: false });
    }
  },

  async refreshRunDetail() {
    const sel = get().selectedRun;
    if (!sel) return;
    try {
      // The feed may not carry ripples; fetch this run's own Pond history (with ripples) and match it.
      const rows = await fetchRuns({ pond: sel.id, lineage: false, ripples: true, limit: 200 });
      const found = rows.map(mapRun).find((r) => runKey(r) === runKey(sel));
      const still = get().selectedRun;
      if (found && still && runKey(still) === runKey(found)) set({ selectedRun: found });
    } catch {
      /* detail is non-critical */
    }
  },

  async refreshWindows(pond) {
    try {
      const windows = await fetchWindows(pond);
      set((s) => ({ windowsByPond: { ...s.windowsByPond, [pond]: windows.map(mapWindow) } }));
    } catch {
      /* ignore */
    }
  },

  setRunFilter(key, value) {
    // Changing the feed resets the scroll window to the first page.
    set((s) => ({ runFilters: { ...s.runFilters, [key]: value }, runLimit: RUN_PAGE, runsAtEnd: false }));
    void get().refreshRuns();
  },

  loadMoreRuns() {
    const s = get();
    if (s.loadingMore || s.runsAtEnd || s.runLimit >= RUN_MAX) return;
    set({ loadingMore: true, runLimit: Math.min(s.runLimit + RUN_PAGE, RUN_MAX) });
    void get().refreshRuns().finally(() => set({ loadingMore: false }));
  },

  selectRun(run) {
    set({ selectedRun: run });
    if (run) void get().refreshRunDetail();
  },

  selectPond(id) {
    set({
      selectedPondId: id,
      selectedRippleId: null,
      selectedRun: null,
      hoveredPondId: null,
      selectedPondRuns: [],
      runLimit: RUN_PAGE,
      runsAtEnd: false,
    });
    // Windows live on Inlets (batch availability) and on Spouts (delivery throttle).
    if (id && (get().ponds[id]?.sources.length === 0 || get().ponds[id]?.isSpout)) void get().refreshWindows(id);
    void get().refreshRuns(true);
  },
  selectRipple(id) {
    const pondId = id ? get().ripples[id]?.pondId ?? null : null;
    set({
      selectedRippleId: id,
      selectedPondId: pondId,
      selectedRun: null,
      hoveredPondId: null,
      selectedPondRuns: [],
      runLimit: RUN_PAGE,
      runsAtEnd: false,
    });
    void get().refreshRuns();
  },
  clearSelection() {
    set({
      selectedPondId: null,
      selectedRippleId: null,
      selectedRun: null,
      hoveredPondId: null,
      selectedPondRuns: [],
      runLimit: RUN_PAGE,
      runsAtEnd: false,
    });
    void get().refreshRuns();
  },

  jumpToPond(id) {
    const s = get();
    if (!s.ponds[id]) return;
    // If filtered to a pipeline that doesn't contain this Pond, switch to the Pond's pipeline.
    let nextPipeline = s.selectedPipelineId;
    if (nextPipeline) {
      const groups = computePipelines(s.ponds);
      const cur = groups.find((g) => g.id === nextPipeline);
      if (!cur || !cur.pondIds.includes(id)) {
        const target = groups.find((g) => g.pondIds.includes(id));
        nextPipeline = target ? target.id : null;
        savePipeline(s.catchment?.id || s.catchment?.name, nextPipeline);
      }
    }
    const seq = (s.focusRequest?.seq ?? 0) + 1;
    set({ selectedPipelineId: nextPipeline, focusRequest: { nodeId: id, seq } });
    get().selectPond(id);
  },

  jumpToRipple(id) {
    const s = get();
    const r = s.ripples[id];
    if (!r) return;
    // Expand the parent Pond so the Ripple is visible on the canvas.
    if (s.collapsedPonds[r.pondId]) {
      const nextCollapsed = { ...s.collapsedPonds, [r.pondId]: false };
      saveCollapsed(s.catchment?.id || s.catchment?.name, nextCollapsed);
      set({ collapsedPonds: nextCollapsed });
    }
    let nextPipeline = get().selectedPipelineId;
    if (nextPipeline) {
      const groups = computePipelines(get().ponds);
      const cur = groups.find((g) => g.id === nextPipeline);
      if (!cur || !cur.pondIds.includes(r.pondId)) {
        const target = groups.find((g) => g.pondIds.includes(r.pondId));
        nextPipeline = target ? target.id : null;
        savePipeline(s.catchment?.id || s.catchment?.name, nextPipeline);
      }
    }
    const seq = (get().focusRequest?.seq ?? 0) + 1;
    set({ selectedPipelineId: nextPipeline, focusRequest: { nodeId: id, seq } });
    get().selectRipple(id);
  },

  toggleCollapse(id) {
    set((s) => {
      const next = { ...s.collapsedPonds, [id]: !s.collapsedPonds[id] };
      saveCollapsed(s.catchment?.id || s.catchment?.name, next);
      return { collapsedPonds: next };
    });
  },
  openDataViewer(id) {
    set({ dataViewerPondId: id });
  },
  closeDataViewer() {
    set({ dataViewerPondId: null });
  },
  setAllCollapsed(collapsed) {
    const s = get();
    const next: Record<PondId, boolean> = {};
    if (collapsed) {
      for (const pid of Object.keys(s.pondRippleIds)) next[pid] = true;
    }
    saveCollapsed(s.catchment?.id || s.catchment?.name, next);
    set({ collapsedPonds: next });
  },

  refreshNow: (pond, freshWithinMs) => act(get, set, () => refreshNow(pond, freshWithinMs)),
  addRefresh: (pond, body) => act(get, set, () => addRefresh(pond, body)),
  removeRefresh: (pond, name) => act(get, set, () => removeRefresh(pond, name)),

  wake: (pond) => act(get, set, () => postTrigger(pond, 'wake')),
  sleep: (pond, upstream = false) => act(get, set, () => postTrigger(pond, 'sleep', { upstream })),
  force: (pond) => act(get, set, () => postTrigger(pond, 'force')),
  kill: (pond) => act(get, set, () => postTrigger(pond, 'kill')),
  restartApp: (pond) => act(get, set, () => postTrigger(pond, 'app/restart')),
  rebuildPond: (pond, clear = false) => act(get, set, () => rebuildPond(pond, clear)),
  resetPond: (pond) => act(get, set, () => postTrigger(pond, 'reset')),

  selectorMode: false,
  selectorPhase: 'select',
  selectorScope: [],
  selectorOps: [],
  selectorError: null,
  enterSelector: () => set({ selectorMode: true, selectorPhase: 'select', selectorScope: [], selectorOps: [], selectorError: null }),
  exitSelector: () => set({ selectorMode: false, selectorPhase: 'select', selectorScope: [], selectorOps: [], selectorError: null }),
  toggleSelect: (id) =>
    set((s) => ({
      selectorError: null,
      selectorScope: s.selectorScope.includes(id)
        ? s.selectorScope.filter((x) => x !== id)
        : [...s.selectorScope, id],
    })),
  // All targetable Ponds (Spouts/Draws have no local output — excluded from bulk ops).
  selectAll: () =>
    set((s) => ({
      selectorScope: Object.values(s.ponds).filter((p) => !p.isSpout && !p.isDraw).map((p) => p.id),
      selectorError: null,
    })),
  addDownstream: () =>
    set((s) => {
      const { children } = graphOf(s.ponds);
      return { selectorScope: [...closure(s.selectorScope, children)], selectorError: null };
    }),
  // Weakly-connected component(s) of the selection: undirected reachability over source edges.
  selectTree: () =>
    set((s) => {
      const { children, parents } = graphOf(s.ponds);
      const undirected: Record<string, string[]> = {};
      for (const id of Object.keys(s.ponds)) undirected[id] = [...(children[id] ?? []), ...(parents[id] ?? [])];
      return { selectorScope: [...closure(s.selectorScope, undirected)], selectorError: null };
    }),
  // Ponds on a directed path between two selected Ponds: descendants(S) ∩ ancestors(S) (S included).
  selectBetween: () =>
    set((s) => {
      const { children, parents } = graphOf(s.ponds);
      const desc = closure(s.selectorScope, children);
      const anc = closure(s.selectorScope, parents);
      return { selectorScope: [...desc].filter((id) => anc.has(id)), selectorError: null };
    }),
  clearSelectorScope: () => set({ selectorScope: [], selectorError: null }),
  setSelectorPhase: (phase) => set({ selectorPhase: phase, selectorError: null }),
  toggleOp: (op) =>
    set((s) => {
      let ops = s.selectorOps.includes(op) ? s.selectorOps.filter((o) => o !== op) : [...s.selectorOps, op];
      // Constraints: Repair is exclusive with Remove/Reset; Remove implies (and locks on) Reset.
      if (ops.includes('repair')) ops = ops.filter((o) => o !== 'remove' && o !== 'reset');
      if (ops.includes('remove')) {
        ops = ops.filter((o) => o !== 'repair');
        if (!ops.includes('reset')) ops.push('reset');
      }
      return { selectorOps: ops, selectorError: null };
    }),
  submitBatch: async (confirm) => {
    const { selectorScope, selectorOps } = get();
    if (selectorScope.length === 0 || selectorOps.length === 0) return;
    const ordered = BATCH_OPS.filter((o) => selectorOps.includes(o));
    try {
      await batchPonds(selectorScope, ordered, confirm);
      set({ selectorMode: false, selectorPhase: 'select', selectorScope: [], selectorOps: [], selectorError: null });
      await get().refresh();
    } catch (e) {
      set({ selectorError: e instanceof Error ? e.message : 'operation failed' });
    }
  },

  clearFailure: (pond) => act(get, set, () => clearFailure(pond)),
  setBudget: (pond, immediateRetries, sourceRetries) =>
    act(get, set, () => setBudget(pond, immediateRetries, sourceRetries)),
  setDuck: (pond, body) => act(get, set, () => setDuck(pond, body)),

  // Spout control (the standing Wake) — wake/force/sleep/kill/clear/resync on a Spout node id.
  spoutControl: (spoutId, action) => act(get, set, () => controlSpout(spoutId, action)),
  removeSpout: (spoutId) => act(get, set, () => apiRemoveSpout(spoutId)),
  // Add returns the created name (or throws the server detail) so the form can show inline errors;
  // re-polls on success.
  addSpout: async (sourceId, body) => {
    const res = await apiAddSpout(sourceId, body);
    set({ error: null });
    await get().refresh();
    return res;
  },

  addWindow: (pond, body) =>
    act(get, set, async () => {
      await addWindow(pond, body);
      await get().refreshWindows(pond);
    }),
  removeWindow: (pond, name) =>
    act(get, set, async () => {
      await removeWindow(pond, name);
      await get().refreshWindows(pond);
    }),
}));

// Run a control action, surface any error, and immediately re-poll so the UI reflects the result
// without waiting for the next tick.
async function act(
  get: () => LiveState,
  set: (partial: Partial<LiveState>) => void,
  fn: () => Promise<void>,
): Promise<void> {
  try {
    await fn();
    set({ error: null });
    await get().refresh();
  } catch (e) {
    if (e instanceof UnauthorizedError) set({ needsKey: true });
    else set({ error: e instanceof Error ? e.message : String(e) });
  }
}

// ─── Visual helpers (shared by the node components) ──────────────────────────

// Age of a freshness timestamp relative to now, unit-scaled. F=0 (NEVER) → '—'. Two-digit numeric
// part so widths don't jitter as a value crosses 9↔10.
export function formatAge(F: number, now: number): string {
  if (!F) return '—';
  const pad = (n: number) => String(Math.floor(n)).padStart(2, '0');
  const secs = Math.max(0, (now - F) / 1000);
  if (secs < 60) return `${pad(secs)}s`;
  const mins = secs / 60;
  if (mins < 60) return `${pad(mins)}m`;
  const hrs = mins / 60;
  if (hrs < 24) return `${pad(hrs)}h`;
  const days = hrs / 24;
  if (days < 30) return `${pad(days)}d`;
  const months = days / 30;
  if (months < 12) return `${pad(months)}mo`;
  return '>1y';
}

// A staleness bound (ms) as a compact duration in its largest whole unit: 86_400_000 → "1d",
// 5_400_000 → "1.5h", 2_000 → "2s".
export function formatDuration(ms: number): string {
  const s = ms / 1000;
  for (const [label, unit] of [['w', 604800], ['d', 86400], ['h', 3600], ['m', 60], ['s', 1]] as const) {
    if (s >= unit) {
      const v = s / unit;
      return Number.isInteger(v) ? `${v}${label}` : `${v.toFixed(1)}${label}`;
    }
  }
  return `${s}s`;
}

// ─── Semantic palette ────────────────────────────────────────────────────────
// Named by role, not hue, so the values can move without the names lying. pull / push / running form
// a roughly-even triad (they are routinely co-visible and must mutually contrast); success/danger are
// the fixed green/red conventions. THEME_BRAND (the Duckstring colour) IS the running colour and also
// the generic accent.
export const THEME_BRAND = '#06c4e6'; // a pond on a bright day — full-saturation water cyan
export const THEME_RUNNING = THEME_BRAND; // active execution + brand accent
// The lines of a Pond's demand strip: its recurring Refreshes by name, then its Taps.
export function demandLines(refreshes: RefreshView[] | undefined, taps: TapView[] | undefined): string[] {
  return [...(refreshes ?? []).map((r) => r.name), ...(taps ?? []).map((t) => `Tap: ${t.name}`)];
}

export const THEME_DEMAND = '#a3e635'; // demand: a Refresh, a requested freshness, queued — green-yellow
export const THEME_AMBER = '#ee9333'; // run intervals, retries, warnings — warm amber-orange
export const THEME_SUCCESS = '#22c55e'; // success · connected · start · clear (green)
export const THEME_DANGER = '#ef4444'; // stop · failed (red)
export const THEME_BLOCKED = '#991b1b'; // blocked by an upstream failure — a darker, muted red
export const THEME_WAKE = '#15803d'; // Wake — a muted/dark green (the soft "go", vs Force's bright green)

// Node/Ripple demand state → border colour. Failed/killed/blocked (Ponds) take precedence in the
// backend's status string, so they map straight through here.
export const STATE_COLORS: Record<string, string> = {
  running: THEME_RUNNING,
  queued: THEME_DEMAND,
  waiting: THEME_AMBER, // ready, waiting for a memory slot
  idle: '#71717a',
  failed: THEME_DANGER,
  killed: THEME_DANGER, // killed reads as red, like failed
  blocked: THEME_BLOCKED,
  repairing: THEME_WAKE, // mid-rebuild — a deliberate operator action, the soft "go" green
};

// What an App is doing, for its node and sidebar: halted (failed/killed), starting, serving, or stopped until
// its next request.
export type AppState = 'failed' | 'killed' | 'starting' | 'running' | 'idle';
export function appState(info: PondInfo | undefined): AppState {
  if (info?.isFailed) return 'failed';
  if (info?.isKilled) return 'killed';
  const inst = info?.app?.instance;
  if (!inst) return 'idle';
  return inst.readyAt ? 'running' : 'starting';
}

// Border colour for a node. Running is always the brand cyan, idle grey, and queued (holding demand) the
// demand colour.
export function stateColor(view: NodeView): string {
  return STATE_COLORS[view.status] ?? STATE_COLORS.idle;
}

// demand green-yellow; idle grey.
export const EDGE_COLORS: Record<string, string> = {
  demand: THEME_DEMAND,
  idle: '#3f3f46',
};

// Edge colour = whether the child is about to consume the parent: the parent's output is fresher than the
// child's last run start (parent.endF > child.startF) and meets demand the child holds (parent.endF >=
// child.demandF). Freshnesses are ms-epoch (0 = never); childDemandF is null when the child holds none.
export function consumeEdgeColor(parentEndF: number, childStartF: number, childDemandF: number | null): string {
  if (parentEndF > childStartF && childDemandF !== null && parentEndF >= childDemandF) return EDGE_COLORS.demand;
  return EDGE_COLORS.idle;
}

// Internal fill of a node/pill: its rim colour washed in at low alpha over the dark canvas, so the
// interior is a dark shade of the rim. Shared by Ponds, Ripples, and the trigger pills so they match.
const FILL_ALPHA = '17'; // ~9% — tune to taste
export function nodeFill(rim: string): string {
  return `${rim}${FILL_ALPHA}`;
}
