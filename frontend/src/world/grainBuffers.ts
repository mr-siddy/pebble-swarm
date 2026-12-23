import * as THREE from 'three';
import type { SwarmSummary } from '../data/types';
import { demandY } from '../data/world';
import { rng } from '../lib/rng';
import { TOP } from './geometries';

/*
 * Grain buffers. A grain is one point that stands for `perGrain` sessions.
 *
 * Two levels of detail:
 *  - the network buffer covers every swarm at a fixed budget (about a million
 *    points), so one grain is roughly a thousand sessions;
 *  - the focus buffer is rebuilt for one swarm when the camera comes close,
 *    with its own budget, so a small swarm resolves to one grain per session.
 * Sealed and owner-only swarms get a ring of plain grains outside the wall:
 * the platform knows how many sessions they run, not what any of them is doing.
 */

export const NETWORK_BUDGET = typeof navigator !== 'undefined' && /Mobi|Android/i.test(navigator.userAgent) ? 300_000 : 1_000_000;
export const FOCUS_BUDGET = 250_000;

export interface GrainBuffer {
  geometry: THREE.BufferGeometry;
  count: number;
  perGrain: number;
}

function cls(s: SwarmSummary): number {
  if (s.mine) return 0;
  return s.policy === 'sealed' || s.policy === 'owner' ? 2 : 1;
}

function hidden(s: SwarmSummary) {
  return s.policy === 'sealed' || s.policy === 'owner';
}

/** Where on a landform grains may stand, as an annulus in units of radius. */
function annulus(s: SwarmSummary): [number, number] {
  if (hidden(s)) return [1.14, 1.42];
  if (s.theme === 'summit') return [0.62, 0.95];
  if (s.theme === 'village') return [0.32, 0.92];
  return [0, 0.93];
}

function fill(
  swarms: SwarmSummary[],
  counts: number[],
  total: number,
  seed: number,
  clustered: boolean,
): THREE.BufferGeometry {
  const pos = new Float32Array(total * 3);
  const info = new Float32Array(total * 4);
  const lift = new Float32Array(total * 2);
  const R = rng(seed);
  let k = 0;
  swarms.forEach((s, si) => {
    const n = counts[si];
    if (!n) return;
    const [a0, a1] = annulus(s);
    const pA = s.active / s.sessions;
    const pF = s.fenced / s.sessions;
    const c = cls(s);
    const onTop = !hidden(s);
    // communities: a handful of clusters, so a close-up reads as groups at work, not noise
    const nc = clustered && onTop ? Math.min(14, 2 + Math.floor(Math.log2(1 + s.sessions) / 2)) : 0;
    const centres: [number, number, number][] = [];
    for (let i = 0; i < nc; i++) {
      const a = (i / nc) * 6.283 + R() * 0.6;
      const q = a0 + (a1 - a0) * (0.3 + R() * 0.55);
      centres.push([Math.cos(a) * q, Math.sin(a) * q, 0.12 + R() * 0.16]);
    }
    for (let i = 0; i < n; i++, k++) {
      let x: number, z: number;
      if (nc) {
        const ce = centres[i % nc];
        const g = Math.sqrt(-2 * Math.log(1 - R() * 0.999)) * ce[2] * 0.5;
        const t = R() * 6.283;
        x = ce[0] + Math.cos(t) * g;
        z = ce[1] + Math.sin(t) * g;
        const L = Math.hypot(x, z);
        if (L > a1) {
          x *= a1 / L;
          z *= a1 / L;
        }
      } else {
        const t = R() * 6.283;
        const q = Math.sqrt(a0 * a0 + R() * (a1 * a1 - a0 * a0));
        x = Math.cos(t) * q;
        z = Math.sin(t) * q;
      }
      const wx = s.x + x * s.r;
      const wz = s.z + z * s.r;
      pos[k * 3] = wx;
      pos[k * 3 + 1] = demandY(wx, wz) + 0.012;
      pos[k * 3 + 2] = wz;
      const u = R();
      info[k * 4] = u < pF ? 2 : u < pF + pA ? 1 : 0;
      info[k * 4 + 1] = c;
      info[k * 4 + 2] = R();
      info[k * 4 + 3] = s.index;
      lift[k * 2] = onTop ? s.r * TOP : 0;
      lift[k * 2 + 1] = onTop ? s.pressure : 0;
    }
  });
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  g.setAttribute('aInfo', new THREE.BufferAttribute(info, 4));
  g.setAttribute('aLift', new THREE.BufferAttribute(lift, 2));
  g.boundingSphere = new THREE.Sphere(new THREE.Vector3(0, 0, -26), 60);
  return g;
}

export function networkGrains(swarms: SwarmSummary[], totalSessions: number): GrainBuffer {
  const perGrain = totalSessions / NETWORK_BUDGET;
  // every swarm keeps at least one grain so the smallest is still findable
  const counts = swarms.map((s) => Math.max(1, Math.round(s.sessions / perGrain)));
  const total = counts.reduce((a, b) => a + b, 0);
  return { geometry: fill(swarms, counts, total, 99, false), count: total, perGrain };
}

export function focusGrains(s: SwarmSummary): GrainBuffer {
  const perGrain = Math.max(1, Math.ceil(s.sessions / FOCUS_BUDGET));
  const n = Math.max(1, Math.round(s.sessions / perGrain));
  return { geometry: fill([s], [n], n, 7 + s.index, true), count: n, perGrain };
}
