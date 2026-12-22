'use client';

import { useSyncExternalStore } from 'react';
import { formatAge } from './store';

// Lightweight isolated clock so relative timestamps ("12s", "04m") stay live without
// re-rendering DagCanvas, PondNode, or RippleNode every second.
let currentNow = Date.now();
const smoothListeners = new Set<() => void>();
const fastListeners = new Set<() => void>();
const slowListeners = new Set<() => void>();
let smoothTimer: ReturnType<typeof setInterval> | null = null;
let fastTimer: ReturnType<typeof setInterval> | null = null;
let slowTimer: ReturnType<typeof setInterval> | null = null;

function subscribeSmooth(cb: () => void): () => void {
  currentNow = Date.now();
  smoothListeners.add(cb);
  if (!smoothTimer) {
    smoothTimer = setInterval(() => {
      currentNow = Date.now();
      for (const l of smoothListeners) l();
    }, 100);
  }
  return () => {
    smoothListeners.delete(cb);
    if (smoothListeners.size === 0 && smoothTimer) {
      clearInterval(smoothTimer);
      smoothTimer = null;
    }
  };
}

function subscribeNone(): () => void {
  return () => {};
}

function subscribeFast(cb: () => void): () => void {
  currentNow = Date.now();
  fastListeners.add(cb);
  if (!fastTimer) {
    fastTimer = setInterval(() => {
      currentNow = Date.now();
      for (const l of fastListeners) l();
    }, 1000);
  }
  return () => {
    fastListeners.delete(cb);
    if (fastListeners.size === 0 && fastTimer) {
      clearInterval(fastTimer);
      fastTimer = null;
    }
  };
}

function subscribeSlow(cb: () => void): () => void {
  slowListeners.add(cb);
  if (!slowTimer) {
    slowTimer = setInterval(() => {
      currentNow = Date.now();
      for (const l of slowListeners) l();
    }, 15_000);
  }
  return () => {
    slowListeners.delete(cb);
    if (slowListeners.size === 0 && slowTimer) {
      clearInterval(slowTimer);
      slowTimer = null;
    }
  };
}

const getSnapshot = () => currentNow;
const getServerSnapshot = () => currentNow;

/** Live timestamp hook: ticks every 1s when `fast`, else every 15s. */
export function useNow(fast = true): number {
  return useSyncExternalStore(fast ? subscribeFast : subscribeSlow, getSnapshot, getServerSnapshot);
}

/** Smooth 100ms stopwatch clock for active run timers (no work when `active` is false). */
export function useSmoothNow(active = true): number {
  return useSyncExternalStore(active ? subscribeSmooth : subscribeNone, getSnapshot, getServerSnapshot);
}

/**
 * Isolated relative-age text leaf. Only subscribes to the 1s clock while age < 60s;
 * older timestamps drop to a 15s tick so 100 idle Ponds do virtually zero work.
 */
export function FreshnessAge({ ts, prefix = '', suffix = '' }: { ts: number; prefix?: string; suffix?: string }) {
  // The shared clock's last reading: if it is stale the age reads young, so this only ever errs towards ticking fast.
  const needsFast = ts > 0 && getSnapshot() - ts < 65_000;
  const now = useNow(needsFast);
  const text = formatAge(ts, now);
  if (!ts) return <>{text}</>;
  return <>{prefix}{text}{suffix}</>;
}
