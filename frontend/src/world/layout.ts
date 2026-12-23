import type { Network } from '../data/network';
import type { Pool } from '../data/types';
import { LEDGE, POOL_BANDS, SUPPLY, ledgeY, supplyY } from '../data/world';
import { rng } from '../lib/rng';

/*
 * Positions for things on the control ledge and the supply plain. Shared by
 * the meshes, the lease flows and picking, so they are computed once.
 */

export interface Rack {
  i: number;
  pool: Pool;
  x: number;
  z: number;
  w: number;
  d: number;
  h: number;
  y: number;
  machines: number;
  util: number;
  mine: boolean;
}

export interface Pillar {
  x: number;
  z: number;
  y: number;
}

export interface Layout {
  racks: Rack[];
  racksByPool: Record<Pool, Rack[]>;
  graders: Pillar[];
  graderX: [number, number];
  shards: Pillar[];
  schedulerX: [number, number];
  queue: Pillar[];
  queueX: [number, number];
}

const POOL_STYLE: Record<Pool, { pitch: number; w: number; jitter: number; hMin: number; hMax: number }> = {
  community: { pitch: 0.78, w: 0.36, jitter: 0.22, hMin: 0.12, hMax: 0.42 }, // mixed home hardware, loose
  managed: { pitch: 0.7, w: 0.5, jitter: 0, hMin: 0.55, hMax: 1.0 }, // datacentre rows
  tee: { pitch: 0.8, w: 0.5, jitter: 0, hMin: 0.4, hMax: 0.7 }, // attested hosts with a cap
  customer: { pitch: 0.95, w: 0.66, jitter: 0.05, hMin: 0.2, hMax: 0.5 }, // customer compounds
};

let cached: Layout | null = null;

export function getLayout(net: Network): Layout {
  if (cached) return cached;
  const R = rng(11);
  const racks: Rack[] = [];
  const racksByPool = { community: [], managed: [], tee: [], customer: [] } as Record<Pool, Rack[]>;
  for (const b of POOL_BANDS) {
    const st = POOL_STYLE[b.key];
    const pool = net.pools.find((p) => p.pool === b.key)!;
    const cells: [number, number][] = [];
    for (let x = b.x0 + st.pitch * 0.7; x < b.x1 - st.pitch * 0.4; x += st.pitch)
      for (let z = SUPPLY.z0 + 0.9; z < SUPPLY.z1 - 0.6; z += st.pitch) {
        // aisles every 6 rows in managed and attested pools
        if (b.key !== 'community' && Math.round((z - SUPPLY.z0) / st.pitch) % 7 === 6) continue;
        // community machines thin out with distance from the front, like a real long tail
        if (b.key === 'community' && R() < 0.18) continue;
        cells.push([x, z]);
      }
    const per = pool.machines / cells.length;
    const util0 = pool.slotsBusy / pool.slotsTotal;
    cells.forEach(([x, z], k) => {
      const jx = (R() - 0.5) * st.jitter;
      const jz = (R() - 0.5) * st.jitter;
      const w = st.w * (b.key === 'community' ? 0.7 + R() * 0.6 : 1);
      const util = Math.min(1, Math.max(0.05, util0 + (R() - 0.5) * 0.5));
      const h = st.hMin + (st.hMax - st.hMin) * util;
      const rack: Rack = {
        i: racks.length,
        pool: b.key,
        x: x + jx,
        z: z + jz,
        w,
        d: w,
        h,
        y: supplyY(x + jx, z + jz),
        machines: Math.round(per),
        util,
        mine: b.key === 'community' && (k === 41 || k === 97 || k === 160),
      };
      racks.push(rack);
      racksByPool[b.key].push(rack);
    });
  }

  // Control ledge: scheduler shards on the left, the grader bank on the right, the grading queue in front of it.
  const shards: Pillar[] = [];
  const schedulerX: [number, number] = [-36, -12];
  for (let i = 0; i < net.control.schedulerShards; i++) {
    const x = schedulerX[0] + (i % 16) * 1.5 + 0.6;
    const z = i < 16 ? 0.2 : 2.0;
    shards.push({ x, z, y: ledgeY(x) });
  }
  const graders: Pillar[] = [];
  const graderX: [number, number] = [-4, 36];
  const perPillar = 10;
  const pillars = Math.round(net.control.graders / perPillar);
  const rows = 4;
  const cols = Math.ceil(pillars / rows);
  for (let i = 0; i < pillars; i++) {
    const c = i % cols;
    const r = Math.floor(i / cols);
    const x = graderX[0] + ((graderX[1] - graderX[0]) * (c + 0.5)) / cols;
    const z = 1.4 + r * 0.6;
    graders.push({ x, z, y: ledgeY(x) });
  }
  // every frozen finalist waiting for a grader, as one token, in a serpentine line
  const queue: Pillar[] = [];
  const queueX: [number, number] = [0, 32];
  const perRow = 128;
  for (let i = 0; i < net.control.gradingQueue; i++) {
    const row = Math.floor(i / perRow);
    let c = i % perRow;
    if (row % 2) c = perRow - 1 - c;
    const x = queueX[1] - ((queueX[1] - queueX[0]) * c) / perRow;
    const z = 0.6 - row * 0.2;
    queue.push({ x, z: Math.max(LEDGE.z0 + 0.2, z), y: ledgeY(x) });
  }

  cached = { racks, racksByPool, graders, graderX, shards, schedulerX, queue, queueX };
  return cached;
}

export const GRADERS_PER_PILLAR = 10;
