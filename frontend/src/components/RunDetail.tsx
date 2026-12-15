'use client';

import { useEffect, useState } from 'react';
import { fetchRunReports, type RunReports } from '@/lib/api';
import { formatBytes, formatCpu } from '@/lib/resources';
import { useLiveStore, parseTs, THEME_AMBER, THEME_DANGER } from '@/lib/store';
import type { PondRun, RippleRun } from '@/lib/types';
import { clock, durationOf, STATUS_COLOR } from './RunHistory';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

interface RunError {
  source: string;
  message: string;
  traceback: string | null;
}

function ErrorBox({ source, message, traceback }: RunError) {
  return (
    <div
      style={{
        marginBottom: 6,
        padding: '8px 10px',
        background: `${THEME_DANGER}12`,
        border: `1px solid ${THEME_DANGER}44`,
        borderRadius: 6,
        fontSize: 12,
        lineHeight: 1.5,
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word',
      }}
    >
      <div>
        <span style={{ color: THEME_DANGER, fontWeight: 600 }}>{source}</span>
        <span style={{ color: '#64748b' }}> · </span>
        <span style={{ color: '#fca5a5' }}>{message}</span>
      </div>
      {traceback && (
        <pre
          style={{
            margin: '8px 0 0',
            padding: '8px 10px',
            background: '#07090c',
            border: '1px solid rgba(203, 213, 225, 0.08)',
            borderRadius: 5,
            color: '#94a3b8',
            fontFamily: MONO,
            fontSize: 10.5,
            lineHeight: 1.45,
            overflowX: 'auto',
            whiteSpace: 'pre',
          }}
        >
          {traceback}
        </pre>
      )}
    </div>
  );
}

function runErrors(run: PondRun): RunError[] {
  const rippleErrs = (run.ripples ?? [])
    .filter((r) => r.error)
    .map((r) => ({
      source: r.retry > 0 ? `${r.ripple} ↻${r.retry}` : r.ripple,
      message: r.error as string,
      traceback: r.traceback,
    }));
  if (rippleErrs.length > 0) return rippleErrs;
  return run.error ? [{ source: 'Pond', message: run.error, traceback: run.traceback }] : [];
}

function StatusPill({ status }: { status: string }) {
  const c = STATUS_COLOR[status] ?? '#7e8ea3';
  return (
    <span style={{ color: c, border: `1px solid ${c}88`, background: `${c}18`, borderRadius: 5, padding: '2px 8px', fontSize: 11, fontWeight: 600 }}>
      {status}
    </span>
  );
}

function PersistField({ p }: { p: NonNullable<import('../lib/types').PondRun['persist']> }) {
  const ok = p.status === 'success';
  const dur = durationOf(p.startedAt, p.finishedAt);
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <span style={{ fontSize: 10, fontWeight: 600, color: '#64748b', letterSpacing: '0.06em', textTransform: 'uppercase' }}>
        Persisted
      </span>
      <span style={{ fontSize: 12, fontFamily: MONO, color: ok ? '#4ade80' : '#f87171' }}>
        {ok ? `✓ ${dur || 'done'}` : `✗ ${p.error || 'failed'}`}
      </span>
    </div>
  );
}

function Field({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <span style={{ fontSize: 10, fontWeight: 600, color: '#64748b', letterSpacing: '0.06em', textTransform: 'uppercase' }}>{label}</span>
      <span style={{ fontSize: 12, fontFamily: MONO, color: '#e2e8f0' }}>{value}</span>
    </div>
  );
}

function freshness(iso: string): string {
  const d = new Date(parseTs(iso));
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function RippleLine({ r, isRetry }: { r: RippleRun; isRetry: boolean }) {
  const c = STATUS_COLOR[r.status] ?? '#7e8ea3';
  const dur = durationOf(r.startedAt, r.finishedAt);
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '4px 0', paddingLeft: isRetry ? 16 : 0, borderBottom: '1px solid rgba(203, 213, 225, 0.06)' }}>
      <span style={{ width: 6, height: 6, borderRadius: '50%', background: c, flexShrink: 0 }} />
      <span style={{ flex: 1, minWidth: 0, fontSize: 12, fontWeight: 500, color: isRetry ? '#94a3b8' : '#e2e8f0', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
        {isRetry ? <span style={{ color: THEME_AMBER, fontFamily: MONO }}>{`↻${r.retry} `}</span> : null}{r.ripple}
      </span>
      <span style={{ color: c, fontSize: 11.5, fontWeight: 500 }}>{r.status}</span>
      <span style={{ color: '#94a3b8', fontFamily: MONO, fontSize: 11, width: 48, textAlign: 'right' }}>{dur || '—'}</span>
      <span style={{ color: '#64748b', fontFamily: MONO, fontSize: 11, width: 62, textAlign: 'right' }}>{clock(r.finishedAt ?? r.startedAt)}</span>
    </div>
  );
}

function Empty() {
  return (
    <div style={{ height: '100%', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 20 }}>
      <span style={{ color: '#64748b', fontSize: 12, textAlign: 'center', lineHeight: 1.6 }}>
        Select a run on the left to inspect its Ripples and outcome.
      </span>
    </div>
  );
}

const facts = (r: Record<string, unknown>) =>
  Object.entries(r).map(([k, v]) => `${k}=${typeof v === 'string' ? v : JSON.stringify(v)}`).join(', ');

function Reports({ run }: { run: PondRun }) {
  const [got, setGot] = useState<{ key: string; data: RunReports | null } | null>(null);
  const key = `${run.id}|${run.f}`;
  useEffect(() => {
    if (run.status !== 'success') return;
    let live = true;
    fetchRunReports(run.id, run.f)
      .then((data) => live && setGot({ key, data }))
      .catch(() => live && setGot({ key, data: null }));
    return () => {
      live = false;
    };
  }, [key, run.id, run.f, run.status]);
  const data = got?.key === key ? got.data : null;
  if (!data || (!data.reports && data.upstream.length === 0)) return null;
  return (
    <div style={{ marginTop: 14 }}>
      <div style={{ fontSize: 10, fontWeight: 600, color: '#64748b', letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: 4 }}>
        Reports
      </div>
      {data.reports && <div style={{ color: '#e2e8f0', fontFamily: MONO, fontSize: 11, wordBreak: 'break-word', marginBottom: 4 }}>{facts(data.reports)}</div>}
      {data.upstream.map((u) => (
        <div key={`${u.pond}|${u.f}`} style={{ color: '#94a3b8', fontFamily: MONO, fontSize: 11, wordBreak: 'break-word', padding: '2px 0' }}>
          <span style={{ color: '#64748b' }}>{u.pond} · {freshness(u.f)}</span> {facts(u.reports)}
        </div>
      ))}
    </div>
  );
}

export function RunDetail() {
  const run: PondRun | null = useLiveStore((s) => s.selectedRun);

  return (
    <div style={{ height: '100%', display: 'flex', flexDirection: 'column', background: '#0b0e14', fontFamily: SANS, minWidth: 0 }}>
      <div style={{ display: 'flex', alignItems: 'center', height: 32, boxSizing: 'border-box', padding: '0 12px', borderBottom: '1px solid rgba(203, 213, 225, 0.08)', fontSize: 10.5, fontWeight: 600, color: '#94a3b8', letterSpacing: '0.06em', textTransform: 'uppercase' }}>
        Run detail
      </div>

      {!run ? (
        <Empty />
      ) : (
        <div style={{ flex: 1, overflowY: 'auto', padding: '12px 14px', fontSize: 12, color: '#e2e8f0' }}>
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginBottom: 12 }}>
            <span style={{ fontSize: 14.5, fontWeight: 600, color: '#f8fafc', letterSpacing: '-0.01em' }}>{run.pond}</span>
            <span style={{ fontSize: 11, fontFamily: MONO, color: '#64748b' }}>v{run.version}</span>
            <span style={{ flex: 1 }} />
            <StatusPill status={run.status} />
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px 16px', marginBottom: 14 }}>
            <Field label="Freshness" value={freshness(run.f)} />
            <Field label="Duration" value={durationOf(run.startedAt, run.finishedAt) || '—'} />
            <Field label="Started" value={clock(run.startedAt)} />
            <Field label="Finished" value={clock(run.finishedAt)} />
            {run.peakMemoryBytes != null && (
              <Field
                label="Memory"
                value={
                  run.meanMemoryBytes != null && run.meanMemoryBytes !== run.peakMemoryBytes
                    ? `${formatBytes(run.peakMemoryBytes)} peak · ${formatBytes(run.meanMemoryBytes)} avg`
                    : `${formatBytes(run.peakMemoryBytes)} peak`
                }
              />
            )}
            {run.peakCpuPercent != null && (
              <Field
                label="CPU"
                value={
                  run.meanCpuPercent != null && run.meanCpuPercent !== run.peakCpuPercent
                    ? `${formatCpu(run.peakCpuPercent)} peak · ${formatCpu(run.meanCpuPercent)} avg`
                    : `${formatCpu(run.peakCpuPercent)} peak`
                }
              />
            )}
            {run.persist !== undefined && run.persist !== null && (
              <PersistField p={run.persist} />
            )}
          </div>

          {run.status === 'superseded' && run.supersededBy ? (
            <div style={{ color: '#94a3b8', fontSize: 11.5, marginBottom: 14 }}>
              Superseded by the Run at <span style={{ fontFamily: MONO }}>{freshness(run.supersededBy)}</span>, which did its work.
            </div>
          ) : null}

          <div style={{ fontSize: 10, fontWeight: 600, color: '#64748b', letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: 4 }}>
            Ripples
          </div>
          {run.ripples === undefined ? (
            <div style={{ color: '#64748b', fontSize: 11.5 }}>Loading…</div>
          ) : run.ripples.length === 0 ? (
            <div style={{ color: '#64748b', fontSize: 11.5 }}>No Ripple detail recorded for this Run.</div>
          ) : (
            run.ripples.map((r) => (
              <RippleLine key={`${r.ripple}-${r.retry}`} r={r} isRetry={r.retry > 0} />
            ))
          )}

          <Reports run={run} />

          {(() => {
            const errors = runErrors(run);
            return errors.length > 0 ? (
              <div style={{ marginTop: 14 }}>
                <div style={{ fontSize: 10, fontWeight: 600, color: '#64748b', letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: 4 }}>
                  {errors.length > 1 ? 'Errors' : 'Error'}
                </div>
                {errors.map((e, i) => (
                  <ErrorBox key={i} source={e.source} message={e.message} traceback={e.traceback} />
                ))}
              </div>
            ) : null;
          })()}
        </div>
      )}
    </div>
  );
}
