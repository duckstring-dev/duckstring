'use client';

import { Fragment, useEffect, useMemo, useState } from 'react';
import {
  fetchCatchmentResources,
  fetchPondResources,
  type CatchmentResources,
  type PondResources,
  type RecentCatchmentBucket,
  type ResourceRollup,
  type RunTraceSession,
} from '@/lib/api';
import { formatActiveDuration, formatBytes, formatCpu, formatSlots, scopeLabel } from '@/lib/resources';
import { parseTs, runKey, THEME_AMBER, THEME_BRAND, THEME_DANGER, THEME_RUNNING, THEME_SUCCESS, useLiveStore } from '@/lib/store';
import type { PondRun } from '@/lib/types';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

const MEM_COLOR = THEME_BRAND;
const CPU_COLOR = THEME_AMBER;

type PondViewMode = 'runs' | 'trace' | 'day' | 'month' | 'year';
type CatchmentViewMode = 'recent' | 'day' | 'month' | 'year';

interface BandPoint {
  key: string;
  label: string;
  minMem: number;
  meanMem: number;
  maxMem: number;
  minCpu: number;
  meanCpu: number;
  maxCpu: number;
  meta?: string;
  byScope?: Record<string, { memory_bytes: number; cpu_percent: number }>;
  run?: PondRun;
}

function shortClock(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(parseTs(iso));
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function shortDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(parseTs(iso));
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

const pillStyle = (active: boolean): React.CSSProperties => ({
  background: active ? 'rgba(6, 196, 230, 0.14)' : 'transparent',
  border: `1px solid ${active ? 'rgba(6, 196, 230, 0.45)' : 'rgba(203, 213, 225, 0.12)'}`,
  color: active ? THEME_BRAND : '#94a3b8',
  borderRadius: 5,
  padding: '2px 7px',
  fontSize: 10.5,
  fontWeight: active ? 600 : 500,
  fontFamily: SANS,
  cursor: 'pointer',
  whiteSpace: 'nowrap',
});

function DualBandPlot({
  points,
  limitBytes,
  limitLabel,
  selectedKey,
  onSelect,
  width,
  expanded,
  showBand,
  empty,
}: {
  points: BandPoint[];
  limitBytes?: number | null;
  limitLabel?: string;
  selectedKey?: string | null;
  onSelect?: (p: BandPoint) => void;
  width: number;
  expanded: boolean;
  showBand: boolean;
  empty: string;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const W = width;
  const memH = expanded ? 168 : 74;
  const cpuH = expanded ? 108 : 50;
  const padL = 6;
  const padR = expanded ? 62 : 50;
  const padT = 8;
  const padB = expanded ? 18 : 12;

  if (points.length === 0) {
    return (
      <div style={{ fontSize: 11.5, color: '#64748b', padding: expanded ? '56px 0' : '24px 0', textAlign: 'center', fontFamily: SANS }}>
        {empty}
      </div>
    );
  }

  const n = points.length;
  const x = (i: number) => (n <= 1 ? padL + (W - padL - padR) / 2 : padL + (i / (n - 1)) * (W - padL - padR));

  const maxObservedMem = Math.max(...points.map((p) => p.maxMem), 1);
  // Only expand the y-axis up to the limit/budget line when usage is meaningfully near it; otherwise
  // let the actual memory curve use the full plot height instead of squashing to the bottom.
  const includeLimit = limitBytes != null && limitBytes > 0 && limitBytes <= maxObservedMem * 1.8;
  const memCeiling = Math.max(maxObservedMem * 1.15, includeLimit ? limitBytes! * 1.08 : 0, 1);
  const memY = (v: number) => padT + (1 - Math.min(Math.max(v / memCeiling, 0), 1)) * (memH - padT - padB);

  const maxObservedCpu = Math.max(...points.map((p) => p.maxCpu), 1);
  const cpuCeiling = Math.min(100, Math.max(10, Math.ceil((maxObservedCpu * 1.15) / 10) * 10));
  const cpuY = (v: number) => padT + (1 - Math.min(Math.max(v / cpuCeiling, 0), 1)) * (cpuH - padT - padB);

  const bandPolygon = (hi: (p: BandPoint) => number, lo: (p: BandPoint) => number, yFn: (v: number) => number) => {
    if (n < 2) return null;
    const top = points.map((p, i) => `${x(i)},${yFn(hi(p))}`);
    const bot = [...points].reverse().map((p, idx) => `${x(n - 1 - idx)},${yFn(lo(p))}`);
    return [...top, ...bot].join(' ');
  };

  const memLine = points.map((p, i) => `${x(i)},${memY(showBand ? p.meanMem : p.maxMem)}`).join(' ');
  const memPeakLine = showBand ? points.map((p, i) => `${x(i)},${memY(p.maxMem)}`).join(' ') : null;
  const cpuLine = points.map((p, i) => `${x(i)},${cpuY(showBand ? p.meanCpu : p.maxCpu)}`).join(' ');
  const cpuPeakLine = showBand ? points.map((p, i) => `${x(i)},${cpuY(p.maxCpu)}`).join(' ') : null;

  const memBand = showBand ? bandPolygon((p) => p.maxMem, (p) => p.minMem, memY) : null;
  const cpuBand = showBand ? bandPolygon((p) => p.maxCpu, (p) => p.minCpu, cpuY) : null;

  const hp = hover != null && points[hover] ? points[hover] : null;
  const showLimit = limitBytes != null && limitBytes > 0 && limitBytes <= memCeiling;

  const hitWidth = n <= 1 ? W - padL - padR : Math.max(10, (W - padL - padR) / n);

  return (
    <div style={{ fontFamily: SANS }}>
      {/* Memory plot */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', fontSize: 10.5, marginBottom: 2 }}>
        <span style={{ color: MEM_COLOR, fontWeight: 600 }}>● Memory {showBand ? '(min / mean / max)' : ''}</span>
        <span style={{ color: '#64748b', fontFamily: MONO, fontSize: 10 }}>
          max {formatBytes(maxObservedMem)}
        </span>
      </div>
      <svg width={W} height={memH} style={{ display: 'block', overflow: 'visible' }}>
        {[0.5, 1].map((frac) => {
          const v = memCeiling * frac;
          return (
            <Fragment key={frac}>
              <line x1={padL} y1={memY(v)} x2={W - padR} y2={memY(v)} stroke="rgba(203, 213, 225, 0.08)" strokeDasharray="2 3" />
              <text x={W - padR + 4} y={memY(v) + 3} fontSize={9.5} fill="#64748b" style={{ fontFamily: MONO }}>
                {formatBytes(v, 1)}
              </text>
            </Fragment>
          );
        })}
        <line x1={padL} y1={memH - padB} x2={W - padR} y2={memH - padB} stroke="rgba(203, 213, 225, 0.14)" />
        {showLimit && limitBytes != null && (
          <>
            <line
              x1={padL} y1={memY(limitBytes)} x2={W - padR} y2={memY(limitBytes)}
              stroke={THEME_DANGER} strokeOpacity={0.65} strokeWidth={1} strokeDasharray="4 3"
            />
            <text x={W - padR + 4} y={Math.max(10, memY(limitBytes) + 3)} fontSize={9.5} fill="#fca5a5" style={{ fontFamily: MONO }}>
              {limitLabel ?? formatBytes(limitBytes)}
            </text>
          </>
        )}
        {memBand && <polygon points={memBand} fill={MEM_COLOR} fillOpacity={0.14} />}
        {n > 1 && memPeakLine && (
          <polyline points={memPeakLine} fill="none" stroke={MEM_COLOR} strokeOpacity={0.45} strokeWidth={1} strokeDasharray="2 2" />
        )}
        {n > 1 && <polyline points={memLine} fill="none" stroke={MEM_COLOR} strokeWidth={1.6} />}
        {points.map((p, i) => {
          const active = hover === i || (selectedKey != null && selectedKey === p.key);
          const cx = x(i);
          return (
            <g key={p.key}>
              {showBand && p.maxMem !== p.minMem && (
                <line x1={cx} y1={memY(p.minMem)} x2={cx} y2={memY(p.maxMem)} stroke={MEM_COLOR} strokeOpacity={active ? 0.85 : 0.35} strokeWidth={active ? 2 : 1.2} />
              )}
              <circle
                cx={cx}
                cy={memY(showBand ? p.meanMem : p.maxMem)}
                r={active ? 4 : n > 40 ? 1.5 : 2.3}
                fill={MEM_COLOR}
                stroke={active ? '#fff' : 'none'}
                strokeWidth={active ? 1 : 0}
              />
              {showBand && (
                <circle cx={cx} cy={memY(p.maxMem)} r={active ? 3 : 1.5} fill={MEM_COLOR} fillOpacity={0.85} />
              )}
              <rect
                x={cx - hitWidth / 2}
                y={0}
                width={hitWidth}
                height={memH}
                fill="transparent"
                style={{ cursor: onSelect ? 'pointer' : 'crosshair' }}
                onMouseEnter={() => setHover(i)}
                onMouseLeave={() => setHover((h) => (h === i ? null : h))}
                onClick={onSelect ? () => onSelect(p) : undefined}
              />
            </g>
          );
        })}
        {hover != null && (
          <line x1={x(hover)} y1={padT} x2={x(hover)} y2={memH - padB} stroke="#94a3b8" strokeOpacity={0.5} strokeDasharray="2 2" />
        )}
      </svg>

      {/* CPU plot */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', fontSize: 10.5, marginTop: expanded ? 10 : 4, marginBottom: 2 }}>
        <span style={{ color: CPU_COLOR, fontWeight: 600 }}>● CPU %</span>
        <span style={{ color: '#64748b', fontFamily: MONO, fontSize: 10 }}>
          max {formatCpu(maxObservedCpu)}
        </span>
      </div>
      <svg width={W} height={cpuH} style={{ display: 'block', overflow: 'visible' }}>
        <line x1={padL} y1={cpuY(cpuCeiling)} x2={W - padR} y2={cpuY(cpuCeiling)} stroke="rgba(203, 213, 225, 0.08)" strokeDasharray="2 3" />
        <text x={W - padR + 4} y={cpuY(cpuCeiling) + 3} fontSize={9.5} fill="#64748b" style={{ fontFamily: MONO }}>
          {formatCpu(cpuCeiling)}
        </text>
        <line x1={padL} y1={cpuH - padB} x2={W - padR} y2={cpuH - padB} stroke="rgba(203, 213, 225, 0.14)" />
        {cpuBand && <polygon points={cpuBand} fill={CPU_COLOR} fillOpacity={0.14} />}
        {n > 1 && cpuPeakLine && (
          <polyline points={cpuPeakLine} fill="none" stroke={CPU_COLOR} strokeOpacity={0.45} strokeWidth={1} strokeDasharray="2 2" />
        )}
        {n > 1 && <polyline points={cpuLine} fill="none" stroke={CPU_COLOR} strokeWidth={1.6} />}
        {points.map((p, i) => {
          const active = hover === i || (selectedKey != null && selectedKey === p.key);
          const cx = x(i);
          return (
            <g key={p.key}>
              {showBand && p.maxCpu !== p.minCpu && (
                <line x1={cx} y1={cpuY(p.minCpu)} x2={cx} y2={cpuY(p.maxCpu)} stroke={CPU_COLOR} strokeOpacity={active ? 0.85 : 0.35} strokeWidth={active ? 2 : 1.2} />
              )}
              <circle
                cx={cx}
                cy={cpuY(showBand ? p.meanCpu : p.maxCpu)}
                r={active ? 3.5 : n > 40 ? 1.3 : 2}
                fill={CPU_COLOR}
                stroke={active ? '#fff' : 'none'}
                strokeWidth={active ? 1 : 0}
              />
              <rect
                x={cx - hitWidth / 2}
                y={0}
                width={hitWidth}
                height={cpuH}
                fill="transparent"
                style={{ cursor: onSelect ? 'pointer' : 'crosshair' }}
                onMouseEnter={() => setHover(i)}
                onMouseLeave={() => setHover((h) => (h === i ? null : h))}
                onClick={onSelect ? () => onSelect(p) : undefined}
              />
            </g>
          );
        })}
        {hover != null && (
          <line x1={x(hover)} y1={padT} x2={x(hover)} y2={cpuH - padB} stroke="#94a3b8" strokeOpacity={0.5} strokeDasharray="2 2" />
        )}
      </svg>

      {/* Static hover readout */}
      <div style={{ marginTop: 6, minHeight: expanded ? 56 : 44, fontSize: 10.5, lineHeight: 1.5, fontFamily: SANS }}>
        {hp ? (
          <>
            <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, color: '#cbd5e1', fontFamily: MONO }}>
              <span>{hp.label}</span>
              {hp.meta && <span style={{ color: '#64748b' }}>{hp.meta}</span>}
            </div>
            <div style={{ fontFamily: MONO, display: 'flex', flexWrap: 'wrap', gap: '2px 10px' }}>
              <span style={{ color: MEM_COLOR }}>
                {showBand
                  ? `mem ${formatBytes(hp.minMem)} / ${formatBytes(hp.meanMem)} / ${formatBytes(hp.maxMem)}`
                  : `mem ${formatBytes(hp.maxMem)}`}
              </span>
              <span style={{ color: CPU_COLOR }}>
                {showBand
                  ? `cpu ${formatCpu(hp.minCpu)} / ${formatCpu(hp.meanCpu)} / ${formatCpu(hp.maxCpu)}`
                  : `cpu ${formatCpu(hp.maxCpu)}`}
              </span>
            </div>
            {hp.byScope && Object.keys(hp.byScope).length > 0 && (
              <div style={{ marginTop: 3, display: 'flex', flexWrap: 'wrap', gap: '2px 8px', color: '#94a3b8', fontFamily: MONO, fontSize: 10 }}>
                {Object.entries(hp.byScope)
                  .sort((a, b) => b[1].memory_bytes - a[1].memory_bytes)
                  .slice(0, expanded ? 8 : 3)
                  .map(([sc, st]) => (
                    <span key={sc}>
                      <span style={{ color: sc === '#records' ? THEME_AMBER : '#e2e8f0' }}>{scopeLabel(sc)}</span>{' '}
                      {formatBytes(st.memory_bytes)} · {formatCpu(st.cpu_percent)}
                    </span>
                  ))}
              </div>
            )}
          </>
        ) : (
          <div style={{ color: '#64748b' }}>Hover a point for exact memory and CPU.</div>
        )}
      </div>
    </div>
  );
}

function mapRollups(rows: ResourceRollup[]): BandPoint[] {
  return rows.map((r) => ({
    key: r.period,
    label: r.period,
    minMem: r.min_memory_bytes,
    meanMem: r.mean_memory_bytes,
    maxMem: r.max_memory_bytes,
    minCpu: r.min_cpu_percent,
    meanCpu: r.mean_cpu_percent,
    maxCpu: r.max_cpu_percent,
    meta: `${formatActiveDuration(r.active_seconds)} active${r.runs > 0 ? ` · ${r.runs} runs` : ''}`,
  }));
}

function mapRecentBuckets(buckets: RecentCatchmentBucket[]): BandPoint[] {
  return buckets.map((b) => ({
    key: b.t,
    label: shortDateTime(b.t),
    minMem: b.memory_bytes,
    meanMem: b.memory_bytes,
    maxMem: b.memory_bytes,
    minCpu: b.cpu_percent,
    meanCpu: b.cpu_percent,
    maxCpu: b.cpu_percent,
    meta: `${Object.keys(b.by_scope).length} active`,
    byScope: b.by_scope,
  }));
}

export type PondResourceMode = PondViewMode;
export type CatchmentResourceMode = CatchmentViewMode;

export function ResourceChart({
  pondId,
  runs = [],
  width = 256,
  expanded = false,
  pondMode: controlledPondMode,
  onPondModeChange,
  catchmentMode: controlledCatchmentMode,
  onCatchmentModeChange,
}: {
  pondId: string | null;
  runs?: PondRun[];
  width?: number;
  expanded?: boolean;
  pondMode?: PondViewMode;
  onPondModeChange?: (m: PondViewMode) => void;
  catchmentMode?: CatchmentViewMode;
  onCatchmentModeChange?: (m: CatchmentViewMode) => void;
}) {
  const selectRun = useLiveStore((s) => s.selectRun);
  const selectedRun = useLiveStore((s) => s.selectedRun);
  const selectedPond = useLiveStore((s) => (pondId ? s.ponds[pondId] : null));
  const isApp = !!selectedPond?.isApp;

  const [localPondMode, setLocalPondMode] = useState<PondViewMode>(isApp ? 'trace' : 'runs');
  const [localCatchmentMode, setLocalCatchmentMode] = useState<CatchmentViewMode>('recent');
  const wantedMode = controlledPondMode ?? localPondMode;
  // An App has no per-Run figures (its Runs are passes): its sessions instead.
  const pondMode = isApp && wantedMode === 'runs' ? 'trace' : wantedMode;
  const setPondMode = (m: PondViewMode) => { setLocalPondMode(m); onPondModeChange?.(m); };
  const catchmentMode = controlledCatchmentMode ?? localCatchmentMode;
  const setCatchmentMode = (m: CatchmentViewMode) => { setLocalCatchmentMode(m); onCatchmentModeChange?.(m); };
  const [traceIndex, setTraceIndex] = useState(0);
  const [pondData, setPondData] = useState<PondResources | null>(null);
  const [catchmentData, setCatchmentData] = useState<CatchmentResources | null>(null);
  const [loading, setLoading] = useState(false);

  // Keep pondMode valid when switching between regular Pond and App
  const [prevPondId, setPrevPondId] = useState(pondId);
  if (pondId !== prevPondId) {
    setPrevPondId(pondId);
    setTraceIndex(0);
    if (!controlledPondMode) setLocalPondMode(isApp ? 'trace' : 'runs');
  }

  useEffect(() => {
    let live = true;
    const load = async () => {
      setLoading(true);
      try {
        if (pondId) {
          const res = await fetchPondResources(pondId);
          if (live) setPondData(res);
        } else {
          const res = await fetchCatchmentResources();
          if (live) setCatchmentData(res);
        }
      } catch {
        /* keep prior data on transient fetch error */
      } finally {
        if (live) setLoading(false);
      }
    };
    void load();
    const id = window.setInterval(() => void load(), 10_000);
    return () => {
      live = false;
      window.clearInterval(id);
    };
  }, [pondId, runs.length]);

  const pondRunPoints = useMemo<BandPoint[]>(() => {
    return runs
      .filter((r) => r.peakMemoryBytes != null)
      .map((r) => ({
        key: runKey(r),
        label: shortDateTime(r.finishedAt ?? r.startedAt ?? r.f),
        minMem: r.minMemoryBytes ?? r.meanMemoryBytes ?? r.peakMemoryBytes ?? 0,
        meanMem: r.meanMemoryBytes ?? r.peakMemoryBytes ?? 0,
        maxMem: r.peakMemoryBytes ?? 0,
        minCpu: r.minCpuPercent ?? r.meanCpuPercent ?? r.peakCpuPercent ?? 0,
        meanCpu: r.meanCpuPercent ?? r.peakCpuPercent ?? 0,
        maxCpu: r.peakCpuPercent ?? 0,
        meta: r.status,
        run: r,
      }))
      .reverse();
  }, [runs]);

  if (pondId) {
    const traces: RunTraceSession[] = pondData?.traces ?? [];
    const safeIdx = Math.min(traceIndex, Math.max(0, traces.length - 1));
    const activeTrace = traces[safeIdx] ?? null;
    const limitBytes = pondData?.memory && pondData.slot_bytes && pondData.memory.need > 0
      ? Math.max(256_000_000, Math.round(pondData.memory.need * pondData.slot_bytes))
      : pondData?.memory?.effective_bytes ?? null;

    let points: BandPoint[] = [];
    let showBand = true;
    let empty = loading ? 'Loading…' : 'No resource data recorded yet.';
    if (pondMode === 'runs') {
      points = pondRunPoints;
      empty = 'No runs with resource metrics yet.';
    } else if (pondMode === 'trace') {
      showBand = false;
      points = (activeTrace?.samples ?? []).map((s) => ({
        key: s.t,
        label: shortClock(s.t),
        minMem: s.memory_bytes,
        meanMem: s.memory_bytes,
        maxMem: s.memory_bytes,
        minCpu: s.cpu_percent,
        meanCpu: s.cpu_percent,
        maxCpu: s.cpu_percent,
      }));
      empty = 'No 15s trace samples recorded for recent runs yet.';
    } else if (pondData) {
      points = mapRollups(pondData.rollups[pondMode]);
      empty = `No ${pondMode} rollups yet.`;
    }

    const tabs: [PondViewMode, string][] = [
      ...(!isApp ? [['runs', 'Runs'] as [PondViewMode, string]] : []),
      ['trace', isApp ? 'Sessions' : 'Last 3'],
      ['day', 'Day'],
      ['month', 'Mo'],
      ['year', 'Yr'],
    ];

    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontFamily: SANS }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
          {tabs.map(([id, lbl]) => (
            <button key={id} type="button" onClick={() => setPondMode(id)} style={pillStyle(pondMode === id)}>
              {lbl}
            </button>
          ))}
          {pondData?.place && pondData.place !== 'catchment' && (
            <span style={{ marginLeft: 'auto', fontSize: 10, fontFamily: MONO, color: '#64748b' }}>
              {pondData.place}
            </span>
          )}
        </div>

        {pondMode === 'trace' && traces.length > 0 && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
            {traces.map((tr, i) => (
              <button
                key={`${tr.f}-${i}`}
                type="button"
                onClick={() => setTraceIndex(i)}
                style={{
                  ...pillStyle(safeIdx === i),
                  fontFamily: MONO,
                  fontSize: 10,
                  padding: '2px 6px',
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 4,
                }}
              >
                <span style={{
                  width: 5, height: 5, borderRadius: '50%',
                  background: tr.status === 'failed' ? THEME_DANGER : tr.status === 'running' || tr.status === 'active' ? THEME_RUNNING : THEME_SUCCESS,
                }} />
                #{i + 1} {shortClock(tr.started_at ?? tr.f)}
              </button>
            ))}
          </div>
        )}

        <DualBandPlot
          points={points}
          limitBytes={limitBytes}
          limitLabel={limitBytes ? `limit ${formatBytes(limitBytes)}` : undefined}
          selectedKey={pondMode === 'runs' && selectedRun ? runKey(selectedRun) : null}
          onSelect={pondMode === 'runs' ? (p) => { if (p.run) selectRun(p.run); } : undefined}
          width={width}
          expanded={expanded}
          showBand={showBand}
          empty={empty}
        />
      </div>
    );
  }

  // Catchment-level Resources view
  const cTabs: [CatchmentViewMode, string][] = [
    ['recent', 'Recent'],
    ['day', 'Day'],
    ['month', 'Mo'],
    ['year', 'Yr'],
  ];

  let cPoints: BandPoint[] = [];
  let cShowBand = true;
  let cEmpty = loading ? 'Loading…' : 'No active run samples recorded yet.';
  if (catchmentData) {
    if (catchmentMode === 'recent') {
      cShowBand = false;
      cPoints = mapRecentBuckets(catchmentData.recent);
      cEmpty = 'No recent active Duck, App, or Records traces yet.';
    } else {
      cPoints = mapRollups(catchmentData.rollups[catchmentMode]);
      cEmpty = `No ${catchmentMode} Catchment rollups yet.`;
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontFamily: SANS }}>
      {catchmentData && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap',
          fontSize: 10.5, fontFamily: MONO, color: '#94a3b8',
          background: '#0e121a', border: '1px solid rgba(203, 213, 225, 0.08)',
          borderRadius: 6, padding: '4px 8px',
        }}>
          <span>
            slots <span style={{ color: '#e2e8f0' }}>
              {catchmentData.run_slots > 0 ? `${formatSlots(catchmentData.slots_used)}/${catchmentData.run_slots}` : '∞'}
            </span>
          </span>
          <span>
            budget <span style={{ color: '#e2e8f0' }}>{formatBytes(catchmentData.memory_budget_bytes)}</span>
          </span>
          {catchmentData.host.host_cpu_percent != null && (
            <span>
              cpu <span style={{ color: THEME_AMBER }}>{formatCpu(catchmentData.host.host_cpu_percent)}</span>
            </span>
          )}
          {catchmentData.records_running && (
            <span style={{ color: THEME_AMBER }}>● Records</span>
          )}
        </div>
      )}

      <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
        {cTabs.map(([id, lbl]) => (
          <button key={id} type="button" onClick={() => setCatchmentMode(id)} style={pillStyle(catchmentMode === id)}>
            {lbl}
          </button>
        ))}
      </div>

      <DualBandPlot
        points={cPoints}
        limitBytes={catchmentData?.memory_budget_bytes ?? null}
        limitLabel={catchmentData ? `budget ${formatBytes(catchmentData.memory_budget_bytes)}` : undefined}
        width={width}
        expanded={expanded}
        showBand={cShowBand}
        empty={cEmpty}
      />
    </div>
  );
}
