import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Attempt, Evidence, JobBrief, JobDetail } from '../src/data/api';
import { conversation, workingNow } from '../src/data/chat';
import { briefOutcome, liveSwarm } from '../src/data/live';
import { stepsOf } from '../src/data/steps';

const at = (s: number) => new Date(Date.UTC(2026, 0, 1) + s * 1000).toISOString();
const attempt = (id: string, over: Partial<Attempt> = {}): Attempt => ({
  id, name: 'Flint', steps: [], kind: 'explore', role: 'work', lane: 0, wave: 0, source: 'claude', state: 'succeeded', started_at: at(10), ended_at: at(60), lost_reason: null,
  parent_digest: null, charged_micros: 0, held_micros: 0, shadow_micros: 0, calls: [], patch_digest: 'aaa', ended_by: 'completed', summary: 'I wrote hello.py.', error: null, notes: '# Notes', ...over,
});
const ev = (stage: 'screen' | 'final', verdict: string, s: number, visible = {}): Evidence => ({ digest: 'aaa', stage, verdict, at: at(s), stages: stage === 'screen' ? { visible } : {} });
type Events = JobDetail['events'];
const started: Events = [{ id: 1, topic: 'job.created', at: at(0), payload: {} }, { id: 2, topic: 'attempt.start', at: at(10), payload: { attempt_id: '1', hold_micros: 1_500_000 } }];
const handedIn: Events = [...started, { id: 3, topic: 'attempt.succeeded', at: at(60), payload: { attempt_id: '1' } }];
const job = (over: Partial<JobDetail> = {}): JobDetail => ({
  job_id: 'j', name: 'write-hello', goal: 'Write hello', kind: 'open', chat_id: 'c', state: 'open', outcome: null, reason: null, strategy: 'restarted_solo', created_at: at(0), deadline: at(3600), now: at(100),
  cancel_requested: false, cap: 5_000_000, charged_micros: 0, held_micros: 0, reserve_left_micros: 0, shadow_micros: 0, running_sessions: 0, max_sessions: 4, target_ratio: null,
  task_error: null, baseline: { ok: true, check_seconds: 1, visible_tests: 0 }, baseline_at: at(5), frozen_digest: null,
  sources: [{ name: 'claude', kind: 'subscription', agent: 'claude', model: 'm', roles: ['work'], blocked: false }], attempts: [], evidence: [], events: started.slice(0, 1), ...over,
});
const closed = (outcome: string, visible: object, over: Partial<JobDetail> = {}) => job({
  state: 'closed', outcome, reason: 'pass', frozen_digest: 'aaa', attempts: [attempt('1')], evidence: [ev('screen', 'pass', 70, visible), ev('final', 'pass', 90)],
  events: [...handedIn, { id: 4, topic: 'job.state', at: at(80), payload: { to: 'grading' } }, { id: 5, topic: 'job.closed', at: at(95), payload: {} }], ...over,
});

test('an agent speaks only when it has handed in its work, in its own words', () => {
  const running = liveSwarm(job({ attempts: [attempt('1', { state: 'running', ended_at: null, patch_digest: null, summary: '', notes: '' })], events: started }));
  assert.deepEqual(conversation(running).map((e) => e.k), ['line']);
  assert.equal(conversation(running)[0].text, 'Work on the task from the project as it is');
  assert.equal(workingNow(running), 'Flint is working');
  const said = conversation(liveSwarm(closed('accepted', { tested: true, executed: 2, failures: 0 }))).find((e) => e.k === 'said');
  assert.deepEqual(said && said.k === 'said' && [said.who, said.text, said.patch, said.notes], ['Flint', 'I wrote hello.py.', 'p1', '# Notes']);
});

test('a typed task never claims hidden tests', () => {
  const m = liveSwarm(closed('accepted', { tested: true, executed: 2, failures: 0 }));
  assert.equal(m.pills[0].text, 'Done');
  assert.ok(m.headline?.includes('2 tests'));
  const words = JSON.stringify([conversation(m), stepsOf(m, 95, true), m.artifacts, m.pipeline]);
  assert.ok(!/hidden/.test(words), words);
});

test('a result nobody tested says so everywhere', () => {
  const m = liveSwarm(closed('accepted', { tested: false, executed: 0 }));
  assert.deepEqual([m.pills[0].text, m.pills[0].tone], ['Done, untested', 'warn']);
  assert.equal(m.artifacts.find((a) => a.id === 'p1')?.label, 'Not tested');
  const steps = stepsOf(m, 95, true);
  assert.notEqual(steps[2].state, 'ok');
  assert.ok(!/pass/i.test(steps[2].says), steps[2].says);
  assert.ok(!conversation(m).some((e) => /passes/.test(e.text)), JSON.stringify(conversation(m)));
  const brief = (over: Partial<JobBrief>) => briefOutcome({ typed: true, outcome: 'accepted', tested: null, ...over } as JobBrief)?.text;
  assert.equal(brief({ tested: false }), 'Done, untested');
  assert.equal(brief({ tested: true }), 'Done');
  assert.equal(brief({ outcome: 'no_candidate', reason: 'answered' }), 'Answered');
  assert.equal(brief({ typed: false }), 'Accepted');
});

test('a question is answered, not failed', () => {
  const m = liveSwarm(job({ state: 'closed', outcome: 'no_candidate', reason: 'answered', attempts: [attempt('1', { patch_digest: null, summary: 'It prints hi.' })], events: [...handedIn, { id: 5, topic: 'job.closed', at: at(95), payload: {} }] }));
  assert.equal(m.pills[0].text, 'Answered');
  assert.equal(conversation(m).at(-1)?.text, 'It prints hi.');
});
