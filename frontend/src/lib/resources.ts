// Compact formatters for memory, CPU, and active durations shared across Resources UI.

export function formatBytes(bytes: number | null | undefined, digits = 1): string {
  if (bytes == null || !Number.isFinite(bytes)) return '—';
  const abs = Math.abs(bytes);
  if (abs >= 1e9) {
    const gb = bytes / 1e9;
    return `${gb >= 100 ? gb.toFixed(0) : gb.toFixed(digits)} GB`;
  }
  if (abs >= 1e6) {
    const mb = bytes / 1e6;
    return `${mb >= 100 ? mb.toFixed(0) : mb.toFixed(digits)} MB`;
  }
  if (abs >= 1e3) return `${(bytes / 1e3).toFixed(0)} KB`;
  return `${Math.round(bytes)} B`;
}

/** A count of memory slots: whole, or a fraction when a Pond declares less than a slot. */
export function formatSlots(n: number): string {
  if (Number.isInteger(n)) return String(n);
  return n >= 1 ? n.toFixed(1) : n.toFixed(2);
}

/** "slot" or "slots" for a count, for a whole one only. */
export function slotsWord(n: number): string {
  return n === 1 ? 'slot' : 'slots';
}

export function formatBytesInput(bytes: number | null | undefined): string {
  if (bytes == null || bytes <= 0) return '';
  if (bytes >= 1e9 && bytes % 1e8 === 0) {
    const gb = bytes / 1e9;
    return `${Number.isInteger(gb) ? gb : gb.toFixed(1)}GB`;
  }
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(2).replace(/\.?0+$/, '')}GB`;
  return `${Math.round(bytes / 1e6)}MB`;
}

export function formatCpu(pct: number | null | undefined): string {
  if (pct == null || !Number.isFinite(pct)) return '—';
  return `${pct >= 10 ? pct.toFixed(0) : pct.toFixed(1)}%`;
}

export function formatActiveDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return '0s';
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)}s`;
  const mins = seconds / 60;
  if (mins < 60) return `${mins < 10 ? mins.toFixed(1) : Math.round(mins)}m`;
  const hrs = mins / 60;
  if (hrs < 48) return `${hrs.toFixed(1)}h`;
  return `${(hrs / 24).toFixed(1)}d`;
}

export function scopeLabel(scope: string): string {
  if (scope === '#records') return 'Records (PostgreSQL)';
  if (scope === 'catchment') return 'Catchment';
  const at = scope.lastIndexOf('@');
  return at > 0 ? scope.slice(0, at) : scope;
}
