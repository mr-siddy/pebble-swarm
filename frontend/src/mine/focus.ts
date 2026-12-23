import type { StepId } from '../data/steps';
import { laneOf, type Hub, type SwarmModel } from '../data/model';
import { useStore, type Selection } from '../state/store';
import { groundY, layoutOf, V3, type Layout } from './layout';
import { FIELD_VIEWS, flyTo, PRESETS, view, wholeView, type View } from './Rig';

/*
 * One way to open anything: a click in the world, on a label, on a step or inside a card all
 * come here. The camera goes to the thing and its card opens beside it.
 */

const STEP_PLACE: Record<StepId, string> = { task: 'ctl', work: 'work', tests: 'sandbox', grade: 'grader', result: 'grader' };
/** These buildings are steps of the swarm, so they open the step's card. */
const HUB_STEP: Partial<Record<Hub, StepId>> = { ctl: 'task', sandbox: 'tests', grader: 'grade' };

const near = (x: number, z: number, lift: number, dist: number, y?: number): Partial<View> => {
  const p = V3(x, z, lift, y);
  return { tx: p.x, ty: p.y, tz: p.z, dist, el: Math.max(0.38, Math.min(view.el, 0.6)) };
};

function viewFor(m: SwarmModel, L: Layout, sel: Selection): Partial<View> | null {
  switch (sel?.kind) {
    case 'step':
      return PRESETS[STEP_PLACE[sel.id]].view;
    case 'service':
      return PRESETS[sel.id].view;
    case 'community': {
      const lane = laneOf(m, sel.id);
      return lane ? FIELD_VIEWS[lane.slot] : null;
    }
    case 'agent': {
      const [x, z] = L.agentXZ(sel.id);
      return near(x, z, 1, 11);
    }
    case 'artifact': {
      const a = L.artifacts.find((k) => k.id === sel.id);
      return a ? (a.place === 'bridge' ? near(a.x, a.z, 0, 13, 3) : near(a.x, a.z, 1.2, 11, groundY(a.x, a.z))) : null;
    }
    case 'machine': {
      const x = L.machines.find((k) => k.id === sel.id);
      return x ? near(x.x, x.z, 1, 13) : null;
    }
    default:
      return null;
  }
}

function show(sel: Selection) {
  const m = useStore.getState().swarm;
  const v = viewFor(m, layoutOf(m), sel);
  if (v) flyTo(v, 1100);
}

export function openThing(sel: Selection) {
  const to: Selection = sel?.kind === 'service' && HUB_STEP[sel.id] ? { kind: 'step', id: HUB_STEP[sel.id]! } : sel;
  useStore.getState().open(to);
  show(to);
}

/** To the card this one was opened from, or out to the whole island. */
export function goBack() {
  const sel = useStore.getState().back();
  if (sel) show(sel);
  else goHome();
}
export function goHome() {
  useStore.getState().select(null);
  requestAnimationFrame(() => flyTo(wholeView(), 1000));
}

/** Frame both ends of a message. */
export function frame(m: SwarmModel, from: string, to: string) {
  const L = layoutOf(m);
  const a = L.anchor(from);
  const b = L.anchor(to);
  const c = a.clone().add(b).multiplyScalar(0.5);
  flyTo({ tx: c.x, ty: c.y, tz: c.z, dist: Math.max(20, Math.min(76, a.distanceTo(b) * 1.5 + 12)), el: 0.6 }, 1100);
}

