import { createContext, useContext } from 'react';
import type { SwarmModel } from '../data/model';
import { layoutOf } from '../mine/layout';
import { useStore } from './store';

/** Shows a particular swarm at a particular message below it, whatever the store holds (the miniature in the strata view). */
export const ShowSwarm = createContext<{ m: SwarmModel; msg: number } | null>(null);

/** The swarm on screen, where its things stand, and the moment of the replay. */
export function useSwarm() {
  const fixed = useContext(ShowSwarm);
  const shown = useStore((s) => s.swarm);
  const at = useStore((s) => s.msg);
  const m = fixed?.m ?? shown;
  const msg = Math.max(0, Math.min(fixed?.msg ?? at, m.messages.length - 1));
  return { m, L: layoutOf(m), msg, t: m.messages[msg].at };
}
