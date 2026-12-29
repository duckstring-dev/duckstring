import { describe, expect, it } from 'vitest';
import { computePcbLayout, POND_PCB_CONFIG, type PcbEdgeRoute } from './pcb';
import { computeLayout } from './layout';
import type { Pond, Ripple } from './types';

describe('computePcbLayout', () => {
  it('grows node height dynamically in LR when parallel incoming pins exceed base height', () => {
    const nodes = [
      { id: 's1', minWidth: 200, minBodyHeight: 62 },
      { id: 's2', minWidth: 200, minBodyHeight: 62 },
      { id: 's3', minWidth: 200, minBodyHeight: 62 },
      { id: 's4', minWidth: 200, minBodyHeight: 62 },
      { id: 's5', minWidth: 200, minBodyHeight: 62 },
      { id: 'hub', minWidth: 200, minBodyHeight: 62 },
    ];
    const edges = ['s1', 's2', 's3', 's4', 's5'].map((s) => ({
      id: `${s}->hub`,
      source: s,
      target: 'hub',
    }));

    const res = computePcbLayout(nodes, edges, { ...POND_PCB_CONFIG, direction: 'LR' });
    const hub = res.nodes.hub;
    // 5 pins at 16px pitch + 2*15px pad = 94px > 62px base
    expect(hub.height).toBeGreaterThanOrEqual(94);
    expect(hub.inPins).toHaveLength(5);
    // Pins are evenly spaced with strictly increasing offsets
    for (let i = 1; i < hub.inPins.length; i++) {
      expect(hub.inPins[i].offset - hub.inPins[i - 1].offset).toBeCloseTo(POND_PCB_CONFIG.portPitch, 5);
    }
    expect(res.crossingCount).toBe(0);
  });

  it('catches crossings even near the start of a long horizontal bus segment (no missed overpass)', () => {
    const nodes = [
      'orders_raw', 'payments_raw', 'users_raw', 'catalog_raw', 'fx_rates',
      'ledger_core', 'user_profiles', 'sku_margins',
      'revenue_cube', 'fraud_alerts', 'board_app',
    ].map((id) => ({ id, minWidth: 216, minBodyHeight: 62 }));

    const edges = [
      ['orders_raw', 'ledger_core'],
      ['payments_raw', 'ledger_core'],
      ['users_raw', 'ledger_core'],
      ['catalog_raw', 'ledger_core'],
      ['fx_rates', 'ledger_core'],
      ['orders_raw', 'user_profiles'],
      ['users_raw', 'user_profiles'],
      ['catalog_raw', 'sku_margins'],
      ['fx_rates', 'sku_margins'],
      ['ledger_core', 'revenue_cube'],
      ['ledger_core', 'fraud_alerts'],
      ['user_profiles', 'revenue_cube'],
      ['user_profiles', 'fraud_alerts'],
      ['sku_margins', 'revenue_cube'],
      ['payments_raw', 'fraud_alerts'],
      ['ledger_core', 'board_app'],
      ['revenue_cube', 'board_app'],
      ['sku_margins', 'board_app'],
      ['fraud_alerts', 'board_app'],
    ].map(([source, target], i) => ({ id: `e${i}`, source, target }));

    const res = computePcbLayout(nodes, edges, { ...POND_PCB_CONFIG, direction: 'LR' });
    // Verify the skip-rank trace crossing near the bus corner produces a via underpass.
    const payFraud = Object.values(res.edges).find((e) => e.source === 'payments_raw' && e.target === 'fraud_alerts')!;
    const ledBoard = Object.values(res.edges).find((e) => e.source === 'ledger_core' && e.target === 'board_app')!;
    expect(payFraud.vias.length + ledBoard.vias.length).toBeGreaterThanOrEqual(2);
    expect(res.crossingCount).toBeGreaterThanOrEqual(10);
  });

  it('keeps disconnected pipelines vertically separated in LR with zero inter-pipeline crossings', () => {
    const nodes = ['a', 'b', 'c', 'd'].map((id) => ({ id, minWidth: 200, minBodyHeight: 62 }));
    const edges = [
      { id: 'e1', source: 'a', target: 'b' },
      { id: 'e2', source: 'c', target: 'd' },
    ];
    const res = computePcbLayout(nodes, edges, { ...POND_PCB_CONFIG, direction: 'LR' });
    const comp1Bot = Math.max(res.nodes.a.y + res.nodes.a.height, res.nodes.b.y + res.nodes.b.height);
    const comp2Top = Math.min(res.nodes.c.y, res.nodes.d.y);
    expect(comp2Top).toBeGreaterThan(comp1Bot);
    expect(res.crossingCount).toBe(0);
  });

  it('lays out expanded Ripple DAGs inside a Pond using the same PCB pins and routes', () => {
    const ponds: Record<string, Pond> = {
      'sales@1': {
        id: 'sales@1', name: 'sales', kind: 'pond',
        isDraw: false, isSpout: false, isPuddle: false, dbt: false, isApp: false,
        sources: [], external: [],
      },
    };
    const ripples: Record<string, Ripple> = {
      'sales@1::r1': { id: 'sales@1::r1', name: 'r1', pondId: 'sales@1', parents: [] },
      'sales@1::r2': { id: 'sales@1::r2', name: 'r2', pondId: 'sales@1', parents: [] },
      'sales@1::r3': { id: 'sales@1::r3', name: 'r3', pondId: 'sales@1', parents: ['sales@1::r1', 'sales@1::r2'] },
    };
    const layout = computeLayout(ponds, ripples, {}, undefined, 'LR', null, null, new Set());
    const r3 = layout.nodes.find((n) => n.id === 'sales@1::r3')!;
    const inPins = (r3.data as { inPins?: unknown[] }).inPins;
    expect(inPins).toHaveLength(2);
    const rippleEdges = layout.edges.filter((e) => e.type === 'rippleEdge');
    expect(rippleEdges).toHaveLength(2);
    expect(rippleEdges.map((e) => (e.data?.route as PcbEdgeRoute).targetHandle).sort()).toEqual(['in-0', 'in-1']);
  });
});
