// Live Catchment UI types. The DAG topology mirrors the playground's shape (Ponds keyed by id,
// Ripples keyed by `${pondId}.${ripple}`) so the layout engine (lib/layout.ts) is reused unchanged.
// Per-node live state is carried in a NodeView, fed from the enriched /api/status payload.

export type PondId = string; // the pond key "name@major" — one live major line
export type RippleId = string; // `${pondId}.${ripple}`

export type DemandStatus = 'running' | 'queued' | 'waiting' | 'idle' | 'failed' | 'killed' | 'blocked' | 'repairing';
export type FreqUnit = 'SECOND' | 'MINUTE' | 'HOUR' | 'DAY' | 'WEEK';
export type Weekday = 'MON' | 'TUE' | 'WED' | 'THU' | 'FRI' | 'SAT' | 'SUN';

// ─── Topology (drives layout) ────────────────────────────────────────────────

export interface Pond {
  id: PondId;
  name: string;
  kind: string; // inlet | pond | outlet
  isDraw: boolean; // a Pond Draw — fed by a duct from an upstream Catchment
  isSpout: boolean; // a Spout — egresses its source's output to an external system (terminal)
  isPuddle: boolean; // a Puddle node (also a Draw): a Source read from another Catchment as a Puddle
  dbt: boolean; // a dbt-mode Pond — its Ripples are dbt models (no @ripple code)
  isApp: boolean; // an App: an Outlet that serves HTTP from the Catchment (plans/apps.md)
  isCopy?: boolean; // an Edge App's copy of a Source in Edge storage (plans/edge-apps.md)
  sources: PondId[];
  // Declared external sources ([pond] external): drawn as nodes feeding it. `app:name@major` is an App line's data.
  external: string[];
}

export interface Ripple {
  id: RippleId;
  pondId: PondId;
  name: string;
  parents: RippleId[];
}

// ─── Live per-node state ─────────────────────────────────────────────────────

// Freshness is a ms-epoch (0 = NEVER, so formatAge renders "—"); demandF is null when the node has not been
// asked for anything it hasn't met (vs. 0, which would be a real timestamp).
export interface ActiveRunRef {
  f: string;
  startedAt: number;
}

export interface NodeView {
  status: DemandStatus;
  startF: number;
  startedAt: number | null; // wall-clock start of the oldest in-flight Run (ms epoch), null when not running
  activeRuns?: ActiveRunRef[]; // all simultaneous in-flight Runs of this Pond, oldest start first
  endF: number;
  demandF: number | null;
  runsStarted: number;
  runsCompleted: number;
  dMs: number; // window delay carried by the current freshness (Pond only; 0 for Ripples)
}

// A recurring Refresh: floating (no start: due everyMs after the later of the newest request and the
// freshness; 0 = continuous) or scheduled (a start, on its grid, filtered by days, ended by until).
export interface RefreshView {
  name: string;
  everyMs: number;
  continuous: boolean;
  start: string | null; // ISO
  days: string | null; // CSV of MON..SUN; null = every day
  until: string | null; // ISO
  nextDue: number | null; // ms epoch; null when continuous or ended
}

// A Tap: an app's access point on a Pond, whose queries keep it fresh (plans/taps.md).
export interface TapView {
  name: string;
  freshWithinMs: number; // 0 = every query
  lastQueryAt: number | null; // ms epoch
  queryCount: number;
  refreshCount: number;
}

export interface PondInfo {
  version: string;
  major: number;
  kind: string;
  hasTables: boolean; // this major line has published tables — the data viewer is offered
  hasObjects: boolean; // this major line has published non-tabular Objects — the viewer's Objects tab is offered
  // Fault tolerance + control (Ponds only).
  isFailed: boolean;
  isBlocked: boolean;
  blockedReason: string | null;
  isKilled: boolean;
  rebuildPending: boolean; // next run is a cold wipe-and-rebuild (control rebuild)
  repairing: boolean; // in an active repair plan
  failedF: string | null; // freshness the failed Run was reaching
  failures: number; // failed Runs this episode (vs sourceRetries)
  missingSources: string[]; // declared Sources absent from the Catchment (pond keys "name@major")
  blockedBy: string[]; // required Sources that are down — the reason for an upstream block
  error: string | null; // failure message of the freshest failed Run, when failed
  failureKind: 'contract' | 'error' | null; // the failed sub-reason (contract = the additive-schema gate refused the publish)
  immediateRetries: number; // live budget: Ripple retries within a Run
  sourceRetries: number; // live budget: Runs retried on a Source change
  // Effective compute config (Duck target/size + Flock posture) + declared/override; null for Draws/Spouts.
  duck: import('./api').DuckConfig | null;
  // The most recent Flock dispatch failure — a failed dispatch still completes the run on local
  // compute, so this warning is the only visible tell that the Flock is degrading. Null when clean.
  flockError: string | null;
  // Memory slots: held/of/needed, queue place while waiting, plus declared/override/effective bytes.
  memory: {
    slots: number;
    of: number;
    need: number;
    position: number | null;
    waitingSince?: number | null;
    declaredBytes?: number | null;
    overrideBytes?: number | null;
    effectiveBytes?: number | null;
    slotBytes?: number | null;
  } | null;
  // App nodes only: where it's served, its latest deploy, and its running instance (null while stopped).
  app?: AppInfo | null;
  // Spout nodes only: its egress config + standing-Wake armed state.
  spout?: { destination: string; table: string | null; mode: string; armed: boolean } | null;
}

// An App's serving state: its instances start on a request, the warm floor or load, and stop when idle.
export interface AppInfo {
  path: string; // served at, from the Catchment's root ("/apps/{name}/v{major}/")
  deployedAt: string | null; // ISO; a version can be redeployed in place, so this tells deploys apart
  idleTimeoutS: number; // 0 = never stops for idleness
  records: boolean; // declares Records (plans/records-and-media.md)
  media: boolean; // declares Media
  dataState: 'trial' | 'live' | 'retired' | null; // its line's, once it has started
  instance: {
    id: number;
    startedAt: string;
    readyAt: string | null; // null while starting
    active: number; // requests and WebSockets in flight
    idleAt: string | null; // when it will stop for idleness (null while busy or with no idle timeout)
    count: number; // instances running ([app] instances): requests and idleness above are over all of them
    elsewhere: number; // of them, on the App's own compute (plans/app-scaling.md)
    pressed: string | null; // held at its maximum under this pressure
  } | null;
}

// One instance of an App, from start to stop (GET /ponds/{name}/app/instances).
export interface AppInstance {
  id: number;
  version: string;
  startedAt: string;
  readyAt: string | null;
  stoppedAt: string | null;
  stopReason: string | null;
  exitCode: number | null;
  elsewhere: boolean; // ran on the App's own compute, not the Catchment
  startReason: string | null;
}

// ─── Run history ─────────────────────────────────────────────────────────────

export interface RippleRun {
  ripple: string;
  startedAt: string | null;
  finishedAt: string | null;
  status: string;
  retry: number; // attempt index (0 = first try); a Ripple's failed attempts + final outcome form a trace
  error: string | null; // failure message for this attempt, if it errored
  traceback: string | null; // full traceback for this attempt, if it errored
}

export interface PondRun {
  pond: string;
  id: string; // pond key "name@major"
  major: number;
  version: string;
  f: string;
  startedAt: string | null;
  finishedAt: string | null;
  status: string;
  error: string | null; // Pond-level failure message (dead/silent Duck, ledger error), if any
  traceback: string | null; // full traceback for a Pond-level failure, if any
  supersededBy: string | null; // status "superseded": the freshness of the later Run that did its work
  // The async mirror to the durable plane (plans/persist.md) — its own log item, landing after the run.
  persist?: { status: string; error: string | null; startedAt: string | null; finishedAt: string | null } | null;
  peakMemoryBytes?: number | null;
  meanMemoryBytes?: number | null;
  minMemoryBytes?: number | null;
  peakCpuPercent?: number | null;
  meanCpuPercent?: number | null;
  minCpuPercent?: number | null;
  runPlace?: string | null;
  ripples?: RippleRun[];
}

// ─── Cross-Catchment lineage view (/api/view) ─────────────────────────────────

// A read-only Pond in an upstream Catchment's container (subset of the status pond shape).
export interface ViewPond {
  id: PondId;
  name: string;
  status: DemandStatus;
  is_draw: boolean;
  end_f: string | null;
  start_f: string | null;
}

export interface ViewCatchment {
  id: string | null;
  name: string | null;
  reachable: boolean;
  ponds: ViewPond[];
  edges: [PondId, PondId][]; // [source, sink] within this Catchment
}

export interface DuctEdge {
  from: { catchment: string | null; pond: PondId }; // upstream source Pond
  to: { catchment: string | null; pond: PondId }; // the consumer's Draw node
}

export interface ViewPayload {
  catchments: ViewCatchment[];
  duct_edges: DuctEdge[];
}

// ─── Windows ─────────────────────────────────────────────────────────────────

// Matches the backend list_windows shape (ISO start/until, seconds duration). Operational config
// managed via the API, not declared in pond.toml.
export interface WindowRow {
  name: string;
  startAnchor: string;
  durationSeconds: number;
  freqUnit: FreqUnit;
  freqInterval: number;
  validDays: string | null;
  untilTime: string | null;
}

/** The Ponds and Pond edges of a lineage, which the canvas lights up. */
export interface LineageHighlight {
  nodes: Set<PondId>;
  edges: Set<string>;
}

/** A box the layout placed; a child's position is relative to its parent's. */
export interface LayoutNode {
  id: string;
  type: string;
  parentId?: string;
  position: { x: number; y: number };
  style: { width: number; height: number };
  data: Record<string, unknown>;
}

export interface LayoutEdge {
  id: string;
  source: string;
  target: string;
  type?: string;
  data?: Record<string, unknown>;
}
