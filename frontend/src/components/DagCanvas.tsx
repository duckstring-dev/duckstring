'use client';

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useLiveStore, demandLines } from '@/lib/store';
import { computeLayout } from '@/lib/layout';
import { computeLineageHighlight, computePipelines } from '@/lib/pipelines';
import { useIsMobile } from '@/lib/useIsMobile';
import {
  CanvasGraph,
  PCB_BG,
  type CanvasGraphHandle,
  type CanvasNodeBox,
  type CanvasRawEdge,
} from './CanvasGraph';
import { TopBar } from './OptionsMenu';
import { CanvasToolbar } from './CanvasToolbar';
import { PondContextMenu, type ContextMenuState } from './PondContextMenu';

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
  const graphRef = useRef<CanvasGraphHandle>(null);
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

  // Resolve parent-relative child positions to absolute world coordinates once per layout.
  const absNodes = useMemo<CanvasNodeBox[]>(() => {
    const byId = new Map(nodes.map((n) => [n.id, n]));
    return nodes.map((n) => {
      let x = n.position.x;
      let y = n.position.y;
      if (n.parentId) {
        const parent = byId.get(n.parentId);
        if (parent) {
          x += parent.position.x;
          y += parent.position.y;
        }
      }
      return {
        id: n.id,
        type: n.type ?? 'pond',
        x,
        y,
        width: Number(n.style?.width ?? 0),
        height: Number(n.style?.height ?? 0),
        data: (n.data ?? {}) as Record<string, unknown>,
      };
    });
  }, [nodes]);

  // Lineage highlighting: mouse hover previews any Pond's lineage; otherwise the selected Pond
  // stays illuminated (which keeps touch/mobile selection and direct Pond-to-Pond switching identical).
  const highlight = useMemo(
    () => computeLineageHighlight(hoveredPondId ?? selectedPondId, ponds),
    [hoveredPondId, selectedPondId, ponds],
  );

  const onPondContextMenu = useCallback((pondId: string, x: number, y: number) => {
    setCtxMenu({ pondId, x, y });
  }, []);

  const onPaneClick = useCallback(() => {
    setCtxMenu(null);
    clearSelection();
  }, [clearSelection]);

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
    const t = setTimeout(
      () => graphRef.current?.fitView({ nodeIds: [id], duration: 320, padding: 0.18, maxZoom: 1.1 }),
      120,
    );
    return () => clearTimeout(t);
  }, [isMobile, selectedPondId, selectedRippleId]);

  // Smoothly focus a node requested by Quick-find, status jump pills, or Sidebar Source links.
  useEffect(() => {
    if (!focusRequest) return;
    const t = setTimeout(
      () => graphRef.current?.fitView({ nodeIds: [focusRequest.nodeId], duration: 320, padding: 0.4, maxZoom: 1.15 }),
      80,
    );
    return () => clearTimeout(t);
  }, [focusRequest]);

  // Re-frame when orientation actually flips (not on initial mount).
  const prevMobile = useRef(isMobile);
  useEffect(() => {
    if (prevMobile.current === isMobile) return;
    prevMobile.current = isMobile;
    const t = setTimeout(() => graphRef.current?.fitView({ padding: 0.14 }), 60);
    return () => clearTimeout(t);
  }, [isMobile]);

  // Re-frame immediately when the set of visible Ponds or selected Pipeline changes (including initial load).
  const visibleKey = useMemo(
    () => `${selectedPipelineId ?? 'all'}|${Object.keys(ponds).sort().join(',')}`,
    [ponds, selectedPipelineId],
  );
  const framedOnce = useRef(false);
  useLayoutEffect(() => {
    if (Object.keys(ponds).length === 0) return;
    const dur = framedOnce.current ? 320 : 0;
    framedOnce.current = true;
    graphRef.current?.fitView({ padding: 0.15, duration: dur });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visibleKey]);

  return (
    <div style={{ width: '100%', height: '100%', background: PCB_BG, position: 'relative' }}>
      <CanvasGraph
        ref={graphRef}
        nodes={absNodes}
        edges={edges as CanvasRawEdge[]}
        vertical={isMobile}
        highlight={highlight}
        onPaneClick={onPaneClick}
        onPondContextMenu={onPondContextMenu}
        minZoom={0.15}
        maxZoom={2}
        topLeft={!isMobile ? <TopBar /> : undefined}
        topRight={<CanvasToolbar mobile={isMobile} />}
      />

      <PondContextMenu menu={ctxMenu} onClose={() => setCtxMenu(null)} />
    </div>
  );
}
