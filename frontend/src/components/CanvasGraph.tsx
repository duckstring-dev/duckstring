'use client';

import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  type ReactNode,
} from 'react';
import {
  useLiveStore,
  appState,
  consumeEdgeColor,
  formatAge,
  stateColor,
  STATE_COLORS,
  THEME_AMBER,
  THEME_BRAND,
  THEME_DEMAND,
} from '@/lib/store';
import { openApp } from '@/lib/api';
import {
  POND_LR_COLLAPSED_H,
  POND_LR_SIDEBAR_W,
  POND_LR_TITLE_H,
  POND_TB_HEADER_H,
  STRIP_LINE_H,
  STRIP_PAD,
  demandStripHeight,
  externalApp,
  externalLabel,
  pondDisplayName,
} from '@/lib/layout';
import type { PcbEdgeRoute, PcbPin } from '@/lib/pcb';
import type { LayoutEdge, LineageHighlight, PondId } from '@/lib/types';

export const PCB_BG = '#07090c';
const PCB_GRID = '#1d2633';
const PCB_TRACE_IDLE = '#5a7186';
const PCB_TRACE_UNDER_IDLE = '#2b3846';
const PCB_TRACE_UNDER_BRAND = '#0d5e70';
const PCB_TRACE_UNDER_DEMAND = '#4d6b1d';
const PCB_EXTERNAL = '#526478';
const PIN_FILL = '#101620';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

const APP_STATE_COLOR: Record<string, string> = {
  running: STATE_COLORS.running,
  starting: STATE_COLORS.running,
  idle: '#7e8ea3',
  failed: STATE_COLORS.failed,
  killed: STATE_COLORS.killed,
};

const DRAG_THRESHOLD_PX = 5;
const TOOLTIP_DELAY_MS = 450;
const FRICTION_PER_FRAME = 0.94;
const MIN_VELOCITY = 0.05;
const GRID_GAP = 24;
const MAX_CACHE_DIM = 3072;
const MAX_CACHE_PIXELS = 8_000_000;
const MAX_HIRES_DIM = 4096;
const MAX_HIRES_PIXELS = 10_000_000;

const DBT_SVG_PATH =
  'M17.9004 9.3763a8.1488 8.1488 0 0 0-3.0421-3.1206l1.7708.8385a10.2874 10.2874 0 0 1 3.74 3.0007l3.234-5.9295a2.8546 2.8546 0 0 0-.0611-2.9604C22.7566.0371 21.2112-.3409 19.9754.3327l-5.8749 3.2101a4.3612 4.3612 0 0 1-4.1761 0L4.1769.408a2.8545 2.8545 0 0 0-2.9592.0632c-1.1673.7853-1.5452 2.33-.8723 3.5655L3.55 9.9106a4.3612 4.3612 0 0 1 0 4.1772l-3.1272 5.743a2.86 2.86 0 0 0 .085 2.9974c.794 1.1438 2.3225 1.5054 3.5448.8385l6.0581-3.3049a10.2877 10.2877 0 0 1-3.0051-3.7454l-.8374-1.7708a8.148 8.148 0 0 0 3.1206 3.0421l10.5832 5.779c1.2213.666 2.7481.3055 3.5426-.8363a2.8699 2.8699 0 0 0 .0796-3.0018L17.9004 9.3763zm3.3801-7.7351c.6022 0 1.0904.4882 1.0904 1.0904s-.4882 1.0904-1.0904 1.0904-1.0904-.4882-1.0904-1.0904.4882-1.0904 1.0904-1.0904zM2.7442 3.822c-.6022 0-1.0904-.4882-1.0904-1.0904s.4882-1.0904 1.0904-1.0904 1.0904.4882 1.0904 1.0904S3.3464 3.822 2.7442 3.822zm0 18.5363c-.6022 0-1.0904-.4882-1.0904-1.0904 0-.6022.4882-1.0904 1.0904-1.0904s1.0904.4882 1.0904 1.0904c0 .6022-.4882 1.0904-1.0904 1.0904zm10.3585-11.4489c-1.2008-.0035-2.177.9672-2.1805 2.1679a2.1738 2.1738 0 0 0 .7052 1.6091c-1.4872-.2091-2.5234-1.5843-2.3142-3.0716.2091-1.4872 1.5843-2.5234 3.0716-2.3142a2.7194 2.7194 0 0 1 2.3142 2.3142 2.1623 2.1623 0 0 0-1.5963-.7054zm8.1778 11.4489c-.6022 0-1.0904-.4882-1.0904-1.0904 0-.6022.4882-1.0904 1.0904-1.0904s1.0904.4882 1.0904 1.0904c0 .6022-.4882 1.0904-1.0904 1.0904z';
let cachedDbtPath: Path2D | null = null;
function drawDbtIcon(ctx: CanvasRenderingContext2D, x: number, cy: number, size = 13) {
  if (!cachedDbtPath) cachedDbtPath = new Path2D(DBT_SVG_PATH);
  ctx.save();
  ctx.translate(x, cy - size / 2);
  ctx.scale(size / 24, size / 24);
  ctx.fillStyle = '#ff694b';
  ctx.fill(cachedDbtPath);
  ctx.restore();
}

export interface CanvasNodeBox {
  id: string;
  type: string;
  x: number;
  y: number;
  width: number;
  height: number;
  data: Record<string, unknown>;
}

export interface FitViewOptions {
  nodeIds?: string[];
  padding?: number;
  maxZoom?: number;
  duration?: number;
}

export interface CanvasGraphHandle {
  fitView(opts?: FitViewOptions): void;
  zoomBy(factor: number, duration?: number): void;
  getTransform(): { x: number; y: number; zoom: number };
}

interface Props {
  nodes: CanvasNodeBox[];
  edges: LayoutEdge[];
  vertical: boolean;
  highlight: LineageHighlight | null;
  onPaneClick: () => void;
  onPondContextMenu: (pondId: PondId, clientX: number, clientY: number) => void;
  minZoom?: number;
  maxZoom?: number;
  topLeft?: ReactNode;
  topRight?: ReactNode;
}

interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

interface PondActionRects {
  chevron?: Rect;
  table?: Rect;
  openApp?: Rect;
}

interface EdgePathBucket {
  top: Path2D;
  under: Path2D;
  viaOuter: Path2D;
  viaInner: Path2D;
  hasTop: boolean;
  hasUnder: boolean;
  hasVia: boolean;
}

interface BuiltVectors {
  pondBuckets: Map<string, EdgePathBucket>;
  rippleBuckets: Map<string, EdgePathBucket>;
  remotePath: Path2D | null;
  ductPath: Path2D | null;
  pinBuckets: Array<{ stroke: string; lineWidth: number; alpha: number; path: Path2D }>;
  bounds: { minX: number; minY: number; width: number; height: number };
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

function easeOutCubic(t: number): number {
  return 1 - Math.pow(1 - t, 3);
}

function hitRect(r: Rect, wx: number, wy: number, pad = 0): boolean {
  return wx >= r.x - pad && wx <= r.x + r.w + pad && wy >= r.y - pad && wy <= r.y + r.h + pad;
}

function roundedRectPath(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number) {
  const rad = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rad, y);
  ctx.arcTo(x + w, y, x + w, y + h, rad);
  ctx.arcTo(x + w, y + h, x, y + h, rad);
  ctx.arcTo(x, y + h, x, y, rad);
  ctx.arcTo(x, y, x + w, y, rad);
  ctx.closePath();
}

function cornerRectPath(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  tl: number,
  tr: number,
  br: number,
  bl: number,
) {
  ctx.beginPath();
  ctx.moveTo(x + tl, y);
  ctx.lineTo(x + w - tr, y);
  if (tr > 0) ctx.arcTo(x + w, y, x + w, y + tr, tr);
  ctx.lineTo(x + w, y + h - br);
  if (br > 0) ctx.arcTo(x + w, y + h, x + w - br, y + h, br);
  ctx.lineTo(x + bl, y + h);
  if (bl > 0) ctx.arcTo(x, y + h, x, y + h - bl, bl);
  ctx.lineTo(x, y + tl);
  if (tl > 0) ctx.arcTo(x, y, x + tl, y, tl);
  ctx.closePath();
}

function addPolyline(path: Path2D, pts: Array<{ x: number; y: number }>) {
  if (pts.length < 2) return;
  path.moveTo(pts[0].x, pts[0].y);
  for (let i = 1; i < pts.length; i++) {
    path.lineTo(pts[i].x, pts[i].y);
  }
}

function addCircle(path: Path2D, cx: number, cy: number, r: number) {
  path.moveTo(cx + r, cy);
  path.arc(cx, cy, r, 0, Math.PI * 2);
}

function getOrMakeBucket(map: Map<string, EdgePathBucket>, key: string): EdgePathBucket {
  let b = map.get(key);
  if (!b) {
    b = {
      top: new Path2D(),
      under: new Path2D(),
      viaOuter: new Path2D(),
      viaInner: new Path2D(),
      hasTop: false,
      hasUnder: false,
      hasVia: false,
    };
    map.set(key, b);
  }
  return b;
}

function appendRouteToBucket(b: EdgePathBucket, route: PcbEdgeRoute, viaRadius: number) {
  for (const seg of route.topSegments) {
    if (seg.length >= 2) {
      addPolyline(b.top, seg);
      b.hasTop = true;
    }
  }
  for (const seg of route.underSegments) {
    if (seg.length >= 2) {
      addPolyline(b.under, seg);
      b.hasUnder = true;
    }
  }
  if (route.vias.length > 0) {
    const innerR = viaRadius * 0.36;
    for (const vp of route.vias) {
      addCircle(b.viaOuter, vp.x, vp.y, viaRadius);
      addCircle(b.viaInner, vp.x, vp.y, innerR);
    }
    b.hasVia = true;
  }
}

function buildVectors(
  nodes: CanvasNodeBox[],
  edges: LayoutEdge[],
  vertical: boolean,
  highlight: LineageHighlight | null,
): BuiltVectors {
  const st = useLiveStore.getState();
  const nodeById = new Map<string, CanvasNodeBox>();
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  const includePt = (x: number, y: number) => {
    if (x < minX) minX = x;
    if (y < minY) minY = y;
    if (x > maxX) maxX = x;
    if (y > maxY) maxY = y;
  };
  for (const n of nodes) {
    nodeById.set(n.id, n);
    includePt(n.x, n.y);
    includePt(n.x + n.width, n.y + n.height);
  }

  const pondBuckets = new Map<string, EdgePathBucket>();
  const rippleBuckets = new Map<string, EdgePathBucket>();
  let remotePath: Path2D | null = null;
  let ductPath: Path2D | null = null;

  for (const e of edges) {
    const data = e.data ?? {};
    const route = data.route as PcbEdgeRoute | undefined;

    if (route) {
      for (const seg of route.topSegments) for (const p of seg) includePt(p.x, p.y);
      for (const seg of route.underSegments) for (const p of seg) includePt(p.x, p.y);
      for (const vp of route.vias) includePt(vp.x, vp.y);
      if (e.type === 'rippleEdge') {
        const srcId = (data.sourceRippleId as string) ?? e.source;
        const dstId = (data.sinkRippleId as string) ?? e.target;
        const pondId = data.pondId as string | undefined;
        const pv = st.rippleViews[srcId];
        const cv = st.rippleViews[dstId];
        const isDemand = consumeEdgeColor(pv?.endF ?? 0, cv?.startF ?? 0, cv?.demandF ?? null) === THEME_DEMAND;
        const isRunning = cv?.status === 'running';
        const isDim = highlight !== null && !!pondId && !highlight.nodes.has(pondId);
        const key = isDemand
          ? isDim ? 'dem-dim' : 'dem'
          : isRunning
            ? isDim ? 'run-dim' : 'run'
            : isDim ? 'dim' : 'idle';
        appendRouteToBucket(getOrMakeBucket(rippleBuckets, key), route, 3.3);
      } else if (e.type === 'externalEdge') {
        const sinkPondId = (data.sinkPondId as string) ?? e.target;
        const isDim = highlight !== null && !highlight.nodes.has(sinkPondId);
        appendRouteToBucket(getOrMakeBucket(pondBuckets, isDim ? 'ext-dim' : 'ext'), route, 3.4);
      } else {
        const srcId = (data.sourcePondId as string) ?? e.source;
        const dstId = (data.sinkPondId as string) ?? e.target;
        const pv = st.pondViews[srcId];
        const cv = st.pondViews[dstId];
        const isDemand = consumeEdgeColor(pv?.endF ?? 0, cv?.startF ?? 0, cv?.demandF ?? null) === THEME_DEMAND;
        const isRunning = cv?.status === 'running';
        const edgeKey = `${srcId}->${dstId}`;
        const isHi = highlight !== null && highlight.edges.has(edgeKey);
        const isDim = highlight !== null && !isHi;
        const key = isDemand
          ? isDim ? 'dem-dim' : 'dem'
          : isHi
            ? isRunning ? 'run' : 'hi'
            : isRunning
              ? isDim ? 'run-dim' : 'run'
              : isDim ? 'dim' : 'idle';
        appendRouteToBucket(getOrMakeBucket(pondBuckets, key), route, 4.2);
      }
    } else {
      const src = nodeById.get(e.source);
      const dst = nodeById.get(e.target);
      if (!src || !dst) continue;
      const sx = vertical ? src.x + src.width / 2 : src.x + src.width;
      const sy = vertical ? src.y + src.height : src.y + src.height / 2;
      const tx = vertical ? dst.x + dst.width / 2 : dst.x;
      const ty = vertical ? dst.y : dst.y + dst.height / 2;
      const target = e.id.startsWith('de:')
        ? (ductPath ??= new Path2D())
        : (remotePath ??= new Path2D());
      target.moveTo(sx, sy);
      if (vertical) {
        const midY = (sy + ty) / 2;
        target.bezierCurveTo(sx, midY, tx, midY, tx, ty);
      } else {
        const midX = (sx + tx) / 2;
        target.bezierCurveTo(midX, sy, midX, ty, tx, ty);
      }
    }
  }

  // Copper pin pads batched by (stroke, lineWidth, alpha).
  const pinMap = new Map<string, { stroke: string; lineWidth: number; alpha: number; path: Path2D }>();
  const scopeSet = st.selectorMode ? new Set(st.selectorScope) : null;

  for (const n of nodes) {
    if (n.type !== 'pond' && n.type !== 'ripple' && n.type !== 'external') continue;
    const inPins = (n.data.inPins as PcbPin[] | undefined) ?? [];
    const outPins = (n.data.outPins as PcbPin[] | undefined) ?? [];
    if (inPins.length === 0 && outPins.length === 0) continue;

    const compact = n.type === 'ripple';
    const r = compact ? 3.5 : 4.5;
    const lineWidth = compact ? 1.6 : 1.9;
    let stroke = PCB_TRACE_IDLE;
    let alpha = 1;

    if (n.type === 'external') {
      stroke = PCB_EXTERNAL;
    } else if (n.type === 'pond') {
      const pid = n.data.pondId as string;
      const pond = st.ponds[pid];
      const view = st.pondViews[pid];
      const info = st.pondInfo[pid];
      const isSelected = st.selectedPondId === pid && !st.selectedRippleId;
      const highlighted = scopeSet !== null && scopeSet.has(pid);
      const lineageFocused = !st.selectorMode && highlight !== null && highlight.nodes.has(pid);
      const dimmed = !st.selectorMode && highlight !== null && !highlight.nodes.has(pid);
      if (dimmed) {
        alpha = 0.28;
      } else {
        const app = pond?.isApp ? appState(info) : null;
        const isIdle = !view || (app ? app === 'idle' && view.status !== 'blocked' : view.status === 'idle');
        const accent = !view
          ? PCB_TRACE_IDLE
          : app
            ? view.status === 'blocked'
              ? stateColor(view)
              : APP_STATE_COLOR[app]
            : stateColor(view);
        stroke = lineageFocused || isSelected || highlighted ? THEME_BRAND : !isIdle ? accent : PCB_TRACE_IDLE;
      }
    } else {
      const rid = n.id;
      const ripple = st.ripples[rid];
      const rv = st.rippleViews[rid];
      const isSelected = st.selectedRippleId === rid;
      const dimmed = !st.selectorMode && highlight !== null && !!ripple && !highlight.nodes.has(ripple.pondId);
      if (dimmed) {
        alpha = 0.28;
      } else {
        const isIdle = !rv || rv.status === 'idle';
        stroke = isSelected ? THEME_BRAND : isIdle ? PCB_TRACE_IDLE : stateColor(rv);
      }
    }

    const k = `${stroke}|${lineWidth}|${alpha}`;
    let entry = pinMap.get(k);
    if (!entry) {
      entry = { stroke, lineWidth, alpha, path: new Path2D() };
      pinMap.set(k, entry);
    }
    for (const pin of inPins) {
      const cx = vertical ? n.x + pin.offset : n.x;
      const cy = vertical ? n.y : n.y + pin.offset;
      addCircle(entry.path, cx, cy, r);
    }
    for (const pin of outPins) {
      const cx = vertical ? n.x + pin.offset : n.x + n.width;
      const cy = vertical ? n.y + n.height : n.y + pin.offset;
      addCircle(entry.path, cx, cy, r);
    }
  }

  const PAD = 28;
  const bounds = Number.isFinite(minX)
    ? {
        minX: Math.floor(minX - PAD),
        minY: Math.floor(minY - PAD),
        width: Math.max(1, Math.ceil(maxX - minX + PAD * 2)),
        height: Math.max(1, Math.ceil(maxY - minY + PAD * 2)),
      }
    : { minX: 0, minY: 0, width: 1, height: 1 };

  return {
    pondBuckets,
    rippleBuckets,
    remotePath,
    ductPath,
    pinBuckets: [...pinMap.values()],
    bounds,
  };
}

interface BucketStyle {
  stroke: string;
  underStroke: string;
  width: number;
  alpha: number;
  underAlpha: number;
  dashed?: number[];
}

const POND_BUCKET_ORDER: Array<[string, BucketStyle]> = [
  ['ext-dim', { stroke: PCB_EXTERNAL, underStroke: PCB_TRACE_UNDER_IDLE, width: 1.5, alpha: 0.16, underAlpha: 0.14, dashed: [3, 4] }],
  ['ext', { stroke: PCB_EXTERNAL, underStroke: PCB_TRACE_UNDER_IDLE, width: 1.5, alpha: 0.85, underAlpha: 0.72, dashed: [3, 4] }],
  ['dim', { stroke: PCB_TRACE_IDLE, underStroke: PCB_TRACE_UNDER_IDLE, width: 1.65, alpha: 0.16, underAlpha: 0.14 }],
  ['idle', { stroke: PCB_TRACE_IDLE, underStroke: PCB_TRACE_UNDER_IDLE, width: 1.65, alpha: 1, underAlpha: 0.72 }],
  ['run-dim', { stroke: 'rgba(6, 196, 230, 0.65)', underStroke: PCB_TRACE_UNDER_BRAND, width: 1.65, alpha: 0.16, underAlpha: 0.14 }],
  ['dem-dim', { stroke: THEME_DEMAND, underStroke: PCB_TRACE_UNDER_DEMAND, width: 2.15, alpha: 0.16, underAlpha: 0.14 }],
  ['hi', { stroke: THEME_BRAND, underStroke: PCB_TRACE_UNDER_BRAND, width: 2.15, alpha: 1, underAlpha: 0.72 }],
  ['run', { stroke: 'rgba(6, 196, 230, 0.8)', underStroke: PCB_TRACE_UNDER_BRAND, width: 1.85, alpha: 1, underAlpha: 0.72, dashed: [5, 4] }],
  ['dem', { stroke: THEME_DEMAND, underStroke: PCB_TRACE_UNDER_DEMAND, width: 2.15, alpha: 1, underAlpha: 0.72 }],
];

const RIPPLE_BUCKET_ORDER: Array<[string, BucketStyle]> = [
  ['dim', { stroke: PCB_TRACE_IDLE, underStroke: PCB_TRACE_UNDER_IDLE, width: 1.45, alpha: 0.18, underAlpha: 0.14 }],
  ['idle', { stroke: PCB_TRACE_IDLE, underStroke: PCB_TRACE_UNDER_IDLE, width: 1.45, alpha: 1, underAlpha: 0.72 }],
  ['run-dim', { stroke: 'rgba(6, 196, 230, 0.7)', underStroke: PCB_TRACE_UNDER_BRAND, width: 1.45, alpha: 0.18, underAlpha: 0.14 }],
  ['dem-dim', { stroke: THEME_DEMAND, underStroke: PCB_TRACE_UNDER_DEMAND, width: 1.85, alpha: 0.18, underAlpha: 0.14 }],
  ['run', { stroke: 'rgba(6, 196, 230, 0.8)', underStroke: PCB_TRACE_UNDER_BRAND, width: 1.55, alpha: 1, underAlpha: 0.72, dashed: [5, 4] }],
  ['dem', { stroke: THEME_DEMAND, underStroke: PCB_TRACE_UNDER_DEMAND, width: 1.85, alpha: 1, underAlpha: 0.72 }],
];

function drawEdgeBuckets(
  ctx: CanvasRenderingContext2D,
  buckets: Map<string, EdgePathBucket>,
  order: Array<[string, BucketStyle]>,
) {
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  for (const [key, style] of order) {
    const b = buckets.get(key);
    if (!b) continue;
    if (b.hasUnder) {
      ctx.globalAlpha = style.underAlpha;
      ctx.strokeStyle = style.underStroke;
      ctx.lineWidth = style.width;
      ctx.setLineDash([4, 3]);
      ctx.stroke(b.under);
    }
    if (b.hasTop) {
      ctx.globalAlpha = style.alpha;
      ctx.strokeStyle = style.stroke;
      ctx.lineWidth = style.width;
      ctx.setLineDash(style.dashed ?? []);
      ctx.stroke(b.top);
    }
    if (b.hasVia) {
      ctx.globalAlpha = style.alpha;
      ctx.setLineDash([]);
      ctx.fillStyle = PCB_BG;
      ctx.fill(b.viaOuter);
      ctx.strokeStyle = style.stroke;
      ctx.lineWidth = 1.35;
      ctx.stroke(b.viaOuter);
      ctx.strokeStyle = style.underStroke;
      ctx.lineWidth = 0.85;
      ctx.stroke(b.viaInner);
    }
  }
  ctx.setLineDash([]);
  ctx.globalAlpha = 1;
}

function drawTableIcon(ctx: CanvasRenderingContext2D, cx: number, cy: number, color: string) {
  const s = 13;
  const x = cx - s / 2;
  const y = cy - s / 2;
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.3;
  roundedRectPath(ctx, x + 1, y + 2, s - 2, s - 4, 1.5);
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(x + 1, y + 5.3);
  ctx.lineTo(x + s - 1, y + 5.3);
  ctx.moveTo(x + 4.9, y + 5.3);
  ctx.lineTo(x + 4.9, y + s - 2);
  ctx.stroke();
}

function drawOpenIcon(ctx: CanvasRenderingContext2D, cx: number, cy: number, color: string) {
  const x = cx - 6;
  const y = cy - 6;
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.3;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.beginPath();
  ctx.moveTo(x + 7.2, y + 1.5);
  ctx.lineTo(x + 10.5, y + 1.5);
  ctx.lineTo(x + 10.5, y + 4.8);
  ctx.moveTo(x + 10.5, y + 1.5);
  ctx.lineTo(x + 5.6, y + 6.4);
  ctx.moveTo(x + 9.2, y + 7.2);
  ctx.lineTo(x + 9.2, y + 9.8);
  ctx.lineTo(x + 2.2, y + 9.8);
  ctx.lineTo(x + 2.2, y + 2.8);
  ctx.lineTo(x + 4.8, y + 2.8);
  ctx.stroke();
}

function drawChevron(ctx: CanvasRenderingContext2D, cx: number, cy: number, dir: 'right' | 'left' | 'down' | 'up') {
  ctx.save();
  ctx.translate(cx, cy);
  const angle = dir === 'right' ? 0 : dir === 'down' ? Math.PI / 2 : dir === 'left' ? Math.PI : -Math.PI / 2;
  ctx.rotate(angle);
  ctx.strokeStyle = '#e2e8f0';
  ctx.lineWidth = 1.6;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.beginPath();
  ctx.moveTo(-1.8, -3.6);
  ctx.lineTo(2.1, 0);
  ctx.lineTo(-1.8, 3.6);
  ctx.stroke();
  ctx.restore();
}

function computePondActionRects(
  n: CanvasNodeBox,
  vertical: boolean,
  canExpandRipples: boolean,
  showTable: boolean,
  showAppOpen: boolean,
): PondActionRects {
  const bodyHeight = (n.data.bodyHeight as number | undefined) ?? POND_LR_COLLAPSED_H;
  const sidebarWidth = (n.data.sidebarWidth as number | undefined) ?? POND_LR_SIDEBAR_W;
  const rects: PondActionRects = {};

  if (canExpandRipples) {
    if (vertical) {
      rects.chevron = { x: n.x + n.width / 2 - 17, y: n.y + POND_TB_HEADER_H - 12, w: 34, h: 22 };
    } else {
      const lrBodyH = Math.max(40, bodyHeight - POND_LR_TITLE_H);
      rects.chevron = { x: n.x + sidebarWidth - 11, y: n.y + POND_LR_TITLE_H + lrBodyH / 2 - 14, w: 22, h: 28 };
    }
  }

  let rx = n.x + n.width - (vertical ? 10 : 8);
  const btnY = vertical ? n.y + 8 : n.y + (POND_LR_TITLE_H - 26) / 2;
  if (showAppOpen) {
    rx -= 26;
    rects.openApp = { x: rx, y: btnY, w: 26, h: 26 };
    rx -= 5;
  }
  if (showTable) {
    rx -= 26;
    rects.table = { x: rx, y: btnY, w: 26, h: 26 };
  }
  return rects;
}

/** The hover text for a point (in graph coordinates) on a Pond's card, outside its buttons. */
function pondTooltip(n: CanvasNodeBox, vertical: boolean, wx: number, wy: number): string | null {
  const st = useLiveStore.getState();
  const pondId = n.data.pondId as string;
  const pond = st.ponds[pondId];
  const view = st.pondViews[pondId];
  if (!pond || !view) return null;
  const info = st.pondInfo[pondId];

  const demandLines = (n.data.demandLines as string[] | undefined) ?? [];
  if (demandLines.length > 0 && wy >= n.y + n.height - demandStripHeight(demandLines.length)) {
    return demandLines.join('\n');
  }
  if (wy < n.y + (vertical ? 34 : POND_LR_TITLE_H)) return pondDisplayName(pond);

  const rippleCount = st.pondRippleIds[pondId]?.length ?? 0;
  const hasBay = rippleCount > 0 && !pond.isApp && !pond.isDraw && !pond.isSpout && !pond.isCopy;
  const sidebarWidth = (n.data.sidebarWidth as number | undefined) ?? POND_LR_SIDEBAR_W;
  if (hasBay && (vertical ? wy > n.y + POND_TB_HEADER_H : wx > n.x + sidebarWidth)) {
    return st.collapsedPonds[pondId] ? `${rippleCount} ripple${rippleCount === 1 ? '' : 's'} (collapsed)` : null;
  }

  // The status area: what is wrong first, else what the age means.
  const pressed = pond.isApp ? info?.app?.instance?.pressed : null;
  const problems = [info?.error, pressed ? `At max instances: ${pressed}` : null].filter(Boolean);
  if (problems.length > 0) return problems.join('\n');
  const bodyHeight = (n.data.bodyHeight as number | undefined) ?? POND_LR_COLLAPSED_H;
  const onAge = vertical
    ? wx > n.x + n.width / 2
    : wy > n.y + POND_LR_TITLE_H + Math.max(40, bodyHeight - POND_LR_TITLE_H) / 2;
  if (!onAge) return null;
  return view.endF ? 'Data freshness age' : 'No completed run yet';
}

/**
 * High-performance HTML5 Canvas 2D graph renderer for Duckstring's PCB DAG view.
 *
 * Renders the entire graph onto a single screen-sized GPU-backed canvas: zero DOM card
 * nodes, zero SVG tile re-rasterization, zero Layerize/Layout churn during drag, flick
 * inertia, or pinch-to-zoom. Every card button, chevron, tap, double-click, right-click,
 * and hover works via microsecond geometric hit-testing.
 */
export const CanvasGraph = forwardRef<CanvasGraphHandle, Props>(function CanvasGraph(
  {
    nodes,
    edges,
    vertical,
    highlight,
    onPaneClick,
    onPondContextMenu,
    minZoom = 0.15,
    maxZoom = 2,
    topLeft,
    topRight,
  },
  ref,
) {
  const rootRef = useRef<HTMLDivElement>(null);
  const bgRef = useRef<HTMLDivElement>(null);
  const worldCanvasRef = useRef<HTMLCanvasElement>(null);
  const hiResCanvasRef = useRef<HTMLCanvasElement>(null);
  const tooltipRef = useRef<HTMLDivElement>(null);

  const propsRef = useRef({ nodes, edges, vertical, highlight, onPaneClick, onPondContextMenu });
  propsRef.current = { nodes, edges, vertical, highlight, onPaneClick, onPondContextMenu };

  const cam = useRef({ x: 0, y: 0, zoom: 1 });
  const sizeRef = useRef({ w: 0, h: 0, dpr: 1 });
  const vectorsRef = useRef<BuiltVectors | null>(null);
  const worldMetaRef = useRef<{ minX: number; minY: number; worldW: number; worldH: number; scale: number } | null>(null);
  const hiResMetaRef = useRef<{ rx: number; ry: number; rw: number; rh: number; scale: number } | null>(null);
  const hiResShownRef = useRef(false);
  const framedRef = useRef(false);
  const lastAgeSigRef = useRef('');
  const truncCacheRef = useRef<Map<string, string>>(new Map());
  const localHoverPondRef = useRef<string | null>(null);

  const rafId = useRef<number | null>(null);
  const animId = useRef<number | null>(null);
  const inertiaId = useRef<number | null>(null);
  const wheelSettleTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const isGesturingRef = useRef(false);

  const truncateText = useCallback((ctx: CanvasRenderingContext2D, text: string, maxW: number, font: string): string => {
    if (maxW <= 4) return '';
    const mw = Math.floor(maxW);
    const key = `${font}|${mw}|${text}`;
    const hit = truncCacheRef.current.get(key);
    if (hit !== undefined) return hit;

    ctx.font = font;
    if (ctx.measureText(text).width <= mw) {
      if (truncCacheRef.current.size > 4000) truncCacheRef.current.clear();
      truncCacheRef.current.set(key, text);
      return text;
    }
    const ell = '…';
    const ellW = ctx.measureText(ell).width;
    let lo = 0;
    let hi = text.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (ctx.measureText(text.slice(0, mid)).width + ellW <= mw) lo = mid;
      else hi = mid - 1;
    }
    const out = lo > 0 ? text.slice(0, lo) + ell : '';
    if (truncCacheRef.current.size > 4000) truncCacheRef.current.clear();
    truncCacheRef.current.set(key, out);
    return out;
  }, []);

  const renderWorld = useCallback(
    (
      ctx: CanvasRenderingContext2D,
      vMinX: number,
      vMinY: number,
      vMaxX: number,
      vMaxY: number,
      effZoom: number,
    ) => {
      const { nodes: curNodes, vertical: isVert, highlight: curHi } = propsRef.current;
      if (curNodes.length === 0) return;

      const st = useLiveStore.getState();
      const now = Date.now();
      const vec = vectorsRef.current;
      const scopeSet = st.selectorMode ? new Set(st.selectorScope) : null;

      // 2. Remote CatchmentGroup containers (z=1).
    for (let i = 0; i < curNodes.length; i++) {
      const n = curNodes[i];
      if (n.type !== 'catchmentGroup') continue;
      if (n.x + n.width < vMinX || n.x > vMaxX || n.y + n.height < vMinY || n.y > vMaxY) continue;
      const reachable = !!n.data.reachable;
      const label = ((n.data.name as string | null) || 'Catchment').toUpperCase();
      roundedRectPath(ctx, n.x, n.y, n.width, n.height, 12);
      ctx.fillStyle = reachable ? 'rgba(255, 255, 255, 0.015)' : 'rgba(239, 68, 68, 0.04)';
      ctx.fill();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = reachable ? 'rgba(255, 255, 255, 0.14)' : 'rgba(239, 68, 68, 0.45)';
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.font = `600 10.5px ${SANS}`;
      ctx.fillStyle = reachable ? '#71717a' : '#ef4444';
      ctx.textBaseline = 'top';
      ctx.fillText(reachable ? label : `${label} · unreachable`, n.x + 12, n.y + 9);
    }

    // 3. Pond / External / Remote edges (z=2).
    if (vec) {
      if (vec.remotePath) {
        ctx.strokeStyle = '#3f3f46';
        ctx.lineWidth = 1.5;
        ctx.stroke(vec.remotePath);
      }
      if (vec.ductPath) {
        ctx.strokeStyle = '#52525b';
        ctx.lineWidth = 1.5;
        ctx.setLineDash([4, 3]);
        ctx.stroke(vec.ductPath);
        ctx.setLineDash([]);
      }
      drawEdgeBuckets(ctx, vec.pondBuckets, POND_BUCKET_ORDER);
    }

    const drawIcons = effZoom >= 0.24;
    const drawText = effZoom >= 0.16;

    // 4. Pond, External, and RemotePond cards (z=3).
    for (let i = 0; i < curNodes.length; i++) {
      const n = curNodes[i];
      if (n.type !== 'pond' && n.type !== 'external' && n.type !== 'remotePond') continue;
      if (n.x + n.width < vMinX || n.x > vMaxX || n.y + n.height < vMinY || n.y > vMaxY) continue;

      if (n.type === 'external') {
        const ext = n.data.external as string;
        const app = externalApp(ext);
        roundedRectPath(ctx, n.x, n.y, n.width, n.height, 7);
        ctx.fillStyle = '#131820';
        ctx.fill();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = 'rgba(203, 213, 225, 0.28)';
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.setLineDash([]);

        if (drawText) {
          const titleFont = `600 12.5px ${SANS}`;
          const maxW = n.width - 24 - (app ? 26 : 0);
          ctx.font = titleFont;
          ctx.fillStyle = '#d4d4d8';
          ctx.textBaseline = 'middle';
          ctx.fillText(truncateText(ctx, externalLabel(ext), maxW, titleFont), n.x + 12, n.y + n.height / 2 - 7);
          ctx.font = `500 10px ${MONO}`;
          ctx.fillStyle = '#64748b';
          ctx.fillText(app ? 'APP DATA' : 'EXTERNAL', n.x + 12, n.y + n.height / 2 + 9);
        }
        if (app && drawIcons) {
          const bx = n.x + n.width - 30;
          const by = n.y + 8;
          roundedRectPath(ctx, bx, by, 22, 22, 5);
          ctx.fillStyle = '#18181d';
          ctx.fill();
          ctx.strokeStyle = 'rgba(255, 255, 255, 0.1)';
          ctx.lineWidth = 1;
          ctx.stroke();
          drawTableIcon(ctx, bx + 11, by + 11, '#a1a1aa');
        }
        continue;
      }

      if (n.type === 'remotePond') {
        const name = n.data.name as string;
        const isDraw = !!n.data.isDraw;
        const catchmentId = n.data.catchmentId as string;
        const pondId = n.data.pondId as string;
        const live = st.lineage?.catchments.find((c) => c.id === catchmentId)?.ponds.find((p) => p.id === pondId);
        const status = live?.status ?? 'idle';
        const color = STATE_COLORS[status] ?? STATE_COLORS.idle;
        const isIdle = status === 'idle';

        ctx.save();
        ctx.globalAlpha = 0.92;
        roundedRectPath(ctx, n.x, n.y, n.width, n.height, 8);
        ctx.fillStyle = '#18181f';
        ctx.fill();
        if (!isIdle) {
          cornerRectPath(ctx, n.x, n.y, 3, n.height, 8, 0, 0, 8);
          ctx.fillStyle = color;
          ctx.fill();
        }
        if (isDraw) ctx.setLineDash([4, 3]);
        ctx.strokeStyle = isIdle ? 'rgba(255, 255, 255, 0.2)' : `${color}80`;
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.setLineDash([]);
        if (drawText) {
          const font = `600 12px ${SANS}`;
          ctx.font = font;
          ctx.fillStyle = '#e4e4e7';
          ctx.textBaseline = 'middle';
          ctx.fillText(truncateText(ctx, name, n.width - 20, font), n.x + 10, n.y + 18);
          ctx.font = `400 10px ${MONO}`;
          ctx.fillStyle = isIdle ? '#52525b' : color;
          ctx.fillText(status, n.x + 10, n.y + 36);
        }
        ctx.restore();
        continue;
      }

      // ─── Pond ───
      const pondId = n.data.pondId as string;
      const pond = st.ponds[pondId];
      const view = st.pondViews[pondId];
      if (!pond || !view) continue;
      const info = st.pondInfo[pondId];
      const rippleIds = st.pondRippleIds[pondId] ?? [];
      const collapsed = !!st.collapsedPonds[pondId];
      const isSelected = st.selectedPondId === pondId && !st.selectedRippleId;
      const highlighted = scopeSet !== null && scopeSet.has(pondId);
      const lineageFocused = !st.selectorMode && curHi !== null && curHi.nodes.has(pondId);
      const dimmed = !st.selectorMode && curHi !== null && !curHi.nodes.has(pondId);
      const isHovered = localHoverPondRef.current === pondId;

      const bodyHeight = (n.data.bodyHeight as number | undefined) ?? POND_LR_COLLAPSED_H;
      const sidebarWidth = (n.data.sidebarWidth as number | undefined) ?? POND_LR_SIDEBAR_W;
      const demandLines = (n.data.demandLines as string[] | undefined) ?? [];

      const hasRipples = rippleIds.length > 0;
      const canExpandRipples = hasRipples && !pond.isApp && !pond.isDraw && !pond.isSpout && !pond.isCopy;
      const isExpanded = canExpandRipples && !collapsed;
      const rebuildPending = info?.rebuildPending ?? false;
      const hasTables = info?.hasTables ?? false;
      const hasObjects = info?.hasObjects ?? false;

      const app = pond.isApp ? appState(info) : null;
      const accent = app
        ? view.status === 'blocked'
          ? stateColor(view)
          : APP_STATE_COLOR[app]
        : stateColor(view);
      const isIdle = app ? app === 'idle' && view.status !== 'blocked' : view.status === 'idle';
      const boundary = pond.isDraw || pond.isSpout || !!pond.isCopy;

      const displayName = pondDisplayName(pond);

      const badge = pond.isPuddle
        ? { label: 'PUDDLE', color: '#94a3b8' }
        : pond.isDraw
          ? { label: 'DRAW', color: '#94a3b8' }
          : pond.isCopy
            ? { label: 'EDGE', color: THEME_BRAND }
            : pond.isSpout
              ? { label: 'SPOUT', color: '#94a3b8' }
              : pond.isApp
                ? { label: 'APP', color: THEME_BRAND }
                : null;

      const statusLabel = app
        ? view.status === 'blocked'
          ? 'blocked'
          : app === 'running'
            ? 'serving'
            : app === 'idle'
              ? 'stopped'
              : app
        : view.status === 'idle'
          ? rebuildPending
            ? 'rebuild'
            : null
          : view.status;
      const statusColor = statusLabel === 'rebuild' ? THEME_AMBER : isIdle ? '#7e8ea3' : accent;

      const showAppOpen = pond.isApp && !!info?.app;
      const showAppData = pond.isApp && !!info?.app && (info.app.records || info.app.media) && !!info.app.dataState;
      const showTable = (!pond.isApp && (hasTables || hasObjects)) || showAppData;
      const actRects = computePondActionRects(n, isVert, canExpandRipples, showTable, showAppOpen);

      ctx.save();
      if (dimmed) ctx.globalAlpha = 0.28;

      // Focus ring (unblurred outer stroke).
      if (highlighted || isSelected) {
        roundedRectPath(ctx, n.x - 1.5, n.y - 1.5, n.width + 3, n.height + 3, 8.5);
        ctx.strokeStyle = highlighted
          ? `${THEME_BRAND}88`
          : isIdle
            ? 'rgba(6, 196, 230, 0.42)'
            : `${accent}55`;
        ctx.lineWidth = 3;
        ctx.stroke();
      }

      // Card interior (drawn without ctx.clip() to avoid per-card stencil mask overhead on mobile GPUs).
      roundedRectPath(ctx, n.x, n.y, n.width, n.height, 7);
      ctx.fillStyle = '#0d1118';
      ctx.fill();

      const hasFooter = demandLines.length > 0;
      const botR = hasFooter ? 0 : 7;

      if (isVert) {
        // TB header band
        const hdrH = canExpandRipples ? POND_TB_HEADER_H : bodyHeight;
        cornerRectPath(ctx, n.x, n.y, n.width, hdrH, 7, 7, canExpandRipples ? 0 : botR, canExpandRipples ? 0 : botR);
        ctx.fillStyle = '#171d27';
        ctx.fill();
        if (canExpandRipples) {
          ctx.fillStyle = 'rgba(203, 213, 225, 0.14)';
          ctx.fillRect(n.x, n.y + hdrH - 1, n.width, 1);
        }

        // Title row
        if (drawText) {
          let tx = n.x + 12;
          const rightEdge = (actRects.table?.x ?? actRects.openApp?.x ?? n.x + n.width - 10) - 6;
          const titleCy = n.y + 21;

          if (pond.dbt && drawIcons) {
            drawDbtIcon(ctx, tx, titleCy, 13);
            tx += 18;
          }
          if (badge) {
            ctx.font = `700 9px ${MONO}`;
            const bw = badge.label.length * 5.8 + 10;
            roundedRectPath(ctx, tx, titleCy - 7.5, bw, 15, 4);
            ctx.fillStyle = `${badge.color}18`;
            ctx.fill();
            ctx.strokeStyle = `${badge.color}38`;
            ctx.lineWidth = 1;
            ctx.stroke();
            ctx.fillStyle = badge.color;
            ctx.textBaseline = 'middle';
            ctx.fillText(badge.label, tx + 5, titleCy + 0.5);
            tx += bw + 6;
          }

          const titleFont = `600 13px ${SANS}`;
          ctx.font = titleFont;
          ctx.fillStyle = '#f8fafc';
          ctx.textBaseline = 'middle';
          ctx.fillText(truncateText(ctx, displayName, rightEdge - tx, titleFont), tx, titleCy);

          // Row 2: status on left, version · age on right
          const row2Y = n.y + hdrH - 15;
          let sx = n.x + 12;
          if (statusLabel) {
            ctx.fillStyle = statusColor;
            ctx.beginPath();
            ctx.arc(sx + 3, row2Y, 3, 0, Math.PI * 2);
            ctx.fill();
            sx += 11;
            ctx.font = `500 11px ${SANS}`;
            ctx.fillStyle = statusColor;
            ctx.fillText(statusLabel, sx, row2Y);
            sx += statusLabel.length * 6.2 + 5;
          } else {
            ctx.font = `400 10.5px ${SANS}`;
            ctx.fillStyle = '#7e8ea3';
            ctx.fillText('idle', sx, row2Y);
            sx += 24;
          }
          if (app && (info?.app?.instance?.count ?? 0) > 1) {
            const cnt = `×${info!.app!.instance!.count}`;
            ctx.font = `400 10px ${MONO}`;
            ctx.fillStyle = '#94a3b8';
            ctx.fillText(cnt, sx, row2Y);
            sx += cnt.length * 6.2 + 4;
          }
          if (app && info?.app?.instance?.pressed) {
            ctx.font = `400 9.5px ${MONO}`;
            ctx.fillStyle = THEME_AMBER;
            ctx.fillText('max', sx, row2Y);
          }

          const ageStr = formatAge(view.endF, now);
          const metaStr = info && !pond.isSpout ? `v${info.version} · ${ageStr}` : ageStr;
          ctx.font = `400 10.5px ${MONO}`;
          ctx.fillStyle = '#94a3b8';
          ctx.textAlign = 'right';
          ctx.fillText(metaStr, n.x + n.width - 10, row2Y);
          ctx.textAlign = 'left';
        }

        // Collapsed horizontal Ripple dots in TB bay
        if (canExpandRipples && collapsed && rippleIds.length > 0) {
          const shown = rippleIds.slice(0, 20);
          const step = 16;
          const perRow = 10;
          const cols = Math.min(shown.length, perRow);
          const rows = Math.ceil(shown.length / perRow);
          const bayY = n.y + POND_TB_HEADER_H + 8;
          const bayH = Math.max(16, bodyHeight - POND_TB_HEADER_H - 8);
          const totalW = (cols - 1) * step;
          const totalH = (rows - 1) * step;
          const startX = n.x + (n.width - totalW) / 2;
          const startY = bayY + (bayH - totalH) / 2;
          for (let di = 0; di < shown.length; di++) {
            const rv = st.rippleViews[shown[di]];
            const dc = rv ? stateColor(rv) : '#475569';
            const isIdleDot = dc === STATE_COLORS.idle;
            const col = di % perRow;
            const row = Math.floor(di / perRow);
            ctx.beginPath();
            ctx.arc(startX + col * step, startY + row * step, 4.25, 0, Math.PI * 2);
            ctx.fillStyle = isIdleDot ? '#273244' : dc;
            ctx.fill();
            ctx.strokeStyle = isIdleDot ? '#64748b' : dc;
            ctx.lineWidth = 1.5;
            ctx.stroke();
          }
          if (rippleIds.length > shown.length && drawText) {
            ctx.font = `400 9.5px ${MONO}`;
            ctx.fillStyle = '#64748b';
            ctx.textBaseline = 'middle';
            ctx.fillText(`+${rippleIds.length - shown.length}`, startX + totalW + 10, startY + totalH);
          }
        }
      } else {
        // LR top title bar
        cornerRectPath(ctx, n.x, n.y, n.width, POND_LR_TITLE_H, 7, 7, 0, 0);
        ctx.fillStyle = '#19202c';
        ctx.fill();
        ctx.fillStyle = 'rgba(203, 213, 225, 0.13)';
        ctx.fillRect(n.x, n.y + POND_LR_TITLE_H - 1, n.width, 1);

        const lrBodyH = Math.max(40, bodyHeight - POND_LR_TITLE_H);
        if (canExpandRipples) {
          cornerRectPath(ctx, n.x, n.y + POND_LR_TITLE_H, sidebarWidth, lrBodyH, 0, 0, 0, botR);
          ctx.fillStyle = '#141a24';
          ctx.fill();
          ctx.fillStyle = 'rgba(203, 213, 225, 0.13)';
          ctx.fillRect(n.x + sidebarWidth - 1, n.y + POND_LR_TITLE_H, 1, lrBodyH);
        } else {
          cornerRectPath(ctx, n.x, n.y + POND_LR_TITLE_H, n.width, lrBodyH, 0, 0, botR, botR);
          ctx.fillStyle = '#141a24';
          ctx.fill();
        }

        if (drawText) {
          let tx = n.x + 12;
          const rightEdge = (actRects.table?.x ?? actRects.openApp?.x ?? n.x + n.width - 8) - 6;
          const titleCy = n.y + POND_LR_TITLE_H / 2;

          if (pond.dbt && drawIcons) {
            drawDbtIcon(ctx, tx, titleCy, 13);
            tx += 18;
          }
          if (badge) {
            ctx.font = `700 9px ${MONO}`;
            const bw = badge.label.length * 5.8 + 10;
            roundedRectPath(ctx, tx, titleCy - 7.5, bw, 15, 4);
            ctx.fillStyle = `${badge.color}18`;
            ctx.fill();
            ctx.strokeStyle = `${badge.color}38`;
            ctx.lineWidth = 1;
            ctx.stroke();
            ctx.fillStyle = badge.color;
            ctx.textBaseline = 'middle';
            ctx.fillText(badge.label, tx + 5, titleCy + 0.5);
            tx += bw + 6;
          }

          const titleFont = `600 13px ${SANS}`;
          ctx.font = titleFont;
          ctx.fillStyle = '#f8fafc';
          ctx.textBaseline = 'middle';
          ctx.fillText(truncateText(ctx, displayName, rightEdge - tx, titleFont), tx, titleCy);

          // Sidebar / body status + version + age
          const midY = n.y + POND_LR_TITLE_H + lrBodyH / 2;
          const sx = n.x + 10;
          if (canExpandRipples) {
            const line1Y = midY - 15;
            const line2Y = midY + 1;
            const line3Y = midY + 16;
            if (statusLabel) {
              ctx.fillStyle = statusColor;
              ctx.beginPath();
              ctx.arc(sx + 3, line1Y, 3, 0, Math.PI * 2);
              ctx.fill();
              ctx.font = `500 11px ${SANS}`;
              ctx.fillText(statusLabel, sx + 11, line1Y);
            } else {
              ctx.font = `400 10.5px ${SANS}`;
              ctx.fillStyle = '#7e8ea3';
              ctx.fillText('idle', sx, line1Y);
            }
            if (info && !pond.isSpout) {
              ctx.font = `400 10.5px ${MONO}`;
              ctx.fillStyle = '#7e8ea3';
              ctx.fillText(`v${info.version}`, sx, line2Y);
            }
            ctx.font = `400 10.5px ${MONO}`;
            ctx.fillStyle = '#94a3b8';
            ctx.fillText(formatAge(view.endF, now), sx, line3Y);
          } else {
            const line1Y = midY - 8;
            const line2Y = midY + 9;
            if (statusLabel) {
              ctx.fillStyle = statusColor;
              ctx.beginPath();
              ctx.arc(sx + 5, line1Y, 3, 0, Math.PI * 2);
              ctx.fill();
              ctx.font = `500 11px ${SANS}`;
              ctx.fillText(statusLabel, sx + 13, line1Y);
            } else {
              ctx.font = `400 10.5px ${SANS}`;
              ctx.fillStyle = '#7e8ea3';
              ctx.fillText('idle', sx + 2, line1Y);
            }
            const ageStr = formatAge(view.endF, now);
            const metaStr = info && !pond.isSpout ? `v${info.version} · ${ageStr}` : ageStr;
            ctx.font = `400 10.5px ${MONO}`;
            ctx.fillStyle = '#94a3b8';
            ctx.fillText(metaStr, sx + 2, line2Y);
          }
        }

        // Collapsed vertical Ripple dots in LR bay
        if (canExpandRipples && collapsed && rippleIds.length > 0) {
          const shown = rippleIds.slice(0, 16);
          const step = 16;
          const perCol = 4;
          const startX = n.x + sidebarWidth + 24;
          const startY = n.y + POND_LR_TITLE_H + 14;
          for (let di = 0; di < shown.length; di++) {
            const rv = st.rippleViews[shown[di]];
            const dc = rv ? stateColor(rv) : '#475569';
            const isIdleDot = dc === STATE_COLORS.idle;
            const col = Math.floor(di / perCol);
            const row = di % perCol;
            ctx.beginPath();
            ctx.arc(startX + col * step, startY + row * step, 4.25, 0, Math.PI * 2);
            ctx.fillStyle = isIdleDot ? '#273244' : dc;
            ctx.fill();
            ctx.strokeStyle = isIdleDot ? '#64748b' : dc;
            ctx.lineWidth = 1.5;
            ctx.stroke();
          }
          if (rippleIds.length > shown.length && drawText) {
            const cols = Math.ceil(shown.length / perCol);
            ctx.font = `400 9.5px ${MONO}`;
            ctx.fillStyle = '#64748b';
            ctx.textBaseline = 'middle';
            ctx.fillText(`+${rippleIds.length - shown.length}`, startX + cols * step - 2, startY + 24);
          }
        }
      }

      // Action buttons (Table / Open App)
      if (drawIcons) {
        if (actRects.table) {
          const r = actRects.table;
          roundedRectPath(ctx, r.x, r.y, r.w, r.h, 6);
          ctx.fillStyle = '#1c2433';
          ctx.fill();
          ctx.strokeStyle = 'rgba(203, 213, 225, 0.22)';
          ctx.lineWidth = 1;
          ctx.stroke();
          drawTableIcon(ctx, r.x + r.w / 2, r.y + r.h / 2, '#cbd5e1');
        }
        if (actRects.openApp) {
          const r = actRects.openApp;
          roundedRectPath(ctx, r.x, r.y, r.w, r.h, 6);
          ctx.fillStyle = `${THEME_BRAND}14`;
          ctx.fill();
          ctx.strokeStyle = `${THEME_BRAND}55`;
          ctx.lineWidth = 1;
          ctx.stroke();
          drawOpenIcon(ctx, r.x + r.w / 2, r.y + r.h / 2, THEME_BRAND);
        }
      }

      // Expand / collapse chevron pill straddling seam
      if (actRects.chevron) {
        const r = actRects.chevron;
        roundedRectPath(ctx, r.x, r.y, r.w, r.h, 11);
        ctx.fillStyle = '#1c2433';
        ctx.fill();
        ctx.strokeStyle = '#0d1118';
        ctx.lineWidth = 4;
        ctx.stroke();
        ctx.strokeStyle = 'rgba(203, 213, 225, 0.34)';
        ctx.lineWidth = 1;
        ctx.stroke();
        if (drawIcons) {
          const dir = isVert ? (isExpanded ? 'up' : 'down') : isExpanded ? 'left' : 'right';
          drawChevron(ctx, r.x + r.w / 2, r.y + r.h / 2, dir);
        }
      }

      // Demand footer strip
      if (demandLines.length > 0) {
        const fh = demandStripHeight(demandLines.length);
        const fy = n.y + n.height - fh;
        cornerRectPath(ctx, n.x, fy, n.width, fh, 0, 0, 7, 7);
        ctx.fillStyle = 'rgba(163, 230, 53, 0.06)';
        ctx.fill();
        ctx.fillStyle = 'rgba(163, 230, 53, 0.22)';
        ctx.fillRect(n.x, fy, n.width, 1);
        if (drawText) {
          const dFont = `500 10.5px ${SANS}`;
          ctx.font = dFont;
          ctx.textBaseline = 'middle';
          for (let li = 0; li < demandLines.length; li++) {
            const ly = fy + STRIP_PAD + li * STRIP_LINE_H + STRIP_LINE_H / 2;
            ctx.fillStyle = THEME_DEMAND;
            ctx.beginPath();
            ctx.arc(n.x + 14.5, ly, 2.5, 0, Math.PI * 2);
            ctx.fill();
            ctx.fillStyle = '#bef264';
            ctx.fillText(truncateText(ctx, demandLines[li], n.width - 34, dFont), n.x + 23, ly);
          }
        }
      }

      // Left 3px accent bar
      if (!isIdle || rebuildPending) {
        ctx.fillStyle = isIdle && rebuildPending ? THEME_AMBER : accent;
        ctx.fillRect(n.x + 0.5, n.y + 3, 2.5, Math.max(0, n.height - 6));
      }

      // Outer border
      roundedRectPath(ctx, n.x, n.y, n.width, n.height, 7);
      if (boundary && !highlighted && !isSelected && !lineageFocused) ctx.setLineDash([5, 3]);
      ctx.strokeStyle = highlighted
        ? THEME_BRAND
        : isSelected
          ? isIdle ? 'rgba(6, 196, 230, 0.9)' : accent
          : lineageFocused
            ? isIdle ? 'rgba(6, 196, 230, 0.72)' : accent
            : !isIdle
              ? `${accent}c0`
              : isHovered
                ? 'rgba(203, 213, 225, 0.42)'
                : 'rgba(203, 213, 225, 0.25)';
      ctx.lineWidth = highlighted || isSelected ? 1.5 : lineageFocused || !isIdle ? 1.25 : 1;
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.restore();
    }

    // 5. Internal Ripple edges (z=4).
    if (vec && vec.rippleBuckets.size > 0) {
      drawEdgeBuckets(ctx, vec.rippleBuckets, RIPPLE_BUCKET_ORDER);
    }

    // 6. Ripple cards (z=5).
    for (let i = 0; i < curNodes.length; i++) {
      const n = curNodes[i];
      if (n.type !== 'ripple') continue;
      if (n.x + n.width < vMinX || n.x > vMaxX || n.y + n.height < vMinY || n.y > vMaxY) continue;
      const rid = n.data.rippleId as string;
      const ripple = st.ripples[rid];
      const view = st.rippleViews[rid];
      if (!ripple || !view) continue;
      const accent = stateColor(view);
      const isIdle = view.status === 'idle';
      const isSelected = st.selectedRippleId === rid;
      const dimmed = !st.selectorMode && curHi !== null && !curHi.nodes.has(ripple.pondId);

      ctx.save();
      if (dimmed) ctx.globalAlpha = 0.28;
      if (isSelected) {
        roundedRectPath(ctx, n.x - 1, n.y - 1, n.width + 2, n.height + 2, 6);
        ctx.strokeStyle = isIdle ? 'rgba(6, 196, 230, 0.32)' : `${accent}44`;
        ctx.lineWidth = 2.5;
        ctx.stroke();
      }
      roundedRectPath(ctx, n.x, n.y, n.width, n.height, 5);
      ctx.fillStyle = isIdle ? '#171d27' : `${accent}18`;
      ctx.fill();
      ctx.strokeStyle = isSelected
        ? isIdle ? THEME_BRAND : accent
        : isIdle ? 'rgba(203, 213, 225, 0.22)' : `${accent}99`;
      ctx.lineWidth = isSelected ? 1.5 : 1;
      ctx.stroke();

      if (drawText) {
        const y1 = n.y + 17;
        const y2 = n.y + 35;
        ctx.fillStyle = isIdle ? '#3f3f46' : accent;
        ctx.beginPath();
        ctx.arc(n.x + 13, y1, 3, 0, Math.PI * 2);
        ctx.fill();
        const rFont = `500 12px ${SANS}`;
        ctx.font = rFont;
        ctx.fillStyle = '#e4e4e7';
        ctx.textBaseline = 'middle';
        ctx.fillText(truncateText(ctx, ripple.name, n.width - 32, rFont), n.x + 22, y1);

        ctx.font = `${isIdle ? 400 : 500} 10px ${SANS}`;
        ctx.fillStyle = isIdle ? '#7e7e8f' : accent;
        ctx.fillText(isIdle ? 'idle' : view.status, n.x + 22, y2);

        ctx.font = `400 10px ${MONO}`;
        ctx.fillStyle = '#9494a6';
        ctx.textAlign = 'right';
        ctx.fillText(formatAge(view.endF, now), n.x + n.width - 10, y2);
        ctx.textAlign = 'left';
      }
      ctx.restore();
    }

    // 7. Copper pin pads (z=6).
    if (vec) {
      for (const pb of vec.pinBuckets) {
        ctx.globalAlpha = pb.alpha;
        ctx.fillStyle = PIN_FILL;
        ctx.fill(pb.path);
        ctx.strokeStyle = pb.stroke;
        ctx.lineWidth = pb.lineWidth;
        ctx.stroke(pb.path);
      }
      ctx.globalAlpha = 1;
    }
  }, [truncateText]);

  const setHiResVisible = useCallback((show: boolean) => {
    hiResShownRef.current = show;
    const hi = hiResCanvasRef.current;
    const wc = worldCanvasRef.current;
    if (!framedRef.current) {
      if (hi) hi.style.display = 'none';
      if (wc) wc.style.visibility = 'hidden';
      return;
    }
    if (hi) hi.style.display = show ? 'block' : 'none';
    if (wc) wc.style.visibility = show ? 'hidden' : 'visible';
  }, []);

  // Apply camera transform purely on the GPU compositor: ZERO canvas drawing,
  // ZERO drawImage copies, ZERO buffer swaps during pan, flick inertia, or pinch-zoom!
  // Keeps the zoom-matched Retina hiResCanvas visible throughout zoomed-in pans & flicks;
  // falls back seamlessly to worldCanvas only if a huge flick runs past the padded buffer.
  const applyCameraNow = useCallback(() => {
    const { x: cx, y: cy, zoom } = cam.current;
    const { w, h } = sizeRef.current;
    const bg = bgRef.current;
    if (bg) {
      const ox = ((cx % GRID_GAP) + GRID_GAP) % GRID_GAP - GRID_GAP;
      const oy = ((cy % GRID_GAP) + GRID_GAP) % GRID_GAP - GRID_GAP;
      bg.style.transform = `translate3d(${ox}px, ${oy}px, 0)`;
    }

    const meta = worldMetaRef.current;
    const hiMeta = hiResMetaRef.current;
    let canShowHiRes = false;

    if (hiMeta && meta && w > 0 && h > 0) {
      // Check whether the visible portion of the graph fits inside the padded hi-res buffer.
      const vMinX = Math.max(meta.minX, -cx / zoom);
      const vMinY = Math.max(meta.minY, -cy / zoom);
      const vMaxX = Math.min(meta.minX + meta.worldW, (w - cx) / zoom);
      const vMaxY = Math.min(meta.minY + meta.worldH, (h - cy) / zoom);
      const eps = 2 / Math.max(0.15, zoom);
      canShowHiRes =
        vMinX >= hiMeta.rx - eps &&
        vMinY >= hiMeta.ry - eps &&
        vMaxX <= hiMeta.rx + hiMeta.rw + eps &&
        vMaxY <= hiMeta.ry + hiMeta.rh + eps;
    }

    if (canShowHiRes && hiMeta) {
      const hi = hiResCanvasRef.current;
      if (hi) {
        const tx = cx + hiMeta.rx * zoom;
        const ty = cy + hiMeta.ry * zoom;
        hi.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${zoom})`;
      }
      setHiResVisible(true);
    } else {
      const wc = worldCanvasRef.current;
      if (wc && meta) {
        const tx = cx + meta.minX * zoom;
        const ty = cy + meta.minY * zoom;
        wc.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${zoom})`;
      }
      setHiResVisible(false);
    }
  }, [setHiResVisible]);

  // Bake a zoom-matched Retina padded viewport canvas whenever zoom exceeds the
  // full-world bitmap's resolution, so panning & flicking at high zoom stays 1:1 sharp.
  const syncSettledCrispness = useCallback((forceRebake = false) => {
    if (isGesturingRef.current) return;
    const meta = worldMetaRef.current;
    const { w, h, dpr } = sizeRef.current;
    const { x: cx, y: cy, zoom } = cam.current;
    const targetScale = Math.min(zoom * dpr, 4);
    const needsHiRes =
      propsRef.current.nodes.length > 0 &&
      meta !== null &&
      w > 0 &&
      h > 0 &&
      targetScale > meta.scale * 1.08;

    if (!needsHiRes || !meta) {
      hiResMetaRef.current = null;
      applyCameraNow();
      return;
    }

    // Current visible portion of the world.
    const vwWorld = w / zoom;
    const vhWorld = h / zoom;
    const visMinX = -cx / zoom;
    const visMinY = -cy / zoom;
    const visMaxX = visMinX + vwWorld;
    const visMaxY = visMinY + vhWorld;

    // Reuse existing hi-res buffer if zoom still matches and plenty of pan runway remains on all sides.
    const existing = hiResMetaRef.current;
    if (!forceRebake && existing) {
      const scaleOk = Math.abs(existing.scale - targetScale) / targetScale < 0.08;
      const mX = Math.max(0, (existing.rw - vwWorld) * 0.35);
      const mY = Math.max(0, (existing.rh - vhWorld) * 0.35);
      const needMinX = Math.max(meta.minX, visMinX - mX);
      const needMinY = Math.max(meta.minY, visMinY - mY);
      const needMaxX = Math.min(meta.minX + meta.worldW, visMaxX + mX);
      const needMaxY = Math.min(meta.minY + meta.worldH, visMaxY + mY);
      if (
        scaleOk &&
        needMinX >= existing.rx &&
        needMinY >= existing.ry &&
        needMaxX <= existing.rx + existing.rw &&
        needMaxY <= existing.ry + existing.rh
      ) {
        applyCameraNow();
        return;
      }
    }

    // Choose the largest padded world region around the viewport that fits our Retina GPU budget.
    const padX = vwWorld * 1.15;
    const padY = vhWorld * 1.0;
    let rx = Math.max(meta.minX, visMinX - padX);
    let ry = Math.max(meta.minY, visMinY - padY);
    let rx2 = Math.min(meta.minX + meta.worldW, visMaxX + padX);
    let ry2 = Math.min(meta.minY + meta.worldH, visMaxY + padY);

    // Clamp region dimensions so physical pixels stay within MAX_HIRES_DIM & MAX_HIRES_PIXELS
    // while keeping full targetScale sharpness (shrinking padding before ever reducing scale).
    const maxWorldW = MAX_HIRES_DIM / targetScale;
    const maxWorldH = MAX_HIRES_DIM / targetScale;
    const centerX = visMinX + vwWorld / 2;
    const centerY = visMinY + vhWorld / 2;
    if (rx2 - rx > maxWorldW) {
      rx = Math.max(meta.minX, Math.min(meta.minX + meta.worldW - maxWorldW, centerX - maxWorldW / 2));
      rx2 = rx + maxWorldW;
    }
    if (ry2 - ry > maxWorldH) {
      ry = Math.max(meta.minY, Math.min(meta.minY + meta.worldH - maxWorldH, centerY - maxWorldH / 2));
      ry2 = ry + maxWorldH;
    }

    let rw = Math.max(1, rx2 - rx);
    let rh = Math.max(1, ry2 - ry);
    const maxWorldArea = MAX_HIRES_PIXELS / (targetScale * targetScale);
    if (rw * rh > maxWorldArea) {
      const shrink = Math.sqrt(maxWorldArea / (rw * rh));
      const nextW = Math.max(vwWorld, rw * shrink);
      const nextH = Math.max(vhWorld, rh * shrink);
      rx = Math.max(meta.minX, Math.min(meta.minX + meta.worldW - nextW, centerX - nextW / 2));
      ry = Math.max(meta.minY, Math.min(meta.minY + meta.worldH - nextH, centerY - nextH / 2));
      rw = Math.min(meta.worldW, nextW);
      rh = Math.min(meta.worldH, nextH);
    }

    const scale = Math.min(
      targetScale,
      MAX_HIRES_DIM / rw,
      MAX_HIRES_DIM / rh,
      Math.sqrt(MAX_HIRES_PIXELS / (rw * rh)),
    );

    const hi = hiResCanvasRef.current;
    if (!hi) return;
    const pw = Math.max(1, Math.ceil(rw * scale));
    const ph = Math.max(1, Math.ceil(rh * scale));
    if (hi.width !== pw || hi.height !== ph) {
      hi.width = pw;
      hi.height = ph;
    }
    hi.style.width = `${rw}px`;
    hi.style.height = `${rh}px`;

    const ctx = hi.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, pw, ph);
    ctx.setTransform(scale, 0, 0, scale, -rx * scale, -ry * scale);
    renderWorld(ctx, rx, ry, rx + rw, ry + rh, scale / dpr);

    hiResMetaRef.current = { rx, ry, rw, rh, scale };
    applyCameraNow();
  }, [applyCameraNow, renderWorld]);

  // Bake the static graph once onto the single GPU-composited world canvas.
  const bakeWorldCanvas = useCallback(() => {
    const wc = worldCanvasRef.current;
    const vec = vectorsRef.current;
    if (!wc) return;
    if (!vec || propsRef.current.nodes.length === 0) {
      worldMetaRef.current = null;
      hiResMetaRef.current = null;
      wc.width = 1;
      wc.height = 1;
      wc.style.width = '1px';
      wc.style.height = '1px';
      setHiResVisible(false);
      return;
    }

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const { minX, minY, width: worldW, height: worldH } = vec.bounds;
    const areaScale = Math.sqrt(MAX_CACHE_PIXELS / Math.max(1, worldW * worldH));
    const scale = Math.min(dpr, MAX_CACHE_DIM / worldW, MAX_CACHE_DIM / worldH, areaScale);

    const pw = Math.max(1, Math.ceil(worldW * scale));
    const ph = Math.max(1, Math.ceil(worldH * scale));
    if (wc.width !== pw || wc.height !== ph) {
      wc.width = pw;
      wc.height = ph;
    }
    wc.style.width = `${worldW}px`;
    wc.style.height = `${worldH}px`;

    const ctx = wc.getContext('2d');
    if (ctx) {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, pw, ph);
      ctx.setTransform(scale, 0, 0, scale, -minX * scale, -minY * scale);
      renderWorld(ctx, minX, minY, minX + worldW, minY + worldH, scale);
    }

    worldMetaRef.current = { minX, minY, worldW, worldH, scale };
    applyCameraNow();
    syncSettledCrispness(true);
  }, [applyCameraNow, renderWorld, setHiResVisible, syncSettledCrispness]);

  const scheduleCamera = useCallback(() => {
    if (rafId.current != null) return;
    rafId.current = requestAnimationFrame(() => {
      rafId.current = null;
      applyCameraNow();
    });
  }, [applyCameraNow]);

  const rebuildAndBake = useCallback(() => {
    const { nodes: n, edges: e, vertical: v, highlight: h } = propsRef.current;
    vectorsRef.current = buildVectors(n, e, v, h);
    bakeWorldCanvas();
  }, [bakeWorldCanvas]);

  // Rebuild vectors & bake world canvas whenever layout, orientation, or highlight changes.
  useEffect(() => {
    rebuildAndBake();
  }, [nodes, edges, vertical, highlight, rebuildAndBake]);

  // Subscribe to Zustand live store updates (status polls, selection, selector scope, collapse).
  useEffect(() => {
    return useLiveStore.subscribe((state, prev) => {
      if (
        state.pondViews !== prev.pondViews ||
        state.rippleViews !== prev.rippleViews ||
        state.pondInfo !== prev.pondInfo ||
        state.selectedPondId !== prev.selectedPondId ||
        state.selectedRippleId !== prev.selectedRippleId ||
        state.selectorMode !== prev.selectorMode ||
        state.selectorScope !== prev.selectorScope ||
        state.lineage !== prev.lineage
      ) {
        rebuildAndBake();
      }
    });
  }, [rebuildAndBake]);

  // Refresh freshness-age labels ONLY when a displayed age string actually changes (never during gestures!).
  useEffect(() => {
    const tick = setInterval(() => {
      if (isGesturingRef.current) return;
      const st = useLiveStore.getState();
      const now = Date.now();
      let sig = '';
      for (const n of propsRef.current.nodes) {
        if (n.type === 'pond') {
          const ts = st.pondViews[n.data.pondId as string]?.endF ?? 0;
          sig += formatAge(ts, now) + ',';
        } else if (n.type === 'ripple') {
          const ts = st.rippleViews[n.data.rippleId as string]?.endF ?? 0;
          sig += formatAge(ts, now) + ',';
        }
      }
      if (sig !== lastAgeSigRef.current) {
        lastAgeSigRef.current = sig;
        bakeWorldCanvas();
      }
    }, 1000);
    return () => clearInterval(tick);
  }, [bakeWorldCanvas]);

  const stopAnimations = useCallback(() => {
    if (animId.current != null) {
      cancelAnimationFrame(animId.current);
      animId.current = null;
    }
    if (inertiaId.current != null) {
      cancelAnimationFrame(inertiaId.current);
      inertiaId.current = null;
    }
    isGesturingRef.current = false;
  }, []);

  const animateTo = useCallback(
    (target: { x: number; y: number; zoom: number }, duration: number) => {
      stopAnimations();
      if (duration <= 0) {
        cam.current = target;
        applyCameraNow();
        syncSettledCrispness();
        return;
      }
      const from = { ...cam.current };
      const start = performance.now();
      isGesturingRef.current = true;
      const step = (now: number) => {
        const t = Math.min(1, (now - start) / duration);
        const e = easeOutCubic(t);
        cam.current = {
          x: from.x + (target.x - from.x) * e,
          y: from.y + (target.y - from.y) * e,
          zoom: from.zoom + (target.zoom - from.zoom) * e,
        };
        applyCameraNow();
        if (t < 1) {
          animId.current = requestAnimationFrame(step);
        } else {
          animId.current = null;
          isGesturingRef.current = false;
          syncSettledCrispness();
        }
      };
      animId.current = requestAnimationFrame(step);
    },
    [applyCameraNow, stopAnimations, syncSettledCrispness],
  );

  const fitView = useCallback(
    (opts: FitViewOptions = {}) => {
      const { w, h } = sizeRef.current;
      const root = rootRef.current;
      const vw = w || root?.clientWidth || 0;
      const vh = h || root?.clientHeight || 0;
      if (vw <= 0 || vh <= 0) return;

      const all = propsRef.current.nodes;
      const targets = opts.nodeIds?.length ? all.filter((n) => opts.nodeIds!.includes(n.id)) : all;
      if (targets.length === 0) return;

      let minX = Infinity;
      let minY = Infinity;
      let maxX = -Infinity;
      let maxY = -Infinity;
      for (const b of targets) {
        if (b.x < minX) minX = b.x;
        if (b.y < minY) minY = b.y;
        if (b.x + b.width > maxX) maxX = b.x + b.width;
        if (b.y + b.height > maxY) maxY = b.y + b.height;
      }
      const bw = Math.max(1, maxX - minX);
      const bh = Math.max(1, maxY - minY);
      const pad = opts.padding ?? 0.16;
      const availW = vw * (1 - pad * 2);
      const availH = vh * (1 - pad * 2);
      const capMax = opts.maxZoom != null ? Math.min(maxZoom, opts.maxZoom) : maxZoom;
      const zoom = clamp(Math.min(availW / bw, availH / bh), minZoom, capMax);
      const x = (vw - bw * zoom) / 2 - minX * zoom;
      const y = (vh - bh * zoom) / 2 - minY * zoom;

      framedRef.current = true;
      animateTo({ x, y, zoom }, opts.duration ?? 0);
    },
    [animateTo, maxZoom, minZoom],
  );

  const zoomBy = useCallback(
    (factor: number, duration = 160) => {
      const { w, h } = sizeRef.current;
      const cx = w / 2;
      const cy = h / 2;
      const cur = cam.current;
      const nextZoom = clamp(cur.zoom * factor, minZoom, maxZoom);
      const ratio = nextZoom / cur.zoom;
      animateTo({ x: cx - (cx - cur.x) * ratio, y: cy - (cy - cur.y) * ratio, zoom: nextZoom }, duration);
    },
    [animateTo, maxZoom, minZoom],
  );

  useImperativeHandle(
    ref,
    () => ({
      fitView,
      zoomBy,
      getTransform: () => ({ ...cam.current }),
    }),
    [fitView, zoomBy],
  );

  // Keep viewport dimensions synced to container size & devicePixelRatio.
  useEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const syncSize = () => {
      const rect = root.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = Math.round(rect.width);
      const h = Math.round(rect.height);
      if (w <= 0 || h <= 0) return;
      if (sizeRef.current.w !== w || sizeRef.current.h !== h || sizeRef.current.dpr !== dpr) {
        const dprChanged = sizeRef.current.dpr !== dpr;
        sizeRef.current = { w, h, dpr };
        if (!framedRef.current && propsRef.current.nodes.length > 0) {
          fitView({ padding: 0.15, duration: 0 });
        }
        if (dprChanged) bakeWorldCanvas();
        else {
          applyCameraNow();
          syncSettledCrispness();
        }
      }
    };
    syncSize();
    const ro = new ResizeObserver(syncSize);
    ro.observe(root);
    return () => ro.disconnect();
  }, [applyCameraNow, bakeWorldCanvas, fitView, syncSettledCrispness]);

  // Hit-test world coordinates against buttons, Ripples, External nodes, and Ponds.
  const hitTest = useCallback((clientX: number, clientY: number, isTouch: boolean) => {
    const root = rootRef.current;
    if (!root) return null;
    const rect = root.getBoundingClientRect();
    const { x, y, zoom } = cam.current;
    const wx = (clientX - rect.left - x) / zoom;
    const wy = (clientY - rect.top - y) / zoom;
    const btnPad = isTouch ? Math.max(6, 10 / zoom) : 2;
    const { nodes: curNodes, vertical: isVert } = propsRef.current;
    const st = useLiveStore.getState();

    // 1. Pond action buttons (chevron, table, openApp)
    for (let i = curNodes.length - 1; i >= 0; i--) {
      const n = curNodes[i];
      if (n.type !== 'pond') continue;
      const pid = n.data.pondId as string;
      const pond = st.ponds[pid];
      const info = st.pondInfo[pid];
      if (!pond) continue;
      const rippleIds = st.pondRippleIds[pid] ?? [];
      const canExpand = rippleIds.length > 0 && !pond.isApp && !pond.isDraw && !pond.isSpout && !pond.isCopy;
      const showAppOpen = pond.isApp && !!info?.app;
      const showAppData = pond.isApp && !!info?.app && (info.app.records || info.app.media) && !!info.app.dataState;
      const showTable = (!pond.isApp && !!(info?.hasTables || info?.hasObjects)) || showAppData;
      const r = computePondActionRects(n, isVert, canExpand, showTable, showAppOpen);
      if (r.chevron && hitRect(r.chevron, wx, wy, btnPad)) return { kind: 'chevron' as const, pondId: pid };
      if (r.openApp && hitRect(r.openApp, wx, wy, btnPad)) return { kind: 'openApp' as const, pondId: pid, path: info!.app!.path };
      if (r.table && hitRect(r.table, wx, wy, btnPad)) return { kind: 'table' as const, pondId: pid };
    }

    // 2. Ripple cards
    for (let i = curNodes.length - 1; i >= 0; i--) {
      const n = curNodes[i];
      if (n.type !== 'ripple') continue;
      if (wx >= n.x && wx <= n.x + n.width && wy >= n.y && wy <= n.y + n.height) {
        return { kind: 'ripple' as const, rippleId: n.data.rippleId as string };
      }
    }

    // 3. External node App-data button
    for (let i = curNodes.length - 1; i >= 0; i--) {
      const n = curNodes[i];
      if (n.type !== 'external') continue;
      const app = externalApp(n.data.external as string);
      if (app) {
        const btn = { x: n.x + n.width - 30, y: n.y + 8, w: 22, h: 22 };
        if (hitRect(btn, wx, wy, btnPad)) return { kind: 'table' as const, pondId: `${app.name}@${app.major}` };
      }
    }

    // 4. Pond cards
    for (let i = curNodes.length - 1; i >= 0; i--) {
      const n = curNodes[i];
      if (n.type !== 'pond') continue;
      if (wx >= n.x && wx <= n.x + n.width && wy >= n.y && wy <= n.y + n.height) {
        return { kind: 'pond' as const, pondId: n.data.pondId as string };
      }
    }

    return null;
  }, []);

  // The hover text under the pointer: a button's label, a full name, an error.
  const tooltipAt = useCallback((clientX: number, clientY: number, hit: ReturnType<typeof hitTest>): string | null => {
    const root = rootRef.current;
    if (!root) return null;
    const st = useLiveStore.getState();
    if (hit?.kind === 'openApp') return 'Open App';
    if (hit?.kind === 'chevron') {
      const count = st.pondRippleIds[hit.pondId]?.length ?? 0;
      return st.collapsedPonds[hit.pondId] ? `Expand ${count} ripple${count === 1 ? '' : 's'}` : 'Collapse ripples';
    }
    if (hit?.kind === 'table') {
      const pond = st.ponds[hit.pondId];
      if (pond && !pond.isApp) return 'View data';
      const dataState = st.pondInfo[hit.pondId]?.app?.dataState;
      return dataState && dataState !== 'live' ? `View Records and Media (${dataState})` : 'View Records and Media';
    }
    if (hit?.kind === 'ripple') return st.ripples[hit.rippleId]?.name ?? null;

    const rect = root.getBoundingClientRect();
    const { x, y, zoom } = cam.current;
    const wx = (clientX - rect.left - x) / zoom;
    const wy = (clientY - rect.top - y) / zoom;
    const { nodes: curNodes, vertical: isVert } = propsRef.current;
    for (let i = curNodes.length - 1; i >= 0; i--) {
      const n = curNodes[i];
      if (wx < n.x || wx > n.x + n.width || wy < n.y || wy > n.y + n.height) continue;
      if (n.type === 'pond') return pondTooltip(n, isVert, wx, wy);
      if (n.type === 'remotePond') return n.data.name as string;
      if (n.type === 'external') {
        const app = externalApp(n.data.external as string);
        return app ? `${app.name} v${app.major}'s Records and Media` : externalLabel(n.data.external as string);
      }
    }
    return null;
  }, []);

  // Pointer, touch-pinch, inertia, click, double-click, hover, and contextmenu handlers.
  useEffect(() => {
    const root = rootRef.current;
    if (!root) return;

    const pointers = new Map<number, { x: number; y: number }>();
    const samples: Array<{ x: number; y: number; t: number }> = [];
    let dragging = false;
    let dragged = false;
    let isTouchDrag = false;
    let startX = 0;
    let startY = 0;
    let lastX = 0;
    let lastY = 0;
    let lastTapPond: { id: string; t: number } | null = null;

    let pinching = false;
    let pinchStartDist = 0;
    let pinchStartZoom = 1;
    let pinchWorldX = 0;
    let pinchWorldY = 0;

    let tipText: string | null = null;
    let tipTimer: ReturnType<typeof setTimeout> | null = null;
    let tipX = 0;
    let tipY = 0;

    const showTooltip = () => {
      const el = tooltipRef.current;
      if (!el || !tipText) return;
      const rect = root.getBoundingClientRect();
      el.textContent = tipText;
      el.style.display = 'block';
      // Below the pointer, or above it where there is no room; always inside the canvas.
      const px = tipX - rect.left;
      const py = tipY - rect.top;
      const top = py + 18 + el.offsetHeight + 6 > rect.height ? py - 10 - el.offsetHeight : py + 18;
      el.style.left = `${Math.max(6, Math.min(px + 8, rect.width - el.offsetWidth - 6))}px`;
      el.style.top = `${Math.max(6, top)}px`;
    };

    const setTooltip = (text: string | null, clientX = 0, clientY = 0) => {
      tipX = clientX;
      tipY = clientY;
      if (text === tipText) return;
      tipText = text;
      if (tipTimer) clearTimeout(tipTimer);
      tipTimer = text ? setTimeout(showTooltip, TOOLTIP_DELAY_MS) : null;
      if (tooltipRef.current) tooltipRef.current.style.display = 'none';
    };

    const isOverlayTarget = (target: EventTarget | null) =>
      target instanceof Element && !!target.closest('[data-canvas-overlay="true"]');

    const beginPinch = () => {
      const pts = [...pointers.values()];
      if (pts.length < 2) return;
      const rect = root.getBoundingClientRect();
      const mx = (pts[0].x + pts[1].x) / 2 - rect.left;
      const my = (pts[0].y + pts[1].y) / 2 - rect.top;
      pinchStartDist = Math.max(1, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
      pinchStartZoom = cam.current.zoom;
      pinchWorldX = (mx - cam.current.x) / cam.current.zoom;
      pinchWorldY = (my - cam.current.y) / cam.current.zoom;
      pinching = true;
      dragged = true;
      isGesturingRef.current = true;
    };

    const startInertia = (initVx: number, initVy: number) => {
      if (rafId.current != null) {
        cancelAnimationFrame(rafId.current);
        rafId.current = null;
      }
      let curVx = initVx;
      let curVy = initVy;
      let prevTs = 0;
      isGesturingRef.current = true;
      const tick = (now: number) => {
        const dt = prevTs === 0 ? 16.67 : Math.min(32, Math.max(1, now - prevTs));
        prevTs = now;
        const decay = Math.pow(FRICTION_PER_FRAME, dt / 16.67);
        curVx *= decay;
        curVy *= decay;
        if (Math.hypot(curVx, curVy) < MIN_VELOCITY) {
          inertiaId.current = null;
          isGesturingRef.current = false;
          syncSettledCrispness();
          return;
        }
        cam.current.x += curVx * dt;
        cam.current.y += curVy * dt;
        applyCameraNow();
        inertiaId.current = requestAnimationFrame(tick);
      };
      inertiaId.current = requestAnimationFrame(tick);
    };

    const computeReleaseVelocity = (): { vx: number; vy: number } => {
      if (samples.length < 2) return { vx: 0, vy: 0 };
      const latest = samples[samples.length - 1];
      if (performance.now() - latest.t > 90) return { vx: 0, vy: 0 };
      // Find oldest sample within the last 90ms window for smooth native-feeling velocity.
      let base = samples[0];
      for (let i = samples.length - 2; i >= 0; i--) {
        if (latest.t - samples[i].t <= 90) base = samples[i];
        else break;
      }
      const dt = latest.t - base.t;
      if (dt < 8) return { vx: 0, vy: 0 };
      return {
        vx: clamp((latest.x - base.x) / dt, -3, 3),
        vy: clamp((latest.y - base.y) / dt, -3, 3),
      };
    };

    const onPointerDown = (e: PointerEvent) => {
      setTooltip(null);
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      if (isOverlayTarget(e.target)) return;

      stopAnimations();
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

      if (pointers.size === 1) {
        dragging = true;
        dragged = false;
        pinching = false;
        isTouchDrag = e.pointerType === 'touch';
        startX = e.clientX;
        startY = e.clientY;
        lastX = e.clientX;
        lastY = e.clientY;
        samples.length = 0;
        samples.push({ x: e.clientX, y: e.clientY, t: performance.now() });
      } else if (pointers.size === 2) {
        beginPinch();
      }
    };

    const onPointerMove = (e: PointerEvent) => {
      if (!pointers.has(e.pointerId)) {
        // Desktop mouse hover: cursor, tooltip and Pond lineage preview. The listener is the window's, so a
        // pointer over something outside the canvas (the Sidebar, a dialog) is not a hover.
        const onCanvas = e.target instanceof Node && root.contains(e.target) && !isOverlayTarget(e.target);
        if (e.pointerType !== 'mouse' || !onCanvas) setTooltip(null);
        else if (!dragging && !pinching) {
          const hit = hitTest(e.clientX, e.clientY, false);
          setTooltip(tooltipAt(e.clientX, e.clientY, hit), e.clientX, e.clientY);
          root.style.cursor = hit ? 'pointer' : 'grab';
          const st = useLiveStore.getState();
          const nextHover = !hit
            ? null
            : hit.kind === 'pond' || hit.kind === 'chevron' || hit.kind === 'openApp'
              ? hit.pondId
              : hit.kind === 'table' && st.ponds[hit.pondId]
                ? hit.pondId
                : hit.kind === 'ripple'
                  ? st.ripples[hit.rippleId]?.pondId ?? null
                  : null;
          if (localHoverPondRef.current !== nextHover) {
            localHoverPondRef.current = nextHover;
            st.setHoveredPond(nextHover);
            bakeWorldCanvas();
          }
        }
        return;
      }

      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

      if (pinching && pointers.size >= 2) {
        const pts = [...pointers.values()];
        const rect = root.getBoundingClientRect();
        const mx = (pts[0].x + pts[1].x) / 2 - rect.left;
        const my = (pts[0].y + pts[1].y) / 2 - rect.top;
        const dist = Math.max(1, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
        const nextZoom = clamp(pinchStartZoom * (dist / pinchStartDist), minZoom, maxZoom);
        cam.current.zoom = nextZoom;
        cam.current.x = mx - pinchWorldX * nextZoom;
        cam.current.y = my - pinchWorldY * nextZoom;
        scheduleCamera();
        return;
      }

      if (!dragging) return;
      if (!dragged) {
        if (Math.hypot(e.clientX - startX, e.clientY - startY) < DRAG_THRESHOLD_PX) return;
        dragged = true;
        isGesturingRef.current = true;
        root.style.cursor = 'grabbing';
        try {
          root.setPointerCapture(e.pointerId);
        } catch {
          /* ignore synthetic events */
        }
      }

      const dx = e.clientX - lastX;
      const dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      const now = performance.now();
      samples.push({ x: e.clientX, y: e.clientY, t: now });
      if (samples.length > 8) samples.shift();

      cam.current.x += dx;
      cam.current.y += dy;
      scheduleCamera();
    };

    const endPointer = (e: PointerEvent) => {
      if (!pointers.has(e.pointerId)) return;
      pointers.delete(e.pointerId);
      try {
        if (root.hasPointerCapture(e.pointerId)) root.releasePointerCapture(e.pointerId);
      } catch {
        /* ignore */
      }

      if (pinching) {
        if (pointers.size === 1) {
          const [rem] = [...pointers.values()];
          pinching = false;
          dragging = true;
          lastX = rem.x;
          lastY = rem.y;
          samples.length = 0;
          samples.push({ x: rem.x, y: rem.y, t: performance.now() });
        } else if (pointers.size === 0) {
          pinching = false;
          dragging = false;
          isGesturingRef.current = false;
          root.style.cursor = 'grab';
          syncSettledCrispness();
        }
        return;
      }

      if (pointers.size === 0) {
        const wasDragged = dragged;
        dragging = false;
        dragged = false;
        root.style.cursor = 'grab';

        if (wasDragged) {
          const { vx, vy } = computeReleaseVelocity();
          if (isTouchDrag && Math.hypot(vx, vy) > 0.16) {
            startInertia(vx, vy);
          } else {
            isGesturingRef.current = false;
            syncSettledCrispness();
          }
          return;
        }

        // Clean tap / click!
        if (e.type === 'pointercancel') return;
        const hit = hitTest(e.clientX, e.clientY, e.pointerType === 'touch');
        const st = useLiveStore.getState();

        if (!hit) {
          propsRef.current.onPaneClick();
          return;
        }

        if (hit.kind === 'chevron') {
          st.toggleCollapse(hit.pondId);
        } else if (hit.kind === 'openApp') {
          openApp(hit.path);
        } else if (hit.kind === 'table') {
          st.openDataViewer(hit.pondId);
        } else if (hit.kind === 'ripple') {
          if (!st.selectorMode) st.selectRipple(hit.rippleId);
        } else if (hit.kind === 'pond') {
          if (st.selectorMode) {
            if (st.selectorPhase === 'select') st.toggleSelect(hit.pondId);
          } else {
            const now = performance.now();
            const isDouble = lastTapPond && lastTapPond.id === hit.pondId && now - lastTapPond.t < 320;
            if (isDouble && e.pointerType === 'mouse') {
              lastTapPond = null;
              const pond = st.ponds[hit.pondId];
              const rids = st.pondRippleIds[hit.pondId] ?? [];
              if (pond && rids.length > 0 && !pond.isApp && !pond.isDraw && !pond.isSpout && !pond.isCopy) {
                st.toggleCollapse(hit.pondId);
              }
            } else {
              lastTapPond = { id: hit.pondId, t: now };
              st.selectPond(hit.pondId);
            }
          }
        }
      }
    };

    const onWheel = (e: WheelEvent) => {
      if (isOverlayTarget(e.target)) return;
      e.preventDefault();
      setTooltip(null);
      stopAnimations();
      isGesturingRef.current = true;
      const rect = root.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const delta = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaMode === 2 ? e.deltaY * 100 : e.deltaY;
      const factor = Math.pow(2, -delta * (e.ctrlKey ? 0.01 : 0.002));
      const cur = cam.current;
      const nextZoom = clamp(cur.zoom * factor, minZoom, maxZoom);
      const ratio = nextZoom / cur.zoom;
      cam.current = {
        zoom: nextZoom,
        x: mx - (mx - cur.x) * ratio,
        y: my - (my - cur.y) * ratio,
      };
      scheduleCamera();
      if (wheelSettleTimer.current) clearTimeout(wheelSettleTimer.current);
      wheelSettleTimer.current = setTimeout(() => {
        wheelSettleTimer.current = null;
        isGesturingRef.current = false;
        syncSettledCrispness();
      }, 120);
    };

    const onContextMenu = (e: MouseEvent) => {
      if (isOverlayTarget(e.target)) return;
      const st = useLiveStore.getState();
      if (st.selectorMode) return;
      const hit = hitTest(e.clientX, e.clientY, false);
      if (hit && hit.kind === 'pond') {
        e.preventDefault();
        propsRef.current.onPondContextMenu(hit.pondId, e.clientX, e.clientY);
      }
    };

    const onPointerLeave = () => {
      setTooltip(null);
      if (localHoverPondRef.current) {
        const prev = localHoverPondRef.current;
        localHoverPondRef.current = null;
        if (useLiveStore.getState().hoveredPondId === prev) {
          useLiveStore.getState().setHoveredPond(null);
        }
        bakeWorldCanvas();
      }
    };

    const onGestureStart = (e: Event) => e.preventDefault();

    root.addEventListener('pointerdown', onPointerDown);
    window.addEventListener('pointermove', onPointerMove);
    window.addEventListener('pointerup', endPointer);
    window.addEventListener('pointercancel', endPointer);
    root.addEventListener('pointerleave', onPointerLeave);
    root.addEventListener('wheel', onWheel, { passive: false });
    root.addEventListener('contextmenu', onContextMenu);
    root.addEventListener('gesturestart', onGestureStart, { passive: false });

    return () => {
      root.removeEventListener('pointerdown', onPointerDown);
      window.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerup', endPointer);
      window.removeEventListener('pointercancel', endPointer);
      root.removeEventListener('pointerleave', onPointerLeave);
      root.removeEventListener('wheel', onWheel);
      root.removeEventListener('contextmenu', onContextMenu);
      root.removeEventListener('gesturestart', onGestureStart);
      setTooltip(null);
      stopAnimations();
      if (rafId.current != null) cancelAnimationFrame(rafId.current);
      if (wheelSettleTimer.current) clearTimeout(wheelSettleTimer.current);
    };
  }, [applyCameraNow, bakeWorldCanvas, hitTest, maxZoom, minZoom, scheduleCamera, stopAnimations, syncSettledCrispness, tooltipAt]);

  const ctrlBtn: React.CSSProperties = {
    width: 28,
    height: 28,
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    background: '#121720',
    border: 'none',
    borderBottom: '1px solid rgba(203, 213, 225, 0.12)',
    color: '#cbd5e1',
    cursor: 'pointer',
    padding: 0,
  };

  return (
    <div
      ref={rootRef}
      className="ds-canvas"
      style={{
        width: '100%',
        height: '100%',
        position: 'relative',
        overflow: 'hidden',
        background: PCB_BG,
        touchAction: 'none',
        userSelect: 'none',
      }}
    >
      <div
        ref={bgRef}
        aria-hidden="true"
        style={{
          position: 'absolute',
          inset: -GRID_GAP,
          pointerEvents: 'none',
          backgroundImage: `radial-gradient(${PCB_GRID} 0.9px, transparent 0.9px)`,
          backgroundSize: `${GRID_GAP}px ${GRID_GAP}px`,
          willChange: 'transform',
        }}
      />
      <canvas
        ref={worldCanvasRef}
        className="ds-graph-canvas"
        style={{
          position: 'absolute',
          top: 0,
          left: 0,
          transformOrigin: '0 0',
          visibility: 'hidden',
          pointerEvents: 'none',
          willChange: 'transform',
        }}
      />
      <canvas
        ref={hiResCanvasRef}
        style={{
          position: 'absolute',
          top: 0,
          left: 0,
          transformOrigin: '0 0',
          display: 'none',
          pointerEvents: 'none',
          willChange: 'transform',
        }}
      />

      <div
        ref={tooltipRef}
        role="tooltip"
        style={{
          position: 'absolute',
          display: 'none',
          zIndex: 30,
          width: 'max-content',
          maxWidth: 'min(380px, calc(100% - 12px))',
          maxHeight: 200,
          overflow: 'hidden',
          padding: '5px 8px',
          borderRadius: 6,
          border: '1px solid rgba(203, 213, 225, 0.25)',
          background: '#1c2433',
          color: '#e2e8f0',
          font: `400 11.5px/1.4 ${SANS}`,
          whiteSpace: 'pre-wrap',
          overflowWrap: 'anywhere',
          pointerEvents: 'none',
        }}
      />

      {topLeft && (
        <div data-canvas-overlay="true" style={{ position: 'absolute', top: 12, left: 12, zIndex: 20 }}>
          {topLeft}
        </div>
      )}

      {topRight && (
        <div
          data-canvas-overlay="true"
          style={{
            position: 'absolute',
            top: 12,
            ...(topLeft ? { right: 12 } : { left: 12 }),
            zIndex: 20,
          }}
        >
          {topRight}
        </div>
      )}

      <div
        data-canvas-overlay="true"
        className="ds-canvas-controls"
        style={{
          position: 'absolute',
          left: 12,
          bottom: 12,
          zIndex: 20,
          display: 'flex',
          flexDirection: 'column',
          background: '#11141c',
          border: '1px solid rgba(255, 255, 255, 0.1)',
          borderRadius: 8,
          overflow: 'hidden',
        }}
      >
        <button
          type="button"
          className="ds-ctrl-btn"
          aria-label="Zoom in"
          title="Zoom in"
          onClick={() => zoomBy(1.25)}
          style={ctrlBtn}
        >
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
            <line x1="8" y1="3.5" x2="8" y2="12.5" />
            <line x1="3.5" y1="8" x2="12.5" y2="8" />
          </svg>
        </button>
        <button
          type="button"
          className="ds-ctrl-btn"
          aria-label="Zoom out"
          title="Zoom out"
          onClick={() => zoomBy(0.8)}
          style={ctrlBtn}
        >
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
            <line x1="3.5" y1="8" x2="12.5" y2="8" />
          </svg>
        </button>
        <button
          type="button"
          className="ds-ctrl-btn"
          aria-label="Fit view"
          title="Fit view"
          onClick={() => fitView({ padding: 0.15, duration: 220 })}
          style={{ ...ctrlBtn, borderBottom: 'none' }}
        >
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
            <path d="M2.5 6V3.5a1 1 0 0 1 1-1H6" />
            <path d="M10 2.5h2.5a1 1 0 0 1 1 1V6" />
            <path d="M13.5 10v2.5a1 1 0 0 1-1 1H10" />
            <path d="M6 13.5H3.5a1 1 0 0 1-1-1V10" />
          </svg>
        </button>
      </div>
    </div>
  );
});
