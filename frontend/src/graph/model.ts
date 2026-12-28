/*
 * What the graph draws, whatever it shows: circles in coloured groups, lines between them, and
 * boxes for the models they use, which stand at the edge. Two things make one: the whole world (world.ts) and one swarm
 * (swarm.ts). Every part carries the time it was recorded, so any past moment can be drawn.
 */

export interface Group {
  id: string;
  name: string;
  color: string;
}

export interface NodeState {
  at: number;
  group: string;
  /** Working at that moment. */
  busy?: boolean;
  /** Drawn as a ring: stopped, failed, or not tested yet. */
  hollow?: boolean;
  /** In words, for the tooltip. */
  says?: string;
}

export interface GraphNode {
  id: string;
  label: string;
  r: number;
  /** In time order; it does not exist before the first. */
  states: NodeState[];
  /** It belongs to this one, and comes out of it when it is new. */
  near?: string;
  /** Small, and without a written label. */
  dot?: boolean;
  /** Part of another circle, like an agent of a swarm: not counted, and no thread of its own. */
  part?: boolean;
  /** Second line of the tooltip. */
  about?: string;
}

/** talk: a message or a handover. built: made from. part: belongs to. */
export type LinkKind = 'talk' | 'built' | 'part';
export interface GraphLink {
  a: string;
  b: string;
  kind: LinkKind;
  /** When each message went along it. The more, the thicker. */
  times: number[];
}

export interface Box {
  id: string;
  title: string;
  says: string;
  links: { node: string; at: number }[];
}

export interface Graph {
  /** Changes when something else is shown, not when the same thing grows. */
  key: string;
  groups: Group[];
  nodes: GraphNode[];
  links: GraphLink[];
  boxes: Box[];
}

export const INK = '#1c1a17';
export const PAPER = '#fcfbf8';
/** Checked for colour-blind readers, any two side by side. Yellow and grey carry dark text. */
export const HUE = { red: '#e8431a', blue: '#2f55e8', green: '#0a9374', yellow: '#d99a00', purple: '#7a2a8f', grey: '#b5aea6' };
export const LANE_HUES = [HUE.red, HUE.blue, HUE.green, HUE.yellow];
export const textOn = (color: string) => (color === HUE.yellow || color === HUE.grey ? INK : '#ffffff');

/** Its state at a moment, or null while it does not exist. */
export function stateAt(n: GraphNode, t: number): NodeState | null {
  let s: NodeState | null = null;
  for (const x of n.states) if (x.at <= t) s = x;
  return s;
}

export const countAt = (times: number[], t: number) => {
  let k = 0;
  for (const x of times) if (x <= t) k++;
  return k;
};

/** How many circles each group has at a moment. */
export function groupCounts(g: Graph, t: number, counts: (n: GraphNode) => boolean = () => true): Map<string, number> {
  const out = new Map(g.groups.map((x) => [x.id, 0]));
  for (const n of g.nodes) {
    const s = counts(n) ? stateAt(n, t) : null;
    if (s) out.set(s.group, (out.get(s.group) ?? 0) + 1);
  }
  return out;
}
