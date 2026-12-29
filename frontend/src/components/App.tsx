'use client';

import { useEffect, useState, useSyncExternalStore } from 'react';
import { useLiveStore } from '@/lib/store';
import { BATCH_OPS, stripHashKey, type BatchOp } from '@/lib/api';
import { useIsMobile, useIsShort } from '@/lib/useIsMobile';
import { DagCanvas } from './DagCanvas';
import { Sidebar, TracePanel } from './Sidebar';
import { RunHistory } from './RunHistory';
import { RunDetail } from './RunDetail';
import { AppInstances } from './AppInstances';
import { DataViewerModal } from './DataViewerModal';
import { ConfirmDialog } from './ConfirmDialog';
import { TopBar } from './OptionsMenu';

const POLL_MS = 1000;

// Shown when the Catchment answers 401 (it was started with --key / --generate-key). The key is
// handed to the Catchment, which keeps it in an httponly cookie for this browser; a refused key
// leaves the prompt up.
function KeyPrompt() {
  const submitApiKey = useLiveStore((s) => s.submitApiKey);
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    if (!value.trim() || busy) return;
    setBusy(true);
    try {
      await submitApiKey(value);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{
      position: 'fixed', inset: 0, zIndex: 1000, display: 'flex', alignItems: 'center',
      justifyContent: 'center', background: 'rgba(9, 9, 11, 0.85)', backdropFilter: 'blur(2px)',
    }}>
      <div style={{
        background: '#101014', border: '1px solid #27272a', borderRadius: 8, padding: '22px 26px',
        width: 360, maxWidth: '90vw', display: 'flex', flexDirection: 'column', gap: 12,
      }}>
        <div style={{ fontSize: 13, fontWeight: 700, color: '#e4e4e7' }}>API key required</div>
        <div style={{ fontSize: 12, color: '#a1a1aa', lineHeight: 1.5 }}>
          This Catchment was started with an API key. Enter it to connect; it is stored in this
          browser only.
        </div>
        <input
          type="password"
          autoFocus
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter') void submit(); }}
          placeholder="API key"
          style={{
            background: '#18181b', border: '1px solid #3f3f46', borderRadius: 5, padding: '8px 10px',
            color: '#e4e4e7', fontSize: 13, fontFamily: 'inherit', outline: 'none',
          }}
        />
        <button
          onClick={() => void submit()}
          disabled={!value.trim() || busy}
          style={{
            background: '#06c4e6', border: 'none', borderRadius: 5, padding: '8px 10px',
            color: '#09090b', fontSize: 13, fontWeight: 700, cursor: 'pointer',
            opacity: !value.trim() || busy ? 0.5 : 1, fontFamily: 'inherit',
          }}
        >
          {busy ? 'Connecting…' : 'Connect'}
        </button>
      </div>
    </div>
  );
}

// Mobile: the run panels collapse into a bottom sheet (RunHistory stacked over RunDetail)
// behind a header bar, so the canvas keeps the screen until runs are wanted.
function MobileRunsPanel() {
  const [open, setOpen] = useState(false);
  const selectedRun = useLiveStore((s) => s.selectedRun);
  const appId = useSelectedApp();
  return (
    <div style={{ borderTop: '1px solid #27272a', background: '#0c0c10', flexShrink: 0, display: 'flex', flexDirection: 'column' }}>
      <div
        onClick={() => setOpen((v) => !v)}
        style={{ display: 'flex', alignItems: 'center', padding: '8px 14px', cursor: 'pointer', userSelect: 'none', flexShrink: 0 }}
      >
        <span style={{ fontSize: 11, fontWeight: 700, color: '#a1a1aa', letterSpacing: '0.08em' }}>
          {open ? '▾' : '▸'} {appId ? 'INSTANCES' : 'RUNS'}
        </span>
      </div>
      {open && (
        // Fixed height so both sheets open can't push past a short phone's screen;
        // history and detail split it evenly (each scrolls internally).
        appId ? (
          <div style={{ height: '40dvh', minHeight: 0, borderTop: '1px solid #27272a' }}>
            <AppInstances pondId={appId} vertical />
          </div>
        ) : (
        <div style={{ display: 'flex', flexDirection: 'column', height: '40dvh', minHeight: 0 }}>
          <div style={{ flex: 1, minHeight: 0, borderTop: '1px solid #27272a' }}>
            <RunHistory />
          </div>
          {selectedRun && (
            <div style={{ flex: 1, minHeight: 0, borderTop: '1px solid #27272a' }}>
              <RunDetail />
            </div>
          )}
        </div>
        )
      )}
    </div>
  );
}

// A short screen (a phone held landscape) keeps the desktop layout, but the bottom panels fold behind a bar,
// closed to start, so the canvas has the screen; open, they take at most half of it.
function ShortBottom({ label, children }: { label: string; children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div style={{ borderTop: '1px solid #27272a', background: '#0c0c10', flexShrink: 0, display: 'flex', flexDirection: 'column' }}>
      <div
        onClick={() => setOpen((v) => !v)}
        style={{ display: 'flex', alignItems: 'center', padding: '6px 14px', cursor: 'pointer', userSelect: 'none', flexShrink: 0 }}
      >
        <span style={{ fontSize: 11, fontWeight: 700, color: '#a1a1aa', letterSpacing: '0.08em' }}>
          {open ? '▾' : '▸'} {label}
        </span>
      </div>
      {open && <div style={{ height: '50dvh', minHeight: 0, display: 'flex', borderTop: '1px solid #27272a' }}>{children}</div>}
    </div>
  );
}

// The selected node when it's an App: the bottom panel shows its instances and log in place of runs.
function useSelectedApp(): string | null {
  return useLiveStore((s) => (s.selectedPondId && !s.selectedRippleId && s.ponds[s.selectedPondId]?.isApp
    ? s.selectedPondId : null));
}

// Cyan is the default accent for the Selector (the Duckstring brand colour, used wherever there is no
// semantic reason for another). Destructive/irreversible ops keep red — that reason exists.
const BRAND = '#06c4e6';

// Operation metadata: label + a short blurb (shown on the button's second line so an unfamiliar operator
// knows what each does), `warn` (destructive → red accent) and `irreversible` (needs the typed confirm).
const OP_META: Record<BatchOp, { label: string; blurb: string; warn?: boolean; irreversible?: boolean }> = {
  kill: { label: 'Kill', blurb: 'Stop The Duck', warn: true },
  sleep: { label: 'Sleep', blurb: 'Cancel Demand' },
  reset: { label: 'Reset', blurb: 'Erase Data & State', warn: true, irreversible: true },
  wipe: { label: 'Wipe', blurb: 'Clear Run History', warn: true, irreversible: true },
  remove: { label: 'Remove', blurb: 'Retire The Pond', warn: true, irreversible: true },
  clear: { label: 'Clear', blurb: 'Clear Failures' },
  repair: { label: 'Repair', blurb: 'Rebuild Now' },
  rebuild: { label: 'Rebuild', blurb: 'Rebuild Next Run' },
};

const bannerBtn = (bg: string, disabled = false): React.CSSProperties => ({
  background: bg, border: 'none', borderRadius: 5, padding: '6px 12px', color: '#0a0a0a',
  fontSize: 12, fontWeight: 700, cursor: disabled ? 'default' : 'pointer', fontFamily: 'inherit',
  opacity: disabled ? 0.5 : 1,
});

// The Selector toolbar — a two-phase top banner (Pond Actions). Phase 1: pick a set of Ponds on the
// canvas (All / Tree / Between / Downstream / Clear). Phase 2: pick the operations to apply; irreversible
// ones (reset/wipe/remove) gate behind typing the catchment name. The server applies them in precedence
// order and returns per-Pond errors (surfaced here).
function SelectorBanner() {
  const mode = useLiveStore((s) => s.selectorMode);
  const phase = useLiveStore((s) => s.selectorPhase);
  const scope = useLiveStore((s) => s.selectorScope);
  const ops = useLiveStore((s) => s.selectorOps);
  const error = useLiveStore((s) => s.selectorError);
  const ponds = useLiveStore((s) => s.ponds);
  const pondInfo = useLiveStore((s) => s.pondInfo);
  const catchmentName = useLiveStore((s) => s.catchment?.name ?? null);
  const selectAll = useLiveStore((s) => s.selectAll);
  const selectTree = useLiveStore((s) => s.selectTree);
  const selectBetween = useLiveStore((s) => s.selectBetween);
  const addDownstream = useLiveStore((s) => s.addDownstream);
  const clearScope = useLiveStore((s) => s.clearSelectorScope);
  const setPhase = useLiveStore((s) => s.setSelectorPhase);
  const toggleOp = useLiveStore((s) => s.toggleOp);
  const submitBatch = useLiveStore((s) => s.submitBatch);
  const cancel = useLiveStore((s) => s.exitSelector);
  const [confirming, setConfirming] = useState(false);
  const isMobile = useIsMobile();

  if (!mode) return null;

  const ordered = BATCH_OPS.filter((o) => ops.includes(o));
  const needsConfirm = ordered.some((o) => OP_META[o].irreversible);

  const apply = () => {
    if (ordered.length === 0) return;
    if (needsConfirm) setConfirming(true);
    else void submitBatch(null);
  };

  const opDisabled = (op: BatchOp): boolean => {
    if (op === 'repair') return ops.includes('remove') || ops.includes('reset');
    if (op === 'reset') return ops.includes('remove'); // locked on by Remove
    return false;
  };

  return (
    <div style={{
      display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 10, padding: '8px 14px',
      background: '#06141a', borderBottom: `1px solid ${BRAND}`, color: '#7dd3e8', fontSize: 12,
    }}>
      <span style={{ fontWeight: 700 }}>Pond Actions</span>

      {phase === 'select' ? (
        <>
          <span style={{ color: '#a1a1aa' }}>
            Click Ponds, or use a helper · <b style={{ color: '#e4e4e7' }}>{scope.length}</b> selected
          </span>
          <div style={{ display: 'flex', gap: 6 }}>
            <button style={bannerBtn('#52525b')} onClick={() => selectAll()}>All</button>
            <button style={bannerBtn('#52525b', scope.length === 0)} disabled={scope.length === 0} onClick={() => selectTree()}>Tree</button>
            <button style={bannerBtn('#52525b', scope.length === 0)} disabled={scope.length === 0} onClick={() => selectBetween()}>Between</button>
            <button style={bannerBtn('#52525b', scope.length === 0)} disabled={scope.length === 0} onClick={() => addDownstream()}>Downstream</button>
            <button style={bannerBtn('#52525b', scope.length === 0)} disabled={scope.length === 0} onClick={() => clearScope()}>Clear</button>
          </div>
          {error && <span style={{ color: '#ef4444' }}>{error}</span>}
          <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
            <button style={bannerBtn(BRAND, scope.length === 0)} disabled={scope.length === 0} onClick={() => setPhase('ops')}>
              Choose actions →
            </button>
            <button style={bannerBtn('#71717a')} onClick={() => cancel()}>Cancel</button>
          </div>
        </>
      ) : (
        <>
          <span style={{ color: '#a1a1aa' }}>
            Apply to <b style={{ color: '#e4e4e7' }}>{scope.length}</b> Pond{scope.length === 1 ? '' : 's'} ·
          </span>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, width: isMobile ? '100%' : undefined, flexDirection: isMobile ? 'column' : 'row' }}>
            {BATCH_OPS.map((op) => {
              const on = ops.includes(op);
              const disabled = opDisabled(op);
              const m = OP_META[op];
              const accent = on ? (m.warn ? '#ef4444' : BRAND) : '#3f3f46';
              const muted = disabled && !on; // precluded by another selection — clearly greyed out
              const lockedOn = disabled && on; // auto-selected (Reset under Remove)
              return (
                <button
                  key={op}
                  onClick={() => !disabled && toggleOp(op)}
                  disabled={disabled}
                  title={lockedOn ? 'Auto-selected — implied by another action' : disabled ? 'Not available with the current selection' : undefined}
                  style={{
                    // Mobile: one wide row per action, single line "Label: Blurb". Desktop: compact
                    // two-line chips that wrap.
                    display: 'flex', flexDirection: isMobile ? 'row' : 'column',
                    alignItems: isMobile ? 'baseline' : 'flex-start', gap: isMobile ? 6 : 1,
                    width: isMobile ? '100%' : undefined, boxSizing: 'border-box',
                    padding: isMobile ? '7px 11px' : '3px 9px', borderRadius: 5, fontFamily: 'inherit', textAlign: 'left',
                    cursor: disabled ? (lockedOn ? 'default' : 'not-allowed') : 'pointer',
                    border: `1px solid ${muted ? '#27272a' : accent}`,
                    color: on ? accent : muted ? '#52525b' : '#a1a1aa',
                    background: on ? (m.warn ? '#ef444414' : '#06c4e614') : muted ? '#18181b55' : 'transparent',
                    opacity: muted ? 0.5 : 1,
                  }}
                >
                  <span style={{ fontSize: isMobile ? 13 : 11, fontWeight: 600 }}>{m.label}{lockedOn ? ' 🔒' : ''}{isMobile ? ':' : ''}</span>
                  <span style={{ fontSize: isMobile ? 12 : 9, color: on ? accent : muted ? '#3f3f46' : '#71717a', opacity: 0.9 }}>{m.blurb}</span>
                </button>
              );
            })}
          </div>
          {error && <span style={{ color: '#ef4444' }}>{error}</span>}
          <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
            <button style={bannerBtn('#52525b')} onClick={() => setPhase('select')}>← Back</button>
            <button style={bannerBtn(BRAND, ordered.length === 0)} disabled={ordered.length === 0} onClick={apply}>
              Apply {ordered.length > 0 ? `(${ordered.map((o) => OP_META[o].label).join(', ')})` : ''}
            </button>
            <button style={bannerBtn('#71717a')} onClick={() => cancel()}>Cancel</button>
          </div>
          {confirming && (
            <ConfirmDialog
              opts={{
                title: 'Confirm irreversible actions',
                body:
                  `Apply ${ordered.map((o) => OP_META[o].label).join(', ')} to these ${scope.length} ` +
                  `Pond${scope.length === 1 ? '' : 's'} — includes irreversible actions that cannot be undone:`,
                details: (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                    {[...scope].sort().map((id) => {
                      const p = ponds[id];
                      const version = pondInfo[id]?.version ?? id.split('@')[1];
                      return (
                        <div key={id} style={{ fontSize: 12, color: '#d4d4d8', whiteSpace: 'nowrap' }}>
                          {p ? `${p.name}@${version}` : id}
                        </div>
                      );
                    })}
                  </div>
                ),
                confirmLabel: 'Apply',
                requireTyped: catchmentName || 'confirm',
                action: async () => { await submitBatch(catchmentName || 'confirm'); },
              }}
              onClose={() => setConfirming(false)}
            />
          )}
        </>
      )}
    </div>
  );
}

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const BOTTOM_H_KEY = 'duckstring.bottomHeight';
const BOTTOM_OPEN_KEY = 'duckstring.bottomOpen';

function loadBottomHeight(): number {
  try {
    const v = Number(window.localStorage.getItem(BOTTOM_H_KEY));
    if (v >= 140 && v <= 520) return v;
  } catch {}
  return 240;
}

const noSubscription = () => () => {};

function loadBottomOpen(): boolean {
  try {
    const v = window.localStorage.getItem(BOTTOM_OPEN_KEY);
    if (v === '0') return false;
  } catch {}
  return true;
}

export function App() {
  const refresh = useLiveStore((s) => s.refresh);
  const needsKey = useLiveStore((s) => s.needsKey);
  const failedCount = useLiveStore((s) =>
    Object.values(s.pondViews).filter((v) => v.status === 'failed' || v.status === 'killed').length,
  );
  const isMobile = useIsMobile();
  const isShort = useIsShort();
  const appId = useSelectedApp();
  // The desktop bottom panel's saved state: the defaults while prerendered and hydrating, then what this browser
  // saved, until changed here.
  const hydrated = useSyncExternalStore(noSubscription, () => true, () => false);
  const savedOpen = useSyncExternalStore(noSubscription, loadBottomOpen, () => true);
  const savedHeight = useSyncExternalStore(noSubscription, loadBottomHeight, () => 240);
  const [openChoice, setOpenChoice] = useState<boolean | null>(null);
  const [heightChoice, setBottomHeight] = useState<number | null>(null);
  const bottomOpen = openChoice ?? savedOpen;
  const bottomHeight = heightChoice ?? savedHeight;

  const toggleBottom = () => {
    const next = !bottomOpen;
    setOpenChoice(next);
    try { window.localStorage.setItem(BOTTOM_OPEN_KEY, next ? '1' : '0'); } catch {}
  };

  const startResize = (e: React.MouseEvent) => {
    e.preventDefault();
    const startY = e.clientY;
    const startH = bottomHeight;
    const onMove = (ev: MouseEvent) => {
      const next = Math.max(140, Math.min(520, Math.round(startH + (startY - ev.clientY))));
      setBottomHeight(next);
    };
    const onUp = (ev: MouseEvent) => {
      const finalH = Math.max(140, Math.min(520, Math.round(startH + (startY - ev.clientY))));
      try { window.localStorage.setItem(BOTTOM_H_KEY, String(finalH)); } catch {}
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
  };

  const panelHeight = isShort ? '100%' : bottomHeight;
  const bottom = appId ? (
        <div style={{ display: 'flex', flex: isShort ? 1 : undefined, height: panelHeight, minHeight: 0 }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <AppInstances pondId={appId} />
          </div>
          <div style={{ width: 320, minWidth: 320, borderLeft: '1px solid rgba(255, 255, 255, 0.08)' }}>
            <TracePanel />
          </div>
        </div>
  ) : (
        <div style={{ display: 'flex', flex: isShort ? 1 : undefined, height: panelHeight, minHeight: 0 }}>
          <div style={{ flex: 1, minWidth: 0, borderRight: '1px solid rgba(255, 255, 255, 0.08)' }}>
            <RunHistory />
          </div>
          <div style={{ flex: 1, minWidth: 0 }}>
            <RunDetail />
          </div>
          <div style={{ width: 320, minWidth: 320, borderLeft: '1px solid rgba(255, 255, 255, 0.08)' }}>
            <TracePanel />
          </div>
        </div>
  );

  useEffect(() => stripHashKey(), []);

  useEffect(() => {
    // Long-poll loop: refresh() holds (via /api/status?since=) until the engine state changes, then
    // resolves at once, so the UI tracks state changes instantly rather than on a fixed timer.
    let alive = true;
    (async () => {
      while (alive) {
        await refresh();
        if (!alive) break;
        await new Promise((r) => setTimeout(r, useLiveStore.getState().connected ? 100 : POLL_MS));
      }
    })();
    void useLiveStore.getState().refreshCloud();
    return () => {
      alive = false;
    };
  }, [refresh]);

  if (!hydrated) {
    return <div className="ds-app" style={{ width: '100%', background: '#07090c' }} />;
  }

  return (
    <div className="ds-app" style={{ display: 'flex', flexDirection: 'column', width: '100%', overflow: 'hidden', background: '#07090c', fontFamily: SANS }}>
      {needsKey && <KeyPrompt />}
      <DataViewerModal />
      {isMobile && <TopBar />}
      <SelectorBanner />
      <div style={{ display: 'flex', flexDirection: isMobile ? 'column' : 'row', flex: 1, minHeight: 0 }}>
        <div style={{ flex: 1, minWidth: 0, minHeight: 0 }}>
          <DagCanvas />
        </div>
        <Sidebar mobile={isMobile} short={isShort && !isMobile} />
      </div>
      {isMobile ? (
        <MobileRunsPanel />
      ) : isShort ? (
        <ShortBottom label={appId ? 'INSTANCES' : 'RUNS'}>{bottom}</ShortBottom>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', flexShrink: 0, background: '#0b0e14', borderTop: '1px solid rgba(203, 213, 225, 0.1)' }}>
          {bottomOpen && (
            <div
              onMouseDown={startResize}
              title="Drag to resize"
              style={{
                height: 4,
                cursor: 'ns-resize',
                background: 'transparent',
                marginTop: -2,
                zIndex: 5,
              }}
            />
          )}
          <div
            onClick={toggleBottom}
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              height: 28,
              padding: '0 12px',
              background: '#0e121a',
              borderBottom: bottomOpen ? '1px solid rgba(203, 213, 225, 0.08)' : 'none',
              cursor: 'pointer',
              userSelect: 'none',
            }}
          >
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 10.5, fontWeight: 600, color: '#71717a', letterSpacing: '0.07em', textTransform: 'uppercase' }}>
              <span>{bottomOpen ? '▾' : '▸'}</span>
              <span>{appId ? 'App Instances & Resources' : 'Runs, Timing & Resources'}</span>
              {!bottomOpen && failedCount > 0 && (
                <span style={{ color: '#f87171', fontWeight: 600, textTransform: 'none', letterSpacing: 0 }}>
                  · {failedCount} failed
                </span>
              )}
            </span>
            <span style={{ fontSize: 10, color: '#52525b' }}>
              {bottomOpen ? 'Hide' : 'Show'}
            </span>
          </div>
          {bottomOpen && bottom}
        </div>
      )}
    </div>
  );
}
