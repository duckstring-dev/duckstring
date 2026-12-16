'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useLiveStore, parseTs, THEME_AMBER, THEME_BRAND, THEME_DANGER, THEME_BLOCKED, THEME_DEMAND, THEME_SUCCESS } from '@/lib/store';
import { useSmoothNow } from '@/lib/clock';
import { computePipelines, type PipelineGroup } from '@/lib/pipelines';
import { formatSlots, slotsWord } from '@/lib/resources';
import type { NodeView, Pond, PondId, PondInfo, PondRun } from '@/lib/types';
import { TableIcon } from './PondNode';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

function statusDotFor(ids: PondId[], pondViews: ReturnType<typeof useLiveStore.getState>['pondViews']): string | null {
  let hasBlocked = false;
  let hasRunning = false;
  let hasQueued = false;
  for (const id of ids) {
    const st = pondViews[id]?.status;
    if (st === 'failed' || st === 'killed') return THEME_DANGER;
    if (st === 'blocked') hasBlocked = true;
    else if (st === 'running') hasRunning = true;
    else if (st === 'queued') hasQueued = true;
  }
  if (hasBlocked) return THEME_BLOCKED;
  if (hasRunning) return THEME_BRAND;
  if (hasQueued) return THEME_DEMAND;
  return null;
}

export interface RunningPondItem {
  key: string; // unique per simultaneous Run: `${pondId}|${f}` (or `${pondId}` fallback)
  id: PondId;
  name: string;
  startedAt: number | null;
}

/**
 * Expand all running Ponds into one item per simultaneous in-flight Run, ordered oldest start first.
 * Never falls back to startF (upstream data freshness can be much older than wall-clock run start).
 */
export function sortRunningPonds(
  ids: PondId[],
  pondViews: Record<PondId, NodeView>,
  ponds: Record<PondId, Pond>,
  runs: PondRun[],
): RunningPondItem[] {
  const activeRunsByPond = new Map<PondId, { f: string; startedAt: number }[]>();
  for (const r of runs) {
    if (r.status !== 'running' || !r.startedAt) continue;
    const t = parseTs(r.startedAt);
    if (!t) continue;
    const list = activeRunsByPond.get(r.id) ?? [];
    list.push({ f: r.f, startedAt: t });
    activeRunsByPond.set(r.id, list);
  }

  const items: RunningPondItem[] = [];
  for (const id of ids) {
    const name = ponds[id]?.name ?? id;
    const v = pondViews[id];
    const fromStatus = v?.activeRuns && v.activeRuns.length > 0 ? v.activeRuns : null;
    const fromRuns = !fromStatus ? activeRunsByPond.get(id) ?? null : null;
    const perRun = fromStatus ?? fromRuns;
    if (perRun && perRun.length > 0) {
      for (const r of perRun) {
        items.push({ key: `${id}|${r.f}`, id, name, startedAt: r.startedAt });
      }
    } else {
      items.push({ key: id, id, name, startedAt: v?.startedAt ?? null });
    }
  }

  return items.sort((a, b) => {
    if (a.startedAt != null && b.startedAt != null && a.startedAt !== b.startedAt) {
      return a.startedAt - b.startedAt;
    }
    if (a.startedAt != null && b.startedAt == null) return -1;
    if (a.startedAt == null && b.startedAt != null) return 1;
    const byName = a.name.localeCompare(b.name);
    return byName !== 0 ? byName : a.key.localeCompare(b.key);
  });
}

function formatElapsed(ms: number): string {
  const s = Math.max(0, ms / 1000);
  if (s < 10) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.floor(s)}s`;
  const m = Math.floor(s / 60);
  const remS = Math.floor(s % 60);
  if (m < 60) return `${m}m ${String(remS).padStart(2, '0')}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, '0')}m`;
}

function shortClockMs(ms: number): string {
  const d = new Date(ms);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export interface WaitingPondItem {
  id: PondId;
  name: string;
  kind: 'memory' | 'queued';
  position: number | null;
  since: number | null;
  need: number | null;
  of: number | null;
}

/**
 * Order waiting Ponds for the full queue:
 * 1. Memory-slot-waiting Ponds first, ordered by queue position (1, 2, ...), then oldest wait time.
 * 2. Upstream/window-queued Ponds below, ordered by oldest demand freshness first, then name.
 */
export function sortWaitingPonds(
  waitingIds: PondId[],
  queuedIds: PondId[],
  pondViews: Record<PondId, NodeView>,
  pondInfo: Record<PondId, PondInfo>,
  ponds: Record<PondId, Pond>,
): WaitingPondItem[] {
  const memItems: WaitingPondItem[] = waitingIds.map((id): WaitingPondItem => {
    const m = pondInfo[id]?.memory;
    return {
      id,
      name: ponds[id]?.name ?? id,
      kind: 'memory',
      position: m?.position ?? null,
      since: m?.waitingSince ?? null,
      need: m?.need ?? null,
      of: m?.of ?? null,
    };
  }).sort((a, b) => {
    if (a.position != null && b.position != null && a.position !== b.position) return a.position - b.position;
    if (a.position != null && b.position == null) return -1;
    if (a.position == null && b.position != null) return 1;
    if (a.since != null && b.since != null && a.since !== b.since) return a.since - b.since;
    return a.name.localeCompare(b.name);
  });

  const queuedItems: WaitingPondItem[] = queuedIds.map((id): WaitingPondItem => ({
    id,
    name: ponds[id]?.name ?? id,
    kind: 'queued',
    position: null,
    since: pondViews[id]?.demandF ?? null,
    need: null,
    of: null,
  })).sort((a, b) => {
    if (a.since != null && b.since != null && a.since !== b.since) return a.since - b.since;
    if (a.since != null && b.since == null) return -1;
    if (a.since == null && b.since != null) return 1;
    return a.name.localeCompare(b.name);
  });

  return [...memItems, ...queuedItems];
}

const LINGER_DIM_MS = 1100;
const LINGER_TOTAL_MS = 1550;

interface LingeringEntry {
  item: RunningPondItem;
  outcome: 'done' | 'failed';
  frozenElapsedMs: number | null;
  finishedAt: number;
}

function RunQueueModal({
  runningIds,
  waitingIds,
  queuedIds,
  mobile,
  onJump,
  onClose,
}: {
  runningIds: PondId[];
  waitingIds: PondId[];
  queuedIds: PondId[];
  mobile: boolean;
  onJump: (id: PondId) => void;
  onClose: () => void;
}) {
  const ponds = useLiveStore((s) => s.ponds);
  const pondViews = useLiveStore((s) => s.pondViews);
  const pondInfo = useLiveStore((s) => s.pondInfo);
  const runs = useLiveStore((s) => s.runs);
  const now = useSmoothNow(true);

  const liveRunning = useMemo(
    () => sortRunningPonds(runningIds, pondViews, ponds, runs),
    [runningIds, pondViews, ponds, runs],
  );
  const waitingItems = useMemo(
    () => sortWaitingPonds(waitingIds, queuedIds, pondViews, pondInfo, ponds),
    [waitingIds, queuedIds, pondViews, pondInfo, ponds],
  );

  // Track every individual Run by its unique key (`${pondId}|${f}`), latching each key's
  // initial (startedAt, seq) so a row NEVER reorders while running or fading out.
  const [trackedRunning, setTrackedRunning] = useState<RunningPondItem[]>(liveRunning);
  const [lingering, setLingering] = useState<Record<string, LingeringEntry>>({});
  const [orderLatch, setOrderLatch] = useState<Record<string, { startedAt: number | null; seq: number }>>(() => {
    const init: Record<string, { startedAt: number | null; seq: number }> = {};
    liveRunning.forEach((item, idx) => { init[item.key] = { startedAt: item.startedAt, seq: idx }; });
    return init;
  });
  const [nextSeq, setNextSeq] = useState(liveRunning.length);

  const liveKeySig = liveRunning.map((x) => x.key).join('|');
  const trackedKeySig = trackedRunning.map((x) => x.key).join('|');
  if (liveKeySig !== trackedKeySig) {
    const liveKeys = new Set(liveRunning.map((x) => x.key));
    const exited = trackedRunning.filter((item) => !liveKeys.has(item.key));
    let nextLinger = lingering;
    let lingerChanged = false;
    let nextLatch = orderLatch;
    let latchChanged = false;
    let seq = nextSeq;

    for (const item of liveRunning) {
      if (!(item.key in nextLatch)) {
        if (!latchChanged) { nextLatch = { ...nextLatch }; latchChanged = true; }
        nextLatch[item.key] = { startedAt: item.startedAt, seq: seq++ };
      }
      if (item.key in nextLinger) {
        if (!lingerChanged) { nextLinger = { ...nextLinger }; lingerChanged = true; }
        delete nextLinger[item.key];
      }
    }
    if (exited.length > 0) {
      const tsNow = Date.now();
      if (!lingerChanged) { nextLinger = { ...nextLinger }; lingerChanged = true; }
      for (const item of exited) {
        const st = pondViews[item.id]?.status;
        const latchedStart = nextLatch[item.key]?.startedAt ?? item.startedAt;
        nextLinger[item.key] = {
          item: { ...item, startedAt: latchedStart },
          outcome: st === 'failed' || st === 'killed' ? 'failed' : 'done',
          frozenElapsedMs: latchedStart != null ? Math.max(0, tsNow - latchedStart) : null,
          finishedAt: tsNow,
        };
      }
    }
    setTrackedRunning(liveRunning);
    if (lingerChanged) setLingering(nextLinger);
    if (latchChanged) {
      setOrderLatch(nextLatch);
      setNextSeq(seq);
    }
  }

  // Prune expired lingering rows (and their latches) once fade-out completes.
  const hasExpired = Object.values(lingering).some((e) => now - e.finishedAt >= LINGER_TOTAL_MS);
  if (hasExpired) {
    const liveKeys = new Set(liveRunning.map((x) => x.key));
    const pruned: Record<string, LingeringEntry> = {};
    for (const [k, entry] of Object.entries(lingering)) {
      if (now - entry.finishedAt < LINGER_TOTAL_MS) pruned[k] = entry;
    }
    const prunedLatch: Record<string, { startedAt: number | null; seq: number }> = {};
    for (const [k, val] of Object.entries(orderLatch)) {
      if (liveKeys.has(k) || k in pruned) prunedLatch[k] = val;
    }
    setLingering(pruned);
    setOrderLatch(prunedLatch);
  }

  // Merge live running + active lingering rows using their immutable latched (startedAt, seq).
  const displayRunning = useMemo(() => {
    const liveKeys = new Set(liveRunning.map((x) => x.key));
    const combined: { item: RunningPondItem; linger: LingeringEntry | null; sortStart: number | null; seq: number }[] = [
      ...liveRunning.map((item) => {
        const l = orderLatch[item.key];
        const startedAt = l?.startedAt ?? item.startedAt;
        return { item: { ...item, startedAt }, linger: null, sortStart: startedAt, seq: l?.seq ?? Number.MAX_SAFE_INTEGER };
      }),
      ...Object.values(lingering)
        .filter((e) => !liveKeys.has(e.item.key) && now - e.finishedAt < LINGER_TOTAL_MS)
        .map((e) => {
          const l = orderLatch[e.item.key];
          const startedAt = l?.startedAt ?? e.item.startedAt;
          return { item: e.item, linger: e, sortStart: startedAt, seq: l?.seq ?? Number.MAX_SAFE_INTEGER };
        }),
    ];
    combined.sort((a, b) => {
      if (a.sortStart != null && b.sortStart != null && a.sortStart !== b.sortStart) {
        return a.sortStart - b.sortStart;
      }
      if (a.sortStart != null && b.sortStart == null) return -1;
      if (a.sortStart == null && b.sortStart != null) return 1;
      if (a.seq !== b.seq) return a.seq - b.seq;
      return a.item.name.localeCompare(b.item.name);
    });
    return combined;
  }, [liveRunning, lingering, orderLatch, now]);

  const sectionHdr: React.CSSProperties = {
    fontSize: 10,
    fontWeight: 600,
    letterSpacing: '0.07em',
    textTransform: 'uppercase',
    color: '#64748b',
    padding: '8px 10px 4px',
  };

  return createPortal(
    <div
      onClick={onClose}
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 1400,
        background: 'rgba(7, 9, 12, 0.72)',
        backdropFilter: 'blur(4px)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: 14,
        boxSizing: 'border-box',
        fontFamily: SANS,
      }}
    >
      <div
        role="dialog"
        aria-label="Running and Waiting Queue"
        onClick={(e) => e.stopPropagation()}
        style={{
          width: 'min(440px, 100%)',
          height: 'min(460px, 72dvh)',
          display: 'flex',
          flexDirection: 'column',
          background: '#0f131b',
          border: '1px solid rgba(203, 213, 225, 0.18)',
          borderRadius: 11,
          overflow: 'hidden',
          boxShadow: '0 24px 64px rgba(0, 0, 0, 0.75)',
        }}
      >
        <div style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          padding: '11px 14px',
          background: '#141a24',
          borderBottom: '1px solid rgba(203, 213, 225, 0.1)',
          flexShrink: 0,
        }}>
          <span
            className={liveRunning.length > 0 ? 'ds-pulse-dot' : undefined}
            style={{
              width: 7,
              height: 7,
              borderRadius: '50%',
              background: liveRunning.length > 0 ? THEME_BRAND : waitingItems.length > 0 ? THEME_AMBER : '#475569',
              flexShrink: 0,
            }}
          />
          <span style={{ fontSize: 13, fontWeight: 600, color: '#f8fafc' }}>
            Queue
          </span>
          <span style={{ fontFamily: MONO, fontSize: 11, color: '#94a3b8' }}>
            {liveRunning.length} running{waitingItems.length > 0 ? ` · ${waitingItems.length} waiting` : ''}
          </span>
          <button
            type="button"
            onClick={onClose}
            title="Close (Esc)"
            style={{
              marginLeft: 'auto',
              background: 'transparent',
              border: '1px solid rgba(203, 213, 225, 0.16)',
              borderRadius: 5,
              color: '#94a3b8',
              fontSize: 12,
              lineHeight: 1,
              padding: '4px 8px',
              cursor: 'pointer',
              fontFamily: SANS,
            }}
          >
            ✕
          </button>
        </div>

        <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '4px 6px 10px' }}>
          {displayRunning.length === 0 && waitingItems.length === 0 ? (
            <div style={{ height: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 12.5, color: '#64748b' }}>
              No Ponds running or waiting.
            </div>
          ) : (
            <>
              {displayRunning.length > 0 && (
                <div>
                  <div style={sectionHdr}>Running ({liveRunning.length})</div>
                  {displayRunning.map(({ item, linger }) => {
                    const info = pondInfo[item.id];
                    const mem = info?.memory;
                    const elapsed = linger
                      ? (linger.frozenElapsedMs != null ? formatElapsed(linger.frozenElapsedMs) : null)
                      : (item.startedAt != null ? formatElapsed(now - item.startedAt) : null);
                    const dotColor = linger
                      ? (linger.outcome === 'failed' ? THEME_DANGER : THEME_SUCCESS)
                      : THEME_BRAND;
                    const fading = linger != null && now - linger.finishedAt >= LINGER_DIM_MS;
                    return (
                      <button
                        key={item.key}
                        type="button"
                        className="ds-link-row"
                        onClick={() => onJump(item.id)}
                        style={{
                          width: '100%',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 10,
                          padding: fading ? '0 10px' : mobile ? '10px 10px' : '8px 10px',
                          maxHeight: fading ? 0 : 72,
                          overflow: 'hidden',
                          borderRadius: 7,
                          border: 'none',
                          background: 'transparent',
                          color: '#e2e8f0',
                          cursor: 'pointer',
                          fontFamily: SANS,
                          textAlign: 'left',
                          opacity: fading ? 0 : linger ? 0.45 : 1,
                          transition: 'opacity 360ms ease, max-height 360ms ease, padding 360ms ease, background 150ms ease',
                        }}
                      >
                        <div style={{ minWidth: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                          <span
                            className={!linger ? 'ds-pulse-dot' : undefined}
                            style={{ width: 6, height: 6, borderRadius: '50%', background: dotColor, flexShrink: 0 }}
                          />
                          <div style={{ minWidth: 0, display: 'flex', flexDirection: 'column', gap: 2 }}>
                            <span style={{ fontSize: mobile ? 14 : 12.5, fontWeight: 600, color: '#f8fafc', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {item.name}
                            </span>
                            <span style={{ fontFamily: MONO, fontSize: 10.5, color: linger ? (linger.outcome === 'failed' ? '#f87171' : '#4ade80') : '#64748b' }}>
                              {linger
                                ? (linger.outcome === 'failed' ? 'failed' : 'completed')
                                : item.startedAt != null
                                  ? `started ${shortClockMs(item.startedAt)}`
                                  : 'running'}
                              {!linger && mem && mem.slots > 0 && mem.of > 0 ? ` · ${formatSlots(mem.slots)}/${mem.of} held` : ''}
                            </span>
                          </div>
                        </div>
                        {elapsed && (
                          <span style={{
                            fontFamily: MONO,
                            fontVariantNumeric: 'tabular-nums',
                            fontSize: 11.5,
                            fontWeight: 600,
                            color: linger ? '#64748b' : '#67e8f9',
                            flexShrink: 0,
                          }}>
                            {elapsed}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              )}

              {waitingItems.length > 0 && (
                <div style={{ marginTop: displayRunning.length > 0 ? 6 : 0 }}>
                  {displayRunning.length > 0 && (
                    <div style={{ height: 1, background: 'rgba(203, 213, 225, 0.08)', margin: '4px 10px 2px' }} />
                  )}
                  <div style={sectionHdr}>Waiting ({waitingItems.length})</div>
                  {waitingItems.map((w) => {
                    const waitElapsed = w.kind === 'memory' && w.since != null ? formatElapsed(now - w.since) : null;
                    const dotColor = w.kind === 'memory' ? THEME_AMBER : THEME_DEMAND;
                    return (
                      <button
                        key={`wait:${w.id}`}
                        type="button"
                        className="ds-link-row"
                        onClick={() => onJump(w.id)}
                        style={{
                          width: '100%',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 10,
                          padding: mobile ? '10px 10px' : '8px 10px',
                          borderRadius: 7,
                          border: 'none',
                          background: 'transparent',
                          color: '#cbd5e1',
                          cursor: 'pointer',
                          fontFamily: SANS,
                          textAlign: 'left',
                        }}
                      >
                        <div style={{ minWidth: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                          <span style={{ width: 6, height: 6, borderRadius: '50%', background: dotColor, flexShrink: 0 }} />
                          <div style={{ minWidth: 0, display: 'flex', flexDirection: 'column', gap: 2 }}>
                            <span style={{ fontSize: mobile ? 14 : 12.5, fontWeight: 500, color: '#e2e8f0', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {w.name}
                            </span>
                            <span style={{ fontFamily: MONO, fontSize: 10.5, color: '#64748b' }}>
                              {w.kind === 'memory'
                                ? `${w.position != null ? `#${w.position} · ` : ''}memory${w.need != null && w.of ? ` (${formatSlots(w.need)}/${w.of} ${slotsWord(w.need)})` : ''}`
                                : 'queued · upstream'}
                            </span>
                          </div>
                        </div>
                        <span style={{
                          fontFamily: MONO,
                          fontVariantNumeric: 'tabular-nums',
                          fontSize: 11,
                          color: w.kind === 'memory' ? THEME_AMBER : '#818cf8',
                          flexShrink: 0,
                        }}>
                          {waitElapsed ?? (w.kind === 'memory' ? 'waiting' : 'queued')}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}

export function CanvasToolbar({ mobile = false }: { mobile?: boolean }) {
  const ponds = useLiveStore((s) => s.ponds);
  const ripples = useLiveStore((s) => s.ripples);
  const pondViews = useLiveStore((s) => s.pondViews);
  const selectedPipelineId = useLiveStore((s) => s.selectedPipelineId);
  const setSelectedPipeline = useLiveStore((s) => s.setSelectedPipeline);
  const jumpToPond = useLiveStore((s) => s.jumpToPond);
  const jumpToRipple = useLiveStore((s) => s.jumpToRipple);
  const setCatalogOpen = useLiveStore((s) => s.setCatalogOpen);
  const selectorMode = useLiveStore((s) => s.selectorMode);

  const pipelines = useMemo(() => computePipelines(ponds), [ponds]);
  const activePipeline: PipelineGroup | null = useMemo(
    () => (selectedPipelineId ? pipelines.find((p) => p.id === selectedPipelineId) ?? null : null),
    [pipelines, selectedPipelineId],
  );

  // Status summary chips (only shown when non-zero)
  const statusBuckets = useMemo(() => {
    const failed: PondId[] = [];
    const running: PondId[] = [];
    const waiting: PondId[] = [];
    const queued: PondId[] = [];
    const blocked: PondId[] = [];
    const scopeIds = activePipeline ? activePipeline.pondIds : Object.keys(ponds);
    for (const id of scopeIds) {
      const st = pondViews[id]?.status;
      if (st === 'failed' || st === 'killed') failed.push(id);
      else if (st === 'running') running.push(id);
      else if (st === 'waiting') waiting.push(id);
      else if (st === 'queued') queued.push(id);
      else if (st === 'blocked') blocked.push(id);
    }
    return { failed, running, waiting, queued, blocked };
  }, [ponds, pondViews, activePipeline]);

  const [pipeOpen, setPipeOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [runningOpen, setRunningOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const [cycleIdx, setCycleIdx] = useState<Record<string, number>>({});
  const inputRef = useRef<HTMLInputElement>(null);
  const wrapRef = useRef<HTMLDivElement>(null);

  // Keyboard shortcuts: `/` or `⌘K` / `Ctrl+K` opens quick-find; `Escape` closes menus.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPipeOpen(false);
        setRunningOpen(false);
        setSearchOpen(true);
        setTimeout(() => inputRef.current?.focus(), 0);
      } else if (e.key === '/' && !inInput && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        setPipeOpen(false);
        setRunningOpen(false);
        setSearchOpen(true);
        setTimeout(() => inputRef.current?.focus(), 0);
      } else if (e.key === 'Escape') {
        setPipeOpen(false);
        setSearchOpen(false);
        setRunningOpen(false);
        setQuery('');
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // Close Pipeline popover on outside click (search modal has its own backdrop click handler).
  useEffect(() => {
    if (!pipeOpen) return;
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setPipeOpen(false);
      }
    };
    window.addEventListener('mousedown', onDown);
    return () => window.removeEventListener('mousedown', onDown);
  }, [pipeOpen]);

  const results = useMemo(() => {
    if (!searchOpen) return [];
    const q = query.trim().toLowerCase();
    const items: { kind: 'pond' | 'ripple'; id: string; title: string; sub: string; status: string }[] = [];
    for (const p of Object.values(ponds)) {
      if (!q || p.name.toLowerCase().includes(q) || p.id.toLowerCase().includes(q)) {
        items.push({
          kind: 'pond',
          id: p.id,
          title: p.name,
          sub: p.isApp ? 'app' : p.isSpout ? 'spout' : p.isDraw ? 'draw' : p.kind,
          status: pondViews[p.id]?.status ?? 'idle',
        });
      }
    }
    if (q) {
      for (const r of Object.values(ripples)) {
        const parentName = ponds[r.pondId]?.name ?? r.pondId;
        if (r.name.toLowerCase().includes(q) || `${parentName}.${r.name}`.toLowerCase().includes(q)) {
          items.push({
            kind: 'ripple',
            id: r.id,
            title: r.name,
            sub: `ripple in ${parentName}`,
            status: 'idle',
          });
        }
      }
    }
    return items.slice(0, 14);
  }, [searchOpen, query, ponds, ripples, pondViews]);

  const pickResult = (item: (typeof results)[number]) => {
    if (item.kind === 'pond') jumpToPond(item.id);
    else jumpToRipple(item.id);
    setSearchOpen(false);
    setQuery('');
  };

  const cycleStatus = (bucket: 'failed' | 'running' | 'blocked', ids: PondId[]) => {
    if (ids.length === 0) return;
    const idx = (cycleIdx[bucket] ?? 0) % ids.length;
    jumpToPond(ids[idx]);
    setCycleIdx((prev) => ({ ...prev, [bucket]: idx + 1 }));
  };

  if (selectorMode || Object.keys(ponds).length === 0) return null;

  const pillStyle: React.CSSProperties = {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 6,
    height: 30,
    padding: '0 10px',
    borderRadius: 7,
    background: '#111114ee',
    border: '1px solid rgba(255, 255, 255, 0.1)',
    color: '#e4e4e7',
    fontSize: 12,
    fontFamily: SANS,
    cursor: 'pointer',
    boxShadow: '0 4px 16px rgba(0, 0, 0, 0.4)',
    backdropFilter: 'blur(8px)',
    whiteSpace: 'nowrap',
  };

  const showPipelineNav = pipelines.length > 1;
  const activeDot = activePipeline
    ? statusDotFor(activePipeline.pondIds, pondViews)
    : statusDotFor(Object.keys(ponds), pondViews);

  return (
    <div
      ref={wrapRef}
      style={{
        position: 'relative',
        display: 'flex',
        alignItems: 'center',
        flexWrap: 'wrap',
        gap: 6,
        fontFamily: SANS,
        maxWidth: mobile ? 'calc(100vw - 24px)' : 'calc(100vw - 600px)',
      }}
    >
      {/* Pipeline subgraph selector — only appears when 2+ disconnected DAGs exist */}
      {showPipelineNav && (
        <div style={{ position: 'relative' }}>
          <button
            type="button"
            onClick={() => {
              setSearchOpen(false);
              setPipeOpen((v) => !v);
            }}
            style={{
              ...pillStyle,
              borderColor: pipeOpen || activePipeline ? 'rgba(6, 196, 230, 0.45)' : 'rgba(255, 255, 255, 0.1)',
            }}
          >
            {activeDot && (
              <span style={{ width: 6, height: 6, borderRadius: '50%', background: activeDot, flexShrink: 0 }} />
            )}
            <span style={{ color: '#71717a', fontSize: 11 }}>Pipeline</span>
            <span style={{ fontWeight: 600, maxWidth: mobile ? 120 : 190, overflow: 'hidden', textOverflow: 'ellipsis' }}>
              {activePipeline ? activePipeline.label : `All (${pipelines.length})`}
            </span>
            <span style={{ color: '#71717a', fontSize: 10, marginLeft: 2 }}>▾</span>
          </button>

          {pipeOpen && (
            <div
              style={{
                position: 'absolute',
                top: 36,
                left: 0,
                zIndex: 50,
                width: 'min(280px, calc(100vw - 28px))',
                maxHeight: 340,
                overflowY: 'auto',
                background: '#0f131b',
                border: '1px solid rgba(203, 213, 225, 0.16)',
                borderRadius: 9,
                padding: 5,
                boxShadow: '0 16px 40px rgba(0, 0, 0, 0.65)',
              }}
            >
              <button
                type="button"
                onClick={() => {
                  setSelectedPipeline(null);
                  setPipeOpen(false);
                }}
                style={{
                  width: '100%',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '7px 9px',
                  borderRadius: 6,
                  border: 'none',
                  background: selectedPipelineId === null ? 'rgba(6, 196, 230, 0.12)' : 'transparent',
                  color: selectedPipelineId === null ? '#fafafa' : '#d4d4d8',
                  cursor: 'pointer',
                  fontSize: 12,
                  fontFamily: SANS,
                  textAlign: 'left',
                }}
              >
                <span style={{ fontWeight: 600 }}>All pipelines</span>
                <span style={{ fontFamily: MONO, fontSize: 10.5, color: '#71717a' }}>
                  {Object.keys(ponds).length} ponds
                </span>
              </button>

              <div style={{ height: 1, background: 'rgba(255, 255, 255, 0.06)', margin: '4px 4px' }} />

              {pipelines.map((g) => {
                const isCur = selectedPipelineId === g.id;
                const dot = statusDotFor(g.pondIds, pondViews);
                const outletsLine =
                  g.pondIds.length > 1 && g.outlets.join(', ') !== g.label
                    ? `→ ${g.outlets.slice(0, 2).join(', ')}${g.outlets.length > 2 ? ` +${g.outlets.length - 2}` : ''}`
                    : null;
                return (
                  <button
                    key={g.id}
                    type="button"
                    onClick={() => {
                      setSelectedPipeline(g.id);
                      setPipeOpen(false);
                    }}
                    style={{
                      width: '100%',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 2,
                      padding: '7px 9px',
                      borderRadius: 6,
                      border: 'none',
                      background: isCur ? 'rgba(6, 196, 230, 0.12)' : 'transparent',
                      color: isCur ? '#fafafa' : '#d4d4d8',
                      cursor: 'pointer',
                      fontFamily: SANS,
                      textAlign: 'left',
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, width: '100%' }}>
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                        <span
                          style={{
                            width: 6,
                            height: 6,
                            borderRadius: '50%',
                            background: dot ?? '#3f3f46',
                            flexShrink: 0,
                          }}
                        />
                        <span style={{ fontSize: 12, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {g.label}
                        </span>
                      </span>
                      <span style={{ fontFamily: MONO, fontSize: 10.5, color: '#71717a', flexShrink: 0 }}>
                        {g.pondIds.length}
                      </span>
                    </div>
                    {outletsLine && (
                      <div style={{ paddingLeft: 12, fontSize: 10.5, color: '#71717a', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', width: '100%' }}>
                        {outletsLine}
                      </div>
                    )}
                  </button>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* Quick-find trigger & popover */}
      <div style={{ position: 'relative' }}>
        <button
          type="button"
          onClick={() => {
            setPipeOpen(false);
            setSearchOpen((v) => !v);
            setActiveIdx(0);
            setTimeout(() => inputRef.current?.focus(), 0);
          }}
          style={{
            ...pillStyle,
            color: '#a1a1aa',
            borderColor: searchOpen ? 'rgba(6, 196, 230, 0.45)' : 'rgba(255, 255, 255, 0.1)',
          }}
        >
          <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6">
            <circle cx="7" cy="7" r="4.8" />
            <path d="M10.8 10.8L14 14" strokeLinecap="round" />
          </svg>
          {!mobile && <span>Jump to Pond…</span>}
          {!mobile && (
            <kbd
              style={{
                fontFamily: MONO,
                fontSize: 10,
                color: '#71717a',
                background: '#18181d',
                border: '1px solid rgba(255, 255, 255, 0.1)',
                borderRadius: 4,
                padding: '0 4px',
                lineHeight: 1.5,
              }}
            >
              /
            </kbd>
          )}
        </button>

        {searchOpen && typeof document !== 'undefined' &&
          createPortal(
            <div
              onClick={() => {
                setSearchOpen(false);
                setQuery('');
              }}
              style={{
                position: 'fixed',
                inset: 0,
                zIndex: 1400,
                background: 'rgba(7, 9, 12, 0.72)',
                backdropFilter: 'blur(4px)',
                display: 'flex',
                alignItems: 'flex-start',
                justifyContent: 'center',
                paddingTop: mobile ? 14 : '12vh',
                paddingLeft: 12,
                paddingRight: 12,
                boxSizing: 'border-box',
                fontFamily: SANS,
              }}
            >
              <div
                role="dialog"
                aria-label="Jump to Pond or Ripple"
                onClick={(e) => e.stopPropagation()}
                style={{
                  width: 'min(440px, 100%)',
                  maxHeight: mobile ? '52dvh' : '64vh',
                  display: 'flex',
                  flexDirection: 'column',
                  background: '#0f131b',
                  border: '1px solid rgba(203, 213, 225, 0.18)',
                  borderRadius: 11,
                  overflow: 'hidden',
                  boxShadow: '0 24px 64px rgba(0, 0, 0, 0.75)',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '10px 12px', background: '#141a24', borderBottom: '1px solid rgba(203, 213, 225, 0.1)' }}>
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#7e8ea3" strokeWidth="1.7" style={{ flexShrink: 0 }}>
                    <circle cx="7" cy="7" r="4.8" />
                    <path d="M10.8 10.8L14 14" strokeLinecap="round" />
                  </svg>
                  <input
                    ref={inputRef}
                    type="search"
                    enterKeyHint="go"
                    autoFocus
                    value={query}
                    onChange={(e) => {
                      setQuery(e.target.value);
                      setActiveIdx(0);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'ArrowDown') {
                        e.preventDefault();
                        setActiveIdx((i) => Math.min(results.length - 1, i + 1));
                      } else if (e.key === 'ArrowUp') {
                        e.preventDefault();
                        setActiveIdx((i) => Math.max(0, i - 1));
                      } else if (e.key === 'Enter' && results[activeIdx]) {
                        e.preventDefault();
                        pickResult(results[activeIdx]);
                      } else if (e.key === 'Escape') {
                        setSearchOpen(false);
                        setQuery('');
                      }
                    }}
                    placeholder="Jump to Pond or Ripple…"
                    style={{
                      flex: 1,
                      minWidth: 0,
                      background: 'transparent',
                      border: 'none',
                      padding: 0,
                      color: '#f8fafc',
                      fontSize: mobile ? 16 : 13.5,
                      fontFamily: SANS,
                      outline: 'none',
                    }}
                  />
                  <button
                    type="button"
                    onClick={() => {
                      setSearchOpen(false);
                      setQuery('');
                    }}
                    style={{
                      background: 'transparent',
                      border: '1px solid rgba(203, 213, 225, 0.16)',
                      borderRadius: 5,
                      color: '#94a3b8',
                      fontSize: 11,
                      padding: '3px 7px',
                      cursor: 'pointer',
                      fontFamily: SANS,
                      flexShrink: 0,
                    }}
                  >
                    {mobile ? 'Cancel' : 'Esc'}
                  </button>
                </div>
                <div style={{ flex: 1, overflowY: 'auto', padding: 6 }}>
                  {results.length === 0 ? (
                    <div style={{ padding: '16px 8px', fontSize: 12.5, color: '#64748b', textAlign: 'center' }}>
                      No matching Ponds or Ripples
                    </div>
                  ) : (
                    results.map((item, idx) => (
                      <button
                        key={`${item.kind}:${item.id}`}
                        type="button"
                        onMouseEnter={() => setActiveIdx(idx)}
                        onClick={() => pickResult(item)}
                        style={{
                          width: '100%',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 10,
                          padding: mobile ? '10px 10px' : '7px 10px',
                          borderRadius: 7,
                          border: 'none',
                          background: idx === activeIdx ? 'rgba(6, 196, 230, 0.14)' : 'transparent',
                          color: idx === activeIdx ? '#f8fafc' : '#cbd5e1',
                          cursor: 'pointer',
                          fontFamily: SANS,
                          textAlign: 'left',
                        }}
                      >
                        <span style={{ fontSize: mobile ? 14 : 12.5, fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {item.title}
                        </span>
                        <span style={{ fontFamily: MONO, fontSize: 10.5, color: '#7e8ea3', flexShrink: 0 }}>
                          {item.sub}
                        </span>
                      </button>
                    ))
                  )}
                </div>
              </div>
            </div>,
            document.body,
          )}
      </div>

      {/* Quick-access Catalog button */}
      <button
        type="button"
        title="Open Catalog & SQL viewer"
        onClick={() => {
          setPipeOpen(false);
          setSearchOpen(false);
          setCatalogOpen(true);
        }}
        style={{
          ...pillStyle,
          color: '#d4d4d8',
        }}
      >
        <TableIcon size={12} />
        {!mobile && <span>Catalog</span>}
      </button>

      {/* Non-zero status quick-jump pills */}
      {statusBuckets.failed.length > 0 && (
        <button
          type="button"
          title="Jump to failed Pond"
          onClick={() => cycleStatus('failed', statusBuckets.failed)}
          style={{
            ...pillStyle,
            color: '#fca5a5',
            borderColor: 'rgba(239, 68, 68, 0.4)',
            background: 'rgba(239, 68, 68, 0.12)',
          }}
        >
          <span style={{ width: 6, height: 6, borderRadius: '50%', background: THEME_DANGER }} />
          <span>{statusBuckets.failed.length} failed</span>
        </button>
      )}
      {(statusBuckets.running.length > 0 || statusBuckets.waiting.length > 0 || statusBuckets.queued.length > 0) && (() => {
        const runN = statusBuckets.running.reduce((sum, id) => {
          const ar = pondViews[id]?.activeRuns;
          return sum + (ar && ar.length > 0 ? ar.length : 1);
        }, 0);
        const waitN = statusBuckets.waiting.length + statusBuckets.queued.length;
        const accent = runN > 0 ? THEME_BRAND : statusBuckets.waiting.length > 0 ? THEME_AMBER : THEME_DEMAND;
        const textColor = runN > 0 ? '#67e8f9' : statusBuckets.waiting.length > 0 ? '#fcd34d' : '#a5b4fc';
        const label = runN > 0
          ? `${runN} running${waitN > 0 ? ` · ${waitN} waiting` : ''}`
          : statusBuckets.waiting.length > 0
            ? `${waitN} waiting`
            : `${statusBuckets.queued.length} queued`;
        return (
          <button
            type="button"
            title="View running and waiting Ponds"
            onClick={() => {
              setPipeOpen(false);
              setSearchOpen(false);
              setRunningOpen(true);
            }}
            style={{
              ...pillStyle,
              color: textColor,
              borderColor: `${accent}66`,
              background: `${accent}1a`,
            }}
          >
            <span className={runN > 0 ? 'ds-pulse-dot' : undefined} style={{ width: 6, height: 6, borderRadius: '50%', background: accent }} />
            <span>{label}</span>
          </button>
        );
      })()}
      {runningOpen && typeof document !== 'undefined' && (
        <RunQueueModal
          runningIds={statusBuckets.running}
          waitingIds={statusBuckets.waiting}
          queuedIds={statusBuckets.queued}
          mobile={mobile}
          onJump={(id) => {
            setRunningOpen(false);
            jumpToPond(id);
          }}
          onClose={() => setRunningOpen(false)}
        />
      )}
      {statusBuckets.blocked.length > 0 && (
        <button
          type="button"
          title="Jump to blocked Pond"
          onClick={() => cycleStatus('blocked', statusBuckets.blocked)}
          style={{
            ...pillStyle,
            color: '#fca5a5',
            borderColor: 'rgba(153, 27, 27, 0.5)',
            background: 'rgba(153, 27, 27, 0.16)',
          }}
        >
          <span style={{ width: 6, height: 6, borderRadius: '50%', background: THEME_BLOCKED }} />
          <span>{statusBuckets.blocked.length} blocked</span>
        </button>
      )}
    </div>
  );
}
