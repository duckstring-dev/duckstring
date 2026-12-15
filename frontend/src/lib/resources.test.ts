import { describe, expect, it } from 'vitest';
import { formatActiveDuration, formatBytes, formatBytesInput, formatCpu, scopeLabel, formatSlots, slotsWord } from './resources';

describe('resources formatters', () => {
  it('formats bytes cleanly across B, KB, MB, GB', () => {
    expect(formatBytes(null)).toBe('—');
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(250_000_000)).toBe('250 MB');
    expect(formatBytes(1_500_000_000)).toBe('1.5 GB');
    expect(formatBytes(128_000_000_000)).toBe('128 GB');
  });

  it('formats bytes for user-editable inputs', () => {
    expect(formatBytesInput(null)).toBe('');
    expect(formatBytesInput(512_000_000)).toBe('512MB');
    expect(formatBytesInput(4_000_000_000)).toBe('4GB');
    expect(formatBytesInput(1_500_000_000)).toBe('1.5GB');
  });

  it('formats CPU percentages and active durations', () => {
    expect(formatCpu(null)).toBe('—');
    expect(formatCpu(3.45)).toBe('3.5%');
    expect(formatCpu(42.3)).toBe('42%');
    expect(formatActiveDuration(0)).toBe('0s');
    expect(formatActiveDuration(45)).toBe('45s');
    expect(formatActiveDuration(180)).toBe('3.0m');
    expect(formatActiveDuration(7200)).toBe('2.0h');
  });

  it('formats scope labels nicely', () => {
    expect(scopeLabel('#records')).toBe('Records (PostgreSQL)');
    expect(scopeLabel('catchment')).toBe('Catchment');
    expect(scopeLabel('sales_enriched@1')).toBe('sales_enriched');
  });
});

describe('formatSlots', () => {
  it('shows whole slots as they are and a fraction to two places', () => {
    expect(formatSlots(4)).toBe('4');
    expect(formatSlots(0.25)).toBe('0.25');
    expect(formatSlots(0.064)).toBe('0.06');
    expect(formatSlots(2.75)).toBe('2.8');
    expect(slotsWord(1)).toBe('slot');
    expect(slotsWord(0.5)).toBe('slots');
  });
});
