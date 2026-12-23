import { useLayoutEffect, useMemo, useRef } from 'react';
import * as THREE from 'three';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';
import type { Slot, SwarmModel } from '../data/model';
import { useSwarm } from '../state/useSwarm';
import { rng } from '../lib/rng';
import {
  DISTRICTS,
  ISLAND,
  POND,
  SERVICES,
  SUPPLY_PAD,
  coast,
  groundY,
  readGround,
  streamAt,
  tracksFor,
  type Layout,
} from './layout';
import { fbm, noise2 } from './noise';
import { windy } from './wind';

/*
 * Scenery, wooded like the groves of the network view: pines on the ridge, broadleaf
 * trees and bushes in the hollows, grass that moves in the wind, wildflowers,
 * reeds round the pond, crop rows in the communities you built, fences along
 * the main tracks and lanterns at the evidence plaza.
 * Nothing here is data; it is all kept clear of places, tracks and stones.
 */

export type Item = { m: THREE.Matrix4; c?: THREE.Color };

function segDist(px: number, pz: number, ax: number, az: number, bx: number, bz: number) {
  const vx = bx - ax;
  const vz = bz - az;
  const u = Math.max(0, Math.min(1, ((px - ax) * vx + (pz - az) * vz) / (vx * vx + vz * vz)));
  return Math.hypot(px - (ax + vx * u), pz - (az + vz * u));
}

const nearWater = (x: number, z: number, m: number) => {
  if (Math.hypot(x - POND.x, z - POND.z) < POND.r + m) return true;
  return x < POND.x && Math.abs(z - POND.z) < 4 && streamAt(x, z).d < 0.7 + m;
};

const TRACKS = tracksFor(['allocation', 'buffering', 'lookups', 'scans']);
function free(x: number, z: number, margin: number) {
  for (const d of Object.values(DISTRICTS)) if (Math.hypot(x - d.x, z - d.z) < d.r + margin) return false;
  for (const s of Object.values(SERVICES)) if (Math.hypot(x - s.x, z - s.z) < s.r + margin + 0.6) return false;
  if (Math.hypot(x - SUPPLY_PAD.x, z - SUPPLY_PAD.z) < SUPPLY_PAD.r + margin) return false;
  for (const t of TRACKS) if (segDist(x, z, t[0], t[1], t[2], t[3]) < 0.75 + margin * 0.3) return false;
  if (nearWater(x, z, 0.4 + margin * 0.5)) return false;
  return true;
}

export function Instanced({ geo, mat, items, cast = false }: { geo: THREE.BufferGeometry; mat: THREE.Material; items: Item[]; cast?: boolean }) {
  const ref = useRef<THREE.InstancedMesh>(null);
  useLayoutEffect(() => {
    const m = ref.current;
    if (!m) return;
    items.forEach((x, i) => {
      m.setMatrixAt(i, x.m);
      if (x.c) m.setColorAt(i, x.c);
    });
    m.instanceMatrix.needsUpdate = true;
    if (m.instanceColor) m.instanceColor.needsUpdate = true;
    m.computeBoundingSphere();
  }, [items]);
  if (!items.length) return null;
  return <instancedMesh ref={ref} args={[geo, mat, items.length]} castShadow={cast} receiveShadow />;
}

/* ---------- geometries ---------- */

function lumpy(detail: number, amp: number, seed: number) {
  const g = new THREE.IcosahedronGeometry(1, detail);
  const p = g.attributes.position as THREE.BufferAttribute;
  const v = new THREE.Vector3();
  for (let i = 0; i < p.count; i++) {
    v.fromBufferAttribute(p, i);
    v.multiplyScalar(1 + amp * noise2(v.x * 2.3 + seed, v.y * 2.3 + v.z * 1.7 - seed));
    p.setXYZ(i, v.x, v.y, v.z);
  }
  return g;
}

function geometries() {
  const trunk = new THREE.CylinderGeometry(0.06, 0.11, 1, 6);
  trunk.translate(0, 0.5, 0);

  const pineParts = [
    [0.78, 1.15, 0.95],
    [0.6, 1.0, 1.5],
    [0.42, 0.85, 2.0],
    [0.24, 0.6, 2.45],
  ].map(([r, h, y], i) => {
    const c = new THREE.ConeGeometry(r, h, 9, 1);
    c.rotateY(i * 0.7);
    c.translate(0, y, 0);
    return c;
  });
  const pine = mergeGeometries(pineParts)!;
  pine.computeVertexNormals();

  const leafParts = [
    [0, 1.55, 0, 0.72],
    [0.38, 1.35, 0.18, 0.55],
    [-0.34, 1.4, -0.2, 0.52],
    [0.05, 1.95, -0.08, 0.5],
  ].map(([x, y, z, s], i) => {
    const g = lumpy(2, 0.14, i * 3.1);
    g.scale(s, s * 0.88, s);
    g.translate(x, y, z);
    return g;
  });
  const broadleaf = mergeGeometries(leafParts)!;
  broadleaf.computeVertexNormals();

  const bush = lumpy(1, 0.18, 7);
  bush.scale(1, 0.7, 1);
  bush.translate(0, 0.35, 0);
  bush.computeVertexNormals();

  const rock = lumpy(1, 0.22, 2);
  rock.computeVertexNormals();

  // a tuft: five thin blades leaning outward, darker at the root
  const tuft = (() => {
    const pos: number[] = [];
    const col: number[] = [];
    for (let i = 0; i < 5; i++) {
      const a = (i / 5) * Math.PI * 2 + i;
      const lean = 0.08 + (i % 3) * 0.05;
      const h = 0.26 + ((i * 37) % 10) * 0.018;
      const w = 0.035;
      const cx = Math.cos(a);
      const cz = Math.sin(a);
      pos.push(-cz * w, 0, cx * w, cz * w, 0, -cx * w, cx * lean, h, cz * lean);
      col.push(0.7, 0.7, 0.62, 0.7, 0.7, 0.62, 1.0, 0.99, 0.9);
    }
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
    g.setAttribute('color', new THREE.Float32BufferAttribute(col, 3));
    // blades read best lit from above, whichever way they face
    const n: number[] = [];
    for (let i = 0; i < pos.length / 3; i++) n.push(0, 1, 0);
    g.setAttribute('normal', new THREE.Float32BufferAttribute(n, 3));
    return g;
  })();

  const flower = new THREE.IcosahedronGeometry(0.06, 0);
  flower.translate(0, 0.24, 0);
  const crop = lumpy(1, 0.25, 4);
  crop.scale(0.15, 0.13, 0.15);
  crop.translate(0, 0.1, 0);
  crop.computeVertexNormals();
  const post = new THREE.BoxGeometry(0.09, 0.62, 0.09);
  post.translate(0, 0.31, 0);
  const rail = new THREE.BoxGeometry(1, 0.05, 0.04);
  return { trunk, pine, broadleaf, bush, rock, tuft, flower, crop, post, rail };
}

/* ---------- placement ---------- */

const C = (h: string) => new THREE.Color(h);

function placeAll(ground: string) {
  const { fallow: stubble, all } = readGround(ground);
  const unused = (Object.keys(DISTRICTS) as Slot[]).filter((s) => !all.includes(s));
  const inside = (slots: Slot[], x: number, z: number) => slots.some((s) => Math.hypot(x - DISTRICTS[s].x, z - DISTRICTS[s].z) < DISTRICTS[s].r - 0.3);
  const R = rng(42);
  const pick = <T,>(arr: T[]) => arr[Math.floor(R() * arr.length)];
  const up = new THREE.Vector3(0, 1, 0);
  const M = (x: number, y: number, z: number, sx: number, sy = sx, sz = sx, yaw = R() * 6.283) =>
    new THREE.Matrix4().compose(new THREE.Vector3(x, y, z), new THREE.Quaternion().setFromAxisAngle(up, yaw), new THREE.Vector3(sx, sy, sz));
  const onIsland = (k: number) => {
    const th = R() * Math.PI * 2;
    const rr = Math.sqrt(R()) * coast(th, ISLAND.r, 3) * k;
    return [ISLAND.cx + Math.cos(th) * rr, ISLAND.cz + Math.sin(th) * rr, rr] as const;
  };

  const out = {
    trunks: [] as Item[],
    pines: [] as Item[],
    leaves: [] as Item[],
    bushes: [] as Item[],
    rocks: [] as Item[],
    grass: [] as Item[],
    reeds: [] as Item[],
    flowers: [] as Item[],
    posts: [] as Item[],
    rails: [] as Item[],
  };
  const pineC = ['#3f5f37', '#4a6a3d', '#557343', '#466238'].map(C);
  const leafC = ['#6b8a43', '#7a9349', '#88994e', '#6f8440'].map(C);
  const autumn = C('#b08f45');
  const trunkC = C('#5a4634');

  // trees: pines on the ridge, broadleaf lower down and near water
  let guard = 0;
  while (out.trunks.length < 130 && guard++ < 9000) {
    const [x, z, rr] = onIsland(0.94);
    // well clear of everything that matters, and lower on the near side, so nothing hides an agent
    if (!free(x, z, 3.4)) continue;
    const edge = rr / ISLAND.r;
    const wet = Math.hypot(x - POND.x, z - POND.z) < POND.r + 6;
    if (!wet && R() > 0.04 + edge * edge * 1.05) continue;
    const y = groundY(x, z) - 0.05;
    const isPine = !wet && R() < 0.35 + edge * 0.5;
    const k = (0.6 + R() * 0.6) * (z > 6 && x > -14 ? 0.72 : 1);
    out.trunks.push({ m: M(x, y, z, k, isPine ? k : 1.3 * k, k), c: trunkC });
    const crown = M(x, y, z, k * (0.9 + R() * 0.2), k * (0.9 + R() * 0.35), k * (0.9 + R() * 0.2));
    if (isPine) out.pines.push({ m: crown, c: pick(pineC).clone().offsetHSL(0, 0, (R() - 0.5) * 0.04) });
    else out.leaves.push({ m: crown, c: (R() < 0.06 ? autumn : pick(leafC)).clone().offsetHSL(0, 0, (R() - 0.5) * 0.05) });
  }

  // bushes at the wood's edge and round the pond
  guard = 0;
  while (out.bushes.length < 320 && guard++ < 9000) {
    const [x, z, rr] = onIsland(0.95);
    if (!free(x, z, 0.8)) continue;
    const wet = Math.hypot(x - POND.x, z - POND.z) < POND.r + 4;
    if (!wet && R() > 0.1 + (rr / ISLAND.r) ** 2) continue;
    const k = 0.32 + R() * 0.45;
    out.bushes.push({ m: M(x, groundY(x, z) - 0.06, z, k, k * (0.8 + R() * 0.4), k), c: C('#5f7a40').offsetHSL((R() - 0.5) * 0.03, 0, (R() - 0.5) * 0.06) });
  }

  // rocks, some half buried, more on slopes and near the coast
  guard = 0;
  while (out.rocks.length < 180 && guard++ < 6000) {
    const [x, z, rr] = onIsland(0.98);
    if (!free(x, z, 0.3)) continue;
    if (R() > 0.25 + (rr / ISLAND.r) ** 3) continue;
    const k = 0.15 + R() * R() * 0.85;
    const m = new THREE.Matrix4().compose(
      new THREE.Vector3(x, groundY(x, z) + k * 0.12, z),
      new THREE.Quaternion().setFromEuler(new THREE.Euler(R(), R() * 6, R())),
      new THREE.Vector3(k, k * (0.5 + R() * 0.3), k * (0.8 + R() * 0.4)),
    );
    out.rocks.push({ m, c: C('#9c947f').offsetHSL(0, -0.02, (R() - 0.5) * 0.1) });
  }

  // grass: tones follow the same noise as the terrain's dry and mossy patches; stubble in the fallow plots
  const g1 = C('#8e9a58');
  const g2 = C('#a9a364');
  const dry = C('#c4ad74');
  guard = 0;
  while (out.grass.length < 11000 && guard++ < 40000) {
    const [x, z, rr] = onIsland(0.97);
    const fallow = inside(stubble, x, z);
    if (!fallow && !inside(unused, x, z) && !free(x, z, 0.15)) continue;
    if (fallow && R() < 0.4) continue;
    if (rr / ISLAND.r > 0.93 && R() < 0.5) continue;
    const big = fbm(x * 0.09 + 5, z * 0.09 - 3, 3);
    const c = g1.clone().lerp(g2, R()).lerp(dry, fallow ? 0.85 : Math.max(0, Math.min(1, (big - 0.05) * 1.8)) * 0.8);
    const k = (fallow ? 0.7 : 0.85) + R() * 0.7;
    out.grass.push({ m: M(x, groundY(x, z) - 0.02, z, k, k * (0.8 + R() * 0.6), k), c });
  }

  // reeds round the pond's rim
  for (let i = 0; i < 150; i++) {
    const a = R() * Math.PI * 2;
    const r = POND.r + 0.05 + R() * 0.7;
    const x = POND.x + Math.cos(a) * r;
    const z = POND.z + Math.sin(a) * r;
    if (x < POND.x - POND.r * 0.6 && Math.abs(z - POND.z) < 0.9) continue; // keep the outlet open
    const k = 1.1 + R() * 0.8;
    out.reeds.push({ m: M(x, groundY(x, z) - 0.05, z, k * 0.8, k * 2.3, k * 0.8), c: C('#6f7d43').offsetHSL(0, 0, (R() - 0.5) * 0.08) });
  }

  // wildflowers in drifts
  const petals = ['#f1ead6', '#e0bf55', '#b8563d', '#9d88b5'].map(C);
  guard = 0;
  while (out.flowers.length < 1800 && guard++ < 30000) {
    const [x, z] = onIsland(0.95);
    if (noise2(x * 0.18 + 11, z * 0.18 - 7) < 0.25 || (!inside(unused, x, z) && !free(x, z, 0.2))) continue;
    const c = petals[Math.floor((noise2(x * 0.05, z * 0.05) * 0.5 + 0.5) * petals.length) % petals.length];
    const k = 0.8 + R() * 0.6;
    out.flowers.push({ m: M(x, groundY(x, z), z, k, k * (0.7 + R() * 0.6), k), c });
  }

  // split-rail fences along the main tracks
  const fenceAlong = (ax: number, az: number, bx: number, bz: number, side: number, from: number, to: number) => {
    const L = Math.hypot(bx - ax, bz - az);
    const dx = (bx - ax) / L;
    const dz = (bz - az) / L;
    let prev: THREE.Vector3 | null = null;
    for (let s = from; s <= L - to; s += 1.35) {
      const x = ax + dx * s - dz * side;
      const z = az + dz * s + dx * side;
      const y = groundY(x, z);
      const p = new THREE.Vector3(x, y, z);
      out.posts.push({ m: M(x, y - 0.05, z, 1, 0.9 + R() * 0.2, 1, Math.atan2(dx, dz) + (R() - 0.5) * 0.2), c: C('#7a6448') });
      if (prev) {
        const mid = prev.clone().add(p).multiplyScalar(0.5);
        const quat = new THREE.Quaternion().setFromUnitVectors(new THREE.Vector3(1, 0, 0), p.clone().sub(prev).normalize());
        for (const hgt of [0.25, 0.48])
          out.rails.push({ m: new THREE.Matrix4().compose(mid.clone().setY(mid.y + hgt), quat, new THREE.Vector3(prev.distanceTo(p), 1, 1)), c: C('#8a7352') });
      }
      prev = p;
    }
  };
  fenceAlong(0, 0.5, -2, 23, 1.1, 4.4, 8.5);
  fenceAlong(0, 0.5, -2, 23, -1.1, 4.4, 8.5);
  fenceAlong(0, 0.5, 0, -18, 1.1, 4.4, 6.5);
  return out;
}

/** Crop rows in the built fields, along the furrows, clear of stones, figures and paths. */
function placeCrops(m: SwarmModel, L: Layout): Item[] {
  const R = rng(43);
  const up = new THREE.Vector3(0, 1, 0);
  const crops: Item[] = [];
  const keepOut: [number, number, number][] = L.artifacts.map((a) => [a.x, a.z, 0.95]);
  for (const a of m.agents) {
    const [x, z] = L.agentXZ(a.id);
    keepOut.push([x, z, 1.05]);
  }
  const paths: [number, number, number, number][] = [];
  for (const a of L.artifacts)
    for (const pid of a.parents) {
      const p = L.artifacts.find((x) => x.id === pid);
      if (p) paths.push([p.x, p.z, a.x, a.z]);
    }
  for (const slot of readGround(L.ground).built) {
    const d = DISTRICTS[slot];
    const ux = d.x - SERVICES.board.x;
    const uz = d.z - SERVICES.board.z;
    const len = Math.hypot(ux, uz);
    const u = [ux / len, uz / len];
    const v = [-uz / len, ux / len];
    for (let k = -13; k <= 13; k += 2) {
      const across = (k + 0.5) * 0.55;
      for (let along = -d.r; along <= d.r; along += 0.42) {
        const x = d.x + u[0] * along + v[0] * across;
        const z = d.z + u[1] * along + v[1] * across;
        if (Math.hypot(x - d.x, z - d.z) > d.r - 0.55) continue;
        if (keepOut.some(([kx, kz, r]) => Math.hypot(x - kx, z - kz) < r)) continue;
        if (paths.some((p) => segDist(x, z, ...p) < 0.5)) continue;
        if (segDist(x, z, SERVICES.board.x, SERVICES.board.z, d.x, d.z) < 0.6 && Math.hypot(x - d.x, z - d.z) > d.r - 2.2) continue;
        const s = 0.8 + R() * 0.5;
        crops.push({ m: new THREE.Matrix4().compose(new THREE.Vector3(x, groundY(x, z), z), new THREE.Quaternion().setFromAxisAngle(up, R() * 6.283), new THREE.Vector3(s, s * (0.8 + R() * 0.5), s)), c: C('#5f8a3f').offsetHSL((R() - 0.5) * 0.02, 0, (R() - 0.5) * 0.06) });
      }
    }
  }
  return crops;
}

/** Replanted when something new stands in a field. */
function Crops({ geo, mat }: { geo: THREE.BufferGeometry; mat: THREE.Material }) {
  const { m, L } = useSwarm();
  const key = L.ground + JSON.stringify([L.artifacts.map((a) => [a.id, a.x, a.z, a.parents]), m.agents.map((a) => a.id)]);
  // eslint-disable-next-line react-hooks/exhaustive-deps -- key is all that placement depends on
  const items = useMemo(() => placeCrops(m, L), [key]);
  return <Instanced geo={geo} mat={mat} items={items} />;
}

export function Decor() {
  const { L } = useSwarm();
  const { geo, mats } = useMemo(() => {
    const std = (o: THREE.MeshStandardMaterialParameters) => new THREE.MeshStandardMaterial({ roughness: 0.95, metalness: 0, ...o });
    return {
      geo: geometries(),
      
      mats: {
        trunk: std({ roughness: 1 }),
        pine: windy(std({ flatShading: true }), 0.025, 0.8),
        leaf: windy(std({}), 0.03, 0.9),
        bush: windy(std({}), 0.04, 0.2),
        rock: std({ flatShading: true }),
        grass: windy(std({ vertexColors: true, side: THREE.DoubleSide }), 0.35, 0),
        reed: windy(std({ vertexColors: true, side: THREE.DoubleSide }), 0.22, 0),
        flower: windy(std({ roughness: 0.8 }), 0.3, 0),
        crop: windy(std({}), 0.15, 0),
        wood: std({ roughness: 1 }),
      },
    };
  }, []);
  const items = useMemo(() => placeAll(L.ground), [L.ground]);
  return (
    <group>
      <Instanced geo={geo.trunk} mat={mats.trunk} items={items.trunks} cast />
      <Instanced geo={geo.pine} mat={mats.pine} items={items.pines} cast />
      <Instanced geo={geo.broadleaf} mat={mats.leaf} items={items.leaves} cast />
      <Instanced geo={geo.bush} mat={mats.bush} items={items.bushes} cast />
      <Instanced geo={geo.rock} mat={mats.rock} items={items.rocks} cast />
      <Instanced geo={geo.tuft} mat={mats.grass} items={items.grass} />
      <Instanced geo={geo.tuft} mat={mats.reed} items={items.reeds} />
      <Instanced geo={geo.flower} mat={mats.flower} items={items.flowers} />
      <Crops geo={geo.crop} mat={mats.crop} />
      <Instanced geo={geo.post} mat={mats.wood} items={items.posts} cast />
      <Instanced geo={geo.rail} mat={mats.wood} items={items.rails} cast />
      <Lanterns />
    </group>
  );
}

/** Lanterns round the evidence plaza, lit warm. */
function Lanterns() {
  const s = SERVICES.board;
  const spots = useMemo(() => Array.from({ length: 6 }, (_, i) => ((i + 0.5) / 6) * Math.PI * 2), []);
  return (
    <group>
      {spots.map((a) => {
        const x = s.x + Math.cos(a) * (s.r + 0.3);
        const z = s.z + Math.sin(a) * (s.r + 0.3);
        return (
          <group key={a} position={[x, groundY(x, z), z]}>
            <mesh position={[0, 0.65, 0]} castShadow>
              <cylinderGeometry args={[0.035, 0.05, 1.3, 6]} />
              <meshStandardMaterial color="#3a362e" roughness={0.7} />
            </mesh>
            <mesh position={[0, 1.38, 0]}>
              <boxGeometry args={[0.16, 0.2, 0.16]} />
              <meshStandardMaterial color="#f3d79a" emissive="#f0b75a" emissiveIntensity={0.9} />
            </mesh>
            <mesh position={[0, 1.52, 0]}>
              <coneGeometry args={[0.14, 0.1, 4]} />
              <meshStandardMaterial color="#3a362e" />
            </mesh>
          </group>
        );
      })}
    </group>
  );
}
