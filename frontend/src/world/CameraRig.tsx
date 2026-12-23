import { useFrame, useThree } from '@react-three/fiber';
import { useEffect, useRef } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import type { SwarmSummary } from '../data/types';
import { DEMAND, LEDGE, SUPPLY, demandY, ledgeY, supplyY } from '../data/world';
import { go, useStore, type Selection } from '../state/store';
import { getLayout } from './layout';
import { labelDefs, labelEls } from './labels';

/*
 * Orbit camera with semantic zoom.
 *  drag            orbit
 *  right-drag      pan (or shift-drag)
 *  wheel / pinch   zoom toward the cursor
 *  click           select; double-click flies to a swarm
 *  arrows, + and - pan and zoom from the keyboard; 0 returns home
 * It also decides which swarm gets the high-resolution grain buffer.
 */

export interface CamState {
  az: number;
  el: number;
  dist: number;
  tx: number;
  ty: number;
  tz: number;
}

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
export const HOME: CamState = { az: -0.36, el: 0.7, dist: 150, tx: 0, ty: 2, tz: -6 };
export const cam: CamState = { ...HOME };
let tween: { from: CamState; to: CamState; t0: number; ms: number; done?: () => void } | null = null;
let drift = !reduceMotion;
let returnTo: CamState | null = null;

export function flyCam(to: Partial<CamState>, ms = 1200, done?: () => void) {
  const target = { ...cam, ...to };
  let d = (target.az - cam.az) % (2 * Math.PI);
  if (d > Math.PI) d -= 2 * Math.PI;
  if (d < -Math.PI) d += 2 * Math.PI;
  target.az = cam.az + d;
  drift = false;
  if (reduceMotion || ms === 0) {
    Object.assign(cam, target);
    tween = null;
    done?.();
    return;
  }
  tween = { from: { ...cam }, to: target, t0: performance.now(), ms, done };
}

export const swarmView = (s: SwarmSummary): Partial<CamState> => ({
  tx: s.x,
  ty: demandY(s.x, s.z),
  tz: s.z,
  dist: Math.min(40, Math.max(2.2, s.r * 7)),
  el: 0.78,
});

export const landedView = (s: SwarmSummary): Partial<CamState> => ({
  tx: s.x,
  ty: demandY(s.x, s.z),
  tz: s.z,
  dist: Math.max(1.6, s.r * 9),
  el: 1.5,
  az: 0,
});

const ease = (u: number) => (u < 0.5 ? 4 * u * u * u : 1 - Math.pow(-2 * u + 2, 3) / 2);

/** Where a ray meets a terrace whose height is a gentle function of x and z. */
function hitTerrace(ray: THREE.Ray, y0: number, yFn: (x: number, z: number) => number, z0: number, z1: number) {
  if (Math.abs(ray.direction.y) < 1e-4) return null;
  let y = y0;
  let t = 0;
  for (let i = 0; i < 5; i++) {
    t = (y - ray.origin.y) / ray.direction.y;
    const x = ray.origin.x + ray.direction.x * t;
    const z = ray.origin.z + ray.direction.z * t;
    y = yFn(x, z);
  }
  if (t <= 0) return null;
  const p = ray.at(t, new THREE.Vector3());
  if (p.x < -40 || p.x > 40 || p.z < z0 || p.z > z1) return null;
  return { t, p };
}

export function CameraRig({ net, onFocus, active }: { net: Network; onFocus: (i: number | null) => void; active: boolean }) {
  const { camera, gl, size } = useThree();
  const L = getLayout(net);
  const ray = useRef(new THREE.Raycaster());
  const lastFocus = useRef<number | null>(null);
  const focusClock = useRef(0);
  const v = useRef(new THREE.Vector3());

  const level = useStore((s) => s.level);
  const fly = useStore((s) => s.fly);

  // responsive home distance
  useEffect(() => {
    HOME.dist = size.width < 560 ? 230 : size.width < 900 ? 185 : 150;
    if (!tween && cam.dist > 140) cam.dist = HOME.dist;
  }, [size.width]);

  // fly requests from the UI
  useEffect(() => {
    if (!fly) return;
    const s = net.swarms[fly.index];
    useStore.getState().select({ kind: 'swarm', index: s.index });
    if (fly.land && s.detail?.opens) {
      flyCam(swarmView(s), 900, () => go('swarm'));
    } else flyCam(swarmView(s), 1300);
  }, [fly, net]);

  // landing and leaving the 2D views
  const prevLevel = useRef(level);
  useEffect(() => {
    const was = prevLevel.current;
    prevLevel.current = level;
    const mine = net.swarms.find((s) => s.detail?.opens);
    if (!mine) return;
    if (level !== 'network' && was === 'network') {
      returnTo = { ...cam };
      flyCam(landedView(mine), 1100);
    } else if (level === 'network' && was !== 'network') {
      flyCam(returnTo ?? swarmView(mine), 1100);
      returnTo = null;
    }
  }, [level, net]);

  const pick = (cx: number, cy: number): Selection => {
    const r = gl.domElement.getBoundingClientRect();
    ray.current.setFromCamera(new THREE.Vector2(((cx - r.left) / r.width) * 2 - 1, -((cy - r.top) / r.height) * 2 + 1), camera);
    const R = ray.current.ray;
    const hits = [
      { k: 'demand', h: hitTerrace(R, DEMAND.y, demandY, DEMAND.z0, DEMAND.z1) },
      { k: 'ledge', h: hitTerrace(R, LEDGE.y, (x) => ledgeY(x), LEDGE.z0, LEDGE.z1) },
      { k: 'supply', h: hitTerrace(R, SUPPLY.y, supplyY, SUPPLY.z0, SUPPLY.z1) },
    ]
      .filter((x) => x.h)
      .sort((a, b) => a.h!.t - b.h!.t);
    const first = hits[0];
    if (!first) return null;
    const p = first.h!.p;
    if (first.k === 'demand') {
      const margin = Math.max(0.05, cam.dist * 0.004);
      const s = net.grid.at(p.x, p.z, margin);
      return s ? { kind: 'swarm', index: s.index } : null;
    }
    if (first.k === 'ledge') {
      if (p.x >= L.schedulerX[0] && p.x <= L.schedulerX[1]) return { kind: 'scheduler' };
      if (p.x >= L.graderX[0] - 4 && p.x <= L.graderX[1]) return { kind: 'grader' };
      return null;
    }
    let best = -1;
    let bd = 0.7;
    for (const rk of L.racks) {
      const d = Math.hypot(rk.x - p.x, rk.z - p.z);
      if (d < bd) {
        bd = d;
        best = rk.i;
      }
    }
    return best >= 0 ? { kind: 'pool', pool: L.racks[best].pool, rack: best } : null;
  };

  // pointer and keyboard controls
  useEffect(() => {
    const el = gl.domElement;
    let down: { x: number; y: number; az: number; el: number; tx: number; tz: number; moved: number; pan: boolean } | null = null;
    const pointers = new Map<number, { x: number; y: number }>();
    let pinch0 = 0;
    let hoverRaf = 0;

    const pan = (dx: number, dy: number, base: { tx: number; tz: number }) => {
      const k = cam.dist * 0.0016;
      const s = Math.sin(cam.az);
      const c = Math.cos(cam.az);
      // drag the ground with the pointer: right = (c, -s), away from camera = (-s, -c)
      cam.tx = base.tx - (dx * c + dy * s) * k;
      cam.tz = base.tz + (dx * s - dy * c) * k;
      clampTarget();
    };

    const onDown = (e: PointerEvent) => {
      if (!active) return;
      el.focus();
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        pinch0 = Math.hypot(a.x - b.x, a.y - b.y);
      }
      drift = false;
      tween = null;
      down = { x: e.clientX, y: e.clientY, az: cam.az, el: cam.el, tx: cam.tx, tz: cam.tz, moved: 0, pan: e.button === 2 || e.shiftKey };
      el.setPointerCapture(e.pointerId);
    };
    const onMove = (e: PointerEvent) => {
      if (!active) return;
      if (pointers.has(e.pointerId)) pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pointers.size === 2) {
        const [a, b] = [...pointers.values()];
        const d = Math.hypot(a.x - b.x, a.y - b.y);
        if (pinch0) cam.dist = clampDist(cam.dist * (pinch0 / d));
        pinch0 = d;
        return;
      }
      if (down) {
        const dx = e.clientX - down.x;
        const dy = e.clientY - down.y;
        down.moved = Math.max(down.moved, Math.hypot(dx, dy));
        if (down.pan) pan(dx, dy, down);
        else {
          cam.az = down.az - dx * 0.005;
          cam.el = Math.max(0.12, Math.min(1.52, down.el + dy * 0.004));
        }
        return;
      }
      cancelAnimationFrame(hoverRaf);
      const { clientX, clientY } = e;
      hoverRaf = requestAnimationFrame(() => {
        const p = pick(clientX, clientY);
        useStore.getState().setHover(p?.kind === 'swarm' ? p.index : null);
        el.style.cursor = p ? 'pointer' : 'grab';
      });
    };
    const onUp = (e: PointerEvent) => {
      pointers.delete(e.pointerId);
      if (pointers.size < 2) pinch0 = 0;
      if (!down) return;
      const click = down.moved < 5;
      down = null;
      if (!click || !active) return;
      useStore.getState().select(pick(e.clientX, e.clientY));
    };
    const onDbl = (e: MouseEvent) => {
      if (!active) return;
      const p = pick(e.clientX, e.clientY);
      if (p?.kind === 'swarm') useStore.getState().flyTo(p.index, true);
    };
    const onWheel = (e: WheelEvent) => {
      if (!active) return;
      e.preventDefault();
      drift = false;
      tween = null;
      const before = cam.dist;
      const after = clampDist(before * Math.exp(e.deltaY * 0.0012));
      // zoom toward the point under the cursor
      const r = el.getBoundingClientRect();
      ray.current.setFromCamera(new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1), camera);
      const plane = new THREE.Plane(new THREE.Vector3(0, 1, 0), -cam.ty);
      const hit = ray.current.ray.intersectPlane(plane, new THREE.Vector3());
      if (hit) {
        const k = 1 - after / before;
        cam.tx += (hit.x - cam.tx) * k;
        cam.tz += (hit.z - cam.tz) * k;
        clampTarget();
      }
      cam.dist = after;
    };
    const onKey = (e: KeyboardEvent) => {
      if (!active) return;
      const step = cam.dist * 0.08;
      const s = Math.sin(cam.az);
      const c = Math.cos(cam.az);
      const move = (fx: number, fz: number) => {
        drift = false;
        flyCam({ tx: cam.tx + fx * c + fz * s, tz: cam.tz - fx * s + fz * c }, 250);
      };
      if (e.key === 'ArrowLeft') move(-step, 0);
      else if (e.key === 'ArrowRight') move(step, 0);
      else if (e.key === 'ArrowUp') move(0, -step);
      else if (e.key === 'ArrowDown') move(0, step);
      else if (e.key === '+' || e.key === '=') flyCam({ dist: clampDist(cam.dist * 0.7) }, 250);
      else if (e.key === '-' || e.key === '_') flyCam({ dist: clampDist(cam.dist / 0.7) }, 250);
      else if (e.key === '0') flyCam(HOME, 1000);
      else return;
      e.preventDefault();
    };
    const noMenu = (e: Event) => e.preventDefault();

    el.addEventListener('pointerdown', onDown);
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
    el.addEventListener('dblclick', onDbl);
    el.addEventListener('wheel', onWheel, { passive: false });
    el.addEventListener('keydown', onKey);
    el.addEventListener('contextmenu', noMenu);
    return () => {
      el.removeEventListener('pointerdown', onDown);
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
      el.removeEventListener('dblclick', onDbl);
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('keydown', onKey);
      el.removeEventListener('contextmenu', noMenu);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gl, camera, net, active]);

  useFrame(() => {
    const now = performance.now();
    if (tween) {
      const u = Math.min(1, (now - tween.t0) / tween.ms);
      const e = ease(u);
      for (const k of Object.keys(tween.to) as (keyof CamState)[]) cam[k] = tween.from[k] + (tween.to[k] - tween.from[k]) * e;
      if (u === 1) {
        const d = tween.done;
        tween = null;
        d?.();
      }
    } else if (drift && active) cam.az += 0.0004;

    const ce = Math.cos(cam.el);
    camera.position.set(cam.tx + cam.dist * ce * Math.sin(cam.az), cam.ty + cam.dist * Math.sin(cam.el), cam.tz + cam.dist * ce * Math.cos(cam.az));
    camera.lookAt(cam.tx, cam.ty, cam.tz);
    // keep the target near the ground under it so orbiting feels anchored
    if (!tween) cam.ty += ((cam.tz < (DEMAND.z1 + LEDGE.z0) / 2 ? demandY(cam.tx, cam.tz) : cam.tz < (LEDGE.z1 + SUPPLY.z0) / 2 ? ledgeY(cam.tx) : supplyY(cam.tx, cam.tz)) - cam.ty) * 0.05;
    camera.updateMatrixWorld();

    // level of detail: which swarm (if any) deserves the close-up buffer
    if (now - focusClock.current > 200) {
      focusClock.current = now;
      let f: number | null = null;
      if (cam.dist < 26 && cam.tz < DEMAND.z1 + 1) {
        const sel = useStore.getState().sel;
        const selS = sel?.kind === 'swarm' ? net.swarms[sel.index] : null;
        if (selS && Math.hypot(selS.x - cam.tx, selS.z - cam.tz) < selS.r + cam.dist * 0.25) f = selS.index;
        else f = net.grid.at(cam.tx, cam.tz, cam.dist * 0.08)?.index ?? null;
        if (f != null && net.swarms[f].r * 60 < cam.dist) f = null; // too far for the extra detail to show
      }
      if (f !== lastFocus.current) {
        lastFocus.current = f;
        onFocus(f);
      }
    }

    // move the labels
    const w = size.width;
    const h = size.height;
    for (const d of labelDefs) {
      const el = labelEls.get(d.id);
      if (!el) continue;
      const p = d.visible() ? d.pos() : null;
      if (!p) {
        el.style.display = 'none';
        continue;
      }
      v.current.copy(p).project(camera);
      if (v.current.z > 1 || Math.abs(v.current.x) > 1.1 || Math.abs(v.current.y) > 1.1) {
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
      const x = (v.current.x * 0.5 + 0.5) * w;
      const y = (-v.current.y * 0.5 + 0.5) * h;
      el.style.transform = d.cls === 'tier' ? `translate(${Math.max(12, x)}px, ${y}px) translateY(-50%)` : `translate(${x}px, ${y}px) translate(-50%, -100%)`;
    }
  });

  return null;
}

function clampDist(d: number) {
  return Math.max(0.9, Math.min(240, d));
}
function clampTarget() {
  cam.tx = Math.max(-44, Math.min(44, cam.tx));
  cam.tz = Math.max(-50, Math.min(44, cam.tz));
}
