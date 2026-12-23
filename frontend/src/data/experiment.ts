import type { Experiment, Interval, Run } from './api';

/* What the experiment screen draws, worked out from swarmd's report. Pure. */

export const signedPct = (v: number) => `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(Math.round(v * 100))}%`;
export const times = (v: number) => v.toFixed(2) + '×';
export const minutes = (s: number | null) => (s === null ? '–' : s < 60 ? `${Math.round(s)} s` : `${(s / 60).toFixed(1)} min`);

/** Positions 0..1 along an axis. What lies past an end is not drawn: `cut` says on which sides there is more. */
export interface Bar {
  at: number | null;
  from: number;
  to: number;
  cut: { low: boolean; high: boolean };
}

export interface Axis {
  ticks: number[];
  neutral: number;
  label: (v: number) => string;
  /** 0..1 before clamping */
  pos: (v: number) => number;
}
export const DIFFERENCE: Axis = { ticks: [-1, -0.5, 0, 0.5, 1], neutral: 0, label: signedPct, pos: (v) => (v + 1) / 2 };
/** Ratios on a log scale: half the cost is as far from equal as twice the cost. */
export const RATIO: Axis = { ticks: [0.25, 0.5, 1, 2, 4], neutral: 1, label: (v) => v + '×', pos: (v) => (v <= 0 ? -Infinity : (Math.log2(v) + 2) / 4) };

const clamp = (v: number) => Math.min(1, Math.max(0, v));

/** null when there is no interval to draw: neither bound is known. */
export function bar(x: Interval, axis: Axis): Bar | null {
  const p = x.value === null ? null : axis.pos(x.value);
  const at = p === null || p < 0 || p > 1 ? null : p;
  if (x.low === null && x.high === null) return p === null ? null : { at, from: clamp(p), to: clamp(p), cut: { low: p < 0, high: p > 1 } };
  const low = x.low === null ? -Infinity : axis.pos(x.low);
  const high = x.high === null ? Infinity : axis.pos(x.high);
  return { at, from: clamp(low), to: clamp(high), cut: { low: low < 0, high: high > 1 } };
}

export function intervalText(x: Interval, f: (v: number) => string): string {
  if (x.value === null && x.low === null && x.high === null) return 'cannot be worked out yet';
  const range = x.low === null && x.high === null ? 'no interval yet' : `${x.low === null ? 'no lower limit' : f(x.low)} to ${x.high === null ? 'no upper limit' : f(x.high)}`;
  return `${x.value === null ? '?' : f(x.value)} (${range})`;
}

/** The runs as a grid: a row per task and repeat, in the order they first run; a cell per strategy. */
export function grid(e: Experiment): { task: string; repeat: number; cells: (Run | undefined)[] }[] {
  const rows = new Map<string, { task: string; repeat: number; cells: (Run | undefined)[] }>();
  for (const r of e.runs) {
    const key = `${r.repeat}/${r.task}`;
    if (!rows.has(key)) rows.set(key, { task: r.task, repeat: r.repeat, cells: e.strategies.map(() => undefined) });
    rows.get(key)!.cells[e.strategies.indexOf(r.strategy)] = r;
  }
  return [...rows.values()];
}
