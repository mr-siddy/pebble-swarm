import * as THREE from 'three';
import { statusAt, type Agent, type Artifact, type Hub, type Machine, type Slot, type Spot, type SwarmModel } from '../data/model';
import { fbm, smoothstep } from './noise';

/*
 * The swarm world: one swarm laid out as a small valley. The ground is the same for every
 * swarm; `layoutOf(model)` says where that swarm's agents, stones and machines stand on it.
 *
 *   north hill      Job controller (one budget authority, issues every work order)
 *   valley centre   Evidence board, the plaza every finding passes through
 *   four districts  one per community; cultivated if built, fallow if only proposed, meadow if unused
 *   east            Sandbox runner, where every patch is tested on a clean copy
 *   south-east      Integration queue (if the swarm merges), then a bridge across a chasm to
 *   its own mesa    the Independent grader: separate ground because it must not share hardware
 *   south shelf     the machines or connected sources this swarm uses
 *
 * Every artifact is a standing stone whose height is its speed-up; paths between
 * stones are lineage. Everything here reads the job clock so the world can be replayed.
 */

export const ISLAND = { cx: 0, cz: 2, r: 30 };
export const MESA = { cx: 34, cz: 23, r: 4.6 };

interface Pad {
  x: number;
  z: number;
  r: number;
  h: number;
}

export const DISTRICTS: Record<Slot, Pad> = {
  scans: { x: -10, z: -7, r: 5.2, h: 1.0 },
  allocation: { x: 9.5, z: -8, r: 5.6, h: 1.25 },
  lookups: { x: -10, z: 8, r: 5.2, h: 0.85 },
  buffering: { x: 8.5, z: 8.5, r: 6.2, h: 1.1 },
};

export const SERVICES: Record<Hub, Pad> = {
  ctl: { x: 0, z: -18, r: 4.2, h: 5.2 },
  board: { x: 0, z: 0.5, r: 3.6, h: 1.4 },
  sandbox: { x: 21, z: -2, r: 4.0, h: 1.9 },
  integ: { x: 21, z: 14.5, r: 3.0, h: 1.5 },
  grader: { x: MESA.cx, z: MESA.cz, r: 3.6, h: 3.4 },
};

/** The bridge from the integration queue to the grader's mesa. Finalists wait on it, in order. */
const BDIR = new THREE.Vector2(MESA.cx - 21, MESA.cz - 14.5).normalize();
export const BRIDGE = {
  a: new THREE.Vector3(21 + BDIR.x * 2.4, 1.55, 14.5 + BDIR.y * 2.4),
  b: new THREE.Vector3(MESA.cx - BDIR.x * 3.9, 3.42, MESA.cz - BDIR.y * 3.9),
  dir: BDIR,
};
/** Position along the bridge, 0 at the queue gate, 1 at the grader. */
export const onBridge = (t: number) => BRIDGE.a.clone().lerp(BRIDGE.b, t);
/** Slots in the grading line, front of the queue first. Two other jobs' finalists are ahead of yours. */
export const QUEUE_SLOTS = [0.78, 0.56, 0.34];

export const SUPPLY_PAD: Pad = { x: -2, z: 23, r: 6.5, h: 1.6 };

const MACHINE_SPOTS: [number, number][] = [[-6.2, 23.5], [-3.2, 25.2], [1.8, 22.6], [-0.9, 21.2], [1.6, 25.8], [-5.2, 20.9]];

/** Straight dirt tracks between places, drawn into the terrain colour. */
const FIELD_TRACKS: Record<Slot, [number, number, number, number]> = {
  scans: [0, 0.5, -10, -7],
  allocation: [0, 0.5, 9.5, -8],
  lookups: [0, 0.5, -10, 8],
  buffering: [0, 0.5, 8.5, 8.5],
};
export const tracksFor = (slots: Slot[]): [number, number, number, number][] => [
  [0, 0.5, 0, -18],
  [0, 0.5, 21, -2],
  [8.5, 8.5, 21, 14.5],
  [0, 0.5, -2, 23],
  [9.5, -8, 21, -2],
  ...(slots.includes('buffering') ? [] : [[0, 0.5, 8.5, 8.5] as [number, number, number, number]]),
  ...slots.map((s) => FIELD_TRACKS[s]),
];

const pads: Pad[] = [...Object.values(DISTRICTS), ...Object.values(SERVICES).filter((s) => s !== SERVICES.grader), SUPPLY_PAD];

/** Coastline radius wobbles with angle so the island reads as land, not a disc. */
export function coast(theta: number, r: number, seed: number): number {
  return r * (1 + 0.06 * fbm(Math.cos(theta) * 2 + seed, Math.sin(theta) * 2 - seed, 3));
}

/*
 * Water: a spring-fed pond in the west meadow drains through a cut in the ridge
 * and spills off the island edge as a waterfall. Scenery only, like the woods.
 */
export const POND = { x: -19.5, z: 2, r: 3.1 };
let pondLevel: number | null = null;
/** Height of the pond's surface. */
export function pondY(): number {
  if (pondLevel === null) pondLevel = baseGround(POND.x, POND.z) - 0.15;
  return pondLevel;
}
export const STREAM = {
  a: new THREE.Vector2(POND.x - POND.r * 0.7, POND.z),
  b: new THREE.Vector2(ISLAND.cx - coast(Math.PI, ISLAND.r, 3) - 0.6, POND.z),
};
/** Stream bed height at t in 0..1 from the pond to the lip of the falls. */
export const streamBed = (t: number) => pondY() - 0.28 - t * 0.9;
/** Distance from a point to the stream's centre line, and where along it the point lies. */
export function streamAt(x: number, z: number): { d: number; t: number } {
  const { a, b } = STREAM;
  const vx = b.x - a.x;
  const vz = b.y - a.y;
  const t = Math.max(0, Math.min(1, ((x - a.x) * vx + (z - a.y) * vz) / (vx * vx + vz * vz)));
  // a gentle meander
  const m = 0.45 * Math.sin(t * Math.PI * 2.2);
  return { d: Math.hypot(x - (a.x + vx * t), z - (a.y + vz * t) - m), t };
}
export const streamMeander = (t: number) => 0.45 * Math.sin(t * Math.PI * 2.2);

/** Ground height of the main island. */
export function groundY(x: number, z: number): number {
  if (Math.hypot(x - MESA.cx, z - MESA.cz) < MESA.r + 0.5) return mesaY(x, z);
  let h = baseGround(x, z);
  if (Math.abs(x - POND.x) < 16 && Math.abs(z - POND.z) < 8) {
    const L = pondY();
    const dp = Math.hypot(x - POND.x, z - POND.z);
    if (dp < POND.r + 2.6) {
      const bed = dp < POND.r ? L - 0.55 * (1 - (dp / POND.r) ** 2) - 0.05 : L + 0.1;
      h = bed + (h - bed) * smoothstep(POND.r, POND.r + 2.6, dp);
    }
    const s = streamAt(x, z);
    if (s.d < 2.2 && x < STREAM.a.x + 0.5) {
      const bed = streamBed(s.t) - 0.15 * (1 - Math.min(1, s.d / 0.55));
      h = Math.min(h, bed + (Math.max(h, bed) - bed) * smoothstep(0.45, 2.2, s.d));
    }
  }
  return h;
}

function baseGround(x: number, z: number): number {
  const dx = x - ISLAND.cx;
  const dz = z - ISLAND.cz;
  const d = Math.hypot(dx, dz);
  // a shallow valley with a ridge near the coast, and noise for texture
  let h = 0.55 + 0.0042 * d * d - 0.0021 * Math.max(0, d - 22) ** 2 * 6 + 0.9 * fbm(x * 0.07, z * 0.07);
  h += 1.6 * smoothstep(12, 26, d) * fbm(x * 0.15 + 9, z * 0.15 - 4, 3);
  // flatten each place to its own level
  for (const p of pads) {
    const w = smoothstep(p.r + 3.2, p.r, Math.hypot(x - p.x, z - p.z));
    h = h + (p.h - h) * w;
  }
  // the controller's hill rises to its pad
  const c = SERVICES.ctl;
  const dc = Math.hypot(x - c.x, z - c.z);
  h = Math.max(h, c.h - 0.22 * Math.max(0, dc - c.r) ** 1.35);
  return h;
}

export function mesaY(x: number, z: number): number {
  const d = Math.hypot(x - MESA.cx, z - MESA.cz);
  return SERVICES.grader.h + 0.2 * fbm(x * 0.3, z * 0.3, 2) * smoothstep(MESA.r * 0.6, MESA.r, d);
}

export const V3 = (x: number, z: number, lift = 0, y?: number) => new THREE.Vector3(x, (y ?? groundY(x, z)) + lift, z);

/* ---------- one swarm on this ground ---------- */

export interface ArtifactPlace extends Artifact {
  x: number;
  z: number;
}
export interface MachinePlace extends Machine {
  x: number;
  z: number;
}

export interface Layout {
  /** Fields in use, and whether each was built. Terrain and scenery depend on nothing else. */
  ground: string;
  artifacts: ArtifactPlace[];
  machines: MachinePlace[];
  agentXZ: (id: string) => [number, number];
  /** Top of an agent's figure or a service's roof: where message arcs start and end. */
  anchor: (id: string) => THREE.Vector3;
  machineFor: (a: Agent) => MachinePlace | undefined;
}

/** Slots in use as "slot" (built) or "slot-" (proposed only). */
export const groundKey = (m: SwarmModel) => m.lanes.map((l) => l.slot + (l.chosen ? '' : '-')).join(' ');
export const readGround = (key: string) => {
  const all = key.split(' ').filter(Boolean);
  return {
    built: all.filter((s) => !s.endsWith('-')) as Slot[],
    fallow: all.filter((s) => s.endsWith('-')).map((s) => s.slice(0, -1)) as Slot[],
    all: all.map((s) => s.replace('-', '')) as Slot[],
  };
};

const cache = new WeakMap<SwarmModel, Layout>();
export function layoutOf(m: SwarmModel): Layout {
  const known = cache.get(m);
  if (known) return known;
  const pad = (lane: string | null) => DISTRICTS[m.lanes.find((l) => l.id === lane)?.slot ?? 'allocation'];
  const stones = new Map<string, [number, number]>();
  /** along: away from the plaza through the field's centre; across: at right angles to that. */
  const stand = (lane: string | null, s: Spot): [number, number] => {
    if ('near' in s) {
      const [x, z] = stones.get(s.near) ?? [pad(lane).x, pad(lane).z];
      return [x + s.dx, z + s.dz];
    }
    const d = pad(lane);
    if ('dx' in s) return [d.x + s.dx, d.z + s.dz];
    const u = new THREE.Vector2(d.x - SERVICES.board.x, d.z - SERVICES.board.z).normalize();
    return [d.x + u.x * s.along - u.y * s.across, d.z + u.y * s.along + u.x * s.across];
  };
  const shared = m.hubs.includes('integ');
  const artifacts = m.artifacts.map((a) => {
    const crate = onBridge(QUEUE_SLOTS[shared ? 2 : 0]);
    const xz: [number, number] =
      a.place === 'plaza' ? [SERVICES.board.x - 1.2, SERVICES.board.z + 2.6] : a.place === 'bridge' ? [crate.x, crate.z] : stand(a.lane, a.spot ?? { dx: 0, dz: 0 });
    stones.set(a.id, xz);
    return { ...a, x: xz[0], z: xz[1] };
  });
  const agents = new Map<string, [number, number]>();
  for (const a of m.agents) {
    const [x, z] = stand(a.lane, a.spot);
    // in a live swarm an agent and its patch share a cell: the figure stands beside the stone
    agents.set(a.id, m.live ? [x + 0.75, z + 0.75] : [x, z]);
  }
  const machines = m.machines.map((x, i) => {
    const [mx, mz] = MACHINE_SPOTS[i % MACHINE_SPOTS.length];
    const again = Math.floor(i / MACHINE_SPOTS.length) * 0.9;
    return { ...x, x: mx + again, z: mz + again };
  });
  const agentXZ = (id: string): [number, number] => agents.get(id) ?? [SERVICES.board.x, SERVICES.board.z];
  const out: Layout = {
    ground: groundKey(m),
    artifacts,
    machines,
    agentXZ,
    anchor: (id) => {
      if (m.hubs.includes(id as Hub)) {
        const s = SERVICES[id as Hub];
        return new THREE.Vector3(s.x, s.h + SERVICE_TOP[id as Hub], s.z);
      }
      const [x, z] = agentXZ(id);
      return V3(x, z, 1.35);
    },
    machineFor: (a) => machines.find((x) => x.id === a.machine),
  };
  cache.set(m, out);
  return out;
}

export const SERVICE_TOP: Record<Hub, number> = { ctl: 4.6, board: 1.8, sandbox: 2.0, integ: 2.4, grader: 2.6 };
export { statusAt };
