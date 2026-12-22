import type { Point } from './pipelines';

export interface PcbNodeInput {
  id: string;
  /** Minimum width (horizontal extent). */
  minWidth: number;
  /** Minimum body height excluding any bottom demand strip. */
  minBodyHeight: number;
  /** Extra height below the body (e.g. recurring Refresh / Tap strip). */
  footerHeight?: number;
}

export interface PcbEdgeInput {
  id: string;
  source: string;
  target: string;
  /** Higher priority traces stay on top copper at crossings (e.g. demand/active). */
  priority?: number;
}

export interface PcbPin {
  id: string;
  edgeId: string;
  /** Pixel offset from node top (LR) or node left (TB). */
  offset: number;
}

export interface PcbNodeLayout {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
  bodyHeight: number;
  inPins: PcbPin[];
  outPins: PcbPin[];
}

export interface PcbEdgeRoute {
  id: string;
  source: string;
  target: string;
  sourceHandle: string;
  targetHandle: string;
  /** Top-copper polyline pieces (each rendered solid above any underpass). */
  topSegments: Point[][];
  /** Bottom-copper dimmed underpass polyline pieces (broken cleanly at exact crossings). */
  underSegments: Point[][];
  /** Via ring centers where the trace drops to / rises from the bottom copper layer. */
  vias: Point[];
  /** Exact crossing count this trace participates in as the underpass. */
  underpassCount: number;
}

export interface PcbConfig {
  direction: 'LR' | 'TB';
  portPitch: number;
  portPad: number;
  rowGap: number;
  channelBase: number;
  trackPitch: number;
  busPitch: number;
  chamfer: number;
  stub: number;
  componentGap: number;
}

export const POND_PCB_CONFIG: Omit<PcbConfig, 'direction'> = {
  portPitch: 18,
  portPad: 18,
  rowGap: 36,
  channelBase: 96,
  trackPitch: 12,
  busPitch: 13,
  chamfer: 10,
  stub: 18,
  componentGap: 56,
};

export const RIPPLE_PCB_CONFIG: Omit<PcbConfig, 'direction'> = {
  portPitch: 14,
  portPad: 14,
  rowGap: 18,
  channelBase: 48,
  trackPitch: 9,
  busPitch: 10,
  chamfer: 7,
  stub: 12,
  componentGap: 24,
};

export interface PcbLayoutResult {
  nodes: Record<string, PcbNodeLayout>;
  edges: Record<string, PcbEdgeRoute>;
  width: number;
  height: number;
  crossingCount: number;
}

interface InternalNode {
  id: string;
  minWidth: number;
  minBodyHeight: number;
  footerHeight: number;
  inEdges: InternalEdge[];
  outEdges: InternalEdge[];
  rank: number;
  u: number;
  v: number;
  uSize: number;
  vPinSize: number;
  vTotalSize: number;
  vc: number;
  inPins: PcbPin[];
  outPins: PcbPin[];
}

interface InternalEdge {
  id: string;
  source: string;
  target: string;
  priority: number;
  sourceHandle: string;
  targetHandle: string;
  su: number;
  sv: number;
  tu: number;
  tv: number;
  vBus: number | null;
  uTrack: number;
  uEnter: number;
  uExit: number;
  spanRanks: number;
  pts: Point[];
  cumLen: number[];
  totalLen: number;
  bbox: { minX: number; maxX: number; minY: number; maxY: number };
  underWindows: Array<[number, number]>;
  crossDists: number[];
}

function fromUV(u: number, v: number, vertical: boolean): Point {
  return vertical ? { x: v, y: u } : { x: u, y: v };
}

function segIntersect(a1: Point, a2: Point, b1: Point, b2: Point): { x: number; y: number; t: number; u: number } | null {
  // Fast segment AABB reject
  if (
    Math.max(a1.x, a2.x) < Math.min(b1.x, b2.x) - 0.5 ||
    Math.min(a1.x, a2.x) > Math.max(b1.x, b2.x) + 0.5 ||
    Math.max(a1.y, a2.y) < Math.min(b1.y, b2.y) - 0.5 ||
    Math.min(a1.y, a2.y) > Math.max(b1.y, b2.y) + 0.5
  ) {
    return null;
  }
  const dx1 = a2.x - a1.x;
  const dy1 = a2.y - a1.y;
  const dx2 = b2.x - b1.x;
  const dy2 = b2.y - b1.y;
  const denom = dx1 * dy2 - dy1 * dx2;
  if (Math.abs(denom) < 1e-6) return null;
  const t = ((b1.x - a1.x) * dy2 - (b1.y - a1.y) * dx2) / denom;
  const u = ((b1.x - a1.x) * dy1 - (b1.y - a1.y) * dx1) / denom;
  if (t >= -1e-4 && t <= 1 + 1e-4 && u >= -1e-4 && u <= 1 + 1e-4) {
    const tc = Math.max(0, Math.min(1, t));
    const uc = Math.max(0, Math.min(1, u));
    return { x: a1.x + tc * dx1, y: a1.y + tc * dy1, t: tc, u: uc };
  }
  return null;
}

function slicePolyline(pts: Point[], cumLen: number[], d0: number, d1: number): Point[] {
  if (d1 <= d0 + 0.25) return [];
  const total = cumLen[cumLen.length - 1];
  const pointAt = (d: number): Point => {
    if (d <= 0) return pts[0];
    if (d >= total) return pts[pts.length - 1];
    for (let i = 0; i < cumLen.length - 1; i++) {
      if (d >= cumLen[i] && d <= cumLen[i + 1]) {
        const seg = Math.max(1e-6, cumLen[i + 1] - cumLen[i]);
        const frac = (d - cumLen[i]) / seg;
        return {
          x: pts[i].x + frac * (pts[i + 1].x - pts[i].x),
          y: pts[i].y + frac * (pts[i + 1].y - pts[i].y),
        };
      }
    }
    return pts[pts.length - 1];
  };

  const out: Point[] = [pointAt(d0)];
  for (let i = 1; i < pts.length - 1; i++) {
    if (cumLen[i] > d0 + 0.4 && cumLen[i] < d1 - 0.4) {
      out.push(pts[i]);
    }
  }
  out.push(pointAt(d1));
  return out;
}

export function pointsToSvgPath(pts: Point[]): string {
  if (pts.length === 0) return '';
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`;
  for (let i = 1; i < pts.length; i++) {
    d += ` L ${pts[i].x.toFixed(1)} ${pts[i].y.toFixed(1)}`;
  }
  return d;
}

export function shiftPcbRoute(route: PcbEdgeRoute, dx: number, dy: number): PcbEdgeRoute {
  const shiftPts = (pts: Point[]) => pts.map((p) => ({ x: p.x + dx, y: p.y + dy }));
  return {
    ...route,
    topSegments: route.topSegments.map(shiftPts),
    underSegments: route.underSegments.map(shiftPts),
    vias: shiftPts(route.vias),
  };
}

/** Route a single connected component in (u, v) flow coordinates, returning its local bounding box. */
function layoutComponent(
  compNodes: PcbNodeInput[],
  compEdges: PcbEdgeInput[],
  cfg: PcbConfig,
): {
  nodes: PcbNodeLayout[];
  edges: PcbEdgeRoute[];
  minU: number;
  minV: number;
  maxU: number;
  maxV: number;
  crossingCount: number;
} {
  const vertical = cfg.direction === 'TB';
  const nodeMap = new Map<string, InternalNode>();
  for (const n of compNodes) {
    nodeMap.set(n.id, {
      id: n.id,
      minWidth: n.minWidth,
      minBodyHeight: n.minBodyHeight,
      footerHeight: n.footerHeight ?? 0,
      inEdges: [],
      outEdges: [],
      rank: 0,
      u: 0,
      v: 0,
      uSize: 0,
      vPinSize: 0,
      vTotalSize: 0,
      vc: 0,
      inPins: [],
      outPins: [],
    });
  }

  const edges: InternalEdge[] = [];
  for (const e of compEdges) {
    const src = nodeMap.get(e.source);
    const dst = nodeMap.get(e.target);
    if (!src || !dst || e.source === e.target) continue;
    const ie: InternalEdge = {
      id: e.id,
      source: e.source,
      target: e.target,
      priority: e.priority ?? 0,
      sourceHandle: '',
      targetHandle: '',
      su: 0,
      sv: 0,
      tu: 0,
      tv: 0,
      vBus: null,
      uTrack: 0,
      uEnter: 0,
      uExit: 0,
      spanRanks: 1,
      pts: [],
      cumLen: [],
      totalLen: 0,
      bbox: { minX: 0, maxX: 0, minY: 0, maxY: 0 },
      underWindows: [],
      crossDists: [],
    };
    edges.push(ie);
    src.outEdges.push(ie);
    dst.inEdges.push(ie);
  }

  // 1. Longest-path rank assignment (cycle-guarded).
  const maxIter = compNodes.length + 2;
  for (let iter = 0; iter < maxIter; iter++) {
    let changed = false;
    for (const e of edges) {
      const u = nodeMap.get(e.source)!;
      const v = nodeMap.get(e.target)!;
      if (v.rank <= u.rank) {
        v.rank = u.rank + 1;
        changed = true;
      }
    }
    if (!changed) break;
  }

  const allNodes = [...nodeMap.values()];
  const maxRank = allNodes.reduce((m, n) => Math.max(m, n.rank), 0);
  const ranks: InternalNode[][] = Array.from({ length: maxRank + 1 }, () => []);
  for (const n of allNodes) ranks[n.rank].push(n);
  for (const col of ranks) col.sort((a, b) => a.id.localeCompare(b.id));

  // 2. Barycenter sweep ordering within each rank to minimize crossings.
  for (let iter = 0; iter < 6; iter++) {
    for (let r = 1; r <= maxRank; r++) {
      const prevPos = new Map<string, number>();
      for (let pr = 0; pr < r; pr++) {
        ranks[pr].forEach((n, idx) => prevPos.set(n.id, idx / Math.max(1, ranks[pr].length - 1)));
      }
      ranks[r].sort((a, b) => {
        const ba = a.inEdges.length
          ? a.inEdges.reduce((s, e) => s + (prevPos.get(e.source) ?? 0.5), 0) / a.inEdges.length
          : 0.5;
        const bb = b.inEdges.length
          ? b.inEdges.reduce((s, e) => s + (prevPos.get(e.source) ?? 0.5), 0) / b.inEdges.length
          : 0.5;
        return ba - bb || a.id.localeCompare(b.id);
      });
    }
    for (let r = maxRank - 1; r >= 0; r--) {
      const nextPos = new Map<string, number>();
      for (let nr = r + 1; nr <= maxRank; nr++) {
        ranks[nr].forEach((n, idx) => nextPos.set(n.id, idx / Math.max(1, ranks[nr].length - 1)));
      }
      ranks[r].sort((a, b) => {
        const ba = a.outEdges.length
          ? a.outEdges.reduce((s, e) => s + (nextPos.get(e.target) ?? 0.5), 0) / a.outEdges.length
          : 0.5;
        const bb = b.outEdges.length
          ? b.outEdges.reduce((s, e) => s + (nextPos.get(e.target) ?? 0.5), 0) / b.outEdges.length
          : 0.5;
        return ba - bb || a.id.localeCompare(b.id);
      });
    }
  }

  // 3. Size each node so all parallel pins fit with generous pitch.
  for (const n of allNodes) {
    const maxPins = Math.max(n.inEdges.length, n.outEdges.length, 1);
    const neededPinSpan = (maxPins - 1) * cfg.portPitch + cfg.portPad * 2;
    if (vertical) {
      n.uSize = n.minBodyHeight + n.footerHeight;
      n.vPinSize = Math.max(n.minWidth, neededPinSpan);
      n.vTotalSize = n.vPinSize;
    } else {
      n.uSize = n.minWidth;
      n.vPinSize = Math.max(n.minBodyHeight, neededPinSpan);
      n.vTotalSize = n.vPinSize + n.footerHeight;
    }
  }

  // 4. Compute rank flow-axis positions with dynamic channel width sized to track count.
  const rankUSize = ranks.map((col) => Math.max(0, ...col.map((n) => n.uSize)));
  const channelTracks = new Array<number>(maxRank).fill(0);
  for (const e of edges) {
    const r0 = nodeMap.get(e.source)!.rank;
    const r1 = nodeMap.get(e.target)!.rank;
    if (r1 === r0 + 1) {
      channelTracks[r0]++;
    } else if (r1 > r0 + 1) {
      channelTracks[r0]++;
      channelTracks[r1 - 1]++;
    }
  }

  const rankU: number[] = [0];
  for (let r = 0; r < maxRank; r++) {
    const chW = Math.max(
      cfg.channelBase,
      cfg.stub * 2 + cfg.chamfer * 2 + Math.max(1, channelTracks[r]) * cfg.trackPitch + 18,
    );
    rankU.push(rankU[r] + rankUSize[r] + chW);
  }

  // 5. Place nodes along the cross axis (centered around the tallest rank).
  const rankVExtent = ranks.map(
    (col) => col.reduce((s, n) => s + n.vTotalSize, 0) + Math.max(0, col.length - 1) * cfg.rowGap,
  );
  const maxVExtent = Math.max(0, ...rankVExtent);

  for (let r = 0; r <= maxRank; r++) {
    let curV = (maxVExtent - rankVExtent[r]) / 2;
    for (const n of ranks[r]) {
      // Center narrower nodes cleanly within their rank band along u.
      n.u = rankU[r] + (rankUSize[r] - n.uSize) / 2;
      n.v = curV;
      n.vc = curV + n.vPinSize / 2;
      curV += n.vTotalSize + cfg.rowGap;
    }
  }

  // 6. Assign staggered cross-axis bus corridors for skip-rank edges before sorting node pins.
  const skipEdges = edges.filter((e) => nodeMap.get(e.target)!.rank - nodeMap.get(e.source)!.rank > 1);
  const adjEdges = edges.filter((e) => nodeMap.get(e.target)!.rank - nodeMap.get(e.source)!.rank <= 1);

  const usedBuses: Array<{ r0: number; r1: number; v: number }> = [];
  skipEdges.sort((a, b) => {
    const sa = nodeMap.get(a.source)!;
    const sb = nodeMap.get(b.source)!;
    const ta = nodeMap.get(a.target)!;
    const tb = nodeMap.get(b.target)!;
    return sa.vc + ta.vc - (sb.vc + tb.vc) || a.id.localeCompare(b.id);
  });

  const globalBot = allNodes.reduce((m, n) => Math.max(m, n.v + n.vTotalSize), 0);

  for (const e of skipEdges) {
    const src = nodeMap.get(e.source)!;
    const dst = nodeMap.get(e.target)!;
    const skipped = allNodes.filter((n) => n.rank > src.rank && n.rank < dst.rank);
    const sortedSkipped = [...skipped].sort((a, b) => a.v - b.v);

    const cands: number[] = [(src.vc + dst.vc) / 2, src.vc, dst.vc];
    if (skipped.length > 0) {
      const spanTop = Math.min(...skipped.map((n) => n.v));
      const spanBot = Math.max(...skipped.map((n) => n.v + n.vTotalSize));
      for (let k = 0; k < 6; k++) {
        cands.push(spanTop - 22 - k * cfg.busPitch);
        cands.push(spanBot + 22 + k * cfg.busPitch);
      }
      for (let i = 0; i < sortedSkipped.length - 1; i++) {
        const gTop = sortedSkipped[i].v + sortedSkipped[i].vTotalSize;
        const gBot = sortedSkipped[i + 1].v;
        if (gBot - gTop >= 26) {
          const mid = (gTop + gBot) / 2;
          cands.push(mid, mid - cfg.busPitch / 2, mid + cfg.busPitch / 2);
        }
      }
    }
    for (const ub of usedBuses) {
      cands.push(ub.v - cfg.busPitch, ub.v + cfg.busPitch);
    }

    const baseTravel = Math.abs(dst.vc - src.vc);
    let best: { vBus: number; score: number } | null = null;
    for (const vBus of cands) {
      const hitsSkipped = skipped.some((n) => vBus >= n.v - 13 && vBus <= n.v + n.vTotalSize + 13);
      if (hitsSkipped) continue;

      const detour = Math.abs(src.vc - vBus) + Math.abs(vBus - dst.vc) - baseTravel;
      let overlapPen = 0;
      for (const ub of usedBuses) {
        if (ub.r1 > src.rank && ub.r0 < dst.rank) {
          const sep = Math.abs(ub.v - vBus);
          if (sep < cfg.busPitch - 1) overlapPen += 200 + (cfg.busPitch - sep) * 10;
        }
      }
      const balance = Math.max(Math.abs(src.vc - vBus), Math.abs(vBus - dst.vc)) * 0.15;
      const score = detour * 10 + overlapPen + balance;
      if (!best || score < best.score) best = { vBus, score };
    }
    e.vBus = best ? best.vBus : globalBot + 28;
    usedBuses.push({ r0: src.rank, r1: dst.rank, v: e.vBus });
  }

  // 7. Sort outgoing & incoming pins on each node by departure/arrival cross-axis target so pins never cross at the chip edge.
  const pinOffset = (node: InternalNode, idx: number, total: number): number => {
    if (total <= 1) return node.vPinSize / 2;
    const span = (total - 1) * cfg.portPitch;
    return (node.vPinSize - span) / 2 + idx * cfg.portPitch;
  };

  for (const n of allNodes) {
    n.outEdges.sort((a, b) => {
      const va = a.vBus != null ? a.vBus : nodeMap.get(a.target)!.vc;
      const vb = b.vBus != null ? b.vBus : nodeMap.get(b.target)!.vc;
      return va - vb || nodeMap.get(a.target)!.rank - nodeMap.get(b.target)!.rank || a.id.localeCompare(b.id);
    });
    n.outPins = n.outEdges.map((e, i) => {
      const off = pinOffset(n, i, n.outEdges.length);
      const hid = `out-${i}`;
      e.sourceHandle = hid;
      e.su = n.u + n.uSize;
      e.sv = n.v + off;
      return { id: hid, edgeId: e.id, offset: off };
    });

    n.inEdges.sort((a, b) => {
      const va = a.vBus != null ? a.vBus : nodeMap.get(a.source)!.vc;
      const vb = b.vBus != null ? b.vBus : nodeMap.get(b.source)!.vc;
      return va - vb || nodeMap.get(b.source)!.rank - nodeMap.get(a.source)!.rank || a.id.localeCompare(b.id);
    });
    n.inPins = n.inEdges.map((e, i) => {
      const off = pinOffset(n, i, n.inEdges.length);
      const hid = `in-${i}`;
      e.targetHandle = hid;
      e.tu = n.u;
      e.tv = n.v + off;
      return { id: hid, edgeId: e.id, offset: off };
    });
  }

  // 8. Assign crossing-minimizing vertical track slots inside each inter-rank channel.
  interface JogItem {
    edge: InternalEdge;
    phase: 'adj' | 'enter' | 'exit';
    v0: number;
    v1: number;
  }
  const channelJogs: JogItem[][] = Array.from({ length: maxRank }, () => []);

  for (const e of adjEdges) {
    const r0 = nodeMap.get(e.source)!.rank;
    const r1 = nodeMap.get(e.target)!.rank;
    if (r1 === r0 + 1 && Math.abs(e.tv - e.sv) >= 1) {
      channelJogs[r0].push({ edge: e, phase: 'adj', v0: e.sv, v1: e.tv });
    }
  }
  for (const e of skipEdges) {
    const r0 = nodeMap.get(e.source)!.rank;
    const r1 = nodeMap.get(e.target)!.rank - 1;
    const vb = e.vBus!;
    if (Math.abs(vb - e.sv) >= 1) {
      channelJogs[r0].push({ edge: e, phase: 'enter', v0: e.sv, v1: vb });
    }
    if (Math.abs(e.tv - vb) >= 1) {
      channelJogs[r1].push({ edge: e, phase: 'exit', v0: vb, v1: e.tv });
    }
  }

  for (let r = 0; r < maxRank; r++) {
    const jogs = channelJogs[r];
    if (jogs.length === 0) continue;
    const chLeft = rankU[r] + rankUSize[r];
    const chRight = rankU[r + 1];
    const chCenter = (chLeft + chRight) / 2;

    const downs = jogs.filter((j) => j.v1 > j.v0).sort((a, b) => b.v0 - a.v0 || b.v1 - a.v1);
    const ups = jogs.filter((j) => j.v1 < j.v0).sort((a, b) => a.v0 - b.v0 || a.v1 - b.v1);
    const ordered = [...downs, ...ups];

    const totalW = (ordered.length - 1) * cfg.trackPitch;
    const startU = Math.max(chLeft + cfg.stub + cfg.chamfer, chCenter - totalW / 2);

    ordered.forEach((j, idx) => {
      const uVal = Math.min(chRight - cfg.stub - cfg.chamfer, startU + idx * cfg.trackPitch);
      if (j.phase === 'adj') j.edge.uTrack = uVal;
      else if (j.phase === 'enter') j.edge.uEnter = uVal;
      else j.edge.uExit = uVal;
    });
  }

  // 9. Build exact 45-degree chamfered octilinear polylines.
  const addJog = (pts: Point[], uFrom: number, vFrom: number, uTrack: number, vTo: number) => {
    const dv = vTo - vFrom;
    if (Math.abs(dv) < 1) return;
    const sign = Math.sign(dv);
    const c = Math.min(cfg.chamfer, Math.abs(dv) / 2, Math.max(0, uTrack - uFrom - 3));
    pts.push(fromUV(uTrack - c, vFrom, vertical));
    pts.push(fromUV(uTrack, vFrom + sign * c, vertical));
    if (Math.abs(dv) > 2 * c + 0.5) {
      pts.push(fromUV(uTrack, vTo - sign * c, vertical));
    }
    pts.push(fromUV(uTrack + c, vTo, vertical));
  };

  for (const e of edges) {
    const r0 = nodeMap.get(e.source)!.rank;
    const r1 = nodeMap.get(e.target)!.rank;
    e.spanRanks = Math.max(1, r1 - r0);

    const pts: Point[] = [fromUV(e.su, e.sv, vertical)];
    if (r1 <= r0 + 1) {
      if (Math.abs(e.tv - e.sv) >= 1) {
        const uT = e.uTrack || (e.su + e.tu) / 2;
        addJog(pts, e.su, e.sv, uT, e.tv);
      }
      pts.push(fromUV(e.tu, e.tv, vertical));
    } else {
      const vb = e.vBus!;
      let curU = e.su;
      if (Math.abs(vb - e.sv) >= 1) {
        addJog(pts, curU, e.sv, e.uEnter, vb);
        const last = pts[pts.length - 1];
        curU = vertical ? last.y : last.x;
      }
      if (Math.abs(e.tv - vb) >= 1) {
        addJog(pts, curU, vb, e.uExit, e.tv);
      }
      pts.push(fromUV(e.tu, e.tv, vertical));
    }

    // Deduplicate adjacent tiny steps.
    const clean: Point[] = [pts[0]];
    for (let i = 1; i < pts.length; i++) {
      const prev = clean[clean.length - 1];
      if (Math.hypot(pts[i].x - prev.x, pts[i].y - prev.y) > 0.5) clean.push(pts[i]);
    }
    e.pts = clean;

    e.cumLen = [0];
    let minX = clean[0].x;
    let maxX = clean[0].x;
    let minY = clean[0].y;
    let maxY = clean[0].y;
    for (let i = 1; i < clean.length; i++) {
      e.cumLen.push(e.cumLen[i - 1] + Math.hypot(clean[i].x - clean[i - 1].x, clean[i].y - clean[i - 1].y));
      minX = Math.min(minX, clean[i].x);
      maxX = Math.max(maxX, clean[i].x);
      minY = Math.min(minY, clean[i].y);
      maxY = Math.max(maxY, clean[i].y);
    }
    e.totalLen = e.cumLen[e.cumLen.length - 1];
    e.bbox = { minX, maxX, minY, maxY };
  }

  // 10. AABB-accelerated exact geometric crossing detection (pixel-epsilon, zero missed corner crossings!).
  let crossingCount = 0;
  for (let i = 0; i < edges.length; i++) {
    const ea = edges[i];
    for (let j = i + 1; j < edges.length; j++) {
      const eb = edges[j];
      // Fast trace-level AABB reject skips >95% of non-overlapping pairs.
      if (
        ea.bbox.maxX < eb.bbox.minX - 0.5 ||
        ea.bbox.minX > eb.bbox.maxX + 0.5 ||
        ea.bbox.maxY < eb.bbox.minY - 0.5 ||
        ea.bbox.minY > eb.bbox.maxY + 0.5
      ) {
        continue;
      }

      for (let sa = 0; sa < ea.pts.length - 1; sa++) {
        for (let sb = 0; sb < eb.pts.length - 1; sb++) {
          const hit = segIntersect(ea.pts[sa], ea.pts[sa + 1], eb.pts[sb], eb.pts[sb + 1]);
          if (!hit) continue;
          const dA = ea.cumLen[sa] + hit.t * (ea.cumLen[sa + 1] - ea.cumLen[sa]);
          const dB = eb.cumLen[sb] + hit.u * (eb.cumLen[sb + 1] - eb.cumLen[sb]);
          // Ignore degenerate hits right on a pin pad (< 1.5px from either trace end).
          if (dA < 1.5 || dA > ea.totalLen - 1.5 || dB < 1.5 || dB > eb.totalLen - 1.5) continue;

          crossingCount++;
          const prioA = ea.priority * 100 - ea.spanRanks * 10 - ea.totalLen * 0.001;
          const prioB = eb.priority * 100 - eb.spanRanks * 10 - eb.totalLen * 0.001;
          const under = prioA < prioB ? ea : eb;
          const dAt = under === ea ? dA : dB;

          const pad = Math.min(14, Math.max(6, cfg.trackPitch + 1));
          const u0 = Math.max(5, dAt - pad);
          const u1 = Math.min(under.totalLen - 5, dAt + pad);
          if (u1 > u0 + 2) {
            under.underWindows.push([u0, u1]);
            under.crossDists.push(dAt);
          }
        }
      }
    }
  }

  // Merge close underpass windows and slice each trace into top copper + broken dimmed bottom copper + vias.
  const edgeRoutes: PcbEdgeRoute[] = [];
  for (const e of edges) {
    e.underWindows.sort((a, b) => a[0] - b[0]);
    const merged: Array<[number, number]> = [];
    for (const iv of e.underWindows) {
      if (merged.length > 0 && iv[0] <= merged[merged.length - 1][1] + 12) {
        merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], iv[1]);
      } else {
        merged.push([iv[0], iv[1]]);
      }
    }

    const topSegments: Point[][] = [];
    let cursor = 0;
    for (const [u0, u1] of merged) {
      if (u0 > cursor + 0.5) {
        const piece = slicePolyline(e.pts, e.cumLen, cursor, u0);
        if (piece.length >= 2) topSegments.push(piece);
      }
      cursor = u1;
    }
    if (cursor < e.totalLen - 0.5) {
      const piece = slicePolyline(e.pts, e.cumLen, cursor, e.totalLen);
      if (piece.length >= 2) topSegments.push(piece);
    }

    const underSegments: Point[][] = [];
    const vias: Point[] = [];
    e.crossDists.sort((a, b) => a - b);

    for (const [u0, u1] of merged) {
      const fullUnder = slicePolyline(e.pts, e.cumLen, u0, u1);
      if (fullUnder.length >= 2) {
        vias.push(fullUnder[0], fullUnder[fullUnder.length - 1]);
      }
      // Leave a clean 7px bridge break right underneath each crossing overpass so visual stacking
      // is physically accurate regardless of React Flow's edge DOM order.
      const cuts = e.crossDists.filter((d) => d > u0 + 1 && d < u1 - 1);
      let segStart = u0;
      for (const dc of cuts) {
        const gapL = Math.max(segStart, dc - 3.5);
        if (gapL > segStart + 0.8) {
          const piece = slicePolyline(e.pts, e.cumLen, segStart, gapL);
          if (piece.length >= 2) underSegments.push(piece);
        }
        segStart = Math.min(u1, dc + 3.5);
      }
      if (u1 > segStart + 0.8) {
        const piece = slicePolyline(e.pts, e.cumLen, segStart, u1);
        if (piece.length >= 2) underSegments.push(piece);
      }
    }

    edgeRoutes.push({
      id: e.id,
      source: e.source,
      target: e.target,
      sourceHandle: e.sourceHandle,
      targetHandle: e.targetHandle,
      topSegments,
      underSegments,
      vias,
      underpassCount: merged.length,
    });
  }

  // Compute component bounds in (u, v) including skip-rank bus excursions.
  let minU = Infinity;
  let minV = Infinity;
  let maxU = -Infinity;
  let maxV = -Infinity;
  for (const n of allNodes) {
    minU = Math.min(minU, n.u);
    minV = Math.min(minV, n.v);
    maxU = Math.max(maxU, n.u + n.uSize);
    maxV = Math.max(maxV, n.v + n.vTotalSize);
  }
  for (const e of edges) {
    for (const p of e.pts) {
      const pu = vertical ? p.y : p.x;
      const pv = vertical ? p.x : p.y;
      minU = Math.min(minU, pu);
      minV = Math.min(minV, pv);
      maxU = Math.max(maxU, pu);
      maxV = Math.max(maxV, pv);
    }
  }
  if (!Number.isFinite(minU)) {
    minU = 0;
    minV = 0;
    maxU = 0;
    maxV = 0;
  }

  const nodeLayouts: PcbNodeLayout[] = allNodes.map((n) => ({
    id: n.id,
    x: vertical ? n.v : n.u,
    y: vertical ? n.u : n.v,
    width: vertical ? n.vTotalSize : n.uSize,
    height: vertical ? n.uSize : n.vTotalSize,
    bodyHeight: vertical ? n.uSize - n.footerHeight : n.vPinSize,
    inPins: n.inPins,
    outPins: n.outPins,
  }));

  return { nodes: nodeLayouts, edges: edgeRoutes, minU, minV, maxU, maxV, crossingCount };
}

/**
 * Compute a complete PCB circuit-board layout for any DAG (including disconnected pipelines).
 * Disconnected components are laid out independently so their bus channels never interfere,
 * then stacked cleanly along the cross axis (vertically in LR, horizontally in TB).
 */
export function computePcbLayout(
  nodes: PcbNodeInput[],
  edges: PcbEdgeInput[],
  cfg: PcbConfig,
): PcbLayoutResult {
  if (nodes.length === 0) {
    return { nodes: {}, edges: {}, width: 0, height: 0, crossingCount: 0 };
  }

  const vertical = cfg.direction === 'TB';
  const nodeById = new Map(nodes.map((n) => [n.id, n]));
  const adj = new Map<string, Set<string>>();
  for (const n of nodes) adj.set(n.id, new Set());
  for (const e of edges) {
    if (nodeById.has(e.source) && nodeById.has(e.target) && e.source !== e.target) {
      adj.get(e.source)!.add(e.target);
      adj.get(e.target)!.add(e.source);
    }
  }

  // Partition into undirected connected components (largest first, then alphabetical).
  const seen = new Set<string>();
  const compLists: string[][] = [];
  for (const n of nodes) {
    if (seen.has(n.id)) continue;
    const comp: string[] = [];
    const stack = [n.id];
    seen.add(n.id);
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
    compLists.push(comp);
  }
  compLists.sort((a, b) => b.length - a.length || a[0].localeCompare(b[0]));

  const outNodes: Record<string, PcbNodeLayout> = {};
  const outEdges: Record<string, PcbEdgeRoute> = {};
  let cursorV = 0;
  let totalMaxU = 0;
  let totalCrossings = 0;

  for (const comp of compLists) {
    const compSet = new Set(comp);
    const cNodes = comp.map((id) => nodeById.get(id)!);
    const cEdges = edges.filter((e) => compSet.has(e.source) && compSet.has(e.target));
    const res = layoutComponent(cNodes, cEdges, cfg);
    totalCrossings += res.crossingCount;

    const shiftU = -res.minU;
    const shiftV = cursorV - res.minV;
    const dx = vertical ? shiftV : shiftU;
    const dy = vertical ? shiftU : shiftV;

    for (const nl of res.nodes) {
      outNodes[nl.id] = {
        ...nl,
        x: nl.x + dx,
        y: nl.y + dy,
      };
    }
    for (const er of res.edges) {
      outEdges[er.id] = shiftPcbRoute(er, dx, dy);
    }

    totalMaxU = Math.max(totalMaxU, res.maxU - res.minU);
    cursorV += res.maxV - res.minV + cfg.componentGap;
  }

  const totalV = Math.max(0, cursorV - cfg.componentGap);
  return {
    nodes: outNodes,
    edges: outEdges,
    width: vertical ? totalV : totalMaxU,
    height: vertical ? totalMaxU : totalV,
    crossingCount: totalCrossings,
  };
}
