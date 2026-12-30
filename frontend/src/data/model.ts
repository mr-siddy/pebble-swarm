import type { Act, Card } from './api';
import type { Micros } from './types';

/*
 * One swarm, as every view draws it: the 3D world, the 2D views and the panels.
 * Two things produce it: `sampleSwarm` (sample.ts, the invented parser-opt-v1) and
 * `liveSwarm` (live.ts, a real job read from swarmd). The views never ask which.
 */

export type Slot = 'allocation' | 'buffering' | 'lookups' | 'scans';
export type ArtifactStatus = 'ok' | 'bad' | 'run' | 'flat' | 'frozen';
export type AgentStatus = 'active' | 'done' | 'fenced';
export type Stage = 'plan' | 'explore' | 'test' | 'grade' | 'deliver';
/** Glyph: triangle plans, square implements, diamond continues from someone else's patch. */
export type Shape = 'triangle' | 'square' | 'diamond';
export type Hub = 'ctl' | 'board' | 'sandbox' | 'integ' | 'grader';
export type MsgKind = 'order' | 'evidence' | 'notify' | 'test' | 'fence' | 'merge';

/** Where something stands: along and across its field, beside an artifact, or off its field's centre. */
export type Spot = { along: number; across: number } | { near: string; dx: number; dz: number } | { dx: number; dz: number };

/** A card in the lineage view of one community. */
export interface ArtifactNode {
  id: string;
  title: string;
  by?: string;
  status: ArtifactStatus;
  ratio?: number;
  /** The large figure when there is no ratio. */
  figure?: string;
  /** What the check said, in a word or two. */
  label: string;
  tests: string;
  parent?: string;
  col: number;
  row: number;
  note: string;
}

/** A tested artifact in the world. */
export interface Artifact {
  id: string;
  lane: string | null;
  title: string;
  by?: string;
  status: ArtifactStatus;
  ratio?: number;
  label: string;
  tests: string;
  parents: string[];
  note: string;
  /** Job-clock second it first exists. */
  at: number;
  /** When its test result arrived, if that was later. */
  checkedAt?: number;
  place: 'field' | 'plaza' | 'bridge';
  spot?: Spot;
  /** The patch's digest, if its text can be read. */
  patch?: string;
}

export interface Lane {
  id: string;
  /** Which of the four fields it has in the world. */
  slot: Slot;
  name: string;
  idea: string;
  chosen: boolean;
  nodes: ArtifactNode[];
}

export type Turn = { at?: number } & (
  | { k: 'model'; sec: number; label: string; on: string; costMicros: Micros; open?: boolean }
  | { k: 'test'; sec: number; label: string; costMicros: Micros; open?: boolean }
  | { k: 'work'; sec: number; label: string; open?: boolean }
  | { k: 'park'; sec: number; label: string }
  | { k: 'flag'; label: string; bad?: boolean }
  | { k: 'artifact'; id: string }
);

export interface Agent {
  id: string;
  lane: string;
  role: string;
  /** No agent of the team: its key in HELPERS. Shown, but not counted. */
  helper?: string;
  shape: Shape;
  /** Drawn with a dashed outline: see SwarmModel.text.dashed. */
  dashed: boolean;
  machine: string | null;
  /** What its details show first: the login, key or server it runs on, and the program. */
  runsOn?: [string, string][];
  status: AgentStatus;
  cells: Partial<Record<Stage, AgentStatus>>;
  startSec: number;
  /** Live swarms only: when it stopped. The sample derives its states from its messages. */
  endSec?: number;
  turns: Turn[];
  /** Live swarms only: what it did, step by step. `at` is on the job clock. */
  acts?: (Pick<Act, 'id' | 'kind' | 'text' | 'detail' | 'ok'> & { at: number; endAt?: number })[];
  costMicros: Micros;
  /** Extra rows for the panel. */
  facts: [string, string][];
  /** Why it was stopped, if it was. */
  stopped?: string;
  note?: string;
  /** The patch it handed in; another agent may have handed in the same one first. */
  patch?: string;
  /** What it wrote for later agents (HANDOFF.md, or its plan). */
  notes?: string;
  spot: Spot;
}

export interface Message {
  at: number;
  from: Hub | string;
  to: Hub | string;
  kind: MsgKind;
  text: string;
}

export interface Machine {
  id: string;
  /** Short word for lists, e.g. "managed" or "subscription". */
  tag: string;
  kind: string;
  small: boolean;
  serves: string[];
  text: string;
  facts: [string, string][];
}

export interface Pill {
  tone: string;
  text: string;
}

export interface SwarmModel {
  /** Changes when a different swarm is shown, not when the same one moves on. */
  key: string;
  live: boolean;
  /** The job id, for a live swarm. */
  jobId?: string;
  /** Still running: more can happen. */
  open: boolean;
  cancelling: boolean;
  name: string;
  goal: string;
  pills: Pill[];
  /** The one thing worth knowing now. */
  headline?: string;
  job: {
    settledMicros: Micros;
    heldMicros: Micros;
    reserveMicros: Micros;
    capMicros: Micros;
    /** Subscription usage at list prices: reported, never charged. */
    shadowMicros: Micros;
    elapsedMin: number;
    deadlineMin: number;
  };
  lanes: Lane[];
  agents: Agent[];
  artifacts: Artifact[];
  messages: Message[];
  machines: Machine[];
  hubs: Hub[];
  services: Record<Hub, { name: string; what: string; why: string }>;
  kinds: Record<MsgKind, { name: string; color: string }>;
  /** The frozen artifact, and where it is in grading. */
  finalist: { id: string; tag: string } | null;
  /** The chat it was asked in, for a typed task. */
  chatId?: string;
  /** False for a typed task: the final check then repeats the project's own tests. */
  hiddenTests: boolean;
  /** What the result does of what was asked, once there is one. */
  card?: Card;
  /** The final grader's own verdict, once there is one. */
  finalPassed?: boolean;
  pipeline: {
    lanes: string;
    grade: string;
    /** Graders busy and finalists waiting, if there is a shared queue. */
    queue?: { busy: number; waiting: number };
    gradeLane: string | null;
    gradeNote: string;
    deliver: string;
    time: string;
    risk: boolean;
  };
  text: {
    lineage: string;
    timeline: string;
    map: string;
    diamond: string;
    dashed: string;
    solid: string;
    parked: string;
    legend: [string, string][];
    policy: string;
  };
}

const NAMES: Record<MsgKind, string> = {
  order: 'Task',
  evidence: 'Result',
  notify: 'Notes',
  test: 'To be tested',
  fence: 'Stopped',
  merge: 'Final check',
};
const COLORS: Record<MsgKind, string> = {
  order: 'var(--ink)',
  evidence: 'var(--public)',
  notify: 'var(--managed)',
  test: 'var(--owner)',
  fence: 'var(--bad)',
  merge: 'var(--sealed)',
};
export const kindsWith = (over: Partial<Record<MsgKind, string>> = {}): SwarmModel['kinds'] =>
  Object.fromEntries((Object.keys(NAMES) as MsgKind[]).map((k) => [k, { name: over[k] ?? NAMES[k], color: COLORS[k] }])) as SwarmModel['kinds'];

export const laneOf = (m: SwarmModel, id: string | null | undefined) => m.lanes.find((l) => l.id === id);
export const agentOf = (m: SwarmModel, id: string | null | undefined) => m.agents.find((a) => a.id === id);
export const artifactOf = (m: SwarmModel, id: string | null | undefined) => m.artifacts.find((a) => a.id === id);
/** The sample's agents. swarmd names the real ones (swarm/names.py), and there the name is the id. */
const STONES = ['Flint', 'Opal', 'Jasper', 'Slate', 'Amber', 'Onyx', 'Coral', 'Basalt', 'Pearl', 'Quartz'];
/** Agents and patches by their plain names, inside our own sentences: a-02 is Opal, p1 is Patch 1. */
export const plain = (text: string): string => text.replace(/\ba-0*(\d+)\b/g, (_, n) => STONES[n - 1] ?? `Agent ${n}`).replace(/\b(?:[Pp]atch )?p(\d+)\b/g, 'Patch $1');
export const whoName = (m: SwarmModel, id: string): string => (m.hubs.includes(id as Hub) ? m.services[id as Hub].name : id === 'base' ? 'Original code' : id === 'final' ? 'Finalist' : plain(id));
/** A patch's status at a moment: it stands untested until its result arrives. */
export const resultAt = (a: Artifact, t: number): ArtifactStatus => (a.checkedAt !== undefined && t < a.checkedAt - 0.05 ? 'run' : a.status);
/** Turns that are no agent's (swarm/names.py has their names): the proofs, the check of the result, and the merge by code. */
export const HELPERS: Record<string, { role: string; task: string; now: string; done: string }> = {
  proof: { role: 'Writes the proofs', task: 'Write tests for what was asked', now: 'Writing the proofs', done: 'Wrote the proofs' },
  check: { role: 'Checks the result', task: 'Check the result', now: 'Checking the result', done: 'Checked the result' },
  merge: { role: 'Puts the parts together', task: 'Put the parts together', now: 'Putting the parts together', done: 'Put the parts together' },
};
/** The agents of the team, without those. */
export const team = (all: Agent[]) => all.filter((a) => !a.helper);
export const activeCount = (m: SwarmModel) => team(m.agents).filter((a) => a.status === 'active').length;

/** An agent's state at a moment of the job clock. */
export function statusAt(m: SwarmModel, a: Agent, t: number): AgentStatus | 'absent' {
  if (m.live) {
    // events and attempts are stamped a moment apart, so half a second does not count
    if (t < a.startSec - 0.5) return 'absent';
    return a.endSec === undefined || t < a.endSec - 0.5 ? (a.endSec === undefined ? a.status : 'active') : a.status === 'active' ? 'done' : a.status;
  }
  const own = m.messages.filter((x) => x.from === a.id || x.to === a.id);
  if (t < (own[0]?.at ?? 0)) return 'absent';
  const fence = own.find((x) => x.kind === 'fence');
  if (fence && t >= fence.at) return 'fenced';
  if (a.status === 'active' && t >= m.messages[m.messages.length - 1].at) return 'active';
  return own.some((x) => x.at <= t && t - x.at < 30) ? 'active' : 'done';
}

export type AgentAct = NonNullable<Agent['acts']>[number];
const DOING: Record<AgentAct['kind'], [now: string, done: string]> = {
  say: ['Says', 'Said'], read: ['Reading', 'Read'], edit: ['Editing', 'Edited'], search: ['Searching for', 'Searched for'],
  run: ['Running', 'Ran'], test: ['Testing with', 'Tested with'], other: ['Using', 'Used'],
};
/** An act was still open at `t`, whatever became of it later. */
export const actOpen = (x: AgentAct, t: number) => x.ok === null || (x.endAt !== undefined && t < x.endAt);
export const actName = (x: AgentAct, t = Infinity) => DOING[x.kind][actOpen(x, t) ? 0 : 1];
/** What a working agent does at `t`, in a few words: `Editing invoice.py`. */
export function doing(a: Agent, t: number): string | undefined {
  const x = a.acts?.filter((k) => k.at <= t && k.kind !== 'say').at(-1);
  return x && `${actName(x, t)} ${x.text.length > 48 ? x.text.slice(0, 47) + '…' : x.text}`;
}
