import type { Node, Edge } from '@xyflow/react';
import type { PondId, RippleId, Pond, Ripple, ViewPayload } from './types';
import { computeRemote, assembleRemote } from './lineage';
import {
  computePcbLayout,
  shiftPcbRoute,
  POND_PCB_CONFIG,
  RIPPLE_PCB_CONFIG,
  type PcbEdgeInput,
  type PcbEdgeRoute,
  type PcbNodeInput,
  type PcbPin,
} from './pcb';

const MIN_RIPPLE_W = 168;
const RIPPLE_H = 50;

// Retained for backwards compatibility; node widths are derived from stable identity/name.
export function statsLineWidth(opts: {
  demandAge: string | null;
  startAge: string;
  startCount: number;
  endAge: string;
  endCount: number;
  pad: number;
}): number {
  const CH11 = 6.7;
  const CH9 = 5.5;
  const boxText = opts.demandAge != null ? `≤${opts.demandAge}` : '≤—';
  const demand = boxText.length * CH9 + 8;
  const start = `↑${opts.startAge} (${opts.startCount})`.length * CH11;
  const end = `✓${opts.endAge} (${opts.endCount})`.length * CH11;
  const total = demand + 6 + start + 6 + end + opts.pad + 4;
  return Math.ceil(total / 8) * 8;
}

function rippleWidth(r: Ripple, floor = 0): number {
  const nameW = r.name.length * 7.6 + 54;
  return Math.max(MIN_RIPPLE_W, floor, Math.ceil(nameW));
}

const EXTERNAL_H = 52;

// An external source's label: an App line's data reads as "feedback v1", anything else as written.
export function externalLabel(ext: string): string {
  const m = /^app:([a-z_][a-z0-9_]*)@(\d+)$/.exec(ext);
  return m ? `${m[1]} v${m[2]}` : ext;
}

// The App line an external source names (`app:name@major`), or null.
export function externalApp(ext: string): { name: string; major: number } | null {
  const m = /^app:([a-z_][a-z0-9_]*)@(\d+)$/.exec(ext);
  return m ? { name: m[1], major: Number(m[2]) } : null;
}

function pondDisplayName(p: Pond): string {
  if (p.isSpout) return p.name.split('#').slice(1).join('#') || p.name;
  if (p.isCopy) {
    const parts = p.name.split(':');
    if (parts.length >= 3) return `${parts.slice(2).join(':')} → ${parts[1]}`;
  }
  return p.name;
}

function pondNameWidth(name: string, extra = 0): number {
  return Math.ceil(name.length * 7.8 + 72 + extra);
}

// Horizontal (LR) Pond anatomy: top title+action bar + snug left indicator sidebar + right Ripple bay (expands right).
export const POND_LR_TITLE_H = 38;
export const POND_LR_SIDEBAR_W = 86;
export const POND_LR_COLLAPSED_H = 108;
const POND_LR_BAY_PAD_L = 22;
const POND_LR_BAY_PAD_R = 16;
const POND_LR_BAY_PAD_Y = 14;

/**
 * Compute the snug left vertical sidebar width for a Pond in LR mode.
 * Floor (86px) comfortably fits the longest status indicator with its dot (`● blocked` / `● running`)
 * without truncation or width oscillation, and widens dynamically for long version strings.
 */
export function pondSidebarWidth(version?: string | null): number {
  const verW = version ? Math.ceil((version.length + 1) * 6.4) : 0;
  return Math.max(60, verW) + 26;
}

// Vertical (TB) Pond anatomy: top info/action bar + bottom Ripple bay (expands down, no sidebar).
export const POND_TB_HEADER_H = 58;
export const POND_TB_COLLAPSED_BAY_H = 40;
const POND_TB_BAY_PAD_TOP = 22;
const POND_TB_BAY_PAD_BOT = 16;
const POND_TB_BAY_PAD_X = 18;
const MIN_POND_TB_W = 196;

export const STRIP_LINE_H = 18;
export const STRIP_PAD = 6;
export function demandStripHeight(lines: number): number {
  return lines > 0 ? lines * STRIP_LINE_H + STRIP_PAD * 2 : 0;
}
function demandStripWidth(lines: string[]): number {
  const CH11 = 6.5;
  return Math.ceil(Math.max(0, ...lines.map((l) => l.length * CH11)) + 36);
}

interface LayoutResult {
  nodes: Node[];
  edges: Edge[];
}

export interface ContentFloors {
  ripples?: Record<RippleId, number>;
  ponds?: Record<PondId, number>;
}

interface RippleBoard {
  nodes: Record<RippleId, { x: number; y: number; width: number; height: number; inPins: PcbPin[]; outPins: PcbPin[] }>;
  edges: PcbEdgeRoute[];
  /** Raw Ripple PCB content width/height (0 when collapsed or no Ripples). */
  innerWidth: number;
  innerHeight: number;
  /** Resulting outer Pond minimum width and body height. */
  width: number;
  height: number;
}

function buildRippleLayout(
  pond: Pond,
  ripples: Record<RippleId, Ripple>,
  rippleFloors?: Record<RippleId, number>,
  direction: 'LR' | 'TB' = 'LR',
  collapsed = false,
  sidebarW = POND_LR_SIDEBAR_W,
): RippleBoard {
  const allPondRipples =
    pond.isApp || pond.isDraw || pond.isSpout || pond.isCopy
      ? []
      : Object.values(ripples).filter((r) => r.pondId === pond.id);
  const vertical = direction === 'TB';

  if (allPondRipples.length === 0) {
    return vertical
      ? { nodes: {}, edges: [], innerWidth: 0, innerHeight: 0, width: MIN_POND_TB_W, height: POND_TB_HEADER_H + 4 }
      : { nodes: {}, edges: [], innerWidth: 0, innerHeight: 0, width: sidebarW + 24, height: POND_LR_COLLAPSED_H };
  }

  if (collapsed) {
    if (vertical) {
      const dotRows = Math.max(1, Math.ceil(Math.min(allPondRipples.length, 24) / 10));
      const bayH = POND_TB_COLLAPSED_BAY_H + (dotRows - 1) * 16;
      return {
        nodes: {},
        edges: [],
        innerWidth: 0,
        innerHeight: 0,
        width: MIN_POND_TB_W,
        height: POND_TB_HEADER_H + bayH,
      };
    }
    // Horizontal collapsed: dots fill vertically (4 per column) then wrap right.
    const dotCols = Math.max(1, Math.ceil(Math.min(allPondRipples.length, 16) / 4));
    const bayW = Math.max(50, 22 + dotCols * 16 + 12);
    return {
      nodes: {},
      edges: [],
      innerWidth: 0,
      innerHeight: 0,
      width: sidebarW + bayW,
      height: POND_LR_COLLAPSED_H,
    };
  }

  const pcbNodes: PcbNodeInput[] = allPondRipples.map((r) => ({
    id: r.id,
    minWidth: rippleWidth(r, rippleFloors?.[r.id] ?? 0),
    minBodyHeight: RIPPLE_H,
  }));

  const pcbEdges: PcbEdgeInput[] = [];
  for (const r of allPondRipples) {
    for (const pid of r.parents) {
      if (ripples[pid]?.pondId === pond.id) {
        pcbEdges.push({ id: `re-${pid}-${r.id}`, source: pid, target: r.id });
      }
    }
  }

  const board = computePcbLayout(pcbNodes, pcbEdges, { ...RIPPLE_PCB_CONFIG, direction });

  const nodes: RippleBoard['nodes'] = {};
  for (const r of allPondRipples) {
    const nl = board.nodes[r.id];
    if (nl) {
      nodes[r.id] = {
        x: nl.x,
        y: nl.y,
        width: nl.width,
        height: nl.height,
        inPins: nl.inPins,
        outPins: nl.outPins,
      };
    }
  }

  if (vertical) {
    return {
      nodes,
      edges: Object.values(board.edges),
      innerWidth: board.width,
      innerHeight: board.height,
      width: Math.max(MIN_POND_TB_W, board.width + POND_TB_BAY_PAD_X * 2),
      height: POND_TB_HEADER_H + board.height + POND_TB_BAY_PAD_TOP + POND_TB_BAY_PAD_BOT,
    };
  }

  return {
    nodes,
    edges: Object.values(board.edges),
    innerWidth: board.width,
    innerHeight: board.height,
    width: sidebarW + board.width + POND_LR_BAY_PAD_L + POND_LR_BAY_PAD_R,
    height: Math.max(POND_LR_COLLAPSED_H, POND_LR_TITLE_H + board.height + POND_LR_BAY_PAD_Y * 2),
  };
}

export function computeLayout(
  ponds: Record<PondId, Pond>,
  ripples: Record<RippleId, Ripple>,
  demand: Record<PondId, string[]>,
  floors?: ContentFloors,
  direction: 'LR' | 'TB' = 'LR',
  lineage: ViewPayload | null = null,
  selfId: string | null = null,
  collapsed: Set<PondId> = new Set(),
  visiblePondIds?: Set<PondId>,
  versions?: Record<PondId, string>,
): LayoutResult {
  const pondList = visiblePondIds
    ? Object.values(ponds).filter((p) => visiblePondIds.has(p.id))
    : Object.values(ponds);
  const visibleMap: Record<PondId, Pond> = {};
  for (const p of pondList) visibleMap[p.id] = p;
  const vertical = direction === 'TB';

  // Upstream-lineage boxes join the pond-level PCB pass when their connected Draw is visible.
  const remoteAll = computeRemote(lineage, selfId, direction);
  const visibleDuctEdges = visiblePondIds
    ? remoteAll.ductEdges.filter((de) => {
        const localEndpoint = de.dagreSource.startsWith('cat:') ? de.dagreTarget : de.dagreSource;
        return !localEndpoint.startsWith('cat:') ? visiblePondIds.has(localEndpoint) : true;
      })
    : remoteAll.ductEdges;
  const visibleBoxIds = visiblePondIds
    ? new Set(
        visibleDuctEdges
          .flatMap((de) => [de.dagreSource, de.dagreTarget])
          .filter((id) => id.startsWith('cat:'))
          .map((id) => id.slice(4)),
      )
    : null;
  const remote = {
    boxes: visibleBoxIds ? remoteAll.boxes.filter((b) => visibleBoxIds.has(b.id)) : remoteAll.boxes,
    ductEdges: visibleDuctEdges,
  };

  // Step 1: compute internal Ripple PCB layout for every expanded Pond.
  const rippleBoards: Record<PondId, RippleBoard> = {};
  const sidebarWidths: Record<PondId, number> = {};
  const pcbNodes: PcbNodeInput[] = [];
  const pcbNodeSet = new Set<string>();

  for (const pond of pondList) {
    const sw = pondSidebarWidth(pond.isSpout ? null : versions?.[pond.id]);
    sidebarWidths[pond.id] = sw;
    const board = buildRippleLayout(pond, ripples, floors?.ripples, direction, collapsed.has(pond.id), sw);
    const badgeExtra = pond.isDraw || pond.isSpout || pond.isCopy || pond.isApp ? 46 : 0;
    const lines = demand[pond.id] ?? [];
    const minW = Math.max(
      board.width,
      pondNameWidth(pondDisplayName(pond), badgeExtra),
      floors?.ponds?.[pond.id] ?? 0,
      lines.length ? demandStripWidth(lines) : 0,
    );
    const footerH = demandStripHeight(lines.length);
    rippleBoards[pond.id] = board;
    pcbNodes.push({
      id: pond.id,
      minWidth: minW,
      minBodyHeight: board.height,
      footerHeight: footerH,
    });
    pcbNodeSet.add(pond.id);
  }

  // Declared external sources ([pond] external).
  const externals = new Map<string, PondId[]>();
  for (const pond of pondList) {
    for (const ext of pond.external ?? []) {
      externals.set(ext, [...(externals.get(ext) ?? []), pond.id]);
    }
  }
  const extSize = (ext: string) => ({
    width: Math.max(168, Math.ceil(externalLabel(ext).length * 7.6 + 64)),
    height: EXTERNAL_H,
  });

  for (const [ext] of externals) {
    const sz = extSize(ext);
    const id = `ext:${ext}`;
    pcbNodes.push({ id, minWidth: sz.width, minBodyHeight: sz.height });
    pcbNodeSet.add(id);
  }

  for (const box of remote.boxes) {
    const id = `cat:${box.id}`;
    pcbNodes.push({ id, minWidth: box.w, minBodyHeight: box.h });
    pcbNodeSet.add(id);
  }

  // Step 2: collect all top-level edges and run the PCB circuit-board layout engine.
  const pcbEdges: PcbEdgeInput[] = [];
  const edgeKinds: Record<string, 'pond' | 'external' | 'duct'> = {};

  for (const pond of pondList) {
    for (const sourceId of pond.sources) {
      if (visibleMap[sourceId]) {
        const id = `pe-${sourceId}-${pond.id}`;
        pcbEdges.push({ id, source: sourceId, target: pond.id });
        edgeKinds[id] = 'pond';
      }
    }
  }
  for (const [ext, sinks] of externals) {
    const extId = `ext:${ext}`;
    for (const sink of sinks) {
      const id = `xe-${ext}-${sink}`;
      pcbEdges.push({ id, source: extId, target: sink });
      edgeKinds[id] = 'external';
    }
  }
  for (const de of remote.ductEdges) {
    if (pcbNodeSet.has(de.dagreSource) && pcbNodeSet.has(de.dagreTarget)) {
      pcbEdges.push({ id: de.id, source: de.dagreSource, target: de.dagreTarget });
      edgeKinds[de.id] = 'duct';
    }
  }

  const pcb = computePcbLayout(pcbNodes, pcbEdges, { ...POND_PCB_CONFIG, direction });

  // Step 3: assemble React Flow nodes and PCB trace edges.
  const nodes: Node[] = [];
  const edges: Edge[] = [];

  for (const pond of pondList) {
    const nl = pcb.nodes[pond.id];
    if (!nl) continue;
    const board = rippleBoards[pond.id];
    const hasExpandedRipples = Object.keys(board.nodes).length > 0;

    const sw = sidebarWidths[pond.id] ?? POND_LR_SIDEBAR_W;

    nodes.push({
      id: pond.id,
      type: 'pond',
      position: { x: nl.x, y: nl.y },
      data: {
        pondId: pond.id,
        vertical,
        demandLines: demand[pond.id] ?? [],
        bodyHeight: nl.bodyHeight,
        sidebarWidth: sw,
        inPins: nl.inPins,
        outPins: nl.outPins,
      },
      style: { width: nl.width, height: nl.height },
    });

    if (hasExpandedRipples) {
      // LR: internal Ripples sit in the right bay (to the right of the snug left sidebar, below the title bar).
      // TB: internal Ripples sit in the bottom bay (below the top info bar).
      const offX = vertical
        ? Math.max(POND_TB_BAY_PAD_X, (nl.width - board.innerWidth) / 2)
        : sw + POND_LR_BAY_PAD_L + Math.max(0, (nl.width - board.width) / 2);
      const offY = vertical
        ? POND_TB_HEADER_H + POND_TB_BAY_PAD_TOP + Math.max(0, (nl.bodyHeight - board.height) / 2)
        : POND_LR_TITLE_H + Math.max(POND_LR_BAY_PAD_Y, (nl.bodyHeight - POND_LR_TITLE_H - board.innerHeight) / 2);

      for (const [rid, rn] of Object.entries(board.nodes)) {
        nodes.push({
          id: rid,
          type: 'ripple',
          parentId: pond.id,
          position: { x: rn.x + offX, y: rn.y + offY },
          data: {
            rippleId: rid,
            vertical,
            inPins: rn.inPins,
            outPins: rn.outPins,
          },
          extent: 'parent',
          draggable: false,
          style: { width: rn.width, height: rn.height },
        });
      }

      for (const re of board.edges) {
        const shifted = shiftPcbRoute(re, nl.x + offX, nl.y + offY);
        edges.push({
          id: re.id,
          source: re.source,
          sourceHandle: re.sourceHandle,
          target: re.target,
          targetHandle: re.targetHandle,
          type: 'rippleEdge',
          zIndex: re.underpassCount > 0 ? 1 : 2,
          data: {
            sourceRippleId: re.source,
            sinkRippleId: re.target,
            pondId: pond.id,
            route: shifted,
            vertical,
          },
        });
      }
    }
  }

  for (const [ext] of externals) {
    const extId = `ext:${ext}`;
    const nl = pcb.nodes[extId];
    if (!nl) continue;
    nodes.push({
      id: extId,
      type: 'external',
      position: { x: nl.x, y: nl.y },
      data: { external: ext, vertical, outPins: nl.outPins },
      style: { width: nl.width, height: nl.height },
      draggable: false,
    });
  }

  for (const er of Object.values(pcb.edges)) {
    const kind = edgeKinds[er.id];
    if (kind === 'pond') {
      edges.push({
        id: er.id,
        source: er.source,
        sourceHandle: er.sourceHandle,
        target: er.target,
        targetHandle: er.targetHandle,
        type: 'pondEdge',
        zIndex: er.underpassCount > 0 ? 1 : 2,
        data: {
          sourcePondId: er.source,
          sinkPondId: er.target,
          route: er,
          vertical,
        },
      });
    } else if (kind === 'external') {
      edges.push({
        id: er.id,
        source: er.source,
        sourceHandle: er.sourceHandle,
        target: er.target,
        targetHandle: er.targetHandle,
        type: 'externalEdge',
        zIndex: er.underpassCount > 0 ? 1 : 2,
        data: {
          sinkPondId: er.target,
          route: er,
          vertical,
        },
      });
    }
  }

  const boxPos: Record<string, { x: number; y: number }> = {};
  for (const box of remote.boxes) {
    const nl = pcb.nodes[`cat:${box.id}`];
    if (nl) boxPos[box.id] = { x: nl.x, y: nl.y };
  }
  const remoteRF = assembleRemote(remote.boxes, remote.ductEdges, boxPos, vertical);

  return { nodes: [...nodes, ...remoteRF.nodes], edges: [...edges, ...remoteRF.edges] };
}
