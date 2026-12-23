import { useFrame } from '@react-three/fiber';
import { useEffect, useMemo, useRef } from 'react';
import * as THREE from 'three';
import { statusAt, type MsgKind } from '../data/model';
import { useStore } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { BRIDGE, SERVICES, V3, type Layout } from './layout';

/*
 * What is moving right now, and nothing else: one parcel flies its route, with a label saying
 * what it carries (parcelAt, drawn by MyWorld). Earlier routes are not kept; the timeline has them.
 * While a moment is held the parcel keeps repeating its trip, otherwise it goes once and is gone.
 * Agents never talk to each other directly, so every route has a platform service at one end.
 * Below, leases: a line from each agent working now to what runs it, dashed for the small ones
 * (contributors, model servers).
 */

export const KIND_HEX: Record<MsgKind, string> = {
  order: '#2b2720',
  evidence: '#5f8443',
  notify: '#3f7f86',
  test: '#c08a2a',
  fence: '#a63a2b',
  merge: '#6a4634',
};
const TRIP_S = 1.5;
const REST_S = 0.9;
export const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

/** Where the parcel is, for its label; null while there is none. */
let parcel: THREE.Vector3 | null = null;
export const parcelAt = () => parcel;

function curveFor(L: Layout, from: string, to: string) {
  const a = L.anchor(from);
  const b = L.anchor(to);
  const mid = a.clone().add(b).multiplyScalar(0.5);
  mid.y = Math.max(a.y, b.y) + 1.6 + a.distanceTo(b) * 0.14;
  return new THREE.QuadraticBezierCurve3(a, mid, b);
}

export function Messages() {
  const { m: swarm, L, msg } = useSwarm();
  const cur = swarm.messages[msg];
  const id = `${swarm.key} ${msg}`;
  // the same message keeps its trip when the swarm is read again
  const route = useMemo(() => {
    const c = curveFor(L, cur.from, cur.to);
    return { c, tube: new THREE.TubeGeometry(c, 60, 0.09, 6, false) };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- nothing that stands ever moves
  }, [id]);
  useEffect(() => () => route.tube.dispose(), [route]);
  useEffect(() => () => void (parcel = null), []);
  const group = useRef<THREE.Group>(null);
  const box = useRef<THREE.Group>(null);
  const line = useRef<THREE.Mesh>(null);
  const start = useRef<{ id: string; at: number } | null>(null);
  const color = KIND_HEX[cur.kind];
  const pos = useMemo(() => new THREE.Vector3(), []);

  useFrame(({ clock }) => {
    if (!group.current || !box.current || !line.current) return;
    if (start.current?.id !== id) start.current = { id, at: clock.elapsedTime };
    const s = useStore.getState();
    let e = clock.elapsedTime - start.current.at;
    const held = !s.following;
    if (held) e %= TRIP_S + REST_S;
    const gone = e > TRIP_S + REST_S;
    group.current.visible = !gone;
    if (gone) {
      parcel = null;
      return;
    }
    const u = reduceMotion ? 0.6 : Math.min(1, e / TRIP_S);
    route.c.getPoint(u < 0.5 ? 2 * u * u : 1 - 2 * (1 - u) * (1 - u), pos);
    box.current.position.copy(pos);
    box.current.rotation.y = clock.elapsedTime * 1.2;
    (line.current.material as THREE.MeshBasicMaterial).opacity = 0.75 * Math.min(1, (TRIP_S + REST_S - e) / REST_S);
    parcel = pos;
  });

  return (
    <group ref={group}>
      <mesh ref={line} geometry={route.tube}>
        <meshBasicMaterial color={color} transparent depthWrite={false} />
      </mesh>
      <group ref={box}>
        <mesh castShadow>
          <boxGeometry args={[0.8, 0.62, 0.8]} />
          <meshStandardMaterial color="#e6cf9f" roughness={0.8} />
        </mesh>
        <mesh>
          <boxGeometry args={[0.83, 0.65, 0.24]} />
          <meshStandardMaterial color={color} emissive={color} emissiveIntensity={0.35} roughness={0.8} />
        </mesh>
      </group>
    </group>
  );
}

export function Leases() {
  const { m: swarm, L, t } = useSwarm();
  const lines = useMemo(() => {
    const dashed = new THREE.LineDashedMaterial({ color: '#4f6b3a', dashSize: 0.35, gapSize: 0.25 });
    const solid = new THREE.LineBasicMaterial({ color: '#2f6268' });
    const out: { agent: (typeof swarm.agents)[number]; obj: THREE.Line }[] = [];
    for (const a of swarm.agents) {
      const m = L.machineFor(a);
      if (!m) continue;
      const [x, z] = L.agentXZ(a.id);
      const p0 = V3(x, z, 0.2);
      const p1 = V3(m.x, m.z, m.small ? 0.9 : 1.8);
      const mid = p0.clone().add(p1).multiplyScalar(0.5);
      mid.y = Math.max(p0.y, p1.y) + 2.2;
      const geo = new THREE.BufferGeometry().setFromPoints(new THREE.QuadraticBezierCurve3(p0, mid, p1).getPoints(40));
      const obj = new THREE.Line(geo, m.small ? dashed : solid);
      obj.computeLineDistances();
      out.push({ agent: a, obj });
    }
    return out;
  }, [swarm, L]);
  useEffect(() => () => lines.forEach((l) => l.obj.geometry.dispose()), [lines]);
  // the frozen finalist's grading lease, once it reaches the queue
  const grade = useMemo(() => {
    const a = BRIDGE.b.clone().setY(BRIDGE.b.y + 0.3);
    const b = new THREE.Vector3(SERVICES.grader.x, SERVICES.grader.h + 1.2, SERVICES.grader.z);
    return new THREE.BufferGeometry().setFromPoints([a, b]);
  }, []);
  const sent = swarm.messages.find((x) => x.to === 'grader');
  return (
    <group>
      {lines.map((l) => (
        <primitive key={l.agent.id} object={l.obj} visible={statusAt(swarm, l.agent, t) === 'active'} />
      ))}
      {sent && t >= sent.at && (
        <line>
          <primitive object={grade} attach="geometry" />
          <lineBasicMaterial color="#6a4634" />
        </line>
      )}
    </group>
  );
}
