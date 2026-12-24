import type { Bounds } from './embed';

/* The flat camera: what stands in the middle of the screen, and how many pixels one unit takes. Pure. */

export interface Cam {
  x: number;
  y: number;
  k: number;
}
export interface Size {
  w: number;
  h: number;
}
export interface Point {
  x: number;
  y: number;
}
export interface Inset {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export const toWorld = (c: Cam, s: Size, p: Point): Point => ({ x: c.x + (p.x - s.w / 2) / c.k, y: c.y + (p.y - s.h / 2) / c.k });
export const toScreen = (c: Cam, s: Size, p: Point): Point => ({ x: (p.x - c.x) * c.k + s.w / 2, y: (p.y - c.y) * c.k + s.h / 2 });

/** Zoom to `k` with the point under `p` staying under it. */
export function zoomAt(c: Cam, s: Size, p: Point, k: number): Cam {
  const w = toWorld(c, s, p);
  return { k, x: w.x - (p.x - s.w / 2) / k, y: w.y - (p.y - s.h / 2) / k };
}
export const panBy = (c: Cam, dx: number, dy: number): Cam => ({ ...c, x: c.x - dx / c.k, y: c.y - dy / c.k });

/** Everything in view, inside what the panels leave free. */
export function fitTo(b: Bounds, s: Size, i: Inset): Cam {
  const w = Math.max(80, s.w - i.left - i.right);
  const h = Math.max(80, s.h - i.top - i.bottom);
  const k = Math.min(w / (b.x1 - b.x0), h / (b.y1 - b.y0));
  return { k, x: (b.x0 + b.x1) / 2 + (i.right - i.left) / 2 / k, y: (b.y0 + b.y1) / 2 + (i.bottom - i.top) / 2 / k };
}

/** At least a corner of the picture stays on the screen. */
export const hold = (c: Cam, b: Bounds, kMin: number, kMax: number): Cam => ({
  k: Math.max(kMin, Math.min(kMax, c.k)),
  x: Math.max(b.x0, Math.min(b.x1, c.x)),
  y: Math.max(b.y0, Math.min(b.y1, c.y)),
});
