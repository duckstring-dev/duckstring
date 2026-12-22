'use client';

import { memo } from 'react';
import type { NodeProps } from '@xyflow/react';
import { useLiveStore } from '@/lib/store';
import { externalApp, externalLabel } from '@/lib/layout';
import type { PcbPin } from '@/lib/pcb';
import { PcbPinPads, TableIcon } from './PondNode';

const SANS = "-apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif";
const MONO = "ui-monospace, 'SFMono-Regular', Menlo, Monaco, Consolas, monospace";

export const ExternalNode = memo(function ExternalNode({ data }: NodeProps) {
  const ext = data.external as string;
  const vertical = data.vertical as boolean | undefined;
  const outPins = data.outPins as PcbPin[] | undefined;
  const openDataViewer = useLiveStore((s) => s.openDataViewer);
  const app = externalApp(ext);

  return (
    <div
      title={app ? `${app.name} v${app.major}'s Records and Media` : 'External source'}
      style={{
        width: '100%',
        height: '100%',
        boxSizing: 'border-box',
        borderRadius: 7,
        position: 'relative',
        border: '1px dashed rgba(203, 213, 225, 0.28)',
        background: '#131820',
        display: 'flex',
        flexDirection: 'column',
        justifyContent: 'center',
        gap: 2,
        padding: '0 12px',
        fontFamily: SANS,
        userSelect: 'none',
      }}
    >
      {app && (
        <button
          type="button"
          title="View Records and Media"
          onClick={(e) => {
            e.stopPropagation();
            openDataViewer(`${app.name}@${app.major}`);
          }}
          style={{
            position: 'absolute',
            top: 8,
            right: 8,
            width: 22,
            height: 22,
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 0,
            borderRadius: 5,
            cursor: 'pointer',
            color: '#a1a1aa',
            background: '#18181d',
            border: '1px solid rgba(255, 255, 255, 0.1)',
          }}
        >
          <TableIcon />
        </button>
      )}
      <span
        style={{
          color: '#d4d4d8',
          fontSize: 12.5,
          fontWeight: 600,
          whiteSpace: 'nowrap',
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          paddingRight: app ? 26 : 0,
        }}
      >
        {externalLabel(ext)}
      </span>
      <span style={{ color: '#64748b', fontSize: 10, fontFamily: MONO, textTransform: 'uppercase', letterSpacing: '0.06em' }}>
        {app ? 'app data' : 'external'}
      </span>
      <PcbPinPads outPins={outPins} vertical={vertical} rimColor="#526478" />
    </div>
  );
});
