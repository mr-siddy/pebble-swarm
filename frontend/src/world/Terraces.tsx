import { useMemo } from 'react';
import * as THREE from 'three';
import { DEMAND, LEDGE, POLICY_BANDS, POOL_BANDS, SUPPLY, demandY, ledgeY, supplyY } from '../data/world';
import { litMaterial, PALETTE } from './materials';

interface TerraceSpec {
  z0: number;
  z1: number;
  yb: number;
  yFn: (x: number, z: number) => number;
  side: string;
  bands: { x0: number; x1: number; color: THREE.Color }[];
}

const STEP = 1;

function buildTerrace(o: TerraceSpec) {
  const pos: number[] = [];
  const col: number[] = [];
  const lines: number[] = [];
  const push = (x: number, z: number, c: THREE.Color) => {
    pos.push(x, o.yFn(x, z), z);
    col.push(c.r, c.g, c.b);
  };
  for (const b of o.bands) {
    const nx = Math.max(2, Math.ceil((b.x1 - b.x0) / STEP));
    const nz = Math.ceil((o.z1 - o.z0) / STEP);
    const X = (i: number) => b.x0 + ((b.x1 - b.x0) * i) / nx;
    const Z = (j: number) => o.z0 + ((o.z1 - o.z0) * j) / nz;
    for (let j = 0; j < nz; j++)
      for (let i = 0; i < nx; i++) {
        const quad: [number, number][] = [
          [X(i), Z(j)], [X(i), Z(j + 1)], [X(i + 1), Z(j)],
          [X(i + 1), Z(j)], [X(i), Z(j + 1)], [X(i + 1), Z(j + 1)],
        ];
        for (const [x, z] of quad) push(x, z, b.color);
      }
    // hairline survey grid every 4 units: scale without clutter
    for (let j = 0; j <= nz; j += 4)
      for (let i = 0; i < nx; i++) lines.push(X(i), o.yFn(X(i), Z(j)) + 0.01, Z(j), X(i + 1), o.yFn(X(i + 1), Z(j)) + 0.01, Z(j));
    for (let i = 0; i <= nx; i += 4)
      for (let j = 0; j < nz; j++) lines.push(X(i), o.yFn(X(i), Z(j)) + 0.01, Z(j), X(i), o.yFn(X(i), Z(j + 1)) + 0.01, Z(j + 1));
  }
  // skirt around the edge so each terrace reads as a solid slab
  const X0 = o.bands[0].x0;
  const X1 = o.bands[o.bands.length - 1].x1;
  const per: [number, number][] = [];
  const n = 80;
  const m = 30;
  for (let i = 0; i <= n; i++) per.push([X0 + ((X1 - X0) * i) / n, o.z1]);
  for (let j = 1; j <= m; j++) per.push([X1, o.z1 - ((o.z1 - o.z0) * j) / m]);
  for (let i = 1; i <= n; i++) per.push([X1 - ((X1 - X0) * i) / n, o.z0]);
  for (let j = 1; j <= m; j++) per.push([X0, o.z0 + ((o.z1 - o.z0) * j) / m]);
  const side = new THREE.Color(o.side);
  for (let i = 0; i < per.length - 1; i++) {
    const [ax, az] = per[i];
    const [bx, bz] = per[i + 1];
    const tri = [
      [ax, o.yFn(ax, az), az], [ax, o.yb, az], [bx, o.yFn(bx, bz), bz],
      [bx, o.yFn(bx, bz), bz], [ax, o.yb, az], [bx, o.yb, bz],
    ];
    for (const p of tri) {
      pos.push(...p);
      col.push(side.r, side.g, side.b);
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('aCol', new THREE.Float32BufferAttribute(col, 3));
  g.setAttribute('aPlinth', new THREE.Float32BufferAttribute(new Float32Array(pos.length / 3), 1));
  g.computeVertexNormals();
  const lg = new THREE.BufferGeometry();
  lg.setAttribute('position', new THREE.Float32BufferAttribute(lines, 3));
  return { g, lg };
}

export function Terraces() {
  const { meshes, mat, lineMat } = useMemo(() => {
    const tint = (c: THREE.Color, k = 0.68) => c.clone().lerp(PALETTE.sand, k);
    const policyColor = { public: PALETTE.public, managed: PALETTE.managed, sealed: PALETTE.sealed, owner: PALETTE.owner };
    const poolTint = { community: '#c9d3ac', managed: '#b9d0cc', tee: '#cdb8a6', customer: '#e2cf9c' };
    const specs: TerraceSpec[] = [
      { z0: DEMAND.z0, z1: DEMAND.z1, yb: DEMAND.yb, yFn: demandY, side: '#9a8866',
        bands: POLICY_BANDS.map((b) => ({ x0: b.x0, x1: b.x1, color: tint(policyColor[b.key]) })) },
      { z0: LEDGE.z0, z1: LEDGE.z1, yb: LEDGE.yb, yFn: (x) => ledgeY(x), side: '#857a66',
        bands: [{ x0: LEDGE.x0, x1: LEDGE.x1, color: new THREE.Color('#d6cfbf') }] },
      { z0: SUPPLY.z0, z1: SUPPLY.z1, yb: SUPPLY.yb, yFn: supplyY, side: '#8a7352',
        bands: POOL_BANDS.map((b) => ({ x0: b.x0, x1: b.x1, color: new THREE.Color(poolTint[b.key]) })) },
    ];
    return {
      meshes: specs.map(buildTerrace),
      mat: litMaterial(false),
      lineMat: new THREE.LineBasicMaterial({ color: PALETTE.ink, transparent: true, opacity: 0.09 }),
    };
  }, []);
  return (
    <group>
      {meshes.map((m, i) => (
        <group key={i}>
          <mesh geometry={m.g} material={mat} />
          <lineSegments geometry={m.lg} material={lineMat} />
        </group>
      ))}
    </group>
  );
}
