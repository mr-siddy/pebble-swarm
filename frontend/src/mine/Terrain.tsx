import { useMemo } from 'react';
import * as THREE from 'three';
import { DISTRICTS, ISLAND, MESA, POND, SERVICES, STREAM, SUPPLY_PAD, coast, groundY, layoutOf, mesaY, readGround, streamAt, tracksFor } from './layout';
import type { Slot } from '../data/model';
import { useSwarm } from '../state/useSwarm';
import { fbm } from './noise';

/*
 * A floating island in the prototype's earthy palette: meadow, cultivated
 * plots for the communities you built, dry fallow for the ones you did not,
 * stone at the evidence plaza, dirt tracks between places, sand at the coast
 * and layered soil underneath. A second, smaller mesa carries the grader.
 */

const C = (h: string) => new THREE.Color(h);
const COL = {
  meadowA: C('#a9a66b'),
  meadowB: C('#bab07a'),
  cropA: C('#6f8f4c'),
  cropB: C('#58773f'),
  fallowA: C('#c6ab70'),
  fallowB: C('#b59a62'),
  plaza: C('#d6cbb0'),
  pad: C('#c8b78e'),
  track: C('#cdb98d'),
  sand: C('#ddcb9d'),
  rock: C('#9b927c'),
  dry: C('#c9b47e'),
  lush: C('#7d9450'),
  moss: C('#8d9a5a'),
  mud: C('#6c5f45'),
  soil: C('#8f7754'),
  strata: [C('#8a7352'), C('#7a6447'), C('#6a573e'), C('#5d4c37')],
};

interface Ground {
  built: Set<Slot>;
  fallow: Set<Slot>;
  tracks: [number, number, number, number][];
}

function segDist(px: number, pz: number, ax: number, az: number, bx: number, bz: number) {
  const vx = bx - ax;
  const vz = bz - az;
  const t = Math.max(0, Math.min(1, ((px - ax) * vx + (pz - az) * vz) / (vx * vx + vz * vz)));
  return Math.hypot(px - (ax + vx * t), pz - (az + vz * t));
}

function colourAt(x: number, z: number, h: number, edge: number, yFn: (x: number, z: number) => number, out: THREE.Color, g: Ground) {
  const n = fbm(x * 0.35, z * 0.35, 2);
  out.copy(COL.meadowA).lerp(COL.meadowB, 0.5 + n * 0.9);
  // large dry patches, mossy hollows and fine speckle, so the meadow reads as grass and not paint
  const big = fbm(x * 0.09 + 5, z * 0.09 - 3, 3);
  out.lerp(COL.dry, Math.max(0, Math.min(1, (big - 0.1) * 1.6)) * 0.55);
  out.lerp(COL.moss, Math.max(0, Math.min(1, (-big - 0.15) * 1.8)) * 0.6);
  out.lerp(COL.lush, (fbm(x * 1.3, z * 1.3, 2) * 0.5 + 0.5) * 0.22);
  const slope = Math.hypot(yFn(x + 0.4, z) - h, yFn(x, z + 0.4) - h) / 0.4;
  if (h > 3.4) out.lerp(COL.rock, Math.min(1, (h - 3.4) * 0.7));
  if (slope > 0.55) out.lerp(COL.soil, Math.min(1, (slope - 0.55) * 1.6));
  for (const [id, d] of Object.entries(DISTRICTS) as [Slot, (typeof DISTRICTS)[Slot]][]) {
    if (!g.built.has(id) && !g.fallow.has(id)) continue;
    const r = Math.hypot(x - d.x, z - d.z);
    if (r < d.r) {
      if (g.built.has(id)) {
        // furrows run along the line from the plaza, so each plot points back to the evidence board
        const ux = d.x - SERVICES.board.x;
        const uz = d.z - SERVICES.board.z;
        const L = Math.hypot(ux, uz);
        const across = (-(x - d.x) * uz + (z - d.z) * ux) / L;
        out.copy(Math.floor(across / 0.55) % 2 ? COL.cropA : COL.cropB);
      } else out.copy(COL.fallowA).lerp(COL.fallowB, 0.5 + n);
    }
  }
  for (const [id, s] of Object.entries(SERVICES)) {
    if (id === 'grader') continue;
    if (Math.hypot(x - s.x, z - s.z) < s.r) out.copy(id === 'board' ? COL.plaza : COL.pad).lerp(COL.rock, 0.12 + n * 0.1);
  }
  if (Math.hypot(x - SUPPLY_PAD.x, z - SUPPLY_PAD.z) < SUPPLY_PAD.r) out.copy(COL.pad).lerp(COL.soil, 0.15);
  for (const t of g.tracks) if (segDist(x, z, t[0], t[1], t[2], t[3]) < 0.55) out.copy(COL.track).lerp(COL.soil, 0.08 + n * 0.1);
  // the pond, its wet banks and the stream cut
  const dp = Math.hypot(x - POND.x, z - POND.z);
  if (dp < POND.r + 2.4) out.lerp(COL.lush, Math.min(1, (POND.r + 2.4 - dp) / 1.6) * 0.8);
  if (dp < POND.r + 0.35) out.copy(COL.mud);
  if (x < STREAM.a.x + 0.5 && Math.abs(z - POND.z) < 3) {
    const st = streamAt(x, z);
    if (st.d < 1.9) out.lerp(COL.lush, (1.9 - st.d) / 1.9 * 0.7);
    if (st.d < 0.75) out.copy(COL.mud).lerp(COL.rock, 0.3 * st.t);
  }
  if (edge < 1.6) out.lerp(COL.sand, (1 - edge / 1.6) * 0.7);
}

/** Radial grid with an organic coastline and a tapered, layered underside. */
function island(cx: number, cz: number, R: number, seed: number, yFn: (x: number, z: number) => number, depth: number, g: Ground) {
  const N = 96;
  const S = 360;
  const pos: number[] = [];
  const col: number[] = [];
  const idx: number[] = [];
  const c = new THREE.Color();
  const coastR: number[] = [];
  for (let s = 0; s < S; s++) coastR.push(coast((s / S) * Math.PI * 2, R, seed));

  pos.push(cx, yFn(cx, cz), cz);
  colourAt(cx, cz, yFn(cx, cz), 99, yFn, c, g);
  col.push(c.r, c.g, c.b);
  for (let i = 1; i <= N; i++)
    for (let s = 0; s < S; s++) {
      const th = (s / S) * Math.PI * 2;
      const r = (coastR[s] * i) / N;
      const x = cx + Math.cos(th) * r;
      const z = cz + Math.sin(th) * r;
      const y = yFn(x, z);
      pos.push(x, y, z);
      colourAt(x, z, y, coastR[s] - r, yFn, c, g);
      col.push(c.r, c.g, c.b);
    }
  const at = (i: number, s: number) => (i === 0 ? 0 : 1 + (i - 1) * S + (s % S));
  for (let s = 0; s < S; s++) idx.push(0, at(1, s + 1), at(1, s));
  for (let i = 1; i < N; i++)
    for (let s = 0; s < S; s++) {
      const a = at(i, s);
      const b = at(i, s + 1);
      const d = at(i + 1, s);
      const e = at(i + 1, s + 1);
      idx.push(a, b, d, b, e, d);
    }

  const top = new THREE.BufferGeometry();
  top.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  top.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
  top.setIndex(idx);
  top.computeVertexNormals();

  // underside: jagged strata rings tapering to a point, like a clod of earth torn out of the ground.
  // Coarser than the top so the rock reads as facets.
  const ST = 3;
  const SU = S / ST;
  const up: number[] = [];
  const uc: number[] = [];
  const ui: number[] = [];
  for (let s = 0; s < SU; s++) {
    const k = at(N, s * ST) * 3;
    up.push(pos[k], pos[k + 1], pos[k + 2]);
    uc.push(COL.soil.r, COL.soil.g, COL.soil.b);
  }
  const RINGS = 13;
  const rockC = C('#8d8472');
  let prevBase = 0;
  for (let j = 0; j < RINGS; j++) {
    const u = j / (RINGS - 1);
    const kR = j === 0 ? 1.0 : Math.max(0.06, 1 - 0.12 * u - 0.86 * u ** 1.7);
    const ry = -0.6 - depth * u ** 1.05;
    const base = up.length / 3;
    for (let s = 0; s < SU; s++) {
      const th = (s / SU) * Math.PI * 2;
      const jag = j === 0 ? 0 : 0.12 * fbm(Math.cos(th) * 5 + j * 0.37, Math.sin(th) * 5 - j * 0.29, 3) + 0.05 * Math.sin(th * 23 + j * 1.7);
      const r = coastR[s * ST] * kR * (1 + jag);
      const x = cx + Math.cos(th) * r;
      const z = cz + Math.sin(th) * r;
      const y = j === 0 ? Math.min(yFn(x, z) - 0.6, ry) : ry + 0.55 * fbm(x * 0.4, z * 0.4 + j, 2);
      up.push(x, y, z);
      // banded strata that wander with noise, greyer rock lower down
      const band = Math.floor((-y + 1.4 * fbm(th * 3, j * 0.5, 2)) / 1.5);
      c.copy(COL.strata[((band % 4) + 4) % 4]).lerp(rockC, Math.min(0.6, u * 0.55 + 0.15 * (fbm(x * 0.7, z * 0.7, 2) + 0.5)));
      c.offsetHSL(0, 0, 0.05 * fbm(x * 0.9 + 3, z * 0.9 + y, 2));
      uc.push(c.r, c.g, c.b);
    }
    for (let s = 0; s < SU; s++) {
      const a = prevBase + s;
      const b = prevBase + ((s + 1) % SU);
      const d = base + s;
      const e = base + ((s + 1) % SU);
      ui.push(a, d, b, b, d, e);
    }
    prevBase = base;
  }
  const tip = up.length / 3;
  up.push(cx, -depth - 0.8, cz);
  uc.push(COL.strata[3].r, COL.strata[3].g, COL.strata[3].b);
  for (let s = 0; s < SU; s++) ui.push(prevBase + s, tip, prevBase + ((s + 1) % SU));
  const under = new THREE.BufferGeometry();
  under.setAttribute('position', new THREE.Float32BufferAttribute(up, 3));
  under.setAttribute('color', new THREE.Float32BufferAttribute(uc, 3));
  under.setIndex(ui);
  under.computeVertexNormals();
  return { top, under };
}

export function Terrain() {
  const { m } = useSwarm();
  const key = layoutOf(m).ground;
  const { main, mesa, mat } = useMemo(() => {
    const { built, fallow, all } = readGround(key);
    const g: Ground = { built: new Set(built), fallow: new Set(fallow), tracks: tracksFor(all) };
    return {
      main: island(ISLAND.cx, ISLAND.cz, ISLAND.r, 3, groundY, 14, g),
      mesa: island(MESA.cx, MESA.cz, MESA.r, 11, mesaY, 9, g),
      mat: [
        new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.97, metalness: 0 }),
        new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 1, metalness: 0, flatShading: true }),
      ],
    };
  }, [key]);
  return (
    <group>
      <mesh geometry={main.top} material={mat[0]} receiveShadow castShadow />
      <mesh geometry={main.under} material={mat[1]} castShadow />
      <mesh geometry={mesa.top} material={mat[0]} receiveShadow castShadow />
      <mesh geometry={mesa.under} material={mat[1]} castShadow />
    </group>
  );
}
