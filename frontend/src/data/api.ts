/*
 * The client for swarmd's local API. The browser signs in with the one-time code that
 * `swarm ui` puts after the # of its link; the session token it gets is kept for this
 * origin only and sent as a bearer token (see src/swarm/webui.py).
 */

export interface Call {
  model: string;
  started_at: string;
  ended_at: string | null;
  input_tokens: number;
  output_tokens: number;
  cost_micros: number;
  estimated: boolean;
}

/** One thing an agent did, read from its own output: shown, never used to judge its work. */
export interface Act {
  id: number;
  kind: 'say' | 'read' | 'edit' | 'search' | 'run' | 'test' | 'other';
  /** What it said, the file, or the command. */
  text: string;
  /** Lines changed, or the last line a test run printed. */
  detail: string;
  /** null while it runs. */
  ok: boolean | null;
  started_at: string;
  ended_at: string | null;
}

export interface Attempt {
  id: string;
  kind: 'baseline' | 'explore' | 'merge' | 'grade';
  /** route: the orchestrator, which gives the work to the others. proof, check, merge: no agent's turn, see HELPERS in model.ts. */
  role: 'work' | 'plan' | 'route' | 'reply' | 'proof' | 'check' | 'merge';
  lane: number;
  wave: number;
  source: string | null;
  state: 'running' | 'succeeded' | 'failed' | 'lost';
  started_at: string;
  ended_at: string | null;
  lost_reason: string | null;
  parent_digest: string | null;
  charged_micros: number;
  held_micros: number;
  shadow_micros: number;
  calls: Call[];
  /* explore attempts only */
  /** What people call this agent; it says nothing about its login (`source`). */
  name: string;
  /** The project's agent whose turn this is; null if the job belongs to no project. */
  agent_id?: string | null;
  /** What it was told: the task the orchestrator wrote, or the swarm's own words. */
  told?: { task?: string; brief?: string; joins?: string[] };
  /** The newest ones, oldest first. */
  steps: Act[];
  patch_digest: string | null;
  ended_by: string | null;
  summary: string;
  error: string | null;
  notes: string;
}

export interface Stage {
  reason?: string;
  executed?: number;
  /** Typed tasks only: whether any of the project's tests ran. */
  tested?: boolean;
  failures?: number;
  errors?: number;
  median_ratio?: number;
  mem_ratio?: number;
  /** `environment`, `app`: whether the packages are there, and the app started. */
  ok?: boolean;
  started?: boolean;
  /** `checks`: the project's own commands. `before`: how it went without the patch; null if nobody knows. */
  list?: { name: string; ok: boolean; before?: boolean | null; changed_by_patch?: boolean }[];
}

/** What a result does of what was asked, made by swarmd from its checks (src/swarm/card.py). */
export interface Card {
  tag: 'proven' | 'unproven' | 'failed' | 'ungraded';
  changed: { files: number; paths: string[] };
  /** None for a round of before there were any, and for a prepared task. */
  requirements: { n: number; words: string; proof: string; expect: string; state: 'proven' | 'unproven' | 'failed'; why: string }[];
  assumed: string[];
  /** The checker's words, which nothing shows; but the first `known` of them are what code saw was not done or not checked. */
  risks: string[];
  known?: number;
  /** ok is null if it says nothing about the result. */
  checks: { name: string; ok: boolean | null; text: string }[];
  /** Screenshots, each of a requirement. */
  shots: { n: number; digest: string }[];
  /** Files the agents made that git ignores. */
  left_out: number;
}

export interface Evidence {
  digest: string;
  stage: 'screen' | 'final';
  verdict: string;
  at: string;
  stages: Record<string, Stage | undefined>;
}

export interface JobSource {
  name: string;
  kind: 'subscription' | 'api' | 'endpoint';
  agent: string;
  model: string;
  roles: string[];
  blocked: boolean;
}

export interface JobDetail {
  job_id: string;
  name: string;
  goal: string;
  /** open: a task typed in a chat, which has no hidden tests. */
  kind: 'bugfix' | 'perf' | 'open' | null;
  chat_id?: string | null;
  /** What the project it belongs to is called. */
  project?: string | null;
  state: 'open' | 'grading' | 'settling' | 'closed';
  outcome: string | null;
  reason: string | null;
  strategy: string;
  created_at: string;
  deadline: string;
  now: string;
  cancel_requested: boolean;
  cap: number;
  charged_micros: number;
  held_micros: number;
  reserve_left_micros: number;
  shadow_micros: number;
  running_sessions: number;
  max_sessions: number | null;
  target_ratio: number | null;
  task_error: string | null;
  baseline: { ok: boolean; check_seconds: number; visible_tests: number | null } | null;
  baseline_at: string | null;
  frozen_digest: string | null;
  sources: JobSource[];
  attempts: Attempt[];
  evidence: Evidence[];
  events: { id: number; topic: string; at: string; payload: Record<string, unknown> }[];
  /** Not there while it runs, and if it changed nothing. */
  card?: Card | null;
}

export interface JobBrief {
  job_id: string;
  name: string;
  state: JobDetail['state'];
  outcome: string | null;
  strategy: string;
  created_at: string;
  cap_micros: number;
  spent_micros: number;
  cancel_requested: boolean;
  sessions: number;
  running_sessions: number;
  /** Patches tested so far, and how many passed. */
  checked: number;
  passed: number;
  /** Whether the final grade passed; null if there was none. */
  graded: boolean | null;
  reason?: string | null;
  /** Asked in a chat, so without hidden tests; and whether any of the project's tests ran. */
  typed?: boolean;
  tested?: boolean | null;
  /** The project's swarm it belongs to, and what that is called. */
  chat_id?: string | null;
  project?: string | null;
}

/** One agent of a swarm, as the graph of all swarms needs it: how its latest turn went. */
export interface WorldAgent {
  id: string;
  /** That turn, and the round it was in. */
  attempt_id: string;
  job_id: string;
  turns: number;
  /** From when to when it worked, turn by turn. null: it still does, or nobody noted the end. */
  worked: [string, string | null][];
  name: string;
  role: Attempt['role'];
  source: string | null;
  state: Attempt['state'];
  started_at: string;
  ended_at: string | null;
  patch: boolean;
  /** Of the visible tests; null while there is none. */
  verdict: string | null;
  /** The agent whose patch it started from. */
  built_on: string | null;
  /** The agents whose parts were put together for it. */
  joins: string[];
}

/** What came of one message, or of one task. */
export interface Round {
  job_id: string;
  /** The first words of the message. */
  text: string;
  state: JobDetail['state'];
  outcome: string | null;
  reason: string | null;
  strategy: string;
  created_at: string;
  closed_at: string | null;
  tested: boolean | null;
  cancel_requested: boolean;
}

/** A project has one swarm; so has a task that belongs to no project. What a round has, too, is about the latest one. */
export interface WorldSwarm extends Omit<Round, 'text'> {
  id: string;
  name: string;
  folder: string | null;
  spent_micros: number;
  typed: boolean;
  chat_id: string | null;
  /** Oldest first. */
  rounds: Round[];
  experiment: string | null;
  agents: WorldAgent[];
}

/** Your newest swarms, oldest first. `total` counts the ones left out too. */
export interface World {
  now: string;
  total: number;
  swarms: WorldSwarm[];
}

export interface ChatBrief {
  id: string;
  title: string;
  /** Called like its folder. */
  name: string;
  /** The folder its files were copied from; null for a new project. */
  folder: string | null;
  /** Files not copied because they look like secrets. */
  left_out: number;
  created_at: string;
  last_at: string;
  messages: number;
  job_id: string;
  working: boolean;
  outcome: string | null;
}

export interface Chat {
  id: string;
  title: string;
  name: string;
  folder: string | null;
  left_out: number;
  /** Large files that git does not track, not copied because there was no room. */
  too_large: number;
  created_at: string;
  /** Messages up to this position are from before you started anew. */
  fresh_from: number;
  /** The orchestrator first. */
  agents: { id: string; name: string; kind: 'orchestrator' | 'worker'; source: string; working: boolean }[];
  messages: ChatMessage[];
}

/** What you wrote to a project's swarm, and what became of it. */
export interface ChatMessage {
  id: string;
  position: number;
  text: string;
  at: string;
  /** started: it has a round. waiting: for the round before it. telling, told: it goes to an agent that works. */
  state: 'started' | 'waiting' | 'telling' | 'told' | 'dropped' | 'failed';
  job_id: string | null;
  /** The agent it is for; null is the orchestrator. */
  to: string | null;
  to_name: string | null;
  facts: { failed?: string; changed?: string[]; set_aside?: boolean };
}

export interface Ask {
  text: string;
  strategy: string;
  sources: string[];
  /** Left out: as many as the strategy needs. */
  max_sessions?: number;
  cap_usd: number;
  to?: string | null;
  /** The same one again is the same message. */
  message_id: string;
}

export interface Source {
  name: string;
  kind: JobSource['kind'];
  agent: string;
  model: string;
  max_parallel: number | null;            // null: no limit
  base_url: string | null;
  key_env: string | null;
  key_loaded: boolean;
  input_micros_per_mtok: number | null;
  output_micros_per_mtok: number | null;
  blocked_until: string | null;
}

/** The last model that swarmd was asked to connect since it started. `message` of a connected one: what to know. */
export interface Connecting {
  tag: string;
  state: 'loading' | 'failed' | 'connected';
  message: string | null;
  source: string | null;
  started_at: string;
}

/** What Ollama has on this computer. licence and tested are null for a model that is not in our list. */
export interface LocalModels {
  state: 'ready' | 'not_running' | 'too_old';
  message: string | null;
  /** What helps when there is no model to choose; null if no command does. */
  setup_command: string | null;
  connecting: Connecting | null;
  models: { tag: string; name: string; size_bytes: number; licence: string | null; tested: string | null; memory_gb: number | null; suggested: boolean; connected: boolean }[];
}

export interface TaskInfo {
  path: string;
  name: string;
  kind: string;
  goal: string;
  cap_micros: number;
  ttl_s: number;
  max_sessions: number;
}

/** One start of a run. A try something else disturbed is `interrupted` and does not count. */
export interface Try {
  job_id: string | null;
  state: 'running' | 'counted' | 'interrupted';
  reason: string | null;
  outcome: string | null;
  cost_micros: number;
  elapsed_s: number | null;
}

export interface Run {
  position: number;
  task: string;
  repeat: number;
  strategy: string;
  state: 'waiting' | 'running' | 'counted';
  tries: Try[];
}

/** low or high null: no bound could be worked out on that side. */
export interface Interval {
  value: number | null;
  low: number | null;
  high: number | null;
}

export interface ExperimentBrief {
  id: string;
  name: string;
  mode: 'trial' | 'api';
  source: string;
  model: string;
  strategies: string[];
  repeats: number;
  state: 'running' | 'paused' | 'done' | 'cancelled';
  pause_reason: string | null;
  created_at: string;
  total_runs: number;
  counted_runs: number;
  cost_micros: number;
  cost_is_estimate: boolean;
}

export interface StrategyResult {
  strategy: string;
  runs: number;
  accepted: number;
  cost_micros: number;
  cost_per_accepted_micros: number | null;
  median_s: number | null;
  accepted_within: { share: number; time: number; spend: number }[];
}

export interface Comparison {
  strategy: string;
  tasks: number;
  pairs: number;
  accepted_difference: Interval;
  cost_ratio: Interval;
  acceptance: string;
  cost: string;
}

export interface Experiment extends ExperimentBrief {
  runs: Run[];
  report: { reference: string; tasks: number; min_tasks: number; strategies: StrategyResult[]; comparisons: Comparison[]; notes: string[] };
}

export interface Result {
  outcome: string;
  bundle_path: string | null;
}

const KEY = 'swarm.session';
let token: string | null = typeof localStorage !== 'undefined' ? localStorage.getItem(KEY) : null;
const keep = (t: string | null) => {
  token = t;
  if (t) localStorage.setItem(KEY, t);
  else localStorage.removeItem(KEY);
};

/** status 0: swarmd did not answer. */
export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

const DOWN = 'swarmd is not answering. Is it running?';
const TIMEOUT_MS = 30_000;

async function call(method: string, path: string, body?: unknown): Promise<Response> {
  let r: Response;
  try {
    r = await fetch(path, {
      method,
      headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch {
    throw new ApiError(0, DOWN);
  }
  if (r.ok) return r;
  if (r.status === 401) keep(null);
  const answer = await r.text();
  // the dev server answers for a swarmd that is down with an empty 500
  if (r.status === 502 || r.status === 504 || (r.status === 500 && !answer)) throw new ApiError(0, DOWN);
  let message = `swarmd answered with an error (${r.status})`;
  try {
    const d = JSON.parse(answer).detail;
    if (typeof d === 'string') message = d;
    else if (Array.isArray(d)) message = d.map((x: { loc?: unknown[]; msg?: string }) => `${x.loc?.[x.loc.length - 1] ?? ''}: ${x.msg ?? ''}`).join('; ');
  } catch {
    /* not JSON */
  }
  throw new ApiError(r.status, message);
}
const get = async <T>(path: string) => (await call('GET', path)).json() as Promise<T>;
const post = async <T>(path: string, body: unknown) => (await call('POST', path, body)).json() as Promise<T>;

export const api = {
  signedIn: () => token !== null,
  signIn: async (code: string) => keep((await post<{ token: string }>('/ui/session', { code })).token),
  jobs: async () => (await get<{ jobs: JobBrief[] }>('/jobs')).jobs,
  world: () => get<World>('/world'),
  detail: (id: string) => get<JobDetail>(`/jobs/${id}/detail`),
  result: (id: string) => get<Result>(`/jobs/${id}/result`),
  patch: async (id: string, digest: string) => (await call('GET', `/jobs/${id}/patches/${digest}`)).text(),
  shot: async (id: string, digest: string) => (await call('GET', `/jobs/${id}/shots/${digest}`)).blob(),
  file: async (id: string, digest: string, path: string) => (await call('GET', `/jobs/${id}/patches/${digest}/file?path=${encodeURIComponent(path)}`)).text(),
  project: async (id: string, digest: string) => (await call('GET', `/jobs/${id}/patches/${digest}/project.zip`)).blob(),
  chats: async () => (await get<{ chats: ChatBrief[] }>('/chats')).chats,
  chat: (id: string) => get<Chat>(`/chats/${id}`),
  startChat: (id: string, ask: Ask, folder: string | null) => post<{ id: string; job_id: string | null }>('/chats', { id, ...ask, folder }),
  sendMessage: (id: string, ask: Ask) => post<{ id: string; job_id: string | null }>(`/chats/${id}/messages`, ask),
  takeBack: (id: string, message: string) => call('DELETE', `/chats/${id}/messages/${message}`),
  startAnew: (id: string) => post(`/chats/${id}/fresh`, {}),
  cancel: (id: string) => call('POST', `/jobs/${id}/cancel`),
  submit: (body: Record<string, unknown>) => post<{ job_id: string }>('/jobs', body),
  tasks: async () => (await get<{ tasks: TaskInfo[] }>('/tasks')).tasks,
  sources: async () => (await get<{ sources: Source[] }>('/sources')).sources,
  command: async () => (await get<{ command?: string }>('/healthz')).command,
  connect: (body: Record<string, unknown>) => post<Source>('/sources', body),
  localModels: () => get<LocalModels>('/local-models'),
  connectLocalModel: (tag: string) => post<Connecting>('/local-models/connect', { tag }),
  experiments: async () => (await get<{ experiments: ExperimentBrief[] }>('/experiments')).experiments,
  experiment: (id: string) => get<Experiment>(`/experiments/${encodeURIComponent(id)}`),
  changeExperiment: (id: string, action: 'pause' | 'resume' | 'cancel') => call('POST', `/experiments/${encodeURIComponent(id)}/${action}`),
  disconnect: (name: string) => call('DELETE', `/sources/${encodeURIComponent(name)}`),
};
