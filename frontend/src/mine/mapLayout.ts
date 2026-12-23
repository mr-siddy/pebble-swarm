import type { Hub, Message, SwarmModel } from '../data/model';
import { DISTRICTS, SERVICES } from './layout';

/*
 * The flat map of a swarm: the same places as the island, on one small sheet. Drawn at its real
 * size in the corner, so text here is in pixels.
 */
export type Point = [number, number];
export const SHEET = { w: 332, h: 238 };
export const CIRCLE = { x: 122, y: 131, r: 104 };
export const PILL = { w: 80, h: 19 };

const HUBS: Record<Hub, Point> = { ctl: [122, 13], board: [122, 131], sandbox: [288, 74], integ: [288, 128], grader: [288, 184] };
const FIELDS = { scans: [75, 83], allocation: [169, 83], lookups: [75, 179], buffering: [169, 179] } as const;
const FEW: Point[][] = [[], [[122, 164]], [[74, 162], [170, 162]]];

export interface MapPlaces {
  hubs: Record<Hub, Point>;
  lanes: Map<string, Point>;
  /** Radius of a line of work. */
  r: number;
  /** Middle of each agent, and its size against a lone one. */
  agents: Map<string, { p: Point; k: number }>;
}

export function mapPlaces(m: SwarmModel): MapPlaces {
  const few = FEW[m.lanes.length];
  const r = few ? 45 : 41;
  const hubs = few ? { ...HUBS, board: [122, 84] as Point } : HUBS;
  const lanes = new Map<string, Point>(m.lanes.map((l, i) => [l.id, few?.[i] ?? [...FIELDS[l.slot]]]));
  const agents: MapPlaces['agents'] = new Map();
  for (const l of m.lanes) {
    const [cx, cy] = lanes.get(l.id)!;
    const members = m.agents.filter((a) => a.lane === l.id);
    const cols = Math.max(1, members.length <= 3 ? members.length : Math.ceil(Math.sqrt(members.length)));
    const rows = Math.ceil(members.length / cols);
    const step = Math.min(30, 54 / cols, 54 / rows);
    members.forEach((a, i) => agents.set(a.id, { p: [cx + ((i % cols) - (cols - 1) / 2) * step, cy + 1 + (Math.floor(i / cols) - (rows - 1) / 2) * step], k: Math.min(1, step / 25) }));
  }
  return { hubs, lanes, r, agents };
}

/** The line a message takes, from edge to edge. */
export function route(at: MapPlaces, msg: Pick<Message, 'from' | 'to'>): string {
  const end = (id: string) => {
    const a = at.agents.get(id);
    return a ? { x: a.p[0], y: a.p[1], r: 10 * a.k } : { x: (at.hubs[id as Hub] ?? at.hubs.board)[0], y: (at.hubs[id as Hub] ?? at.hubs.board)[1], r: 0 };
  };
  const a = end(msg.from);
  const b = end(msg.to);
  const L = Math.hypot(b.x - a.x, b.y - a.y) || 1;
  const dx = (b.x - a.x) / L;
  const dy = (b.y - a.y) / L;
  const off = (e: { r: number }) => (e.r || Math.min(PILL.w / 2 / Math.max(Math.abs(dx), 1e-6), PILL.h / 2 / Math.max(Math.abs(dy), 1e-6))) + 2;
  const s = [a.x + dx * off(a), a.y + dy * off(a)];
  const e = [b.x - dx * off(b), b.y - dy * off(b)];
  const bend = Math.min(12, L * 0.12);
  return `M${s.map((n) => n.toFixed(1)).join(' ')}Q${((s[0] + e[0]) / 2 - dy * bend).toFixed(1)} ${((s[1] + e[1]) / 2 + dx * bend).toFixed(1)} ${e.map((n) => n.toFixed(1)).join(' ')}`;
}

/** Where a spot on the island is on the sheet, judged from the places both have. */
export function toSheet(m: SwarmModel, at: MapPlaces, x: number, z: number): Point {
  const known = [
    ...m.hubs.map((h) => ({ w: SERVICES[h], p: at.hubs[h] })),
    ...m.lanes.map((l) => ({ w: DISTRICTS[l.slot], p: at.lanes.get(l.id)! })),
  ];
  let sum = 0;
  let sx = 0;
  let sy = 0;
  for (const { w, p } of known) {
    const k = 1 / ((w.x - x) ** 2 + (w.z - z) ** 2 + 0.05) ** 1.5;
    sum += k;
    sx += p[0] * k;
    sy += p[1] * k;
  }
  return [sx / sum, sy / sum];
}
