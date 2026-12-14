'use client';

import { createContext, useContext } from 'react';
import type { PondId } from '@/lib/types';

export interface LineageHighlight {
  nodes: Set<PondId>;
  edges: Set<string>;
}

export interface CanvasInteractions {
  highlight: LineageHighlight | null;
  onPondContextMenu: (pondId: PondId, x: number, y: number) => void;
}

export const CanvasContext = createContext<CanvasInteractions>({
  highlight: null,
  onPondContextMenu: () => {},
});

export function useCanvasContext(): CanvasInteractions {
  return useContext(CanvasContext);
}
