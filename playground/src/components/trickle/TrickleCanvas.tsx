'use client';

import { useEffect, useMemo, useRef } from 'react';
import {
  ReactFlow,
  Background,
  BaseEdge,
  Controls,
  EdgeLabelRenderer,
  Panel,
  getSmoothStepPath,
  useReactFlow,
  type Edge,
  type EdgeProps,
  type EdgeTypes,
  type Node,
  type NodeTypes,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { THEME_BRAND } from '@/lib/store';
import { changeRows, useTrickleStore, type PondKey } from '@/lib/trickle/store';
import { useTrickleTour } from '@/lib/trickle/tour';
import { useIsMobile } from '@/lib/useIsMobile';
import { TrickleControls } from './TrickleControls';
import { NODE_WIDTH, TrickleNode, nodeHeight } from './TrickleNode';
import { MONO } from './theme';

// The pipeline as a graph: orders and catalog feed priced, which feeds revenue. An edge animates while the
// change it carries flows, labelled with how many rows that change is.

const nodeTypes: NodeTypes = { pond: TrickleNode };

function ChangeEdge({ id, sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, data }: EdgeProps) {
  const from = (data as { from: PondKey; activeIn: string }).from;
  const activeIn = (data as { activeIn: string }).activeIn;
  const active = useTrickleStore((s) => s.phase === activeIn);
  const rows = useTrickleStore((s) => (s.result && !s.result.bootstrap ? changeRows(s.result[from]) : null));
  const full = useTrickleStore((s) => (s.result?.bootstrap ? s.result[from].size : null));
  const [path, lx, ly] = getSmoothStepPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, borderRadius: 12 });
  const label = full !== null ? `all ${full.toLocaleString()} rows` : rows !== null ? `Δ ${rows} rows` : null;
  return (
    <>
      <BaseEdge
        id={id}
        path={path}
        interactionWidth={0}
        style={{
          stroke: active ? THEME_BRAND : '#4a4a55',
          strokeWidth: active ? 3 : 2,
          strokeDasharray: active ? '6 6' : undefined,
          animation: active ? 'ds-flow 0.6s linear infinite' : undefined,
        }}
      />
      {active && label && (
        <EdgeLabelRenderer>
          <div
            data-testid={`edge-${from}`}
            style={{
              position: 'absolute',
              transform: `translate(-50%, -50%) translate(${lx}px, ${ly}px)`,
              background: '#0f0f14',
              border: `1px solid ${THEME_BRAND}`,
              color: THEME_BRAND,
              fontFamily: MONO,
              fontSize: 11,
              padding: '2px 7px',
              borderRadius: 999,
              whiteSpace: 'nowrap',
              pointerEvents: 'none',
            }}
          >
            {label}
          </div>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

const edgeTypes: EdgeTypes = { change: ChangeEdge };

const EDGES: Edge[] = [
  { id: 'orders-priced', source: 'orders', target: 'priced', type: 'change', data: { from: 'orders', activeIn: 'join' } },
  { id: 'catalog-priced', source: 'catalog', target: 'priced', type: 'change', data: { from: 'catalog', activeIn: 'join' } },
  { id: 'priced-revenue', source: 'priced', target: 'revenue', type: 'change', data: { from: 'priced', activeIn: 'aggregate' } },
];

// Positions from the tables' current sizes, so a growing table never runs into the next node.
function layout(rows: Record<PondKey, number>, vertical: boolean): Node[] {
  const h = (k: PondKey) => nodeHeight(rows[k]);
  const gap = 70;
  const pos: Record<PondKey, { x: number; y: number }> = vertical
    ? {
        catalog: { x: 0, y: 0 },
        orders: { x: NODE_WIDTH + 30, y: 0 },
        priced: { x: (NODE_WIDTH + 30) / 2, y: Math.max(h('catalog'), h('orders')) + gap },
        revenue: { x: (NODE_WIDTH + 30) / 2, y: Math.max(h('catalog'), h('orders')) + gap + h('priced') + gap },
      }
    : {
        catalog: { x: 0, y: 0 },
        orders: { x: 0, y: h('catalog') + 40 },
        priced: { x: NODE_WIDTH + 110, y: (h('catalog') + 40) / 2 },
        // Level with priced: the side handles sit at a fixed height, so the edge between them is straight.
        revenue: { x: 2 * (NODE_WIDTH + 110), y: (h('catalog') + 40) / 2 },
      };
  return (Object.keys(pos) as PondKey[]).map((k) => ({
    id: k,
    type: 'pond',
    position: pos[k],
    data: { pond: k, vertical },
    draggable: false,
    selectable: false,
  }));
}

export function TrickleCanvas() {
  const isMobile = useIsMobile();
  const { fitView } = useReactFlow();
  const sizes = useTrickleStore((s) => {
    const r = s.result;
    const rows = (k: PondKey) => r?.[k].ids.length ?? 0;
    return `${rows('orders')},${rows('catalog')},${rows('priced')},${rows('revenue')}`;
  });
  const nodes = useMemo(() => {
    const [orders, catalog, priced, revenue] = sizes.split(',').map(Number);
    return layout({ orders: Math.max(orders, 900), catalog: Math.max(catalog, 120), priced: Math.max(priced, 900), revenue: Math.max(revenue, 120) }, isMobile);
  }, [sizes, isMobile]);

  // Frame the graph in the canvas the tour card leaves free, and again when the orientation flips (the
  // fitView prop only applies at the first render). The top keeps clear of the play controls and phase label.
  const inset = useTrickleTour((t) => t.inset);
  const touring = useTrickleTour((t) => t.open);
  const fitSizes = touring ? sizes : ''; // re-frame as the tables grow, only while the tour drives the view
  const wrap = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // The padding leaves room for the play controls at the top and the tour card, but never more than 60% of the
    // canvas: if the card covers more than that (a short phone screen, the sheet open), it overlaps the graph a
    // little rather than leaving fitView no room, which zooms right out and loses the graph.
    const fit = (duration: number) => {
      const h = wrap.current?.clientHeight ?? 0;
      if (h < 50) return; // not laid out yet
      const top = inset.top + 96;
      const room = h * 0.6;
      const bottom = Math.max(16, Math.min(inset.bottom + 16, room - top));
      fitView({ padding: { top: `${Math.min(top, room)}px`, bottom: `${bottom}px`, left: '5%', right: '5%' }, duration });
    };
    let t = setTimeout(() => fit(300), 80);
    // And when the canvas itself changes size: the phone's bottom sheet opening, a rotation.
    let size = '';
    const ro = new ResizeObserver(([e]) => {
      const next = `${Math.round(e.contentRect.width)}x${Math.round(e.contentRect.height)}`;
      if (size && next !== size) {
        clearTimeout(t);
        t = setTimeout(() => fit(200), 120);
      }
      size = next;
    });
    if (wrap.current) ro.observe(wrap.current);
    return () => {
      clearTimeout(t);
      ro.disconnect();
    };
    // While the tour runs, the tables' sizes too: a run grows them, which moves the lower nodes down. Otherwise the
    // viewer's own panning is left alone.
  }, [isMobile, fitView, inset.top, inset.bottom, fitSizes]);

  return (
    <div id="trickle-canvas" ref={wrap} style={{ width: '100%', height: '100%', background: '#0a0a0c' }}>
      <ReactFlow
        nodes={nodes}
        edges={EDGES}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        nodesDraggable={false}
        nodesConnectable={false}
        elementsSelectable={false}
        fitView
        fitViewOptions={{ padding: 0.12 }}
        minZoom={0.2}
        maxZoom={3}
        proOptions={{ hideAttribution: true }}
        style={{ background: '#0a0a0c' }}
      >
        <Background color="#23232c" gap={24} size={1} />
        <Panel position="top-left">
          <TrickleControls />
        </Panel>
        <Controls showInteractive={false} style={{ display: isMobile ? 'none' : undefined, background: '#111114', border: '1px solid rgba(255, 255, 255, 0.1)', borderRadius: 8, overflow: 'hidden' }} />
      </ReactFlow>
    </div>
  );
}
