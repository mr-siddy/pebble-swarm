import { Canvas, useFrame } from '@react-three/fiber';
import { useEffect, useMemo, useRef, type PointerEvent as ReactPointerEvent } from 'react';
import * as THREE from 'three';
import { agentOf, plain, resultAt, statusAt, whoName, type SwarmModel } from '../data/model';
import { stepsOf } from '../data/steps';
import { useStore, type Selection } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { labelEls, setLabels, type LabelDef } from '../world/labels';
import { Agents } from './Agents';
import { Communities, artifactBase, stoneHeight } from './Communities';
import { Decor } from './Decor';
import { DISTRICTS, SERVICES, SUPPLY_PAD, V3, type Layout } from './layout';
import { openThing } from './focus';
import { Leases, Messages, parcelAt } from './Messages';
import { Places } from './Places';
import { Rig, view } from './Rig';
import { Terrain } from './Terrain';
import { Water } from './Water';
import { Birds, Clouds, HORIZON, Sky, Smoke, WindTicker, type CloudSpec } from './Environment';
import { EffectComposer, N8AO, SMAA, Vignette } from '@react-three/postprocessing';

const CLOUDS: CloudSpec[] = [
  { count: 9, rMin: 50, rMax: 82, yMin: -8, yMax: 8, sMin: 2.0, sMax: 3.6, seed: 3 },
  { count: 7, rMin: 14, rMax: 44, yMin: -38, yMax: -28, sMin: 2.6, sMax: 4.2, seed: 8 },
  { count: 6, rMin: 70, rMax: 120, yMin: 14, yMax: 30, sMin: 4, sMax: 7, seed: 12 },
];

const BG = HORIZON;
const atWorld = () => useStore.getState().level === 'network';

type Tag = LabelDef & { sel: Selection; says: (t: number) => { title: string; sub?: string; tone?: string } };
const WORDS: Record<string, [string, string]> = { ok: ['passed', 'ok'], bad: ['failed', 'bad'], run: ['being tested', 'now'], flat: ['no gain', 'muted'], frozen: ['finalist', 'now'] };

/** Every label is a button for the thing under it and says how that thing is doing. */
function buildLabels(m: SwarmModel, L: Layout): Tag[] {
  const now = () => m.messages[Math.min(useStore.getState().msg, m.messages.length - 1)].at;
  const steps = (t: number) => stepsOf(m, t, t >= m.messages[m.messages.length - 1].at);
  const tagOf = (s: { state: string; says: string }) => (s.state === 'wait' || s.state === 'off' ? {} : { sub: s.says, tone: s.state });
  const out: Tag[] = [];
  const tag = (id: string, rank: number, sel: Selection, pos: LabelDef['pos'], visible: () => boolean, says: Tag['says']) =>
    out.push({ id, cls: 'tag', html: '', rank, sel, pos, visible: () => atWorld() && visible(), says });
  const always = () => true;

  for (const id of m.hubs) {
    const s = SERVICES[id];
    const top = { ctl: 6.2, board: 2.4, sandbox: 2.6, integ: 2.9, grader: 3.3 }[id];
    const step = { sandbox: 2, grader: 3 }[id as string];
    tag('svc-' + id, 2, { kind: 'service', id }, () => new THREE.Vector3(s.x, s.h + top, s.z), always, (t) => ({ title: m.services[id].name, ...(step ? tagOf(steps(t)[step]) : {}) }));
  }
  for (const a of m.agents) {
    const [x, z] = L.agentXZ(a.id);
    tag('ag-' + a.id, a.status === 'active' ? 1 : 4, { kind: 'agent', id: a.id }, () => V3(x, z, 2.0), () => view.dist < 120 && statusAt(m, a, now()) !== 'absent', (t) => {
      const title = whoName(m, a.id);
      const st = statusAt(m, a, t);
      if (st === 'active') return { title, sub: 'working', tone: 'now' };
      if (st === 'fenced') return { title, sub: 'stopped', tone: 'bad' };
      const own = m.artifacts.filter((k) => k.by === a.id && k.place === 'field' && k.at <= t).at(-1);
      if (!own) return { title, sub: 'finished', tone: 'muted' };
      const [word, tone] = WORDS[resultAt(own, t)];
      return { title, sub: `patch ${word}`, tone };
    });
  }
  for (const l of m.lanes) {
    const d = DISTRICTS[l.slot];
    const w = SERVICES.board;
    const u = new THREE.Vector2(d.x - w.x, d.z - w.z).normalize();
    tag('lane-' + l.id, l.chosen ? 3 : 7, { kind: 'community', id: l.id }, () => V3(d.x + u.x * d.r * 0.8, d.z + u.y * d.r * 0.8, 0.4), () => l.chosen || view.dist < 60, () => ({ title: l.name, ...(l.chosen ? {} : { sub: 'not tried', tone: 'muted' }) }));
  }
  tag('supply', 5, L.machines.length === 1 ? { kind: 'machine', id: L.machines[0].id } : { kind: 'step', id: 'work' }, () => V3(SUPPLY_PAD.x, SUPPLY_PAD.z + 3.2, 2.4), () => view.dist > 36, () => ({ title: 'Computers' }));
  for (const x of L.machines)
    tag('m-' + x.id, 6, { kind: 'machine', id: x.id }, () => V3(x.x, x.z, x.small ? 1.6 : 2.3), () => view.dist < 36, () => ({ title: x.id, sub: x.tag, tone: 'muted' }));
  for (const a of L.artifacts)
    tag('st-' + a.id, a.status === 'frozen' ? 2 : 5, { kind: 'artifact', id: a.id },
      () => new THREE.Vector3(a.x, artifactBase(a) + (a.status === 'frozen' ? 1.3 : a.status === 'run' ? 1.8 : stoneHeight(a) + 0.5), a.z),
      () => view.dist < 30 && now() >= a.at,
      (t) => {
        const [sub, tone] = a.place === 'plaza' ? ['', 'muted'] : WORDS[resultAt(a, t)];
        return { title: a.place === 'plaza' ? 'Original code' : a.place === 'bridge' ? 'Finalist' : whoName(m, a.id), sub: a.place === 'bridge' ? m.finalist?.tag : [a.ratio ? a.ratio.toFixed(2) + '×' : '', sub].filter(Boolean).join(' '), tone };
      });
  return out;
}

/** What the parcel in the air carries. */
const PARCEL: LabelDef = { id: 'parcel', cls: 'parcel', html: '', rank: 0, pos: () => parcelAt()?.clone().setY(parcelAt()!.y + 0.75) ?? null, visible: () => atWorld() && parcelAt() !== null };
const brief = (text: string) => {
  const s = text.split(/[.:](?:\s|$)/)[0];
  return s.length > 40 ? s.slice(0, 39).trimEnd() + '…' : s;
};

/** Where to put the selection ring for whatever is selected. */
function selectionSpot(m: SwarmModel, L: Layout, sel: Selection): { p: THREE.Vector3; r: number } | null {
  if (!sel) return null;
  switch (sel.kind) {
    case 'agent': {
      if (!agentOf(m, sel.id)) return null;
      const [x, z] = L.agentXZ(sel.id);
      return { p: V3(x, z, 0.12), r: 0.85 };
    }
    case 'artifact': {
      const a = L.artifacts.find((x) => x.id === sel.id);
      return a ? { p: new THREE.Vector3(a.x, artifactBase(a) + 0.14, a.z), r: 0.8 } : null;
    }
    case 'service': {
      const s = SERVICES[sel.id];
      return { p: new THREE.Vector3(s.x, s.h + 0.1, s.z), r: s.r * 0.95 };
    }
    case 'community': {
      const lane = m.lanes.find((l) => l.id === sel.id);
      if (!lane) return null;
      const d = DISTRICTS[lane.slot];
      return { p: new THREE.Vector3(d.x, d.h + 0.1, d.z), r: d.r + 0.5 };
    }
    case 'machine': {
      const x = L.machines.find((y) => y.id === sel.id);
      return x ? { p: V3(x.x, x.z, 0.1), r: 1.1 } : null;
    }
    default:
      return null;
  }
}

function SelectionRing() {
  const sel = useStore((s) => s.sel);
  const { m, L } = useSwarm();
  const ref = useRef<THREE.Mesh>(null);
  const spot = useMemo(() => selectionSpot(m, L, sel), [m, L, sel]);
  useFrame(({ clock }) => {
    if (!ref.current || !spot) return;
    const k = 1 + 0.04 * Math.sin(clock.elapsedTime * 3);
    ref.current.scale.setScalar(spot.r * k);
  });
  if (!spot) return null;
  return (
    <mesh ref={ref} position={spot.p} rotation={[Math.PI / 2, 0, 0]}>
      <torusGeometry args={[1, 0.035, 6, 64]} />
      <meshBasicMaterial color="#2b2720" />
    </mesh>
  );
}

export function MyWorld() {
  const level = useStore((s) => s.level);
  const active = level === 'network';
  const { m, L, msg, t } = useSwarm();
  const sel = useStore((s) => s.sel);
  const cur = m.messages[msg];
  const tags = useMemo(() => buildLabels(m, L), [m, L]);
  useMemo(() => setLabels([PARCEL, ...tags]), [tags]);
  useEffect(() => () => void (document.body.style.cursor = ''), []);

  return (
    <div className="world">
      <Canvas
        className="world-canvas"
        shadows
        dpr={[1, 2]}
        frameloop={active ? 'always' : 'demand'}
        gl={{ antialias: true, powerPreference: 'high-performance' }}
        camera={{ fov: 38, near: 0.1, far: 500, position: [40, 50, 60] }}
        onCreated={({ scene, gl }) => {
          scene.background = new THREE.Color(BG);
          scene.fog = new THREE.Fog(BG, 110, 260);
          gl.toneMapping = THREE.NeutralToneMapping;
          gl.toneMappingExposure = 1.0;
          gl.domElement.tabIndex = 0;
          gl.domElement.setAttribute(
            'aria-label',
            'The swarm as a 3D valley. Agents stand in fields around the shared results; the coordinator, test runner and final grader stand around them. Everything in it can also be opened from the steps above and the labels. Drag to move, right-drag to turn, scroll to zoom.',
          );
        }}
        onPointerMissed={(e) => {
          if (e.type === 'click') useStore.getState().select(null);
        }}
      >
        <Sky envIntensity={0.5} />
        <WindTicker />
        <hemisphereLight args={['#f6eedb', '#7d6a4c', 0.75]} />
        <directionalLight
          position={[-28, 46, 22]}
          intensity={2.5}
          color="#fff0d2"
          castShadow
          shadow-mapSize-width={2048}
          shadow-mapSize-height={2048}
          shadow-camera-left={-46}
          shadow-camera-right={46}
          shadow-camera-top={46}
          shadow-camera-bottom={-46}
          shadow-camera-near={1}
          shadow-camera-far={140}
          shadow-radius={3}
          shadow-bias={-0.0006}
          shadow-normalBias={0.04}
        />
        <Rig active={active} />
        <Terrain />
        <Decor />
        <Places />
        <Communities />
        <Agents />
        <Leases />
        <Messages />
        <SelectionRing />
        <Water />
        <Clouds specs={CLOUDS} />
        <Birds />
        <Smoke at={new THREE.Vector3(SERVICES.ctl.x + 2.35, SERVICES.ctl.h + 1.75, SERVICES.ctl.z + 0.85)} />
        <EffectComposer multisampling={0} enableNormalPass={false}>
          <N8AO aoRadius={1.6} distanceFalloff={0.6} intensity={2.4} color="#3b3226" halfRes quality="medium" />
          <SMAA />
          <Vignette offset={0.32} darkness={0.32} />
        </EffectComposer>
      </Canvas>
      <div className="world-labels" onPointerDown={dragFromLabel} onContextMenu={(e) => e.preventDefault()} onWheel={(e) => {
        // zooming works with the pointer on a label too
        const canvas = e.currentTarget.parentElement?.querySelector('canvas');
        canvas?.dispatchEvent(new WheelEvent('wheel', { deltaY: e.deltaY, clientX: e.clientX, clientY: e.clientY, cancelable: true }));
      }}>
        {tags.map((d) => {
          const { title, sub, tone } = d.says(t);
          return (
            <div key={d.id} className="lbl lbl-tag" style={{ display: 'none' }} ref={keep(d.id)}>
              <button className={same(d.sel, sel) ? 'on' : undefined} onClick={() => openThing(d.sel)}>
                {title}
                {sub && <small className={'t-' + tone}><i />{sub}</small>}
              </button>
            </div>
          );
        })}
        <div className="lbl lbl-parcel" style={{ display: 'none', background: m.kinds[cur.kind].color }} ref={keep('parcel')} aria-hidden="true">{brief(plain(cur.text))}</div>
      </div>
    </div>
  );
}

/** A drag that starts on a label moves the world like any other; a press without moving is still a click. */
function dragFromLabel(e: ReactPointerEvent<HTMLDivElement>) {
  const canvas = e.currentTarget.parentElement?.querySelector('canvas');
  const { clientX, clientY, pointerId, pointerType, button, buttons, shiftKey } = e;
  const move = (n: PointerEvent) => {
    if (n.pointerId !== pointerId || Math.hypot(n.clientX - clientX, n.clientY - clientY) <= 5) return;
    stop();
    // the canvas takes the pointer from here, so the label gets no click
    canvas?.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId, pointerType, clientX, clientY, button, buttons, shiftKey }));
  };
  const stop = () => {
    removeEventListener('pointermove', move);
    removeEventListener('pointerup', stop);
    removeEventListener('pointercancel', stop);
  };
  addEventListener('pointermove', move);
  addEventListener('pointerup', stop);
  addEventListener('pointercancel', stop);
}

const keep = (id: string) => (el: HTMLDivElement | null) => {
  if (el) labelEls.set(id, el);
  else labelEls.delete(id);
};
const same = (a: Selection, b: Selection) => !!a && !!b && a.kind === b.kind && 'id' in a && 'id' in b && a.id === b.id;
