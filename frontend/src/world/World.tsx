import { Canvas } from '@react-three/fiber';
import { useEffect, useMemo, useState } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import { DEMAND, LEDGE, POLICY_BANDS, POOL_BANDS, SUPPLY, demandY, ledgeY, supplyY } from '../data/world';
import { count } from '../lib/format';
import { useStore } from '../state/store';
import { cam, CameraRig } from './CameraRig';
import { Flows } from './Flows';
import { Grains } from './Grains';
import { labelDefs, labelEls, setLabels, type LabelDef } from './labels';
import { getLayout } from './layout';
import { flagHeight, Markers } from './Markers';
import { PALETTE } from './materials';
import { Control, Supply } from './SupplyAndControl';
import { SwarmField } from './SwarmField';
import { Terraces } from './Terraces';

const V = (x: number, y: number, z: number) => new THREE.Vector3(x, y, z);

function swarmTitle(net: Network, i: number): string {
  const s = net.swarms[i];
  const lens = useStore.getState().lens;
  if (s.detail) return s.detail.name;
  if (s.policy === 'sealed') return 'Sealed swarm';
  if (s.policy === 'owner') return 'Owner-only swarm';
  return lens === 'operator' ? `${s.id}, ${count(s.sessions)} sessions` : 'Another tenant';
}

function buildLabels(net: Network): LabelDef[] {
  const L = getLayout(net);
  const atNetwork = () => useStore.getState().level === 'network';
  const far = () => atNetwork() && cam.dist > 30;
  const defs: LabelDef[] = [
    { id: 'tier-d', cls: 'tier', html: 'Demand <small>swarms by trust policy</small>', pos: () => V(-44, demandY(-40, -26), -26), visible: far },
    { id: 'tier-c', cls: 'tier', html: 'Control <small>scheduler and graders</small>', pos: () => V(-44, ledgeY(-40), 0.7), visible: far },
    { id: 'tier-s', cls: 'tier', html: 'Supply <small>contributed and managed compute</small>', pos: () => V(-44, supplyY(-40, 24), 24), visible: far },
    { id: 'bank-sched', cls: 'bank', html: `Scheduler, ${net.control.schedulerShards} shards`, pos: () => V((L.schedulerX[0] + L.schedulerX[1]) / 2, ledgeY(-24) + 0.6, 1), visible: () => atNetwork() && cam.dist < 120 },
    { id: 'bank-grade', cls: 'bank', html: `Graders, ${net.control.gradersBusy.toLocaleString('en-US')} of ${net.control.graders.toLocaleString('en-US')} busy`, pos: () => V(26, ledgeY(26) + 1.2, 2.2), visible: () => atNetwork() && cam.dist < 120 },
    { id: 'bank-queue', cls: 'bank', html: `${net.control.gradingQueue.toLocaleString('en-US')} finalists waiting to be graded`, pos: () => V(8, ledgeY(8) + 0.3, -0.4), visible: () => atNetwork() && cam.dist < 120 },
  ];
  for (const b of POLICY_BANDS) {
    const x = (b.x0 + b.x1) / 2;
    defs.push({ id: 'pol-' + b.key, cls: 'region', html: b.name, pos: () => V(x, (demandY(x, DEMAND.z1) + DEMAND.yb) / 2 + 0.8, DEMAND.z1), visible: far });
  }
  for (const b of POOL_BANDS) {
    const x = (b.x0 + b.x1) / 2;
    defs.push({ id: 'pool-' + b.key, cls: 'region', html: b.name, pos: () => V(x, (supplyY(x, SUPPLY.z1) + SUPPLY.yb) / 2 + 0.8, SUPPLY.z1), visible: far });
  }
  for (const s of net.swarms.filter((s) => s.mine)) {
    defs.push({
      id: 'mine-' + s.id,
      cls: 'swarm',
      html: s.detail!.name,
      pos: () => V(s.x, demandY(s.x, s.z) + s.r * 0.16 + flagHeight(s.r) * 1.05, s.z),
      visible: atNetwork,
    });
  }
  const hoverIdx = () => {
    const st = useStore.getState();
    if (st.hover != null && !net.swarms[st.hover].mine) return st.hover;
    if (st.sel?.kind === 'swarm' && !net.swarms[st.sel.index].mine) return st.sel.index;
    return null;
  };
  defs.push({
    id: 'hover',
    cls: 'hover',
    html: '',
    pos: () => {
      const i = hoverIdx();
      if (i == null) return null;
      const s = net.swarms[i];
      return V(s.x, demandY(s.x, s.z) + s.r * 0.5 + 0.15, s.z);
    },
    visible: atNetwork,
    text: () => {
      const i = hoverIdx();
      return i == null ? null : swarmTitle(net, i);
    },
  });
  void LEDGE;
  return defs;
}

export function World({ net }: { net: Network }) {
  const level = useStore((s) => s.level);
  const [focus, setFocus] = useState<number | null>(null);
  const [defs] = useState(() => buildLabels(net));
  const [ok, setOk] = useState(true);
  const active = level === 'network';

  useMemo(() => setLabels(defs), [defs]);
  useEffect(() => {
    try {
      const c = document.createElement('canvas');
      if (!(c.getContext('webgl2') || c.getContext('webgl'))) setOk(false);
    } catch {
      setOk(false);
    }
  }, []);

  if (!ok)
    return (
      <div className="world-fallback">
        <p>This browser cannot draw the 3D network. Use the navigator to open your swarms.</p>
      </div>
    );

  return (
    <div className="world">
      <Canvas
        className="world-canvas"
        dpr={[1, 2]}
        gl={{ antialias: true, powerPreference: 'high-performance' }}
        camera={{ fov: 34, near: 0.05, far: 600, position: [0, 60, 90] }}
        onCreated={({ scene, gl }) => {
          scene.background = PALETTE.bg.clone();
          gl.domElement.tabIndex = 0;
          gl.domElement.setAttribute(
            'aria-label',
            'Network map. Swarms stand on the demand plateau at the back, the scheduler and graders on the control ledge in the middle, machines on the supply plain at the front. Arrow keys pan, plus and minus zoom, 0 returns home.',
          );
        }}
      >
        <CameraRig net={net} onFocus={setFocus} active={active} />
        <Terraces />
        <SwarmField net={net} />
        <Grains net={net} focus={focus} />
        <Supply net={net} />
        <Control net={net} />
        <Flows net={net} />
        <Markers net={net} />
      </Canvas>
      <div className="world-labels" aria-hidden="true">
        {labelDefs.map((d) => (
          <div
            key={d.id}
            className={'lbl lbl-' + d.cls}
            style={{ display: 'none' }}
            ref={(el) => {
              if (el) labelEls.set(d.id, el);
              else labelEls.delete(d.id);
            }}
            dangerouslySetInnerHTML={{ __html: d.html }}
          />
        ))}
      </div>
    </div>
  );
}
