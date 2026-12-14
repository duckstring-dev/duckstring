'use client';

import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ReactFlow,
  Background,
  Controls,
  Panel,
  useReactFlow,
  useUpdateNodeInternals,
  type NodeTypes,
  type EdgeTypes,
  type EdgeProps,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';

import { useLiveStore, consumeEdgeColor, demandLines, THEME_BRAND, THEME_DEMAND } from '@/lib/store';
import { computeLayout } from '@/lib/layout';
import { computeLineageHighlight, computePipelines } from '@/lib/pipelines';
import { pointsToSvgPath, type PcbEdgeRoute } from '@/lib/pcb';
import { useIsMobile } from '@/lib/useIsMobile';
import { PondNode } from './PondNode';
import { ExternalNode } from './ExternalNode';
import { RippleNode } from './RippleNode';
import { CatchmentGroupNode } from './CatchmentGroupNode';
import { RemotePondNode } from './RemotePondNode';
import { TopBar } from './OptionsMenu';
import { CanvasToolbar } from './CanvasToolbar';
import { CanvasContext, useCanvasContext } from './CanvasContext';
import { PondContextMenu, type ContextMenuState } from './PondContextMenu';

// ─── PCB circuit-board traces (octilinear bus tracks + via underpasses) ──────

const PCB_BG = '#07090c';
const PCB_TRACE_IDLE = '#5a7186';
const PCB_TRACE_UNDER_IDLE = '#2b3846';
const PCB_TRACE_UNDER_BRAND = '#0d5e70';
const PCB_TRACE_UNDER_DEMAND = '#4d6b1d';

const PcbTrace = memo(function PcbTrace({
  route,
  sourceX,
  sourceY,
  targetX,
  targetY,
  stroke,
  underStroke,
  strokeWidth,
  opacity,
  dimmed,
  dashed,
  animated,
  viaRadius = 3.8,
}: {
  route?: PcbEdgeRoute;
  sourceX: number;
  sourceY: number;
  targetX: number;
  targetY: number;
  stroke: string;
  underStroke: string;
  strokeWidth: number;
  opacity: number;
  dimmed: boolean;
  dashed?: string;
  animated?: boolean;
  viaRadius?: number;
}) {
  if (!route) {
    return (
      <path
        d={`M ${sourceX} ${sourceY} L ${targetX} ${targetY}`}
        fill="none"
        stroke={stroke}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
        opacity={opacity}
      />
    );
  }

  const transition = 'opacity 140ms ease, stroke 140ms ease';

  return (
    <g style={{ pointerEvents: 'none' }}>
      {/* Dimmed bottom-copper underpass segments */}
      {route.underSegments.map((pts, i) => (
        <path
          key={`u-${i}`}
          d={pointsToSvgPath(pts)}
          fill="none"
          stroke={underStroke}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeDasharray="4 3"
          opacity={dimmed ? Math.min(opacity, 0.14) : 0.72}
          style={{ transition }}
        />
      ))}

      {/* Subtle solder-mask knockout behind top-copper traces for clean bridge depth */}
      {!dimmed &&
        route.topSegments.map((pts, i) => (
          <path
            key={`m-${i}`}
            d={pointsToSvgPath(pts)}
            fill="none"
            stroke={PCB_BG}
            strokeWidth={strokeWidth + 4}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        ))}

      {/* Top-copper trace segments */}
      {route.topSegments.map((pts, i) => (
        <path
          key={`t-${i}`}
          d={pointsToSvgPath(pts)}
          fill="none"
          stroke={stroke}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeDasharray={dashed}
          opacity={opacity}
          style={{
            animation: animated ? 'ds-edge-flow 0.7s linear infinite' : undefined,
            transition,
          }}
        />
      ))}

      {/* Annular copper via rings where trace switches layers */}
      {route.vias.map((vp, i) => (
        <g key={`v-${i}`} opacity={opacity} style={{ transition }}>
          <circle cx={vp.x} cy={vp.y} r={viaRadius} fill={PCB_BG} stroke={stroke} strokeWidth={1.35} />
          <circle cx={vp.x} cy={vp.y} r={viaRadius * 0.36} fill={PCB_BG} stroke={underStroke} strokeWidth={0.85} />
        </g>
      ))}
    </g>
  );
});

const RippleEdge = memo(function RippleEdge({ sourceX, sourceY, targetX, targetY, data }: EdgeProps) {
  const { sourceRippleId, sinkRippleId, pondId, route } = data as {
    sourceRippleId: string;
    sinkRippleId: string;
    pondId?: string;
    route?: PcbEdgeRoute;
  };
  const parentEndF = useLiveStore((s) => s.rippleViews[sourceRippleId]?.endF ?? 0);
  const childStartF = useLiveStore((s) => s.rippleViews[sinkRippleId]?.startF ?? 0);
  const childDemandF = useLiveStore((s) => s.rippleViews[sinkRippleId]?.demandF ?? null);
  const childRunning = useLiveStore((s) => s.rippleViews[sinkRippleId]?.status === 'running');
  const { highlight } = useCanvasContext();

  const demandColor = consumeEdgeColor(parentEndF, childStartF, childDemandF);
  const isDemand = demandColor === THEME_DEMAND;
  const stroke = isDemand ? THEME_DEMAND : childRunning ? 'rgba(6, 196, 230, 0.7)' : PCB_TRACE_IDLE;
  const underStroke = isDemand ? PCB_TRACE_UNDER_DEMAND : childRunning ? PCB_TRACE_UNDER_BRAND : PCB_TRACE_UNDER_IDLE;
  const dimmed = highlight !== null && !!pondId && !highlight.nodes.has(pondId);

  return (
    <PcbTrace
      route={route}
      sourceX={sourceX}
      sourceY={sourceY}
      targetX={targetX}
      targetY={targetY}
      stroke={stroke}
      underStroke={underStroke}
      strokeWidth={isDemand ? 1.85 : 1.45}
      opacity={dimmed ? 0.18 : 1}
      dimmed={dimmed}
      dashed={childRunning && !dimmed ? '5 4' : undefined}
      animated={childRunning && !dimmed}
      viaRadius={3.3}
    />
  );
});

const PondEdge = memo(function PondEdge({ sourceX, sourceY, targetX, targetY, data }: EdgeProps) {
  const { sourcePondId, sinkPondId, route } = data as {
    sourcePondId: string;
    sinkPondId: string;
    route?: PcbEdgeRoute;
  };
  const parentEndF = useLiveStore((s) => s.pondViews[sourcePondId]?.endF ?? 0);
  const childStartF = useLiveStore((s) => s.pondViews[sinkPondId]?.startF ?? 0);
  const childDemandF = useLiveStore((s) => s.pondViews[sinkPondId]?.demandF ?? null);
  const childRunning = useLiveStore((s) => s.pondViews[sinkPondId]?.status === 'running');
  const { highlight } = useCanvasContext();

  const edgeKey = `${sourcePondId}->${sinkPondId}`;
  const isHighlighted = highlight !== null && highlight.edges.has(edgeKey);
  const isDimmed = highlight !== null && !isHighlighted;

  const demandColor = consumeEdgeColor(parentEndF, childStartF, childDemandF);
  const isDemand = demandColor === THEME_DEMAND;
  const stroke = isDemand
    ? THEME_DEMAND
    : isHighlighted
      ? THEME_BRAND
      : childRunning
        ? 'rgba(6, 196, 230, 0.65)'
        : PCB_TRACE_IDLE;
  const underStroke = isDemand
    ? PCB_TRACE_UNDER_DEMAND
    : isHighlighted || childRunning
      ? PCB_TRACE_UNDER_BRAND
      : PCB_TRACE_UNDER_IDLE;

  return (
    <PcbTrace
      route={route}
      sourceX={sourceX}
      sourceY={sourceY}
      targetX={targetX}
      targetY={targetY}
      stroke={stroke}
      underStroke={underStroke}
      strokeWidth={isDemand || isHighlighted ? 2.15 : 1.65}
      opacity={isDimmed ? 0.16 : 1}
      dimmed={isDimmed}
      dashed={childRunning && !isDimmed ? '5 4' : undefined}
      animated={childRunning && !isDimmed}
      viaRadius={4.2}
    />
  );
});

const ExternalEdge = memo(function ExternalEdge({ sourceX, sourceY, targetX, targetY, data }: EdgeProps) {
  const { sinkPondId, route } = data as {
    sinkPondId: string;
    route?: PcbEdgeRoute;
  };
  const { highlight } = useCanvasContext();
  const isDimmed = highlight !== null && !highlight.nodes.has(sinkPondId);
  return (
    <PcbTrace
      route={route}
      sourceX={sourceX}
      sourceY={sourceY}
      targetX={targetX}
      targetY={targetY}
      stroke="#526478"
      underStroke={PCB_TRACE_UNDER_IDLE}
      strokeWidth={1.5}
      opacity={isDimmed ? 0.16 : 0.85}
      dimmed={isDimmed}
      dashed="3 4"
      viaRadius={3.4}
    />
  );
});

const nodeTypes: NodeTypes = {
  pond: PondNode as NodeTypes[string],
  ripple: RippleNode as NodeTypes[string],
  catchmentGroup: CatchmentGroupNode as NodeTypes[string],
  remotePond: RemotePondNode as NodeTypes[string],
  external: ExternalNode as NodeTypes[string],
};

const edgeTypes: EdgeTypes = {
  rippleEdge: RippleEdge as EdgeTypes[string],
  pondEdge: PondEdge as EdgeTypes[string],
  externalEdge: ExternalEdge as EdgeTypes[string],
};

// ─── Main canvas ─────────────────────────────────────────────────────────────

export function DagCanvas() {
  const ponds = useLiveStore((s) => s.ponds);
  const pondInfo = useLiveStore((s) => s.pondInfo);
  const ripples = useLiveStore((s) => s.ripples);
  const refreshes = useLiveStore((s) => s.refreshes);
  const taps = useLiveStore((s) => s.taps);
  const collapsedPonds = useLiveStore((s) => s.collapsedPonds);
  const lineage = useLiveStore((s) => s.lineage);
  const selfId = useLiveStore((s) => s.catchment?.id ?? null);
  const selectedPipelineId = useLiveStore((s) => s.selectedPipelineId);
  const selectedPondId = useLiveStore((s) => s.selectedPondId);
  const selectedRippleId = useLiveStore((s) => s.selectedRippleId);
  const hoveredPondId = useLiveStore((s) => s.hoveredPondId);
  const focusRequest = useLiveStore((s) => s.focusRequest);
  const clearSelection = useLiveStore((s) => s.clearSelection);
  const toggleCollapse = useLiveStore((s) => s.toggleCollapse);
  const pondRippleIds = useLiveStore((s) => s.pondRippleIds);

  const [ctxMenu, setCtxMenu] = useState<ContextMenuState | null>(null);
  const { fitView } = useReactFlow();
  const updateNodeInternals = useUpdateNodeInternals();
  const isMobile = useIsMobile();

  // Compute disconnected pipeline subgraphs once when `ponds` topology changes.
  const pipelines = useMemo(() => computePipelines(ponds), [ponds]);
  const visiblePondIds = useMemo(() => {
    if (!selectedPipelineId) return undefined;
    const match = pipelines.find((p) => p.id === selectedPipelineId);
    return match ? new Set(match.pondIds) : undefined;
  }, [pipelines, selectedPipelineId]);

  // Demand strip labels per Pond (only recomputes when refreshes/taps refs change).
  const demand = useMemo(() => {
    const out: Record<string, string[]> = {};
    for (const id of new Set([...Object.keys(refreshes), ...Object.keys(taps)])) {
      out[id] = demandLines(refreshes[id], taps[id]);
    }
    return out;
  }, [refreshes, taps]);

  const collapsedKey = useMemo(
    () => Object.keys(collapsedPonds).filter((id) => collapsedPonds[id]).sort().join(','),
    [collapsedPonds],
  );

  const lineageKey = useMemo(() => {
    if (!lineage) return '';
    return (
      lineage.catchments.map((c) => `${c.id}:${c.reachable}:${c.ponds.map((p) => p.id).join('+')}`).join('|') +
      '#' +
      lineage.duct_edges.map((e) => `${e.from.catchment}.${e.from.pond}>${e.to.catchment}.${e.to.pond}`).join(',')
    );
  }, [lineage]);

  // Stable version string key per Pond so sidebar widths widen for long version strings without jittering on status ticks.
  const versionsKey = useMemo(
    () =>
      Object.entries(pondInfo)
        .map(([id, info]) => `${id}:${info.version}`)
        .sort()
        .join('|'),
    [pondInfo],
  );
  const pondVersions = useMemo(() => {
    const out: Record<string, string> = {};
    for (const [id, info] of Object.entries(pondInfo)) out[id] = info.version;
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [versionsKey]);

  // Layout runs ONLY when topology, versions, collapse state, demand strips, orientation, or pipeline filter changes.
  const { nodes, edges } = useMemo(() => {
    const collapsed = new Set(collapsedKey ? collapsedKey.split(',') : []);
    return computeLayout(
      ponds,
      ripples,
      demand,
      undefined,
      isMobile ? 'TB' : 'LR',
      lineage,
      selfId,
      collapsed,
      visiblePondIds,
      pondVersions,
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ponds, ripples, demand, isMobile, lineageKey, selfId, collapsedKey, visiblePondIds, pondVersions]);

  // Lineage highlighting: mouse hover previews any Pond's lineage; otherwise the selected Pond
  // stays illuminated (which keeps touch/mobile selection and direct Pond-to-Pond switching identical).
  const highlight = useMemo(
    () => computeLineageHighlight(hoveredPondId ?? selectedPondId, ponds),
    [hoveredPondId, selectedPondId, ponds],
  );

  const onPondContextMenu = useCallback((pondId: string, x: number, y: number) => {
    setCtxMenu({ pondId, x, y });
  }, []);

  const canvasCtx = useMemo(() => ({ highlight, onPondContextMenu }), [highlight, onPondContextMenu]);

  // Keyboard shortcut: `E` toggles expand/collapse on the selected Pond.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (e.key.toLowerCase() === 'e' && !e.metaKey && !e.ctrlKey && !e.altKey) {
        if (selectedPondId && (pondRippleIds[selectedPondId]?.length ?? 0) > 0) {
          e.preventDefault();
          toggleCollapse(selectedPondId);
        }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selectedPondId, pondRippleIds, toggleCollapse]);

  // Mobile: tapping a node zooms to it cleanly after the bottom sheet opens.
  useEffect(() => {
    if (!isMobile) return;
    const id = selectedRippleId ?? selectedPondId;
    if (!id) return;
    const t = setTimeout(() => fitView({ nodes: [{ id }], duration: 320, padding: 0.18, maxZoom: 1.1 }), 120);
    return () => clearTimeout(t);
  }, [isMobile, selectedPondId, selectedRippleId, fitView]);

  // Smoothly focus a node requested by Quick-find, status jump pills, or Sidebar Source links.
  useEffect(() => {
    if (!focusRequest) return;
    const t = setTimeout(
      () => fitView({ nodes: [{ id: focusRequest.nodeId }], duration: 320, padding: 0.4, maxZoom: 1.15 }),
      80,
    );
    return () => clearTimeout(t);
  }, [focusRequest, fitView]);

  // Re-measure multi-pin handle positions whenever the layout graph changes.
  useEffect(() => {
    updateNodeInternals(nodes.map((n) => n.id));
  }, [nodes, updateNodeInternals]);

  // Re-frame when orientation flips.
  useEffect(() => {
    const t = setTimeout(() => fitView({ padding: 0.14 }), 100);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isMobile]);

  // Re-frame when the set of visible Ponds or selected Pipeline changes (including initial load).
  const visibleKey = useMemo(
    () => `${selectedPipelineId ?? 'all'}|${Object.keys(ponds).sort().join(',')}`,
    [ponds, selectedPipelineId],
  );
  const framedOnce = useRef(false);
  useEffect(() => {
    if (Object.keys(ponds).length === 0) return;
    const dur = framedOnce.current ? 320 : 0;
    framedOnce.current = true;
    const t = setTimeout(() => fitView({ padding: 0.15, duration: dur }), 80);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visibleKey]);

  const onNodesChange = useCallback(() => {}, []);
  const onEdgesChange = useCallback(() => {}, []);

  return (
    <CanvasContext.Provider value={canvasCtx}>
      <div style={{ width: '100%', height: '100%', background: PCB_BG, position: 'relative' }}>
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          onPaneClick={() => {
            setCtxMenu(null);
            clearSelection();
          }}
          onNodesChange={onNodesChange}
          onEdgesChange={onEdgesChange}
          nodesDraggable={false}
          nodesConnectable={false}
          zoomOnDoubleClick={false}
          onlyRenderVisibleElements
          fitView
          fitViewOptions={{ padding: 0.16 }}
          minZoom={0.15}
          maxZoom={2}
          proOptions={{ hideAttribution: true }}
          style={{ background: PCB_BG }}
        >
          <Background color="#1d2633" gap={24} size={1.1} />

          {!isMobile && (
            <Panel position="top-left">
              <TopBar />
            </Panel>
          )}

          <Panel position={isMobile ? 'top-left' : 'top-right'}>
            <CanvasToolbar mobile={isMobile} />
          </Panel>

          <Controls
            showInteractive={false}
            style={{
              background: '#111114',
              border: '1px solid rgba(255, 255, 255, 0.1)',
              borderRadius: 8,
              overflow: 'hidden',
            }}
          />
        </ReactFlow>

        <PondContextMenu menu={ctxMenu} onClose={() => setCtxMenu(null)} />
      </div>
    </CanvasContext.Provider>
  );
}
