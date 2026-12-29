'use client';

import { memo } from 'react';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";

export const CatchmentGroupNode = memo(function CatchmentGroupNode({ data }: { data: Record<string, unknown> }) {
  const name = (data.name as string | null) ?? null;
  const reachable = data.reachable as boolean;

  return (
    <div
      style={{
        width: '100%',
        height: '100%',
        border: `1px dashed ${reachable ? 'rgba(255, 255, 255, 0.14)' : 'rgba(239, 68, 68, 0.45)'}`,
        borderRadius: 12,
        background: reachable ? 'rgba(255, 255, 255, 0.015)' : 'rgba(239, 68, 68, 0.04)',
        boxSizing: 'border-box',
        contain: 'layout style',
        fontFamily: SANS,
      }}
    >
      <div
        style={{
          position: 'absolute',
          top: 8,
          left: 12,
          fontSize: 10.5,
          fontWeight: 600,
          letterSpacing: '0.06em',
          textTransform: 'uppercase',
          color: reachable ? '#71717a' : '#ef4444',
        }}
      >
        {name || 'Catchment'}
        {!reachable && <span style={{ marginLeft: 6, fontWeight: 400, textTransform: 'none' }}>· unreachable</span>}
      </div>
    </div>
  );
});
