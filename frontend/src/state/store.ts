import { create } from 'zustand';
import type { Lens } from '../data/types';
import { agentOf, artifactOf, laneOf, type Hub, type SwarmModel } from '../data/model';
import { sampleSwarm } from '../data/sample';
import type { StepId } from '../data/steps';

export type Level = 'chat' | 'jobs' | 'experiments' | 'network' | 'graph' | 'swarm' | 'lane' | 'agent';
export type SwarmView = 'map' | 'pipeline';

export type Selection =
  | { kind: 'swarm'; index: number }
  | { kind: 'grader' }
  | { kind: 'scheduler' }
  | { kind: 'pool'; pool: import('../data/types').Pool; rack: number }
  // parts of your own swarm, in the 3D swarm world
  | { kind: 'agent'; id: string }
  | { kind: 'artifact'; id: string }
  | { kind: 'service'; id: Hub }
  | { kind: 'community'; id: string }
  | { kind: 'machine'; id: string }
  | { kind: 'step'; id: StepId }
  | { kind: 'help'; id: 'help' }
  | null;

/**
 * Which 3D world level 1 shows. 'mine' is the viewer's own swarm and is the
 * default; 'network' is the billion-session network view, kept for later and
 * reachable with ?world=network.
 */
export type WorldMode = 'mine' | 'network';
export const WORLD_MODE: WorldMode =
  typeof location !== 'undefined' && new URLSearchParams(location.search).get('world') === 'network' ? 'network' : 'mine';

/** In the default mode, level 1 shows either your own swarm or every swarm as an archipelago. */
export type Scope = 'mine' | 'all';

export interface Lod {
  /** Sessions represented by one grain on screen right now. */
  perGrain: number;
  grains: number;
  /** Which buffer is drawing the focused swarm, if any. */
  focus: number | null;
}

interface State {
  level: Level;
  view: SwarmView;
  /** The swarm on screen: the sample, or a real one (state/session.ts puts it here). */
  swarm: SwarmModel;
  /** The experiment on screen; null is the list of them. */
  experiment: string | null;
  /** The chat on screen, or the last one; null starts a new one. */
  chat: string | null;
  lane: string | null;
  agent: string | null;
  /** What keys 3 and 4 open; null while there is nothing to open. */
  lastLane: string | null;
  lastAgent: string | null;
  artifact: string | null;
  msg: number;
  /** Move on to the next message by itself: while new ones arrive, and during a replay. */
  following: boolean;
  /** The camera goes along with each message. */
  followCam: boolean;
  /** What a plain drag does in your swarm's world; right-drag does the other. */
  drag: 'move' | 'turn';
  setDrag: (d: 'move' | 'turn') => void;
  /** What was open before the present card, for Back. */
  trail: Selection[];
  scope: Scope;
  /** Which graph: every swarm of yours, the sample network, or the swarm on screen. */
  graph: 'world' | 'all' | 'swarm';
  /** The swarm pointed out in the graph of all of them. */
  graphPick: string | null;

  lens: Lens;
  sel: Selection;
  hover: number | null;
  /** Hovered thing in the swarm world, as kind:id. */
  hoverKey: string | null;
  navOpen: boolean;
  panelOpen: boolean;
  lod: Lod;
  /** Bumped to ask the camera to fly somewhere. */
  fly: { index: number; land: boolean; nonce: number } | null;

  setLens: (l: Lens) => void;
  select: (s: Selection) => void;
  setHover: (i: number | null) => void;
  setHoverKey: (k: string | null) => void;
  toggleNav: () => void;
  togglePanel: () => void;
  setLod: (l: Lod) => void;
  flyTo: (index: number, land?: boolean) => void;
  setArtifact: (id: string | null) => void;
  setMsg: (i: number) => void;
  /** Look at one moment, and stay there unless it is the latest. */
  jump: (i: number) => void;
  replay: () => void;
  pause: () => void;
  setFollowCam: (on: boolean) => void;
  /** Open a card, remembering the one it was opened from. */
  open: (s: Selection) => void;
  /** Returns what is open afterwards. */
  back: () => Selection;
  setSwarm: (m: SwarmModel) => void;
  applyHash: (hash: string) => void;
}

/** A sensible community and agent to open first: where the finalist is, else the newest work. */
function lastOf(m: SwarmModel) {
  const lane = m.pipeline.gradeLane ?? m.agents[m.agents.length - 1]?.lane ?? m.lanes.find((l) => l.chosen)?.id ?? null;
  return { lastLane: laneOf(m, lane)?.chosen ? lane : (m.lanes.find((l) => l.chosen)?.id ?? null), lastAgent: m.agents[m.agents.length - 1]?.id ?? null };
}

/** The most messages the picture may lag behind a running swarm. */
export const CATCH_UP = 4;
const same = (a: Selection, b: Selection) => a?.kind === b?.kind && (a && 'id' in a ? a.id : null) === (b && 'id' in b ? b.id : null);

const wide = typeof window !== 'undefined' ? window.innerWidth : 1400;

export const useStore = create<State>((set, get) => ({
  level: 'network',
  view: 'map',
  swarm: sampleSwarm,
  experiment: null,
  chat: null,
  lane: null,
  agent: null,
  ...lastOf(sampleSwarm),
  artifact: null,
  msg: sampleSwarm.messages.length - 1,
  following: true,
  drag: 'move',
  setDrag: (drag) => set({ drag }),
  followCam: false,
  trail: [],
  scope: 'mine',
  graph: 'world',
  graphPick: null,

  lens: 'requester',
  sel: null,
  hover: null,
  hoverKey: null,
  navOpen: wide > 1100,
  panelOpen: wide > 860,
  lod: { perGrain: 1, grains: 0, focus: null },
  fly: null,

  setLens: (lens) => set({ lens }),
  select: (sel) => set({ sel, trail: [] }),
  open: (sel) => {
    const s = get();
    if (same(s.sel, sel)) return;
    set({ sel, trail: s.sel ? [...s.trail, s.sel].slice(-20) : [], followCam: false });
  },
  back: () => {
    const trail = [...get().trail];
    const sel = trail.pop() ?? null;
    set({ sel, trail });
    return sel;
  },
  setHover: (hover) => (get().hover === hover ? undefined : set({ hover })),
  setHoverKey: (hoverKey) => (get().hoverKey === hoverKey ? undefined : set({ hoverKey })),
  toggleNav: () => set((s) => ({ navOpen: !s.navOpen, panelOpen: wide <= 860 ? false : s.panelOpen })),
  togglePanel: () => set((s) => ({ panelOpen: !s.panelOpen, navOpen: wide <= 860 ? false : s.navOpen })),
  setLod: (lod) => {
    const o = get().lod;
    if (o.perGrain !== lod.perGrain || o.grains !== lod.grains || o.focus !== lod.focus) set({ lod });
  },
  flyTo: (index, land = false) => set({ fly: { index, land, nonce: Math.random() } }),
  setArtifact: (artifact) => set({ artifact }),
  setMsg: (msg) => set({ msg }),
  jump: (i) => set((s) => {
    const last = s.swarm.messages.length - 1;
    const msg = Math.max(0, Math.min(last, i));
    return { msg, following: msg === last };
  }),
  replay: () => set((s) => ({ msg: s.msg >= s.swarm.messages.length - 1 ? 0 : s.msg, following: true })),
  pause: () => set({ following: false }),
  setFollowCam: (followCam) => set({ followCam, ...(followCam ? { sel: null, trail: [] } : {}) }),

  setSwarm: (m) => {
    const s = get();
    const end = m.messages.length - 1;
    if (s.swarm.key !== m.key) {
      const inside = s.level === 'lane' || s.level === 'agent';
      // 'All swarms' keeps its own selection
      set({ swarm: m, msg: end, lane: null, agent: null, artifact: null, hoverKey: null, following: true, followCam: false, ...lastOf(m), ...(s.scope === 'mine' ? { sel: null, trail: [] } : {}), ...(inside ? { level: 'network' as const } : {}) });
      if (typeof location !== 'undefined') get().applyHash(location.hash); // it may name a part of this swarm
      return;
    }
    // same swarm, moved on: new messages are played one by one from where the user stands (see
    // useFollow), but never more than a few behind. Someone looking at an earlier one stays there.
    const atEnd = s.following && s.msg >= s.swarm.messages.length - 1;
    const gone = s.scope === 'mine' && s.sel && ((s.sel.kind === 'agent' && !agentOf(m, s.sel.id)) || (s.sel.kind === 'artifact' && !artifactOf(m, s.sel.id)));
    const last = lastOf(m);
    set({ swarm: m, msg: atEnd ? Math.min(end, Math.max(s.msg, end - CATCH_UP)) : Math.min(s.msg, end), lastLane: s.lastLane ?? last.lastLane, lastAgent: s.lastAgent ?? last.lastAgent, ...(gone ? { sel: null, trail: [] } : {}) });
  },

  applyHash: (raw) => {
    const h = raw.replace(/^#/, '') || 'network';
    const prevLevel = get().level;
    if (WORLD_MODE === 'network' && (h === 'swarm' || h === 'swarm-pipeline')) {
      set({ level: 'swarm', view: h === 'swarm' ? 'map' : 'pipeline', lane: null, agent: null });
    } else if (h === 'jobs') {
      set({ level: 'jobs', lane: null, agent: null, scope: 'mine' });
    } else if (h === 'chat' || h.startsWith('chat-')) {
      set({ level: 'chat', chat: h === 'chat' ? null : h.slice(5), lane: null, agent: null, scope: 'mine' });
    } else if (h === 'experiments' || h.startsWith('experiment-')) {
      set({ level: 'experiments', experiment: h === 'experiments' ? null : h.slice(11), lane: null, agent: null, scope: 'mine' });
    } else if (h === 'graph' || h === 'graph-all' || h === 'graph-swarm') {
      const graph = h === 'graph' ? 'world' : h === 'graph-all' ? 'all' : 'swarm';
      set({ level: 'graph', graph, lane: null, agent: null, scope: 'mine', graphPick: null, ...(graph === 'swarm' ? {} : { sel: null, trail: [], followCam: false }) });
    } else if (h.startsWith('lane-')) {
      const lane = laneOf(get().swarm, h.slice(5));
      if (lane?.chosen) set({ level: 'lane', lane: lane.id, lastLane: lane.id, agent: null, artifact: prevLevel === 'lane' ? get().artifact : null });
      else set({ level: 'network', lane: null, agent: null });
    } else if (h.startsWith('agent-') && agentOf(get().swarm, h.slice(6))) {
      const a = agentOf(get().swarm, h.slice(6))!;
      const lane = laneOf(get().swarm, a.lane);
      set({ level: 'agent', agent: a.id, lastAgent: a.id, lane: a.lane, ...(lane?.chosen ? { lastLane: a.lane } : {}) });
    } else if (h === 'all') {
      set({ level: 'network', lane: null, agent: null, scope: 'all', sel: get().scope === 'all' ? get().sel : null });
    } else {
      set({ level: 'network', lane: null, agent: null, ...(h === 'network' ? { scope: 'mine' as const, sel: get().scope === 'mine' ? get().sel : null } : {}) });
    }
  },
}));

export const go = (hash: string) => {
  if (location.hash.slice(1) === hash) useStore.getState().applyHash(hash);
  else location.hash = hash;
};
