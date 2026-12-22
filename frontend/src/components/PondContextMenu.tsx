'use client';

import { useEffect, useRef } from 'react';
import { useLiveStore, atLeast, THEME_BRAND, THEME_DANGER, THEME_DEMAND, THEME_SUCCESS } from '@/lib/store';
import { openApp } from '@/lib/api';
import type { PondId } from '@/lib/types';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

export interface ContextMenuState {
  pondId: PondId;
  x: number;
  y: number;
}

export function PondContextMenu({
  menu,
  onClose,
}: {
  menu: ContextMenuState | null;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const pond = useLiveStore((s) => (menu ? s.ponds[menu.pondId] : null));
  const info = useLiveStore((s) => (menu ? s.pondInfo[menu.pondId] : null));
  const rippleIds = useLiveStore((s) => (menu ? s.pondRippleIds[menu.pondId] : null));
  const collapsed = useLiveStore((s) => (menu ? !!s.collapsedPonds[menu.pondId] : false));
  const accessLevel = useLiveStore((s) => s.accessLevel);

  const selectPond = useLiveStore((s) => s.selectPond);
  const toggleCollapse = useLiveStore((s) => s.toggleCollapse);
  const openDataViewer = useLiveStore((s) => s.openDataViewer);
  const refreshNow = useLiveStore((s) => s.refreshNow);
  const force = useLiveStore((s) => s.force);
  const wake = useLiveStore((s) => s.wake);
  const sleep = useLiveStore((s) => s.sleep);
  const kill = useLiveStore((s) => s.kill);
  const restartApp = useLiveStore((s) => s.restartApp);
  const clearFailure = useLiveStore((s) => s.clearFailure);
  const rebuildPond = useLiveStore((s) => s.rebuildPond);

  useEffect(() => {
    if (!menu) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('mousedown', onDown);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('mousedown', onDown);
      window.removeEventListener('keydown', onKey);
    };
  }, [menu, onClose]);

  if (!menu || !pond) return null;

  const canDemand = atLeast(accessLevel, 'demand');
  const canControl = atLeast(accessLevel, 'full');
  const halted = !!info && (info.isFailed || info.isKilled || info.isBlocked);
  const hasRipples = (rippleIds?.length ?? 0) > 0;
  const hasData = pond.isApp
    ? !!(info?.app && (info.app.records || info.app.media) && info.app.dataState)
    : !!(info?.hasTables || info?.hasObjects);

  // Keep menu inside viewport
  const left = typeof window !== 'undefined' ? Math.min(menu.x, window.innerWidth - 220) : menu.x;
  const top = typeof window !== 'undefined' ? Math.min(menu.y, window.innerHeight - 320) : menu.y;

  const itemBtn = (color = '#e4e4e7'): React.CSSProperties => ({
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    width: '100%',
    padding: '6px 10px',
    border: 'none',
    borderRadius: 6,
    background: 'transparent',
    color,
    fontSize: 12,
    fontWeight: 500,
    fontFamily: SANS,
    cursor: 'pointer',
    textAlign: 'left',
  });

  const run = (fn: () => void) => {
    fn();
    onClose();
  };

  return (
    <div
      ref={ref}
      style={{
        position: 'fixed',
        left,
        top,
        zIndex: 1300,
        width: 204,
        background: '#111114',
        border: '1px solid rgba(255, 255, 255, 0.12)',
        borderRadius: 9,
        padding: 5,
        boxShadow: '0 16px 40px rgba(0, 0, 0, 0.7)',
        fontFamily: SANS,
      }}
    >
      <div style={{ padding: '4px 10px 6px', borderBottom: '1px solid rgba(255, 255, 255, 0.06)', marginBottom: 4 }}>
        <div style={{ fontSize: 12, fontWeight: 600, color: '#fafafa', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {pond.name}
        </div>
        {info && (
          <div style={{ fontSize: 10, fontFamily: MONO, color: '#71717a' }}>
            {pond.isApp ? 'app' : pond.kind} · v{info.version}
          </div>
        )}
      </div>

      {!pond.isSpout && !pond.isDraw && !pond.isCopy && canDemand && !halted && (
        <button className="ds-ctx-item" style={itemBtn(THEME_DEMAND)} onClick={() => run(() => void refreshNow(pond.id))}>
          <span>Refresh Now</span>
        </button>
      )}

      {pond.isApp && info?.app && (
        <button className="ds-ctx-item" style={itemBtn(THEME_BRAND)} onClick={() => run(() => openApp(info.app!.path))}>
          <span>Open App</span>
          <span style={{ fontSize: 10, color: '#71717a' }}>↗</span>
        </button>
      )}

      {hasData && (
        <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => openDataViewer(pond.id))}>
          <span>{pond.isApp ? 'View Records & Media' : 'View Data'}</span>
        </button>
      )}

      {hasRipples && (
        <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => toggleCollapse(pond.id))}>
          <span>{collapsed ? 'Expand Ripples' : 'Collapse Ripples'}</span>
          <span style={{ fontFamily: MONO, fontSize: 10, color: '#71717a' }}>E</span>
        </button>
      )}

      <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => selectPond(pond.id))}>
        <span>Inspect in Sidebar</span>
      </button>

      {canControl && !pond.isSpout && (
        <>
          <div style={{ height: 1, background: 'rgba(255, 255, 255, 0.06)', margin: '4px 4px' }} />
          {info?.isFailed && (
            <button className="ds-ctx-item" style={itemBtn(THEME_SUCCESS)} onClick={() => run(() => void clearFailure(pond.id))}>
              <span>Clear Failure</span>
            </button>
          )}
          {pond.isApp ? (
            <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => void restartApp(pond.id))}>
              <span>Restart App</span>
            </button>
          ) : (
            <>
              <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => void force(pond.id))}>
                <span>Force Run</span>
              </button>
              <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => void wake(pond.id))}>
                <span>Wake</span>
              </button>
              <button className="ds-ctx-item" style={itemBtn()} onClick={() => run(() => void rebuildPond(pond.id, info?.rebuildPending))}>
                <span>{info?.rebuildPending ? 'Cancel Rebuild' : 'Rebuild Next Run'}</span>
              </button>
              <button className="ds-ctx-item" style={itemBtn('#fca5a5')} onClick={() => run(() => void sleep(pond.id))}>
                <span>Sleep</span>
              </button>
            </>
          )}
          <button className="ds-ctx-item" style={itemBtn(THEME_DANGER)} onClick={() => run(() => void kill(pond.id))}>
            <span>Kill</span>
          </button>
        </>
      )}
    </div>
  );
}
