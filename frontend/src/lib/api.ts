// Thin typed client for the Catchment HTTP API. In dev, next.config rewrites /api/* to the FastAPI
// server (DUCKSTRING_CATCHMENT_URL / :8000); in the static-export build FastAPI serves this app —
// possibly under a path prefix (a reverse proxy, Posit Connect's /content/{guid}/), so the API base
// is derived from where the page is mounted rather than hard-coded to the origin root.

import type { FreqUnit, ViewPayload } from './types';

function apiBase(): string {
  if (typeof window === 'undefined') return '/api';
  const p = window.location.pathname;
  // The app is a single root-level page: its directory is the Catchment mount point.
  const dir = p.endsWith('/') ? p : p.slice(0, p.lastIndexOf('/') + 1);
  return `${dir}api`;
}

// ─── API key (for a Catchment started with --key) ────────────────────────────
// The key is handed to the Catchment once (POST /api/session), which keeps it in httponly cookies: one for the API,
// one for its Apps' gate. No script on this origin can read it (Apps share the origin), so it is never in
// localStorage. Every request carries UI_HEADER, without which the Catchment ignores the cookie. A 401 raises
// UnauthorizedError so the store can surface the key prompt.

const UI_HEADER = 'x-duckstring-ui';
const LEGACY_KEY_STORAGE = 'duckstring.apiKey'; // where earlier versions kept the key, moved into a session once

export class UnauthorizedError extends Error {
  constructor() {
    super('The Catchment requires an API key');
    this.name = 'UnauthorizedError';
  }
}

// Sign this browser in with a key. False when the Catchment refuses it.
export async function signIn(key: string): Promise<boolean> {
  const res = await fetch(`${apiBase()}/session`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', [UI_HEADER]: '1' },
    body: JSON.stringify({ key }),
  });
  if (res.status === 401) return false;
  if (!res.ok) throw new Error(`sign in failed (${res.status})`);
  return true;
}

export async function signOut(): Promise<void> {
  await fetch(`${apiBase()}/session`, { method: 'DELETE', headers: { [UI_HEADER]: '1' } });
}

// A key this page was handed before its first request: a console's deep link {url}/#key={apiKey} (stripped from
// the URL at once with history.replaceState, so it never lands in the address bar, history or a copy-paste), or one
// an earlier version left in localStorage. Requests wait for it to become a session.
async function adoptKey(): Promise<void> {
  let key: string | null = null;
  let legacy = false;
  try {
    const m = window.location.hash.match(/^#key=([^&]+)/);
    if (m) {
      key = decodeURIComponent(m[1]);
      stripHashKey();
    } else {
      key = window.localStorage.getItem(LEGACY_KEY_STORAGE);
      legacy = key !== null;
    }
  } catch {
    return; // storage unavailable
  }
  if (!key) return;
  try {
    await signIn(key);
    if (legacy) window.localStorage.removeItem(LEGACY_KEY_STORAGE); // moved, or refused: either way it goes
  } catch {
    /* unreachable: a legacy key stays for the next load; a handed one is lost and the prompt asks */
  }
}

// Take a handed key out of the address bar. Called at once and again from the App's first effect: the router
// restores the address it started with as it hydrates.
export function stripHashKey(): void {
  if (/^#key=/.test(window.location.hash)) {
    window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
  }
}
const adopting: Promise<void> = typeof window === 'undefined' ? Promise.resolve() : adoptKey();

// Every request to the API goes through here: after any key handoff, with the UI's header.
async function apiFetch(input: string, init: RequestInit = {}): Promise<Response> {
  await adopting;
  return fetch(input, init);
}

function authHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return { ...extra, [UI_HEADER]: '1' };
}

// ─── Raw payload shapes (snake_case, as the backend emits) ───────────────────

export interface RawRipple {
  name: string;
  status: 'running' | 'queued' | 'idle';
  gen: number;
  runs_completed: number;
  demand_f: string | null; // the oldest freshness it has been asked for and not yet met
  start_f: string | null;
  end_f: string | null;
}

// A recurring Refresh: floating (no start; every_ms after the later of the newest request and the freshness,
// 0 = continuous) or scheduled (a start, on the grid start + k × every, filtered by days, ended by until).
export interface RawRefresh {
  name: string;
  every_ms: number;
  continuous: boolean;
  start: string | null;
  days: string | null; // CSV of MON..SUN; null = every day
  until: string | null;
  next_due: string | null; // when it next asks; null when continuous or ended
}

// A Tap (plans/taps.md): an app's access point on a Pond. Its key is never listed, only shown once.
export interface RawTap {
  name: string;
  fresh_within_ms: number; // a query refreshes when the newest request or the data is this old (0 = every query)
  created_at: string;
  last_query_at: string | null;
  query_count: number;
  refresh_count: number;
}

export interface RawPond {
  id: string; // the pond key "name@major" — the runtime identity of one major line
  name: string;
  major: number;
  kind: string;
  is_draw: boolean; // a Pond Draw — fed by a duct from an upstream Catchment, not run by a Duck
  is_spout: boolean; // a Spout — egresses its source's output to an external system (run by the egress worker)
  is_puddle?: boolean; // a Puddle node: a Source read from another Catchment as a Puddle (also is_draw)
  external?: string[]; // declared external sources ([pond] external), drawn as nodes feeding it
  dbt: boolean; // a dbt-mode Pond — its Ripples are dbt models
  is_app?: boolean; // an App: an Outlet serving HTTP; its one Ripple (`serve`) is synthetic
  is_copy?: boolean; // an Edge App's copy of a Source in Edge storage ("{app}:{edge}:{source}"), kept by the Catchment
  app?: RawApp | null;
  spout: { destination: string; table: string | null; mode: string; armed: boolean } | null;
  version: string;
  has_tables: boolean; // this major line has published at least one table — the data viewer is offered
  has_objects: boolean; // this major line has published at least one non-tabular Object — the Objects tab is offered
  status: 'running' | 'queued' | 'waiting' | 'idle' | 'failed' | 'killed' | 'blocked' | 'repairing';
  // Memory slots on the Catchment's machine (null when not gated): held, of how many, needed, and while waiting
  // for them, since when and the place in the queue (1 = next).
  memory?: {
    slots: number;
    of: number;
    need: number;
    waiting_since: string | null;
    position: number | null;
    declared_bytes: number | null;
    override_bytes?: number | null;
    effective_bytes?: number | null;
    slot_bytes?: number | null;
  } | null;
  gen: number;
  runs_completed: number;
  demand_f: string | null;
  start_f: string | null;
  started_at?: string | null;
  active_runs?: { f: string; started_at: string }[];
  end_f: string | null;
  d_ms: number;
  refreshes: RawRefresh[]; // recurring Refreshes, scheduled first
  taps?: RawTap[]; // the Pond's Taps (keys never included)
  is_failed: boolean;
  is_blocked: boolean;
  blocked_reason: string | null; // e.g. waiting for a Source asset a Ripple couldn't read (Mechanism 2)
  is_killed: boolean;
  rebuild_pending: boolean; // next run is a cold wipe-and-rebuild (control rebuild)
  repairing: boolean; // in an active repair plan — blocked from normal demand
  failed_f: string | null;
  failures: number;
  missing_sources: string[]; // declared Sources absent from the Catchment (pond keys "name@major")
  blocked_by: string[]; // required Sources that are down (failed/killed/blocked) — the upstream block
  error: string | null; // failure message of the freshest failed Run, when failed
  failure_kind?: 'contract' | 'error' | null; // the failed sub-reason (contract = the schema gate refused the publish)
  immediate_retries: number;
  source_retries: number;
  // The effective compute config (Duck target/size + Flock posture) with declared/override provenance;
  // null for Draws/Spouts (no Duck runs them). See plans/cloud-config.md.
  duck: DuckConfig | null;
  flock_error?: string | null; // most recent Flock dispatch failure (the run still completed, locally)
  ripples: RawRipple[];
  ripple_edges: [string, string][]; // [sourceName, sinkName] within the Pond
}

export interface RawApp {
  path: string;
  deployed_at: string | null;
  idle_timeout_s: number;
  records?: boolean; // declares Records (plans/records-and-media.md)
  media?: boolean; // declares Media
  data_state?: 'trial' | 'live' | 'retired' | null; // the line's, once it has started; null before
  instance: { id: number; started_at: string; ready_at: string | null; active: number; idle_at: string | null;
              count?: number; elsewhere?: number; pressed?: string | null } | null;
}

// A named Duck Pool — Catchment-level remote compute (plans/cloud-config.md). On DSC the S/M/L/XL
// presets are just pools; the picker renders whatever /catchment/duck-pools returns.
export interface DuckPool {
  name: string;
  provider: string; // a backend on the Catchment's cloud ('fargate' | 'ec2' | 'containerapps' | 'azurevm' | 'local')
  instance_type: string | null; // EC2 pools
  cpu: number | null; // Fargate task cpu units
  memory: number | null; // Fargate task memory (MiB)
  min_instances: number;
  max_instances: number;
  idle_timeout: number | null;
  keep_warm: number;
  region: string | null;
  deploy_config?: Record<string, string> | null; // provider AWS deployment config (image/AMI/VPC/IAM)
  managed?: boolean; // a built-in preset (S/M/L/XL) — not editable/removable
}

// Per-provider deployment config metadata (GET /catchment/compute-defaults): which fields the launcher
// already reads from env (shown as inherited) + the required fields still missing without any UI input.
export type ComputeDefaults = Record<string, { fields: string[]; env: Record<string, string>; missing_without_input: string[] }>;

export function fetchComputeDefaults(): Promise<ComputeDefaults> {
  return getJSON<ComputeDefaults>('/catchment/compute-defaults');
}

// A Pond's effective compute config = override ?? declared ?? Catchment default (coalesce). Sizing is
// concrete (a pool / dedicated instance type) — there is no abstract size field.
export interface DuckConfig {
  duck_target: string; // 'catchment' | a pool name | 'dedicated'
  remote: boolean;
  pool: DuckPool | null;
  dedicated_instance_type: string | null;
  dedicated_auto_stop: boolean | null;
  deploy_config: Record<string, string> | null; // dedicated Duck's provider deployment config
  flock_mode: string; // 'off' | 'upgrade' | 'always'
  flock_engine: string | null;
  oom_policy: string; // 'fail_up' | 'fail'
  memory_bytes?: number | null;
  declared: {
    duck_target?: string | null;
    flock_mode?: string | null;
    flock_engine?: string | null;
    oom_policy?: string | null;
    memory_bytes?: number | null;
  };
  override: {
    duck_target: string | null;
    dedicated_instance_type: string | null;
    dedicated_auto_stop: boolean | null;
    flock_mode: string | null;
    flock_engine: string | null;
    oom_policy: string | null;
    memory_bytes?: number | null;
  };
  defaults: { duck_target: string; flock_mode: string; flock_engine: string | null; oom_policy: string };
}

// The cloud-enable gate: a data root on a cloud with remote Ducks + that cloud's creds (plans/cloud-config.md,
// plans/azure-gcp.md). Surfaced on /api/status so the UI greys out remote-compute options until both hold.
export interface CloudGate {
  data_root: string | null;
  data_root_remote: boolean;
  provider: string | null;           // the data root's cloud: 'aws' | 'azure' | 'gcp'; null for a local root
  provider_title: string | null;
  compute_available: boolean;        // whether that cloud offers remote Ducks yet
  credentials_configured: boolean;   // that cloud's credentials are present
  aws_configured: boolean;
  cloud_enabled: boolean;
  backends: Record<string, boolean>; // each backend's readiness (fargate_enabled/ec2_enabled below repeat AWS's)
  // Provider readiness (Cloud enabled + the provider's env deployment config is adequate). fargate_enabled
  // gates the S/M/L/XL presets — they rely on the env, so they aren't offered until Fargate is ready.
  fargate_enabled: boolean;
  ec2_enabled: boolean;
  // Live credential validity (STS GetCallerIdentity), cached server-side. null = not yet checked / gate
  // off (no warning); false = enabled but the creds are rejected → the UI warns persistently.
  creds_valid: boolean | null;
  creds_error: string | null;
}

// The caller's access level — a total order read ⊂ demand ⊂ full. The UI gates its controls on it.
export type AccessLevel = 'read' | 'demand' | 'full';

export interface StatusPayload {
  catchment: { id: string | null; name: string | null } | null; // this Catchment's stable identity
  version: number; // change token for the /api/status long-poll (pass back as ?since=)
  access_level: AccessLevel; // the caller's level (always 'full' when the Catchment is open/unauthed)
  signed_in?: boolean; // signed in with this browser's session (so it can sign out)
  cloud?: CloudGate; // the cloud-enable gate + reasons (remote data root + AWS creds)
  ponds: RawPond[];
  edges: [string, string][]; // [sourceId, sinkId] — pond keys ("name@major")
}

export interface RawRippleRun {
  ripple: string;
  started_at: string | null;
  finished_at: string | null;
  status: string;
  retry: number;
  error: string | null;
  traceback: string | null;
}

export interface RawPondRun {
  pond: string;
  id: string; // pond key "name@major"
  major: number;
  version: string;
  f: string;
  started_at: string | null;
  finished_at: string | null;
  status: string;
  error: string | null;
  traceback: string | null;
  superseded_by?: string | null; // a superseded Run: the freshness of the later Run that did its work
  // The run's Persist (the async mirror to the durable plane — a separate log item from the run, which
  // closes at local publish). null = no mirror recorded (no cloud / direct-to-plane / not landed yet).
  persist?: RawPersist | null;
  peak_memory_bytes?: number | null;
  mean_memory_bytes?: number | null;
  min_memory_bytes?: number | null;
  peak_cpu_percent?: number | null;
  mean_cpu_percent?: number | null;
  min_cpu_percent?: number | null;
  run_place?: string | null;
  ripples?: RawRippleRun[];
}

export interface RawPersist {
  status: string; // success | failed
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface RawWindow {
  name: string;
  start_anchor: string;
  duration_seconds: number;
  freq_unit: FreqUnit;
  freq_interval: number;
  valid_days: string | null;
  until_time: string | null;
}

// ─── Requests ────────────────────────────────────────────────────────────────

async function getJSON<T>(path: string): Promise<T> {
  const res = await apiFetch(`${apiBase()}${path}`, { cache: 'no-store', headers: authHeaders() });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`GET ${path} → ${res.status}`);
  return res.json() as Promise<T>;
}

async function postJSON(path: string, body: unknown = {}): Promise<void> {
  const res = await apiFetch(`${apiBase()}${path}`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) {
    let detail = '';
    try {
      detail = (await res.json())?.detail ?? '';
    } catch {
      /* no body */
    }
    throw new Error(detail || `POST ${path} → ${res.status}`);
  }
}

export function fetchStatus(since?: number): Promise<StatusPayload> {
  // `since` long-polls: the request holds until the state moves past that version (or a heartbeat).
  return getJSON<StatusPayload>(since === undefined ? '/status' : `/status?since=${since}`);
}

export function fetchView(): Promise<ViewPayload> {
  return getJSON<ViewPayload>('/view');
}

// A pond id ("name@major") → the route path + query addressing that major line. All pond-targeting
// routes are keyed by name with a `major` query param.
function pondPath(id: string, rest: string): string {
  const at = id.lastIndexOf('@');
  const name = at === -1 ? id : id.slice(0, at);
  const major = at === -1 ? null : id.slice(at + 1);
  const suffix = major === null ? '' : `${rest.includes('?') ? '&' : '?'}major=${major}`;
  return `/ponds/${encodeURIComponent(name)}/${rest}${suffix}`;
}

export interface RunsQuery {
  pond?: string | null; // a pond id ("name@major")
  lineage?: boolean;
  ripples?: boolean;
  limit?: number;
  after?: string; // UTC ISO — runs started at/after this bound
  before?: string; // UTC ISO — runs started at/before this bound
}

export async function fetchRuns(q: RunsQuery = {}): Promise<RawPondRun[]> {
  const params = new URLSearchParams();
  if (q.pond) {
    const at = q.pond.lastIndexOf('@');
    params.set('pond', at === -1 ? q.pond : q.pond.slice(0, at));
    if (at !== -1) params.set('major', q.pond.slice(at + 1));
  }
  if (q.lineage !== undefined) params.set('lineage', String(q.lineage));
  if (q.ripples !== undefined) params.set('ripples', String(q.ripples));
  if (q.limit !== undefined) params.set('limit', String(q.limit));
  if (q.after) params.set('after', q.after);
  if (q.before) params.set('before', q.before);
  const qs = params.toString();
  const data = await getJSON<{ runs: RawPondRun[] }>(`/runs${qs ? `?${qs}` : ''}`);
  return data.runs;
}

// Pond actions with no response body. `pond` is a pond id ("name@major"); `endpoint` is the route segment
// under /api/ponds/{name}/ — wake | sleep | force | kill | reset.
export function postTrigger(pond: string, endpoint: string, body: unknown = {}): Promise<void> {
  return postJSON(pondPath(pond, endpoint), body);
}

// ─── Apps ────────────────────────────────────────────────────────────────────

export interface RawAppInstance {
  id: number;
  version: string;
  started_at: string;
  ready_at: string | null;
  stopped_at: string | null;
  stop_reason: string | null;
  exit_code: number | null;
  place?: 'catchment' | 'remote'; // where it ran (plans/app-scaling.md)
  start_reason?: string | null; // why it started: a request, the warm floor, the scaler's reason
}

export async function fetchAppInstances(pond: string, limit = 50): Promise<RawAppInstance[]> {
  const r = await getJSON<{ instances: RawAppInstance[] }>(pondPath(pond, `app/instances?limit=${limit}`));
  return r.instances;
}

export interface AppLogChunk {
  text: string;
  offset: number; // where the next read starts
  instance: number;
  running: boolean; // the instance hasn't stopped, so more may come
}

// An instance's log: the last `tail` bytes, or with `offset` everything from there on (to follow it).
export async function fetchAppLog(
  pond: string, q: { instance?: number; offset?: number; tail?: number } = {},
): Promise<AppLogChunk> {
  const params = new URLSearchParams();
  if (q.instance !== undefined) params.set('instance', String(q.instance));
  if (q.offset !== undefined) params.set('offset', String(q.offset));
  if (q.tail !== undefined) params.set('tail', String(q.tail));
  const qs = params.toString();
  const path = pondPath(pond, `app/logs${qs ? `?${qs}` : ''}`);
  const res = await apiFetch(`${apiBase()}${path}`, { cache: 'no-store', headers: authHeaders() });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`GET ${path} → ${res.status}`);
  return {
    text: await res.text(),
    offset: Number(res.headers.get('x-log-offset') ?? 0),
    instance: Number(res.headers.get('x-log-instance') ?? 0),
    running: res.headers.get('x-log-running') === '1',
  };
}

// An App's address as this browser reaches it: the status path is from the Catchment's root, which is
// where this page is mounted (possibly under a prefix, like the API).
export function appUrl(path: string): string {
  return `${apiBase().slice(0, -'api'.length)}${path.replace(/^\//, '')}`;
}

// Open an App in a new tab. Signing in to the UI signed this browser in to the Catchment's Apps as well (the App gate's
// cookie), so the App doesn't ask for the key again.
export function openApp(path: string): void {
  window.open(appUrl(path), '_blank', 'noopener');
}

// Refresh now: ask for the Pond's data at least as fresh as now, or with `freshWithinMs` no older than that (Ponds
// upstream already that fresh don't run).
export function refreshNow(pond: string, freshWithinMs?: number): Promise<void> {
  return postJSON(pondPath(pond, freshWithinMs ? `refresh?fresh_within_ms=${Math.round(freshWithinMs)}` : 'refresh'));
}

export interface AddRefreshBody {
  every_seconds: number; // 0 = continuous
  start?: string | null; // ISO datetime: a scheduled Refresh
  days?: string | null; // CSV of MON..SUN (scheduled only)
  until?: string | null;
  name?: string | null;
}

// Add a recurring Refresh. A floating one (no start) replaces the Pond's floating one.
export function addRefresh(pond: string, body: AddRefreshBody): Promise<void> {
  return postJSON(pondPath(pond, 'refreshes'), body);
}

export function removeRefresh(pond: string, name: string): Promise<void> {
  return postJSON(pondPath(pond, `refreshes/${encodeURIComponent(name)}/remove`));
}

// Rebuild: flag a Pond so its next run is a cold wipe-and-rebuild (or `clear` to un-flag).
export function rebuildPond(pond: string, clear = false): Promise<void> {
  return postJSON(pondPath(pond, clear ? 'rebuild?clear=true' : 'rebuild'));
}

// Repair: force-rebuild a connected set of Ponds now (ids "name@major"). Throws the server's detail
// (e.g. a disconnected set) on a 4xx so the caller can surface it.
export async function repairPonds(
  ids: string[],
  downstream: boolean,
): Promise<{ scope: string[] }> {
  const ponds = ids.map((id) => {
    const at = id.lastIndexOf('@');
    return { name: at === -1 ? id : id.slice(0, at), major: at === -1 ? null : Number(id.slice(at + 1)) };
  });
  const res = await apiFetch(`${apiBase()}/repair`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify({ ponds, downstream }),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `repair failed (${res.status})`);
  return res.json();
}

// The bulk-operation vocabulary (see plans/selector_ui.md), in application-precedence order.
export const BATCH_OPS = ['kill', 'sleep', 'reset', 'wipe', 'remove', 'clear', 'repair', 'rebuild'] as const;
export type BatchOp = (typeof BATCH_OPS)[number];

export interface BatchResult {
  operations: BatchOp[];
  ponds: string[];
  removed: string[];
  errors: { pond: string | null; op: string; error: string }[];
}

// Apply a set of operations to a set of Ponds (ids "name@major"), in precedence order. `confirm` is the
// catchment name, required by the server when any of reset/wipe/remove is present. Throws the server's
// detail on a 4xx (bad op-set, missing/wrong confirm) so the caller can surface it.
export async function batchPonds(
  ids: string[],
  operations: BatchOp[],
  confirm: string | null,
): Promise<BatchResult> {
  const ponds = ids.map((id) => {
    const at = id.lastIndexOf('@');
    return { name: at === -1 ? id : id.slice(0, at), major: at === -1 ? null : Number(id.slice(at + 1)) };
  });
  const res = await apiFetch(`${apiBase()}/ponds/batch`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify({ ponds, operations, confirm }),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `batch failed (${res.status})`);
  return res.json();
}

// Reset the whole Catchment to a fresh-deploy state (scrub data + state; keep deploys/config/secrets).
export async function resetCatchment(clearHistory = false): Promise<{ ponds: number }> {
  const res = await apiFetch(`${apiBase()}/catchment/reset`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify({ clear_history: clearHistory }),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `reset failed (${res.status})`);
  return res.json();
}

// Remove (retire) a Pond major line — deletes its data, config, Spouts + alerts; keeps history. Full only.
// With `wipe`, also purges the deployment record + run history + artifacts (as if never deployed).
export async function removePond(pond: string, wipe = false): Promise<{ removed: string; spouts_removed: string[]; now_blocked: string[]; wiped: boolean }> {
  const { name, major } = splitPond(pond);
  const params = new URLSearchParams();
  if (major !== undefined) params.set('major', String(major));
  if (wipe) params.set('wipe', 'true');
  const qs = params.toString() ? `?${params}` : '';
  const res = await apiFetch(`${apiBase()}/ponds/${encodeURIComponent(name)}${qs}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `remove failed (${res.status})`);
  return res.json();
}

// Failure management.
export function clearFailure(pond: string): Promise<void> {
  return postJSON(pondPath(pond, 'clear'));
}

export function setBudget(pond: string, immediateRetries: number, sourceRetries: number): Promise<void> {
  return postJSON(pondPath(pond, 'budget'), {
    immediate_retries: immediateRetries,
    source_retries: sourceRetries,
  });
}

// Compute override (Duck target/size + Flock posture). Only the fields passed change; clear=true drops
// the whole override (reverts to the pond.toml-declared config, else the Catchment default).
export interface DuckOverrideBody {
  duck_target?: string | null;
  dedicated_instance_type?: string | null;
  dedicated_auto_stop?: boolean | null;
  deploy_config?: Record<string, string> | null;  // dedicated Duck's provider AWS deployment config
  flock_mode?: string | null;
  flock_engine?: string | null;
  oom_policy?: string | null;
  memory_bytes?: number | string | null;
  clear_memory?: boolean;
  clear?: boolean;
}

export function setDuck(pond: string, body: DuckOverrideBody): Promise<void> {
  return postJSON(pondPath(pond, 'duck'), body);
}

// ─── Catchment & Pond resources (slots, budget, traces, rollups) ──────────────

export interface ResourceRollup {
  period: string; // YYYY-MM-DD | YYYY-MM | YYYY
  min_memory_bytes: number;
  mean_memory_bytes: number;
  max_memory_bytes: number;
  min_cpu_percent: number;
  mean_cpu_percent: number;
  max_cpu_percent: number;
  samples: number;
  active_seconds: number;
  runs: number;
}

export interface ResourceRollups {
  day: ResourceRollup[];
  month: ResourceRollup[];
  year: ResourceRollup[];
}

export interface ResourceTracePoint {
  t: string;
  memory_bytes: number;
  cpu_percent: number;
}

export interface RunTraceSession {
  f: string;
  started_at: string | null;
  finished_at: string | null;
  status: string;
  place: string;
  peak_memory_bytes: number | null;
  mean_memory_bytes: number | null;
  min_memory_bytes: number | null;
  peak_cpu_percent: number | null;
  mean_cpu_percent: number | null;
  min_cpu_percent: number | null;
  samples: ResourceTracePoint[];
}

export interface RecentCatchmentBucket {
  t: string;
  memory_bytes: number;
  cpu_percent: number;
  by_scope: Record<string, { memory_bytes: number; cpu_percent: number }>;
}

export interface CatchmentResources {
  run_slots: number;
  default_run_slots: number;
  run_slots_overridden: boolean;
  memory_budget_bytes: number;
  auto_memory_budget_bytes: number;
  memory_budget_overridden: boolean;
  slot_bytes: number | null;
  slots_used: number;
  slots_free: number | null;
  apps_reserved_bytes: number;
  records_reserved_bytes: number;
  records_running: boolean;
  waiting: { pond: string; id: string; need: number; waiting_since: string }[];
  host: {
    physical_bytes: number;
    cpu_count: number;
    host_used_bytes: number | null;
    host_cpu_percent: number | null;
  };
  active_local: Record<string, { memory_bytes: number; cpu_percent: number }>;
  recent: RecentCatchmentBucket[];
  rollups: ResourceRollups;
  records_rollups: ResourceRollups;
}

export interface PondResources {
  id: string;
  name: string;
  major: number;
  is_app: boolean;
  place: string;
  memory: {
    slots: number;
    of: number;
    need: number;
    waiting_since: string | null;
    position: number | null;
    declared_bytes: number | null;
    override_bytes: number | null;
    effective_bytes: number | null;
    slot_bytes: number | null;
  } | null;
  memory_budget_bytes: number;
  run_slots: number;
  slot_bytes: number | null;
  traces: RunTraceSession[];
  rollups: ResourceRollups;
}

export function fetchCatchmentResources(): Promise<CatchmentResources> {
  return getJSON<CatchmentResources>('/catchment/resources');
}

export async function putCatchmentResources(body: {
  run_slots?: number | null;
  reset_run_slots?: boolean;
  memory_budget?: number | string | null;
  reset_memory_budget?: boolean;
}): Promise<CatchmentResources> {
  const res = await apiFetch(`${apiBase()}/catchment/resources`, {
    method: 'PUT',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) {
    let detail = `PUT /catchment/resources → ${res.status}`;
    try {
      const err = await res.json();
      if (err?.detail) detail = String(err.detail);
    } catch {}
    throw new Error(detail);
  }
  return res.json();
}

export function fetchPondResources(pond: string): Promise<PondResources> {
  return getJSON<PondResources>(pondPath(pond, 'resources'));
}

// ─── Cloud config (Catchment-level: the data-plane target + Duck Pools) ───────

export interface CloudSettings extends CloudGate {
  has_data: boolean; // once true the data root is set-once (switching would strand data)
}

export function fetchCloudSettings(): Promise<CloudSettings> {
  return getJSON<CloudSettings>('/catchment/settings');
}

// Attach or SWITCH the data-plane target (empty string → back to local). Switching rebuilds into the new
// location (the old one is kept as a backup) and needs `confirm` == the catchment name once a root / data
// already exists. Returns the updated gate, or throws the 422/409 detail (needs confirm / in use / unusable).
export async function setDataRoot(dataRoot: string, confirm?: string, mode: 'empty' | 'adopt' | 'migrate' = 'empty'): Promise<CloudSettings> {
  const res = await apiFetch(`${apiBase()}/catchment/settings`, {
    method: 'PUT',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify({ data_root: dataRoot, confirm: confirm ?? null, mode }),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `set data root failed (${res.status})`);
  return res.json();
}

// Progress of the in-flight/last data-plane migration (GET /catchment/migration).
export interface MigrationStatus {
  status: 'idle' | 'copying' | 'adopting' | 'done' | 'failed';
  target?: string | null;
  pond?: string | null;
  total_files?: number;
  total_bytes?: number;
  copied_files?: number;
  copied_bytes?: number;
  error?: string | null;
}

export function fetchMigration(): Promise<MigrationStatus> {
  return getJSON<MigrationStatus>('/catchment/migration');
}

export function fetchDuckPools(): Promise<DuckPool[]> {
  return getJSON<{ pools: DuckPool[] }>('/catchment/duck-pools').then((d) => d.pools);
}

export function addDuckPool(body: {
  name: string;
  provider?: string | null;
  cpu?: number | null;
  memory?: number | null;
  instance_type?: string | null;
  min_instances?: number | null;
  max_instances?: number | null;
  keep_warm?: number | null;
  idle_timeout?: number | null;
  region?: string | null;
  deploy_config?: Record<string, string> | null;
}): Promise<void> {
  return postJSON('/catchment/duck-pools', body);
}

export async function removeDuckPool(name: string): Promise<void> {
  const res = await apiFetch(`${apiBase()}/catchment/duck-pools/${encodeURIComponent(name)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`remove pool failed (${res.status})`);
}

// ─── AWS discovery + the cloud-enable verification probe ──────────────────────

// One EC2 instance type + its specs (from the Catchment's DescribeInstanceTypes) — powers the compute
// dropdowns so nobody types an instance type blind.
export interface InstanceType {
  name: string;
  vcpu: number | null;
  memory_gib: number | null;
  gpu: number;
}
export interface InstanceTypesResult {
  available: boolean; // false → AWS unreachable / no creds / no region; UI falls back to free text
  region?: string;
  error?: string;
  types: InstanceType[];
}

// Fetch the offered instance types for a region (defaults to the Catchment's AWS region). Cached
// Catchment-side; never throws on an AWS problem (returns available:false).
export function fetchInstanceTypes(region?: string): Promise<InstanceTypesResult> {
  const q = region ? `?region=${encodeURIComponent(region)}` : '';
  return getJSON<InstanceTypesResult>(`/catchment/instance-types${q}`);
}

export interface CloudVerifyResult {
  ok: boolean;            // STS GetCallerIdentity succeeded (creds are valid)
  account?: string;
  arn?: string;
  region?: string | null;
  bucket_ok?: boolean;    // present only when a data_root was probed
  bucket_error?: string;
  error?: string;
}

// Probe the control-plane AWS creds (and, if given, that the data-root bucket is writable) — a 200 with
// ok:false on a credential/permission problem, so read the body rather than catching.
export async function verifyCloud(dataRoot?: string): Promise<CloudVerifyResult> {
  const res = await apiFetch(`${apiBase()}/catchment/cloud/verify`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify({ data_root: dataRoot ?? null }),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `verify failed (${res.status})`);
  return res.json();
}

// ─── Spouts (egress) ─────────────────────────────────────────────────────────

export interface RawSpout {
  name: string;
  table: string | null;
  destination: string;
  mode: string;
  is_failed: boolean;
  is_killed: boolean;
  standing_wake: boolean;
  error: string | null;
}

// A Spout's node id is "{source}#{spout}@{major}" — split into the source pond id + the spout name.
export function spoutParts(spoutId: string): { source: string; name: string } {
  const at = spoutId.lastIndexOf('@');
  const major = at === -1 ? '' : spoutId.slice(at + 1);
  const body = at === -1 ? spoutId : spoutId.slice(0, at);
  const hash = body.indexOf('#');
  const sourceName = hash === -1 ? body : body.slice(0, hash);
  const name = hash === -1 ? '' : body.slice(hash + 1);
  return { source: major ? `${sourceName}@${major}` : sourceName, name };
}

export function fetchSpouts(sourceId: string): Promise<RawSpout[]> {
  return getJSON<{ spouts: RawSpout[] }>(pondPath(sourceId, 'spouts')).then((d) => d.spouts);
}

// Control a Spout's standing Wake (wake | force | sleep | kill | clear | resync). `spoutId` is the node id.
export function controlSpout(spoutId: string, action: string): Promise<void> {
  const { source, name } = spoutParts(spoutId);
  return postJSON(pondPath(source, `spouts/${encodeURIComponent(name)}/${action}`));
}

export function removeSpout(spoutId: string): Promise<void> {
  const { source, name } = spoutParts(spoutId);
  return postJSON(pondPath(source, `spouts/${encodeURIComponent(name)}/remove`));
}

// Probe a destination's connection/credentials before binding a Spout (the add form's "Test" button).
// Writes no data. Returns {ok} or {ok: false, error} — a connection problem is data, not an exception.
export async function testSpout(sourceId: string, destination: string): Promise<{ ok: boolean; error?: string }> {
  const res = await apiFetch(`${apiBase()}${pondPath(sourceId, 'spouts/test')}`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify({ destination }),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `test failed (${res.status})`);
  return res.json();
}

// Add a Spout on a source Pond. Surfaces the server's 422 detail (bad destination / PK gate) on error.
export async function addSpout(
  sourceId: string,
  body: { destination: string; name?: string | null; table?: string | null; mode?: string },
): Promise<{ name: string }> {
  const res = await apiFetch(`${apiBase()}${pondPath(sourceId, 'spouts')}`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `add spout failed (${res.status})`);
  return res.json();
}

// ─── Taps (full access: a Tap is a credential) ───────────────────────────────

export interface AddTapBody {
  name: string;
  fresh_within_ms: number;
}

async function postForJSON<T>(path: string, body: unknown, what: string): Promise<T> {
  const res = await apiFetch(`${apiBase()}${path}`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `${what} failed (${res.status})`);
  return res.json();
}

// Add a Tap. The response carries its key, once (null for a Tap on an App, which has none).
export function addTap(pond: string, body: AddTapBody): Promise<{ key: string | null }> {
  return postForJSON(pondPath(pond, 'taps'), body, 'add tap');
}

// A new key for a Tap, returned once; the old one stops working.
export function rotateTap(pond: string, name: string): Promise<{ key: string }> {
  return postForJSON(pondPath(pond, `taps/${encodeURIComponent(name)}/rotate`), {}, 'rotate');
}

export function removeTap(pond: string, name: string): Promise<void> {
  return postJSON(pondPath(pond, `taps/${encodeURIComponent(name)}/remove`));
}

// ─── Secrets (the catchment-wide write-only store) ───────────────────────────

export interface SecretName {
  name: string;
  set_at: string | null;
}

export function fetchSecrets(): Promise<SecretName[]> {
  return getJSON<{ secrets: SecretName[] }>('/secrets').then((d) => d.secrets);
}

// Set/overwrite a secret. The value travels in the request (use an HTTPS Catchment); never read back.
// Surfaces the server's 422 detail (bad name) on error.
export function setSecret(name: string, value: string): Promise<void> {
  return postJSON('/secrets', { name, value });
}

export async function removeSecret(name: string): Promise<void> {
  const res = await apiFetch(`${apiBase()}/secrets/${encodeURIComponent(name)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`remove secret failed (${res.status})`);
}

// ─── Data serving (the Catalog — plans/data-serving.md) ─────────────────────

export interface CatalogTable {
  table: string;
  exposed: boolean;
  source: string; // 'declared' | 'override' | 'hidden'
  major: number;
}

export interface CatalogPond {
  name: string;
  served_major: number;
  majors: number[];
  tables: CatalogTable[];
}

export interface Catalog {
  catchment: string | null;
  ponds: CatalogPond[];
  connect: Record<string, string>; // {pg: "host:port", flight: "host:port"} for configured wires
}

export function fetchCatalog(): Promise<Catalog> {
  return getJSON<Catalog>('/serve');
}

// Cross-pond hand-written SQL now runs through the paginated /query/page + /query/count surface (the data
// viewer's query mode) — the standalone /serve/query is the CLI/wire JSON path, not a frontend client.

export function promoteServe(pond: string, major: number): Promise<void> {
  return postJSON(`/ponds/${encodeURIComponent(pond)}/serve/promote`, { major });
}

export function exposeTable(pond: string, table: string, exposed: boolean | null, major?: number): Promise<void> {
  return postJSON(pondPath(pond, 'serve/expose') + (major != null ? `?major=${major}` : ''), { table, exposed });
}

// ─── Alerts (failure & freshness notification channels — full-gated) ─────────

export interface RawAlertChannel {
  name: string;
  destination: string;
  scope: string | null; // a pond name, or null for catchment-wide
  events: string; // CSV of kinds, or 'all'
  stale_ms: number | null;
  renotify_ms?: number | null; // re-notify interval while an episode persists; null = once per episode
  enabled: boolean;
  created_at: string | null;
}

export interface RawAlertDelivery {
  channel: string;
  kind: string;
  pond: string | null;
  severity: string;
  status: string; // pending | sent | failed
  attempts: number;
  error: string | null;
  created_at: string | null;
  sent_at: string | null;
}

// ─── Observed table-level lineage (plans/lineage.md Phase 1) ─────────────────

export interface RawLineageRipple {
  ripple: string;
  f: string; // the latest recorded run
  reads: { source: string | null; table: string }[]; // source null = an own table
  writes: string[];
}

export interface RawLineagePond {
  id: string;
  name: string;
  major: number;
  version: string;
  ripples: RawLineageRipple[];
}

export function fetchLineage(pond?: string, major?: number): Promise<RawLineagePond[]> {
  const params = new URLSearchParams();
  if (pond !== undefined) params.set('pond', pond);
  if (major !== undefined) params.set('major', String(major));
  const q = params.toString();
  return getJSON<{ ponds: RawLineagePond[] }>(`/lineage${q ? `?${q}` : ''}`).then((d) => d.ponds);
}

export function fetchAlerts(): Promise<RawAlertChannel[]> {
  return getJSON<{ channels: RawAlertChannel[] }>('/alerts').then((d) => d.channels);
}

// Create a channel. Surfaces the server's 422 detail (bad destination / event kind) on error.
export function addAlert(body: {
  name: string;
  destination: string;
  scope?: string | null;
  events?: string;
  stale_ms?: number | null;
  renotify_ms?: number | null;
}): Promise<void> {
  return postJSON('/alerts', body);
}

export async function removeAlert(name: string): Promise<void> {
  const res = await apiFetch(`${apiBase()}/alerts/${encodeURIComponent(name)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`remove alert failed (${res.status})`);
}

// Send a test notification (validates connectivity/credentials). A connection problem is 200
// {ok: false, error} (a sanitised message), not an exception — mirrors testSpout.
export async function testAlert(name: string): Promise<{ ok: boolean; error?: string }> {
  const res = await apiFetch(`${apiBase()}/alerts/${encodeURIComponent(name)}/test`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: '{}',
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `test failed (${res.status})`);
  return res.json();
}

export function fetchDeliveries(limit = 50): Promise<RawAlertDelivery[]> {
  return getJSON<{ deliveries: RawAlertDelivery[] }>(`/alerts/deliveries?limit=${limit}`).then((d) => d.deliveries);
}

// ─── Data viewer (windowed read of a Pond's exported tables) ─────────────────

export interface PageResult {
  columns: string[];
  rows: unknown[][];
  has_more: boolean;
}

export type TrickleMode = 'append' | 'merge';

// A published table, with its Trickle mode (if any) and primary key.
export interface TableInfo {
  name: string;
  trickle: TrickleMode | null;
  pk: string[];
}

// A query against a Pond's exported data: a named `table` (browse), a custom `sql`, or — for a Trickle
// — a server-built windowed/consolidated view (`trickle` + `pk` + the freshness window `fLo`..`fHi`).
export interface DataQuery {
  pond: string; // pond id ("name@major")
  table?: string;
  sql?: string;
  trickle?: TrickleMode;
  pk?: string[];
  fLo?: string | null; // inclusive lower freshness bound (ISO), null = unbounded
  fHi?: string | null; // inclusive upper freshness bound (ISO), null = unbounded
  orderBy?: string | null; // opt-in sort column (null = base order); only affects /page
  orderDesc?: boolean;
}

// Split a pond id ("name@major") into the name + major the data routes expect.
function splitPond(pond: string): { name: string; major: number | undefined } {
  const at = pond.lastIndexOf('@');
  return { name: at === -1 ? pond : pond.slice(0, at), major: at === -1 ? undefined : Number(pond.slice(at + 1)) };
}

async function postData<T>(path: string, body: object, signal?: AbortSignal): Promise<T> {
  const res = await apiFetch(`${apiBase()}${path}`, {
    method: 'POST',
    headers: authHeaders({ 'content-type': 'application/json' }),
    body: JSON.stringify(body),
    signal,
  });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `${path} → ${res.status}`);
  return res.json() as Promise<T>;
}

// The query body shared by /query/count and /query/page: maps the client DataQuery onto the backend's
// snake_case fields, adding the pond name + major.
function queryBody(q: DataQuery): object {
  const { name, major } = splitPond(q.pond);
  return { pond: name, major, table: q.table, sql: q.sql, trickle: q.trickle, pk: q.pk, f_lo: q.fLo, f_hi: q.fHi };
}

// The tables this Pond's major line has published — the viewer's table picker (with Trickle mode + pk).
export async function fetchTables(pond: string): Promise<TableInfo[]> {
  const { name, major } = splitPond(pond);
  const qs = major === undefined ? '' : `?major=${major}`;
  return getJSON<{ tables: TableInfo[] }>(`/ponds/${encodeURIComponent(name)}/tables${qs}`).then((d) => d.tables);
}

// A published non-tabular Object (an ML model, a serialised blob) — see plans/objects.md.
export interface ObjectInfo {
  name: string;
  size: number | null; // total byte size (payload sum for a directory Object)
  f: string | null; // the run freshness that produced it (ISO)
  is_dir: boolean; // a directory Object (published/downloaded as a unit) vs a single file
  ext: string; // the single-file Object's extension (e.g. ".pkl"); "" for a dir Object or an extension-less blob
}

// The non-tabular Objects this Pond's major line has published — the viewer's Objects list.
export async function fetchObjects(pond: string): Promise<ObjectInfo[]> {
  const { name, major } = splitPond(pond);
  const qs = major === undefined ? '' : `?major=${major}`;
  return getJSON<{ objects: ObjectInfo[] }>(`/ponds/${encodeURIComponent(name)}/objects${qs}`).then((d) => d.objects);
}

// Download one Object (a single file, or a directory Object as a zip). Fetched with auth then handed to the
// browser as a blob (a plain link wouldn't carry the auth header the Catchment may require).
export async function downloadObject(pond: string, obj: ObjectInfo): Promise<void> {
  const { name, major } = splitPond(pond);
  const qs = major === undefined ? '' : `?major=${major}`;
  const url = `${apiBase()}/ponds/${encodeURIComponent(name)}/objects/${encodeURIComponent(obj.name)}${qs}`;
  const res = await apiFetch(url, { headers: authHeaders() });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`download failed: ${res.status}`);
  const blob = await res.blob();
  const href = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = href;
  a.download = obj.is_dir ? `${obj.name}.zip` : `${obj.name}${obj.ext}`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(href);
}

// Delete a table (its data + registry state); the Catchment forces a rebuild run. Full access only.
export async function deleteTable(pond: string, table: string): Promise<void> {
  const { name, major } = splitPond(pond);
  const qs = major === undefined ? '' : `?major=${major}`;
  const res = await apiFetch(
    `${apiBase()}/ponds/${encodeURIComponent(name)}/tables/${encodeURIComponent(table)}${qs}`,
    { method: 'DELETE', headers: authHeaders() },
  );
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `delete failed: ${res.status}`);
}

// Delete a published Object. Requires the Pond to be idle (409 otherwise). Full access only.
export async function deleteObject(pond: string, name: string): Promise<void> {
  const { name: pn, major } = splitPond(pond);
  const qs = major === undefined ? '' : `?major=${major}`;
  const res = await apiFetch(
    `${apiBase()}/ponds/${encodeURIComponent(pn)}/objects/${encodeURIComponent(name)}${qs}`,
    { method: 'DELETE', headers: authHeaders() },
  );
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `delete failed: ${res.status}`);
}

// The distinct run freshnesses (newest-first) of a Trickle table — the window selector's options.
export async function fetchFreshness(pond: string, table: string): Promise<{ freshness: string[]; floor: string | null }> {
  const { name, major } = splitPond(pond);
  const params = new URLSearchParams();
  if (major !== undefined) params.set('major', String(major));
  return getJSON(`/ponds/${encodeURIComponent(name)}/tables/${encodeURIComponent(table)}/runs?${params}`);
}

// What a Run reported with pond.report(): its own facts, and those of the upstream Runs whose data it read.
export interface RunReports {
  f: string;
  reports: Record<string, unknown> | null;
  upstream: { pond: string; f: string; reports: Record<string, unknown> }[];
}

export async function fetchRunReports(pond: string, f: string): Promise<RunReports> {
  const { name, major } = splitPond(pond);
  const params = new URLSearchParams({ f });
  if (major !== undefined) params.set('major', String(major));
  return getJSON(`/ponds/${encodeURIComponent(name)}/reports?${params}`);
}

// The full changelog history of one record (merge Trickle), for the per-row history view.
export async function fetchHistory(pond: string, table: string, pk: Record<string, unknown>): Promise<PageResult> {
  const { name, major } = splitPond(pond);
  return postData<PageResult>('/query/history', { pond: name, major, table, pk });
}

// Total rows of a query — sizes the viewer's virtual scroll.
// A request of the data viewer's: ``queryId`` names it so /query/cancel can interrupt it on the Catchment, and
// ``signal`` aborts it here.
export interface Cancellable {
  queryId?: string;
  signal?: AbortSignal;
}
export async function fetchCount(q: DataQuery, c: Cancellable = {}): Promise<number> {
  return postData<{ count: number }>('/query/count', { ...queryBody(q), query_id: c.queryId }, c.signal)
    .then((d) => d.count);
}
// Stop the data viewer's query ``queryId`` on the Catchment (interrupt it, or refuse it if it hasn't started).
export async function cancelQuery(queryId: string): Promise<void> {
  await postData('/query/cancel', { query_id: queryId });
}

// A windowed read [offset, offset+limit) for the virtual grid. The server wraps the query in a subquery
// with LIMIT/OFFSET; a static Parquet scan is deterministic, so windows are stable.
export async function fetchPage(q: DataQuery & { limit: number; offset: number }, c: Cancellable = {}): Promise<PageResult> {
  return postData<PageResult>('/query/page', {
    ...queryBody(q), order_by: q.orderBy, order_desc: q.orderDesc, limit: q.limit, offset: q.offset,
    query_id: c.queryId,
  }, c.signal);
}

export function fetchWindows(pond: string): Promise<RawWindow[]> {
  return getJSON<{ windows: RawWindow[] }>(pondPath(pond, 'windows')).then((d) => d.windows);
}

export interface AddWindowBody {
  name: string;
  start_anchor: string;
  duration_seconds: number;
  freq_unit: FreqUnit;
  freq_interval: number;
  valid_days: string | null;
  until_time: string | null;
}

export function addWindow(pond: string, body: AddWindowBody): Promise<void> {
  return postJSON(pondPath(pond, 'windows'), body);
}

export function removeWindow(pond: string, name: string): Promise<void> {
  return postJSON(pondPath(pond, `windows/${encodeURIComponent(name)}/remove`));
}

// ─── Apps' Records and Media (plans/records-and-media.md) ─────────────────────

export interface AppDataTable {
  table: string;
  kind: 'table' | 'view';
  rows: number | null; // PostgreSQL's estimate; null before a table is first analysed
}

export interface AppDataLine {
  name: string;
  major: number;
  records: boolean;
  media: boolean;
  state: 'trial' | 'live' | 'retired';
  schema: string; // the Records schema, `{name}_v{major}` (records.{schema}.{table} in the query catalog)
  tables?: AppDataTable[];
  usage?: { files: number; bytes: number } | null;
}

export interface MediaFile {
  path: string;
  size: number;
  modified: string | null;
}

export async function fetchAppData(): Promise<{ lines: AppDataLine[]; records_error: string | null }> {
  return getJSON('/app-data');
}

const mediaPath = (name: string, major: number) => `/app-data/${encodeURIComponent(name)}/${major}/media`;

export async function fetchMedia(name: string, major: number): Promise<MediaFile[]> {
  return getJSON<{ files: MediaFile[] }>(mediaPath(name, major)).then((d) => d.files);
}

// Fetched with auth then handed to the browser as a blob (a plain link wouldn't carry the auth header).
export async function downloadMedia(name: string, major: number, path: string): Promise<void> {
  const res = await apiFetch(`${apiBase()}${mediaPath(name, major)}/file?path=${encodeURIComponent(path)}`,
                          { headers: authHeaders() });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error(`download failed: ${res.status}`);
  const href = URL.createObjectURL(await res.blob());
  const a = document.createElement('a');
  a.href = href;
  a.download = path.split('/').pop() || 'file';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 10_000);
}

export async function uploadMedia(name: string, major: number, path: string, file: File): Promise<void> {
  const form = new FormData();
  form.append('file', file);
  const res = await apiFetch(`${apiBase()}${mediaPath(name, major)}/file?path=${encodeURIComponent(path)}`,
                          { method: 'POST', headers: authHeaders(), body: form });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `upload failed: ${res.status}`);
}

export async function deleteMedia(name: string, major: number, path: string): Promise<void> {
  const res = await apiFetch(`${apiBase()}${mediaPath(name, major)}/file?path=${encodeURIComponent(path)}`,
                          { method: 'DELETE', headers: authHeaders() });
  if (res.status === 401) throw new UnauthorizedError();
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? `delete failed: ${res.status}`);
}
