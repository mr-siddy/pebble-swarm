import type { World, WorldSwarm } from '../data/api';
import { briefOutcome, strategyName, STRATEGY } from '../data/live';
import type { Network } from '../data/network';
import type { Policy, Theme } from '../data/types';
import { ELIGIBLE, POLICY_BANDS, POOL_BANDS } from '../data/world';
import { count } from '../lib/format';
import { rng } from '../lib/rng';
import { HUE, LANE_HUES, type Box, type Graph, type GraphLink, type GraphNode, type Group, type NodeState } from './model';

/*
 * The whole world as a graph: a circle for every swarm, a dot around it for every agent it ran.
 * `worldGraph` draws your own, from what swarmd recorded. `networkGraph` draws the invented
 * network of many swarms, which is always labelled as a sample.
 * The time is in milliseconds since 1970.
 */

export type ColorBy = 'result' | 'strategy';

const RESULTS: Group[] = [
  { id: 'bad', name: 'Not accepted', color: HUE.red },
  { id: 'now', name: 'Working now', color: HUE.blue },
  { id: 'ok', name: 'Accepted', color: HUE.green },
  { id: 'warn', name: 'Look it over', color: HUE.yellow },
  { id: 'muted', name: 'No result', color: HUE.grey },
];
const STRATEGIES: Group[] = Object.entries(STRATEGY).map(([id, s], i) => ({ id, name: s.name, color: LANE_HUES[i] }));

export const swarmResult = (s: WorldSwarm) =>
  s.state !== 'closed' ? { text: s.cancel_requested ? 'Cancelling' : s.state === 'grading' ? 'Final check' : 'Working', tone: 'now' } : (briefOutcome(s) ?? { text: s.outcome ?? 'Closed', tone: 'muted' });

const plural = (n: number, one: string, many = one + 's') => `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`;

export function worldGraph(w: World, by: ColorBy): Graph {
  const nodes: GraphNode[] = [];
  const links: GraphLink[] = [];
  const boxes = new Map<string, Box>();
  const lastOfChat = new Map<string, string>();
  const lastOfRun = new Map<string, string>();
  for (const s of w.swarms) {
    const born = Date.parse(s.created_at);
    const end = s.closed_at ? Date.parse(s.closed_at) : s.state === 'closed' ? born : null;
    const result = swarmResult(s);
    const now = by === 'result' ? 'now' : s.strategy;
    const after = by === 'result' ? (RESULTS.some((g) => g.id === result.tone) ? result.tone : 'muted') : s.strategy;
    const before = s.chat_id ? lastOfChat.get(s.chat_id) : s.experiment ? lastOfRun.get(s.experiment) : undefined;
    nodes.push({
      id: s.job_id, label: s.name, r: 17 + 8 * Math.sqrt(s.agents.length), near: before,
      about: `${plural(s.agents.length, 'agent')}, ${strategyName(s.strategy).toLowerCase()}`,
      states: [{ at: born, group: now, busy: true, says: end === null ? result.text : 'Working' }, ...(end !== null ? [{ at: end, group: after, says: result.text }] : [])],
    });
    if (before) links.push({ a: before, b: s.job_id, kind: 'talk', times: [born] });
    if (s.chat_id) lastOfChat.set(s.chat_id, s.job_id);
    else if (s.experiment) lastOfRun.set(s.experiment, s.job_id);
    for (const a of s.agents) {
      const from = Date.parse(a.started_at);
      const to = a.ended_at ? Date.parse(a.ended_at) : a.state === 'running' ? null : from;
      const failed = a.state === 'lost' || a.state === 'failed';
      const passed = a.verdict === 'pass';
      const states: NodeState[] = [{ at: from, group: now, busy: true, says: 'Working' }];
      if (to !== null) states.push({ at: to, group: now, hollow: failed, says: failed ? 'Stopped' : passed ? 'Its patch passed the tests' : a.patch ? 'Handed in a patch' : a.role === 'plan' ? 'Wrote a plan' : 'Finished without a patch' });
      // the dots take their swarm's colour when it ends
      if (end !== null && after !== now) states.push({ ...states[states.length - 1], at: Math.max(end, to ?? end), group: after, busy: false });
      nodes.push({ id: a.id, label: a.name, r: passed ? 8 : 5, dot: true, part: true, near: s.job_id, about: `${a.role === 'plan' ? 'Planner' : 'Agent'} of ${s.name}${a.source ? `, on ${a.source}` : ''}`, states });
      links.push({ a: s.job_id, b: a.id, kind: 'part', times: [from] });
      if (a.built_on) links.push({ a: a.built_on, b: a.id, kind: 'built', times: [from] });
      if (a.source) {
        const box = boxes.get(a.source) ?? { id: a.source, title: a.source, says: '', links: [] };
        const seen = box.links.find((l) => l.node === s.job_id);
        if (!seen) box.links.push({ node: s.job_id, at: from });
        boxes.set(a.source, box);
      }
    }
  }
  const all = [...boxes.values()].sort((a, b) => b.links.length - a.links.length);
  return {
    key: 'world',
    groups: by === 'result' ? RESULTS : [...STRATEGIES, ...(w.swarms.some((s) => !STRATEGY[s.strategy]) ? [{ id: 'other', name: 'Other', color: HUE.grey }] : [])],
    nodes: nodes.map((n) => (by === 'strategy' ? { ...n, states: n.states.map((s) => (STRATEGY[s.group] ? s : { ...s, group: 'other' })) } : n)),
    links, boxes: all.map((b) => ({ ...b, says: `used by ${plural(b.links.length, 'swarm')}` })),
  };
}

export function worldFacts(w: World, t: number) {
  let swarms = 0, agents = 0, passed = 0, working = 0;
  for (const s of w.swarms) {
    if (Date.parse(s.created_at) > t) continue;
    swarms++;
    for (const a of s.agents) {
      if (Date.parse(a.started_at) > t) continue;
      agents++;
      const over = a.ended_at ? Date.parse(a.ended_at) <= t : a.state !== 'running';
      if (!over) working++;
      else if (a.verdict === 'pass') passed++;
    }
  }
  return { swarms, agents, passed, working };
}

/* ---- the invented network ---- */

const POLICY_HUE: Record<Policy, string> = { public: HUE.red, managed: HUE.blue, sealed: HUE.green, owner: HUE.yellow };
const WORK: Record<Theme, string> = { grove: 'Search with feedback', fields: 'Independent trials', summit: 'One long investigation', village: 'Shared repository', dome: 'Sealed', fort: 'Owner only' };
const DAY = 86_400_000;
export const SAMPLE_DAYS = 30;
const SAMPLE_START = Date.UTC(2026, 10, 23);

export function networkGraph(net: Network): Graph {
  const R = rng(4070);
  const nodes: GraphNode[] = [];
  const links: GraphLink[] = [];
  const hubs = new Map<Policy, string[]>();
  const family = new Map<string, string[]>();
  const boxes: Box[] = POOL_BANDS.map((p) => ({ id: p.key, title: p.name, says: '', links: [] }));
  const born = new Map<string, number>();
  const order = [...net.swarms].sort((a, b) => b.sessions - a.sessions);
  for (const s of order) {
    const at = SAMPLE_START + (s.mine ? 0.2 : Math.pow(R(), 0.8)) * SAMPLE_DAYS * DAY;
    born.set(s.id, at);
    const lead = hubs.get(s.policy) ?? [];
    hubs.set(s.policy, lead);
    const most = { public: 70, managed: 40, sealed: 18, owner: 10 }[s.policy];
    let near: string | undefined;
    if (lead.length < most) lead.push(s.id);
    else {
      near = lead[Math.floor(Math.pow(R(), 1.35) * lead.length)];
      const kin = family.get(near) ?? [];
      family.set(near, kin);
      const other = kin.length > 2 && R() < 0.55 ? kin[Math.floor(R() * kin.length)] : near;
      const w = 1 + Math.floor(Math.pow(R(), 5) * 14);
      const from = Math.max(at, born.get(other)!);
      links.push({ a: other, b: s.id, kind: 'talk', times: Array.from({ length: w }, (_, i) => from + i * 0.2 * DAY) });
      kin.push(s.id);
    }
    const pools = ELIGIBLE[s.policy];
    if (R() < 0.035) {
      const pool = pools[pools.length > 1 && R() < 0.38 ? 1 : 0];
      boxes.find((b) => b.id === pool)!.links.push({ node: s.id, at });
    }
    nodes.push({
      id: s.id, near, r: Math.min(84, Math.max(2.4, 0.021 * Math.sqrt(s.sessions))) + (s.detail ? 12 : 0),
      label: s.detail?.name ?? WORK[s.theme],
      dot: !s.detail && near !== undefined && s.sessions < 6e5, about: `${count(s.sessions)} sessions, ${count(s.active)} working`,
      states: [{ at, group: s.policy, busy: s.mine }],
    });
  }
  // the largest swarms also share with each other
  for (const lead of hubs.values())
    for (let i = 1; i < lead.length; i++) {
      const to = lead[Math.floor(R() * i)];
      const from = Math.max(born.get(lead[i])!, born.get(to)!);
      links.push({ a: to, b: lead[i], kind: 'talk', times: Array.from({ length: 2 + Math.floor(R() * 14) }, (_, k) => from + k * 0.2 * DAY) });
    }
  // and private swarms build on what public ones have shared
  const open = hubs.get('public') ?? [];
  for (const [policy, lead] of hubs)
    if (policy !== 'public')
      for (const id of lead) {
        if (R() > 0.4) continue;
        const from = open[Math.floor(R() * open.length)];
        links.push({ a: from, b: id, kind: 'talk', times: [Math.max(born.get(id)!, born.get(from)!)] });
      }
  return {
    key: 'network',
    groups: POLICY_BANDS.map((b) => ({ id: b.key, name: b.name, color: POLICY_HUE[b.key] })),
    nodes, links,
    boxes: boxes.map((b) => ({ ...b, says: `${count(net.pools.find((p) => p.pool === b.id)!.machines)} machines` })),
  };
}

/** What the sample had started by a moment. */
export function networkFacts(net: Network, g: Graph, t: number) {
  const sessions = new Map(net.swarms.map((s) => [s.id, s.sessions]));
  let swarms = 0, ran = 0;
  for (const n of g.nodes) if (n.states[0].at <= t) { swarms++; ran += sessions.get(n.id) ?? 0; }
  return { swarms, sessions: ran, days: Math.min(SAMPLE_DAYS, Math.max(1, Math.ceil((t - SAMPLE_START) / DAY))) };
}

/** The moments at which something changed, in order: the time slider steps through these, so quiet days do not take up its length. */
export function moments(g: Graph): number[] {
  return [...new Set(g.nodes.flatMap((n) => n.states.map((s) => s.at)))].sort((a, b) => a - b);
}
