'use client';

import { THEME_BRAND } from '@/lib/store';
import { useModeStore, type Mode } from '@/lib/mode';

// The two halves of the Playground, side by side in the sidebar's header.
const MODES: { mode: Mode; label: string }[] = [
  { mode: 'orchestration', label: 'Orchestration' },
  { mode: 'trickle', label: 'Trickle' },
];

export function ModeSwitch({ current }: { current: Mode }) {
  const setMode = useModeStore((s) => s.setMode);
  return (
    <div role="tablist" aria-label="Playground mode" style={{ display: 'inline-flex', border: '1px solid rgba(255, 255, 255, 0.12)', background: '#0a0a0c', borderRadius: 7, padding: 2, gap: 2 }}>
      {MODES.map(({ mode, label }) => {
        const active = mode === current;
        return (
          <button
            key={mode}
            role="tab"
            aria-selected={active}
            data-testid={`mode-${mode}`}
            onClick={(e) => {
              // On a phone the sheet's header toggles the sheet: the active tab is part of it, the other switches.
              if (active) return;
              e.stopPropagation();
              setMode(mode);
            }}
            style={{
              background: active ? `${THEME_BRAND}20` : 'transparent',
              color: active ? THEME_BRAND : '#a1a1aa',
              border: 'none',
              borderRadius: 5,
              padding: '3px 10px',
              fontSize: 11.5,
              fontWeight: 600,
              cursor: active ? 'default' : 'pointer',
              fontFamily: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
              minHeight: 26,
            }}
          >
            {label}
          </button>
        );
      })}
    </div>
  );
}
