import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Attempt, Evidence, JobBrief, JobDetail } from '../src/data/api';
import { liveSwarm } from '../src/data/live';
import { sampleSwarm } from '../src/data/sample';
import { stepsOf, stepsOfBrief } from '../src/data/steps';

const at = (s: number) => new Date(Date.UTC(2026, 0, 1) + s * 1000).toISOString();
const attempt = (id: string, over: Partial<Attempt> = {}): Attempt => ({
  id, steps: [], kind: 'explore', role: 'work', lane: 0, wave: 0, source: 'claude', state: 'succeeded', started_at: at(10), ended_at: at(60), lost_reason: null,
  parent_digest: null, charged_micros: 0, held_micros: 0, shadow_micros: 0, calls: [], patch_digest: null, ended_by: 'completed', summary: '', error: null, notes: '', ...over,
});
const check = (digest: string, stage: string, verdict: string, s: number): Evidence => ({ digest, stage, verdict, at: at(s), stages: {} }) as Evidence;
const job = (over: Partial<JobDetail> = {}): JobDetail => ({
  job_id: 'j', name: 'demo', goal: 'Fix it', kind: 'bugfix', state: 'open', outcome: null, reason: null, strategy: 'adaptive_swarm', created_at: at(0), deadline: at(3600), now: at(100),
  cancel_requested: false, cap: 5_000_000, charged_micros: 0, held_micros: 0, reserve_left_micros: 0, shadow_micros: 0, running_sessions: 0, max_sessions: 6, target_ratio: null,
  task_error: null, baseline: { ok: true, check_seconds: 1, visible_tests: 5 }, baseline_at: at(5), frozen_digest: null,
  sources: [{ name: 'claude', kind: 'api', agent: 'claude', model: 'm', roles: ['work'], blocked: false }], attempts: [], evidence: [],
  events: [{ id: 1, topic: 'job.created', at: at(0), payload: {} }], ...over,
});
const states = (d: JobDetail, t: number, ended: boolean) => stepsOf(liveSwarm(d), t, ended).map((s) => s.state).join(' ');
const closing = (outcome: string, extra: JobDetail['events'] = []): Partial<JobDetail> => ({
  state: 'closed', outcome, events: [{ id: 1, topic: 'job.created', at: at(0), payload: {} }, ...extra, { id: 9, topic: 'job.closed', at: at(120), payload: {} }],
});
const finished = (verdict: string, outcome: string) => job({
  frozen_digest: 'aaa', attempts: [attempt('1', { patch_digest: 'aaa' })], evidence: [check('aaa', 'screen', 'pass', 70), check('aaa', 'final', verdict, 90)],
  ...closing(outcome, [{ id: 2, topic: 'job.state', at: at(80), payload: { to: 'grading' } }]),
});

test('the steps follow the replay, and never run ahead of it', () => {
  const d = finished('pass', 'accepted');
  assert.equal(states(d, 0, false), 'now wait wait wait wait');
  assert.equal(states(d, 30, false), 'ok now wait wait wait');
  assert.equal(states(d, 65, false), 'ok now now wait wait');
  assert.equal(states(d, 85, false), 'ok ok ok now wait');
  assert.equal(states(d, 120, true), 'ok ok ok ok ok');
});

test('a failed final grade is a failure, whatever came before', () => {
  const steps = stepsOf(liveSwarm(finished('rejected:hidden', 'no_change')), 120, true);
  assert.equal(steps[2].state, 'ok');
  assert.equal(steps[3].state, 'bad');
  assert.notEqual(steps[4].state, 'ok');
});

test('a swarm that ended early says which steps it never reached', () => {
  assert.equal(states(job(closing('cancelled')), 120, true).split(' ').slice(1, 4).join(' '), 'off off off');
});

test('the sample never claims a result', () => {
  assert.equal(stepsOf(sampleSwarm, sampleSwarm.messages.at(-1)!.at, true)[4].state, 'wait');
});

test('a line of the swarm list shows the same five steps', () => {
  const brief = (over: Partial<JobBrief>) => stepsOfBrief({
    job_id: 'j', name: 'demo', state: 'open', outcome: null, strategy: 'adaptive_swarm', created_at: at(0), cancel_requested: false,
    sessions: 0, running_sessions: 0, checked: 0, passed: 0, graded: null, spent_micros: 0, cap_micros: 1, ...over,
  } as JobBrief).map((s) => s.state).join(' ');
  assert.equal(brief({}), 'ok wait wait wait wait');
  assert.equal(brief({ sessions: 2, running_sessions: 2 }), 'ok now wait wait wait');
  assert.equal(brief({ state: 'grading', sessions: 2, checked: 2, passed: 1 }), 'ok ok ok now wait');
  assert.equal(brief({ state: 'closed', outcome: 'accepted', sessions: 2, checked: 2, passed: 1, graded: true }), 'ok ok ok ok ok');
  assert.equal(brief({ state: 'closed', outcome: 'cancelled' }).split(' ').slice(1, 4).join(' '), 'off off off');
});
