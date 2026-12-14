'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useLiveStore, THEME_BRAND, THEME_DANGER, THEME_BLOCKED, THEME_DEMAND } from '@/lib/store';
import { computePipelines, type PipelineGroup } from '@/lib/pipelines';
import type { PondId } from '@/lib/types';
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

  // Status summary chips (only shown when non-zero; clicking cycles through matching Ponds)
  const statusBuckets = useMemo(() => {
    const failed: PondId[] = [];
    const running: PondId[] = [];
    const blocked: PondId[] = [];
    const scopeIds = activePipeline ? activePipeline.pondIds : Object.keys(ponds);
    for (const id of scopeIds) {
      const st = pondViews[id]?.status;
      if (st === 'failed' || st === 'killed') failed.push(id);
      else if (st === 'running') running.push(id);
      else if (st === 'blocked') blocked.push(id);
    }
    return { failed, running, blocked };
  }, [ponds, pondViews, activePipeline]);

  const [pipeOpen, setPipeOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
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
        setSearchOpen(true);
        setTimeout(() => inputRef.current?.focus(), 0);
      } else if (e.key === '/' && !inInput && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        setPipeOpen(false);
        setSearchOpen(true);
        setTimeout(() => inputRef.current?.focus(), 0);
      } else if (e.key === 'Escape') {
        setPipeOpen(false);
        setSearchOpen(false);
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
      {statusBuckets.running.length > 0 && (
        <button
          type="button"
          title="Jump to running Pond"
          onClick={() => cycleStatus('running', statusBuckets.running)}
          style={{
            ...pillStyle,
            color: '#67e8f9',
            borderColor: 'rgba(6, 196, 230, 0.4)',
            background: 'rgba(6, 196, 230, 0.1)',
          }}
        >
          <span className="ds-pulse-dot" style={{ width: 6, height: 6, borderRadius: '50%', background: THEME_BRAND }} />
          <span>{statusBuckets.running.length} running</span>
        </button>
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
