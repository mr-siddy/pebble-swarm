import { rng } from '../lib/rng';
import type {
  ControlSummary,
  Flow,
  NetworkTotals,
  Policy,
  PoolSummary,
  SwarmSummary,
  Theme,
} from './types';
import { DEMAND, ELIGIBLE, POLICY_BANDS, POOL_BANDS } from './world';

/*
 * Synthetic network snapshot at billion-session scale.
 *
 * The control service will eventually serve this as a coarse, read-only
 * aggregate: per-swarm counts and positions, no names or goals for other
 * tenants. Until then it is generated deterministically from a seed so the
 * picture is stable across reloads and screenshots.
 */

export interface Network {
  swarms: SwarmSummary[];
  pools: PoolSummary[];
  control: ControlSummary;
  totals: NetworkTotals;
  flows: Flow[];
  /** Spatial hash over the demand plateau for picking. */
  grid: SpatialGrid;
}

const SWARM_COUNT = 8000;
const TARGET_SESSIONS = 1.07e9;

const POLICY_SHARE: [Policy, number][] = [
  ['public', 0.52],
  ['managed', 0.3],
  ['sealed', 0.12],
  ['owner', 0.06],
];

const OPEN_THEMES: [Theme, number][] = [
  ['grove', 0.34],
  ['fields', 0.3],
  ['village', 0.22],
  ['summit', 0.14],
];

function pick<T>(table: [T, number][], u: number): T {
  let acc = 0;
  for (const [v, w] of table) {
    acc += w;
    if (u < acc) return v;
  }
  return table[table.length - 1][0];
}

/** Radius grows with log size for small swarms and with sqrt for giants, so grain density stays readable. */
export function swarmRadius(sessions: number): number {
  const byLog = 0.05 + 0.042 * Math.log10(Math.max(1, sessions));
  const byArea = Math.sqrt(sessions / 1.6e7) * 0.9;
  return Math.max(byLog, byArea);
}

/** The viewer's own swarms. parser-opt-v1 matches the detailed sample swarm in sample.ts. */
const MINE: Omit<SwarmSummary, 'index' | 'r' | 'mine'>[] = [
  {
    id: 's1',
    policy: 'public',
    theme: 'grove',
    sessions: 7,
    active: 1,
    fenced: 1,
    pressure: 0.75,
    x: -9,
    z: -14,
    detail: {
      name: 'parser-opt-v1',
      goal: 'Cut median parser runtime by at least 20%, memory within 5% of baseline.',
      state: 'grading',
      spentMicros: 0, // filled from the job's own attempts at load time
      heldMicros: 0,
      capMicros: 25_000_000,
      gradingReserveMicros: 4_000_000,
      deadlineMin: 60,
      elapsedMin: 41,
      strategy: 'Adaptive swarm',
      opens: true,
    },
  },
  {
    id: 'm1',
    policy: 'managed',
    theme: 'fields',
    sessions: 2400,
    active: 310,
    fenced: 4,
    pressure: 0.3,
    x: 6,
    z: -13,
    detail: {
      name: 'recon-q3',
      goal: 'Reconcile Q3 ledger totals against source records and return exceptions.',
      state: 'open',
      spentMicros: 42_180_000,
      heldMicros: 3_400_000,
      capMicros: 80_000_000,
      gradingReserveMicros: 6_000_000,
      deadlineMin: 240,
      elapsedMin: 96,
      strategy: 'Independent trials',
      opens: false,
    },
  },
  {
    id: 'e1',
    policy: 'sealed',
    theme: 'dome',
    sessions: 30,
    active: 8,
    fenced: 0,
    pressure: 0.4,
    x: 26,
    z: -12,
    detail: {
      name: 'sealed-7c1e',
      goal: 'Objective is encrypted. It decrypts only in your client.',
      state: 'open',
      spentMicros: 55_020_000,
      heldMicros: 1_200_000,
      capMicros: 120_000_000,
      gradingReserveMicros: 10_000_000,
      deadlineMin: 180,
      elapsedMin: 51,
      strategy: 'Sequential investigation',
      opens: false,
    },
  },
];

export class SpatialGrid {
  readonly cell = 2;
  private map = new Map<number, number[]>();
  constructor(private swarms: SwarmSummary[]) {}
  private key(ix: number, iz: number) {
    return (ix + 1000) * 4096 + (iz + 1000);
  }
  add(s: SwarmSummary) {
    const c = this.cell;
    for (let ix = Math.floor((s.x - s.r) / c); ix <= Math.floor((s.x + s.r) / c); ix++)
      for (let iz = Math.floor((s.z - s.r) / c); iz <= Math.floor((s.z + s.r) / c); iz++) {
        const k = this.key(ix, iz);
        const list = this.map.get(k);
        if (list) list.push(s.index);
        else this.map.set(k, [s.index]);
      }
  }
  /** Nearest swarm whose disc (plus margin) contains the point. */
  at(x: number, z: number, margin = 0): SwarmSummary | null {
    const list = this.map.get(this.key(Math.floor(x / this.cell), Math.floor(z / this.cell)));
    if (!list) return null;
    let best: SwarmSummary | null = null;
    let bd = Infinity;
    for (const i of list) {
      const s = this.swarms[i];
      const d = Math.hypot(s.x - x, s.z - z) - s.r;
      if (d < margin && d < bd) {
        bd = d;
        best = s;
      }
    }
    return best;
  }
  overlaps(x: number, z: number, r: number, gap: number): boolean {
    const c = this.cell;
    const reach = r + gap + 3; // giants can be up to ~3 units across
    for (let ix = Math.floor((x - reach) / c); ix <= Math.floor((x + reach) / c); ix++)
      for (let iz = Math.floor((z - reach) / c); iz <= Math.floor((z + reach) / c); iz++) {
        const list = this.map.get(this.key(ix, iz));
        if (!list) continue;
        for (const i of list) {
          const s = this.swarms[i];
          if (Math.hypot(s.x - x, s.z - z) < s.r + r + gap) return true;
        }
      }
    return false;
  }
}

export function generateNetwork(seed = 20261219): Network {
  const R = rng(seed);

  // 1. Sizes: lognormal body (median ~4k sessions) so a few swarms are huge and most are small.
  const gauss = () => Math.sqrt(-2 * Math.log(1 - R())) * Math.cos(6.283185 * R());
  const raw: number[] = [];
  for (let i = 0; i < SWARM_COUNT - MINE.length; i++) raw.push(4000 * Math.exp(2.6 * gauss()));
  let capped = raw;
  for (let pass = 0; pass < 4; pass++) {
    const sum = capped.reduce((a, b) => a + b, 0);
    const k = TARGET_SESSIONS / sum;
    capped = capped.map((v) => Math.min(v * k, 3e7));
  }

  // 2. Attributes, then place the largest first so giants claim space.
  type Draft = Omit<SwarmSummary, 'index' | 'x' | 'z' | 'r'>;
  const drafts: Draft[] = capped.map((v, i) => {
    const sessions = Math.max(6, Math.round(v));
    const policy = pick(POLICY_SHARE, R());
    const theme: Theme =
      policy === 'sealed' ? 'dome' : policy === 'owner' ? 'fort' : pick(OPEN_THEMES, R());
    const activeShare = 0.01 + Math.pow(R(), 3) * 0.24;
    const pressure = Math.min(1, Math.pow(R(), 1.8) * (theme === 'village' ? 1.3 : 1));
    return {
      id: `n${i.toString(36)}`,
      policy,
      theme,
      sessions,
      active: Math.max(sessions > 30 ? 1 : 0, Math.round(sessions * activeShare)),
      fenced: Math.round(sessions * activeShare * 0.004 * R()),
      pressure,
      mine: false,
    };
  });
  drafts.sort((a, b) => b.sessions - a.sessions);

  const swarms: SwarmSummary[] = [];
  const grid = new SpatialGrid(swarms);
  const place = (d: Draft, x: number, z: number) => {
    const s: SwarmSummary = { ...d, index: swarms.length, x, z, r: swarmRadius(d.sessions) };
    swarms.push(s);
    grid.add(s);
  };

  for (const m of MINE) place({ ...m, mine: true }, m.x, m.z);

  const bandOf = (p: Policy) => POLICY_BANDS.find((b) => b.key === p)!;
  for (const d of drafts) {
    const b = bandOf(d.policy);
    const r = swarmRadius(d.sessions);
    let placed = false;
    for (let t = 0; t < 160 && !placed; t++) {
      const x = b.x0 + r + 0.15 + R() * (b.x1 - b.x0 - 2 * r - 0.3);
      const z = DEMAND.z0 + r + 0.4 + R() * (DEMAND.z1 - DEMAND.z0 - 2 * r - 0.8);
      if (!grid.overlaps(x, z, r, 0.08)) {
        place(d, x, z);
        placed = true;
      }
    }
    // A full band is real information: the swarm is queued for space, not drawn on top of another.
  }

  // 3. Supply, control and flows.
  const machines = { community: 2_140_000, managed: 384_000, tee: 41_000, customer: 63_000 };
  const pools: PoolSummary[] = POOL_BANDS.map((b) => {
    const n = machines[b.key];
    const util = { community: 0.58, managed: 0.81, tee: 0.66, customer: 0.44 }[b.key];
    const slotsTotal = Math.round(n * (b.key === 'community' ? 1.2 : 6));
    return { pool: b.key, name: b.name, machines: n, slotsTotal, slotsBusy: Math.round(slotsTotal * util), x0: b.x0, x1: b.x1 };
  });

  const totals: NetworkTotals = {
    swarms: swarms.length,
    sessions: swarms.reduce((a, s) => a + s.sessions, 0),
    active: swarms.reduce((a, s) => a + s.active, 0),
    fenced: swarms.reduce((a, s) => a + s.fenced, 0),
    machines: Object.values(machines).reduce((a, b) => a + b, 0),
    leasesPerSec: 0,
    spendPerHourMicros: 0,
  };
  // Little's law with the plan's sizing assumptions: one turn per minute, 8 s per model call.
  totals.leasesPerSec = Math.round(totals.active / 8);
  totals.spendPerHourMicros = Math.round(totals.leasesPerSec * 3600 * 9_000);

  const control: ControlSummary = {
    schedulerShards: 32,
    graders: 4800,
    gradersBusy: 4800,
    gradingQueue: 1412,
    graderWaitP95Min: 24,
    dispatchP95Ms: 840,
  };

  const flows: Flow[] = [];
  for (const b of POLICY_BANDS) {
    const active = swarms.filter((s) => s.policy === b.key).reduce((a, s) => a + s.active, 0);
    const el = ELIGIBLE[b.key];
    el.forEach((pool, i) => {
      const share = el.length === 1 ? 1 : i === 0 ? 0.62 : 0.38;
      flows.push({ policy: b.key, pool, leases: Math.round(active * share) });
    });
  }

  return { swarms, pools, control, totals, flows, grid };
}
