import { getNetwork } from '../data/source';
import type { Policy, Pool, SwarmSummary } from '../data/types';
import { rng } from '../lib/rng';

/*
 * The network as three stacked strata, like layers of earth seen in a cutting.
 *
 *   demand    top stratum. One cube per swarm, packed in rows and up to three deep,
 *             in four bands by trust policy. The largest swarms make the surface;
 *             smaller ones lie beneath, like sediment.
 *   control   middle ledge. The scheduler's 32 shards, the grader bank (one cube
 *             per ten graders) and the pile of finalists waiting to be graded.
 *   supply    bedrock. One cube per rack of 250 machines, four deep, in pool bands.
 *
 * Each stratum is a gently curved manifold; cubes ride its surface. Nothing about
 * a swarm is shown until you open its cube, and other tenants are never named.
 */

export const U = 1; // cube pitch

export interface Cube {
  x: number;
  y: number;
  z: number;
  level: number;
}

export interface SwarmCube extends Cube {
  s: SwarmSummary;
}

export interface RackCube extends Cube {
  pool: Pool;
  util: number;
  rack: number;
}

export interface Band<K> {
  key: K;
  x0: number;
  x1: number;
  count: number;
}

export const LAYER = {
  demand: { y: 17, zc: -64, rows: 56, levels: 2, curve: [0.0018, 0.0026] as const },
  control: { y: 5, zc: -21, rows: 20, levels: 1, curve: [0.0014, 0] as const },
  supply: { y: -8, zc: 28, rows: 60, levels: 3, curve: [0.0016, 0.0022] as const },
};
export type LayerKey = keyof typeof LAYER;

/** Height of a stratum's top surface. */
export function surface(layer: LayerKey, x: number, z: number) {
  const L = LAYER[layer];
  return L.y - L.curve[0] * x * x - L.curve[1] * (z - L.zc) ** 2;
}

export const z0 = (layer: LayerKey) => LAYER[layer].zc - (LAYER[layer].rows * U) / 2;
export const z1 = (layer: LayerKey) => LAYER[layer].zc + (LAYER[layer].rows * U) / 2;

export const MACHINES_PER_RACK = 250;
export const GRADERS_PER_CUBE = 10;
export const QUEUE = 1412;
const GAP = 2;

function build() {
  const net = getNetwork();
  const R = rng(31);

  /* ---- demand ---- */
  const D = LAYER.demand;
  const per = D.rows * D.levels;
  const order: Policy[] = ['public', 'managed', 'sealed', 'owner'];
  const groups = order.map((p) => net.swarms.filter((s) => s.policy === p));
  const widths = groups.map((g) => Math.ceil(g.length / per));
  const totalW = widths.reduce((a, b) => a + b, 0) + GAP * (order.length - 1);
  let x = -totalW / 2;
  const policyBands: Band<Policy>[] = [];
  const swarms: SwarmCube[] = [];
  order.forEach((p, k) => {
    const cols = widths[k];
    const band: Band<Policy> = { key: p, x0: x, x1: x + cols, count: groups[k].length };
    policyBands.push(band);
    // slots: top level first, each level shuffled so sizes do not form a gradient
    const levels: { c: number; r: number; l: number }[][] = [];
    for (let l = 0; l < D.levels; l++) {
      const lv: { c: number; r: number; l: number }[] = [];
      for (let c = 0; c < cols; c++) for (let r = 0; r < D.rows; r++) lv.push({ c, r, l });
      for (let i = lv.length - 1; i > 0; i--) {
        const j = Math.floor(R() * (i + 1));
        [lv[i], lv[j]] = [lv[j], lv[i]];
      }
      levels.push(lv);
    }
    const mine = groups[k].filter((s) => s.mine);
    const rest = groups[k].filter((s) => !s.mine).sort((a, b) => b.sessions - a.sessions);
    // your swarms take the front row of the surface, near the middle of their band
    const top = levels[0];
    const reserved = mine.map((_, i) => {
      const c = Math.floor(cols * 0.3) + i * 2 - mine.length + 1;
      const idx = top.findIndex((s) => s.c === c && s.r === D.rows - 1);
      return top.splice(idx, 1)[0];
    });
    const slots = [...reserved, ...levels.flat()];
    [...mine, ...rest].forEach((s, i) => {
      const sl = slots[i];
      const cx = band.x0 + sl.c + 0.5;
      const cz = z0('demand') + sl.r + 0.5;
      swarms.push({ s, x: cx, z: cz, y: surface('demand', cx, cz) - 0.5 - sl.l, level: sl.l });
    });
    x += cols + GAP;
  });

  /* ---- supply ---- */
  const S = LAYER.supply;
  const pools = net.pools;
  const sPer = S.rows * S.levels;
  const rackCounts = pools.map((p) => Math.round(p.machines / MACHINES_PER_RACK));
  const sWidths = rackCounts.map((n) => Math.ceil(n / sPer));
  const sTotal = sWidths.reduce((a, b) => a + b, 0) + GAP * (pools.length - 1);
  x = -sTotal / 2;
  const poolBands: Band<Pool>[] = [];
  const racks: RackCube[] = [];
  pools.forEach((p, k) => {
    const cols = sWidths[k];
    poolBands.push({ key: p.pool, x0: x, x1: x + cols, count: p.machines });
    const meanUtil = p.slotsBusy / p.slotsTotal;
    let n = 0;
    for (let l = 0; l < S.levels && n < rackCounts[k]; l++)
      for (let c = 0; c < cols && n < rackCounts[k]; c++)
        for (let r = 0; r < S.rows && n < rackCounts[k]; r++) {
          const cx = x + c + 0.5;
          const cz = z0('supply') + r + 0.5;
          const util = Math.max(0, Math.min(1, meanUtil + (R() - 0.5) * 0.5));
          racks.push({ pool: p.pool, util, rack: n, x: cx, z: cz, y: surface('supply', cx, cz) - 0.5 - l, level: l });
          n++;
        }
    x += cols + GAP;
  });

  /* ---- control ---- */
  const C = LAYER.control;
  const cw = Math.max(totalW, sTotal) * 0.94;
  const base: Cube[] = [];
  for (let c = 0; c < Math.round(cw); c++)
    for (let r = 0; r < C.rows; r++) {
      const cx = -cw / 2 + c + 0.5;
      const cz = z0('control') + r + 0.5;
      base.push({ x: cx, z: cz, y: surface('control', cx, cz) - 0.5, level: 0 });
    }
  const graders: Cube[] = [];
  const gCols = Math.ceil(net.control.graders / GRADERS_PER_CUBE / 12);
  const gx0 = -cw / 2 + 22;
  for (let i = 0; i < net.control.graders / GRADERS_PER_CUBE; i++) {
    const c = Math.floor(i / 12);
    const r = i % 12;
    const cx = gx0 + c + 0.5;
    const cz = z0('control') + 6 + r + 0.5;
    graders.push({ x: cx, z: cz, y: surface('control', cx, cz) + 0.5, level: -1 });
  }
  const shards: Cube[] = [];
  for (let i = 0; i < net.control.schedulerShards; i++) {
    const c = i % 8;
    const l = Math.floor(i / 16);
    const r = Math.floor(i / 8) % 2;
    const cx = -cw / 2 + 3 + c * 2 + 1;
    const cz = z0('control') + 8 + r * 3 + 1;
    shards.push({ x: cx, z: cz, y: surface('control', cx, cz) + 1 + l * 2, level: -1 - l });
  }
  // the grading queue: finalists piled three high in the lane in front of the graders
  const queue: Cube[] = [];
  for (let i = 0; i < QUEUE; i++) {
    const l = i % 3;
    const r = Math.floor(i / 3) % 8;
    const c = Math.floor(i / 24);
    const cx = gx0 + c * 0.5 + 0.25;
    const cz = z0('control') + 1 + r * 0.5 + 0.25;
    queue.push({ x: cx, z: cz, y: surface('control', cx, cz) + 0.25 + l * 0.5, level: -1 });
  }
  const graderBank = { x0: gx0, x1: gx0 + gCols, zc: z0('control') + 12 };
  const queueEnd = gx0 + Math.ceil(QUEUE / 24) * 0.5;
  const scheduler = { x: -cw / 2 + 11, z: z0('control') + 10 };

  return { net, swarms, racks, policyBands, poolBands, base, graders, shards, queue, graderBank, queueEnd, scheduler, width: Math.max(totalW, sTotal), controlWidth: cw };
}

let cached: ReturnType<typeof build> | null = null;
export const strata = () => (cached ??= build());

/** Ground for the camera: the top of whichever stratum is under a point. */
export function groundAt(x: number, z: number): number {
  const w = strata().width / 2 + 2;
  if (Math.abs(x) > w) return -14;
  for (const k of ['demand', 'control', 'supply'] as LayerKey[]) if (z >= z0(k) && z <= z1(k)) return surface(k, x, z) + (k === 'control' ? 1 : 0);
  return -14;
}

export const swarmCubeOf = (index: number) => strata().swarms.find((c) => c.s.index === index) ?? null;
