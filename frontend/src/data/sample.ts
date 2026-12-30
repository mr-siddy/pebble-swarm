import { kindsWith, type Agent, type Artifact, type ArtifactNode, type Lane, type Message, type MsgKind, type Spot, type SwarmModel, type Turn } from './model';
import type { Micros } from './types';
import { POLICY_READS } from './world';

/*
 * The sample swarm: parser-opt-v1. Invented, and shown
 * until the browser is signed in to swarmd. Ported from the HTML prototype. It includes
 * things the backend does not do yet: plan selection, merging, a shared grading queue
 * and contributor machines. Costs are integer micros.
 */

type Pool = 'community' | 'managed';
const COMMUNITY_CALL: Micros = 90_000;
const MANAGED_CALL: Micros = 210_000;
const TEST: Micros = 20_000;
const M = (sec: number, label: string, pool: Pool, open?: boolean): Turn => ({
  k: 'model',
  sec,
  label,
  on: pool === 'community' ? 'community contributors' : 'managed pool',
  costMicros: pool === 'community' ? COMMUNITY_CALL : MANAGED_CALL,
  open,
});
const T = (sec: number, label: string, open?: boolean): Turn => ({ k: 'test', sec, label, costMicros: TEST, open });
const P = (sec: number, label: string): Turn => ({ k: 'park', sec, label });
const F = (label: string, bad?: boolean): Turn => ({ k: 'flag', label, bad });
const A = (id: string): Turn => ({ k: 'artifact', id });

const BASE_NOTE = 'Pinned repository revision, image and test suite. Every candidate descends from this tree.';

type RawNode = Omit<ArtifactNode, 'label'>;
type RawLane = Omit<Lane, 'nodes' | 'slot'> & { id: Lane['slot']; nodes: RawNode[] };
const LANES: RawLane[] = [
  { id: 'scans', name: 'Repeated scans', idea: 'Cache delimiter positions so each line is scanned once.', chosen: false, nodes: [] },
  {
    id: 'allocation',
    name: 'Allocation',
    idea: 'Cut per-token allocations with an arena and buffer reuse.',
    chosen: true,
    nodes: [
      { id: 'tree_24', title: 'Baseline', status: 'flat', ratio: 1, tests: '214/214', col: 0, row: 0, note: BASE_NOTE },
      { id: 'a1', title: 'Arena for token nodes', by: 'a-05', status: 'ok', ratio: 0.91, tests: '214/214', parent: 'tree_24', col: 1, row: 0, note: 'Passes visible tests. Not enough alone to reach the 0.80 target.' },
      { id: 'a2', title: 'Reuse the line buffer', by: 'a-05', status: 'ok', ratio: 0.88, tests: '214/214', parent: 'a1', col: 2, row: 0, note: 'Peak memory 1.03× baseline, inside the 1.05× limit. Merged into the finalist.' },
      { id: 'a3', title: 'Pool small strings', by: 'a-05', status: 'run', tests: 'running', parent: 'a2', col: 3, row: 0, note: 'Visible tests are running in a managed sandbox now.' },
    ],
  },
  { id: 'lookups', name: 'Lookups', idea: 'Replace the keyword map with a perfect hash.', chosen: false, nodes: [] },
  {
    id: 'buffering',
    name: 'Buffering',
    idea: 'Read input in large blocks instead of line by line.',
    chosen: true,
    nodes: [
      { id: 'tree_24', title: 'Baseline', status: 'flat', ratio: 1, tests: '214/214', col: 0, row: 1, note: BASE_NOTE },
      { id: 'b1', title: 'Read in 64 KB blocks', by: 'a-06', status: 'bad', ratio: 0.74, tests: '212/214', parent: 'tree_24', col: 1, row: 0, note: 'Fastest so far, but fails when a quoted newline falls on a block edge. Patch and public reproduction case r1 are kept so another worker can repair it.' },
      { id: 'b4', title: 'Memory-map the input', by: 'a-06', status: 'flat', ratio: 0.97, tests: '214/214', parent: 'tree_24', col: 1, row: 2, note: 'Within measured noise. Kept as a recorded negative result so nobody retries it.' },
      { id: 'b2', title: 'Carry quote state across blocks', by: 'a-07', status: 'ok', ratio: 0.77, tests: '214/214', parent: 'b1', col: 2, row: 0, note: 'Repaired from patch b1 and case r1 by a fresh worker that never saw the original conversation.' },
      { id: 'tree_31', title: 'Frozen finalist', status: 'frozen', ratio: 0.71, tests: '214/214', parent: 'b2', col: 3, row: 0, note: 'b2 merged with a2 on the server and retested as one tree. Digest 9f2c…e41 was frozen before private grading. Any later change voids the receipt.' },
    ],
  },
];

type RawAgent = Pick<Agent, 'id' | 'lane' | 'status' | 'cells' | 'startSec' | 'turns'> & { role: 'Planner' | 'Implementer' | 'Repair worker'; pool: Pool };
const AGENTS: RawAgent[] = [
  { id: 'a-01', lane: 'scans', role: 'Planner', pool: 'community', status: 'done', cells: { plan: 'done' }, startSec: 95,
    turns: [M(8, 'Read baseline profile', 'community'), M(9, 'Write plan p1', 'community'), A('p1'), P(0, 'Not selected')] },
  { id: 'a-02', lane: 'allocation', role: 'Planner', pool: 'managed', status: 'done', cells: { plan: 'done' }, startSec: 95,
    turns: [M(8, 'Read baseline profile', 'managed'), M(8, 'Write plan p2', 'managed'), A('p2'), P(0, 'Selected')] },
  { id: 'a-03', lane: 'lookups', role: 'Planner', pool: 'community', status: 'done', cells: { plan: 'done' }, startSec: 96,
    turns: [M(9, 'Read baseline profile', 'community'), M(8, 'Write plan p3', 'community'), A('p3'), P(0, 'Not selected')] },
  { id: 'a-04', lane: 'buffering', role: 'Planner', pool: 'managed', status: 'done', cells: { plan: 'done' }, startSec: 96,
    turns: [M(8, 'Read baseline profile', 'managed'), M(10, 'Write plan p4', 'managed'), A('p4'), P(0, 'Selected')] },
  { id: 'a-05', lane: 'allocation', role: 'Implementer', pool: 'managed', status: 'active', cells: { explore: 'done', test: 'active' }, startSec: 410,
    turns: [M(9, 'Draft arena patch', 'managed'), T(5, '214/214, ratio 0.91'), A('a1'), M(8, 'Draft buffer reuse', 'managed'), T(5, '214/214, ratio 0.88'), A('a2'),
      P(1960, 'Parked until the finalist was frozen, then resumed on spare budget'), M(8, 'Draft string pool', 'managed'), T(5, 'Running now', true)] },
  { id: 'a-06', lane: 'buffering', role: 'Implementer', pool: 'community', status: 'fenced', cells: { explore: 'fenced' }, startSec: 420,
    turns: [M(9, 'Draft block reads', 'community'), T(5, '212/214, ratio 0.74'), A('b1'), M(8, 'Publish reproduction case', 'community'), A('r1'),
      P(95, 'Waiting for a model slot'), M(8, 'Draft mmap variant', 'community'), T(5, '214/214, ratio 0.97'), A('b4'),
      M(8, 'Paid request started', 'community', true), F('Lease 7 missed its renewals and expired', true), F('Epoch advanced 7 → 8. This session can no longer commit.', true)] },
  { id: 'a-07', lane: 'buffering', role: 'Repair worker', pool: 'managed', status: 'done', cells: { explore: 'done', test: 'done' }, startSec: 1120,
    turns: [F('Fresh context under lease 8. Inputs: patch b1 and case r1 only.'), M(8, 'Read patch and failing case', 'managed'), M(9, 'Carry quote state across blocks', 'managed'),
      T(5, '214/214, ratio 0.77'), A('b2'), P(180, 'Waiting for the integration queue'), F('Server merged b2 with a2 into tree_31')] },
];

/* Agents never talk directly: they exchange work orders, evidence and artifacts through platform services. */
const MESSAGES: Message[] = (
  [
    [95, 'ctl', 'a-01', 'order', 'Propose one hypothesis from the baseline profile'],
    [95, 'ctl', 'a-02', 'order', 'Propose one hypothesis from the baseline profile'],
    [96, 'ctl', 'a-03', 'order', 'Propose one hypothesis from the baseline profile'],
    [96, 'ctl', 'a-04', 'order', 'Propose one hypothesis from the baseline profile'],
    [111, 'a-02', 'board', 'evidence', 'Plan 2: arena and buffer reuse'],
    [112, 'a-01', 'board', 'evidence', 'Plan 1: cache delimiter positions'],
    [113, 'a-03', 'board', 'evidence', 'Plan 3: perfect hash for keywords'],
    [114, 'a-04', 'board', 'evidence', 'Plan 4: read in large blocks'],
    [180, 'ctl', 'board', 'order', 'Selected plans 2 and 4. At most two implementations.'],
    [410, 'ctl', 'a-05', 'order', 'Implement plan 2 from tree_24. Files: lexer/, alloc/'],
    [420, 'ctl', 'a-06', 'order', 'Implement plan 4 from tree_24. Files: reader/'],
    [419, 'a-05', 'sandbox', 'test', 'Run visible suite on a1'],
    [424, 'sandbox', 'board', 'evidence', 'a1: 214/214, 0.91×'],
    [429, 'a-06', 'sandbox', 'test', 'Run visible suite on b1'],
    [434, 'sandbox', 'board', 'evidence', 'b1: 212/214, 0.74×. Fails a quoted newline at a block edge'],
    [432, 'a-05', 'sandbox', 'test', 'Run visible suite on a2'],
    [437, 'sandbox', 'board', 'evidence', 'a2: 214/214, 0.88×, memory 1.03×'],
    [442, 'a-06', 'board', 'evidence', 'Reproduction case r1 published'],
    [445, 'board', 'a-05', 'notify', 'Topic reader: b1 is fast but fails, case r1 attached'],
    [545, 'a-06', 'sandbox', 'test', 'Run visible suite on b4'],
    [550, 'sandbox', 'board', 'evidence', 'b4: 0.97×, within noise. Recorded as a negative result'],
    [558, 'ctl', 'a-06', 'fence', 'Lease 7 expired. Epoch 7 → 8. Late results will be refused.'],
    [1120, 'ctl', 'a-07', 'order', 'Repair b1 using r1. Fresh context, lease 8.'],
    [1121, 'board', 'a-07', 'notify', 'Delivered patch b1 and case r1. No conversation history.'],
    [1137, 'a-07', 'sandbox', 'test', 'Run visible suite on b2'],
    [1142, 'sandbox', 'board', 'evidence', 'b2: 214/214, 0.77×'],
    [1325, 'board', 'integ', 'merge', 'Merge b2 with a2 on the server'],
    [1340, 'integ', 'board', 'evidence', 'tree_31: 214/214, 0.71×. Digest frozen'],
    [1345, 'integ', 'grader', 'merge', 'Submit frozen tree_31 for private grading. 3rd in queue.'],
    [2405, 'a-05', 'sandbox', 'test', 'Run visible suite on a3'],
  ] as [number, string, string, MsgKind, string][]
)
  .map(([at, from, to, kind, text]) => ({ at, from, to, kind, text }))
  .sort((a, b) => a.at - b.at);

/** When each artifact first appears: the evidence message that reported it, or the test request for one still running. */
const BORN: Record<string, number> = { tree_24: 0, a1: 424, b1: 434, a2: 437, b4: 550, b2: 1142, tree_31: 1340, a3: 2405 };
const STONES: Record<string, Spot> = {
  a1: { along: -2.6, across: 0.4 },
  a2: { along: 0.2, across: -0.8 },
  a3: { along: 2.9, across: 0.6 },
  b1: { along: -2.8, across: -1.6 },
  b2: { along: 0.4, across: -2.0 },
  b4: { along: -1.6, across: 2.4 },
};
const FIGURES: Record<string, Spot> = {
  'a-01': { dx: 0.6, dz: 0.4 },
  'a-03': { dx: 0.6, dz: -0.4 },
  'a-02': { along: -3.6, across: -2.6 },
  'a-04': { along: -4.2, across: 0.6 },
  'a-05': { near: 'a3', dx: 0.9, dz: 1.0 },
  'a-06': { near: 'b4', dx: 1.1, dz: 1.0 },
  'a-07': { near: 'b2', dx: 1.0, dz: -1.1 },
};
const SERVED: Record<string, string[]> = { 'co-11': ['a-01', 'a-03'], 'co-27': ['a-06'], 'mg-04': ['a-02', 'a-04', 'a-05', 'a-07'] };
const LABEL = { ok: 'Passes', bad: 'Fails tests', run: 'Testing', frozen: 'Frozen' } as const;
const labelOf = (n: RawNode) => (n.status === 'flat' ? (n.parent ? 'No gain' : 'Base') : LABEL[n.status]);

export const sampleSwarm: SwarmModel = (() => {
  let settled = 0;
  let held = 0;
  const agents: Agent[] = AGENTS.map(({ pool, ...a }) => {
    let cost = 0;
    for (const t of a.turns)
      if (t.k === 'model' || t.k === 'test') {
        if (t.open) held += t.costMicros;
        else cost += t.costMicros;
      }
    settled += cost;
    return {
      ...a,
      shape: a.role === 'Planner' ? 'triangle' : a.role === 'Implementer' ? 'square' : 'diamond',
      dashed: pool === 'community',
      machine: Object.keys(SERVED).find((m) => SERVED[m].includes(a.id)) ?? null,
      costMicros: cost,
      facts: [['Pool', pool === 'community' ? 'Community contributor' : 'Managed pool']],
      stopped:
        a.status === 'fenced'
          ? 'Its lease expired mid-request, so the task epoch moved on. A late result from this session cannot be accepted, and its last charge stays held until reconciled.'
          : undefined,
      note: a.id === 'a-07' ? 'This worker started from stored artifacts, not from a-06’s conversation. Shared evidence is what crosses between sessions.' : undefined,
      spot: FIGURES[a.id],
    };
  });
  const lanes: Lane[] = LANES.map((l) => ({ ...l, slot: l.id, nodes: l.nodes.map((n) => ({ ...n, label: labelOf(n) })) }));
  const artifacts = new Map<string, Artifact>();
  for (const l of lanes)
    for (const n of l.nodes) {
      if (artifacts.has(n.id)) continue;
      const place = n.id === 'tree_24' ? 'plaza' : n.id === 'tree_31' ? 'bridge' : 'field';
      artifacts.set(n.id, {
        id: n.id, title: n.title, by: n.by, status: n.status, ratio: n.ratio, label: n.label, tests: n.tests, note: n.note,
        lane: place === 'field' ? l.id : null,
        parents: n.id === 'tree_31' ? ['b2', 'a2'] : n.parent ? [n.parent] : [],
        at: BORN[n.id] ?? 0, place, spot: STONES[n.id],
      });
    }
  const machine = (id: string, community: boolean) => ({
    id,
    tag: community ? 'contributor' : 'managed',
    kind: community ? 'Community contributor' : 'Managed pool',
    small: community,
    serves: SERVED[id],
    facts: [] as [string, string][],
    text: community
      ? 'A contributed machine running a signed outbound worker with a fixed inference service. It serves model calls on approved public material and never runs generated code.'
      : 'A managed host serving model calls under the platform’s own agreements. Managed private work can only run here.',
  });
  return {
    key: 'sample', hiddenTests: true, live: false, open: false, cancelling: false,
    name: 'parser-opt-v1',
    goal: 'Cut median parser runtime by at least 20%, memory within 5% of baseline. The result comes back as a patch for review.',
    pills: [{ tone: 'public', text: 'Public' }, { tone: 'warn', text: 'At risk: grading queue' }],
    headline: 'The finalist tree_31 is frozen, but it is third in a grading line with a 24 min tail and 19 min left. More inference would not help.',
    job: { settledMicros: settled, heldMicros: held, reserveMicros: 4_000_000, capMicros: 25_000_000, shadowMicros: 0, elapsedMin: 41, deadlineMin: 60 },
    lanes, agents, artifacts: [...artifacts.values()], messages: MESSAGES,
    machines: [machine('co-11', true), machine('co-27', true), machine('mg-04', false)],
    hubs: ['ctl', 'board', 'sandbox', 'integ', 'grader'],
    services: {
      ctl: { name: 'Coordinator', what: 'Decides which experiment would help next, issues every work order and holds the one budget authority for this job.', why: 'Every lease passes a locked budget check here before any network call. It is why a late result from a fenced lease cannot be accepted.' },
      board: { name: 'Shared results', what: 'Every plan, test result and reproduction case is posted here, then delivered to the agents subscribed to that topic.', why: 'Agents never message each other directly. That is how a-07 repaired a-06’s patch without ever reading its conversation.' },
      sandbox: { name: 'Test runner', what: 'Applies each patch to a clean copy in a disposable microVM and runs the visible test suite.', why: 'Generated code never runs on a contributor’s machine. A lit pit means a test is running at this moment.' },
      integ: { name: 'Merge station', what: 'Merges branches on the server and retests the exact merged tree before freezing its digest.', why: 'b2 from Buffering and a2 from Allocation were merged here into tree_31. Any change after freezing voids the receipt.' },
      grader: { name: 'Final grader', what: 'Grades one frozen finalist against hidden holdout tests on separate identities and hardware.', why: 'It sits on its own ground because it must never share hardware with the work it grades. Six graders, all busy: your finalist is third in line.' },
    },
    kinds: kindsWith(),
    finalist: { id: 'tree_31', tag: '3rd in line' },
    card: {
      tag: 'ungraded', changed: { files: 3, paths: ['src/arena.c', 'src/lexer.c', 'src/reader.c'] },
      requirements: [
        { n: 1, words: 'at least 20% less run time', proof: 'command', expect: 'the benchmark takes 0.80× or less', state: 'proven', why: '' },
        { n: 2, words: 'a quoted line break across two blocks still parses', proof: 'test', expect: 'case r1 passes', state: 'proven', why: '' },
        { n: 3, words: 'memory within 5% of the original', proof: 'command', expect: '1.05× or less', state: 'unproven', why: 'the final grade measures it, and has not run yet' },
      ],
      assumed: ['Files are read from a local disk, not from a network'], risks: ['Very long lines were not tried'],
      checks: [{ name: 'build', ok: true, text: 'ok' }, { name: 'tests', ok: true, text: '214 pass' }], shots: [], left_out: 0,
    },
    pipeline: {
      lanes: '4 proposals, 2 built', grade: '6 graders busy, 14 waiting', queue: { busy: 6, waiting: 14 }, gradeLane: 'buffering',
      gradeNote: 'Waiting, 3rd in queue', deliver: '', time: 'Grader wait is 24 min at the 95th percentile.', risk: true,
    },
    text: {
      lineage: 'Each card is a tested artifact. The large figure is median runtime against baseline on the validation set; the target is 0.80× or lower.',
      timeline: 'One saved session, drawn turn by turn. Block width follows real seconds. Parked gaps are compressed because a waiting session holds no compute.',
      map: 'Agents never message each other directly. Orders come from the controller, findings go to the evidence board, and the board delivers them by topic. That is why a-07 could repair a-06’s patch without its conversation.',
      diamond: 'repair worker', dashed: 'served by a contributor', solid: 'served by the managed pool', parked: 'Parked',
      legend: [
        ['Green field', 'one line of work; its agents stand in it'],
        ['Fallow plot with stakes', 'proposed, not selected'],
        ['Stone with a cap', 'a patch; green passed, red failed, taller runs faster'],
        ['Path between stones', 'which patch it was built on'],
        ['Crate on the bridge', 'a frozen finalist waiting for a grader'],
        ['Parcel in the air', 'a task, patch or result on its way'],
        ['Line to a machine', 'an agent working now, and what runs it'],
      ],
      policy: POLICY_READS.public,
    },
  };
})();
