import type { World, WorldAgent, WorldSwarm } from '../data/api';
import { briefOutcome, strategyName, STRATEGY } from '../data/live';
import { HELPERS } from '../data/model';
import type { Network } from '../data/network';
import type { Policy, Theme } from '../data/types';
import { ELIGIBLE, POLICY_BANDS, POOL_BANDS } from '../data/world';
import { count } from '../lib/format';
import { rng } from '../lib/rng';
import { HUE, type Box, type Graph, type GraphLink, type GraphNode, type Group, type NodeState } from './model';

/*
 * The whole world as a graph: a circle for every swarm, a dot around it for every agent it has. A project's swarm works
 * again with every message you send it.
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
const STRATEGY_HUES: Record<string, string> = { orchestrated: HUE.purple, restarted_solo: HUE.red, independent_branches: HUE.blue, planning_team: HUE.green, adaptive_swarm: HUE.yellow };
const STRATEGIES: Group[] = Object.entries(STRATEGY).map(([id, s]) => ({ id, name: s.name, color: STRATEGY_HUES[id] }));

type Shown = Pick<WorldSwarm, 'state' | 'cancel_requested' | 'outcome' | 'reason' | 'tested' | 'typed'>;
export const swarmResult = (s: Shown) =>
  s.state !== 'closed' ? { text: s.cancel_requested ? 'Cancelling' : s.state === 'grading' ? 'Final check' : 'Working', tone: 'now' } : (briefOutcome(s) ?? { text: s.outcome ?? 'Closed', tone: 'muted' });

const plural = (n: number, one: string, many = one + 's') => `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`;

/** Its agents, without the turns that are no agent's. */
export const teamOf = (s: WorldSwarm): WorldAgent[] => s.agents.filter((a) => !(a.role in HELPERS));

export function worldGraph(w: World, by: ColorBy): Graph {
  const nodes: GraphNode[] = [];
  const links: GraphLink[] = [];
  const boxes = new Map<string, Box>();
  const lastOfRun = new Map<string, string>();
  for (const s of w.swarms) {
    const size = teamOf(s).length;
    const rounds = s.rounds.map((r) => {
      const at = Date.parse(r.created_at);
      const result = swarmResult({ ...r, typed: s.typed });
      return {
        at, end: r.closed_at ? Date.parse(r.closed_at) : r.state === 'closed' ? at : null, says: result.text,
        now: by === 'result' ? 'now' : r.strategy, after: by === 'strategy' ? r.strategy : RESULTS.some((g) => g.id === result.tone) ? result.tone : 'muted',
      };
    });
    const before = s.experiment ? lastOfRun.get(s.experiment) : undefined;
    nodes.push({
      id: s.id, label: s.name, r: 17 + 8 * Math.sqrt(size), near: before,
      about: s.typed ? `${plural(size, 'agent')}, ${plural(rounds.length, 'message')}` : `${plural(size, 'agent')}, ${strategyName(s.strategy).toLowerCase()}`,
      states: rounds.flatMap((r) => [{ at: r.at, group: r.now, busy: true, says: r.end === null ? r.says : 'Working' }, ...(r.end !== null ? [{ at: r.end, group: r.after, says: r.says }] : [])]),
    });
    if (before) links.push({ a: before, b: s.id, kind: 'talk', times: [rounds[0].at] });
    if (s.experiment) lastOfRun.set(s.experiment, s.id);
    for (const a of s.agents) {
      const from = Date.parse(a.started_at);
      const failed = a.state === 'lost' || a.state === 'failed';
      const passed = a.verdict === 'pass';
      const how = failed ? 'Stopped' : passed ? 'Its patch passed the checks' : HELPERS[a.role]?.done ?? (a.patch ? 'Handed in a patch' : a.role === 'route' ? 'Gave out the work' : a.role === 'plan' ? 'Wrote a plan' : 'Finished without a patch');
      const states: NodeState[] = [];
      a.worked.forEach(([began, ended], i) => {
        const start = Date.parse(began);
        const last = i === a.worked.length - 1;
        const to = ended ? Date.parse(ended) : last && a.state === 'running' ? null : start;
        const at = rounds.reduce((k, r, n) => (r.at <= start ? n : k), 0);
        const { end, now, after } = rounds[at];
        states.push({ at: start, group: now, busy: true, says: 'Working' });
        if (to !== null) states.push({ at: to, group: now, hollow: last && failed, says: last ? how : 'Its turn was over' });
        // the dots take their swarm's colour when the round ends, unless they work again in it
        if (end !== null && after !== now && !(Date.parse(a.worked[i + 1]?.[0] ?? '') < end)) states.push({ ...states[states.length - 1], at: Math.max(end, to ?? end), group: after, busy: false });
      });
      nodes.push({ id: a.id, label: a.name, r: passed ? 8 : 5, dot: true, part: true, near: s.id, about: `${a.role in HELPERS ? `${HELPERS[a.role].role} for` : a.role === 'route' ? 'Orchestrator of' : a.role === 'plan' ? 'Planner of' : 'Agent of'} ${s.name}${a.source ? `, on ${a.source}` : ''}`, states });
      links.push({ a: s.id, b: a.id, kind: 'part', times: [from] });
      for (const p of new Set([...a.joins, ...(a.built_on ? [a.built_on] : [])])) links.push({ a: p, b: a.id, kind: 'built', times: [from] });
      if (a.source) {
        const box = boxes.get(a.source) ?? { id: a.source, title: a.source, says: '', links: [] };
        const seen = box.links.find((l) => l.node === s.id);
        if (!seen) box.links.push({ node: s.id, at: from });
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
    for (const a of teamOf(s)) {
      if (Date.parse(a.started_at) > t) continue;
      agents++;
      const [began, ended] = a.worked.filter(([x]) => Date.parse(x) <= t).at(-1) ?? [a.started_at, a.ended_at];
      const last = began === a.worked.at(-1)?.[0];
      const over = ended ? Date.parse(ended) <= t : !(last && a.state === 'running');
      if (!over) working++;
      else if (last && a.verdict === 'pass') passed++;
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
