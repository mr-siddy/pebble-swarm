import type { Size } from './camera';
import { INK, PAPER } from './model';

/*
 * Names. A large circle carries its name inside; beside a smaller one it stands in dark letters
 * with a light edge. The largest come first, and a name that would cover another is left out:
 * zooming in makes room for more.
 */

export interface Label {
  text: string;
  x: number;
  y: number;
  r: number;
  /** Colour of letters on the circle itself. */
  inside: string;
  /** Pointed at: always written, on top. */
  first: boolean;
  /** A dot: written only on itself, once it is large enough. */
  small?: boolean;
  faded: number;
}

const FONT = '"IBM Plex Sans", sans-serif';
const MAX_OUTSIDE = 60;
/** The same words are not written again and again. */
const MAX_SAME = 2;
const widths = new Map<string, number>();

/** Width at 1 px, which grows evenly with the size. */
function width(pen: CanvasRenderingContext2D, text: string): number {
  let w = widths.get(text);
  if (w === undefined) {
    pen.font = `500 100px ${FONT}`;
    w = pen.measureText(text).width / 100;
    if (widths.size > 4000) widths.clear();
    // measured before the font has loaded: measure again later
    if (typeof document === 'undefined' || document.fonts.check(`500 12px ${FONT}`)) widths.set(text, w);
  }
  return w;
}

/** In up to three lines, broken at spaces and hyphens so that the longest is short. */
export function wrap(text: string, size: (s: string) => number): string[] {
  const words = text.split(/(?<=[-_/])(?=.{4})|\s+(?!\d+$)/).filter(Boolean);
  let best = [text];
  let most = size(text);
  const gap = (a: string, b: string) => (/[-_/]$/.test(a) ? a + b : `${a} ${b}`);
  const join = (w: string[]) => w.reduce((a, b) => gap(a, b));
  for (let i = 1; i < words.length; i++) {
    const two = [join(words.slice(0, i)), join(words.slice(i))];
    const w = Math.max(...two.map(size));
    if (w < most * 0.8 || (best.length === 2 && w < most)) { best = two; most = w; }
  }
  if (words.length > 2)
    for (let i = 1; i < words.length - 1; i++)
      for (let j = i + 1; j < words.length; j++) {
        const three = [join(words.slice(0, i)), join(words.slice(i, j)), join(words.slice(j))];
        const w = Math.max(...three.map(size));
        if (w < most * 0.72) { best = three; most = w; }
      }
  return best;
}

const wrapped = new Map<string, string[]>();

export function labels(pen: CanvasRenderingContext2D, list: Label[], size: Size, taken: [number, number, number, number][] = []) {
  const clear = (x0: number, y0: number, x1: number, y1: number) => taken.every((b) => x1 < b[0] || x0 > b[2] || y1 < b[1] || y0 > b[3]);
  list.sort((a, b) => Number(b.first) - Number(a.first) || b.r - a.r);
  let outside = 0;
  const same = new Map<string, number>();
  const beside: Label[] = [];
  for (const l of list) {
    pen.globalAlpha = 1 - l.faded * 0.75;
    const one = (s: string) => width(pen, s);
    let lines = wrapped.get(l.text);
    if (!lines) {
      lines = wrap(l.text, one);
      if (wrapped.size > 4000) wrapped.clear();
      if (widths.has(l.text)) wrapped.set(l.text, lines);
    }
    const w = Math.max(...lines.map(one));
    // the largest letters whose corners stay inside the circle
    const px = Math.min(30, (l.r * 0.93) / Math.hypot(w / 2, lines.length * 0.58));
    if (px >= 9.5) {
      pen.font = `500 ${px}px ${FONT}`;
      pen.textAlign = 'center';
      pen.fillStyle = l.inside;
      lines.forEach((s, i) => pen.fillText(s, l.x, l.y + (i - (lines.length - 1) / 2) * px * 1.14 + px * 0.04));
      taken.push([l.x - l.r * 0.8, l.y - l.r * 0.8, l.x + l.r * 0.8, l.y + l.r * 0.8]);
      continue;
    }
    if (!l.small || l.first) beside.push(l);
  }
  for (const l of beside) {
    pen.globalAlpha = 1 - l.faded * 0.75;
    if (!l.first && (l.r < 4.5 || outside >= MAX_OUTSIDE || (same.get(l.text) ?? 0) >= MAX_SAME)) continue;
    const s = l.first ? 14 : 12.5;
    const len = width(pen, l.text) * s;
    const spots: [number, CanvasTextAlign][] = [[l.x + l.r + 6, 'left'], [l.x - l.r - 6, 'right']];
    for (const [x, side] of spots) {
      const x0 = side === 'left' ? x : x - len;
      if (!l.first && (!clear(x0 - 3, l.y - s * 0.7, x0 + len + 3, l.y + s * 0.7) || x0 < 4 || x0 + len > size.w - 4)) continue;
      pen.font = `500 ${s}px ${FONT}`;
      pen.textAlign = side;
      pen.strokeStyle = PAPER;
      pen.lineWidth = 3.6;
      pen.strokeText(l.text, x, l.y);
      pen.fillStyle = INK;
      pen.fillText(l.text, x, l.y);
      taken.push([x0 - 3, l.y - s * 0.7, x0 + len + 3, l.y + s * 0.7]);
      outside++;
      same.set(l.text, (same.get(l.text) ?? 0) + 1);
      break;
    }
  }
  pen.globalAlpha = 1;
}
