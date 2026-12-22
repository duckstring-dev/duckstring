import type { Pond, PondId } from './types';

export interface PipelineGroup {
  /** Stable key derived from sorted root Pond IDs (or sorted member IDs). */
  id: string;
  /** Short name derived from the root Ponds of this disconnected subgraph. */
  label: string;
  /** Distinct leaf/outlet Pond names in this subgraph (for dropdown context). */
  outlets: string[];
  /** All local Pond IDs belonging to this subgraph. */
  pondIds: PondId[];
  /** Root Pond IDs (zero local sources within this subgraph). */
  roots: PondId[];
}

export interface Point {
  x: number;
  y: number;
}

export interface Rect {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface EdgeEndpoints {
  sx: number;
  sy: number;
  tx: number;
  ty: number;
}

export type EdgeRoute =
  | { kind: 'direct' }
  | { kind: 'corridor'; uEnter: number; uExit: number; vLane: number }
  | { kind: 'monotone'; points: Point[] };

function displayPondName(p: Pond): string {
  if (p.isSpout) return p.name.split('#').slice(1).join('#') || p.name;
  if (p.isCopy) {
    const parts = p.name.split(':');
    if (parts.length >= 3) return `${parts.slice(2).join(':')} → ${parts[1]}`;
  }
  return p.name;
}

/**
 * Partition local Ponds into disconnected pipelines (undirected connected components).
 * Ponds sharing a source-sink edge OR a declared external source stay in the same component.
 */
export function computePipelines(ponds: Record<PondId, Pond>): PipelineGroup[] {
  const ids = Object.keys(ponds);
  if (ids.length === 0) return [];

  const adj = new Map<PondId, Set<PondId>>();
  for (const id of ids) adj.set(id, new Set());

  const byExternal = new Map<string, PondId[]>();
  for (const p of Object.values(ponds)) {
    for (const src of p.sources) {
      if (ponds[src]) {
        adj.get(p.id)!.add(src);
        adj.get(src)!.add(p.id);
      }
    }
    for (const ext of p.external ?? []) {
      const list = byExternal.get(ext);
      if (list) list.push(p.id);
      else byExternal.set(ext, [p.id]);
    }
  }
  for (const group of byExternal.values()) {
    for (let i = 1; i < group.length; i++) {
      adj.get(group[0])!.add(group[i]);
      adj.get(group[i])!.add(group[0]);
    }
  }

  const seen = new Set<PondId>();
  const groups: PipelineGroup[] = [];

  for (const start of ids) {
    if (seen.has(start)) continue;
    const comp: PondId[] = [];
    const stack = [start];
    seen.add(start);
    while (stack.length > 0) {
      const cur = stack.pop()!;
      comp.push(cur);
      for (const nxt of adj.get(cur) ?? []) {
        if (!seen.has(nxt)) {
          seen.add(nxt);
          stack.push(nxt);
        }
      }
    }
    comp.sort();
    const compSet = new Set(comp);

    // Roots: no local sources inside this component.
    const roots = comp.filter((id) => !ponds[id].sources.some((s) => compSet.has(s)));
    const effectiveRoots = roots.length > 0 ? roots : [comp[0]];

    // Leaves/outlets: no local sinks inside this component.
    const hasSink = new Set<PondId>();
    for (const id of comp) {
      for (const s of ponds[id].sources) {
        if (compSet.has(s)) hasSink.add(s);
      }
    }
    const leaves = comp.filter((id) => !hasSink.has(id));

    const rootNames = [...new Set(effectiveRoots.map((id) => displayPondName(ponds[id])))].sort();
    const outletNames = [...new Set(leaves.map((id) => displayPondName(ponds[id])))].sort();

    const label =
      comp.length === 1
        ? displayPondName(ponds[comp[0]])
        : rootNames.length <= 2
          ? rootNames.join(', ')
          : `${rootNames.slice(0, 2).join(', ')} +${rootNames.length - 2}`;

    groups.push({
      id: effectiveRoots.join('|'),
      label,
      outlets: outletNames,
      pondIds: comp,
      roots: effectiveRoots,
    });
  }

  // Largest pipelines first, then alphabetical by label.
  groups.sort((a, b) => b.pondIds.length - a.pondIds.length || a.label.localeCompare(b.label));
  return groups;
}

/**
 * Compute all upstream and downstream Pond IDs (and edge keys `src->dst`) connected to `focusId`.
 */
export function computeLineageHighlight(
  focusId: PondId | null,
  ponds: Record<PondId, Pond>,
): { nodes: Set<PondId>; edges: Set<string> } | null {
  if (!focusId || !ponds[focusId]) return null;

  const children: Record<PondId, PondId[]> = {};
  for (const p of Object.values(ponds)) {
    for (const src of p.sources) {
      if (ponds[src]) (children[src] ??= []).push(p.id);
    }
  }

  const nodes = new Set<PondId>([focusId]);
  const edges = new Set<string>();

  // Walk upstream
  const up = [focusId];
  while (up.length > 0) {
    const cur = up.pop()!;
    for (const src of ponds[cur]?.sources ?? []) {
      if (!ponds[src]) continue;
      edges.add(`${src}->${cur}`);
      if (!nodes.has(src)) {
        nodes.add(src);
        up.push(src);
      }
    }
  }

  // Walk downstream
  const down = [focusId];
  while (down.length > 0) {
    const cur = down.pop()!;
    for (const snk of children[cur] ?? []) {
      edges.add(`${cur}->${snk}`);
      if (!nodes.has(snk)) {
        nodes.add(snk);
        down.push(snk);
      }
    }
  }

  return { nodes, edges };
}

interface UVRect {
  id: string;
  uMin: number;
  uMax: number;
  vMin: number;
  vMax: number;
}

function toUVRect(r: Rect, vertical: boolean): UVRect {
  return vertical
    ? { id: r.id, uMin: r.y, uMax: r.y + r.height, vMin: r.x, vMax: r.x + r.width }
    : { id: r.id, uMin: r.x, uMax: r.x + r.width, vMin: r.y, vMax: r.y + r.height };
}

function toUV(p: Point, vertical: boolean): { u: number; v: number } {
  return vertical ? { u: p.y, v: p.x } : { u: p.x, v: p.y };
}

function fromUV(u: number, v: number, vertical: boolean): Point {
  return vertical ? { x: v, y: u } : { x: u, y: v };
}

/** Exact Liang-Barsky segment-vs-AABB intersection test. */
function segmentHitsBox(
  u0: number,
  v0: number,
  u1: number,
  v1: number,
  uMin: number,
  uMax: number,
  vMin: number,
  vMax: number,
): boolean {
  let t0 = 0;
  let t1 = 1;
  const du = u1 - u0;
  const dv = v1 - v0;
  const checks: [number, number][] = [
    [-du, u0 - uMin],
    [du, uMax - u0],
    [-dv, v0 - vMin],
    [dv, vMax - v0],
  ];
  for (const [p, q] of checks) {
    if (p === 0) {
      if (q < 0) return false;
    } else {
      const r = q / p;
      if (p < 0) {
        if (r > t1) return false;
        if (r > t0) t0 = r;
      } else {
        if (r < t0) return false;
        if (r < t1) t1 = r;
      }
    }
  }
  return t0 <= t1;
}

function sigmoidControlOffset(du: number): number {
  return du > 0 ? du * 0.45 : Math.max(40, Math.abs(du) * 0.45);
}

/** Sample a monotonic cubic sigmoid in UV space and test against padded obstacles. */
function sigmoidHitsObstacles(
  u0: number,
  v0: number,
  u1: number,
  v1: number,
  obstacles: UVRect[],
  padU: number,
  padV: number,
): UVRect[] {
  const minU = Math.min(u0, u1);
  const maxU = Math.max(u0, u1);
  const minV = Math.min(v0, v1);
  const maxV = Math.max(v0, v1);

  const candidates = obstacles.filter(
    (r) =>
      maxU >= r.uMin - padU &&
      minU <= r.uMax + padU &&
      maxV >= r.vMin - padV &&
      minV <= r.vMax + padV,
  );
  if (candidates.length === 0) return [];

  const du = u1 - u0;
  const c = sigmoidControlOffset(du);
  const p1u = u0 + c;
  const p2u = u1 - c;

  const STEPS = 16;
  const hits = new Set<UVRect>();
  let prevU = u0;
  let prevV = v0;
  for (let i = 1; i <= STEPS; i++) {
    const t = i / STEPS;
    const mt = 1 - t;
    const mt2 = mt * mt;
    const t2 = t * t;
    const curU = mt2 * mt * u0 + 3 * mt2 * t * p1u + 3 * mt * t2 * p2u + t2 * t * u1;
    const curV = mt2 * mt * v0 + 3 * mt2 * t * v0 + 3 * mt * t2 * v1 + t2 * t * v1;
    for (const r of candidates) {
      if (
        !hits.has(r) &&
        segmentHitsBox(prevU, prevV, curU, curV, r.uMin - padU, r.uMax + padU, r.vMin - padV, r.vMax + padV)
      ) {
        hits.add(r);
      }
    }
    prevU = curU;
    prevV = curV;
  }
  return [...hits];
}

function corridorHitsObstacles(
  su: number,
  sv: number,
  tu: number,
  tv: number,
  uEnter: number,
  uExit: number,
  vLane: number,
  obstacles: UVRect[],
  padU: number,
  padV: number,
): boolean {
  if (Math.abs(sv - vLane) < 1) {
    if (obstacles.some((r) => segmentHitsBox(su, vLane, uExit, vLane, r.uMin - padU, r.uMax + padU, r.vMin - padV, r.vMax + padV))) {
      return true;
    }
  } else {
    if (sigmoidHitsObstacles(su, sv, uEnter, vLane, obstacles, padU, padV).length > 0) return true;
    if (
      uExit > uEnter + 1 &&
      obstacles.some((r) => segmentHitsBox(uEnter, vLane, uExit, vLane, r.uMin - padU, r.uMax + padU, r.vMin - padV, r.vMax + padV))
    ) {
      return true;
    }
  }
  if (Math.abs(tv - vLane) < 1) {
    if (obstacles.some((r) => segmentHitsBox(uExit, vLane, tu, vLane, r.uMin - padU, r.uMax + padU, r.vMin - padV, r.vMax + padV))) {
      return true;
    }
  } else {
    if (sigmoidHitsObstacles(uExit, vLane, tu, tv, obstacles, padU, padV).length > 0) return true;
  }
  return false;
}

export interface RouteEdgeSpec {
  id: string;
  sourceId: string;
  targetId: string;
  endpoints: EdgeEndpoints;
  dagrePoints?: Point[];
}

/**
 * Route a batch of DAG edges against all node bounding boxes so that:
 * 1. Every edge with a clear line of sight renders as a single strictly monotonic cubic sigmoid.
 * 2. Edges blocked by intermediate nodes glide through a clean flat corridor (monotonic whenever
 *    geometrically possible), staggered so parallel bypass tracks don't merge.
 * 3. Complex multi-bend staircases fall back to Fritsch-Carlson monotone cubic splines (zero overshoot).
 */
export function routeDagEdges(
  specs: RouteEdgeSpec[],
  rects: Rect[],
  vertical: boolean,
): Record<string, EdgeRoute> {
  const uvRects = rects.map((r) => toUVRect(r, vertical));
  const routes: Record<string, EdgeRoute> = {};

  const PAD_U = 8;
  const PAD_V = 12;
  const LANE_CLEAR = 24;
  const LANE_STEP = 14;

  interface BlockedSpec {
    spec: RouteEdgeSpec;
    su: number;
    sv: number;
    tu: number;
    tv: number;
    obstacles: UVRect[];
    hits: UVRect[];
    hintV: number | null;
  }

  const blocked: BlockedSpec[] = [];

  for (const spec of specs) {
    const start = toUV({ x: spec.endpoints.sx, y: spec.endpoints.sy }, vertical);
    const end = toUV({ x: spec.endpoints.tx, y: spec.endpoints.ty }, vertical);

    // Backward or zero-span edge: let direct sigmoid handle gracefully.
    if (end.u <= start.u + 4) {
      routes[spec.id] = { kind: 'direct' };
      continue;
    }

    const obstacles = uvRects.filter(
      (r) =>
        r.id !== spec.sourceId &&
        r.id !== spec.targetId &&
        r.uMax > start.u - PAD_U &&
        r.uMin < end.u + PAD_U,
    );

    const hits = sigmoidHitsObstacles(start.u, start.v, end.u, end.v, obstacles, PAD_U, PAD_V);
    if (hits.length === 0) {
      routes[spec.id] = { kind: 'direct' };
      continue;
    }

    // Extract dagre's average interior cross-axis coordinate as a gentle tie-breaker.
    let hintV: number | null = null;
    if (spec.dagrePoints && spec.dagrePoints.length >= 3) {
      const inner = spec.dagrePoints.slice(1, -1).map((p) => toUV(p, vertical).v);
      hintV = inner.reduce((a, b) => a + b, 0) / inner.length;
    }

    blocked.push({
      spec,
      su: start.u,
      sv: start.v,
      tu: end.u,
      tv: end.v,
      obstacles,
      hits,
      hintV,
    });
  }

  // Deterministic ordering so parallel bypass tracks stay tidy and uncrossed.
  blocked.sort((a, b) => a.sv - b.sv || a.tv - b.tv || a.spec.id.localeCompare(b.spec.id));

  const usedLanes: Array<{ uEnter: number; uExit: number; vLane: number }> = [];

  for (const item of blocked) {
    const { spec, su, sv, tu, tv, obstacles, hits, hintV } = item;

    // Candidate corridor entry/exit pairs along u: first tight around direct hits, then across all span obstacles.
    const uPairs: Array<[number, number]> = [];
    const addUPair = (obsList: UVRect[]) => {
      if (obsList.length === 0) return;
      const minU = Math.min(...obsList.map((r) => r.uMin));
      const maxU = Math.max(...obsList.map((r) => r.uMax));
      const margin = vertical ? 14 : 18;
      const minRun = vertical ? 24 : 32;
      let uEnter = Math.max(su + minRun, minU - margin);
      let uExit = Math.min(tu - minRun, maxU + margin);
      if (uEnter > uExit) {
        const mid = (uEnter + uExit) / 2;
        uEnter = mid;
        uExit = mid;
      }
      uPairs.push([uEnter, uExit]);
    };
    addUPair(hits);
    addUPair(obstacles);

    // Candidate vLane positions: monotonic midpoint, endpoints, obstacle skirts, inter-obstacle gaps, global skirts, dagre hint.
    const candSet: number[] = [
      (sv + tv) / 2,
      sv,
      tv,
    ];
    for (const r of obstacles) {
      candSet.push(r.vMin - LANE_CLEAR, r.vMax + LANE_CLEAR);
    }
    if (obstacles.length > 0) {
      const globalTop = Math.min(...obstacles.map((r) => r.vMin));
      const globalBot = Math.max(...obstacles.map((r) => r.vMax));
      candSet.push(globalTop - LANE_CLEAR, globalBot + LANE_CLEAR);
      candSet.push(globalTop - LANE_CLEAR - LANE_STEP, globalBot + LANE_CLEAR + LANE_STEP);
    }
    // Channel midpoints between vertically stacked obstacles.
    const byV = [...obstacles].sort((a, b) => a.vMin - b.vMin);
    for (let i = 0; i < byV.length - 1; i++) {
      const gap = byV[i + 1].vMin - byV[i].vMax;
      if (gap >= PAD_V * 2 + 4) {
        candSet.push((byV[i].vMax + byV[i + 1].vMin) / 2);
      }
    }
    if (hintV !== null) candSet.push(hintV);

    // Add staggered offsets around already-used lanes so parallel bypass wires sit side by side.
    for (const ul of usedLanes) {
      candSet.push(ul.vLane - LANE_STEP, ul.vLane + LANE_STEP);
    }

    const baseTravel = Math.abs(tv - sv);
    let best: { uEnter: number; uExit: number; vLane: number; score: number } | null = null;

    for (const [uEnter, uExit] of uPairs) {
      for (const vLane of candSet) {
        if (corridorHitsObstacles(su, sv, tu, tv, uEnter, uExit, vLane, obstacles, PAD_U - 2, PAD_V - 2)) {
          continue;
        }

        // Non-monotonic detour is 0 for any vLane between sv and tv, and 2x overshoot outside.
        const detour = Math.abs(sv - vLane) + Math.abs(vLane - tv) - baseTravel;

        // Minimum vertical clearance from obstacles overlapping the flat corridor.
        let minClear = 48;
        for (const r of obstacles) {
          if (r.uMax >= uEnter - PAD_U && r.uMin <= uExit + PAD_U) {
            const dist = vLane < r.vMin ? r.vMin - vLane : vLane > r.vMax ? vLane - r.vMax : 0;
            if (dist < minClear) minClear = dist;
          }
        }
        const hugPenalty = minClear < 20 ? (20 - minClear) * 3 : 0;

        // Penalize sitting directly on top of another bypass wire in the same span.
        let overlapPenalty = 0;
        for (const ul of usedLanes) {
          if (ul.uExit >= uEnter && ul.uEnter <= uExit) {
            const sep = Math.abs(ul.vLane - vLane);
            if (sep < LANE_STEP - 2) overlapPenalty += 80 + (LANE_STEP - sep) * 4;
          }
        }

        // Prefer gentle, balanced curves on both ends rather than one steep cliff.
        const balanceCost = Math.max(Math.abs(sv - vLane), Math.abs(vLane - tv)) * 0.25;
        const hintCost = hintV !== null ? Math.abs(vLane - hintV) * 0.02 : 0;

        const score = detour * 10 + overlapPenalty + hugPenalty + balanceCost + hintCost;
        if (!best || score < best.score) {
          best = { uEnter, uExit, vLane, score };
        }
      }
    }

    if (best) {
      usedLanes.push({ uEnter: best.uEnter, uExit: best.uExit, vLane: best.vLane });
      routes[spec.id] = {
        kind: 'corridor',
        uEnter: best.uEnter,
        uExit: best.uExit,
        vLane: best.vLane,
      };
      continue;
    }

    // Tier 3 fallback: simplified dagre interior waypoints rendered with Fritsch-Carlson monotone spline.
    const innerPts: Point[] = [];
    if (spec.dagrePoints && spec.dagrePoints.length >= 3) {
      let lastU = su;
      for (const p of spec.dagrePoints.slice(1, -1)) {
        const uv = toUV(p, vertical);
        if (uv.u > lastU + 16 && uv.u < tu - 16) {
          innerPts.push(p);
          lastU = uv.u;
        }
      }
    }
    routes[spec.id] = innerPts.length > 0 ? { kind: 'monotone', points: innerPts } : { kind: 'direct' };
  }

  return routes;
}

function appendSigmoidSegment(
  u0: number,
  v0: number,
  u1: number,
  v1: number,
  vertical: boolean,
): string {
  if (Math.abs(v1 - v0) < 0.5) {
    const end = fromUV(u1, v1, vertical);
    return ` L ${end.x.toFixed(1)} ${end.y.toFixed(1)}`;
  }
  const c = sigmoidControlOffset(u1 - u0);
  const c1 = fromUV(u0 + c, v0, vertical);
  const c2 = fromUV(u1 - c, v1, vertical);
  const p1 = fromUV(u1, v1, vertical);
  return ` C ${c1.x.toFixed(1)} ${c1.y.toFixed(1)}, ${c2.x.toFixed(1)} ${c2.y.toFixed(1)}, ${p1.x.toFixed(1)} ${p1.y.toFixed(1)}`;
}

/** Fritsch-Carlson monotone cubic spline through points strictly ordered along the flow axis. */
function buildMonotoneSpline(pts: Point[], vertical: boolean): string {
  const uv = pts.map((p) => toUV(p, vertical));
  const n = uv.length;
  const m: number[] = [];
  for (let i = 0; i < n - 1; i++) {
    const du = Math.max(1e-3, uv[i + 1].u - uv[i].u);
    m.push((uv[i + 1].v - uv[i].v) / du);
  }
  const slopes = new Array<number>(n).fill(0);
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) {
      slopes[i] = 0;
    } else {
      const h = (2 * m[i - 1] * m[i]) / (m[i - 1] + m[i]);
      const cap = 3 * Math.min(Math.abs(m[i - 1]), Math.abs(m[i]));
      slopes[i] = Math.sign(h) * Math.min(Math.abs(h), cap);
    }
  }

  let d = `M ${pts[0].x} ${pts[0].y}`;
  for (let i = 0; i < n - 1; i++) {
    const u0 = uv[i].u;
    const v0 = uv[i].v;
    const u1 = uv[i + 1].u;
    const v1 = uv[i + 1].v;
    const h = u1 - u0;
    const c1 = fromUV(u0 + h / 3, v0 + (slopes[i] * h) / 3, vertical);
    const c2 = fromUV(u1 - h / 3, v1 - (slopes[i + 1] * h) / 3, vertical);
    const p1 = fromUV(u1, v1, vertical);
    d += ` C ${c1.x.toFixed(1)} ${c1.y.toFixed(1)}, ${c2.x.toFixed(1)} ${c2.y.toFixed(1)}, ${p1.x.toFixed(1)} ${p1.y.toFixed(1)}`;
  }
  return d;
}

/**
 * Render an SVG path from a precomputed `EdgeRoute` (or clean monotonic cubic sigmoid fallback
 * when no route is provided or when a node has been manually dragged away from its layout position).
 */
export function buildRoutedSplinePath(
  sourceX: number,
  sourceY: number,
  targetX: number,
  targetY: number,
  route: EdgeRoute | undefined,
  vertical: boolean,
  layoutEndpoints?: EdgeEndpoints,
): string {
  const dragged =
    layoutEndpoints != null &&
    (Math.abs(sourceX - layoutEndpoints.sx) > 4 ||
      Math.abs(sourceY - layoutEndpoints.sy) > 4 ||
      Math.abs(targetX - layoutEndpoints.tx) > 4 ||
      Math.abs(targetY - layoutEndpoints.ty) > 4);

  const start = toUV({ x: sourceX, y: sourceY }, vertical);
  const end = toUV({ x: targetX, y: targetY }, vertical);

  if (!route || dragged || route.kind === 'direct') {
    return `M ${sourceX} ${sourceY}${appendSigmoidSegment(start.u, start.v, end.u, end.v, vertical)}`;
  }

  if (route.kind === 'corridor') {
    const { uEnter, uExit, vLane } = route;
    let d = `M ${sourceX} ${sourceY}`;
    if (Math.abs(start.v - vLane) < 1 && Math.abs(end.v - vLane) < 1) {
      d += ` L ${targetX} ${targetY}`;
      return d;
    }
    if (Math.abs(start.v - vLane) < 1) {
      const pExit = fromUV(uExit, vLane, vertical);
      d += ` L ${pExit.x.toFixed(1)} ${pExit.y.toFixed(1)}`;
      d += appendSigmoidSegment(uExit, vLane, end.u, end.v, vertical);
      return d;
    }
    if (Math.abs(end.v - vLane) < 1) {
      d += appendSigmoidSegment(start.u, start.v, uEnter, vLane, vertical);
      d += ` L ${targetX} ${targetY}`;
      return d;
    }
    d += appendSigmoidSegment(start.u, start.v, uEnter, vLane, vertical);
    if (uExit > uEnter + 1) {
      const pExit = fromUV(uExit, vLane, vertical);
      d += ` L ${pExit.x.toFixed(1)} ${pExit.y.toFixed(1)}`;
    }
    d += appendSigmoidSegment(uExit, vLane, end.u, end.v, vertical);
    return d;
  }

  // Monotone spline through interior waypoints (Fritsch-Carlson, zero overshoot).
  const pts: Point[] = [{ x: sourceX, y: sourceY }, ...route.points, { x: targetX, y: targetY }];
  return buildMonotoneSpline(pts, vertical);
}
