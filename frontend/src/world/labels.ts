import * as THREE from 'three';

/*
 * HTML labels pinned to world positions. The overlay renders one element per
 * label; a projector inside the canvas moves them every frame. Kept outside
 * React state so moving 30 labels per frame costs no renders.
 */

export interface LabelDef {
  id: string;
  cls: 'tag' | 'parcel' | 'tier' | 'region' | 'swarm' | 'hover' | 'bank' | 'place' | 'agent' | 'stone' | 'fallow';
  html: string;
  pos: () => THREE.Vector3 | null;
  visible: () => boolean;
  /** For dynamic labels: return new html, or null to keep the current one. */
  text?: () => string | null;
  /** Labels with a rank never cover each other: the lower rank keeps its place, others move up or hide. */
  rank?: number;
}

export const labelDefs: LabelDef[] = [];
export const labelEls = new Map<string, HTMLDivElement>();

export function setLabels(defs: LabelDef[]) {
  labelDefs.length = 0;
  labelDefs.push(...defs);
}

interface Box {
  el: HTMLDivElement;
  rank: number;
  x: number;
  y: number;
  w: number;
  h: number;
}
const sizes = new WeakMap<HTMLElement, { text: string; w: number; h: number }>();
const lifts = new WeakMap<HTMLElement, number>();
const GAP = 3;

/** Place ranked labels so that none covers another; positions ease, so they do not jump. */
function spread(boxes: Box[]) {
  const put: Box[] = [];
  for (const b of boxes.sort((p, q) => p.rank - q.rank)) {
    const text = b.el.textContent ?? '';
    let s = sizes.get(b.el);
    if (!s || s.text !== text || !s.w) {
      s = { text, w: b.el.offsetWidth, h: b.el.offsetHeight };
      sizes.set(b.el, s);
    }
    b.w = s.w;
    b.h = s.h;
    let y = b.y;
    let ok = false;
    for (let k = 0; k < 5 && !ok; k++) {
      const hit = put.find((o) => Math.abs(o.x - b.x) < (o.w + b.w) / 2 + GAP && y > o.y - o.h - GAP && y - b.h < o.y + GAP);
      if (!hit) ok = true;
      else y = hit.y - hit.h - GAP - 0.5;
    }
    ok &&= b.y - y < 74;
    if (ok) put.push({ ...b, y });
    const want = ok ? y - b.y : 0;
    const was = lifts.get(b.el) ?? want;
    const lift = b.rank === 0 ? want : was + (want - was) * 0.18;
    lifts.set(b.el, lift);
    b.el.classList.toggle('hid', !ok);
    b.el.style.setProperty('--lift', `${Math.max(0, -lift)}px`);
    b.el.style.transform = `translate(${b.x}px, ${b.y + lift}px) translate(-50%, -100%)`;
  }
}

const tmp = new THREE.Vector3();
/** Move every label to its projected position. Shared by both worlds' camera rigs. */
export function projectLabels(camera: THREE.Camera, w: number, h: number) {
  const ranked: Box[] = [];
  for (const d of labelDefs) {
    const el = labelEls.get(d.id);
    if (!el) continue;
    const p = d.visible() ? d.pos() : null;
    if (!p) {
      el.style.display = 'none';
      continue;
    }
    tmp.copy(p).project(camera);
    if (tmp.z > 1 || Math.abs(tmp.x) > 1.1 || Math.abs(tmp.y) > 1.1) {
      el.style.display = 'none';
      continue;
    }
    if (d.text) {
      const t = d.text();
      if (t != null && el.dataset.t !== t) {
        el.innerHTML = t;
        el.dataset.t = t;
      }
    }
    el.style.display = '';
    const x = (tmp.x * 0.5 + 0.5) * w;
    const y = (-tmp.y * 0.5 + 0.5) * h;
    if (d.rank !== undefined) {
      ranked.push({ el, rank: d.rank, x, y, w: 0, h: 0 });
      continue;
    }
    el.style.transform =
      d.cls === 'tier' ? `translate(${Math.max(12, x)}px, ${y}px) translateY(-50%)` : `translate(${x}px, ${y}px) translate(-50%, -100%)`;
  }
  if (ranked.length) spread(ranked);
}
