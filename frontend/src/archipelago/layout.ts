import { getNetwork } from '../data/source';
import type { Policy, SwarmSummary } from '../data/types';
import { rng } from '../lib/rng';
import { noise2 } from '../mine/noise';

/*
 * The archipelago: every swarm in the network as its own floating island.
 *
 *   centre       the control island: scheduler, graders and the grading queue
 *   four skies   one sector per trust policy, sized by how many swarms it holds
 *   islands      area grows with the log of a swarm's sessions, so a 30M-session
 *                giant is a few times wider than a 4,000-session swarm, not 7,500 times
 *
 * Other tenants' islands carry only what the network aggregate already exposes:
 * policy, shape (how the swarm works), size, share holding compute, fenced leases.
 */

export interface Isle {
  i: number;
  s: SwarmSummary;
  x: number;
  y: number;
  z: number;
  r: number;
  yaw: number;
}

export const HUB = { r: 20, y: 2 };

export const POLICY_NAME: Record<Policy, string> = {
  public: 'Public',
  managed: 'Managed private',
  sealed: 'Sealed',
  owner: 'Owner only',
};
export const POLICY_HEX: Record<Policy, string> = { public: '#6b8e4e', managed: '#3f7f86', sealed: '#6a4634', owner: '#bf8726' };

export const isleRadius = (s: SwarmSummary) =>
  Math.max(s.mine ? 1.7 : 0, 0.25 + 0.42 * Math.log10(Math.max(2, s.sessions)) + 2.6 * Math.sqrt(s.sessions / 3e7));

export interface Sector {
  policy: Policy;
  a0: number;
  a1: number;
  reach: number;
  count: number;
  sessions: number;
  active: number;
}

function build() {
  const net = getNetwork();
  const R = rng(77);
  const order: Policy[] = ['public', 'managed', 'sealed', 'owner'];
  const counts = order.map((p) => net.swarms.filter((s) => s.policy === p).length);
  const total = counts.reduce((a, b) => a + b, 0);
  const GAP = 0.12;
  const span = Math.PI * 2 - GAP * order.length;
  // the public sky faces the default camera
  let a = Math.PI / 2 - ((counts[0] / total) * span) / 2;
  const sectors: Record<Policy, Sector> = {} as never;
  order.forEach((p, k) => {
    const w = (counts[k] / total) * span;
    const ss = net.swarms.filter((s) => s.policy === p);
    sectors[p] = {
      policy: p,
      a0: a,
      a1: a + w,
      reach: HUB.r + 24,
      count: ss.length,
      sessions: ss.reduce((x, s) => x + s.sessions, 0),
      active: ss.reduce((x, s) => x + s.active, 0),
    };
    a += w + GAP;
  });

  const isles: Isle[] = [];
  const cell = 12;
  const grid = new Map<string, Isle[]>();
  const keyOf = (x: number, z: number) => `${Math.floor(x / cell)},${Math.floor(z / cell)}`;
  const fits = (x: number, z: number, r: number) => {
    const cx = Math.floor(x / cell);
    const cz = Math.floor(z / cell);
    const span = Math.ceil((r + 7) / cell);
    for (let i = -span; i <= span; i++)
      for (let j = -span; j <= span; j++)
        for (const o of grid.get(`${cx + i},${cz + j}`) ?? []) if (Math.hypot(o.x - x, o.z - z) < o.r + r + 1.4 + 0.35 * Math.min(o.r, r)) return false;
    return true;
  };
  const add = (s: SwarmSummary, x: number, z: number, r: number) => {
    const y = 4 + 14 * noise2(x * 0.011, z * 0.011) + (R() - 0.5) * 5;
    const isle: Isle = { i: isles.length, s, x, y, z, r, yaw: R() * Math.PI * 2 };
    isles.push(isle);
    const k = keyOf(x, z);
    (grid.get(k) ?? grid.set(k, []).get(k)!).push(isle);
  };

  // your swarms first, near the centre of their skies so they are easy to find
  for (const s of net.swarms.filter((x) => x.mine)) {
    const sec = sectors[s.policy];
    const th = (sec.a0 + sec.a1) / 2 + (s.policy === 'public' ? -0.12 : 0);
    const rr = HUB.r + 22;
    add(s, Math.cos(th) * rr, Math.sin(th) * rr, isleRadius(s));
  }
  // then everyone else, largest first so giants claim space; a sky grows outward as it fills
  const rest = net.swarms.filter((x) => !x.mine).sort((p, q) => q.sessions - p.sessions);
  for (const s of rest) {
    const sec = sectors[s.policy];
    const r = isleRadius(s);
    let placed = false;
    while (!placed) {
      for (let t = 0; t < 40 && !placed; t++) {
        const pad = Math.min(0.06, (r + 1) / (sec.reach + 1));
        const th = sec.a0 + pad + R() * (sec.a1 - sec.a0 - 2 * pad);
        const rr = HUB.r + 6 + r + Math.sqrt(R()) * (sec.reach - HUB.r - 6 - r);
        const x = Math.cos(th) * rr;
        const z = Math.sin(th) * rr;
        if (fits(x, z, r)) {
          add(s, x, z, r);
          placed = true;
        }
      }
      if (!placed) sec.reach += 1.5;
    }
  }
  const reach = Math.max(...Object.values(sectors).map((s) => s.reach));
  return { net, isles, sectors, reach, grid, cell };
}

let cached: ReturnType<typeof build> | null = null;
export const archipelago = () => (cached ??= build());

/** Height of the top of an island under a point, or null over open sky. */
export function isleAt(x: number, z: number): Isle | null {
  const { grid, cell } = archipelago();
  const cx = Math.floor(x / cell);
  const cz = Math.floor(z / cell);
  for (let i = -1; i <= 1; i++)
    for (let j = -1; j <= 1; j++)
      for (const o of grid.get(`${cx + i},${cz + j}`) ?? []) if (Math.hypot(o.x - x, o.z - z) < o.r) return o;
  return null;
}

export function groundAt(x: number, z: number): number {
  if (Math.hypot(x, z) < HUB.r) return HUB.y;
  const o = isleAt(x, z);
  return o ? o.y + o.r * 0.12 : 0;
}

export const sectorMid = (p: Policy) => {
  const s = archipelago().sectors[p];
  return (s.a0 + s.a1) / 2;
};
