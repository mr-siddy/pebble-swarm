import { hashString } from '../lib/rng';
import type { Graph } from './model';

/*
 * Where every circle goes. Nothing has a place of its own: circles push each other away, lines
 * pull their two ends together, and the whole is drawn loosely to the middle. What works together
 * ends up together. Colour has no say in it. No two circles overlap.
 *
 * The same graph always gives the same picture. When a graph grows, it starts from where things
 * are and gives way a little around what is new.
 */

export interface Place {
  x: number;
  y: number;
  r: number;
}
export interface Layout {
  key: string;
  places: Map<string, Place>;
  /** The boxes float among the circles: their middle, and their size. */
  boxes: Map<string, { x: number; y: number; w: number; h: number }>;
  /** How many lines it was made with. */
  lines: number;
}

/** The picture is wider than tall, like the screen. */
const WIDE = 1.9;
/** How much of the picture is covered by circles. */
const FILL = 0.37;
const PULL = 0.05;
const GRID = 26;
const TURN = Math.PI * (3 - Math.sqrt(5));
const noise = (id: string) => (hashString(id) % 9973) / 9973;

/** Which places are taken, found by square. */
class Room {
  private cells = new Map<number, Place[]>();
  constructor(private size: number) {}
  private each(x: number, y: number, r: number, f: (k: number) => boolean) {
    const s = this.size;
    for (let i = Math.floor((x - r) / s); i <= Math.floor((x + r) / s); i++)
      for (let j = Math.floor((y - r) / s); j <= Math.floor((y + r) / s); j++) if (f((i + 5000) * 10007 + j + 5000)) return true;
    return false;
  }
  free(x: number, y: number, r: number): boolean {
    return !this.each(x, y, r, (k) => {
      const list = this.cells.get(k);
      if (list) for (const p of list) if ((p.x - x) ** 2 + (p.y - y) ** 2 < (p.r + r) ** 2) return true;
      return false;
    });
  }
  add(p: Place) {
    this.each(p.x, p.y, p.r, (k) => {
      const list = this.cells.get(k);
      if (list) list.push(p);
      else this.cells.set(k, [p]);
      return false;
    });
  }
}

/** Circles, and boxes treated as circles, on their way to a place. */
interface Bodies {
  n: number;
  x: Float64Array; y: Float64Array; vx: Float64Array; vy: Float64Array;
  /** Radius with the space kept around it. */
  r: Float64Array;
  /** How hard it pushes others. */
  m: Float64Array;
  /** A small one goes along with the large one it belongs to, and so stays around it. Itself, if none. */
  with: Int32Array;
}
interface Springs { a: Int32Array; b: Int32Array; long: Float64Array; ka: Float64Array; kb: Float64Array }

function relax(o: Bodies, s: Springs, rounds: number, heat: number) {
  const { n, x, y, vx, vy, r } = o;
  const G = GRID + 1;
  const mass = new Float64Array(G * G), fx = new Float64Array(G * G), fy = new Float64Array(G * G);
  const gx = new Float64Array(n), gy = new Float64Array(n);
  let most = 1;
  for (let i = 0; i < n; i++) most = Math.max(most, r[i]);
  for (let round = 0; round < rounds; round++) {
    const hot = heat * Math.pow(1 - round / rounds, 1.2) + 0.01;
    for (let k = 0; k < s.a.length; k++) {
      const a = s.a[k], b = s.b[k];
      const dx = x[b] - x[a], dy = y[b] - y[a];
      const d = Math.hypot(dx, dy) || 1e-3;
      const f = ((d - s.long[k]) / d) * hot;
      vx[a] += dx * f * s.ka[k]; vy[a] += dy * f * s.ka[k];
      vx[b] -= dx * f * s.kb[k]; vy[b] -= dy * f * s.kb[k];
    }
    // the push of all on all, summed up on a coarse grid
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (let i = 0; i < n; i++) { x0 = Math.min(x0, x[i]); x1 = Math.max(x1, x[i]); y0 = Math.min(y0, y[i]); y1 = Math.max(y1, y[i]); }
    const cw = Math.max(1, (x1 - x0) / GRID), ch = Math.max(1, (y1 - y0) / GRID);
    mass.fill(0);
    for (let i = 0; i < n; i++) {
      const u = (x[i] - x0) / cw, v = (y[i] - y0) / ch;
      const p = Math.min(GRID - 1, u | 0), q = Math.min(GRID - 1, v | 0), fu = u - p, fv = v - q, m = o.m[i], c = q * G + p;
      mass[c] += m * (1 - fu) * (1 - fv); mass[c + 1] += m * fu * (1 - fv);
      mass[c + G] += m * (1 - fu) * fv; mass[c + G + 1] += m * fu * fv;
    }
    const soft = cw * ch;
    for (let c = 0; c < G * G; c++) {
      let sx = 0, sy = 0;
      const cx = c % G, cy = (c / G) | 0;
      for (let k = 0; k < G * G; k++) {
        if (mass[k] === 0) continue;
        const dx = ((cx - (k % G)) * cw) / WIDE, dy = (cy - ((k / G) | 0)) * ch;
        const f = mass[k] / (dx * dx + dy * dy + soft);
        sx += dx * f; sy += dy * f;
      }
      fx[c] = sx; fy[c] = sy;
    }
    const push = (PULL / FILL) * hot, pull = PULL * hot;
    for (let i = 0; i < n; i++) {
      if (o.with[i] !== i) continue;
      const u = (x[i] - x0) / cw, v = (y[i] - y0) / ch;
      const p = Math.min(GRID - 1, u | 0), q = Math.min(GRID - 1, v | 0), fu = u - p, fv = v - q, c = q * G + p;
      const at = (f: Float64Array) => (f[c] * (1 - fu) + f[c + 1] * fu) * (1 - fv) + (f[c + G] * (1 - fu) + f[c + G + 1] * fu) * fv;
      gx[i] = at(fx) * push * WIDE - x[i] * pull;
      gy[i] = at(fy) * push - y[i] * pull;
    }
    for (let i = 0; i < n; i++) {
      if (o.with[i] === i) { vx[i] += gx[i]; vy[i] += gy[i]; }
      const fast = Math.hypot(vx[i], vy[i]), cap = most * 1.5;
      const slow = 0.62 * (fast > cap ? cap / fast : 1);
      vx[i] *= slow;
      vy[i] *= slow;
    }
    for (let i = 0; i < n; i++) {
      const w = o.with[i];
      x[i] += vx[i] + (w === i ? 0 : vx[w]);
      y[i] += vy[i] + (w === i ? 0 : vy[w]);
    }
    apart(o, most);
  }
}

/** Two circles that touch move apart, the smaller one further. The large ones are few: each looks at all its neighbours. */
function apart({ n, x, y, r }: Bodies, most: number) {
  // circles of about the same size share a grid, so that a few large ones do not slow down the small
  for (let top = most * 1.001; top > 0; top = top > 3 ? top / 3 : 0) {
    const size = top * 2;
    const cells = new Map<number, number[]>();
    const key = (i: number, j: number) => (i + 40000) * 80021 + j + 40000;
    const large: number[] = [];
    for (let i = 0; i < n; i++) {
      if (r[i] > top) continue;
      const k = key(Math.floor(x[i] / size), Math.floor(y[i] / size));
      const list = cells.get(k);
      if (list) list.push(i); else cells.set(k, [i]);
      if (r[i] > top / 3) large.push(i);
    }
    for (const i of large) {
      const p = Math.floor(x[i] / size), q = Math.floor(y[i] / size);
      for (let u = p - 1; u <= p + 1; u++)
        for (let v = q - 1; v <= q + 1; v++) {
          const list = cells.get(key(u, v));
          if (!list) continue;
          for (const j of list) {
            if (j === i || (r[j] > top / 3 && j < i)) continue;
            const dx = x[j] - x[i], dy = y[j] - y[i], need = r[i] + r[j], d2 = dx * dx + dy * dy;
            if (d2 >= need * need) continue;
            const d = Math.sqrt(d2) || 1e-3;
            const f = ((need - d) / d) * 0.7, mi = r[i] * r[i], mj = r[j] * r[j], w = mj / (mi + mj);
            x[i] -= dx * f * w; y[i] -= dy * f * w;
            x[j] += dx * f * (1 - w); y[j] += dy * f * (1 - w);
          }
        }
    }
  }
}

export function layout(g: Graph, old?: Layout): Layout {
  const was = old && old.key === g.key ? old : undefined;
  const boxes = g.boxes.filter((b) => b.links.length > 0);
  const area = g.nodes.reduce((a, n) => a + n.r * n.r, 0);
  // a box is as large as a middling circle, so its name can be read when all is in view
  const bh = Math.max(26, Math.sqrt(area / FILL) * 0.075);
  const bw = bh * 3.4;
  const lines = g.links.length + boxes.reduce((a, b) => a + b.links.length, 0);
  // the same circles with other colours: nothing moves
  if (was && was.lines === lines && was.boxes.size === boxes.length && was.places.size === g.nodes.length && g.nodes.every((n) => was.places.get(n.id)?.r === n.r)) return was;

  const n = g.nodes.length + boxes.length;
  const index = new Map<string, number>();
  g.nodes.forEach((x, i) => index.set(x.id, i));
  const o: Bodies = { n, x: new Float64Array(n), y: new Float64Array(n), vx: new Float64Array(n), vy: new Float64Array(n), r: new Float64Array(n), m: new Float64Array(n), with: new Int32Array(n) };
  g.nodes.forEach((x, i) => (o.r[i] = x.r * 1.07 + (x.dot ? 1.4 : 3)));
  boxes.forEach((_, i) => (o.r[g.nodes.length + i] = bw * 0.46));

  const small = (i: number) => { const up = g.nodes[i]?.near && index.get(g.nodes[i].near!); return up !== undefined && up !== '' && (g.nodes[i].dot || o.r[i] < o.r[up] * 0.6) ? up : i; };
  for (let i = 0; i < n; i++) {
    o.m[i] = o.r[i] ** 2 * (i < g.nodes.length ? 1 : 0.2);
    let k = i;
    for (let step = 0; step < 8 && small(k) !== k; step++) k = small(k);
    o.with[i] = k;
  }

  const ends: [number, number, number][] = g.links.map((l) => [index.get(l.a)!, index.get(l.b)!, l.kind === 'part' ? 1 : l.kind === 'built' ? 0.5 : 0.75]);
  boxes.forEach((b, i) => { for (const l of b.links) ends.push([index.get(l.node)!, g.nodes.length + i, 0.12]); });
  const degree = new Float64Array(n);
  for (const [a, b, k] of ends) { degree[a] += k; degree[b] += k; }
  const m = ends.length;
  const s: Springs = { a: new Int32Array(m), b: new Int32Array(m), long: new Float64Array(m), ka: new Float64Array(m), kb: new Float64Array(m) };
  ends.forEach(([a, b, k], i) => {
    s.a[i] = a; s.b[i] = b;
    // small ones stand at different distances, like a loose swarm
    const near = b < g.nodes.length && o.with[b] !== b ? noise(g.nodes[b].id) * Math.min(o.r[a], 60) * 0.7 : 0;
    s.long[i] = (o.r[a] + o.r[b]) * 1.12 + 4 + near;
    // one with many lines is moved less by each
    const f = (k * 0.8) / Math.max(1, Math.min(degree[a], degree[b])), w = degree[b] / (degree[a] + degree[b]);
    s.ka[i] = f * w; s.kb[i] = f * (1 - w);
  });

  // where it starts: where it was; beside what it belongs to; or on a spiral, the largest in the middle
  const set = new Uint8Array(n);
  if (was) {
    g.nodes.forEach((x, i) => { const p = was.places.get(x.id); if (p) { o.x[i] = p.x; o.y[i] = p.y; set[i] = 1; } });
    boxes.forEach((b, i) => { const p = was.boxes.get(b.id); if (p) { o.x[g.nodes.length + i] = p.x; o.y[g.nodes.length + i] = p.y; set[g.nodes.length + i] = 1; } });
  }
  const radius = Math.sqrt(area / FILL);
  const free = g.nodes.map((_, i) => i).filter((i) => !set[i] && !g.nodes[i].near).sort((a, b) => o.r[b] - o.r[a] || a - b);
  const turn = noise(g.key) * 6.283;
  free.forEach((i, k) => {
    const d = radius * (was ? 0.75 : 0.8 * Math.sqrt((k + 0.5) / free.length)), a = turn + (k + (was ? was.places.size : 0)) * TURN;
    o.x[i] = Math.cos(a) * d * WIDE; o.y[i] = Math.sin(a) * d; set[i] = 1;
  });
  const start = (i: number, seen: number) => {
    if (set[i]) return;
    set[i] = 1; // also ends a circle of references
    const id = g.nodes[i].id, up = index.get(g.nodes[i].near!) ?? -1;
    if (up >= 0 && seen < 400) start(up, seen + 1);
    const a = noise(id) * 6.283, d = up >= 0 ? o.r[up] + o.r[i] + noise(id + '+') * o.r[up] : radius;
    o.x[i] = (up >= 0 ? o.x[up] : 0) + Math.cos(a) * d; o.y[i] = (up >= 0 ? o.y[up] : 0) + Math.sin(a) * d;
  };
  for (let i = 0; i < g.nodes.length; i++) start(i, 0);
  boxes.forEach((b, i) => {
    const k = g.nodes.length + i;
    if (set[k]) return;
    for (const l of b.links) { const j = index.get(l.node)!; o.x[k] += o.x[j] / b.links.length; o.y[k] += o.y[j] / b.links.length; }
    o.x[k] += (noise(b.id) - 0.5) * bw; o.y[k] += (noise(b.id + '+') - 0.5) * bw;
  });
  if (n > 0) relax(o, s, was ? 60 : n > 3000 ? 170 : 320, was ? 0.12 : 1);

  // the last overlaps: the largest stay, each smaller one goes to the nearest free place
  const room = new Room(24);
  const out: Layout = { key: g.key, places: new Map(), boxes: new Map(), lines };
  boxes.forEach((b, i) => {
    const k = g.nodes.length + i;
    out.boxes.set(b.id, { x: o.x[k], y: o.y[k], w: bw, h: bh });
    // a box is a row of circles, for finding room
    for (let u = -1; u <= 1.001; u += 0.25) room.add({ x: o.x[k] + u * (bw / 2 - bh / 2), y: o.y[k], r: bh * 0.56 });
  });
  for (const i of g.nodes.map((_, k) => k).sort((a, b) => o.r[b] - o.r[a] || a - b)) {
    const r = g.nodes[i].r, gap = r + Math.min(1.2, r * 0.2);
    let x = o.x[i], y = o.y[i];
    for (let k = 1; !room.free(x, y, gap); k++) {
      const d = Math.max(0.8, r * 0.25) * Math.sqrt(k), a = k * TURN;
      x = o.x[i] + Math.cos(a) * d; y = o.y[i] + Math.sin(a) * d;
    }
    out.places.set(g.nodes[i].id, { x, y, r });
    room.add({ x, y, r: gap });
  }
  return out;
}

export interface Bounds {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
}
export function boundsOf(l: Layout): Bounds {
  const b = { x0: Infinity, y0: Infinity, x1: -Infinity, y1: -Infinity };
  const take = (x: number, y: number, w: number, h: number) => {
    b.x0 = Math.min(b.x0, x - w); b.x1 = Math.max(b.x1, x + w);
    b.y0 = Math.min(b.y0, y - h); b.y1 = Math.max(b.y1, y + h);
  };
  for (const p of l.places.values()) take(p.x, p.y, p.r, p.r);
  for (const p of l.boxes.values()) take(p.x, p.y, p.w / 2, p.h / 2);
  return Number.isFinite(b.x0) ? b : { x0: -200, y0: -120, x1: 200, y1: 120 };
}
