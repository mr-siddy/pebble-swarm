import { Canvas, useFrame, useThree, type ThreeEvent } from '@react-three/fiber';
import { EffectComposer, N8AO, SMAA, Vignette } from '@react-three/postprocessing';
import { useEffect, useMemo, useRef, useState } from 'react';
import * as THREE from 'three';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';
import type { Theme } from '../data/types';
import { short } from '../lib/format';
import { rng } from '../lib/rng';
import { Instanced, type Item } from '../mine/Decor';
import { Birds, Clouds, HORIZON, Sky, WindTicker, type CloudSpec } from '../mine/Environment';
import { createRig, type View } from '../mine/Rig';
import { fbm, noise2 } from '../mine/noise';
import { windy } from '../mine/wind';
import { useStore } from '../state/store';
import { labelDefs, labelEls, setLabels, type LabelDef } from '../world/labels';
import { HUB, POLICY_HEX, POLICY_NAME, archipelago, groundAt, sectorMid, type Isle } from './layout';

/*
 * Every swarm in the network as its own floating island, in the same earthy
 * language as your swarm's world. The island's shape and what grows on it say
 * how the swarm works (grove, fields, village, summit; a dome when sealed, a
 * fort when it runs only on the owner's cluster). The rim is the trust policy.
 * Warm lights hovering over an island are sessions holding compute right now;
 * a red beacon means leases were fenced. Other tenants are never named.
 */

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

/* ---------- camera ---------- */

let rigCache: ReturnType<typeof createRig> | null = null;
export function allRig() {
  if (rigCache) return rigCache;
  const { reach } = archipelago();
  const home: View = { az: -0.25, el: 0.82, dist: reach * 2.9, tx: 0, ty: 0, tz: reach * 0.1 };
  rigCache = createRig({ home, ground: groundAt, bounds: [-reach, reach, -reach, reach], minDist: 3, maxDist: reach * 3.2, drift: 0.00025 });
  if (import.meta.env.DEV) (window as unknown as { __all: unknown }).__all = { view: () => rigCache!.view, flyTo: (v: Partial<View>) => rigCache!.flyTo(v, 0) };
  return rigCache;
}

export function allPresets(): Record<string, { name: string; view: Partial<View> }> {
  const { reach } = archipelago();
  const at = (p: 'public' | 'managed' | 'sealed' | 'owner', k: number, dist: number) => {
    const a = sectorMid(p);
    return { tx: Math.cos(a) * reach * k, tz: Math.sin(a) * reach * k, dist, az: Math.atan2(Math.cos(a), Math.sin(a)), el: 0.55 };
  };
  return {
    whole: { name: 'Whole network', view: { az: -0.25, el: 0.82, dist: reach * 2.9, tx: 0, ty: 0, tz: reach * 0.1 } },
    public: { name: 'Public', view: at('public', 0.55, reach * 0.9) },
    managed: { name: 'Managed private', view: at('managed', 0.55, reach * 0.8) },
    sealed: { name: 'Sealed', view: at('sealed', 0.6, reach * 0.6) },
    owner: { name: 'Owner only', view: at('owner', 0.6, reach * 0.5) },
    control: { name: 'Control', view: { tx: 2, ty: HUB.y, tz: 2, dist: 44, el: 0.5, az: -0.5 } },
  };
}

export function flyToIsle(o: Isle, dist?: number) {
  allRig().flyTo({ tx: o.x, ty: o.y, tz: o.z, dist: dist ?? Math.max(15, o.r * 7), el: 0.5 });
}

/* ---------- geometry ---------- */

/** Unit island top: a gentle dome with a wobbly coast, lighter in the middle. */
function topGeometry(seg = 22) {
  const pos: number[] = [0, 0.18, 0];
  const col: number[] = [1, 1, 1];
  const idx: number[] = [];
  const RINGS = 3;
  for (let i = 1; i <= RINGS; i++)
    for (let s = 0; s < seg; s++) {
      const th = (s / seg) * Math.PI * 2;
      const rr = (i / RINGS) * (1 + (i === RINGS ? 0.07 * noise2(Math.cos(th) * 2, Math.sin(th) * 2) : 0));
      pos.push(Math.cos(th) * rr, 0.18 * (1 - rr * rr) + 0.02 * noise2(th * 3, i), Math.sin(th) * rr);
      const k = i === RINGS ? 0.9 : 1 - i * 0.02;
      col.push(k, k * 0.98, k * 0.9);
    }
  const at = (i: number, s: number) => (i === 0 ? 0 : 1 + (i - 1) * seg + (s % seg));
  for (let s = 0; s < seg; s++) idx.push(0, at(1, s + 1), at(1, s));
  for (let i = 1; i < RINGS; i++)
    for (let s = 0; s < seg; s++) idx.push(at(i, s), at(i, s + 1), at(i + 1, s), at(i, s + 1), at(i + 1, s + 1), at(i + 1, s));
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  g.setIndex(idx);
  g.computeVertexNormals();
  return g;
}

/** Unit underside: jagged strata tapering to a point. */
function underGeometry(seg = 16) {
  const strata = ['#8a7352', '#7a6447', '#6a573e', '#5d4c37', '#8d8472'].map((h) => new THREE.Color(h));
  const rings = [
    [1.0, 0.0],
    [0.92, -0.3],
    [0.74, -0.65],
    [0.5, -0.98],
    [0.24, -1.25],
  ];
  const pos: number[] = [];
  const col: number[] = [];
  const idx: number[] = [];
  rings.forEach(([k, y], j) => {
    for (let s = 0; s < seg; s++) {
      const th = (s / seg) * Math.PI * 2;
      const jag = j === 0 ? 0.07 * noise2(Math.cos(th) * 2, Math.sin(th) * 2) : 0.14 * fbm(Math.cos(th) * 3 + j, Math.sin(th) * 3 - j, 2);
      pos.push(Math.cos(th) * k * (1 + jag), y + (j ? 0.08 * noise2(th * 4, j) : 0), Math.sin(th) * k * (1 + jag));
      const c = strata[j % strata.length];
      col.push(c.r, c.g, c.b);
    }
  });
  for (let j = 0; j < rings.length - 1; j++)
    for (let s = 0; s < seg; s++) {
      const a = j * seg + s;
      const b = j * seg + ((s + 1) % seg);
      idx.push(a, a + seg, b, b, a + seg, b + seg);
    }
  const tip = pos.length / 3;
  pos.push(0, -1.45, 0);
  col.push(strata[3].r, strata[3].g, strata[3].b);
  const L = (rings.length - 1) * seg;
  for (let s = 0; s < seg; s++) idx.push(L + s, tip, L + ((s + 1) % seg));
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  g.setIndex(idx);
  g.computeVertexNormals();
  return g;
}

export function geometries() {
  const pineParts = [
    [0.36, 0.6, 0.55],
    [0.26, 0.5, 0.85],
    [0.15, 0.38, 1.1],
  ].map(([r, h, y]) => new THREE.ConeGeometry(r, h, 7).translate(0, y, 0));
  const trunk = new THREE.CylinderGeometry(0.04, 0.06, 0.4, 5).translate(0, 0.2, 0);
  const ni = (g: THREE.BufferGeometry) => (g.index ? g.toNonIndexed() : g);
  const pine = mergeGeometries([...pineParts, trunk.clone()].map(ni))!;
  pine.computeVertexNormals();
  const leaf = mergeGeometries([ni(new THREE.IcosahedronGeometry(0.42, 1).translate(0, 0.75, 0)), ni(trunk)])!;
  leaf.computeVertexNormals();
  const rim = new THREE.TorusGeometry(1.0, 0.03, 4, 44).rotateX(Math.PI / 2);
  const strip = new THREE.BoxGeometry(1, 1, 1).translate(0, 0.5, 0);
  const house = new THREE.BoxGeometry(0.42, 0.3, 0.34).translate(0, 0.15, 0);
  const roof = new THREE.ConeGeometry(0.34, 0.22, 4).rotateY(Math.PI / 4).translate(0, 0.41, 0);
  const peak = new THREE.ConeGeometry(1, 1, 6).translate(0, 0.5, 0);
  const dome = new THREE.SphereGeometry(1, 24, 10, 0, Math.PI * 2, 0, Math.PI / 2);
  const wall = new THREE.CylinderGeometry(1, 1, 1, 10, 1, true).translate(0, 0.5, 0);
  const keep = new THREE.BoxGeometry(1, 1, 1).translate(0, 0.5, 0);
  const light = new THREE.IcosahedronGeometry(0.09, 1);
  const beacon = new THREE.ConeGeometry(0.16, 0.5, 6).translate(0, 0.25, 0);
  const crate = new THREE.BoxGeometry(0.34, 0.3, 0.34).translate(0, 0.15, 0);
  const disc = new THREE.CylinderGeometry(1, 1, 1, 18).translate(0, 0.5, 0);
  return { top: topGeometry(), under: underGeometry(), pine, leaf, rim, strip, house, roof, peak, dome, wall, keep, light, beacon, crate, disc };
}

export const THEME_WORD: Record<Theme, string> = {
  grove: 'search with feedback',
  fields: 'independent trials',
  village: 'shared repository',
  summit: 'sequential investigation',
  dome: 'contents hidden',
  fort: 'contents hidden',
};

const TOP: Record<Theme, string> = {
  grove: '#8e9a55',
  fields: '#aaa66b',
  village: '#b4a57a',
  summit: '#a39a80',
  dome: '#b0a383',
  fort: '#a89a78',
};

/* ---------- placement ---------- */

export function buildItems(isles: Isle[]) {
  const R = rng(4);
  const C = (h: string) => new THREE.Color(h);
  const up = new THREE.Vector3(0, 1, 0);
  const M = (x: number, y: number, z: number, sx: number, sy = sx, sz = sx, yaw = R() * 6.283) =>
    new THREE.Matrix4().compose(new THREE.Vector3(x, y, z), new THREE.Quaternion().setFromAxisAngle(up, yaw), new THREE.Vector3(sx, sy, sz));
  const surf = (o: Isle, rho: number) => o.y + 0.18 * (1 - rho * rho) * o.r;
  const inside = (o: Isle, k = 0.78) => {
    const rho = Math.sqrt(R()) * k;
    const a = R() * Math.PI * 2;
    return [o.x + Math.cos(a) * rho * o.r, surf(o, rho), o.z + Math.sin(a) * rho * o.r] as const;
  };
  const out: Record<string, Item[]> = {
    tops: [], unders: [], rims: [], pines: [], leaves: [], strips: [], houses: [], roofs: [],
    peaks: [], domes: [], walls: [], keeps: [], lights: [], beacons: [], flags: [], poles: [],
  };
  const pineC = ['#3f5f37', '#4a6a3d', '#557343'].map(C);
  const leafC = ['#6b8a43', '#7a9349', '#88994e'].map(C);
  const stripC = ['#6f8f4c', '#58773f', '#c2a96a', '#9aa35a'].map(C);
  const wallC = C('#e6ddc6');
  const roofC = C('#8c4a32');
  for (const o of isles) {
    const s = o.s;
    const topC = C(TOP[s.theme]).offsetHSL(0, 0, (R() - 0.5) * 0.04);
    out.tops.push({ m: M(o.x, o.y, o.z, o.r, o.r, o.r, o.yaw), c: topC });
    out.unders.push({ m: M(o.x, o.y, o.z, o.r, o.r * (0.9 + R() * 0.4), o.r, o.yaw) });
    out.rims.push({ m: M(o.x, o.y + 0.01 * o.r, o.z, o.r, o.r, o.r, 0), c: C(POLICY_HEX[s.policy]) });
    const area = o.r * o.r;
    if (s.theme === 'grove') {
      const n = Math.min(70, Math.max(3, Math.round(area * 2.4)));
      for (let k = 0; k < n; k++) {
        const [x, y, z] = inside(o, 0.82);
        const sc = 0.7 + R() * 0.7;
        if (R() < 0.55) out.pines.push({ m: M(x, y, z, sc), c: pineC[k % 3] });
        else out.leaves.push({ m: M(x, y, z, sc), c: leafC[k % 3] });
      }
    } else if (s.theme === 'fields') {
      const n = Math.min(10, Math.max(2, Math.round(o.r * 1.6)));
      const w = (o.r * 1.3) / n;
      for (let k = 0; k < n; k++) {
        const off = (k - (n - 1) / 2) * w;
        const len = 2 * Math.sqrt(Math.max(0.05, (o.r * 0.8) ** 2 - off * off));
        const x = o.x + Math.cos(o.yaw) * off;
        const z = o.z - Math.sin(o.yaw) * off;
        out.strips.push({ m: M(x, o.y + 0.12 * o.r, z, w * 0.86, 0.06, len, o.yaw), c: stripC[(k + o.i) % stripC.length] });
      }
      if (area > 3) for (let k = 0; k < Math.round(area * 0.15); k++) {
        const [x, y, z] = inside(o, 0.95);
        out.leaves.push({ m: M(x, y, z, 0.6), c: leafC[k % 3] });
      }
    } else if (s.theme === 'village') {
      const n = Math.min(45, Math.max(2, Math.round(area * 1.1)));
      for (let k = 0; k < n; k++) {
        const [x, y, z] = inside(o, 0.7);
        const sc = 0.8 + R() * 0.5;
        const yaw = R() * 6.28;
        out.houses.push({ m: M(x, y, z, sc, sc, sc, yaw), c: wallC });
        out.roofs.push({ m: M(x, y, z, sc, sc, sc, yaw), c: roofC.clone().offsetHSL(0, 0, (R() - 0.5) * 0.08) });
      }
      for (let k = 0; k < Math.round(area * 0.4); k++) {
        const [x, y, z] = inside(o, 0.9);
        out.leaves.push({ m: M(x, y, z, 0.7), c: leafC[k % 3] });
      }
    } else if (s.theme === 'summit') {
      out.peaks.push({ m: M(o.x, surf(o, 0) - 0.1, o.z, o.r * 0.6, o.r * 0.95, o.r * 0.6), c: C('#9b927c') });
      out.peaks.push({ m: M(o.x + o.r * 0.35, surf(o, 0.4) - 0.1, o.z - o.r * 0.2, o.r * 0.35, o.r * 0.5, o.r * 0.35), c: C('#a49b84') });
      for (let k = 0; k < Math.round(area * 0.8); k++) {
        const [x, y, z] = inside(o, 0.9);
        out.pines.push({ m: M(x, y, z, 0.6 + R() * 0.3), c: pineC[k % 3] });
      }
    } else if (s.theme === 'dome') {
      out.domes.push({ m: M(o.x, o.y + 0.06 * o.r, o.z, o.r * 0.72, o.r * 0.5, o.r * 0.72), c: C('#6a4634') });
    } else {
      out.walls.push({ m: M(o.x, o.y + 0.08 * o.r, o.z, o.r * 0.72, 0.25 + o.r * 0.12, o.r * 0.72), c: C('#9c8f70') });
      out.keeps.push({ m: M(o.x, o.y + 0.1 * o.r, o.z, o.r * 0.32, o.r * 0.42, o.r * 0.32, o.yaw), c: C('#c79a45') });
    }
    // sessions holding compute right now, as warm lights over the island
    if (s.active > 0 && s.theme !== 'dome' && s.theme !== 'fort') {
      const n = Math.min(16, Math.max(1, Math.round((s.active / s.sessions) * area * 6)));
      for (let k = 0; k < n; k++) {
        const [x, y, z] = inside(o, 0.75);
        out.lights.push({ m: M(x, y + 0.6 + R() * 0.8, z, 0.8 + R() * 0.6) });
      }
    }
    if (s.fenced > 0) out.beacons.push({ m: M(o.x + o.r * 0.55, surf(o, 0.55), o.z - o.r * 0.3, 1 + o.r * 0.15) });
    if (s.mine) {
      const h = 2.4 + o.r * 0.6;
      out.poles.push({ m: M(o.x, surf(o, 0), o.z, 1, h, 1, 0) });
      out.flags.push({ m: M(o.x + 0.45, surf(o, 0) + h - 0.35, o.z, 0.9, 0.5, 0.05, 0) });
    }
  }
  return out;
}

/* ---------- the control island ---------- */

const QUEUE = 1412;
const KEEP = new THREE.Vector3(4, 0, 3);
const TOWER = new THREE.Vector3(-10, 0, -7);

function ControlIsland({ geo }: { geo: ReturnType<typeof geometries> }) {
  const select = useStore((s) => s.select);
  const items = useMemo(() => {
    const top = (x: number, z: number) => HUB.y + 0.18 * 6 * (1 - (x * x + z * z) / (HUB.r * HUB.r));
    const crates: Item[] = [];
    const R = rng(12);
    // the grading queue spirals out from the keep's gate: 1,412 frozen finalists waiting
    let th = 0;
    for (let i = 0; i < QUEUE; i++) {
      const r = 5.6 + (th / (Math.PI * 2)) * 0.95;
      const x = KEEP.x + Math.cos(th) * r;
      const z = KEEP.z + Math.sin(th) * r;
      crates.push({
        m: new THREE.Matrix4().compose(new THREE.Vector3(x, top(x, z) - 0.02, z), new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 1, 0), -th + (R() - 0.5) * 0.3), new THREE.Vector3(1, 1, 1)),
        c: new THREE.Color('#8a7a62').offsetHSL(0, 0, (R() - 0.5) * 0.1),
      });
      th += 0.44 / r;
    }
    const shards: Item[] = [];
    for (let i = 0; i < 32; i++)
      shards.push({
        m: new THREE.Matrix4().compose(new THREE.Vector3(TOWER.x, top(TOWER.x, TOWER.z) + 0.6 + i * 0.32, TOWER.z), new THREE.Quaternion(), new THREE.Vector3(1.5 - i * 0.012, 0.24, 1.5 - i * 0.012)),
        c: new THREE.Color(i % 2 ? '#e6ddc6' : '#3a362e'),
      });
    // 48 lit windows round the keep: one per hundred graders, all busy
    const pips: Item[] = [];
    for (let i = 0; i < 48; i++) {
      const a = (i / 48) * Math.PI * 2;
      pips.push({ m: new THREE.Matrix4().compose(new THREE.Vector3(KEEP.x + Math.cos(a) * 4.05, top(KEEP.x, KEEP.z) + 1.0 + (i % 2) * 0.45, KEEP.z + Math.sin(a) * 4.05), new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 1, 0), -a), new THREE.Vector3(0.12, 0.22, 0.3)) });
    }
    return { crates, shards, pips, ky: top(KEEP.x, KEEP.z), ty: top(TOWER.x, TOWER.z) };
  }, []);
  const mats = useMemo(
    () => ({
      top: new THREE.MeshStandardMaterial({ color: '#cbbf9f', vertexColors: true, roughness: 0.95 }),
      under: new THREE.MeshStandardMaterial({ vertexColors: true, flatShading: true, roughness: 1 }),
      std: new THREE.MeshStandardMaterial({ roughness: 0.9 }),
      lit: new THREE.MeshStandardMaterial({ color: '#f3cf86', emissive: '#e9a64a', emissiveIntensity: 0.9 }),
    }),
    [],
  );
  const stop = (e: ThreeEvent<MouseEvent>) => e.stopPropagation();
  return (
    <group>
      <mesh geometry={geo.top} material={mats.top} position={[0, HUB.y, 0]} scale={[HUB.r, 6, HUB.r]} receiveShadow />
      <mesh geometry={geo.under} material={mats.under} position={[0, HUB.y, 0]} scale={[HUB.r, 16, HUB.r]} />
      <group
        onClick={(e) => {
          stop(e);
          if (e.delta < 6) select({ kind: 'grader' });
        }}
      >
        <mesh geometry={geo.wall} position={[KEEP.x, items.ky - 0.1, KEEP.z]} scale={[4, 2.0, 4]}>
          <meshStandardMaterial color="#d8cfb8" roughness={0.95} side={THREE.DoubleSide} flatShading />
        </mesh>
        <mesh geometry={geo.keep} position={[KEEP.x, items.ky - 0.1, KEEP.z]} scale={[2.6, 4.2, 2.6]}>
          <meshStandardMaterial color="#e6ddc6" roughness={0.95} />
        </mesh>
        <mesh position={[KEEP.x, items.ky + 4.6, KEEP.z]} rotation={[0, Math.PI / 4, 0]}>
          <coneGeometry args={[2.3, 1.3, 4]} />
          <meshStandardMaterial color="#3a362e" roughness={0.9} />
        </mesh>
        <Instanced geo={geo.keep} mat={mats.lit} items={items.pips} />
      </group>
      <group
        onClick={(e) => {
          stop(e);
          if (e.delta < 6) select({ kind: 'scheduler' });
        }}
      >
        <Instanced geo={geo.disc} mat={mats.std} items={items.shards} />
        <mesh position={[TOWER.x, items.ty + 0.6 + 32 * 0.32 + 0.6, TOWER.z]}>
          <coneGeometry args={[1.6, 1.4, 18]} />
          <meshStandardMaterial color="#8c4a32" roughness={0.9} />
        </mesh>
      </group>
      <Instanced geo={geo.crate} mat={mats.std} items={items.crates} />
    </group>
  );
}

/* ---------- the islands ---------- */

function Islands() {
  const { isles } = archipelago();
  const setHover = useStore((s) => s.setHover);
  const select = useStore((s) => s.select);
  const geo = useMemo(geometries, []);
  const items = useMemo(() => buildItems(isles), [isles]);
  const mats = useMemo(() => {
    const std = (o: THREE.MeshStandardMaterialParameters = {}) => new THREE.MeshStandardMaterial({ roughness: 0.95, metalness: 0, ...o });
    return {
      top: std({ vertexColors: true }),
      under: std({ vertexColors: true, flatShading: true, roughness: 1 }),
      rim: std({ roughness: 0.7 }),
      pine: windy(std({ flatShading: true }), 0.03, 0.4),
      leaf: windy(std({}), 0.03, 0.5),
      std: std({}),
      flat: std({ flatShading: true }),
      dome: std({ roughness: 0.35, metalness: 0.05 }),
      wall: std({ flatShading: true, side: THREE.DoubleSide }),
      light: new THREE.MeshBasicMaterial({ color: '#ffd889' }),
      beacon: new THREE.MeshBasicMaterial({ color: '#c0412f' }),
      flag: new THREE.MeshStandardMaterial({ color: '#bf8726', emissive: '#bf8726', emissiveIntensity: 0.25 }),
      pole: new THREE.MeshStandardMaterial({ color: '#3a362e' }),
    };
  }, []);
  const lights = useRef<THREE.Group>(null);
  useFrame(({ clock }) => {
    if (lights.current && !reduceMotion) lights.current.position.y = Math.sin(clock.elapsedTime * 1.3) * 0.08;
  });

  const ev = {
    onPointerMove: (e: ThreeEvent<PointerEvent>) => {
      e.stopPropagation();
      if (e.instanceId != null) {
        setHover(e.instanceId);
        document.body.style.cursor = 'pointer';
      }
    },
    onPointerOut: () => {
      setHover(null);
      document.body.style.cursor = '';
    },
    onClick: (e: ThreeEvent<MouseEvent>) => {
      e.stopPropagation();
      if (e.delta > 6 || e.instanceId == null) return;
      select({ kind: 'swarm', index: isles[e.instanceId].s.index });
    },
    onDoubleClick: (e: ThreeEvent<MouseEvent>) => {
      e.stopPropagation();
      if (e.instanceId == null) return;
      const o = isles[e.instanceId];
      select({ kind: 'swarm', index: o.s.index });
      flyToIsle(o);
    },
  };

  return (
    <group>
      <PickTops geo={geo.top} mat={mats.top} items={items.tops} ev={ev} />
      <Instanced geo={geo.under} mat={mats.under} items={items.unders} />
      <Instanced geo={geo.rim} mat={mats.rim} items={items.rims} />
      <Instanced geo={geo.pine} mat={mats.pine} items={items.pines} />
      <Instanced geo={geo.leaf} mat={mats.leaf} items={items.leaves} />
      <Instanced geo={geo.strip} mat={mats.std} items={items.strips} />
      <Instanced geo={geo.house} mat={mats.std} items={items.houses} />
      <Instanced geo={geo.roof} mat={mats.flat} items={items.roofs} />
      <Instanced geo={geo.peak} mat={mats.flat} items={items.peaks} />
      <Instanced geo={geo.dome} mat={mats.dome} items={items.domes} />
      <Instanced geo={geo.wall} mat={mats.wall} items={items.walls} />
      <Instanced geo={geo.keep} mat={mats.flat} items={items.keeps} />
      <group ref={lights}>
        <Instanced geo={geo.light} mat={mats.light} items={items.lights} />
      </group>
      <Instanced geo={geo.beacon} mat={mats.beacon} items={items.beacons} />
      <Instanced geo={geo.keep} mat={mats.pole} items={items.poles.map((p) => ({ m: p.m.clone().multiply(new THREE.Matrix4().makeScale(0.06, 1, 0.06)) }))} />
      <Instanced geo={geo.keep} mat={mats.flag} items={items.flags} />
      <ControlIsland geo={geo} />
    </group>
  );
}

/** The island tops carry the pointer events, so hovering any island names what it is. */
function PickTops({ geo, mat, items, ev }: { geo: THREE.BufferGeometry; mat: THREE.Material; items: Item[]; ev: Record<string, (e: never) => void> }) {
  const ref = useRef<THREE.InstancedMesh>(null);
  useEffect(() => {
    const m = ref.current!;
    items.forEach((x, i) => {
      m.setMatrixAt(i, x.m);
      if (x.c) m.setColorAt(i, x.c);
    });
    m.instanceMatrix.needsUpdate = true;
    if (m.instanceColor) m.instanceColor.needsUpdate = true;
    m.computeBoundingSphere();
  }, [items]);
  return <instancedMesh ref={ref} args={[geo, mat, items.length]} receiveShadow {...ev} />;
}

/** Ring under the selected island. */
function SelectedRing() {
  const sel = useStore((s) => s.sel);
  const ref = useRef<THREE.Mesh>(null);
  const o = useMemo(() => (sel?.kind === 'swarm' ? archipelago().isles.find((x) => x.s.index === sel.index) ?? null : null), [sel]);
  useFrame(({ clock }) => ref.current?.scale.setScalar((o?.r ?? 1) * (1.12 + 0.03 * Math.sin(clock.elapsedTime * 3))));
  if (!o) return null;
  return (
    <mesh ref={ref} position={[o.x, o.y + 0.05, o.z]} rotation={[Math.PI / 2, 0, 0]}>
      <torusGeometry args={[1, 0.025, 6, 64]} />
      <meshBasicMaterial color="#2b2720" />
    </mesh>
  );
}

/** Haze scales with distance so the whole network and one island both read clearly. */
function FogFollow() {
  const { scene } = useThree();
  const v = allRig().view;
  useFrame(() => {
    const f = scene.fog as THREE.Fog | null;
    if (!f) return;
    f.near = v.dist * 1.1 + 20;
    f.far = v.dist * 3.8 + 160;
  });
  return null;
}

/* ---------- labels ---------- */

function buildLabels(): LabelDef[] {
  const { isles, sectors, reach } = archipelago();
  const v = allRig().view;
  const atAll = () => useStore.getState().level === 'network';
  const defs: LabelDef[] = [];
  for (const sec of Object.values(sectors)) {
    const a = (sec.a0 + sec.a1) / 2;
    const r = HUB.r + (sec.reach - HUB.r) * 0.62;
    defs.push({
      id: 'sky-' + sec.policy,
      cls: 'place',
      html: `${POLICY_NAME[sec.policy]} <span class="lbl-sub">${short(sec.count)} swarms, ${short(sec.sessions)} sessions</span>`,
      pos: () => new THREE.Vector3(Math.cos(a) * r, 22, Math.sin(a) * r),
      visible: () => atAll() && v.dist > reach * 0.7,
    });
  }
  defs.push({ id: 'ctl', cls: 'place', html: 'Control: scheduler, graders and the grading queue', pos: () => new THREE.Vector3(0, HUB.y + 12, 0), visible: () => atAll() && v.dist > 60 && v.dist < 260 });
  defs.push({ id: 'ctl-g', cls: 'stone', html: '4,800 graders, all busy', pos: () => new THREE.Vector3(KEEP.x, HUB.y + 7.5, KEEP.z), visible: () => atAll() && v.dist <= 90 });
  defs.push({ id: 'ctl-q', cls: 'stone', html: '1,412 finalists waiting', pos: () => new THREE.Vector3(KEEP.x + 13, HUB.y + 1.5, KEEP.z + 4), visible: () => atAll() && v.dist <= 90 });
  defs.push({ id: 'ctl-s', cls: 'stone', html: 'Scheduler, 32 shards', pos: () => new THREE.Vector3(TOWER.x, HUB.y + 14, TOWER.z), visible: () => atAll() && v.dist <= 90 });
  for (const o of isles.filter((x) => x.s.mine))
    defs.push({
      id: 'mine-' + o.s.id,
      cls: 'swarm',
      html: o.s.detail!.name,
      pos: () => new THREE.Vector3(o.x, o.y + 3.6 + o.r * 0.8, o.z),
      // from far away only the swarm you can open is named, so the names do not pile up
      visible: () => atAll() && (o.s.detail!.opens || v.dist < reach * 1.6),
    });
  defs.push({
    id: 'hover',
    cls: 'hover',
    html: '',
    text: () => {
      const h = useStore.getState().hover;
      const o = h == null ? null : isles[h];
      if (!o) return null;
      const size = o.s.sessions > 1e6 ? 'very large' : o.s.sessions > 1e4 ? 'large' : o.s.sessions > 300 ? 'medium' : 'small';
      return o.s.mine ? o.s.detail!.name : `${POLICY_NAME[o.s.policy]} swarm, ${size}, ${THEME_WORD[o.s.theme]}`;
    },
    pos: () => {
      const h = useStore.getState().hover;
      const o = h == null ? null : isles[h];
      return o ? new THREE.Vector3(o.x, o.y + o.r * 0.4 + 0.6, o.z) : null;
    },
    visible: () => atAll() && useStore.getState().hover != null,
  });
  return defs;
}

const CLOUDS = (reach: number): CloudSpec[] => [
  { count: 16, rMin: reach * 1.05, rMax: reach * 1.5, yMin: -10, yMax: 14, sMin: 6, sMax: 11, seed: 2 },
  { count: 6, rMin: reach * 0.3, rMax: reach * 0.9, yMin: -70, yMax: -55, sMin: 8, sMax: 14, seed: 6 },
];

export function Archipelago() {
  const level = useStore((s) => s.level);
  const active = level === 'network';
  const { reach } = archipelago();
  const rig = allRig();
  const [defs] = useState(buildLabels);
  useMemo(() => setLabels(defs), [defs]);
  const clouds = useMemo(() => CLOUDS(reach), [reach]);
  useEffect(() => () => void (document.body.style.cursor = ''), []);
  const Rig = rig.Rig;

  return (
    <div className="world">
      <Canvas
        className="world-canvas"
        dpr={[1, 2]}
        frameloop={active ? 'always' : 'demand'}
        gl={{ antialias: true, powerPreference: 'high-performance' }}
        camera={{ fov: 38, near: 0.5, far: 2400, position: [0, 300, 400] }}
        onCreated={({ scene, gl }) => {
          scene.background = new THREE.Color(HORIZON);
          scene.fog = new THREE.Fog(HORIZON, 300, 900);
          gl.toneMapping = THREE.NeutralToneMapping;
          gl.domElement.tabIndex = 0;
          gl.domElement.setAttribute(
            'aria-label',
            'Every swarm in the network as a floating island, grouped into four skies by trust policy around the control island. Drag to orbit, W A S D to move, scroll to zoom.',
          );
        }}
        onPointerMissed={(e) => {
          if (e.type === 'click') useStore.getState().select(null);
        }}
      >
        <Sky envIntensity={0.55} />
        <WindTicker />
        <hemisphereLight args={['#f6eedb', '#7d6a4c', 0.8]} />
        <directionalLight position={[-28, 46, 22]} intensity={2.4} color="#fff0d2" />
        <Rig active={active} />
        <FogFollow />
        <Islands />
        <SelectedRing />
        <Clouds specs={clouds} speed={0.002} />
        <Birds count={9} radius={60} height={30} />
        <EffectComposer multisampling={0} enableNormalPass={false}>
          <N8AO aoRadius={2.5} distanceFalloff={0.8} intensity={2.2} color="#3b3226" halfRes quality="low" />
          <SMAA />
          <Vignette offset={0.32} darkness={0.3} />
        </EffectComposer>
      </Canvas>
      <div className="world-labels" aria-hidden="true">
        {labelDefs.map((d) => (
          <div
            key={d.id}
            className={'lbl lbl-' + d.cls}
            style={{ display: 'none' }}
            ref={(el) => {
              if (el) labelEls.set(d.id, el);
              else labelEls.delete(d.id);
            }}
            dangerouslySetInnerHTML={{ __html: d.html }}
          />
        ))}
      </div>
    </div>
  );
}
