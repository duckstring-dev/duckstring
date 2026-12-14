// Pure visual/format logic in the poll store — the palette rules the UI leans on everywhere.
import { describe, expect, it } from 'vitest';

import {
  EDGE_COLORS,
  STATE_COLORS,
  THEME_BLOCKED,
  THEME_BRAND,
  THEME_DANGER,
  THEME_DEMAND,
  consumeEdgeColor,
  formatAge,
  formatDuration,
  nodeFill,
  resolveInitialPipeline,
  stateColor,
} from './store';
import type { NodeView } from './types';

const view = (over: Partial<NodeView>): NodeView => ({
  status: 'idle', demandF: null, startF: 0, endF: 0, changedF: 0, dMs: 0,
  ...over,
} as NodeView);

describe('formatAge', () => {
  const now = 1_000_000_000_000;
  it('NEVER (0) renders as a dash', () => expect(formatAge(0, now)).toBe('—'));
  it('unit-scales with two-digit padding (no width jitter across 9↔10)', () => {
    expect(formatAge(now - 5_000, now)).toBe('05s');
    expect(formatAge(now - 59_000, now)).toBe('59s');
    expect(formatAge(now - 60_000, now)).toBe('01m');
    expect(formatAge(now - 3_600_000, now)).toBe('01h');
    expect(formatAge(now - 24 * 3_600_000, now)).toBe('01d');
    expect(formatAge(now - 30 * 24 * 3_600_000, now)).toBe('01mo');
    expect(formatAge(now - 400 * 24 * 3_600_000, now)).toBe('>1y');
  });
  it('clamps a future freshness to zero age', () => expect(formatAge(now + 5_000, now)).toBe('00s'));
});

describe('formatDuration', () => {
  it('largest whole unit', () => {
    expect(formatDuration(86_400_000)).toBe('1d');
    expect(formatDuration(3_600_000)).toBe('1h');
    expect(formatDuration(2_000)).toBe('2s');
  });
  it('one decimal for a non-integer value', () => expect(formatDuration(5_400_000)).toBe('1.5h'));
});

describe('stateColor', () => {
  it('running is always the brand cyan', () =>
    expect(stateColor(view({ status: 'running' }))).toBe(THEME_BRAND));
  it('queued (holding demand) is the demand colour', () => {
    expect(stateColor(view({ status: 'queued', demandF: 123 }))).toBe(THEME_DEMAND);
    expect(STATE_COLORS.queued).toBe(THEME_DEMAND);
  });
  it('failed and killed both read red; blocked is the muted red', () => {
    expect(stateColor(view({ status: 'failed' }))).toBe(THEME_DANGER);
    expect(stateColor(view({ status: 'killed' }))).toBe(THEME_DANGER);
    expect(stateColor(view({ status: 'blocked' }))).toBe(THEME_BLOCKED);
  });
  it('an unknown status falls back to idle grey', () =>
    expect(stateColor(view({ status: 'nonsense' as never }))).toBe(STATE_COLORS.idle));
});

describe('consumeEdgeColor', () => {
  it('idle when the parent is not fresher than the child start', () => {
    expect(consumeEdgeColor(100, 100, null)).toBe(EDGE_COLORS.idle);
    expect(consumeEdgeColor(50, 100, null)).toBe(EDGE_COLORS.idle);
  });
  it('demand when consuming would meet demand the child holds, else idle', () => {
    expect(consumeEdgeColor(200, 100, 150)).toBe(EDGE_COLORS.demand);
    expect(consumeEdgeColor(200, 100, 250)).toBe(EDGE_COLORS.idle);
    expect(consumeEdgeColor(200, 100, null)).toBe(EDGE_COLORS.idle);
  });
});

describe('nodeFill', () => {
  it('is the rim colour washed at the fill alpha', () =>
    expect(nodeFill('#ff0000')).toBe('#ff000017'));
});

describe('resolveInitialPipeline', () => {
  const groups = [{ id: 'p1' }, { id: 'p2' }, { id: 'p3' }];

  it('defaults to the first (largest) pipeline on fresh load when multiple subgraphs exist', () => {
    expect(resolveInitialPipeline(groups, null)).toBe('p1');
  });

  it('returns null when only one pipeline exists', () => {
    expect(resolveInitialPipeline([{ id: 'p1' }], null)).toBeNull();
  });

  it('restores a saved specific pipeline or saved All choice', () => {
    expect(resolveInitialPipeline(groups, 'p2')).toBe('p2');
    expect(resolveInitialPipeline(groups, '__all__')).toBeNull();
  });

  it('falls back to the first pipeline if the saved pipeline disappeared', () => {
    expect(resolveInitialPipeline(groups, 'deleted_pipe')).toBe('p1');
  });
});
