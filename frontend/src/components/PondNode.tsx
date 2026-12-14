'use client';

import { memo, useState } from 'react';
import { Handle, Position, type NodeProps } from '@xyflow/react';
import {
  useLiveStore,
  appState,
  stateColor,
  STATE_COLORS,
  THEME_AMBER,
  THEME_BRAND,
  THEME_DANGER,
  THEME_DEMAND,
} from '@/lib/store';
import { openApp } from '@/lib/api';
import {
  POND_LR_COLLAPSED_H,
  POND_LR_SIDEBAR_W,
  POND_LR_TITLE_H,
  POND_TB_HEADER_H,
  STRIP_LINE_H,
  STRIP_PAD,
  demandStripHeight,
} from '@/lib/layout';
import type { PcbPin } from '@/lib/pcb';
import { FreshnessAge } from '@/lib/clock';
import { DbtIcon } from './DbtIcon';
import { useCanvasContext } from './CanvasContext';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";
const NO_RIPPLES: string[] = [];

export function TableIcon({ size = 13 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5">
      <rect x="1.5" y="2.5" width="13" height="11" rx="1.5" />
      <line x1="1.5" y1="6.5" x2="14.5" y2="6.5" />
      <line x1="6" y1="6.5" x2="6" y2="13.5" />
    </svg>
  );
}

export function OpenIcon({ size = 13 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M9.5 2.5h4v4" />
      <line x1="13.5" y1="2.5" x2="7.5" y2="8.5" />
      <path d="M12 9.5v3a1 1 0 0 1-1 1H3.5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h3" />
    </svg>
  );
}

function ChevronIcon({ dir, size = 13 }: { dir: 'right' | 'left' | 'down' | 'up'; size?: number }) {
  const rot = dir === 'right' ? 0 : dir === 'down' ? 90 : dir === 'left' ? 180 : 270;
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      style={{ transform: `rotate(${rot}deg)`, transition: 'transform 140ms ease' }}
    >
      <path d="M6 3.5L10.5 8L6 12.5" />
    </svg>
  );
}

const APP_STATE_COLOR: Record<string, string> = {
  running: STATE_COLORS.running,
  starting: STATE_COLORS.running,
  idle: '#7e8ea3',
  failed: STATE_COLORS.failed,
  killed: STATE_COLORS.killed,
};

// Per-Ripple status indicator circles inside the collapsed Ripple bay.
// Fills vertically first (then wraps right) in LR mode, and horizontally first (then wraps down) in TB mode.
const RippleDots = memo(function RippleDots({
  rippleIds,
  orientation,
}: {
  rippleIds: string[];
  orientation: 'vertical' | 'horizontal';
}) {
  const dots = useLiveStore((s) =>
    rippleIds
      .map((rid) => {
        const rv = s.rippleViews[rid];
        return rv ? stateColor(rv) : '#475569';
      })
      .join(','),
  );
  const colors = dots ? dots.split(',') : [];
  if (colors.length === 0) return null;
  const maxShown = orientation === 'vertical' ? 16 : 20;
  const shown = colors.slice(0, maxShown);
  const extra = colors.length - shown.length;

  return (
    <div
      title={`${colors.length} ripple${colors.length === 1 ? '' : 's'} (collapsed)`}
      style={{
        display: 'flex',
        flexDirection: orientation === 'vertical' ? 'column' : 'row',
        flexWrap: 'wrap',
        alignContent: orientation === 'vertical' ? 'flex-start' : 'center',
        justifyContent: orientation === 'vertical' ? 'flex-start' : 'center',
        alignItems: 'center',
        gap: 7,
        height: orientation === 'vertical' ? '100%' : undefined,
        width: orientation === 'horizontal' ? '100%' : undefined,
      }}
    >
      {shown.map((c, i) => {
        const isIdleDot = c === STATE_COLORS.idle;
        return (
          <span
            key={i}
            style={{
              width: 9,
              height: 9,
              borderRadius: '50%',
              background: isIdleDot ? '#273244' : c,
              border: `1.5px solid ${isIdleDot ? '#64748b' : c}`,
              boxSizing: 'border-box',
              boxShadow: c === THEME_BRAND ? `0 0 6px ${THEME_BRAND}` : undefined,
              flexShrink: 0,
            }}
          />
        );
      })}
      {extra > 0 && (
        <span style={{ fontSize: 9.5, color: '#64748b', fontFamily: MONO }}>+{extra}</span>
      )}
    </div>
  );
});

const actionBtn: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  width: 26,
  height: 26,
  padding: 0,
  borderRadius: 6,
  border: '1px solid rgba(203, 213, 225, 0.22)',
  background: '#1c2433',
  color: '#cbd5e1',
  cursor: 'pointer',
  lineHeight: 0,
  flexShrink: 0,
  transition: 'color 120ms ease, border-color 120ms ease, background 120ms ease',
};

const flushHandle: React.CSSProperties = {
  width: 6,
  height: 6,
  opacity: 0,
  border: 'none',
  pointerEvents: 'none',
};

const EMPTY_PINS: PcbPin[] = [];

export function PcbPinPads({
  inPins,
  outPins,
  vertical,
  rimColor = '#5a7186',
  compact = false,
}: {
  inPins?: PcbPin[];
  outPins?: PcbPin[];
  vertical?: boolean;
  rimColor?: string;
  compact?: boolean;
}) {
  const ins = inPins ?? EMPTY_PINS;
  const outs = outPins ?? EMPTY_PINS;
  const size = compact ? 7 : 9;
  const half = size / 2;

  const padBase: React.CSSProperties = {
    position: 'absolute',
    width: size,
    height: size,
    borderRadius: '50%',
    background: '#101620',
    border: `${compact ? 1.6 : 1.9}px solid ${rimColor}`,
    boxSizing: 'border-box',
    pointerEvents: 'none',
    zIndex: 5,
    transition: 'border-color 140ms ease',
  };

  return (
    <>
      <div style={{ position: 'absolute', inset: -1, pointerEvents: 'none' }}>
        {ins.map((pin) => (
          <span
            key={`pad-${pin.id}`}
            style={
              vertical
                ? { ...padBase, top: -half, left: pin.offset - half }
                : { ...padBase, left: -half, top: pin.offset - half }
            }
          />
        ))}
        {outs.map((pin) => (
          <span
            key={`pad-${pin.id}`}
            style={
              vertical
                ? { ...padBase, bottom: -half, left: pin.offset - half }
                : { ...padBase, right: -half, top: pin.offset - half }
            }
          />
        ))}
      </div>
      {ins.length > 0 ? (
        ins.map((pin) => (
          <Handle
            key={pin.id}
            id={pin.id}
            type="target"
            position={vertical ? Position.Top : Position.Left}
            style={vertical ? { ...flushHandle, left: pin.offset } : { ...flushHandle, top: pin.offset }}
          />
        ))
      ) : (
        <Handle id="in" type="target" position={vertical ? Position.Top : Position.Left} style={flushHandle} />
      )}
      {outs.length > 0 ? (
        outs.map((pin) => (
          <Handle
            key={pin.id}
            id={pin.id}
            type="source"
            position={vertical ? Position.Bottom : Position.Right}
            style={vertical ? { ...flushHandle, left: pin.offset } : { ...flushHandle, top: pin.offset }}
          />
        ))
      ) : (
        <Handle id="out" type="source" position={vertical ? Position.Bottom : Position.Right} style={flushHandle} />
      )}
    </>
  );
}

export const PondNode = memo(function PondNode({ data }: NodeProps) {
  const pondId = data.pondId as string;
  const vertical = !!data.vertical;
  const demandLines = (data.demandLines as string[] | undefined) ?? [];
  const bodyHeight = (data.bodyHeight as number | undefined) ?? POND_LR_COLLAPSED_H;
  const sidebarWidth = (data.sidebarWidth as number | undefined) ?? POND_LR_SIDEBAR_W;
  const inPins = data.inPins as PcbPin[] | undefined;
  const outPins = data.outPins as PcbPin[] | undefined;

  const pond = useLiveStore((s) => s.ponds[pondId]);
  const view = useLiveStore((s) => s.pondViews[pondId]);
  const info = useLiveStore((s) => s.pondInfo[pondId]);
  const rippleIds = useLiveStore((s) => s.pondRippleIds[pondId] ?? NO_RIPPLES);
  const isSelected = useLiveStore((s) => s.selectedPondId === pondId && !s.selectedRippleId);
  const selectPond = useLiveStore((s) => s.selectPond);
  const selectorActive = useLiveStore((s) => s.selectorMode);
  const selecting = useLiveStore((s) => s.selectorMode && s.selectorPhase === 'select');
  const inScope = useLiveStore((s) => s.selectorScope.includes(pondId));
  const toggleSelect = useLiveStore((s) => s.toggleSelect);
  const collapsed = useLiveStore((s) => !!s.collapsedPonds[pondId]);
  const toggleCollapse = useLiveStore((s) => s.toggleCollapse);
  const openDataViewer = useLiveStore((s) => s.openDataViewer);
  const setHoveredPond = useLiveStore((s) => s.setHoveredPond);

  const { highlight, onPondContextMenu } = useCanvasContext();
  const [hovered, setHovered] = useState(false);

  if (!pond || !view) return null;

  const hasRipples = rippleIds.length > 0;
  const canExpandRipples =
    hasRipples && !pond.isApp && !pond.isDraw && !pond.isSpout && !pond.isCopy;
  const isExpanded = canExpandRipples && !collapsed;
  const rebuildPending = info?.rebuildPending ?? false;
  const hasTables = info?.hasTables ?? false;
  const hasObjects = info?.hasObjects ?? false;

  const app = pond.isApp ? appState(info) : null;
  const accent = app
    ? view.status === 'blocked'
      ? stateColor(view)
      : APP_STATE_COLOR[app]
    : stateColor(view);
  const isIdle = app ? app === 'idle' && view.status !== 'blocked' : view.status === 'idle';
  const boundary = pond.isDraw || pond.isSpout || !!pond.isCopy;
  const highlighted = selectorActive && inScope;
  const dimmed = !selectorActive && highlight !== null && !highlight.nodes.has(pondId);

  const copyParts = pond.isCopy ? pond.name.split(':') : null;
  const displayName = pond.isSpout
    ? pond.name.split('#').slice(1).join('#') || pond.name
    : copyParts && copyParts.length >= 3
      ? `${copyParts.slice(2).join(':')} → ${copyParts[1]}`
      : pond.name;

  const badge = pond.isPuddle
    ? { label: 'PUDDLE', color: '#94a3b8' }
    : pond.isDraw
      ? { label: 'DRAW', color: '#94a3b8' }
      : pond.isCopy
        ? { label: 'EDGE', color: THEME_BRAND }
        : pond.isSpout
          ? { label: 'SPOUT', color: '#94a3b8' }
          : pond.isApp
            ? { label: 'APP', color: THEME_BRAND }
            : null;

  const statusLabel = app
    ? view.status === 'blocked'
      ? 'blocked'
      : app === 'running'
        ? 'serving'
        : app === 'idle'
          ? 'stopped'
          : app
    : view.status === 'idle'
      ? rebuildPending
        ? 'rebuild'
        : null
      : view.status;

  const statusColor =
    statusLabel === 'rebuild' ? THEME_AMBER : isIdle ? '#7e8ea3' : accent;

  const lineageFocused = !selectorActive && highlight !== null && highlight.nodes.has(pondId);

  const cardBorder = highlighted
    ? `1.5px solid ${THEME_BRAND}`
    : isSelected
      ? `1.5px solid ${isIdle ? 'rgba(6, 196, 230, 0.9)' : accent}`
      : lineageFocused
        ? `1.25px solid ${isIdle ? 'rgba(6, 196, 230, 0.72)' : accent}`
        : !isIdle
          ? `1.25px ${boundary ? 'dashed' : 'solid'} ${accent}b3`
          : hovered
            ? `1px ${boundary ? 'dashed' : 'solid'} rgba(203, 213, 225, 0.42)`
            : `1px ${boundary ? 'dashed' : 'solid'} rgba(203, 213, 225, 0.25)`;

  const pinRim = lineageFocused || isSelected || highlighted ? THEME_BRAND : !isIdle ? accent : '#5a7186';

  const boxShadow = highlighted
    ? `0 0 0 3px ${THEME_BRAND}55`
    : isSelected
      ? `0 0 0 3px ${isIdle ? 'rgba(6, 196, 230, 0.22)' : `${accent}30`}, 0 8px 24px rgba(0, 0, 0, 0.55)`
      : view.status === 'running' || app === 'running'
        ? `inset 0 1px 0 rgba(255, 255, 255, 0.06), 0 0 22px ${THEME_BRAND}24, 0 4px 16px rgba(0, 0, 0, 0.5)`
        : view.status === 'failed'
          ? `inset 0 1px 0 rgba(255, 255, 255, 0.05), 0 0 20px ${THEME_DANGER}28, 0 4px 16px rgba(0, 0, 0, 0.5)`
          : 'inset 0 1px 0 rgba(255, 255, 255, 0.06), 0 4px 14px rgba(0, 0, 0, 0.55)';

  const showAppOpen = pond.isApp && !!info?.app;
  const showAppData = pond.isApp && !!info?.app && (info.app.records || info.app.media) && !!info.app.dataState;
  const showTableBtn = !pond.isApp && (hasTables || hasObjects);

  const actionButtons = (
    <div style={{ display: 'inline-flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
      {showAppData && (
        <button
          type="button"
          title={
            info!.app!.dataState === 'live'
              ? 'View Records and Media'
              : `View Records and Media (${info!.app!.dataState})`
          }
          onClick={(e) => {
            e.stopPropagation();
            openDataViewer(pondId);
          }}
          style={actionBtn}
        >
          <TableIcon size={13} />
        </button>
      )}
      {showAppOpen && (
        <button
          type="button"
          title="Open App"
          onClick={(e) => {
            e.stopPropagation();
            openApp(info!.app!.path);
          }}
          style={{
            ...actionBtn,
            color: THEME_BRAND,
            borderColor: `${THEME_BRAND}55`,
            background: `${THEME_BRAND}14`,
          }}
        >
          <OpenIcon size={13} />
        </button>
      )}
      {showTableBtn && (
        <button
          type="button"
          title="View data"
          onClick={(e) => {
            e.stopPropagation();
            openDataViewer(pondId);
          }}
          style={actionBtn}
        >
          <TableIcon size={13} />
        </button>
      )}
    </div>
  );

  const statusIndicator = (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, minWidth: 0, fontSize: 11 }}>
      {statusLabel ? (
        <>
          <span
            className={view.status === 'running' || app === 'running' || app === 'starting' ? 'ds-pulse-dot' : undefined}
            style={{ width: 6, height: 6, borderRadius: '50%', background: statusColor, flexShrink: 0 }}
          />
          <span
            title={info?.error ?? undefined}
            style={{
              color: statusColor,
              fontWeight: 500,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {statusLabel}
          </span>
        </>
      ) : (
        <span style={{ color: '#7e8ea3', fontSize: 10.5 }}>idle</span>
      )}
      {app && (info?.app?.instance?.count ?? 0) > 1 && (
        <span style={{ fontFamily: MONO, fontSize: 10, color: '#94a3b8' }}>
          ×{info?.app?.instance?.count}
        </span>
      )}
      {app && info?.app?.instance?.pressed && (
        <span
          style={{ fontFamily: MONO, fontSize: 9.5, color: THEME_AMBER }}
          title={`At max instances: ${info.app.instance.pressed}`}
        >
          max
        </span>
      )}
    </span>
  );

  const titleIdentity = (
    <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0, flex: '1 1 auto' }}>
      {pond.dbt && <DbtIcon size={14} />}
      {badge && (
        <span
          style={{
            fontSize: 9,
            fontWeight: 700,
            fontFamily: MONO,
            letterSpacing: '0.06em',
            color: badge.color,
            background: `${badge.color}18`,
            border: `1px solid ${badge.color}38`,
            borderRadius: 4,
            padding: '1px 5px',
            flexShrink: 0,
            lineHeight: 1.3,
          }}
        >
          {badge.label}
        </span>
      )}
      <span
        title={displayName}
        style={{
          fontSize: 13,
          fontWeight: 600,
          color: '#f8fafc',
          letterSpacing: '-0.01em',
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          whiteSpace: 'nowrap',
        }}
      >
        {displayName}
      </span>
    </div>
  );

  const lrBodyH = Math.max(40, bodyHeight - POND_LR_TITLE_H);

  return (
    <div
      className="ds-pond-node"
      onClick={(e) => {
        e.stopPropagation();
        if (selecting) toggleSelect(pondId);
        else if (!selectorActive) selectPond(pondId);
      }}
      onDoubleClick={(e) => {
        e.stopPropagation();
        if (canExpandRipples && !selectorActive) toggleCollapse(pondId);
      }}
      onContextMenu={(e) => {
        if (selectorActive) return;
        e.preventDefault();
        e.stopPropagation();
        onPondContextMenu(pondId, e.clientX, e.clientY);
      }}
      onPointerEnter={(e) => {
        if (e.pointerType !== 'mouse') return;
        setHovered(true);
        setHoveredPond(pondId);
      }}
      onPointerLeave={(e) => {
        if (e.pointerType !== 'mouse') return;
        setHovered(false);
        if (useLiveStore.getState().hoveredPondId === pondId) setHoveredPond(null);
      }}
      style={{
        width: '100%',
        height: '100%',
        border: cardBorder,
        borderRadius: 7,
        background: '#0d1118',
        boxShadow,
        cursor: 'pointer',
        position: 'relative',
        boxSizing: 'border-box',
        userSelect: 'none',
        overflow: 'visible',
        fontFamily: SANS,
        opacity: dimmed ? 0.28 : 1,
        transition: 'opacity 140ms ease, border-color 140ms ease, box-shadow 140ms ease',
      }}
    >
      {/* Inner clipped IC package surface (keeps outer circular copper pin pads unclipped) */}
      <div style={{ position: 'absolute', inset: 0, borderRadius: 6, overflow: 'hidden' }}>
        {/* Left 3px semantic accent bar for non-idle or rebuild-pending Ponds */}
        {(!isIdle || rebuildPending) && (
          <div
            style={{
              position: 'absolute',
              left: 0,
              top: 0,
              bottom: 0,
              width: 3,
              background: isIdle && rebuildPending ? THEME_AMBER : accent,
              zIndex: 3,
            }}
          />
        )}

        {vertical ? (
          /* ─── VERTICAL (TB) POND ANATOMY: top bar + downward-expanding Ripple bay ─── */
          <>
            <div
              style={{
                position: 'absolute',
                top: 0,
                left: 0,
                right: 0,
                height: canExpandRipples ? POND_TB_HEADER_H : bodyHeight,
                padding: '8px 10px 10px 12px',
                display: 'flex',
                flexDirection: 'column',
                justifyContent: 'space-between',
                background: '#171d27',
                borderBottom: canExpandRipples ? '1px solid rgba(203, 213, 225, 0.14)' : 'none',
                boxSizing: 'border-box',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                {titleIdentity}
                {actionButtons}
              </div>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                {statusIndicator}
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontFamily: MONO, fontSize: 10.5, color: '#7e8ea3', flexShrink: 0 }}>
                  {info && !pond.isSpout && <span>v{info.version}</span>}
                  {info && !pond.isSpout && <span style={{ color: '#475569' }}>·</span>}
                  <span title={view.endF ? 'Data freshness age' : 'No completed run yet'} style={{ color: '#94a3b8' }}>
                    <FreshnessAge ts={view.endF} />
                  </span>
                </span>
              </div>
            </div>

            {canExpandRipples && (
              <>
                <div
                  style={{
                    position: 'absolute',
                    top: POND_TB_HEADER_H,
                    left: 0,
                    right: 0,
                    height: Math.max(0, bodyHeight - POND_TB_HEADER_H),
                    background: '#0d1118',
                    padding: collapsed ? '14px 12px 6px' : 0,
                    boxSizing: 'border-box',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  {collapsed && <RippleDots rippleIds={rippleIds} orientation="horizontal" />}
                </div>

                {/* Centered expand/collapse handle straddling the horizontal seam (expands downwards) */}
                <button
                  type="button"
                  title={isExpanded ? 'Collapse ripples' : `Expand ${rippleIds.length} ripple${rippleIds.length === 1 ? '' : 's'}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleCollapse(pondId);
                  }}
                  style={{
                    position: 'absolute',
                    top: POND_TB_HEADER_H - 12,
                    left: '50%',
                    transform: 'translateX(-50%)',
                    width: 34,
                    height: 22,
                    borderRadius: 11,
                    border: '1px solid rgba(203, 213, 225, 0.34)',
                    background: '#1c2433',
                    color: '#e2e8f0',
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    cursor: 'pointer',
                    padding: 0,
                    zIndex: 4,
                    boxShadow: '0 0 0 3px #0d1118',
                  }}
                >
                  <ChevronIcon dir={isExpanded ? 'up' : 'down'} size={12} />
                </button>
              </>
            )}
          </>
        ) : (
          /* ─── HORIZONTAL (LR) POND ANATOMY: top title+action strip + left indicator sidebar + right-expanding Ripple bay ─── */
          <>
            {/* Horizontal title bar across the top, with Table / App buttons docked top-right */}
            <div
              style={{
                position: 'absolute',
                top: 0,
                left: 0,
                right: 0,
                height: POND_LR_TITLE_H,
                padding: '0 8px 0 12px',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 6,
                background: '#19202c',
                borderBottom: '1px solid rgba(203, 213, 225, 0.13)',
                boxSizing: 'border-box',
              }}
            >
              {titleIdentity}
              {actionButtons}
            </div>

            {canExpandRipples ? (
              <>
                {/* Left vertical sidebar: snug to content (status, version, freshness) */}
                <div
                  style={{
                    position: 'absolute',
                    top: POND_LR_TITLE_H,
                    left: 0,
                    width: sidebarWidth,
                    height: lrBodyH,
                    padding: '10px 15px 10px 10px',
                    display: 'flex',
                    flexDirection: 'column',
                    justifyContent: 'center',
                    gap: 4,
                    background: '#141a24',
                    borderRight: '1px solid rgba(203, 213, 225, 0.13)',
                    boxSizing: 'border-box',
                  }}
                >
                  {statusIndicator}
                  {info && !pond.isSpout && (
                    <span style={{ fontFamily: MONO, fontSize: 10.5, color: '#7e8ea3', lineHeight: 1.2, whiteSpace: 'nowrap' }}>
                      v{info.version}
                    </span>
                  )}
                  <span
                    title={view.endF ? 'Data freshness age' : 'No completed run yet'}
                    style={{ fontFamily: MONO, fontSize: 10.5, color: '#94a3b8', lineHeight: 1.2, whiteSpace: 'nowrap' }}
                  >
                    <FreshnessAge ts={view.endF} />
                  </span>
                </div>

                {/* Right Ripple bay (recessed): vertical-first dots when collapsed; expands RIGHT when open */}
                <div
                  style={{
                    position: 'absolute',
                    top: POND_LR_TITLE_H,
                    left: sidebarWidth,
                    right: 0,
                    height: lrBodyH,
                    background: '#0d1118',
                    padding: collapsed ? '10px 10px 10px 20px' : 0,
                    boxSizing: 'border-box',
                  }}
                >
                  {collapsed && <RippleDots rippleIds={rippleIds} orientation="vertical" />}
                </div>

                {/* Expand/collapse handle anchored on the vertical sidebar divider (expands right, never jumps) */}
                <button
                  type="button"
                  title={isExpanded ? 'Collapse ripples' : `Expand ${rippleIds.length} ripple${rippleIds.length === 1 ? '' : 's'}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleCollapse(pondId);
                  }}
                  style={{
                    position: 'absolute',
                    top: POND_LR_TITLE_H + lrBodyH / 2 - 14,
                    left: sidebarWidth - 11,
                    width: 22,
                    height: 28,
                    borderRadius: 11,
                    border: '1px solid rgba(203, 213, 225, 0.34)',
                    background: '#1c2433',
                    color: '#e2e8f0',
                    display: 'inline-flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    cursor: 'pointer',
                    padding: 0,
                    zIndex: 4,
                    boxShadow: '0 0 0 3px #0d1118',
                  }}
                >
                  <ChevronIcon dir={isExpanded ? 'left' : 'right'} size={12} />
                </button>
              </>
            ) : (
              /* Non-ripple Pond (App, Spout, Draw, Copy): clean vertical body below title strip */
              <div
                style={{
                  position: 'absolute',
                  top: POND_LR_TITLE_H,
                  left: 0,
                  right: 0,
                  height: lrBodyH,
                  padding: '10px 12px',
                  display: 'flex',
                  flexDirection: 'column',
                  justifyContent: 'center',
                  gap: 4,
                  background: '#141a24',
                  boxSizing: 'border-box',
                }}
              >
                {statusIndicator}
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontFamily: MONO, fontSize: 10.5, color: '#7e8ea3' }}>
                  {info && !pond.isSpout && <span>v{info.version}</span>}
                  {info && !pond.isSpout && <span style={{ color: '#475569' }}>·</span>}
                  <span style={{ color: '#94a3b8' }}>
                    <FreshnessAge ts={view.endF} />
                  </span>
                </span>
              </div>
            )}
          </>
        )}

        {/* Recurring Refreshes & Taps footer strip */}
        {demandLines.length > 0 && (
          <div
            title={demandLines.join('\n')}
            style={{
              position: 'absolute',
              left: 0,
              right: 0,
              bottom: 0,
              height: demandStripHeight(demandLines.length),
              boxSizing: 'border-box',
              padding: `${STRIP_PAD}px 12px`,
              borderTop: '1px solid rgba(163, 230, 53, 0.22)',
              background: 'rgba(163, 230, 53, 0.06)',
            }}
          >
            {demandLines.map((line) => (
              <div
                key={line}
                style={{
                  height: STRIP_LINE_H,
                  lineHeight: `${STRIP_LINE_H}px`,
                  fontSize: 10.5,
                  fontWeight: 500,
                  color: '#bef264',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  whiteSpace: 'nowrap',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                }}
              >
                <span style={{ width: 5, height: 5, borderRadius: '50%', background: THEME_DEMAND, flexShrink: 0 }} />
                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{line}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      <PcbPinPads inPins={inPins} outPins={outPins} vertical={vertical} rimColor={pinRim} />
    </div>
  );
});
