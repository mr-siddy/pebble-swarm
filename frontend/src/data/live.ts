import type { Attempt, Card, Evidence, JobBrief, JobDetail, JobSource } from './api';
import { usdFine as usd } from '../lib/format';
import { HELPERS, kindsWith, team, type Agent, type AgentStatus, type Artifact, type ArtifactNode, type ArtifactStatus, type Lane, type Machine, type Message, type Slot, type Spot, type SwarmModel, type Turn } from './model';

/*
 * A real job, read from swarmd, as a SwarmModel. Pure: the same detail always gives the same
 * swarm. Everything here comes from recorded facts (attempts, evidence, model calls, events);
 * nothing is filled in. Things the backend does not do (merging, a shared grading queue,
 * contributor machines) are simply absent.
 */

export const STRATEGY: Record<string, { name: string; what: string }> = {
  orchestrated: { name: 'The orchestrator decides', what: 'It reads your message and answers it, or gives the work to one agent or to several. Agents remember what they did before.' },
  restarted_solo: { name: 'Restarted solo', what: 'One agent at a time. Each new one starts from the best patch so far and the notes left behind.' },
  independent_branches: { name: 'Independent branches', what: 'Up to four agents work separately from the original code and are told nothing about each other.' },
  planning_team: { name: 'Planning team', what: 'Up to four agents write plans from different angles; then one agent implements using all of them.' },
  adaptive_swarm: { name: 'Adaptive swarm', what: 'Pairs of agents that share all evidence: one builds on the best patch, the other tries something new.' },
};
export const strategyName = (s: string) => STRATEGY[s]?.name ?? s;

const SLOTS: Slot[] = ['allocation', 'buffering', 'lookups', 'scans'];
const BASE = 'base';
const FINAL = 'final';

/** The fields of each strategy: fixed from the start, so the world never rearranges itself. */
function fields(strategy: string, maxSessions: number | null): { id: string; name: string; idea: string }[] {
  if (strategy === 'independent_branches')
    return Array.from({ length: Math.max(1, Math.min(4, maxSessions ?? 4)) }, (_, i) => ({ id: `branch-${i + 1}`, name: `Branch ${i + 1}`, idea: 'Starts from the original code and is told nothing about the other branches.' }));
  if (strategy === 'orchestrated')
    return [
      { id: 'orchestrator', name: 'Orchestrator', idea: 'Reads each message and decides who does what.' },
      { id: 'work', name: 'Agents', idea: 'Each does its part. The parts are put together, a checker looks at the whole, and what fails is repaired.' },
    ];
  if (strategy === 'planning_team')
    return [
      { id: 'planning', name: 'Planning', idea: 'Planners investigate from different angles and write plans. Their code changes are thrown away.' },
      { id: 'building', name: 'Building', idea: 'One implementer at a time works from all the plans.' },
    ];
  if (strategy === 'adaptive_swarm')
    return [
      { id: 'improve', name: 'Build on the best', idea: 'Starts from the best tested patch, or from the original code while there is none.' },
      { id: 'new', name: 'New approaches', idea: 'Always starts from the original code and looks for something nobody has tried.' },
    ];
  return [{ id: 'solo', name: 'Solo', idea: 'One agent at a time, restarted with the best patch and the notes so far.' }];
}

const fieldOf = (strategy: string, a: Attempt): string =>
  strategy === 'independent_branches' ? `branch-${(a.lane % 4) + 1}`
  : strategy === 'orchestrated' ? (a.role === 'route' ? 'orchestrator' : 'work')
  : strategy === 'planning_team' ? (a.role === 'plan' ? 'planning' : 'building')
  : strategy === 'adaptive_swarm' ? (a.lane === 0 ? 'improve' : 'new')
  : 'solo';

const ENDED: Record<string, string> = {
  completed: 'Finished by itself',
  timeout: 'Stopped at its time limit',
  idle: 'Stopped: no progress for too long',
  lease_lost: 'Stopped: its lease was lost',
  lease_expired: 'Stopped: its lease expired',
  superseded: 'Stopped: another agent had already reached the target',
  settle: 'Stopped: the swarm was closing',
  cancelled: 'Stopped: the swarm was cancelled',
  recovered: 'Lost when swarmd restarted',
  untracked: 'Lost when swarmd restarted',
  usage_limit: 'Stopped: the subscription reached its usage limit',
  login_expired: 'Stopped: the login has expired',
  session_error: 'Its container failed',
  conversation_lost: 'Started again: its conversation was gone',
  error: 'Ended with an error',
  orphan: 'Its result came too late to count',
};
const endedText = (r: string | null | undefined) => (r ? (ENDED[r] ?? `Stopped: ${r.replaceAll('_', ' ')}`) : 'Ended');
/** Stopped on purpose, with nothing wrong. */
const CALM = new Set(['superseded', 'settle', 'cancelled']);

const REASON: Record<string, string> = {
  no_candidate: 'No agent produced a patch that passes the correctness checks.',
  baseline_failed: 'The original code does not build, or its tests do not run, so no agent was started.',
  answered: 'The agent answered without changing any file.',
  baseline_error: 'The original code could not be checked, so no agent was started.',
  grader_unavailable: 'The final grader could not run.',
  deadline_passed: 'The time limit passed.',
  task_unavailable: 'The task folder can no longer be read.',
  task_changed: 'The task folder changed after the swarm started.',
};
export const OUTCOME: Record<string, { text: string; tone: string; what: string }> = {
  accepted: { text: 'Accepted', tone: 'ok', what: 'The finalist passed the hidden tests. Its patch is ready for you to review.' },
  rejected: { text: 'Rejected', tone: 'bad', what: 'The finalist did not pass the final grade.' },
  inconclusive: { text: 'Inconclusive', tone: 'warn', what: 'The final grade could not tell whether the finalist meets the target.' },
  no_candidate: { text: 'No result', tone: 'muted', what: 'No agent produced a patch that passes the correctness checks.' },
  baseline_failed: { text: 'Could not start', tone: 'bad', what: 'The original code does not build, or its tests do not run.' },
  cancelled: { text: 'Cancelled', tone: 'muted', what: 'You cancelled this swarm.' },
};

const AS_ASKED = 'A test shows that it does what you asked';
/** What the card says in a few words. Never more than its rows do. */
export function cardOutcome(c: Card): { text: string; tone: string; what: string } {
  const all = c.requirements.length;
  const n = (state: string) => c.requirements.filter((r) => r.state === state).length;
  const of = (state: string) => (all > 1 ? `${n(state)} of ${all} ${state}` : state === 'failed' ? 'Failed' : 'Unproven');
  if (c.tag === 'failed') return n('failed') ? { text: of('failed'), tone: 'bad', what: 'It does not do everything that was asked.' } : { text: 'Failed', tone: 'bad', what: 'It did not pass its checks.' };
  if (c.tag === 'ungraded') return { text: 'Not checked to the end', tone: 'warn', what: 'The last check did not finish, so nothing is certain.' };
  if (n('unproven')) return { text: of('unproven'), tone: 'warn', what: 'It passes its checks, but not all you asked for is proven. Try what is unproven yourself.' };
  if (c.tag === 'unproven') return { text: 'Proven, but some tests still fail', tone: 'warn', what: `${AS_ASKED}. Tests that already failed still fail.` };
  return { text: 'Proven', tone: 'ok', what: `${AS_ASKED}${all > 1 ? ', each part of it' : ''}.` };
}

/** A typed task has no hidden tests, so its outcome must not sound as if it had passed any. */
function openOutcome(d: JobDetail, screen: Evidence | undefined) {
  const v = screen?.stages.visible;
  if (d.card?.requirements.length && d.outcome !== 'cancelled') return cardOutcome(d.card);
  if (d.reason === 'answered') return { text: 'Answered', tone: 'ok', what: REASON.answered };
  if (d.outcome === 'accepted') {
    if (!v?.tested) return { text: 'Done, untested', tone: 'warn', what: v?.reason ? 'The project’s tests cannot run here, so only the syntax of changed Python files was checked. Try it before you rely on it.' : 'The project has no tests, so only the syntax of changed Python files was checked. Try it before you rely on it.' };
    return { text: 'Done', tone: 'ok', what: `It passes the project’s own ${v.executed === 1 ? 'test' : `${v.executed} tests`}, twice, on clean copies. A task you type has no hidden tests, so look it over too.` };
  }
  if (d.outcome === 'inconclusive') return { text: 'Done, with failing tests', tone: 'warn', what: 'Nothing that worked before is broken, but tests that already failed still fail.' };
  if (d.outcome === 'rejected') return { text: 'Did not pass', tone: 'bad', what: 'The best patch did not pass when it was checked a second time.' };
  if (d.outcome === 'no_candidate') return { ...OUTCOME.no_candidate, what: 'No agent produced something that passes the checks.' };
  return d.outcome ? OUTCOME[d.outcome] : undefined;
}

/** The outcome in a list of swarms, where only the brief is known. */
export function briefOutcome(j: Pick<JobBrief, 'outcome' | 'reason' | 'typed' | 'tested'>): { text: string; tone: string } | undefined {
  if (!j.typed) return OUTCOME[j.outcome ?? ''];
  if (j.reason === 'answered') return { text: 'Answered', tone: 'ok' };
  if (j.outcome === 'accepted') return j.tested ? { text: 'Done', tone: 'ok' } : { text: 'Done, untested', tone: 'warn' };
  if (j.outcome === 'inconclusive') return { text: 'Done, with failing tests', tone: 'warn' };
  return j.outcome === 'rejected' ? { text: 'Did not pass', tone: 'bad' } : OUTCOME[j.outcome ?? ''];
}

const CLI: Record<string, string> = { claude: 'Claude Code', codex: 'Codex' };
const RUNS_ON: Record<JobSource['kind'], string> = { subscription: 'Login', api: 'API key', endpoint: 'Model server' };
const SOURCE: Record<JobSource['kind'], { tag: string; kind: string; text: string }> = {
  subscription: { tag: 'subscription', kind: 'Your subscription', text: 'Your own CLI login, used only on this machine. Usage counts towards your plan and is never charged to the swarm. These agents have internet access.' },
  api: { tag: 'API key', kind: 'API key', text: 'Model calls go through the metering gateway, which holds the key. Each one is charged against the agent’s hold.' },
  endpoint: { tag: 'model server', kind: 'Model server', text: 'A model server you connected, called through the metering gateway. Agents reach nothing else.' },
};

/** Cells of a field, filled in this order: a 3×3 grid, then the gaps between. Fixed, so nothing moves later. */
const CELLS: [number, number][] = [
  [-2.6, -2.1], [-0.3, -2.1], [2.0, -2.1], [-2.6, 0.2], [-0.3, 0.2], [2.0, 0.2], [-2.6, 2.5], [-0.3, 2.5], [2.0, 2.5],
  [-1.45, -0.95], [0.85, -0.95], [-1.45, 1.35], [0.85, 1.35], [3.4, -0.9], [3.4, 1.3], [-3.9, -0.9], [-3.9, 1.3],
];
const cell = (i: number): Spot => {
  const [along, across] = CELLS[i % CELLS.length];
  const again = Math.floor(i / CELLS.length) * 0.35;
  return { along: along + again, across: across + again };
};

const first = (text: string, max: number) => {
  const line = text.replace(/[*_`#>]+/g, '').split('\n').map((s) => s.trim()).find(Boolean) ?? '';
  const stop = line.search(/[.!?](\s|$)/);
  const s = stop > 0 ? line.slice(0, stop) : line;
  return s.length > max ? s.slice(0, max - 1).trimEnd() + '…' : s;
};

interface Check {
  status: ArtifactStatus;
  label: string;
  ratio?: number;
  tests: string;
  why?: string;
}

/** The label of a patch nothing could test. */
export const UNTESTED = 'Not tested';

const LACKS = 'Does not do everything that was asked';
/** The project's own commands that fail with this patch and did not before, and an app that does not start. */
function failing(e: Evidence): string | undefined {
  const bad = (e.stages.checks?.list ?? []).filter((c) => !c.ok && c.before !== false && !c.changed_by_patch).map((c) => c.name);
  if (e.stages.app?.started === false) bad.push('starting the app');
  return bad.length ? `${bad.join(' and ')} ${bad.length > 1 ? 'fail' : 'fails'}` : undefined;
}

/** What a screen verdict means for the patch. */
export function readCheck(e: Evidence | undefined, open: boolean): Check {
  if (!e) return open ? { status: 'run', label: 'Testing', tests: 'not tested yet' } : { status: 'flat', label: 'Not tested', tests: 'not tested' };
  const v = e.stages.visible;
  const p = e.stages.perf;
  const ran = v?.executed ?? 0;
  const tests = v?.executed === undefined ? (v ? 'no test report' : 'not run') : `${ran - (v.failures ?? 0) - (v.errors ?? 0)}/${ran}`;
  const ratio = p?.median_ratio;
  const why = [failing(e), v?.reason, e.stages.build?.reason, p?.reason, e.stages.gate?.reason, e.stages.apply?.reason].find((x) => x) as string | undefined;
  const out = { ratio, tests, why };
  if (v && v.tested !== undefined) {
    // a typed task: say whether anything was really tested
    const said = v.tested ? tests : v.reason ? 'cannot run here' : 'none in the project';
    if (e.verdict === 'pass') return { status: 'ok', label: v.tested ? 'Passes' : UNTESTED, ratio, tests: said, why: v.reason };
    if (e.verdict === 'inconclusive') return { status: 'flat', label: 'Some tests still fail', ratio, tests: said, why: v.reason };
  }
  switch (e.verdict) {
    case 'pass': return { status: 'ok', label: 'Passes', ...out };
    case 'inconclusive': return { status: 'flat', label: 'Too close to call', ...out };
    case 'rejected:perf': return ratio === undefined ? { status: 'bad', label: 'Benchmark failed', ...out } : { status: 'flat', label: 'Below target', ...out };
    case 'rejected:proof': return { status: 'bad', label: LACKS, ...out };
    case 'rejected:parts': return { status: 'bad', label: 'Only a part of the work', ...out };
    case 'rejected:correctness': return { status: 'bad', label: 'Fails tests', ...out };
    case 'rejected:build': return { status: 'bad', label: 'Does not build', ...out };
    case 'rejected:gate': return { status: 'bad', label: 'Breaks the rules', ...out };
    case 'rejected:apply': return { status: 'bad', label: 'Does not apply', ...out };
    case 'baseline_failed': return { status: 'bad', label: 'Baseline failed', ...out };
    default: return { status: 'bad', label: e.verdict.startsWith('error') ? 'Check failed' : 'Rejected', ...out };
  }
}

export function liveSwarm(d: JobDetail): SwarmModel {
  const t0 = Date.parse(d.created_at);
  const sec = (iso: string) => Math.max(0, (Date.parse(iso) - t0) / 1000);
  const open = d.state !== 'closed';
  const closedAt = d.events.find((e) => e.topic === 'job.closed')?.at;
  const explores = d.attempts.filter((a) => a.kind === 'explore' || a.kind === 'merge');
  // an agent may have more than one turn in a round
  const turnsBy = new Map<string, number>();
  const agentId = new Map(explores.map((a) => {
    const n = (turnsBy.get(a.name) ?? 0) + 1;
    turnsBy.set(a.name, n);
    return [a.id, n > 1 ? `${a.name}, turn ${n}` : a.name];
  }));
  const screens = new Map<string, Evidence>();
  for (const e of d.evidence) if (e.stage === 'screen') screens.set(e.digest, e);
  const typed = d.kind === 'open';
  const outcome = typed ? openOutcome(d, screens.get(d.frozen_digest ?? '')) : d.outcome ? OUTCOME[d.outcome] : undefined;
  const final = [...d.evidence].reverse().find((e) => e.stage === 'final');

  /* ---- patches ---- */
  const patchId = new Map<string, string>();
  const maker = new Map<string, Attempt>();
  for (const a of [...explores].filter((x) => x.patch_digest).sort((x, y) => (x.ended_at ?? '').localeCompare(y.ended_at ?? '')))
    if (!maker.has(a.patch_digest!)) {
      patchId.set(a.patch_digest!, `p${patchId.size + 1}`);
      maker.set(a.patch_digest!, a);
    }
  // what it started from: one patch, the parts that were put together for it, or the original code. An agent may hand in
  // just what it was given, and a patch is not built on itself
  const parentsOf = (a: Attempt): string[] => {
    const from = a.told?.joins ?? (a.parent_digest ? [a.parent_digest] : []);
    const ids = from.filter((x) => patchId.has(x) && maker.get(x) !== a).map((x) => patchId.get(x)!);
    return ids.length ? ids : [BASE];
  };

  /* ---- agents ---- */
  const nth = new Map<string, number>();
  const place = new Map<string, Spot>();
  const agents: Agent[] = explores.map((a) => {
    const id = agentId.get(a.id)!;
    const lane = fieldOf(d.strategy, a);
    const k = nth.get(lane) ?? 0;
    nth.set(lane, k + 1);
    const spot = cell(k) as { along: number; across: number };
    place.set(a.id, spot);
    const start = sec(a.started_at);
    const end = a.ended_at ? sec(a.ended_at) : a.state === 'running' ? undefined : start;
    const why = a.lost_reason ?? a.ended_by;
    const calm = CALM.has(a.lost_reason ?? '');
    const status: AgentStatus = a.state === 'running' ? 'active' : a.state === 'lost' && !calm ? 'fenced' : 'done';
    const pid = a.patch_digest ? patchId.get(a.patch_digest)! : null;
    const src = d.sources.find((s) => s.name === a.source);
    const screened = a.patch_digest ? screens.has(a.patch_digest) : false;
    const facts: [string, string][] = [];
    if (d.strategy === 'adaptive_swarm') facts.push(['Wave', String(a.wave + 1)]);
    facts.push(['Started from', a.parent_digest && parentsOf(a)[0] !== BASE ? parentsOf(a).join(' and ') : 'original code']);
    if (end !== undefined) facts.push(['Ran for', span(end - start)], ['Ended', endedText(why)]);
    if (a.calls.length) facts.push(['Model calls', String(a.calls.length)]);
    if (a.held_micros > 0) facts.push(['Still held', usd(a.held_micros)]);
    if (a.shadow_micros > 0) facts.push(['At list prices', `${usd(a.shadow_micros)}, not charged`]);
    return {
      id, lane, status, spot, startSec: start, endSec: end,
      role: HELPERS[a.role]?.role ?? (a.role === 'route' ? 'Gives out the work' : a.role === 'plan' ? 'Planner' : a.role === 'reply' ? 'Answers another agent' : a.parent_digest ? 'Improver' : 'Implementer'),
      helper: a.role in HELPERS ? a.role : undefined,
      shape: a.role === 'merge' ? 'diamond' : a.role !== 'work' ? 'triangle' : a.parent_digest ? 'diamond' : 'square',
      dashed: src?.kind === 'endpoint',
      machine: src?.name ?? null,
      runsOn: src && [[RUNS_ON[src.kind], src.name], ['Program', CLI[src.agent] ?? src.agent], ['Model', src.model]],
      cells: { [a.role === 'proof' || a.role === 'check' ? 'test' : a.role === 'merge' || a.role === 'work' ? 'explore' : 'plan']: status, ...(a.patch_digest ? { test: screened || d.state !== 'open' ? 'done' : 'active' } : {}) },
      turns: turnsOf(a, src, sec, start, end, pid, why, status === 'fenced'),
      acts: a.steps.map((s) => ({ id: s.id, kind: s.kind, text: s.text, detail: s.detail, ok: s.ok, at: sec(s.started_at), endAt: s.ended_at ? sec(s.ended_at) : undefined })),
      costMicros: a.charged_micros,
      facts,
      stopped: status === 'fenced' ? `${endedText(why)}. Anything it sends after that cannot be accepted.` : undefined,
      note: a.summary || a.error || undefined,
      notes: a.notes || undefined,
      patch: pid ?? undefined,
    };
  });

  /* ---- artifacts ---- */
  const artifacts: Artifact[] = [];
  const base = d.baseline;
  if (base)
    artifacts.push({
      id: BASE, lane: null, title: typed ? 'The project as it was' : 'Original code', status: base.ok ? 'flat' : 'bad', ratio: d.kind === 'perf' ? 1 : undefined,
      label: base.ok ? 'Base' : 'Broken', tests: base.visible_tests === null ? (typed ? 'cannot run here' : 'not counted') : `${base.visible_tests} found`,
      parents: [], note: typed ? 'What every agent of this message started from.' : 'The pinned commit every patch is compared with.', at: d.baseline_at ? sec(d.baseline_at) : 0, place: 'plaza',
    });
  for (const [digest, id] of patchId) {
    const a = maker.get(digest)!;
    const c = readCheck(screens.get(digest), d.state === 'open');
    const s = place.get(a.id) as { along: number; across: number };
    artifacts.push({
      id, lane: fieldOf(d.strategy, a), by: agentId.get(a.id), status: c.status, ratio: c.ratio, label: c.label, tests: c.tests,
      title: first(a.summary, 60) || `Patch from ${agentId.get(a.id)}`,
      parents: parentsOf(a), note: c.why ? `Check: ${c.why}.` : '',
      at: Math.max(0, sec(a.ended_at ?? a.started_at) - 0.5), place: 'field', spot: { along: s.along, across: s.across }, patch: digest,
      checkedAt: screens.has(digest) ? sec(screens.get(digest)!.at) : undefined,
    });
  }
  const frozenAt = d.events.find((e) => e.topic === 'job.state' && e.payload.to === 'grading')?.at;
  const frozen = d.frozen_digest ? artifacts.find((x) => x.patch === d.frozen_digest) : undefined;
  const finalTag = final ? (outcome?.text ?? (final.verdict === 'pass' ? 'Accepted' : 'Graded')) : d.state === 'grading' ? 'Being graded' : 'Not graded';
  if (frozen)
    artifacts.push({
      ...frozen, id: FINAL, lane: null, status: 'frozen', title: `Finalist: ${frozen.id}`, label: finalTag, parents: [frozen.id],
      note: typed ? `${frozen.id} was chosen, and is checked once more from scratch.` : `${frozen.id} was frozen and sent for the final grade, which uses hidden tests no agent has seen.`,
      at: frozenAt ? sec(frozenAt) : frozen.at, place: 'bridge', spot: undefined, checkedAt: undefined,
    });

  /* ---- communities ---- */
  const lanes: Lane[] = fields(d.strategy, d.max_sessions).map((f, i) => ({
    ...f, slot: SLOTS[i], chosen: true, nodes: lineage(f.id, artifacts),
  }));

  const messages = messagesOf(d, sec, agentId, patchId, screens, final, outcome?.text);
  const endSec = closedAt ? sec(closedAt) : sec(d.now);
  const machines: Machine[] = d.sources.map((s) => ({
    id: s.name, tag: SOURCE[s.kind].tag, kind: SOURCE[s.kind].kind, small: s.kind === 'endpoint', text: SOURCE[s.kind].text,
    serves: explores.filter((a) => a.source === s.name).map((a) => agentId.get(a.id)!),
    facts: [
      ['Runs in', CLI[s.agent] ?? s.agent], ['Model', s.model],
      ...(s.roles.length === 1 ? ([['Used for', s.roles[0] === 'plan' ? 'planning only' : 'implementing only']] as [string, string][]) : []),
      ...(s.blocked && open ? ([['Now', 'paused: limit reached or signed out']] as [string, string][]) : []),
    ],
  }));

  const target = d.target_ratio;
  return {
    key: d.job_id, jobId: d.job_id, live: true, open, cancelling: d.cancel_requested && open, hiddenTests: !typed, chatId: d.chat_id ?? undefined,
    name: d.project ?? d.name, goal: d.goal.replaceAll('`', ''),
    pills: [open ? stateOf(d) : { tone: outcome?.tone ?? 'muted', text: outcome?.text ?? d.outcome ?? 'Closed' }, { tone: 'public', text: strategyName(d.strategy) }],
    headline: headlineOf(d, outcome?.what),
    job: {
      settledMicros: d.charged_micros, heldMicros: d.held_micros, reserveMicros: d.reserve_left_micros, capMicros: d.cap, shadowMicros: d.shadow_micros,
      elapsedMin: Math.round(endSec / 60), deadlineMin: Math.round(sec(d.deadline) / 60),
    },
    lanes, agents, artifacts, messages, machines,
    hubs: ['ctl', 'board', 'sandbox', 'grader'],
    services: {
      ctl: d.strategy === 'orchestrated' ? { name: 'Swarm', what: 'Starts the agents that the orchestrator asks for, and holds the one budget for this message.', why: 'It reserves money before an agent starts, so the work cannot go over its cap.' } : { name: 'Coordinator', what: `Decides which agent to start next and holds the one budget for this swarm. Strategy: ${strategyName(d.strategy).toLowerCase()}. ${STRATEGY[d.strategy]?.what ?? ''}`, why: 'It reserves money before an agent starts, so the swarm cannot go over its cap.' },
      board: { name: 'Shared results', what: 'Every patch, note and test result is stored here.', why: d.strategy === 'independent_branches' ? 'In this strategy agents are told nothing about each other’s results.' : 'Agents never message each other directly: later ones get the stored patches and notes instead.' },
      sandbox: { name: 'Test runner', what: `Applies each patch to a clean copy in a fresh container, ${typed ? 'checks that changed Python files compile, and runs the project’s own tests, if it has any' : `builds it and runs the visible tests${d.kind === 'perf' ? ' and the benchmark' : ''}`}.`, why: 'An agent’s own claim that the tests pass is never taken as proof.' },
      integ: { name: '', what: '', why: '' },
      grader: typed
        ? { name: 'Final check', what: 'Repeats the check of the chosen patch from scratch, in new containers. A task you type has no hidden tests.', why: 'A second run catches results that passed once by luck. It cannot tell whether the result is what you meant: that is for you to judge.' }
        : { name: 'Final grader', what: 'Grades one frozen patch against hidden tests that no agent has seen.', why: 'It runs in its own container, and its decision is what the signed receipt records.' },
    },
    kinds: kindsWith(),
    card: d.card ?? undefined,
    finalPassed: final ? final.verdict === 'pass' : undefined,
    finalist: frozen ? { id: FINAL, tag: finalTag.toLowerCase() } : null,
    pipeline: {
      lanes: `${team(agents).length} ${team(agents).length === 1 ? 'agent' : 'agents'} so far`, grade: typed ? 'checked twice' : 'hidden tests', gradeLane: frozen ? frozen.lane : null, gradeNote: finalTag,
      deliver: d.state === 'closed' && frozen ? 'Receipt signed' : '', time: '', risk: false,
    },
    text: {
      lineage: d.kind === 'perf'
        ? `Each card is a tested patch. The large figure is run time compared with the original code${target ? `; the target is ${target.toFixed(2)}× or lower` : ''}.`
        : 'Each card is a tested patch, with the result of the visible tests.',
      timeline: 'What this agent did, in order. Model calls show their real time and cost. The time between them is the agent working in its container.',
      map: d.strategy === 'independent_branches'
        ? 'Orders come from the controller and results go to the shared results. In this strategy the agents are told nothing about each other.'
        : 'Agents never message each other directly. Orders come from the controller, results go to the shared results, and later agents start from what is stored there.',
      diamond: 'continues from an earlier patch', dashed: 'uses a model server you connected', solid: 'uses a subscription or an API key', parked: 'Finished',
      legend: [
        ['Green field', 'one line of work; its agents stand in it'],
        ['Stone with a cap', d.kind === 'perf' ? 'a patch; green passed, red failed, taller runs faster' : 'a patch; green passed, red failed'],
        ['Path between stones', 'which patch it was built on'],
        ['Parcel in the air', 'a task, patch or result on its way'],
        ['Crate on the bridge', 'the finalist, sent for the final grade'],
        ['Line to a machine', 'an agent working now, and what runs it'],
      ],
      policy: 'This swarm runs on your own machine. Prompts and code go to the model providers you connected.',
    },
  };
}

function stateOf(d: JobDetail) {
  if (d.cancel_requested) return { tone: 'warn', text: 'Cancelling' };
  if (d.state === 'grading') return { tone: 'managed', text: 'Final grading' };
  if (d.state === 'settling') return { tone: 'managed', text: 'Finishing' };
  if (!d.baseline) return { tone: 'managed', text: 'Checking the original code' };
  return { tone: 'ok', text: 'Working' };
}

function headlineOf(d: JobDetail, outcome?: string): string | undefined {
  if (d.task_error && d.state !== 'closed') return `The task folder cannot be read: ${d.task_error}`;
  if (d.state === 'closed' && d.kind === 'open' && !['deadline_passed', 'baseline_error', 'grader_unavailable'].includes(d.reason ?? '')) return outcome;
  if (d.state === 'closed') return (d.outcome !== 'cancelled' && REASON[d.reason ?? '']) || outcome;
  if (d.state === 'open' && d.running_sessions === 0 && d.sources.length > 0 && d.sources.every((s) => s.blocked))
    return 'Every connected source is paused, because a limit was reached or a login expired. The swarm continues when one is free.';
  return undefined;
}

function span(s: number) {
  return s < 60 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
}

function turnsOf(a: Attempt, src: JobSource | undefined, sec: (iso: string) => number, start: number, end: number | undefined, patch: string | null, why: string | null | undefined, bad: boolean): Turn[] {
  const out: Turn[] = [];
  let at = start;
  const work = (until: number) => {
    if (until - at >= 1) out.push({ k: 'work', at, sec: Math.round(until - at), label: a.role === 'merge' ? 'Joining the parts with git' : 'Reading, editing and running commands in its container' });
  };
  for (const c of a.calls) {
    const s = sec(c.started_at);
    work(s);
    const e = c.ended_at ? sec(c.ended_at) : s;
    out.push({
      k: 'model', at: s, sec: Math.round(e - s), on: c.model, costMicros: c.cost_micros, open: !c.ended_at,
      label: c.ended_at ? `${c.input_tokens.toLocaleString('en-US')} tokens in, ${c.output_tokens.toLocaleString('en-US')} out${c.estimated ? ' (estimated)' : ''}` : 'Waiting for the model',
    });
    at = Math.max(at, e);
  }
  if (!a.calls.length && src?.kind === 'subscription')
    out.push({ k: 'work', at, sec: Math.round((end ?? at) - at), open: end === undefined, label: 'Working on your subscription. Its model calls go straight to the provider, so their cost is not listed here.' });
  else if (end !== undefined) work(end);
  if (end !== undefined) {
    if (patch) out.push({ k: 'artifact', at: end, id: patch });
    out.push({ k: 'flag', at: end, label: endedText(why), bad });
  }
  return out;
}

/** The lineage cards of one community: its patches, and whatever they started from. */
function lineage(lane: string, all: Artifact[]): ArtifactNode[] {
  const by = new Map(all.map((a) => [a.id, a]));
  const want = new Set<string>();
  const add = (id: string) => {
    const a = by.get(id);
    if (!a || want.has(id)) return;
    a.parents.forEach(add);
    want.add(id);
  };
  if (by.has(BASE)) want.add(BASE);
  for (const a of all) if (a.lane === lane || (a.place === 'bridge' && by.get(a.parents[0])?.lane === lane)) add(a.id);
  const depth = new Map<string, number>();
  const free: number[] = [];
  const rows = new Map<string, number>();
  return [...want].map((id) => {
    const a = by.get(id)!;
    const p = a.parents.find((x) => want.has(x));
    const col = p ? depth.get(p)! + 1 : 0;
    const row = Math.max(p ? rows.get(p)! : 0, free[col] ?? 0);
    depth.set(id, col);
    rows.set(id, row);
    free[col] = row + 1;
    return { id, title: a.title, by: a.by, status: a.status, ratio: a.ratio, figure: a.ratio === undefined ? a.label : undefined, label: a.label, tests: a.tests, parent: p, col, row, note: a.note };
  });
}

function readyText(d: JobDetail) {
  if (d.kind !== 'open') return 'The original code builds and its tests run';
  const n = d.baseline?.visible_tests;
  return n ? `The project is ready, with ${n} ${n === 1 ? 'test' : 'tests'}` : n === 0 ? 'The project is ready. It has no tests yet' : 'The project is ready, but its tests cannot run here';
}

function messagesOf(d: JobDetail, sec: (iso: string) => number, agentId: Map<string, string>, patchId: Map<string, string>, screens: Map<string, Evidence>, final: Evidence | undefined, outcome: string | undefined): Message[] {
  const out: Message[] = [];
  const say = (iso: string, from: string, to: string, kind: Message['kind'], text: string) => out.push({ at: sec(iso), from, to, kind, text });
  const byId = new Map(d.attempts.map((a) => [a.id, a]));
  const shown = (e: Evidence) => {
    const c = readCheck(e, false);
    return [c.label.toLowerCase(), c.ratio !== undefined ? `${c.ratio.toFixed(2)}×` : '', c.tests.includes('/') ? `${c.tests} tests` : ''].filter(Boolean).join(', ');
  };
  let finished = 0;
  for (const e of d.events) {
    const a = byId.get(String(e.payload.attempt_id ?? ''));
    const id = a ? agentId.get(a.id) : undefined;
    if (e.topic === 'job.created') say(e.at, 'ctl', 'board', 'order', `Swarm started with a cap of ${usd(d.cap)}`);
    else if (e.topic === 'job.baseline') say(e.at, 'sandbox', 'board', 'evidence', e.payload.ok ? readyText(d) : 'The original code does not build, or its tests do not run');
    else if (e.topic === 'job.cancel_requested') say(e.at, 'ctl', 'board', 'order', 'You asked to cancel');
    else if (e.topic === 'attempt.start' && a && id) {
      const from = a.parent_digest ? `from ${patchId.get(a.parent_digest) ?? 'an earlier patch'}` : d.kind === 'open' ? 'from the project as it is' : 'from the original code';
      const lead = a.told?.task ? d.attempts.filter((x) => x.role === 'route' && x.started_at < a.started_at).at(-1) : undefined;
      const task = a.told?.task || (d.strategy === 'orchestrated' && a.told?.brief);
      say(e.at, (lead && agentId.get(lead.id)) || 'ctl', id, 'order', HELPERS[a.role]?.task ?? (a.role === 'route' ? 'Decide who does what' : task ? first(task, 160) : a.role === 'plan' ? `Write a plan. ${usd(a.held_micros + a.charged_micros || Number(e.payload.hold_micros) || 0)} reserved` : `Work on the task ${from}. ${usd(Number(e.payload.hold_micros) || 0)} reserved`));
      if (finished > 0 && a.role !== 'plan' && !['independent_branches', 'orchestrated'].includes(d.strategy)) say(e.at, 'board', id, 'notify', 'Notes and results from earlier agents');
    } else if (e.topic === 'attempt.succeeded' && a && id) {
      finished++;
      const p = a.patch_digest ? patchId.get(a.patch_digest) : undefined;
      if (p) {
        say(e.at, id, 'board', 'evidence', `Patch ${p}`);
        say(e.at, 'ctl', 'sandbox', 'test', `Check ${p} on a clean copy`);
      } else say(e.at, id, 'board', 'evidence', HELPERS[a.role]?.done ?? (a.role === 'route' ? 'Decided who does what' : a.role === 'plan' ? 'Its plan' : a.role === 'reply' ? 'Its answer' : 'Notes, but no patch'));
    } else if (e.topic === 'attempt.lost' && a && id) say(e.at, 'ctl', id, 'fence', endedText(a.lost_reason));
    else if (e.topic === 'job.state' && e.payload.to === 'grading') say(e.at, 'ctl', 'grader', 'merge', `${d.kind === 'open' ? 'Check' : 'Grade'} ${patchId.get(d.frozen_digest ?? '') ?? 'the finalist'} ${d.kind === 'open' ? 'once more, from scratch' : 'against the hidden tests'}`);
    else if (e.topic === 'job.closed') say(e.at, 'ctl', 'board', 'order', `Swarm closed: ${(outcome ?? 'done').toLowerCase()}`);
  }
  for (const [digest, e] of screens) say(e.at, 'sandbox', 'board', 'evidence', `${patchId.get(digest) ?? 'Patch'}: ${shown(e)}`);
  if (final) say(final.at, 'grader', 'board', 'merge', final.verdict === 'pass' ? (d.kind === 'open' ? (readCheck(screens.get(final.digest), false).label === UNTESTED ? 'Checked again, still without tests' : 'The chosen result passes again') : 'The finalist passes the hidden tests') : final.verdict === 'rejected:proof' ? 'The chosen result does not do everything that was asked' : 'The finalist does not pass the final grade');
  if (!out.length) say(d.created_at, 'ctl', 'board', 'order', `Swarm started with a cap of ${usd(d.cap)}`);
  return out.map((m, i) => ({ m, i })).sort((x, y) => x.m.at - y.m.at || x.i - y.i).map((x) => x.m);
}
