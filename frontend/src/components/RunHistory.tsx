'use client';

import { Fragment } from 'react';
import { useLiveStore, runKey, parseTs, THEME_SUCCESS, THEME_RUNNING, THEME_DANGER, THEME_BRAND, THEME_AMBER } from '@/lib/store';
import type { RippleRun } from '@/lib/types';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

export const STATUS_COLOR: Record<string, string> = {
  success: THEME_SUCCESS,
  running: THEME_RUNNING,
  failed: THEME_DANGER,
  killed: THEME_DANGER,
  superseded: '#7e8ea3',
};

const GAP = 8;
const STATUS_W = 62;
const NAME_W = 114;
const VERSION_W = 46;
const RIPPLE_INDENT = 20;
const RIPPLE_NAME_W = NAME_W + VERSION_W + GAP - RIPPLE_INDENT;

const col = (w: number): React.CSSProperties => ({
  width: w,
  display: 'inline-block',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
  flexShrink: 0,
});

export function clock(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(parseTs(iso));
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

const WKD = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

function localYMD(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function dayKey(iso: string | null): string {
  return iso ? localYMD(new Date(parseTs(iso))) : '';
}

function dayLabel(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(parseTs(iso));
  return `${WKD[d.getDay()]} ${localYMD(d)}`;
}

function DateDivider({ label }: { label: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, margin: '8px 0 4px' }}>
      <span style={{ color: '#7e8ea3', fontSize: 10, fontWeight: 600, letterSpacing: '0.06em', fontFamily: SANS }}>
        {label}
      </span>
      <span style={{ flex: 1, height: 1, background: 'rgba(203, 213, 225, 0.08)' }} />
    </div>
  );
}

export function durationOf(startedAt: string | null, finishedAt: string | null): string {
  if (!startedAt || !finishedAt) return '';
  return `${((parseTs(finishedAt) - parseTs(startedAt)) / 1000).toFixed(1)}s`;
}

function Toggle({ on, onClick, children }: { on: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      onClick={(e) => { e.stopPropagation(); onClick(); }}
      style={{
        background: on ? `${THEME_BRAND}1c` : 'transparent',
        border: `1px solid ${on ? `${THEME_BRAND}99` : 'rgba(203, 213, 225, 0.16)'}`,
        color: on ? '#67e8f9' : '#7e8ea3',
        borderRadius: 5,
        padding: '2px 8px',
        fontSize: 10.5,
        fontWeight: 600,
        cursor: 'pointer',
        fontFamily: SANS,
        letterSpacing: '0.02em',
      }}
    >
      {children}
    </button>
  );
}

function RippleRow({ r }: { r: RippleRun }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: GAP, paddingLeft: RIPPLE_INDENT, paddingTop: 1, paddingBottom: 1 }}>
      <span style={{ color: '#526275', fontFamily: MONO, fontSize: 10.5, width: 58, flexShrink: 0 }}>{clock(r.finishedAt)}</span>
      <span style={{ ...col(STATUS_W), color: STATUS_COLOR[r.status] ?? '#7e8ea3', fontSize: 11, fontWeight: 500 }}>{r.status}</span>
      <span style={{ ...col(RIPPLE_NAME_W), color: '#94a3b8', fontSize: 11.5 }}>{r.ripple}</span>
      <span style={{ color: '#7e8ea3', fontFamily: MONO, fontSize: 10.5 }}>{durationOf(r.startedAt, r.finishedAt)}</span>
      {r.retry > 0 && <span style={{ color: THEME_AMBER, fontFamily: MONO, fontSize: 10.5 }}>{`↻${r.retry}`}</span>}
    </div>
  );
}

export function RunHistory() {
  const runs = useLiveStore((s) => s.runs);
  const filters = useLiveStore((s) => s.runFilters);
  const setRunFilter = useLiveStore((s) => s.setRunFilter);
  const loadMoreRuns = useLiveStore((s) => s.loadMoreRuns);
  const runsAtEnd = useLiveStore((s) => s.runsAtEnd);
  const selectedPondId = useLiveStore((s) => s.selectedPondId);
  const selectedRippleId = useLiveStore((s) => s.selectedRippleId);
  const ripples = useLiveStore((s) => s.ripples);
  const selectRun = useLiveStore((s) => s.selectRun);
  const selectedRun = useLiveStore((s) => s.selectedRun);

  const focus = selectedPondId ?? (selectedRippleId ? ripples[selectedRippleId]?.pondId : null) ?? null;
  const selectedKey = selectedRun ? runKey(selectedRun) : null;

  const onScroll = (e: React.UIEvent<HTMLDivElement>) => {
    const el = e.currentTarget;
    if (!runsAtEnd && el.scrollHeight - el.scrollTop - el.clientHeight < 120) loadMoreRuns();
  };

  return (
    <div style={{ height: '100%', display: 'flex', flexDirection: 'column', background: '#0b0e14', fontFamily: SANS, minWidth: 0 }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', height: 32, boxSizing: 'border-box', padding: '0 12px', borderBottom: '1px solid rgba(203, 213, 225, 0.08)' }}>
        <span style={{ fontSize: 10.5, fontWeight: 600, color: '#94a3b8', letterSpacing: '0.06em', textTransform: 'uppercase' }}>
          Run history
          <span style={{ color: '#64748b', fontWeight: 400, marginLeft: 8, fontFamily: MONO, textTransform: 'none', letterSpacing: 0 }}>
            {runsAtEnd ? '' : '>'}{runs.length} run{runs.length === 1 ? '' : 's'}
            {focus ? ` · ${focus}${filters.lineage ? ' + lineage' : ''}` : ' · all'}
          </span>
        </span>
        <span style={{ display: 'inline-flex', gap: 6 }}>
          <Toggle on={filters.lineage} onClick={() => setRunFilter('lineage', !filters.lineage)}>Lineage</Toggle>
          <Toggle on={filters.ripples} onClick={() => setRunFilter('ripples', !filters.ripples)}>Ripples</Toggle>
        </span>
      </div>

      <div onScroll={onScroll} style={{ flex: 1, overflowY: 'auto', padding: '4px 12px 10px', fontSize: 12, lineHeight: 1.65 }}>
        {runs.length === 0 ? (
          <div style={{ color: '#64748b', paddingTop: 8 }}>No runs yet. Select a Pond and refresh it.</div>
        ) : (
          (() => {
            let prevDay = '';
            return runs.map((run) => {
              const day = dayKey(run.startedAt);
              const showDivider = day !== prevDay;
              prevDay = day;
              const isSel = selectedKey === runKey(run);
              return (
                <Fragment key={runKey(run)}>
                  {showDivider && <DateDivider label={dayLabel(run.startedAt)} />}
                  <div
                    onClick={() => selectRun(isSel ? null : run)}
                    className="ds-link-row"
                    style={{
                      display: 'flex', alignItems: 'center', gap: GAP, cursor: 'pointer', borderRadius: 5,
                      padding: '2px 6px', margin: '0 -6px',
                      background: isSel ? `${THEME_BRAND}1c` : 'transparent',
                      boxShadow: isSel ? `inset 2px 0 0 ${THEME_BRAND}` : undefined,
                    }}
                  >
                    <span style={{ color: '#64748b', fontFamily: MONO, fontSize: 11, width: 58, flexShrink: 0 }}>
                      {clock(run.finishedAt ?? run.startedAt)}
                    </span>
                    <span style={{ ...col(STATUS_W), color: STATUS_COLOR[run.status] ?? '#7e8ea3', fontSize: 11.5, fontWeight: 500 }}>
                      {run.status}
                    </span>
                    <span style={{ ...col(NAME_W), color: '#e2e8f0', fontWeight: 500, fontSize: 12 }}>{run.pond}</span>
                    <span style={{ ...col(VERSION_W), color: '#64748b', fontFamily: MONO, fontSize: 11 }}>v{run.version}</span>
                    <span style={{ color: '#94a3b8', fontFamily: MONO, fontSize: 11 }}>{durationOf(run.startedAt, run.finishedAt)}</span>
                  </div>
                  {filters.ripples && run.ripples?.map((r) => <RippleRow key={r.ripple} r={r} />)}
                </Fragment>
              );
            });
          })()
        )}
        {runs.length > 0 && (
          <div style={{ color: '#475569', fontSize: 10.5, textAlign: 'center', padding: '10px 0 2px' }}>
            {runsAtEnd ? 'End of history' : 'Scroll for more…'}
          </div>
        )}
      </div>
    </div>
  );
}
