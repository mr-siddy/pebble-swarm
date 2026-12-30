import assert from 'node:assert/strict';
import { test } from 'node:test';
import { renderToStaticMarkup } from 'react-dom/server';
import type { Attempt, Card, Evidence, JobDetail } from '../src/data/api';
import { conversation, workingNow } from '../src/data/chat';
import { liveSwarm, readCheck } from '../src/data/live';
import { activeCount, artifactOf, team } from '../src/data/model';
import { sampleSwarm } from '../src/data/sample';
import { stepsOf } from '../src/data/steps';
import { swarmFacts, swarmGraph } from '../src/graph/swarm';

// the client reads its sign-in from there as soon as it is loaded
Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null }, configurable: true });
const { Asked } = await import('../src/mine/Asked');

const at = (s: number) => new Date(Date.UTC(2026, 0, 1) + s * 1000).toISOString();
const attempt = (id: string, over: Partial<Attempt> = {}): Attempt => ({
  id, name: 'Flint', steps: [], kind: 'explore', role: 'work', lane: 0, wave: 0, source: 'claude', state: 'succeeded', started_at: at(10), ended_at: at(60), lost_reason: null,
  parent_digest: null, charged_micros: 0, held_micros: 0, shadow_micros: 0, calls: [], patch_digest: null, ended_by: 'completed', summary: '', error: null, notes: '', ...over,
});
const job = (over: Partial<JobDetail> = {}): JobDetail => ({
  job_id: 'j', name: 'chess', goal: 'Show the moves', kind: 'open', chat_id: 'c', state: 'open', outcome: null, reason: null, strategy: 'orchestrated', created_at: at(0), deadline: at(3600), now: at(100),
  cancel_requested: false, cap: 5_000_000, charged_micros: 0, held_micros: 0, reserve_left_micros: 0, shadow_micros: 0, running_sessions: 0, max_sessions: null, target_ratio: null,
  task_error: null, baseline: { ok: true, check_seconds: 1, visible_tests: 4 }, baseline_at: at(5), frozen_digest: null,
  sources: [{ name: 'claude', kind: 'subscription', agent: 'claude', model: 'm', roles: ['work'], blocked: false }], attempts: [], evidence: [], events: [], ...over,
});
const wish = (n: number, words: string, state: Card['requirements'][number]['state'] = 'proven', over = {}) => ({ n, words, proof: 'test', expect: '', state, why: '', ...over });
const card = (tag: Card['tag'], requirements: Card['requirements'] = [], over: Partial<Card> = {}): Card => ({
  tag, changed: { files: 1, paths: ['a.py'] }, requirements, assumed: [], risks: [], checks: [{ name: 'tests', ok: true, text: '4 pass' }], shots: [], left_out: 0, ...over,
});
const seen = (stage: 'screen' | 'final', verdict: string, stages: Evidence['stages'] = { visible: { tested: true, executed: 4, failures: 0, errors: 0 } }): Evidence => ({ digest: 'aaa', stage, verdict, at: at(stage === 'screen' ? 70 : 90), stages });
const closed = (c: Card | null, over: Partial<JobDetail> = {}) => liveSwarm(job({
  state: 'closed', outcome: 'accepted', reason: 'pass', card: c, frozen_digest: 'aaa', attempts: [attempt('1', { patch_digest: 'aaa', summary: 'Done.' })], evidence: [seen('screen', 'pass'), seen('final', 'pass')], ...over,
}));
const pill = (...a: Parameters<typeof closed>) => { const p = closed(...a).pills[0]; return [p.text, p.tone]; };
const shown = (c: Card, over = {}) => renderToStaticMarkup(<Asked card={c} job="j" {...over} />).replace(/<[^>]+>/g, '|').replace(/\|+/g, '|');

test('the outcome says what the card says, and never more', () => {
  assert.deepEqual(pill(card('proven', [wish(1, 'x')])), ['Proven', 'ok']);
  assert.deepEqual(pill(card('unproven', [wish(1, 'x'), wish(2, 'y', 'unproven'), wish(3, 'z')])), ['1 of 3 unproven', 'warn']);
  assert.deepEqual(pill(card('failed', [wish(1, 'x', 'failed'), wish(2, 'y')]), { outcome: 'rejected', reason: 'rejected:proof' }), ['1 of 2 failed', 'bad']);
  assert.deepEqual(pill(card('failed', [wish(1, 'x')]), { outcome: 'rejected', reason: 'rejected:correctness' }), ['Failed', 'bad']);
  assert.deepEqual(pill(card('unproven', [wish(1, 'x')]), { outcome: 'inconclusive', reason: 'inconclusive' }), ['Proven, but some tests still fail', 'warn']);
  assert.deepEqual(pill(card('ungraded', [wish(1, 'x', 'unproven')]), { outcome: 'inconclusive', reason: 'deadline_passed' }), ['Not checked to the end', 'warn']);
  assert.deepEqual(pill(card('ungraded', [wish(1, 'x', 'unproven')]), { outcome: 'cancelled', reason: 'cancelled' }), ['Cancelled', 'muted']);
});

test('a round of before there were requirements stays as calm as it was', () => {
  assert.deepEqual(pill(card('unproven')), ['Done', 'ok']);
  assert.deepEqual(pill(null), ['Done', 'ok']);
  assert.ok(!/roven|ssumed|Checks/.test(shown(card('unproven'))));
});

test('the card has every part of what was asked, and always what is unproven and assumed', () => {
  const one = shown(card('proven', [wish(1, 'x is 2')]));
  assert.ok(one.includes('|Proven|x is 2|Unproven|nothing|Assumed|nothing|Checks|tests: 4 pass|'), one);
  const many = shown(card('failed', [wish(1, 'show the likely moves', 'failed', { expect: 'three moves' }), wish(2, 'good looking', 'unproven', { proof: 'look', why: 'only you can tell' }), wish(3, 'old settings', 'proven', { proof: 'keeps' })],
    { assumed: ['three are enough'], risks: ['slow'], shots: [{ n: 2, digest: 'd' }], left_out: 2237 }), { chat: true });
  const known = shown(card('unproven', [wish(1, 'x')], { risks: ['Nobody checked it.', 'slow'], known: 1 }));
  assert.ok(known.includes('|Nobody checked it.|slow |(the checker thinks so'), known);
  for (const want of ['|Failed|1|show the likely moves| (expected: three moves)|', '|Unproven|2|good looking| (only you can tell, see the screenshot)|', '|Proven|3|old settings| (still as before)|', '|Assumed|three are enough|',
    '|Risk|slow |(the checker thinks so, no test shows it)|', '2,237 files that git ignores were left out', 'The next message starts without this result.']) assert.ok(many.includes(want), `${want}\n${many}`);
});

test('the sample card is labelled, and shows no real thing', () => {
  const out = renderToStaticMarkup(<Asked card={sampleSwarm.card!} sample />);
  assert.ok(out.includes('<span class="sample">Sample</span>') && !out.includes('<img'));
  assert.equal(stepsOf(sampleSwarm, sampleSwarm.messages.at(-1)!.at, true)[4].state, 'wait');
});

test('what a check says of the new stages', () => {
  assert.equal(readCheck(seen('screen', 'rejected:proof'), false).label, 'Does not do everything that was asked');
  const list = [{ name: 'npm run build', ok: false, before: true }, { name: 'npm run lint', ok: false, before: false }, { name: 'npm test', ok: false, before: true, changed_by_patch: true }];
  assert.equal(readCheck(seen('screen', 'rejected:build', { checks: { list } }), false).why, 'npm run build fails');
  assert.equal(readCheck(seen('screen', 'rejected:build', { app: { started: false } }), false).why, 'starting the app fails');
});

test('the turns that are no agent’s have a place and words, and are not counted', () => {
  const helpers = [
    attempt('2', { name: 'Proof writer', role: 'proof', started_at: at(11), ended_at: at(40), summary: '{"proofs": []}' }),
    attempt('3', { name: 'Put together', role: 'merge', kind: 'merge', source: null, told: { joins: ['aaa', 'bbb'] }, patch_digest: 'ccc', started_at: at(62), ended_at: at(63) }),
    attempt('4', { name: 'Checker', role: 'check', state: 'running', parent_digest: 'ccc', started_at: at(75), ended_at: null }),
  ];
  const ids = ['1', '5', '2', '3', '4'];
  const events = [...ids.map((id, i) => ({ id: i, topic: 'attempt.start', at: at(10 + i), payload: { attempt_id: id } })), ...['2', '3'].map((id, i) => ({ id: 9 + i, topic: 'attempt.succeeded', at: at(64 + i), payload: { attempt_id: id } }))];
  const m = liveSwarm(job({ attempts: [attempt('1', { patch_digest: 'aaa' }), attempt('5', { name: 'Opal', patch_digest: 'bbb' }), ...helpers], events }));
  assert.deepEqual([m.agents.length, team(m.agents).length, activeCount(m), swarmFacts(m, 100).agents, m.pipeline.lanes], [5, 2, 0, 2, '2 agents so far']);
  assert.deepEqual(artifactOf(m, 'p3')!.parents, ['p1', 'p2']);
  assert.equal(workingNow(m), 'Checking the result');
  assert.equal(stepsOf(m, 100, true)[1].says, 'Checking the result');
  const lines = conversation(m).map((e) => ('from' in e ? `${e.from}|${e.to ?? ''}|${e.text}` : e.text));
  for (const want of ['ctl|Proof writer|Write tests for what was asked', 'ctl|Put together|Put the parts together', 'ctl|Checker|Check the result', 'Proof writer||Wrote the proofs']) assert.ok(lines.includes(want), lines.join('\n'));
  assert.ok(!lines.join().includes('proofs"'));       // what it handed in is for the swarm
  assert.equal(swarmGraph(m).nodes.find((n) => n.id === 'Checker')!.about, 'Checks the result');
});
