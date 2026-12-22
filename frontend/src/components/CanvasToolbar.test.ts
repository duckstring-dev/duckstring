import { describe, expect, it } from 'vitest';
import type { NodeView, Pond, PondInfo, PondRun } from '@/lib/types';
import { sortRunningPonds, sortWaitingPonds } from './CanvasToolbar';

const mkPond = (id: string, name: string): Pond => ({
  id, name, kind: 'pond', isDraw: false, isSpout: false, isPuddle: false, dbt: false, isApp: false, sources: [], external: [],
});

const mkView = (startedAt: number | null, startF = 0, demandF: number | null = null): NodeView => ({
  status: 'running', startF, startedAt, endF: 0, demandF, runsStarted: 1, runsCompleted: 0, dMs: 0,
});

const mkInfo = (position: number | null, waitingSince: number | null, need = 1, of = 4): PondInfo => ({
  version: '1.0.0', major: 1, kind: 'pond', hasTables: false, hasObjects: false,
  isFailed: false, isBlocked: false, blockedReason: null, isKilled: false, rebuildPending: false,
  repairing: false, failedF: null, failures: 0, missingSources: [], blockedBy: [], error: null,
  failureKind: null, immediateRetries: 0, sourceRetries: 0, duck: null, flockError: null,
  memory: { slots: 0, of, need, position, waitingSince },
});

describe('sortRunningPonds', () => {
  it('orders running Ponds oldest start first using startedAt', () => {
    const ponds = {
      'a@1': mkPond('a@1', 'alpha'),
      'b@1': mkPond('b@1', 'beta'),
      'c@1': mkPond('c@1', 'gamma'),
    };
    const views = {
      'a@1': mkView(3000),
      'b@1': mkView(1000),
      'c@1': mkView(2000),
    };
    const sorted = sortRunningPonds(['a@1', 'b@1', 'c@1'], views, ponds, []);
    expect(sorted.map((x) => x.id)).toEqual(['b@1', 'c@1', 'a@1']);
  });

  it('falls back to active runs startedAt and ignores upstream startF freshness', () => {
    const ponds = {
      'a@1': mkPond('a@1', 'alpha'),
      'b@1': mkPond('b@1', 'beta'),
      'c@1': mkPond('c@1', 'gamma'),
    };
    const views = {
      'a@1': mkView(null, 5000),
      'b@1': mkView(null, 0),
      'c@1': mkView(null, 0),
    };
    const runs: PondRun[] = [
      {
        pond: 'beta', id: 'b@1', major: 1, version: '1.0.0', f: '2026-12-15T00:00:00Z',
        startedAt: '2026-12-15T00:00:01Z', finishedAt: null, status: 'running',
        error: null, traceback: null, supersededBy: null,
      },
    ];
    const sorted = sortRunningPonds(['c@1', 'b@1', 'a@1'], views, ponds, runs);
    // b@1 has known active run start; a@1 and c@1 have unknown wall-clock start so tie-break alphabetically
    expect(sorted.map((x) => x.id)).toEqual(['b@1', 'a@1', 'c@1']);
  });

  it('expands multiple simultaneous Runs of the same Pond into separate ordered rows', () => {
    const ponds = {
      'sales@1': mkPond('sales@1', 'sales'),
      'stores@1': mkPond('stores@1', 'stores'),
    };
    const views: Record<string, NodeView> = {
      'sales@1': {
        ...mkView(1000),
        activeRuns: [
          { f: '2026-12-15T00:00:01Z', startedAt: 1000 },
          { f: '2026-12-15T00:00:03Z', startedAt: 3000 },
        ],
      },
      'stores@1': {
        ...mkView(2000),
        activeRuns: [{ f: '2026-12-15T00:00:02Z', startedAt: 2000 }],
      },
    };
    const sorted = sortRunningPonds(['sales@1', 'stores@1'], views, ponds, []);
    expect(sorted.map((x) => `${x.name}@${x.startedAt}`)).toEqual([
      'sales@1000',
      'stores@2000',
      'sales@3000',
    ]);
    expect(new Set(sorted.map((x) => x.key)).size).toBe(3);
  });
});

describe('sortWaitingPonds', () => {
  it('places memory-waiting Ponds first by queue position, then upstream-queued Ponds by oldest demand', () => {
    const ponds = {
      'm2@1': mkPond('m2@1', 'mem_second'),
      'm1@1': mkPond('m1@1', 'mem_first'),
      'q2@1': mkPond('q2@1', 'queued_later'),
      'q1@1': mkPond('q1@1', 'queued_earlier'),
    };
    const views = {
      'm2@1': mkView(null, 0, 2000),
      'm1@1': mkView(null, 0, 3000),
      'q2@1': mkView(null, 0, 9000),
      'q1@1': mkView(null, 0, 4000),
    };
    const info = {
      'm2@1': mkInfo(2, 2000, 2, 4),
      'm1@1': mkInfo(1, 1000, 0.5, 4),
      'q2@1': mkInfo(null, null),
      'q1@1': mkInfo(null, null),
    };
    const sorted = sortWaitingPonds(['m2@1', 'm1@1'], ['q2@1', 'q1@1'], views, info, ponds);
    expect(sorted.map((x) => `${x.kind}:${x.id}`)).toEqual([
      'memory:m1@1',
      'memory:m2@1',
      'queued:q1@1',
      'queued:q2@1',
    ]);
  });
});
