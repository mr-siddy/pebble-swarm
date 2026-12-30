import type { JobBrief } from './api';
import { briefOutcome, UNTESTED } from './live';
import { HELPERS, resultAt, statusAt, team, type SwarmModel } from './model';

/*
 * A swarm as five steps, the same for every strategy: what was asked, who is working on it,
 * how the patches tested, the final grade, and what came out. Pure, and only from recorded
 * facts, at any moment of the replay.
 */
export type StepId = 'task' | 'work' | 'tests' | 'grade' | 'result';
/** wait: not reached · now: happening · ok, bad, warn: how it went · off: it ended without this step */
export type StepState = 'wait' | 'now' | 'ok' | 'bad' | 'warn' | 'off';
export interface Step {
  id: StepId;
  name: string;
  state: StepState;
  says: string;
}
export const STEP_NAME: Record<StepId, string> = { task: 'Task', work: 'Agents', tests: 'Tests', grade: 'Final grade', result: 'Outputs' };

const toneState = (tone: string | undefined): StepState => (tone === 'ok' || tone === 'bad' || tone === 'warn' ? tone : 'off');
const make = (id: StepId, state: StepState, says: string): Step => ({ id, name: STEP_NAME[id], state, says });
const agents = (n: number) => `${n} ${n === 1 ? 'agent' : 'agents'}`;

/** `ended`: the replay stands at the last thing that happened. */
export function stepsOf(m: SwarmModel, t: number, ended: boolean): Step[] {
  const closed = m.live && !m.open && ended;
  const base = m.artifacts.find((a) => a.place === 'plaza' && a.at <= t);
  const task = !base && m.live ? (closed ? make('task', 'off', 'Not checked') : make('task', 'now', 'Checking the original code')) : base?.status === 'bad' ? make('task', 'bad', 'Original code is broken') : make('task', 'ok', 'Ready');

  const states = team(m.agents).map((a) => statusAt(m, a, t));
  const helper = m.agents.filter((a) => a.helper && statusAt(m, a, t) === 'active').at(-1)?.helper;
  const active = states.filter((s) => s === 'active').length;
  const lost = states.filter((s) => s === 'fenced').length;
  const done = states.filter((s) => s === 'done').length;
  const seen = active + lost + done;
  const frozen = m.artifacts.find((a) => a.status === 'frozen' && a.at <= t);
  const work = active ? make('work', 'now', `${active} working`)
    : helper ? make('work', 'now', HELPERS[helper].now)
    : !seen ? make('work', closed ? 'off' : 'wait', closed ? 'None started' : 'Not started')
    : !done ? make('work', 'bad', `${agents(lost)} stopped`)
    : !frozen && !closed ? make('work', 'now', 'Between agents')
    : make('work', 'ok', `${agents(done)} finished${lost ? `, ${lost} stopped` : ''}`);

  const results = m.artifacts.filter((a) => a.place === 'field' && a.at <= t).map((a) => resultAt(a, t));
  const n = (s: string) => results.filter((x) => x === s).length;
  // a typed task may have no tests to run: that is neither a pass nor a failure
  const untested = m.artifacts.filter((a) => a.place === 'field' && a.at <= t && a.label === UNTESTED && resultAt(a, t) === 'ok').length;
  const passed = n('ok') - untested;
  const counts = [passed && `${passed} passed`, untested && `${untested} not tested`, n('bad') && `${n('bad')} failed`, n('flat') && `${n('flat')} no gain`].filter(Boolean).join(', ');
  const tests = n('run') ? make('tests', 'now', `Testing${counts ? `, ${counts}` : ''}`)
    : !results.length ? make('tests', closed ? 'off' : 'wait', closed ? 'Nothing to test' : 'Nothing yet')
    : make('tests', passed ? 'ok' : untested ? 'warn' : n('bad') ? 'bad' : 'warn', counts);

  const graded = m.messages.some((x) => x.from === 'grader' && x.at <= t);
  const [outcome] = m.pills;
  const grade = !frozen ? make('grade', closed ? 'off' : 'wait', closed ? 'Not reached' : 'Not yet')
    : !m.live ? make('grade', 'warn', m.finalist?.tag ?? 'Waiting')
    : !graded ? (closed ? make('grade', 'off', 'Not graded') : make('grade', 'now', 'Checking the finalist'))
    : m.finalPassed && m.artifacts.find((a) => a.id === frozen.parents[0])?.label === UNTESTED ? make('grade', 'warn', 'No tests to run')
    : make('grade', !m.finalPassed ? 'bad' : 'ok', m.finalPassed ? (m.hiddenTests ? 'Passed hidden tests' : 'Passed again') : 'Did not pass');
  const result = closed ? make('result', toneState(outcome?.tone), outcome?.text ?? 'Closed') : make('result', 'wait', results.length ? `${results.length} so far` : 'None yet');
  return [task, work, tests, grade, result];
}

/** The same five steps from a line of the swarm list. */
export function stepsOfBrief(j: JobBrief): Step[] {
  const closed = j.state === 'closed';
  const failed = j.checked - j.passed;
  const counts = [j.passed && `${j.passed} passed`, failed > 0 && `${failed} did not`].filter(Boolean).join(', ');
  const out = briefOutcome(j);
  return [
    make('task', j.outcome === 'baseline_failed' ? 'bad' : 'ok', ''),
    j.running_sessions ? make('work', 'now', `${j.running_sessions} working`) : j.sessions ? make('work', closed || j.state !== 'open' ? 'ok' : 'now', agents(j.sessions)) : make('work', closed ? 'off' : 'wait', closed ? 'None started' : 'Not started'),
    j.checked && j.passed && j.typed && !j.tested ? make('tests', closed ? 'warn' : 'now', closed ? 'Not tested' : `${j.checked} checked`)
      : j.checked ? make('tests', j.passed ? 'ok' : 'bad', counts) : make('tests', closed ? 'off' : 'wait', ''),
    j.state === 'grading' ? make('grade', 'now', 'Checking') : make('grade', !closed ? 'wait' : j.graded === null ? 'off' : !j.graded ? 'bad' : j.typed && !j.tested ? 'warn' : 'ok', ''),
    closed ? make('result', toneState(out?.tone), out?.text ?? j.outcome ?? 'Closed') : make('result', 'wait', ''),
  ];
}
