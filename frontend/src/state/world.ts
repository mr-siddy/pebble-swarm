import { useEffect } from 'react';
import { create } from 'zustand';
import { api, ApiError, type World } from '../data/api';
import { fail, useSession } from './session';

/* All your swarms with their agents, read again every few seconds while their graph is open. */

export const useWorld = create<{ world: World | null }>(() => ({ world: null }));

const RUNNING_MS = 2000;
const IDLE_MS = 5000;
let seen = '';

export function useWorldFeed(on: boolean) {
  const signedIn = useSession((s) => s.status !== 'sample');
  useEffect(() => {
    if (!on || !signedIn) return;
    let over = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      let wait = IDLE_MS;
      if (!document.hidden)
        try {
          const w = await api.world();
          if (over) return;
          if (w.swarms.some((s) => s.state !== 'closed')) wait = RUNNING_MS;
          const now = JSON.stringify([w.total, w.swarms]);
          if (now !== seen || !useWorld.getState().world) {
            seen = now;
            useWorld.setState({ world: w });
          }
          if (useSession.getState().status === 'offline') useSession.setState({ status: 'live', problem: null });
        } catch (e) {
          if (over) return;
          if (!(e instanceof ApiError)) throw e;
          if (e.status === 401) useWorld.setState({ world: null });
          fail(e);
        }
      if (!over) timer = setTimeout(read, wait);
    };
    void read();
    return () => {
      over = true;
      clearTimeout(timer);
    };
  }, [on, signedIn]);
  return useWorld((s) => s.world);
}
