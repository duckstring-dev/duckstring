'use client';

import { memo } from 'react';
import { Handle, Position, type NodeProps } from '@xyflow/react';
import { useLiveStore, parseTs, STATE_COLORS } from '@/lib/store';
import { FreshnessAge } from '@/lib/clock';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

const flushHandle: React.CSSProperties = {
  width: 5,
  height: 5,
  opacity: 0,
  border: 'none',
  pointerEvents: 'none',
};

export const RemotePondNode = memo(function RemotePondNode({ data }: NodeProps) {
  const name = data.name as string;
  const isDraw = data.isDraw as boolean;
  const vertical = data.vertical as boolean | undefined;
  const catchmentId = data.catchmentId as string;
  const pondId = data.pondId as string;

  const live = useLiveStore((s) =>
    s.lineage?.catchments.find((c) => c.id === catchmentId)?.ponds.find((p) => p.id === pondId),
  );
  const status = live?.status ?? 'idle';
  const endF = live?.end_f ?? null;
  const color = STATE_COLORS[status] ?? STATE_COLORS.idle;
  const isIdle = status === 'idle';

  return (
    <div
      style={{
        width: '100%',
        height: '100%',
        border: `1px ${isDraw ? 'dashed' : 'solid'} ${isIdle ? 'rgba(255, 255, 255, 0.2)' : `${color}80`}`,
        borderRadius: 8,
        background: '#18181f',
        boxSizing: 'border-box',
        padding: '6px 10px',
        display: 'flex',
        flexDirection: 'column',
        justifyContent: 'center',
        gap: 3,
        opacity: 0.92,
        fontFamily: SANS,
        position: 'relative',
        overflow: 'hidden',
      }}
    >
      {!isIdle && (
        <div style={{ position: 'absolute', left: 0, top: 0, bottom: 0, width: 3, background: color }} />
      )}
      <Handle type="target" position={vertical ? Position.Top : Position.Left} style={flushHandle} />
      <span style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
        {isDraw && (
          <span style={{ fontSize: 9, fontWeight: 700, fontFamily: MONO, color: '#a1a1aa', background: 'rgba(255,255,255,0.06)', borderRadius: 3, padding: '0 4px', flexShrink: 0 }}>
            DRAW
          </span>
        )}
        <span style={{ fontSize: 12, fontWeight: 600, color: '#e4e4e7', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {name}
        </span>
      </span>
      <span style={{ fontSize: 10, fontFamily: MONO, color: '#71717a', display: 'flex', justifyContent: 'space-between' }}>
        <span style={{ color: isIdle ? '#52525b' : color }}>{status}</span>
        <FreshnessAge ts={parseTs(endF)} />
      </span>
      <Handle type="source" position={vertical ? Position.Bottom : Position.Right} style={flushHandle} />
    </div>
  );
});
