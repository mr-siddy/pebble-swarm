import { useFrame, useThree } from '@react-three/fiber';
import { useMemo } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import type { Policy, SwarmSummary } from '../data/types';
import { ELIGIBLE, demandY } from '../data/world';
import { rng } from '../lib/rng';
import { useStore } from '../state/store';
import { TOP } from './geometries';
import { LENS_CODE } from './Grains';
import { getLayout, type Pillar, type Rack } from './layout';
import { arcMaterial, PALETTE, pulseMaterial } from './materials';

/*
 * Lease arcs. There are tens of millions of live leases, so the arcs are a
 * sample: the busiest swarms, every swarm of yours, and the swarms your own
 * machines serve. Each arc carries pulses that move in the vertex shader.
 */

const SEG = 14;
const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
const POLICY_COLOR: Record<Policy, THREE.Color> = {
  public: PALETTE.public,
  managed: PALETTE.managed,
  sealed: PALETTE.sealed,
  owner: PALETTE.owner,
};

interface Arc {
  p0: THREE.Vector3;
  p1: THREE.Vector3;
  p2: THREE.Vector3;
  color: THREE.Color;
  cls: number; // 0 yours, 1 other tenants, 2 served by your machines, 3 grading
  swarm: number;
  pulses: number;
}

export function Flows({ net }: { net: Network }) {
  const lens = useStore((s) => s.lens);
  const sel = useStore((s) => s.sel);
  const size = useThree((s) => s.size);
  const L = getLayout(net);

  const { lines, pulses, arcMat, pulseMat } = useMemo(() => {
    const R = rng(5);
    const arcs: Arc[] = [];
    const top = (s: SwarmSummary) => new THREE.Vector3(s.x, demandY(s.x, s.z) + s.r * TOP + 0.02, s.z);
    const rackTop = (r: Rack) => new THREE.Vector3(r.x, r.y + r.h, r.z);
    const pillarTop = (p: Pillar) => new THREE.Vector3(p.x, p.y + 0.9, p.z);
    const arc = (s: SwarmSummary, end: THREE.Vector3, cls: number, pulses: number) => {
      const p0 = top(s);
      const span = p0.distanceTo(end);
      const p1 = p0.clone().add(end).multiplyScalar(0.5);
      p1.y = Math.max(p0.y, end.y) + 2.5 + span * 0.12;
      const color = cls === 3 ? PALETTE.ink.clone() : POLICY_COLOR[s.policy].clone().multiplyScalar(0.62);
      arcs.push({ p0, p1, p2: end, color, cls, swarm: s.index, pulses });
    };
    const pickRack = (s: SwarmSummary) => {
      const pools = ELIGIBLE[s.policy];
      const pool = pools[R() < 0.62 || pools.length === 1 ? 0 : 1];
      const list = L.racksByPool[pool];
      return list[Math.floor(R() * list.length)];
    };

    // your swarms: a few arcs each, so you can trace where your work runs
    for (const s of net.swarms.filter((s) => s.mine)) {
      const n = s.detail?.name === 'parser-opt-v1' ? 3 : Math.min(9, 2 + Math.round(Math.log10(s.sessions + 1) * 2));
      for (let i = 0; i < n; i++) arc(s, rackTop(pickRack(s)), 0, 3);
      if (s.detail?.name === 'parser-opt-v1') arc(s, pillarTop(L.graders[22]), 3, 2);
    }
    // the busiest other swarms
    const busiest = net.swarms.filter((s) => !s.mine).sort((a, b) => b.active - a.active).slice(0, 520);
    for (const s of busiest) {
      const n = 1 + Math.min(3, Math.floor(Math.log10(s.active + 1) / 2));
      for (let i = 0; i < n; i++) arc(s, rackTop(pickRack(s)), 1, 1 + Math.floor(R() * 3));
    }
    // a slice of swarms waiting on graders
    busiest.slice(0, 60).forEach((s, i) => arc(s, pillarTop(L.graders[(i * 7) % L.graders.length]), 3, 1));
    // public swarms your machines serve
    const mineRacks = L.racks.filter((r) => r.mine);
    const pub = busiest.filter((s) => s.policy === 'public');
    mineRacks.forEach((r, k) => {
      for (let i = 0; i < 4; i++) arc(pub[(k * 13 + i * 5) % pub.length], rackTop(r), 2, 3);
    });

    // line geometry
    const pos = new Float32Array(arcs.length * SEG * 2 * 3);
    const col = new Float32Array(arcs.length * SEG * 2 * 3);
    const meta = new Float32Array(arcs.length * SEG * 2 * 2);
    const bez = (a: Arc, u: number, out: THREE.Vector3) => {
      const v = 1 - u;
      return out
        .copy(a.p0)
        .multiplyScalar(v * v)
        .addScaledVector(a.p1, 2 * v * u)
        .addScaledVector(a.p2, u * u);
    };
    const A = new THREE.Vector3();
    const B = new THREE.Vector3();
    let k = 0;
    for (const a of arcs)
      for (let i = 0; i < SEG; i++) {
        bez(a, i / SEG, A);
        bez(a, (i + 1) / SEG, B);
        for (const p of [A, B]) {
          pos.set([p.x, p.y, p.z], k * 3);
          col.set([a.color.r, a.color.g, a.color.b], k * 3);
          meta.set([a.cls, a.swarm], k * 2);
          k++;
        }
      }
    const lg = new THREE.BufferGeometry();
    lg.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    lg.setAttribute('aColor', new THREE.BufferAttribute(col, 3));
    lg.setAttribute('aMeta', new THREE.BufferAttribute(meta, 2));

    // pulses
    const np = arcs.reduce((n, a) => n + a.pulses, 0);
    const p0 = new Float32Array(np * 3);
    const p1 = new Float32Array(np * 3);
    const p2 = new Float32Array(np * 3);
    const ph = new Float32Array(np * 4);
    let j = 0;
    for (const a of arcs)
      for (let i = 0; i < a.pulses; i++, j++) {
        p0.set([a.p0.x, a.p0.y, a.p0.z], j * 3);
        p1.set([a.p1.x, a.p1.y, a.p1.z], j * 3);
        p2.set([a.p2.x, a.p2.y, a.p2.z], j * 3);
        // requests go down to the machine; grading submissions too
        ph.set([R(), 0.12 + R() * 0.14, a.cls, a.swarm], j * 4);
      }
    const pg = new THREE.BufferGeometry();
    pg.setAttribute('position', new THREE.BufferAttribute(new Float32Array(np * 3), 3));
    pg.setAttribute('aP0', new THREE.BufferAttribute(p0, 3));
    pg.setAttribute('aP1', new THREE.BufferAttribute(p1, 3));
    pg.setAttribute('aP2', new THREE.BufferAttribute(p2, 3));
    pg.setAttribute('aPh', new THREE.BufferAttribute(ph, 4));
    return { lines: lg, pulses: pg, arcMat: arcMaterial(), pulseMat: pulseMaterial() };
  }, [net, L]);

  useFrame(({ clock, camera }) => {
    const cam = camera as THREE.PerspectiveCamera;
    const px = size.height / (2 * Math.tan(THREE.MathUtils.degToRad(cam.fov) / 2));
    const selIdx = sel?.kind === 'swarm' ? sel.index : -1;
    arcMat.uniforms.uLens.value = LENS_CODE[lens];
    arcMat.uniforms.uSel.value = selIdx;
    pulseMat.uniforms.uLens.value = LENS_CODE[lens];
    pulseMat.uniforms.uSel.value = selIdx;
    pulseMat.uniforms.uTime.value = clock.elapsedTime;
    pulseMat.uniforms.uPx.value = px;
    pulseMat.uniforms.uMotion.value = reduceMotion ? 0 : 1;
  });

  return (
    <group>
      <lineSegments geometry={lines} material={arcMat} frustumCulled={false} renderOrder={2} />
      <points geometry={pulses} material={pulseMat} frustumCulled={false} renderOrder={3} />
    </group>
  );
}
