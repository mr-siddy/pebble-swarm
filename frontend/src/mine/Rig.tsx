import { useFrame, useThree } from '@react-three/fiber';
import { useEffect, useRef } from 'react';
import * as THREE from 'three';
import { useStore } from '../state/store';
import { projectLabels } from '../world/labels';
import type { Slot } from '../data/model';
import { groundY } from './layout';

/*
 * Free camera for the swarm world.
 *   drag              move across the ground, or turn, as cfg.drag says (your swarm: move)
 *   right-drag        the other of the two (or shift-drag)
 *   wheel / pinch     zoom toward the cursor; twisting two fingers turns
 *   W A S D           move across the ground (hold), Q and E turn, R and F rise and sink
 *   arrows, + and -   step and zoom; 0 returns to the whole swarm
 *   click             open whatever is under the cursor (see focus.ts)
 * The camera never goes below the ground, so you can look along the valley floor.
 */

export interface View {
  az: number;
  el: number;
  dist: number;
  tx: number;
  ty: number;
  tz: number;
}

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

export const PRESETS: Record<string, { name: string; view: View }> = {
  whole: { name: 'Whole swarm', view: { az: -0.3, el: 0.72, dist: 84, tx: 13, ty: 0, tz: 6 } },
  ctl: { name: 'Coordinator', view: { az: 0.2, el: 0.34, dist: 22, tx: 0, ty: 7, tz: -18 } },
  board: { name: 'Shared results', view: { az: -0.2, el: 0.5, dist: 19, tx: 0, ty: 2.2, tz: 0.5 } },
  sandbox: { name: 'Test runner', view: { az: -0.35, el: 0.42, dist: 20, tx: 21, ty: 2.8, tz: -2 } },
  integ: { name: 'Merge station', view: { az: -0.4, el: 0.42, dist: 18, tx: 21, ty: 2.6, tz: 14.5 } },
  work: { name: 'Agents', view: { az: -0.3, el: 0.72, dist: 42, tx: 9, ty: 1, tz: 1.5 } },
  grader: { name: 'Grader', view: { az: -0.58, el: 0.36, dist: 24, tx: 28, ty: 2.6, tz: 19 } },
  supply: { name: 'Machines', view: { az: 0.35, el: 0.42, dist: 15, tx: -2, ty: 0, tz: 23.5 } },
};

/** A view of each field, by its slot. */
export const FIELD_VIEWS: Record<Slot, View> = {
  allocation: { az: -1.05, el: 0.48, dist: 17, tx: 9.5, ty: 1.4, tz: -8 },
  buffering: { az: 0.25, el: 0.46, dist: 19, tx: 10, ty: 1.4, tz: 9.5 },
  lookups: { az: -0.25, el: 0.48, dist: 18, tx: -10, ty: 1.2, tz: 8 },
  scans: { az: 0.6, el: 0.48, dist: 18, tx: -10, ty: 1.3, tz: -7 },
};

export interface RigConfig {
  home: View;
  /** Ground height under a point: the target rides on it and the camera never goes below it. */
  ground: (x: number, z: number) => number;
  /** x0, x1, z0, z1 limits for the target. */
  bounds: [number, number, number, number];
  minDist: number;
  maxDist: number;
  /** Slow idle orbit speed in radians per frame; 0 turns it off. */
  drift?: number;
  onFrame?: (v: View, camera: THREE.Camera) => void;
  /** What a plain drag does; right-drag and shift-drag do the other. Turning is the default. */
  drag?: () => 'move' | 'turn';
  /** The person moved the camera themselves. */
  onUser?: () => void;
  /** Part of the canvas covered on the right and at the bottom, in pixels: the view is centred in what is left. */
  inset?: () => { right: number; bottom: number };
  /** Return false to stop the target riding on the ground, e.g. while looking at something in the air. */
  followGround?: () => boolean;
}

/** A free camera with its own view state. Each 3D world makes one. */
export function createRig(cfg: RigConfig) {
  const view: View = { ...cfg.home };
  let tween: { from: View; to: View; t0: number; ms: number } | null = null;
  let drift = !reduceMotion && cfg.drift !== 0;
  const keys = new Set<string>();

  function flyTo(to: Partial<View>, ms = 1300) {
  const target = { ...view, ...to };
  let d = (target.az - view.az) % (2 * Math.PI);
  if (d > Math.PI) d -= 2 * Math.PI;
  if (d < -Math.PI) d += 2 * Math.PI;
  target.az = view.az + d;
  drift = false;
  if (reduceMotion || ms === 0) {
    Object.assign(view, target);
    tween = null;
    return;
  }
  tween = { from: { ...view }, to: target, t0: performance.now(), ms };
}

/** Fly to a point, keeping the current heading, close enough to read it. */
  function flyToPoint(p: THREE.Vector3, dist = 9) {
  flyTo({ tx: p.x, ty: p.y, tz: p.z, dist, el: Math.max(0.3, Math.min(view.el, 0.7)) });
}

/** The first time someone moves the camera themselves, the controls hint has done its job. */
const explored = () => {
  if (!document.body.classList.contains('explored')) document.body.classList.add('explored');
};

const ease = (u: number) => (u < 0.5 ? 4 * u * u * u : 1 - Math.pow(-2 * u + 2, 3) / 2);
  const clampDist = (d: number) => Math.max(cfg.minDist, Math.min(cfg.maxDist, d));

  function Rig({ active }: { active: boolean }) {
  const { camera, gl, size } = useThree();

  useEffect(() => {
    const el = gl.domElement;
    let down: { x: number; y: number; v: View; moved: number; pan: boolean } | null = null;
    const pts = new Map<number, { x: number; y: number }>();
    let pinch = 0;
    let twist = 0;
    const ray = new THREE.Raycaster();

    const onDown = (e: PointerEvent) => {
      if (!active) return;
      explored();
      el.focus({ preventScroll: true });
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pts.size === 2) {
        const [a, b] = [...pts.values()];
        pinch = Math.hypot(a.x - b.x, a.y - b.y);
        twist = Math.atan2(b.y - a.y, b.x - a.x);
      }
      drift = false;
      tween = null;
      down = { x: e.clientX, y: e.clientY, v: { ...view }, moved: 0, pan: (e.button === 2 || e.shiftKey) !== (cfg.drag?.() === 'move') };
      el.setPointerCapture(e.pointerId);
    };
    const onMove = (e: PointerEvent) => {
      if (!active || !down) return;
      if (pts.has(e.pointerId)) pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pts.size === 2) {
        const [a, b] = [...pts.values()];
        const d = Math.hypot(a.x - b.x, a.y - b.y);
        if (pinch) view.dist = clampDist(view.dist * (pinch / d));
        pinch = d;
        const angle = Math.atan2(b.y - a.y, b.x - a.x);
        const by = Math.atan2(Math.sin(angle - twist), Math.cos(angle - twist));
        view.az += by;
        twist = angle;
        cfg.onUser?.();
        return;
      }
      const dx = e.clientX - down.x;
      const dy = e.clientY - down.y;
      down.moved = Math.max(down.moved, Math.hypot(dx, dy));
      if (down.moved <= 5) return; // still a click
      cfg.onUser?.();
      document.body.classList.add('dragging');
      if (down.pan) {
        // the ground at the centre of the view keeps up with the pointer exactly
        const fov = camera instanceof THREE.PerspectiveCamera ? camera.fov : 38;
        const k = (2 * view.dist * Math.tan((fov * Math.PI) / 360)) / el.clientHeight;
        const up = dy / Math.max(0.35, Math.sin(view.el));
        const s = Math.sin(view.az);
        const c = Math.cos(view.az);
        view.tx = down.v.tx - (dx * c + up * s) * k;
        view.tz = down.v.tz + (dx * s - up * c) * k;
      } else {
        view.az = down.v.az - dx * 0.005;
        view.el = Math.max(0.04, Math.min(1.5, down.v.el + dy * 0.004));
      }
    };
    const onUp = (e: PointerEvent) => {
      pts.delete(e.pointerId);
      if (pts.size < 2) pinch = 0;
      down = null;
      document.body.classList.remove('dragging');
    };
    const onWheel = (e: WheelEvent) => {
      if (!active) return;
      e.preventDefault();
      explored();
      cfg.onUser?.();
      drift = false;
      tween = null;
      const before = view.dist;
      const after = clampDist(before * Math.exp(e.deltaY * 0.0012));
      const r = el.getBoundingClientRect();
      ray.setFromCamera(new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1), camera);
      const hit = ray.ray.intersectPlane(new THREE.Plane(new THREE.Vector3(0, 1, 0), -view.ty), new THREE.Vector3());
      if (hit && hit.distanceTo(camera.position) < cfg.maxDist * 3) {
        const k = 1 - after / before;
        view.tx += (hit.x - view.tx) * k;
        view.tz += (hit.z - view.tz) * k;
      }
      view.dist = after;
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (!active || (e.target as HTMLElement).matches?.('input, textarea, select')) return;
      const k = e.key.toLowerCase();
      if ('wasdqerf'.includes(k) && k.length === 1 && !e.metaKey && !e.ctrlKey) {
        explored();
        keys.add(k);
        cfg.onUser?.();
        drift = false;
        tween = null;
        e.preventDefault();
        return;
      }
      const step = view.dist * 0.12;
      const s = Math.sin(view.az);
      const c = Math.cos(view.az);
      const move = (fx: number, fz: number) => flyTo({ tx: view.tx + fx * c + fz * s, tz: view.tz - fx * s + fz * c }, 260);
      if (e.key === 'ArrowLeft') move(-step, 0);
      else if (e.key === 'ArrowRight') move(step, 0);
      else if (e.key === 'ArrowUp') move(0, -step);
      else if (e.key === 'ArrowDown') move(0, step);
      else if (e.key === '+' || e.key === '=') flyTo({ dist: clampDist(view.dist * 0.7) }, 260);
      else if (e.key === '-' || e.key === '_') flyTo({ dist: clampDist(view.dist / 0.7) }, 260);
      else if (e.key === '0') flyTo(cfg.home, 1100);
      else return;
      e.preventDefault();
    };
    const onKeyUp = (e: KeyboardEvent) => keys.delete(e.key.toLowerCase());
    const onBlur = () => keys.clear();
    const noMenu = (e: Event) => e.preventDefault();

    el.addEventListener('pointerdown', onDown);
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
    el.addEventListener('wheel', onWheel, { passive: false });
    el.addEventListener('contextmenu', noMenu);
    addEventListener('keydown', onKeyDown);
    addEventListener('keyup', onKeyUp);
    addEventListener('blur', onBlur);
    return () => {
      el.removeEventListener('pointerdown', onDown);
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('contextmenu', noMenu);
      removeEventListener('keydown', onKeyDown);
      removeEventListener('keyup', onKeyUp);
      removeEventListener('blur', onBlur);
    };
  }, [gl, camera, active]);

  const shift = useRef({ x: 0, y: 0 });
  useFrame((_, dt) => {
    const now = performance.now();
    if (tween) {
      const u = Math.min(1, (now - tween.t0) / tween.ms);
      const e = ease(u);
      for (const k of Object.keys(tween.to) as (keyof View)[]) view[k] = tween.from[k] + (tween.to[k] - tween.from[k]) * e;
      if (u === 1) tween = null;
    } else if (keys.size) {
      // walk: speed scales with distance so crossing the valley and inspecting a stone both feel right
      const sp = Math.max(4, view.dist * 0.9) * Math.min(dt, 0.05);
      const s = Math.sin(view.az);
      const c = Math.cos(view.az);
      let fx = 0;
      let fz = 0;
      if (keys.has('w')) fz -= 1;
      if (keys.has('s')) fz += 1;
      if (keys.has('a')) fx -= 1;
      if (keys.has('d')) fx += 1;
      view.tx += (fx * c + fz * s) * sp;
      view.tz += (-fx * s + fz * c) * sp;
      if (keys.has('q')) view.az += 1.4 * Math.min(dt, 0.05);
      if (keys.has('e')) view.az -= 1.4 * Math.min(dt, 0.05);
      if (keys.has('r')) view.el = Math.min(1.5, view.el + 0.9 * Math.min(dt, 0.05));
      if (keys.has('f')) view.el = Math.max(0.04, view.el - 0.9 * Math.min(dt, 0.05));
    } else if (drift && active) view.az += cfg.drift ?? 0.0006;

    view.tx = Math.max(cfg.bounds[0], Math.min(cfg.bounds[1], view.tx));
    view.tz = Math.max(cfg.bounds[2], Math.min(cfg.bounds[3], view.tz));
    // the target follows the ground under it, so orbiting stays anchored to what you are looking at
    if (!tween && (cfg.followGround?.() ?? true)) view.ty += (cfg.ground(view.tx, view.tz) + 0.6 - view.ty) * Math.min(1, dt * 3);
    cfg.onFrame?.(view, camera);

    const ce = Math.cos(view.el);
    const p = camera.position;
    p.set(view.tx + view.dist * ce * Math.sin(view.az), view.ty + view.dist * Math.sin(view.el), view.tz + view.dist * ce * Math.cos(view.az));
    const floor = cfg.ground(p.x, p.z) + 0.7;
    if (p.y < floor) p.y = floor;
    camera.lookAt(view.tx, view.ty, view.tz);
    if (cfg.inset && camera instanceof THREE.PerspectiveCamera) {
      const want = cfg.inset();
      const k = reduceMotion ? 1 : Math.min(1, dt * 6);
      shift.current.x += (want.right / 2 - shift.current.x) * k;
      shift.current.y += (want.bottom / 2 - shift.current.y) * k;
      camera.setViewOffset(size.width, size.height, shift.current.x, shift.current.y, size.width, size.height);
    }
    camera.updateMatrixWorld();
    projectLabels(camera, size.width, size.height);
  });

  return null;
}

  return { view, flyTo, flyToPoint, Rig };
}

const mine = createRig({ home: PRESETS.whole.view, ground: groundY, bounds: [-45, 50, -40, 45], minDist: 2.2, maxDist: 150,
  drag: () => useStore.getState().drag,
  onUser: () => useStore.getState().followCam && useStore.getState().setFollowCam(false),
  inset: () => cardInset(),
});

/** What the open card covers. Kept here so the camera can centre on what is still visible. */
let covered = { right: 0, bottom: 0 };
/** The map hides only the lower right corner, so the view gives way to part of its width. */
let mapWidth = 0;
const cardInset = () => {
  // in a low window the map stands beside the card instead of below it (see .card + .minimap)
  const beside = covered.right > 0 && innerHeight <= 940;
  return { right: beside ? covered.right + mapWidth * 0.5 : Math.max(covered.right, mapWidth * 0.55), bottom: covered.bottom };
};
export const setCardInset = (right: number, bottom: number) => void (covered = { right, bottom });
export const setMapInset = (width: number) => void (mapWidth = width);

/** The whole island, far enough back to fit a narrow window too. */
export function wholeView(): View {
  const el = document.querySelector('.stage');
  const { right, bottom } = cardInset();
  const w = (el?.clientWidth ?? 1400) - right;
  const h = (el?.clientHeight ?? 800) - bottom;
  const v = PRESETS.whole.view;
  return { ...v, dist: Math.min(150, v.dist * Math.max(1, (1.55 * h) / Math.max(1, w))) };
}
export const view = mine.view;
export const flyTo = mine.flyTo;
export const flyToPoint = mine.flyToPoint;
export const Rig = mine.Rig;
// handy for screenshots and debugging in development
if (import.meta.env.DEV && typeof window !== 'undefined') (window as unknown as { __rig: unknown }).__rig = { view: () => view, flyTo: (v: Partial<View>) => flyTo(v, 0) };
