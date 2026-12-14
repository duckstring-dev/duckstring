'use client';

import { memo } from 'react';
import type { NodeProps } from '@xyflow/react';
import { useLiveStore, stateColor, STATE_COLORS, THEME_BRAND } from '@/lib/store';
import type { PcbPin } from '@/lib/pcb';
import { FreshnessAge } from '@/lib/clock';
import { useCanvasContext } from './CanvasContext';
import { PcbPinPads } from './PondNode';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

export const RippleNode = memo(function RippleNode({ data }: NodeProps) {
  const rippleId = data.rippleId as string;
  const vertical = data.vertical as boolean | undefined;
  const inPins = data.inPins as PcbPin[] | undefined;
  const outPins = data.outPins as PcbPin[] | undefined;
  const ripple = useLiveStore((s) => s.ripples[rippleId]);
  const view = useLiveStore((s) => s.rippleViews[rippleId]);
  const isSelected = useLiveStore((s) => s.selectedRippleId === rippleId);
  const selectRipple = useLiveStore((s) => s.selectRipple);
  const selectorActive = useLiveStore((s) => s.selectorMode);
  const { highlight } = useCanvasContext();

  if (!ripple || !view) return null;

  const accent = stateColor(view);
  const isIdle = view.status === 'idle';
  const dimmed = !selectorActive && highlight !== null && !highlight.nodes.has(ripple.pondId);

  return (
    <div
      onClick={(e) => {
        e.stopPropagation();
        if (!selectorActive) selectRipple(rippleId);
      }}
      style={{
        position: 'relative',
        border: isSelected
          ? `1.5px solid ${isIdle ? THEME_BRAND : accent}`
          : isIdle
            ? '1px solid rgba(203, 213, 225, 0.22)'
            : `1px solid ${accent}99`,
        boxShadow: isSelected
          ? `0 0 0 2px ${isIdle ? 'rgba(6, 196, 230, 0.24)' : `${accent}33`}`
          : 'inset 0 1px 0 rgba(255, 255, 255, 0.05)',
        borderRadius: 5,
        padding: '6px 10px',
        background: isIdle ? '#171d27' : `${accent}18`,
        cursor: 'pointer',
        width: '100%',
        height: '100%',
        boxSizing: 'border-box',
        display: 'flex',
        flexDirection: 'column',
        justifyContent: 'center',
        gap: 3,
        userSelect: 'none',
        fontFamily: SANS,
        opacity: dimmed ? 0.28 : 1,
        transition: 'opacity 140ms ease, border-color 140ms ease',
      }}
    >
      <PcbPinPads
        inPins={inPins}
        outPins={outPins}
        vertical={vertical}
        rimColor={isSelected ? THEME_BRAND : isIdle ? '#5a7186' : accent}
        compact
      />
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
        <span
          className={view.status === 'running' ? 'ds-pulse-dot' : undefined}
          style={{
            width: 6,
            height: 6,
            borderRadius: '50%',
            background: isIdle ? '#3f3f46' : accent,
            flexShrink: 0,
          }}
        />
        <span
          title={ripple.name}
          style={{
            fontSize: 12,
            fontWeight: 500,
            color: '#e4e4e7',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {ripple.name}
        </span>
      </div>
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          fontSize: 10,
          paddingLeft: 12,
        }}
      >
        <span style={{ color: isIdle ? '#7e7e8f' : accent, fontWeight: isIdle ? 400 : 500 }}>
          {isIdle ? 'idle' : view.status}
        </span>
        <span style={{ fontFamily: MONO, color: '#9494a6' }}>
          <FreshnessAge ts={view.endF} />
        </span>
      </div>
    </div>
  );
});
