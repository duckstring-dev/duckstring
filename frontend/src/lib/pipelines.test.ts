import { describe, expect, it } from 'vitest';
import {
  buildRoutedSplinePath,
  computeLineageHighlight,
  computePipelines,
  routeDagEdges,
  type EdgeRoute,
} from './pipelines';
import { computeLayout } from './layout';
import type { Pond } from './types';

const pond = (id: string, sources: string[] = [], external: string[] = []): Pond => ({
  id,
  name: id.split('@')[0],
  kind: sources.length === 0 ? 'inlet' : 'pond',
  isDraw: false,
  isSpout: false,
  isPuddle: false,
  dbt: false,
  isApp: false,
  sources,
  external,
});

describe('computePipelines', () => {
  it('partitions disconnected DAGs and names each by its root Ponds', () => {
    const ponds = {
      'transactions@1': pond('transactions@1'),
      'products@1': pond('products@1'),
      'sales@1': pond('sales@1', ['transactions@1', 'products@1']),
      'reports@1': pond('reports@1', ['sales@1']),
      'clicks@1': pond('clicks@1'),
      'sessions@1': pond('sessions@1', ['clicks@1']),
      'lonely@1': pond('lonely@1'),
    };
    const groups = computePipelines(ponds);
    expect(groups.map((g) => ({ label: g.label, count: g.pondIds.length, outlets: g.outlets }))).toEqual([
      { label: 'products, transactions', count: 4, outlets: ['reports'] },
      { label: 'clicks', count: 2, outlets: ['sessions'] },
      { label: 'lonely', count: 1, outlets: ['lonely'] },
    ]);
  });

  it('keeps Ponds sharing a declared external source in the same pipeline', () => {
    const ponds = {
      'a@1': pond('a@1', [], ['GDELT']),
      'b@1': pond('b@1', [], ['GDELT']),
    };
    const groups = computePipelines(ponds);
    expect(groups).toHaveLength(1);
    expect(groups[0].pondIds).toEqual(['a@1', 'b@1']);
  });

  it('truncates labels neatly when a pipeline has 3+ roots', () => {
    const ponds = {
      'a@1': pond('a@1'),
      'b@1': pond('b@1'),
      'c@1': pond('c@1'),
      'd@1': pond('d@1'),
      'out@1': pond('out@1', ['a@1', 'b@1', 'c@1', 'd@1']),
    };
    const groups = computePipelines(ponds);
    expect(groups[0].label).toBe('a, b +2');
    expect(groups[0].outlets).toEqual(['out']);
  });
});

describe('computeLineageHighlight', () => {
  it('collects upstream and downstream nodes and edges from focus Pond', () => {
    const ponds = {
      'a@1': pond('a@1'),
      'b@1': pond('b@1', ['a@1']),
      'c@1': pond('c@1', ['b@1']),
      'other@1': pond('other@1'),
    };
    const hl = computeLineageHighlight('b@1', ponds)!;
    expect([...hl.nodes].sort()).toEqual(['a@1', 'b@1', 'c@1']);
    expect([...hl.edges].sort()).toEqual(['a@1->b@1', 'b@1->c@1']);
  });
});

describe('routeDagEdges & buildRoutedSplinePath', () => {
  it('uses a pure monotonic direct sigmoid whenever no intermediate node blocks the path', () => {
    const rects = [
      { id: 'a', x: 0, y: 200, width: 200, height: 60 },
      { id: 'b', x: 320, y: 80, width: 200, height: 60 },
    ];
    const routes = routeDagEdges(
      [
        {
          id: 'e1',
          sourceId: 'a',
          targetId: 'b',
          endpoints: { sx: 200, sy: 230, tx: 320, ty: 110 },
          // Even if dagre handed back an awkward midpoint, unobstructed edges stay pure direct sigmoids.
          dagrePoints: [
            { x: 200, y: 230 },
            { x: 260, y: 280 },
            { x: 320, y: 110 },
          ],
        },
      ],
      rects,
      false,
    );
    expect(routes.e1).toEqual({ kind: 'direct' });
    const d = buildRoutedSplinePath(200, 230, 320, 110, routes.e1, false);
    expect(d.startsWith('M 200 230 C ')).toBe(true);
    expect(d.endsWith('320.0 110.0')).toBe(true);
  });

  it('picks a monotonic corridor around an intermediate obstacle when a monotonic lane exists', () => {
    const rects = [
      { id: 'src', x: 0, y: 170, width: 200, height: 60 }, // center y=200
      { id: 'mid', x: 320, y: 180, width: 200, height: 60 }, // y in [180, 240]
      { id: 'dst', x: 640, y: 290, width: 200, height: 60 }, // center y=320
    ];
    const routes = routeDagEdges(
      [
        {
          id: 'skip',
          sourceId: 'src',
          targetId: 'dst',
          endpoints: { sx: 200, sy: 200, tx: 640, ty: 320 },
        },
      ],
      rects,
      false,
    );
    expect(routes.skip.kind).toBe('corridor');
    if (routes.skip.kind === 'corridor') {
      // Strictly below mid (240 + clearance) AND strictly between sy (200) and ty (320) -> 100% monotonic!
      expect(routes.skip.vLane).toBeGreaterThan(240);
      expect(routes.skip.vLane).toBeLessThanOrEqual(320);
      expect(routes.skip.uEnter).toBeLessThan(320);
      expect(routes.skip.uExit).toBeGreaterThan(520);
    }
    const d = buildRoutedSplinePath(200, 200, 640, 320, routes.skip, false);
    expect(d).toContain(' L ');
    expect(d.endsWith('640.0 320.0')).toBe(true);
  });

  it('routes cleanly around a directly centered obstacle on a horizontal skip edge', () => {
    const rects = [
      { id: 'a', x: 0, y: 100, width: 200, height: 60 },
      { id: 'b', x: 320, y: 100, width: 200, height: 60 },
      { id: 'c', x: 640, y: 100, width: 200, height: 60 },
    ];
    const routes = routeDagEdges(
      [
        {
          id: 'ac',
          sourceId: 'a',
          targetId: 'c',
          endpoints: { sx: 200, sy: 130, tx: 640, ty: 130 },
        },
      ],
      rects,
      false,
    );
    expect(routes.ac.kind).toBe('corridor');
    if (routes.ac.kind === 'corridor') {
      expect(routes.ac.vLane < 100 || routes.ac.vLane > 160).toBe(true);
    }
  });

  it('attaches PCB routes in computeLayout and respects visiblePondIds filtering', () => {
    const ponds = {
      'a@1': pond('a@1'),
      'b@1': pond('b@1', ['a@1']),
      'c@1': pond('c@1', ['a@1', 'b@1']),
      'isolated@1': pond('isolated@1'),
    };
    const full = computeLayout(ponds, {}, {});
    const adjEdge = full.edges.find((e) => e.id === 'pe-a@1-b@1');
    const skipEdge = full.edges.find((e) => e.id === 'pe-a@1-c@1');
    expect((adjEdge?.data as { route?: { topSegments: unknown[] } })?.route?.topSegments.length).toBeGreaterThanOrEqual(1);
    expect((skipEdge?.data as { route?: { topSegments: unknown[] } })?.route?.topSegments.length).toBeGreaterThanOrEqual(1);

    const filtered = computeLayout(ponds, {}, {}, undefined, 'LR', null, null, new Set(), new Set(['a@1', 'b@1', 'c@1']));
    expect(filtered.nodes.map((n) => n.id).sort()).toEqual(['a@1', 'b@1', 'c@1']);
  });
});
