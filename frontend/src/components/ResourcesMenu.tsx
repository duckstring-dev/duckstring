'use client';

import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  fetchCatchmentResources, putCatchmentResources, type CatchmentResources,
} from '@/lib/api';
import { formatBytes, formatBytesInput, formatCpu, formatSlots, scopeLabel, slotsWord } from '@/lib/resources';
import { useLiveStore, atLeast, THEME_AMBER, THEME_BRAND, THEME_DANGER, THEME_RUNNING, THEME_SUCCESS } from '@/lib/store';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

const inputStyle: React.CSSProperties = {
  flex: 1,
  minWidth: 0,
  background: '#0e121a',
  border: '1px solid rgba(203, 213, 225, 0.16)',
  borderRadius: 6,
  color: '#e2e8f0',
  padding: '6px 9px',
  fontSize: 12.5,
  fontFamily: MONO,
  outline: 'none',
};

const btnStyle = (accent?: string, disabled = false): React.CSSProperties => ({
  background: accent ? `${accent}1a` : 'rgba(203, 213, 225, 0.06)',
  border: `1px solid ${accent ? `${accent}55` : 'rgba(203, 213, 225, 0.14)'}`,
  borderRadius: 6,
  color: accent ?? '#cbd5e1',
  padding: '6px 11px',
  fontSize: 12,
  fontWeight: 600,
  fontFamily: SANS,
  cursor: disabled ? 'not-allowed' : 'pointer',
  opacity: disabled ? 0.45 : 1,
  whiteSpace: 'nowrap',
});

export function ResourcesMenu({ onClose }: { onClose: () => void }) {
  const accessLevel = useLiveStore((s) => s.accessLevel);
  const canEdit = atLeast(accessLevel, 'full');
  const jumpToPond = useLiveStore((s) => s.jumpToPond);

  const [data, setData] = useState<CatchmentResources | null>(null);
  const [slotsInput, setSlotsInput] = useState('');
  const [budgetInput, setBudgetInput] = useState('');
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [savedMsg, setSavedMsg] = useState<string | null>(null);

  useEffect(() => {
    let seeded = false;
    const load = () =>
      fetchCatchmentResources().then(
        (res) => {
          setData(res);
          if (!seeded) {
            seeded = true;
            setSlotsInput(String(res.run_slots));
            setBudgetInput(formatBytesInput(res.memory_budget_bytes));
          }
          setErr(null);
        },
        (e) => setErr(e instanceof Error ? e.message : 'Failed to load resources'),
      );
    void load();
    const id = window.setInterval(() => void load(), 5000);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const apply = async (body: Parameters<typeof putCatchmentResources>[0], msg: string) => {
    setSaving(true);
    setErr(null);
    setSavedMsg(null);
    try {
      const updated = await putCatchmentResources(body);
      setData(updated);
      setSlotsInput(String(updated.run_slots));
      setBudgetInput(formatBytesInput(updated.memory_budget_bytes));
      setSavedMsg(msg);
      window.setTimeout(() => setSavedMsg(null), 2200);
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'Update failed');
    } finally {
      setSaving(false);
    }
  };

  const parsedSlots = Math.max(0, Number.parseInt(slotsInput, 10) || 0);
  const availForSlots = data
    ? Math.max(0, data.memory_budget_bytes - data.apps_reserved_bytes - data.records_reserved_bytes)
    : 0;
  const previewPerSlot = parsedSlots > 0 && availForSlots > 0 ? Math.floor(availForSlots / parsedSlots) : null;

  const activeEntries = data ? Object.entries(data.active_local) : [];
  const activeDucksMem = activeEntries
    .filter(([k]) => k !== '#records')
    .reduce((acc, [, v]) => acc + v.memory_bytes, 0);

  const physical = data?.host.physical_bytes || 1;
  const budgetPct = data ? Math.min(100, (data.memory_budget_bytes / physical) * 100) : 0;
  const appsPct = data ? Math.min(budgetPct, (data.apps_reserved_bytes / physical) * 100) : 0;
  const recordsPct = data ? Math.min(budgetPct - appsPct, (data.records_reserved_bytes / physical) * 100) : 0;
  const ducksPct = data ? Math.min(budgetPct - appsPct - recordsPct, (activeDucksMem / physical) * 100) : 0;

  const modal = (
    <div
      onClick={onClose}
      style={{
        position: 'fixed', inset: 0, zIndex: 1200, display: 'flex', alignItems: 'center', justifyContent: 'center',
        background: 'rgba(7, 9, 12, 0.78)', backdropFilter: 'blur(4px)', padding: 14, fontFamily: SANS,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          background: '#11161f', border: '1px solid rgba(203, 213, 225, 0.14)', borderRadius: 10,
          width: 'min(480px, 95vw)', maxHeight: '86dvh', display: 'flex', flexDirection: 'column',
          overflow: 'hidden', color: '#e2e8f0', boxShadow: '0 24px 60px rgba(0, 0, 0, 0.65)',
        }}
      >
        <div style={{
          display: 'flex', alignItems: 'center', gap: 10, padding: '12px 16px',
          borderBottom: '1px solid rgba(203, 213, 225, 0.08)', flexShrink: 0,
        }}>
          <span style={{ fontSize: 13.5, fontWeight: 600, color: '#f8fafc' }}>Resources</span>
          {data && (
            <span style={{ fontSize: 11, fontFamily: MONO, color: '#64748b' }}>
              {formatBytes(data.host.physical_bytes)} RAM · {data.host.cpu_count} cores
            </span>
          )}
          <button
            type="button"
            onClick={onClose}
            title="Close (Esc)"
            style={{
              marginLeft: 'auto', background: 'transparent', border: '1px solid rgba(203, 213, 225, 0.14)',
              borderRadius: 5, color: '#94a3b8', fontSize: 12, lineHeight: 1, padding: '4px 8px', cursor: 'pointer',
            }}
          >
            ✕
          </button>
        </div>

        <div style={{ overflowY: 'auto', padding: 16, display: 'flex', flexDirection: 'column', gap: 16 }}>
          {!data ? (
            <div style={{ fontSize: 12, color: '#64748b', padding: '16px 0', textAlign: 'center' }}>
              {err ?? 'Loading…'}
            </div>
          ) : (
            <>
              {/* Live machine & slot bar */}
              <div style={{
                background: '#0b0e14', border: '1px solid rgba(203, 213, 225, 0.08)',
                borderRadius: 8, padding: 12, display: 'flex', flexDirection: 'column', gap: 10,
              }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', fontSize: 11 }}>
                  <span style={{ color: '#94a3b8', fontWeight: 600, letterSpacing: '0.05em', textTransform: 'uppercase', fontSize: 10 }}>
                    Memory budget
                  </span>
                  <span style={{ fontFamily: MONO, color: '#e2e8f0' }}>
                    {formatBytes(data.memory_budget_bytes)}
                    <span style={{ color: '#64748b' }}> / {formatBytes(data.host.physical_bytes)}</span>
                  </span>
                </div>

                {/* Stacked bar relative to physical RAM */}
                <div style={{
                  height: 8, borderRadius: 4, background: 'rgba(203, 213, 225, 0.07)',
                  overflow: 'hidden', display: 'flex', position: 'relative',
                }}>
                  <div style={{ width: `${appsPct}%`, background: '#a78bfa' }} title="Apps reserved" />
                  <div style={{ width: `${recordsPct}%`, background: THEME_AMBER }} title="Records PostgreSQL" />
                  <div style={{ width: `${ducksPct}%`, background: THEME_BRAND }} title="Active Ducks" />
                  <div
                    style={{
                      width: `${Math.max(0, budgetPct - appsPct - recordsPct - ducksPct)}%`,
                      background: 'rgba(6, 196, 230, 0.16)',
                    }}
                    title="Available budget"
                  />
                </div>

                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 8, fontSize: 11 }}>
                  <div>
                    <div style={{ fontSize: 9.5, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Slots</div>
                    <div style={{ fontFamily: MONO, color: '#e2e8f0', marginTop: 2 }}>
                      {data.run_slots > 0 ? `${formatSlots(data.slots_used)} / ${data.run_slots}` : 'unlimited'}
                    </div>
                  </div>
                  <div>
                    <div style={{ fontSize: 9.5, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Per slot</div>
                    <div style={{ fontFamily: MONO, color: '#e2e8f0', marginTop: 2 }}>
                      {data.slot_bytes ? formatBytes(data.slot_bytes) : '—'}
                    </div>
                  </div>
                  <div>
                    <div style={{ fontSize: 9.5, color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Host CPU</div>
                    <div style={{ fontFamily: MONO, color: '#e2e8f0', marginTop: 2 }}>
                      {formatCpu(data.host.host_cpu_percent)}
                    </div>
                  </div>
                </div>

                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 12px', fontSize: 10.5, color: '#94a3b8', fontFamily: MONO }}>
                  <span><span style={{ color: THEME_BRAND }}>●</span> Ducks {formatBytes(activeDucksMem)}</span>
                  {data.apps_reserved_bytes > 0 && (
                    <span><span style={{ color: '#a78bfa' }}>●</span> Apps {formatBytes(data.apps_reserved_bytes)}</span>
                  )}
                  {data.records_reserved_bytes > 0 && (
                    <span><span style={{ color: THEME_AMBER }}>●</span> Records {formatBytes(data.records_reserved_bytes)}</span>
                  )}
                  {data.host.host_used_bytes != null && (
                    <span style={{ color: '#64748b' }}>Host used {formatBytes(data.host.host_used_bytes)}</span>
                  )}
                </div>
              </div>

              {/* Editable settings */}
              <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: 5 }}>
                    <span style={{ fontSize: 11, fontWeight: 600, color: '#cbd5e1' }}>
                      Concurrency (run slots)
                      {data.run_slots_overridden && (
                        <span style={{ marginLeft: 6, fontSize: 9.5, color: THEME_BRAND, fontWeight: 500 }}>override</span>
                      )}
                    </span>
                    <span style={{ fontSize: 10.5, fontFamily: MONO, color: '#64748b' }}>
                      {parsedSlots === 0
                        ? 'gate disabled'
                        : previewPerSlot
                          ? `${formatBytes(previewPerSlot)} / slot`
                          : ''}
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <input
                      type="number"
                      min={0}
                      step={1}
                      disabled={!canEdit || saving}
                      value={slotsInput}
                      onChange={(e) => setSlotsInput(e.target.value)}
                      style={inputStyle}
                    />
                    {canEdit && (
                      <>
                        <button
                          type="button"
                          disabled={saving}
                          onClick={() => void apply({ run_slots: parsedSlots }, 'Run slots updated')}
                          style={btnStyle(THEME_BRAND, saving)}
                        >
                          Set
                        </button>
                        {data.run_slots_overridden && (
                          <button
                            type="button"
                            disabled={saving}
                            onClick={() => void apply({ reset_run_slots: true }, 'Reset to default')}
                            style={btnStyle(undefined, saving)}
                          >
                            Reset
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </div>

                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: 5 }}>
                    <span style={{ fontSize: 11, fontWeight: 600, color: '#cbd5e1' }}>
                      Memory budget
                      {data.memory_budget_overridden && (
                        <span style={{ marginLeft: 6, fontSize: 9.5, color: THEME_BRAND, fontWeight: 500 }}>override</span>
                      )}
                    </span>
                    <span style={{ fontSize: 10.5, fontFamily: MONO, color: '#64748b' }}>
                      auto {formatBytes(data.auto_memory_budget_bytes)}
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <input
                      type="text"
                      disabled={!canEdit || saving}
                      value={budgetInput}
                      placeholder={formatBytesInput(data.auto_memory_budget_bytes)}
                      onChange={(e) => setBudgetInput(e.target.value)}
                      style={inputStyle}
                    />
                    {canEdit && (
                      <>
                        <button
                          type="button"
                          disabled={saving || !budgetInput.trim()}
                          onClick={() => void apply({ memory_budget: budgetInput.trim() }, 'Memory budget updated')}
                          style={btnStyle(THEME_BRAND, saving || !budgetInput.trim())}
                        >
                          Set
                        </button>
                        {data.memory_budget_overridden && (
                          <button
                            type="button"
                            disabled={saving}
                            onClick={() => void apply({ reset_memory_budget: true }, 'Reset to auto')}
                            style={btnStyle(undefined, saving)}
                          >
                            Auto
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </div>
              </div>

              {err && <div style={{ fontSize: 11.5, color: THEME_DANGER }}>{err}</div>}
              {savedMsg && <div style={{ fontSize: 11.5, color: THEME_SUCCESS }}>{savedMsg}</div>}

              {/* Queued Ponds waiting for memory slots */}
              {data.waiting.length > 0 && (
                <div>
                  <div style={{ fontSize: 10, fontWeight: 600, color: THEME_AMBER, letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: 6 }}>
                    Waiting for memory ({data.waiting.length})
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                    {data.waiting.map((w, idx) => (
                      <button
                        key={w.id}
                        type="button"
                        onClick={() => { jumpToPond(w.id); onClose(); }}
                        style={{
                          display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                          background: 'rgba(245, 158, 11, 0.08)', border: '1px solid rgba(245, 158, 11, 0.25)',
                          borderRadius: 6, padding: '6px 9px', color: '#e2e8f0', fontSize: 12, cursor: 'pointer',
                        }}
                      >
                        <span>#{idx + 1} {w.pond}</span>
                        <span style={{ fontFamily: MONO, fontSize: 11, color: THEME_AMBER }}>
                          needs {formatSlots(w.need)} {slotsWord(w.need)}
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Active local processes */}
              {activeEntries.length > 0 && (
                <div>
                  <div style={{ fontSize: 10, fontWeight: 600, color: '#64748b', letterSpacing: '0.06em', textTransform: 'uppercase', marginBottom: 6 }}>
                    Active on this machine
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                    {activeEntries.map(([scope, st]) => (
                      <div
                        key={scope}
                        style={{
                          display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                          background: '#0b0e14', border: '1px solid rgba(203, 213, 225, 0.07)',
                          borderRadius: 6, padding: '5px 9px', fontSize: 11.5,
                        }}
                      >
                        <span style={{ color: scope === '#records' ? THEME_AMBER : '#e2e8f0', fontWeight: 500 }}>
                          {scopeLabel(scope)}
                        </span>
                        <span style={{ fontFamily: MONO, fontSize: 11, color: '#94a3b8' }}>
                          <span style={{ color: THEME_RUNNING }}>{formatBytes(st.memory_bytes)}</span>
                          <span style={{ color: '#475569' }}> · </span>
                          {formatCpu(st.cpu_percent)} CPU
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );

  return typeof document !== 'undefined' ? createPortal(modal, document.body) : null;
}
