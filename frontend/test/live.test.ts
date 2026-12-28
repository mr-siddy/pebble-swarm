import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Act, Attempt, Evidence, JobDetail } from '../src/data/api';
import { liveSwarm, readCheck } from '../src/data/live';
import { agentOf, artifactOf, doing, statusAt, whoName } from '../src/data/model';
import { swarmGraph } from '../src/graph/swarm';
import { sampleSwarm } from '../src/data/sample';
import { layoutOf } from '../src/mine/layout';

const at = (s: number) => new Date(Date.UTC(2026, 0, 1) + s * 1000).toISOString();
const NAMES = ['Flint', 'Opal', 'Jasper', 'Slate'];
const attempt = (id: string, over: Partial<Attempt> = {}): Attempt => ({
  id, name: NAMES[Number(id) - 1], steps: [], kind: 'explore', role: 'work', lane: 0, wave: 0, source: 'claude', state: 'succeeded', started_at: at(10), ended_at: at(60), lost_reason: null,
  parent_digest: null, charged_micros: 100_000, held_micros: 0, shadow_micros: 0, calls: [], patch_digest: null, ended_by: 'completed', summary: '', error: null, notes: '', ...over,
});
const screen = (digest: string, verdict: string, stages: Evidence['stages'], s = 70): Evidence => ({ digest, stage: 'screen', verdict, at: at(s), stages });
const job = (over: Partial<JobDetail> = {}): JobDetail => ({
  job_id: 'j', name: 'demo', goal: 'Fix it', kind: 'bugfix', state: 'open', outcome: null, reason: null, strategy: 'adaptive_swarm', created_at: at(0), deadline: at(3600), now: at(100),
  cancel_requested: false, cap: 5_000_000, charged_micros: 0, held_micros: 0, reserve_left_micros: 1_000_000, shadow_micros: 0, running_sessions: 0, max_sessions: 6, target_ratio: null,
  task_error: null, baseline: { ok: true, check_seconds: 1, visible_tests: 5 }, baseline_at: at(5), frozen_digest: null,
  sources: [{ name: 'claude', kind: 'api', agent: 'claude', model: 'm', roles: ['work', 'plan'], blocked: false }], attempts: [], evidence: [],
  events: [{ id: 1, topic: 'job.created', at: at(0), payload: {} }], ...over,
});

test('a job with nothing in it yet still makes a world', () => {
  for (const strategy of ['orchestrated', 'restarted_solo', 'independent_branches', 'planning_team', 'adaptive_swarm']) {
    const m = liveSwarm(job({ strategy, baseline: null, baseline_at: null, events: [], sources: [] }));
    assert.equal(m.messages.length, 1);
    assert.ok(m.lanes.length >= 1 && m.lanes.length <= 4);
    assert.equal(new Set(m.lanes.map((l) => l.slot)).size, m.lanes.length);
    layoutOf(m);
  }
});

test('patches: one per digest, linked to what they started from', () => {
  const m = liveSwarm(job({
    attempts: [
      attempt('1', { patch_digest: 'aaa', ended_at: at(80) }),
      attempt('2', { lane: 1, patch_digest: 'bbb', ended_at: at(50) }),
      attempt('3', { parent_digest: 'bbb', patch_digest: 'ccc', started_at: at(90), ended_at: at(99) }),
      attempt('4', { lane: 1, patch_digest: 'aaa', started_at: at(91), ended_at: at(99) }),
    ],
    evidence: [screen('bbb', 'pass', { visible: { executed: 5, failures: 0, errors: 0 } })],
  }));
  assert.deepEqual(m.artifacts.map((a) => [a.id, a.by, a.lane, a.parents[0]]), [
    ['base', undefined, null, undefined], ['p1', 'Opal', 'new', 'base'], ['p2', 'Flint', 'improve', 'base'], ['p3', 'Jasper', 'improve', 'p1'],
  ]);
  assert.equal(artifactOf(m, 'p1')!.tests, '5/5');
  assert.equal(artifactOf(m, 'p2')!.status, 'run');
  assert.equal(agentOf(m, 'Jasper')!.shape, 'diamond');
  // the lineage of 'improve' brings in p1 from the other community, because p3 started from it
  const nodes = m.lanes.find((l) => l.id === 'improve')!.nodes;
  assert.deepEqual(new Set(nodes.map((n) => n.id)), new Set(['base', 'p1', 'p2', 'p3']));
  assert.equal(new Set(nodes.map((n) => `${n.col},${n.row}`)).size, nodes.length, 'cards never overlap');
});

test('parts that are put together, by an agent that changes nothing or something', () => {
  for (const whole of ['whole', 'both']) {
    const m = liveSwarm(job({ strategy: 'orchestrated', frozen_digest: whole, attempts: [
      attempt('1', { patch_digest: 'aaa', ended_at: at(50) }), attempt('2', { patch_digest: 'bbb', ended_at: at(55) }),
      attempt('3', { patch_digest: whole, parent_digest: 'whole', told: { joins: ['aaa', 'bbb'] }, started_at: at(60), ended_at: at(80) }),
    ] }));
    assert.deepEqual(artifactOf(m, 'p3')!.parents, ['p1', 'p2']);
    assert.ok(m.agents[2].facts.some(([k, v]) => k === 'Started from' && v === 'p1 and p2'));
    layoutOf(m);
  }
  // nobody made what it started from but the agent itself
  assert.deepEqual(artifactOf(liveSwarm(job({ attempts: [attempt('1', { patch_digest: 'aaa', parent_digest: 'aaa' })] })), 'p1')!.parents, ['base']);
});

test('adding work never moves what already stands', () => {
  const two = [attempt('1', { patch_digest: 'a' }), attempt('2', { patch_digest: 'b', started_at: at(61), ended_at: at(65) })];
  const before = layoutOf(liveSwarm(job({ attempts: two })));
  const after = layoutOf(liveSwarm(job({ attempts: [...two, attempt('3', { state: 'running', started_at: at(66), ended_at: null })] })));
  assert.deepEqual(after.agentXZ('Opal'), before.agentXZ('Opal'));
  assert.equal(after.ground, before.ground);
  for (const a of before.artifacts) assert.deepEqual([a.x, a.z], (({ x, z }) => [x, z])(after.artifacts.find((b) => b.id === a.id)!));
});

test('agents: running, finished, stopped on purpose, and lost', () => {
  const m = liveSwarm(job({ attempts: [
    attempt('1', { state: 'running', ended_at: null, ended_by: null }), attempt('2'),
    attempt('3', { state: 'lost', lost_reason: 'superseded' }), attempt('4', { state: 'lost', lost_reason: 'lease_expired' }),
  ] }));
  assert.deepEqual(m.agents.map((a) => a.status), ['active', 'done', 'done', 'fenced']);
  assert.equal(statusAt(m, m.agents[1], 5), 'absent');
  assert.equal(statusAt(m, m.agents[1], 30), 'active');
  assert.equal(statusAt(m, m.agents[3], 60), 'fenced');
  assert.ok(m.agents[3].stopped && !m.agents[2].stopped);
});

test('a check says what was measured, and nothing when nothing was', () => {
  assert.equal(readCheck(undefined, true).status, 'run');
  assert.equal(readCheck(undefined, false).label, 'Not tested');
  assert.deepEqual(readCheck(screen('x', 'rejected:correctness', { visible: { executed: 5, failures: 2, errors: 1, reason: '2 failed' } }), true), { status: 'bad', label: 'Fails tests', ratio: undefined, tests: '2/5', why: '2 failed' });
  assert.equal(readCheck(screen('x', 'rejected:perf', { perf: { median_ratio: 0.95 } }), true).label, 'Below target');
  assert.equal(readCheck(screen('x', 'rejected:build', {}), true).tests, 'not run');
});

test('a closed job: finalist on the bridge, decision and reason in words', () => {
  const m = liveSwarm(job({
    state: 'closed', outcome: 'accepted', frozen_digest: 'aaa', attempts: [attempt('1', { patch_digest: 'aaa' })],
    evidence: [screen('aaa', 'pass', {}), { digest: 'aaa', stage: 'final', verdict: 'pass', at: at(90), stages: {} }],
    events: [{ id: 1, topic: 'job.created', at: at(0), payload: {} }, { id: 2, topic: 'job.state', at: at(80), payload: { to: 'grading' } }, { id: 3, topic: 'job.closed', at: at(120), payload: {} }],
  }));
  assert.equal(m.open, false);
  assert.deepEqual(m.finalist, { id: 'final', tag: 'accepted' });
  assert.equal(artifactOf(m, 'final')!.place, 'bridge');
  assert.equal(m.pipeline.gradeLane, 'improve');
  assert.equal(m.job.elapsedMin, 2);
  assert.match(m.messages.at(-1)!.text, /accepted/);
  const cancelled = liveSwarm(job({ state: 'closed', outcome: 'cancelled', reason: 'cancelled' }));
  assert.match(cancelled.headline!, /You cancelled/);
});

test('subscription agents: one block of work, never a made-up call', () => {
  const m = liveSwarm(job({ sources: [{ name: 'claude', kind: 'subscription', agent: 'claude', model: 'm', roles: ['work'], blocked: false }], attempts: [attempt('1', { charged_micros: 0, shadow_micros: 5 })], shadow_micros: 5 }));
  assert.deepEqual(m.agents[0].turns.map((t) => t.k), ['work', 'flag']);
  assert.equal(m.job.settledMicros, 0);
});

test('the sample keeps its figures', () => {
  assert.equal(sampleSwarm.agents.length, 7);
  assert.equal(sampleSwarm.agents.filter((a) => a.status === 'active').length, 1);
  assert.equal(sampleSwarm.artifacts.length, 8);
  layoutOf(sampleSwarm);
});

test('an agent has a name of its own, and its details say which login it uses', () => {
  const m = liveSwarm(job({ sources: [{ name: 'claude-2', kind: 'subscription', agent: 'claude', model: 'm', roles: ['work'], blocked: false }], attempts: [attempt('1', { source: 'claude-2' })] }));
  assert.equal(whoName(m, m.agents[0].id), 'Flint');
  assert.deepEqual(m.agents[0].runsOn, [['Login', 'claude-2'], ['Program', 'Claude Code'], ['Model', 'm']]);
});

test('what an agent does is told step by step, at the moment of the replay', () => {
  const step = (id: number, over: Partial<Act>): Act => ({ id, kind: 'read', text: 'a.py', detail: '', ok: true, started_at: at(10 + id), ended_at: at(11 + id), ...over });
  const m = liveSwarm(job({ attempts: [attempt('1', { state: 'running', ended_at: null, steps: [
    step(1, {}), step(2, { kind: 'edit', detail: '+2 −1' }), step(3, { kind: 'edit' }), step(4, { kind: 'say', text: 'Almost.' }), step(5, { kind: 'test', text: 'pytest -q', ok: null, ended_at: null }),
  ] })] }));
  const [a] = m.agents;
  assert.equal(doing(a, Infinity), 'Testing with pytest -q');
  assert.equal(doing(a, 12.5), 'Editing a.py');
  assert.equal(doing(a, 5), undefined);
  const g = swarmGraph(m);
  assert.deepEqual(g.nodes.filter((n) => n.dot).map((n) => n.label), ['Read a.py', 'Edited a.py', 'Testing with pytest -q']);
  assert.equal(g.nodes.find((n) => n.id === 'Flint')!.states.at(-1)!.says, 'Testing with pytest -q');
});
