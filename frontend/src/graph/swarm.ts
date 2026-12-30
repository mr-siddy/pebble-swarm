import { actName, doing, plain, resultAt, statusAt, team, whoName, type SwarmModel } from '../data/model';
import { HUE, LANE_HUES, type Graph, type GraphLink, type GraphNode, type NodeState } from './model';

/*
 * One swarm as a graph: its agents and services, the patches and model calls around each agent,
 * and a line for every pair that exchanged messages. The time is the swarm's own clock, in seconds.
 */

export const SERVICES = 'services';
const DOTS = 40; // of one agent
const half = 0.5; // events and attempts are stamped a moment apart

/** The moments at which `read` gives something new. */
function changes(times: number[], read: (t: number) => NodeState | null): NodeState[] {
  const out: NodeState[] = [];
  let last = '';
  for (const t of times) {
    const s = read(t);
    if (!s) continue;
    const k = `${s.group}${s.busy}${s.hollow}${s.says}`;
    if (k !== last) out.push({ ...s, at: t });
    last = k;
  }
  return out;
}

export function swarmGraph(m: SwarmModel): Graph {
  const clock = [...new Set([
    ...m.messages.map((x) => x.at),
    ...m.agents.flatMap((a) => [a.startSec, a.endSec ?? 0]),
    ...m.artifacts.flatMap((a) => [a.at, a.checkedAt ?? 0]),
  ])].sort((a, b) => a - b);
  const said = new Map<string, number>();
  for (const x of m.messages) for (const id of [x.from, x.to]) said.set(id, (said.get(id) ?? 0) + 1);

  const nodes: GraphNode[] = m.hubs.map((id) => ({
    id, label: m.services[id].name, r: 30 + 4.5 * Math.sqrt(said.get(id) ?? 0), about: m.services[id].what,
    states: [{ at: 0, group: SERVICES }],
  }));
  for (const a of m.agents) {
    nodes.push({
      id: a.id, label: whoName(m, a.id), r: 22 + 5 * Math.sqrt(said.get(a.id) ?? 0), about: a.role,
      states: changes(a.acts?.length ? [...new Set([...clock, ...a.acts.map((x) => x.at)])].sort((x, y) => x - y) : clock, (t) => {
        const s = statusAt(m, a, t);
        return s === 'absent' ? null : { at: t, group: a.lane, busy: s === 'active', hollow: s === 'fenced', says: s === 'active' ? doing(a, t) ?? 'Working' : s === 'fenced' ? 'Stopped' : 'Finished' };
      }),
    });
    let at = a.startSec;
    a.turns.forEach((x, i) => {
      if (x.k === 'flag' || x.k === 'artifact') return;
      at = x.at ?? at;
      if (x.k === 'model' || x.k === 'test')
        nodes.push({ id: `${a.id}/${i}`, label: x.k === 'model' ? 'Model call' : 'Test run', r: 5, dot: true, part: true, near: a.id, about: plain(x.label), states: [{ at, group: a.lane, says: whoName(m, a.id) }] });
      at += x.sec;
    });
    // a dot for each file it touched and each command, however often it came back to it
    const did = new Map<string, NonNullable<typeof a.acts>[number]>();
    for (const x of a.acts ?? []) if (x.kind !== 'say' && !did.has(x.kind + x.text) && did.size < DOTS) did.set(x.kind + x.text, x);
    for (const x of did.values())
      nodes.push({ id: `${a.id}/step-${x.id}`, label: `${actName(x)} ${x.text}`, r: x.kind === 'edit' || x.kind === 'test' ? 7 : 4.5, dot: true, part: true, near: a.id, about: x.detail || undefined, states: [{ at: x.at, group: a.lane, hollow: x.ok === false, says: whoName(m, a.id) }] });
  }
  const known = new Set(nodes.map((n) => n.id));
  const links = new Map<string, GraphLink>();
  const link = (a: string, b: string, kind: GraphLink['kind'], at: number) => {
    if (!known.has(a) || !known.has(b) || a === b) return;
    const k = kind === 'talk' && a > b ? `${kind} ${b} ${a}` : `${kind} ${a} ${b}`;
    const old = links.get(k);
    if (old) old.times.push(at);
    else links.set(k, { a, b, kind, times: [at] });
  };
  for (const a of m.artifacts) {
    const home = a.place === 'field' ? a.by : a.place === 'bridge' ? 'grader' : 'board';
    nodes.push({
      id: a.id, label: a.place === 'bridge' ? 'Finalist' : whoName(m, a.id), r: a.place === 'field' ? 14 : 18, near: home && known.has(home) ? home : undefined, about: plain(a.title),
      states: changes([a.at, ...clock.filter((t) => t > a.at)], (t) => {
        const s = resultAt(a, t);
        return { at: t, group: a.lane ?? SERVICES, hollow: s === 'bad' || s === 'run', says: s === 'run' ? 'Not tested yet' : a.label };
      }),
    });
  }
  for (const a of m.artifacts) known.add(a.id);
  for (const n of nodes) if (n.dot) link(n.near!, n.id, 'part', n.states[0].at);
  for (const a of m.artifacts) {
    if (a.by) link(a.by, a.id, 'part', a.at);
    for (const p of a.parents) link(p, a.id, 'built', a.at);
  }
  for (const x of m.messages) link(x.from, x.to, 'talk', x.at);

  return {
    key: m.key,
    groups: [
      ...m.lanes.map((l, i) => ({ id: l.id, name: l.name, color: LANE_HUES[i % LANE_HUES.length] })).filter((g) => nodes.some((n) => n.states.some((s) => s.group === g.id))),
      { id: SERVICES, name: 'Swarm services', color: HUE.grey },
    ],
    nodes: nodes.filter((n) => n.states.length > 0),
    links: [...links.values()],
    boxes: m.machines.filter((x) => x.serves.length > 0).map((x) => ({
      id: x.id, title: x.id, says: x.kind,
      links: x.serves.flatMap((id) => {
        const a = m.agents.find((k) => k.id === id);
        return a ? [{ node: id, at: a.startSec + half }] : [];
      }),
    })),
  };
}

/** How many of each there are at a moment, for the sentence under the title. */
export function swarmFacts(m: SwarmModel, t: number) {
  return {
    agents: team(m.agents).filter((a) => statusAt(m, a, t) !== 'absent').length,
    working: team(m.agents).filter((a) => statusAt(m, a, t) === 'active').length,
    messages: m.messages.filter((x) => x.at <= t).length,
    patches: m.artifacts.filter((a) => a.place === 'field' && a.at <= t).length,
    passed: m.artifacts.filter((a) => a.place === 'field' && a.at <= t && resultAt(a, t) === 'ok').length,
  };
}
