import { create } from 'zustand';
import { api, ApiError, type JobBrief, type JobDetail } from '../data/api';
import { liveSwarm } from '../data/live';
import { sampleSwarm } from '../data/sample';
import { go, useStore } from './store';

/*
 * The connection to swarmd: signing in, the list of swarms, and keeping the open one current.
 * It polls while the page is visible: the open swarm every 2 s while it runs, the list more slowly.
 *
 *   sample    not signed in; the world shows the sample swarm
 *   loading   signed in, first answer not here yet
 *   live      swarmd answers
 *   offline   signed in, but swarmd does not answer; what was last read stays on screen
 */
export type Status = 'sample' | 'loading' | 'live' | 'offline';

interface Session {
  status: Status;
  /** Why it is not live, in words for the user. */
  problem: string | null;
  jobs: JobBrief[];
  /** The swarm on screen; null is the sample. */
  jobId: string | null;
  detail: JobDetail | null;
}

export const useSession = create<Session>(() => ({
  status: api.signedIn() ? 'loading' : 'sample',
  problem: null,
  jobs: [],
  jobId: null,
  detail: null,
}));

const LAST = 'swarm.job';
const SAMPLE = 'sample';
const RUNNING_MS = 2000;
const IDLE_MS = 5000;
const get = useSession.getState;
const set = useSession.setState;

let seen = '';
let timer: ReturnType<typeof setTimeout> | undefined;
let round = 0;

/** What of a job's detail can change the picture: everything but the clock, which counts by the minute. */
const signature = (d: JobDetail) => JSON.stringify({ ...d, now: d.state === 'closed' ? '' : d.now.slice(0, 16) });

function show(d: JobDetail) {
  const s = signature(d);
  if (s === seen) return;
  seen = s;
  set({ detail: d });
  useStore.getState().setSwarm(liveSwarm(d));
}

export function fail(e: unknown) {
  if (!(e instanceof ApiError)) throw e;
  if (e.status === 401) {
    seen = '';
    set({ status: 'sample', problem: 'This browser is signed out. Sign-ins end when swarmd restarts, or after 12 hours.', jobs: [], jobId: null, detail: null });
    useStore.getState().setSwarm(sampleSwarm);
  } else set({ status: 'offline', problem: e.message });
}

/** One round of reading. A newer round, started by the user opening something, makes an older one's answer stale. */
async function read() {
  const mine = ++round;
  clearTimeout(timer);
  try {
    if (!api.signedIn()) return;
    const id = get().jobId;
    const [jobs, d] = await Promise.all([api.jobs(), id ? api.detail(id) : null]);
    if (mine !== round) return;
    set({ status: 'live', problem: null, jobs });
    if (d) show(d);
  } catch (e) {
    if (mine !== round) return;
    if (e instanceof ApiError && e.status === 404) openSample();
    else fail(e);
  } finally {
    if (mine === round && api.signedIn()) {
      const { detail, status } = get();
      timer = setTimeout(tick, status === 'live' && detail && detail.state !== 'closed' ? RUNNING_MS : IDLE_MS);
    }
  }
}
function tick() {
  if (document.hidden) timer = setTimeout(tick, RUNNING_MS);
  else void read();
}
export const refresh = read;

export async function openJob(id: string) {
  localStorage.setItem(LAST, id);
  if (get().jobId !== id) {
    seen = '';
    set({ jobId: id, detail: null });
  }
  await read();
}

export function openSample() {
  localStorage.setItem(LAST, SAMPLE);
  seen = '';
  set({ jobId: null, detail: null });
  useStore.getState().setSwarm(sampleSwarm);
}

/** Addresses that change what is shown rather than where in it you are. True if it was one. */
export function route(hash: string): boolean {
  const h = hash.replace(/^#/, '');
  const to = (next: string) => {
    history.replaceState(null, '', '#' + next);
    useStore.getState().applyHash(next);
  };
  if (h.startsWith('connect=')) {
    // the code works once: take it out of the address and the history before anything else
    to('jobs');
    void signIn(h.slice(8));
  } else if (h.startsWith('graph-job-')) {
    to('graph-swarm');
    void openJob(h.slice(10));
  } else if (h.startsWith('job-')) {
    to('network');
    void openJob(h.slice(4));
  } else if (h === SAMPLE) {
    openSample();
    to('network');
  } else return false;
  return true;
}

async function signIn(code: string) {
  set({ status: 'loading', problem: null });
  try {
    await api.signIn(code);
  } catch (e) {
    if (!(e instanceof ApiError)) throw e;
    set({ status: api.signedIn() ? 'loading' : 'sample', problem: e.status === 0 ? e.message : 'That sign-in link has expired or was already used. Run swarm ui again for a new one.' });
    if (!api.signedIn()) return;
  }
  await begin();
}

/** The first read: reopen the last swarm, or the newest, or say there is none. */
async function begin() {
  const last = localStorage.getItem(LAST);
  try {
    const jobs = await api.jobs();
    set({ jobs });
    const id = last === SAMPLE ? null : (jobs.find((j) => j.job_id === last) ?? jobs[0])?.job_id;
    if (id) return await openJob(id);
    set({ status: 'live', problem: null });
    if (last !== SAMPLE && useStore.getState().level === 'network') go('jobs');
    await read();
  } catch (e) {
    fail(e);
    if (api.signedIn()) timer = setTimeout(begin, IDLE_MS);
  }
}

export function start() {
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && api.signedIn() && get().status !== 'loading') void read();
  });
  if (api.signedIn() && !location.hash.startsWith('#connect=') && !/^#(graph-)?job-/.test(location.hash)) void begin();
}
