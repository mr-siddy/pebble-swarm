import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Round, World, WorldAgent, WorldSwarm } from '../src/data/api';
import { statusAt } from '../src/data/model';
import { generateNetwork } from '../src/data/network';
import { sampleSwarm } from '../src/data/sample';
import { fitTo, panBy, toScreen, toWorld, zoomAt } from '../src/graph/camera';
import { countAt, groupCounts, stateAt, type Graph } from '../src/graph/model';
import { boundsOf, layout, type Layout } from '../src/graph/embed';
import { mist, pale, shares } from '../src/graph/rail';
import { swarmFacts, swarmGraph } from '../src/graph/swarm';
import { moments, networkFacts, networkGraph, worldFacts, worldGraph } from '../src/graph/world';

const at = (min: number) => new Date(Date.UTC(2026, 11, 20, 10, min)).toISOString();
const agent = (id: string, over: Partial<WorldAgent> = {}): WorldAgent => {
  const a = { id, name: 'Flint', role: 'work' as const, source: 'my-api', state: 'succeeded' as const, started_at: at(1), ended_at: at(5), patch: true, verdict: 'pass', built_on: null, joins: [], attempt_id: id, job_id: '', turns: 1, ...over };
  return { worked: [[a.started_at, a.ended_at]], ...a };
};
const round = (id: string, over: Partial<Round> = {}): Round => ({
  job_id: id, text: 'Do it', state: 'closed', outcome: 'accepted', reason: null, strategy: 'adaptive_swarm', created_at: at(0), closed_at: at(10), tested: null, cancel_requested: false, ...over,
});
/** With one round, unless it is given more. */
const swarm = (id: string, over: Partial<WorldSwarm> = {}): WorldSwarm => {
  const { text: _, ...first } = round(id);
  const s = { id, ...first, name: `task-${id}`, folder: null, spent_micros: 0, typed: false, chat_id: null, experiment: null, agents: [], ...over };
  return { rounds: [round(s.job_id, { state: s.state, outcome: s.outcome, strategy: s.strategy, created_at: s.created_at, closed_at: s.closed_at })], ...s };
};
const world = (...swarms: WorldSwarm[]): World => ({ now: at(30), total: swarms.length, swarms });
const many = (n: number, agents = 6) => world(...Array.from({ length: n }, (_, i) => swarm(`s${i}`, {
  outcome: i % 3 ? 'accepted' : 'rejected', agents: Array.from({ length: agents }, (_, k) => agent(`s${i}-${k}`, { built_on: k > 1 ? `s${i}-${k - 1}` : null })),
})));

const overlaps = (l: Layout) => {
  const p = [...l.places.values()].sort((a, b) => a.x - b.x);
  let bad = 0;
  for (let i = 0; i < p.length; i++)
    for (let j = i + 1; j < p.length && p[j].x - p[i].x < 200; j++) if (Math.hypot(p[i].x - p[j].x, p[i].y - p[j].y) < p[i].r + p[j].r - 1e-6) bad++;
  return bad;
};
const whole = (g: Graph) => {
  const ids = new Set(g.nodes.map((n) => n.id));
  assert.equal(ids.size, g.nodes.length, 'every id is used once');
  const groups = new Set(g.groups.map((x) => x.id));
  for (const n of g.nodes) {
    assert.ok(n.states.length > 0);
    n.states.forEach((s, i) => { assert.ok(groups.has(s.group), s.group); assert.ok(i === 0 || s.at >= n.states[i - 1].at, 'in time order'); });
    if (n.near) assert.ok(ids.has(n.near));
  }
  for (const l of g.links) assert.ok(ids.has(l.a) && ids.has(l.b) && l.times.length > 0, `${l.a} ${l.b}`);
  for (const b of g.boxes) for (const l of b.links) assert.ok(ids.has(l.node));
};

test('one swarm: every agent, patch and message is in the graph, and nothing else', () => {
  const m = sampleSwarm;
  const g = swarmGraph(m);
  whole(g);
  for (const x of [...m.agents, ...m.artifacts]) assert.ok(g.nodes.some((n) => n.id === x.id), x.id);
  const talk = g.links.filter((l) => l.kind === 'talk').reduce((a, l) => a + l.times.length, 0);
  assert.equal(talk, m.messages.filter((x) => x.from !== x.to).length);
  assert.equal(g.nodes.filter((n) => n.dot).length, m.agents.flatMap((a) => a.turns).filter((t) => t.k === 'model' || t.k === 'test').length);
});

test('one swarm: at every message, each agent is shown as the swarm records it', () => {
  const m = sampleSwarm;
  const g = swarmGraph(m);
  for (const x of m.messages)
    for (const a of m.agents) {
      const s = stateAt(g.nodes.find((n) => n.id === a.id)!, x.at);
      const want = statusAt(m, a, x.at);
      assert.equal(s ? (s.busy ? 'active' : s.hollow ? 'fenced' : 'done') : 'absent', want, `${a.id} at ${x.at}`);
    }
  assert.equal(swarmFacts(m, Infinity).agents, m.agents.length);
  assert.equal(swarmFacts(m, -1).agents, 0);
});

test('the world: a swarm works first, then takes the colour of its result, and its agents with it', () => {
  const g = worldGraph(world(swarm('a', { agents: [agent('a1'), agent('a2', { state: 'lost', patch: false, verdict: null, built_on: 'a1' })] }), swarm('b', { state: 'open', outcome: null, closed_at: null, agents: [agent('b1', { state: 'running', ended_at: null, patch: false, verdict: null })] })), 'result');
  whole(g);
  const get = (id: string, min: number) => stateAt(g.nodes.find((n) => n.id === id)!, Date.parse(at(min)));
  assert.equal(get('a', -1), null);
  assert.deepEqual([get('a', 3)!.group, get('a', 3)!.busy], ['now', true]);
  assert.deepEqual([get('a', 20)!.group, !!get('a', 20)!.busy], ['ok', false]);
  assert.deepEqual([get('a1', 7)!.group, !!get('a1', 7)!.busy, get('a1', 20)!.group], ['now', false, 'ok']);
  assert.equal(get('a2', 20)!.hollow, true);
  assert.deepEqual([get('b', 20)!.group, get('b1', 20)!.busy], ['now', true]);
  assert.ok(g.links.some((l) => l.kind === 'built' && l.a === 'a1' && l.b === 'a2'));
  assert.deepEqual(worldFacts(world(swarm('a', { agents: [agent('a1')] })), Date.parse(at(3))), { swarms: 1, agents: 1, passed: 0, working: 1 });
  assert.equal([...groupCounts(g, Infinity).values()].reduce((a, b) => a + b), g.nodes.length);
});

test('the proof writer, the checker and what code put together are shown, but are no agents of the team', () => {
  const w = world(swarm('s', { typed: true, chat_id: 's', agents: [agent('a'), agent('p', { name: 'Proof writer', role: 'proof', patch: false, verdict: null }), agent('m', { name: 'Put together', role: 'merge', source: null, joins: ['a'] }),
    agent('c', { name: 'Checker', role: 'check', patch: false, verdict: null, built_on: 'm', state: 'running', ended_at: null })] }));
  const g = worldGraph(w, 'result');
  const of = (id: string) => g.nodes.find((n) => n.id === id)!;
  assert.equal(of('s').about, '1 agent, 1 message');
  assert.deepEqual(['p', 'm', 'c'].map((id) => of(id).about), ['Writes the proofs for task-s, on my-api', 'Puts the parts together for task-s', 'Checks the result for task-s, on my-api']);
  assert.ok(of('p').states.some((s) => s.says === 'Wrote the proofs'));
  const facts = worldFacts(w, Date.parse(w.now));
  assert.deepEqual([facts.agents, facts.working], [1, 0]);
});

test('the world: only recorded links join swarms', () => {
  const g = worldGraph(world(swarm('a', { chat_id: 'c' }), swarm('x'), swarm('b', { chat_id: 'd' }), swarm('r1', { experiment: 'Night' }), swarm('r2', { experiment: 'Night' })), 'strategy');
  whole(g);
  assert.deepEqual(g.links.map((l) => [l.a, l.b]), [['r1', 'r2']]);
  // a strategy this page does not know is still drawn
  whole(worldGraph(world(swarm('a', { strategy: 'from_the_future' })), 'strategy'));
  assert.equal(worldGraph(world(), 'result').nodes.length, 0);
});

test('the world: a project is one circle, which works again with every message', () => {
  const flint = agent('flint', { state: 'running', ended_at: null, patch: false, verdict: null, turns: 2, worked: [[at(1), at(5)], [at(21), null]] });
  const opal = agent('opal', { name: 'Opal' });
  const s = swarm('p', { job_id: 'two', chat_id: 'p', typed: true, strategy: 'orchestrated', state: 'open', outcome: null, closed_at: null, agents: [flint, opal],
    rounds: [round('one', { strategy: 'orchestrated', tested: true }), round('two', { strategy: 'orchestrated', state: 'open', outcome: null, created_at: at(20), closed_at: null })] });
  const g = worldGraph(world(s), 'result');
  whole(g);
  assert.deepEqual(g.nodes.map((n) => n.id), ['p', 'flint', 'opal'], 'an agent that comes back is the same one');
  assert.equal(g.nodes[0].about, '2 agents, 2 messages');
  const get = (id: string, min: number) => stateAt(g.nodes.find((n) => n.id === id)!, Date.parse(at(min)))!;
  assert.deepEqual([3, 15, 25].map((t) => [get('p', t).group, !!get('p', t).busy]), [['now', true], ['ok', false], ['now', true]]);
  assert.deepEqual([3, 7, 15, 25].map((t) => [get('flint', t).group, !!get('flint', t).busy]), [['now', true], ['now', false], ['ok', false], ['now', true]]);
  assert.deepEqual([get('opal', 25).group, !!get('opal', 25).busy], ['ok', false], 'who has nothing to do keeps the colour');
  assert.deepEqual([3, 15, 25].map((t) => worldFacts(world(s), Date.parse(at(t))).working), [2, 0, 1]);
  whole(worldGraph(world(s), 'strategy'));
});

test('no two circles overlap, and the same graph always looks the same', () => {
  for (const g of [swarmGraph(sampleSwarm), worldGraph(world(swarm('a')), 'result'), worldGraph(many(60), 'result'), worldGraph(many(3, 50), 'strategy')]) {
    const l = layout(g);
    assert.equal(l.places.size, g.nodes.length);
    assert.equal(overlaps(l), 0, g.key);
    assert.deepEqual([...layout(g).places], [...l.places]);
    for (const v of Object.values(boundsOf(l))) assert.ok(Number.isFinite(v));
  }
});

test('when a graph grows, what was there gives way only a little', () => {
  const before = many(40);
  const l = layout(worldGraph(before, 'result'));
  const grown = { ...before, swarms: [...before.swarms, swarm('new', { state: 'open', outcome: null, closed_at: null, agents: [agent('n1')] }), swarm('new2', { agents: [agent('n2')] })] };
  const l2 = layout(worldGraph(grown, 'result'), l);
  assert.equal(l2.places.size, l.places.size + 4);
  assert.equal(overlaps(l2), 0);
  const b = boundsOf(l);
  const moved = [...l.places].map(([id, p]) => { const q = l2.places.get(id)!; return Math.hypot(q.x - p.x, q.y - p.y) / (b.x1 - b.x0); }).sort((x, y) => x - y);
  console.log(`  moved: half less than ${(moved[moved.length >> 1] * 100).toFixed(1)}% of the width, the most ${(moved.at(-1)! * 100).toFixed(1)}%`);
  assert.ok(moved[moved.length >> 1] < 0.02 && moved.at(-1)! < 0.12);
});

test('colour has no say in where things are', () => {
  const w = many(20);
  const l = layout(worldGraph(w, 'result'));
  assert.equal(layout(worldGraph(w, 'strategy'), l), l, 'another colouring moves nothing');
  const ended = { ...w, swarms: w.swarms.map((s) => ({ ...s, outcome: 'rejected' })) };
  assert.equal(layout(worldGraph(ended, 'result'), l), l, 'nor does a result');
});

test('what is joined is closer together than what is not', () => {
  const g = swarmGraph(sampleSwarm);
  const l = layout(g);
  const far = (a: string, b: string) => { const p = l.places.get(a)!, q = l.places.get(b)!; return Math.hypot(p.x - q.x, p.y - q.y); };
  const mean = (x: number[]) => x.reduce((a, b) => a + b, 0) / x.length;
  const all = g.nodes.flatMap((a, i) => g.nodes.slice(i + 1).map((b) => far(a.id, b.id)));
  assert.ok(mean(g.links.map((x) => far(x.a, x.b))) < mean(all) * 0.7);
});

test('the sample network of 8,000 is laid out in well under a few seconds', () => {
  const net = generateNetwork();
  const g = networkGraph(net);
  whole(g);
  // what the title says counts along with the picture, and ends at the whole
  const [early, late] = [networkFacts(net, g, moments(g)[0]), networkFacts(net, g, Infinity)];
  assert.ok(early.swarms < 5 && early.sessions < late.sessions / 10);
  assert.deepEqual([late.swarms, late.sessions, late.days], [net.swarms.length, net.swarms.reduce((a, s) => a + s.sessions, 0), 30]);
  const t0 = performance.now();
  const l = layout(g);
  const ms = performance.now() - t0;
  console.log(`  ${g.nodes.length} circles, ${g.links.length} lines, ${Math.round(ms)} ms`);
  assert.equal(overlaps(l), 0);
  assert.ok(ms < 4000, `${ms} ms`);
  const m = moments(g);
  assert.ok(m.every((x, i) => i === 0 || x > m[i - 1]));
  assert.equal(countAt([1, 2, 3], 2), 2);
});

test('the anchors: bars share the row by count, and every name has room', () => {
  const near = (a: number, b: number) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
  const sum = (x: number[]) => x.reduce((a, b) => a + b, 0);
  const w = shares([3975, 2343, 967, 481], [60, 130, 70, 100], 1000, 20);
  near(sum(w), 940);
  near(w[0] / w[1], 3975 / 2343);
  const few = shares([500, 1, 1], [40, 90, 90], 600, 10);
  near(sum(few), 580);
  assert.deepEqual(few.slice(1), [90, 90]);
  near(sum(shares([5, 5], [300, 100], 210, 10)), 200); // a narrow screen: the names are cut short instead
  assert.deepEqual(shares([], [], 500), []);
  near(shares([7], [40], 500)[0], 500);
  assert.ok(pale(9) > pale(900) && mist(4) === 0 && mist(8000) > 0.5 && mist(1e9) < 1);
});

test('the anchors: agents and model calls hang from their own circle, not from a bar', () => {
  const g = worldGraph(many(3, 5), 'result');
  assert.equal([...groupCounts(g, Infinity, (n) => !n.part).values()].reduce((a, b) => a + b), 3);
  const s = swarmGraph(sampleSwarm);
  assert.ok(s.nodes.filter((n) => n.dot).every((n) => n.part));
  // what they run on has no say in where they are
  assert.deepEqual([...layout({ ...s, boxes: [] }).places], [...layout(s).places]);
});

test('the camera: zooming keeps what is under the pointer, dragging moves by exactly as much', () => {
  const size = { w: 1200, h: 700 };
  const cam = { x: 40, y: -20, k: 0.8 };
  const p = { x: 300, y: 500 };
  const under = toWorld(cam, size, p);
  const near = toScreen(zoomAt(cam, size, p, 2.5), size, under);
  assert.ok(Math.hypot(near.x - p.x, near.y - p.y) < 1e-6);
  const moved = toScreen(panBy(cam, 30, -12), size, under);
  assert.ok(Math.hypot(moved.x - 330, moved.y - 488) < 1e-6);
  const inset = { left: 20, right: 260, top: 110, bottom: 130 };
  const b = { x0: -500, x1: 700, y0: -300, y1: 200 };
  const f = fitTo(b, size, inset);
  const a = toScreen(f, size, { x: b.x0, y: b.y0 });
  const z = toScreen(f, size, { x: b.x1, y: b.y1 });
  assert.ok(a.x >= inset.left - 1e-6 && a.y >= inset.top - 1e-6 && z.x <= size.w - inset.right + 1e-6 && z.y <= size.h - inset.bottom + 1e-6);
});
