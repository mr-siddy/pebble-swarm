import { create } from 'zustand';
import { api, type LocalModels } from '../data/api';

/*
 * Connecting a model of this computer takes up to minutes, and swarmd does it by itself: this only asks how
 * it goes. So a reloaded page or a second tab sees the same, and each shows the result once.
 */
interface LocalConnect {
  /** The model being loaded. */
  tag: string | null;
  error: string | null;
  /** The last one that was connected; a new object each time. */
  connected: { name: string; source: string; message: string | null } | null;
}

export const useLocalConnect = create<LocalConnect>(() => ({ tag: null, error: null, connected: null }));
const get = useLocalConnect.getState;
const set = useLocalConnect.setState;

const POLL_MS = 2000;
/** Which result this browser has shown, by when that connecting started. */
const SEEN = 'swarm.local';
let timer: ReturnType<typeof setTimeout> | undefined;
let asking = false;
let epoch = 0;

function take({ connecting: c, models }: Pick<LocalModels, 'connecting' | 'models'>) {
  clearTimeout(timer);
  const waited = get().tag !== null;
  if (c?.state === 'loading') {
    if (get().tag !== c.tag) set({ tag: c.tag, error: null, connected: null });
    timer = setTimeout(poll, POLL_MS);
  } else if (!c) {
    if (waited) set({ tag: null, error: 'swarmd was stopped before the model was connected. Connect it again.' });
  } else if (waited || localStorage.getItem(SEEN) !== c.started_at) {
    localStorage.setItem(SEEN, c.started_at);
    if (c.state === 'failed') set({ tag: null, error: c.message ?? 'The model could not be connected.', connected: null });
    else set({ tag: null, error: null, connected: { name: models.find((m) => m.tag === c.tag)?.name ?? c.tag, source: c.source ?? '', message: c.message } });
  }
}

/** The models, and how the last connecting went. An answer from before a click says nothing about that click. */
export async function readLocal(): Promise<LocalModels> {
  const mine = epoch;
  const a = await api.localModels();
  if (mine === epoch && !asking) take(a);
  return a;
}

export function poll() {
  readLocal().catch(() => {
    clearTimeout(timer);
    if (get().tag === null) return;
    if (api.signedIn()) timer = setTimeout(poll, POLL_MS);
    else set({ tag: null });
  });
}

export async function connectLocal(tag: string) {
  if (get().tag !== null) return;
  set({ tag, error: null, connected: null });
  asking = true;
  epoch++;
  try {
    const connecting = await api.connectLocalModel(tag);
    take({ connecting, models: [] });
  } catch (e) {
    set({ tag: null, error: (e as Error).message });
    // another tab may be loading one, or the answer was lost but the loading began
    setTimeout(poll);
  } finally {
    asking = false;
    epoch++;
  }
}

export const forget = () => set({ error: null, connected: null });
