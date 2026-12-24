import * as THREE from 'three';
import { fitTo, hold, panBy, toScreen, toWorld, zoomAt, type Cam, type Inset, type Point, type Size } from './camera';
import { labels, type Label } from './labels';
import { countAt, INK, PAPER, stateAt, textOn, type Box, type Graph, type GraphNode } from './model';
import { boundsOf, layout, type Bounds, type Layout } from './embed';
import { circleFragment, circleVertex, lineFragment, lineVertex } from './shaders';

/*
 * Draws a graph and moves the camera over it. It knows nothing about React or swarms: it is given
 * a graph and a moment, and eases from what is on the screen to that. It draws only while
 * something moves, so an open tab that shows a finished swarm costs nothing.
 */

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
const SEGMENTS = 26;
/** Pixels to a unit when a few circles would fit much larger. */
const MOST = 1.45;

interface Dot {
  node: GraphNode;
  // on the screen now, and where it is going
  x: number; y: number; r: number; tx: number; ty: number; tr: number;
  c: THREE.Color; tc: THREE.Color;
  hollow: number; busy: number; group: string;
}
interface Line {
  a: Dot | null; b: Dot;
  /** Dotted, from a box. */
  box?: BoxShape;
  kind: 'part' | 'talk' | 'built' | 'model';
  times: number[];
  grown: number; full: number; width: number; bow: number;
}
/** x and y are its middle, on the screen now; tx and ty where it is going. */
interface BoxShape { box: Box; x: number; y: number; tx: number; ty: number; w: number; h: number; count: number }

export interface Signal { from: string; to: string; color: string }

const color = new THREE.Color();
const ink = new THREE.Color(INK).convertLinearToSRGB();
const srgb = (hex: string) => new THREE.Color(hex).convertLinearToSRGB(); // the shaders write screen colours as they are

class Batch {
  readonly mesh: THREE.Mesh;
  private data: Record<string, THREE.InstancedBufferAttribute> = {};
  private room = 0;
  private geometry: THREE.InstancedBufferGeometry;
  constructor(private shape: THREE.BufferGeometry, private parts: Record<string, number>, material: THREE.ShaderMaterial, order: number) {
    this.geometry = this.make();
    this.mesh = new THREE.Mesh(this.geometry, material);
    this.mesh.frustumCulled = false;
    this.mesh.renderOrder = order;
  }
  private make() {
    const g = new THREE.InstancedBufferGeometry();
    g.setIndex(this.shape.getIndex());
    g.setAttribute('position', this.shape.getAttribute('position'));
    for (const [name, size] of Object.entries(this.parts)) {
      const a = new THREE.InstancedBufferAttribute(new Float32Array(this.room * size), size);
      a.setUsage(THREE.DynamicDrawUsage);
      this.data[name] = a;
      g.setAttribute(name, a);
    }
    return g;
  }
  /** The arrays to write `n` marks into. */
  open(n: number): Record<string, Float32Array> {
    if (n > this.room) {
      this.room = Math.ceil(n * 1.4) + 32;
      this.geometry.dispose();
      this.geometry = this.make();
      this.mesh.geometry = this.geometry;
    }
    this.geometry.instanceCount = n;
    this.mesh.visible = n > 0;
    return Object.fromEntries(Object.entries(this.data).map(([k, a]) => [k, a.array as Float32Array]));
  }
  close() {
    for (const a of Object.values(this.data)) a.needsUpdate = true;
  }
  dispose() {
    this.geometry.dispose();
    this.shape.dispose();
    (this.mesh.material as THREE.Material).dispose();
  }
}

export interface SceneEvents {
  /** After every drawn frame, for the overview. */
  frame?: (cam: Cam) => void;
  /** The picture itself changed: positions, colours or what is there. */
  changed?: () => void;
  /** The person moved the camera themselves. */
  moved?: () => void;
}

export class GraphScene {
  cam: Cam = { x: 0, y: 0, k: 1 };
  size: Size = { w: 1, h: 1 };
  bounds: Bounds = { x0: -1, y0: -1, x1: 1, y1: 1 };
  dots: Dot[] = [];
  boxes: BoxShape[] = [];
  private byId = new Map<string, Dot>();
  private lines: Line[] = [];
  private graph: Graph | null = null;
  private plan: Layout | undefined;
  private t = Infinity;
  private goal: Cam | null = null;
  private glide = { x: 0, y: 0 };
  private inset: Inset = { left: 24, right: 24, top: 24, bottom: 24 };
  /** The camera keeps everything in view until someone moves it. */
  private auto = true;
  private lit: Set<string> | null = null;
  private dim = 0;
  private picked: string | null = null;
  private signal: Signal | null = null;
  private signalAt = 0;
  private settled = false;
  private raf = 0;
  private last = 0;
  private renderer: THREE.WebGLRenderer;
  private scene = new THREE.Scene();
  private camera = new THREE.Camera();
  private uniforms = { uCenter: { value: new THREE.Vector2() }, uSize: { value: new THREE.Vector2(1, 1) }, uK: { value: 1 }, uPen: { value: 1 }, uTime: { value: 0 }, uPaper: { value: srgb(PAPER) } };
  private circles: Batch;
  private strokes: Batch;
  private pen: CanvasRenderingContext2D;

  constructor(private canvas: HTMLCanvasElement, private writing: HTMLCanvasElement, private on: SceneEvents = {}) {
    this.renderer = new THREE.WebGLRenderer({ canvas, antialias: false, alpha: false });
    this.renderer.outputColorSpace = THREE.LinearSRGBColorSpace;
    this.renderer.setClearColor(srgb(PAPER), 1);
    this.pen = writing.getContext('2d')!;
    const material = (vertexShader: string, fragmentShader: string) => new THREE.ShaderMaterial({ vertexShader, fragmentShader, uniforms: this.uniforms, transparent: true, depthTest: false, depthWrite: false, side: THREE.DoubleSide });
    this.strokes = new Batch(ribbon(), { aEnds: 4, aBend: 4, aColor: 4, aStyle: 3 }, material(lineVertex, lineFragment), 0);
    this.circles = new Batch(new THREE.PlaneGeometry(2, 2), { aCircle: 4, aColor: 4, aBusy: 1 }, material(circleVertex, circleFragment), 1);
    this.scene.add(this.strokes.mesh, this.circles.mesh);
  }

  dispose() {
    cancelAnimationFrame(this.raf);
    this.raf = -1;
    this.strokes.dispose();
    this.circles.dispose();
    this.renderer.dispose();
    // a browser keeps only a few of these: give it back, unless this canvas is about to be used again
    setTimeout(() => { if (!this.canvas.isConnected) this.renderer.forceContextLoss(); }, 0);
  }

  resize(w: number, h: number) {
    if (w < 1 || h < 1) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    this.size = { w, h };
    this.renderer.setPixelRatio(dpr);
    this.renderer.setSize(w, h, false);
    this.writing.width = Math.round(w * dpr);
    this.writing.height = Math.round(h * dpr);
    if (this.auto) this.fit(0);
    this.wake();
  }

  setInset(i: Inset) {
    this.inset = i;
    if (this.auto) this.fit(this.graph ? 500 : 0);
  }

  /** Show this graph as it was at `t`. What was on the screen before eases into it. */
  show(g: Graph, t: number) {
    const first = this.graph?.key !== g.key;
    const born = t !== this.t || first;
    if (g !== this.graph) this.build(g, first);
    else if (!born) return;
    this.t = t;
    this.aim();
    if (first && reduceMotion) this.jump();
    if (first) { this.auto = true; this.fit(0); }
    else if (this.auto) this.fit(700);
    this.wake();
  }

  private build(g: Graph, first: boolean) {
    this.plan = layout(g, first ? undefined : this.plan);
    const old = first ? new Map<string, Dot>() : this.byId;
    this.graph = g;
    this.byId = new Map();
    this.dots = g.nodes.map((node) => {
      const p = this.plan!.places.get(node.id)!;
      const was = old.get(node.id);
      const up = node.near ? (old.get(node.near) ?? this.byId.get(node.near)) : undefined;
      const d: Dot = was
        ? { ...was, node, tx: p.x, ty: p.y }
        // a new circle comes out of the one it belongs to
        : { node, x: up && !first ? up.x : p.x, y: up && !first ? up.y : p.y, r: 0, tx: p.x, ty: p.y, tr: 0, c: new THREE.Color(), tc: new THREE.Color(), hollow: 0, busy: 0, group: '' };
      this.byId.set(node.id, d);
      return d;
    });
    const before = new Map(first ? [] : this.lines.map((l) => [lineKey(l), l.grown]));
    this.bounds = boundsOf(this.plan);
    const had = new Map(first ? [] : this.boxes.map((x) => [x.box.id, x]));
    this.boxes = g.boxes.flatMap((box) => {
      const p = this.plan!.boxes.get(box.id);
      const now = had.get(box.id) ?? p;
      return p && now ? [{ box, x: now.x, y: now.y, tx: p.x, ty: p.y, w: p.w, h: p.h, count: 0 }] : [];
    });
    this.lines = [];
    const bend = (a: string, b: string) => ((a.length * 7 + b.charCodeAt(b.length - 1)) % 2 ? 1 : -1) * 0.12;
    for (const x of this.boxes) for (const l of x.box.links) this.lines.push({ a: null, b: this.byId.get(l.node)!, box: x, kind: 'model', times: [l.at], grown: 0, full: 0, width: 1.5, bow: bend(x.box.id, l.node) });
    for (const l of g.links) this.lines.push({ a: this.byId.get(l.a)!, b: this.byId.get(l.b)!, kind: l.kind, times: l.times, grown: 0, full: 0, width: 1, bow: bend(l.a, l.b) });
    for (const l of this.lines) l.grown = before.get(lineKey(l)) ?? 0;
    this.on.changed?.();
  }

  /** Where everything is going, at the moment shown. */
  private aim() {
    const g = this.graph!;
    const hue = new Map(g.groups.map((x) => [x.id, srgb(x.color)]));
    for (const d of this.dots) {
      const s = stateAt(d.node, this.t);
      d.tr = s ? d.node.r : 0;
      if (!s) continue;
      if (d.group !== s.group) d.tc.copy(hue.get(s.group)!);
      if (d.r === 0) d.c.copy(d.tc);
      d.group = s.group;
      d.hollow = s.hollow ? 1 : 0;
      d.busy = s.busy ? 1 : 0;
    }
    for (const l of this.lines) {
      const n = countAt(l.times, this.t);
      l.full = n > 0 && l.b.tr > 0 && (!l.a || l.a.tr > 0) ? 1 : 0;
      if (l.kind === 'talk') l.width = Math.min(5, 0.65 + Math.sqrt(n) * 0.5);
    }
    for (const b of this.boxes) b.count = b.box.links.filter((l) => l.at <= this.t).length;
    this.settled = false;
    this.on.changed?.();
  }

  private jump() {
    for (const d of this.dots) { d.x = d.tx; d.y = d.ty; d.r = d.tr; d.c.copy(d.tc); }
    for (const l of this.lines) l.grown = l.full;
    for (const b of this.boxes) { b.x = b.tx; b.y = b.ty; }
  }

  /* ---- what is pointed at ---- */

  at(p: Point): GraphNode | null {
    const w = toWorld(this.cam, this.size, p);
    let best: Dot | null = null;
    let near = 5 / this.cam.k;
    for (const d of this.dots) {
      if (d.r <= 0) continue;
      const away = Math.hypot(d.x - w.x, d.y - w.y) - d.r;
      if (away < near) { near = away; best = d; }
    }
    return best?.node ?? null;
  }
  /** Where the boxes are on the screen. */
  private spots: [number, number, number, number][] = [];
  boxAt(p: Point): Box | null {
    const i = this.spots.findIndex(([x0, y0, x1, y1]) => p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1);
    return this.boxes.filter((b) => b.count > 0)[i]?.box ?? null;
  }
  screenOf(id: string): (Point & { r: number }) | null {
    const d = this.byId.get(id);
    return d ? { ...toScreen(this.cam, this.size, d), r: d.r * this.cam.k } : null;
  }

  /** Only this one and what it is joined to stay in full colour. */
  light(ids: string[] | null, picked: string | null, alone = false) {
    this.picked = picked;
    this.crowd = alone;
    if (ids) {
      const own = new Set(ids);
      this.lit = new Set(ids);
      if (!alone) for (const l of this.lines) {
        if (!l.a) continue;
        if (own.has(l.a.node.id)) this.lit.add(l.b.node.id);
        if (own.has(l.b.node.id)) this.lit.add(l.a.node.id);
      }
      this.own = own;
    } else this.own = null;
    this.settled = false;
    this.wake();
  }
  private own: Set<string> | null = null;
  /** A whole colour is lit: its names are written only where there is room, as always. */
  private crowd = false;

  send(s: Signal | null) {
    this.signal = s;
    this.signalAt = performance.now();
    this.wake();
  }

  /* ---- camera ---- */

  /** Everything in view; a small swarm is not blown up to fill the screen. */
  private whole(): Cam {
    const c = fitTo(this.bounds, this.size, this.inset);
    if (c.k <= MOST) return c;
    const i = this.inset;
    return { k: MOST, x: c.x + ((i.right - i.left) / 2) * (1 / MOST - 1 / c.k), y: c.y + ((i.bottom - i.top) / 2) * (1 / MOST - 1 / c.k) };
  }
  private limits(): [number, number] {
    const f = this.whole().k;
    return [f * 0.5, Math.max(f * 30, 6)];
  }
  /** How far it is zoomed in, 0 for everything and 1 for as near as it goes. */
  zoom(): number {
    const f = this.whole().k;
    return Math.max(0, Math.min(1, Math.log(this.cam.k / f) / Math.log(this.limits()[1] / f)));
  }
  setZoom(v: number) {
    const f = this.whole().k;
    this.user();
    this.cam = zoomAt(this.cam, this.size, this.middle(), f * Math.pow(this.limits()[1] / f, v));
    this.wake();
  }
  private middle(): Point {
    const i = this.inset;
    return { x: (i.left + this.size.w - i.right) / 2, y: (i.top + this.size.h - i.bottom) / 2 };
  }
  private user() {
    this.auto = false;
    this.goal = null;
    this.glide = { x: 0, y: 0 };
    this.on.moved?.();
  }
  private fly(c: Cam, ms: number) {
    this.glide = { x: 0, y: 0 };
    if (ms === 0 || reduceMotion) { this.cam = c; this.goal = null; }
    else this.goal = c;
    this.wake();
  }
  fit(ms = 700) {
    this.auto = true;
    this.fly(this.whole(), ms);
  }
  pan(dx: number, dy: number) {
    this.user();
    this.cam = hold(panBy(this.cam, dx, dy), this.bounds, ...this.limits());
    this.wake();
  }
  /** Let go while moving: it runs on a little. In pixels per second. */
  fling(vx: number, vy: number) {
    if (reduceMotion) return;
    this.glide = { x: vx, y: vy };
    this.wake();
  }
  zoomBy(f: number, p: Point = this.middle(), smooth = false) {
    const [lo, hi] = this.limits();
    const from = smooth && this.goal ? this.goal : this.cam;
    this.user();
    const c = hold(zoomAt(from, this.size, p, Math.max(lo, Math.min(hi, from.k * f))), this.bounds, lo, hi);
    if (smooth) this.fly(c, 300);
    else this.cam = c;
    this.wake();
  }
  /** Put this point of the picture in the middle. */
  center(p: Point) {
    this.user();
    const m = this.middle();
    this.cam = hold({ ...this.cam, x: p.x - (m.x - this.size.w / 2) / this.cam.k, y: p.y - (m.y - this.size.h / 2) / this.cam.k }, this.bounds, ...this.limits());
    this.wake();
  }
  /** Move just far enough that a card on the right does not cover this one. */
  reveal(id: string, right: number) {
    const p = this.screenOf(id);
    if (!p) return;
    const over = p.x + p.r + 24 - (this.size.w - right);
    if (over <= 0 || over > this.size.w) return;
    const from = this.goal ?? this.cam;
    this.user();
    this.fly(panBy(from, -over, 0), 400);
  }
  /** Fly to some circles and what stands around them. */
  look(ids: string[], margin = 2.6) {
    const list = ids.flatMap((id) => this.byId.get(id) ?? []);
    if (!list.length) return;
    const b = { x0: Infinity, y0: Infinity, x1: -Infinity, y1: -Infinity };
    for (const d of list) {
      const r = d.node.r * margin + 24;
      b.x0 = Math.min(b.x0, d.tx - r); b.x1 = Math.max(b.x1, d.tx + r);
      b.y0 = Math.min(b.y0, d.ty - r); b.y1 = Math.max(b.y1, d.ty + r);
    }
    const c = fitTo(b, this.size, this.inset);
    const full = this.whole().k;
    const k = Math.min(c.k, Math.max(full * 4.5, 2.2));
    const m = this.middle();
    this.user();
    this.fly({ k, x: (b.x0 + b.x1) / 2 - (m.x - this.size.w / 2) / k, y: (b.y0 + b.y1) / 2 - (m.y - this.size.h / 2) / k }, 800);
  }

  /* ---- drawing ---- */

  wake() {
    if (this.raf === 0) this.raf = requestAnimationFrame(this.frame);
  }

  private frame = (now: number) => {
    this.raf = 0;
    const dt = Math.min(0.05, (now - this.last) / 1000 || 0.016);
    this.last = now;
    const ease = 1 - Math.exp(-dt * 7);
    let moving = false;

    if (this.goal) {
      const e = 1 - Math.exp(-dt * 6);
      const g = this.goal;
      const k = this.cam.k * Math.pow(g.k / this.cam.k, e);
      this.cam = { k, x: this.cam.x + (g.x - this.cam.x) * e, y: this.cam.y + (g.y - this.cam.y) * e };
      if (Math.abs(Math.log(g.k / k)) < 0.001 && Math.hypot(g.x - this.cam.x, g.y - this.cam.y) * k < 0.3) { this.cam = g; this.goal = null; }
      moving = true;
    }
    if (Math.hypot(this.glide.x, this.glide.y) > 8) {
      this.cam = hold(panBy(this.cam, this.glide.x * dt, this.glide.y * dt), this.bounds, ...this.limits());
      const slow = Math.exp(-dt * 5);
      this.glide = { x: this.glide.x * slow, y: this.glide.y * slow };
      moving = true;
    }
    const dimTo = this.own ? 1 : 0;
    if (Math.abs(this.dim - dimTo) > 0.004) {
      this.dim = reduceMotion ? dimTo : this.dim + (dimTo - this.dim) * (1 - Math.exp(-dt * 12));
      this.settled = false;
    } else if (this.dim !== dimTo) { this.dim = dimTo; this.settled = false; }
    if (this.dim === 0 && !this.own) this.lit = null;

    let busy = false;
    if (!this.settled) {
      let left = 0;
      const e = reduceMotion ? 1 : ease;
      for (const d of this.dots) {
        const dx = d.tx - d.x, dy = d.ty - d.y, dr = d.tr - d.r;
        d.x += dx * e; d.y += dy * e; d.r += dr * e;
        d.c.lerp(d.tc, e);
        if (Math.abs(dr) < 0.02) d.r = d.tr;
        left = Math.max(left, Math.abs(dx), Math.abs(dy), Math.abs(dr), 30 * Math.abs(d.c.r - d.tc.r), 30 * Math.abs(d.c.b - d.tc.b));
      }
      for (const b of this.boxes) {
        left = Math.max(left, Math.abs(b.tx - b.x), Math.abs(b.ty - b.y));
        b.x += (b.tx - b.x) * e; b.y += (b.ty - b.y) * e;
      }
      for (const l of this.lines) {
        const d = l.full - l.grown;
        l.grown = Math.abs(d) < 0.004 ? l.full : l.grown + d * e * 0.7;
        left = Math.max(left, Math.abs(d) * 10);
      }
      if (left < 0.03 && this.dim === dimTo) {
        this.jump();
        this.settled = true;
        this.on.changed?.();
      }
    }
    if (!reduceMotion) for (const d of this.dots) if (d.busy && d.r > 0) { busy = true; break; }
    if (this.graph) this.draw(now);
    this.on.frame?.(this.cam);
    const sending = this.signal !== null && !reduceMotion;
    if (moving || !this.settled || busy || sending) this.wake();
  };

  private isLit = (id: string) => !this.lit || this.lit.has(id);

  private writeLines() {
    const { strokes, lines } = this;
    const out = strokes.open(lines.length);
    const { aEnds, aBend, aColor, aStyle } = out;
    const many = this.dots.length;
    const talk = many > 1500 ? 0.42 : 0.72;
    const dotted = Math.max(0.2, Math.min(0.6, 8 / Math.sqrt(this.boxes.reduce((a, b) => a + b.count, 1))));
    let i = 0;
    for (const l of lines) {
      const o = i * 4, q = i * 3;
      const { b } = l;
      let alpha = 0, x0 = 0, y0 = 0, x1 = b.x, y1 = b.y, cx0 = 0, cy0 = 0, cx1 = 0, cy1 = 0;
      color.copy(ink);
      const a = l.box ?? l.a!;
      x0 = a.x; y0 = a.y;
      const nx = -(y1 - y0) * l.bow, ny = (x1 - x0) * l.bow;
      cx0 = x0 + (x1 - x0) / 3 + nx; cy0 = y0 + (y1 - y0) / 3 + ny;
      cx1 = x0 + ((x1 - x0) * 2) / 3 + nx; cy1 = y0 + ((y1 - y0) * 2) / 3 + ny;
      if (l.kind === 'part') { color.copy(b.c); alpha = 0.55; } else alpha = l.box ? dotted : l.kind === 'built' ? 0.5 : talk;
      const own = !this.own || this.own.has(b.node.id) || (l.a !== null && this.own.has(l.a.node.id));
      if (this.dim > 0) alpha = own ? alpha + (Math.min(1, alpha * 1.6) - alpha) * this.dim : alpha * (1 - this.dim * 0.93);
      aEnds[o] = x0; aEnds[o + 1] = y0; aEnds[o + 2] = x1; aEnds[o + 3] = y1;
      aBend[o] = cx0; aBend[o + 1] = cy0; aBend[o + 2] = cx1; aBend[o + 3] = cy1;
      aColor[o] = color.r; aColor[o + 1] = color.g; aColor[o + 2] = color.b; aColor[o + 3] = l.grown > 0 ? alpha : 0;
      aStyle[q] = l.width; aStyle[q + 1] = l.kind === 'model' ? 1 : 0; aStyle[q + 2] = l.grown;
      i++;
    }
    strokes.close();
  }

  private writeCircles() {
    const { aCircle, aColor, aBusy } = this.circles.open(this.dots.length);
    this.dots.forEach((d, i) => {
      const o = i * 4;
      const a = this.dim > 0 && !this.isLit(d.node.id) ? 1 - this.dim * 0.8 : 1;
      aCircle[o] = d.x; aCircle[o + 1] = d.y; aCircle[o + 2] = d.r; aCircle[o + 3] = d.r > 0.01 ? a : 0;
      aColor[o] = d.c.r; aColor[o + 1] = d.c.g; aColor[o + 2] = d.c.b; aColor[o + 3] = d.hollow;
      aBusy[i] = d.busy;
    });
    this.circles.close();
  }

  private written = false;
  private draw(now: number) {
    if (!this.settled || !this.written) {
      this.writeLines();
      this.writeCircles();
      this.written = this.settled;
    }
    this.uniforms.uCenter.value.set(this.cam.x, this.cam.y);
    this.uniforms.uSize.value.set(this.size.w, this.size.h);
    this.uniforms.uK.value = this.cam.k;
    // lines grow with the picture, but less than the circles do
    this.uniforms.uPen.value = Math.max(0.3, Math.min(1.5, Math.pow(this.cam.k, 0.7)));
    this.uniforms.uTime.value = reduceMotion ? 1 : now / 1000;
    this.renderer.render(this.scene, this.camera);
    this.write(now);
  }

  /** Names and the boxes, and the message on its way. */
  private write(now: number) {
    const { pen, size, cam } = this;
    const dpr = this.writing.width / size.w;
    pen.setTransform(dpr, 0, 0, dpr, 0, 0);
    pen.clearRect(0, 0, size.w, size.h);
    pen.textBaseline = 'middle';
    pen.lineJoin = 'round';
    const at = (x: number, y: number) => toScreen(cam, size, { x, y });

    const spots = this.spots = [] as [number, number, number, number][];
    const named = this.boxes.filter((b) => b.count > 0);
    for (const b of named) {
      const p = at(b.x, b.y), bh = Math.max(23, Math.min(64, b.h * cam.k));
      const px = Math.max(11.5, bh * 0.36), both = bh > 34;
      pen.font = `500 ${px}px "IBM Plex Sans", sans-serif`;
      let w = pen.measureText(b.box.title).width;
      pen.font = `400 ${px * 0.78}px "IBM Plex Sans", sans-serif`;
      if (both) w = Math.max(w, pen.measureText(b.box.says).width);
      w += bh * 0.9;
      // names that would cover each other stand one below the other
      for (let k = 0; k < spots.length; k++) {
        const hit = spots.find((q) => p.x + w / 2 + 3 > q[0] && p.x - w / 2 - 3 < q[2] && p.y + bh / 2 + 3 > q[1] && p.y - bh / 2 - 3 < q[3]);
        if (!hit) break;
        p.y = hit[3] + bh / 2 + 4;
      }
      const spot: [number, number, number, number] = [p.x - w / 2, p.y - bh / 2, p.x + w / 2, p.y + bh / 2];
      spots.push(spot);
      pen.globalAlpha = 1 - this.dim * 0.55;
      pen.fillStyle = '#e6e3dc';
      pen.strokeStyle = PAPER;
      pen.lineWidth = 3;
      pen.beginPath();
      pen.roundRect(spot[0], spot[1], w, bh, bh / 2);
      pen.stroke();
      pen.fill();
      pen.textAlign = 'center';
      pen.fillStyle = INK;
      if (both) pen.fillText(b.box.says, p.x, p.y + bh * 0.2);
      pen.font = `500 ${px}px "IBM Plex Sans", sans-serif`;
      pen.fillText(b.box.title, p.x, p.y - (both ? bh * 0.15 : 0));
    }
    pen.globalAlpha = 1;

    if (this.picked) {
      const p = this.screenOf(this.picked);
      if (p && p.r > 0) {
        pen.strokeStyle = INK;
        pen.lineWidth = 2.2;
        pen.beginPath();
        pen.arc(p.x, p.y, p.r + 4.5, 0, 7);
        pen.stroke();
      }
    }

    const list: Label[] = [];
    for (const d of this.dots) {
      if (d.r < d.node.r * 0.6) continue;
      const own = !this.crowd && (this.own?.has(d.node.id) ?? false);
      const p = at(d.x, d.y), r = d.r * cam.k;
      if (d.node.dot && !own && r < 24) continue;
      if (p.x < -160 || p.x > size.w + 160 || p.y < -r || p.y > size.h + r) continue;
      const color = this.graph!.groups.find((g) => g.id === d.group)?.color ?? INK;
      list.push({ text: d.node.label, x: p.x, y: p.y, r, inside: d.hollow ? INK : textOn(color), first: own, small: d.node.dot, faded: !this.isLit(d.node.id) ? this.dim : 0 });
    }
    labels(pen, list, size, [...spots]);

    const s = this.signal;
    const a = s && this.byId.get(s.from), b = s && this.byId.get(s.to);
    if (s && a && b && a.r > 0 && b.r > 0) {
      const l = this.lines.find((x) => x.kind === 'talk' && ((x.a === a && x.b === b) || (x.a === b && x.b === a)));
      const back = l?.a === b;
      const [f, t] = back ? [b, a] : [a, b];
      const bow = l?.bow ?? 0.12;
      const u = reduceMotion ? 0.5 : Math.min(1, ((now - this.signalAt) % 1700) / 1300);
      const e = u * u * (3 - 2 * u);
      // from edge to edge, so that it never covers a name
      const far = Math.max(1, Math.hypot(t.x - f.x, t.y - f.y));
      const lo = Math.min(0.45, f.r / far), hi = Math.max(0.55, 1 - t.r / far);
      const v = lo + (hi - lo) * (back ? 1 - e : e);
      const nx = -(t.y - f.y) * bow, ny = (t.x - f.x) * bow;
      const k = 3 * v * (1 - v);
      const p = at(f.x + (t.x - f.x) * v + nx * k, f.y + (t.y - f.y) * v + ny * k);
      pen.fillStyle = s.color;
      pen.strokeStyle = PAPER;
      pen.lineWidth = 2.5;
      pen.beginPath();
      pen.arc(p.x, p.y, 7, 0, 7);
      pen.fill();
      pen.stroke();
    }
  }
}

const lineKey = (l: Line) => `${l.kind} ${l.box?.box.id ?? l.a?.node.id ?? ''} ${l.b.node.id}`;

function ribbon(): THREE.BufferGeometry {
  const g = new THREE.BufferGeometry();
  const p: number[] = [], index: number[] = [];
  for (let i = 0; i <= SEGMENTS; i++) {
    p.push(i / SEGMENTS, -1, 0, i / SEGMENTS, 1, 0);
    if (i < SEGMENTS) index.push(i * 2, i * 2 + 1, i * 2 + 2, i * 2 + 1, i * 2 + 3, i * 2 + 2);
  }
  g.setAttribute('position', new THREE.Float32BufferAttribute(p, 3));
  g.setIndex(index);
  return g;
}
