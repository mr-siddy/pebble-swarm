import { useFrame } from '@react-three/fiber';
import { useMemo, useRef } from 'react';
import * as THREE from 'three';
import { useSwarm } from '../state/useSwarm';
import { BRIDGE, QUEUE_SLOTS, SERVICES, V3, onBridge } from './layout';
import { mat, Pick } from './Pick';

/*
 * The platform's services as small buildings, the bridge to the grader with
 * its queue of finalists, and the machines this swarm leases. Built from
 * primitives in the same low-poly, matte style as the terrain.
 */

const INK = '#3a362e';
const CREAM = '#f1ead8';
const STONE = '#d8cfb8';
const ROOF = '#8c4a32';
const WALL = new THREE.MeshStandardMaterial({ color: '#e6ddc6', flatShading: true, roughness: 0.95, side: THREE.DoubleSide });

function Controller() {
  const s = SERVICES.ctl;
  const at = new THREE.Vector3(s.x, s.h, s.z);
  return (
    <Pick sel={{ kind: 'service', id: 'ctl' }}>
      <group position={at}>
        <mesh material={mat(STONE)} position={[0, 0.25, 0]} castShadow receiveShadow>
          <cylinderGeometry args={[2.2, 2.5, 0.5, 8]} />
        </mesh>
        <mesh material={mat(INK)} position={[0, 2.1, 0]} castShadow>
          <cylinderGeometry args={[0.85, 1.1, 3.4, 8]} />
        </mesh>
        <mesh material={mat(CREAM)} position={[0, 2.9, 0]}>
          <cylinderGeometry args={[0.88, 0.88, 0.22, 8]} />
        </mesh>
        <mesh material={mat(ROOF)} position={[0, 4.35, 0]} castShadow>
          <coneGeometry args={[1.35, 1.1, 8]} />
        </mesh>
        <mesh material={mat(INK)} position={[0, 5.3, 0]}>
          <cylinderGeometry args={[0.03, 0.03, 0.9, 5]} />
        </mesh>
        <mesh material={mat('#a63a2b')} position={[0.22, 5.6, 0]}>
          <boxGeometry args={[0.42, 0.24, 0.02]} />
        </mesh>
        {/* ledger house: the budget authority sits beside the controller */}
        <mesh material={mat(CREAM)} position={[1.9, 0.85, 0.6]} castShadow>
          <boxGeometry args={[1.3, 0.7, 1.0]} />
        </mesh>
        <mesh material={mat(ROOF)} position={[1.9, 1.38, 0.6]} rotation={[0, Math.PI / 4, 0]} castShadow>
          <coneGeometry args={[0.95, 0.42, 4, 1]} />
        </mesh>
        <mesh material={mat('#8b7d66')} position={[2.35, 1.5, 0.85]} castShadow>
          <boxGeometry args={[0.18, 0.5, 0.18]} />
        </mesh>
        {/* door and windows */}
        <mesh material={mat('#5a4634')} position={[1.9, 0.74, 1.105]}>
          <boxGeometry args={[0.26, 0.42, 0.02]} />
        </mesh>
        {[1.45, 2.35].map((x) => (
          <mesh key={x} material={mat('#e8c98a', { emissive: '#d9a24e', emissiveIntensity: 0.35 })} position={[x, 0.95, 1.105]}>
            <boxGeometry args={[0.2, 0.16, 0.02]} />
          </mesh>
        ))}
        {[0.6, 2.0, 3.4].map((y) => (
          <mesh key={y} material={mat('#e8c98a', { emissive: '#d9a24e', emissiveIntensity: 0.35 })} position={[0, y + 0.3, 0.97]}>
            <boxGeometry args={[0.22, 0.3, 0.06]} />
          </mesh>
        ))}
      </group>
    </Pick>
  );
}

function Board() {
  const s = SERVICES.board;
  const at = new THREE.Vector3(s.x, s.h, s.z);
  const cols = useMemo(() => Array.from({ length: 10 }, (_, i) => (i / 10) * Math.PI * 2), []);
  return (
    <Pick sel={{ kind: 'service', id: 'board' }}>
      <group position={at}>
        <mesh material={mat(STONE)} position={[0, 0.06, 0]} receiveShadow>
          <cylinderGeometry args={[2.7, 2.8, 0.12, 20]} />
        </mesh>
        {cols.map((a) => (
          <mesh key={a} material={mat(CREAM)} position={[Math.cos(a) * 2.25, 0.75, Math.sin(a) * 2.25]} castShadow>
            <cylinderGeometry args={[0.1, 0.12, 1.3, 6]} />
          </mesh>
        ))}
        <mesh material={mat('#cdbb92')} position={[0, 1.5, 0]} castShadow>
          <cylinderGeometry args={[2.6, 2.6, 0.18, 20]} />
        </mesh>
        <mesh material={mat(ROOF)} position={[0, 1.78, 0]} castShadow>
          <coneGeometry args={[2.0, 0.4, 20]} />
        </mesh>
        {/* the notice board itself, where evidence is posted */}
        <mesh material={mat('#6b5a40')} position={[0, 0.65, 0]}>
          <boxGeometry args={[1.5, 0.9, 0.08]} />
        </mesh>
        {[-0.45, 0, 0.45].map((x, i) => (
          <mesh key={x} material={mat(i === 1 ? '#e8dfc6' : '#f4eedd')} position={[x, 0.68 + (i % 2) * 0.08, 0.05]}>
            <boxGeometry args={[0.34, 0.42, 0.01]} />
          </mesh>
        ))}
      </group>
    </Pick>
  );
}

function Sandbox() {
  const s = SERVICES.sandbox;
  const at = new THREE.Vector3(s.x, s.h, s.z);
  const { m, msg } = useSwarm();
  const cur = m.messages[msg];
  const busy = cur.to === 'sandbox' || cur.from === 'sandbox';
  const pits = [-1.8, -0.6, 0.6, 1.8];
  return (
    <Pick sel={{ kind: 'service', id: 'sandbox' }}>
      <group position={at} rotation={[0, -Math.PI / 2, 0]}>
        <mesh material={mat('#5d8b89')} position={[0, 0.7, -0.8]} castShadow receiveShadow>
          <boxGeometry args={[4.6, 1.4, 2.0]} />
        </mesh>
        {[-1.6, 0, 1.6].map((x) => (
          <mesh key={x} material={mat('#2f6268')} position={[x, 1.65, -0.8]} rotation={[0, 0, Math.PI / 4]} castShadow>
            <boxGeometry args={[1.05, 1.05, 2.02]} />
          </mesh>
        ))}
        {/* four sandboxes: each patch is tested on a clean, disposable copy */}
        {pits.map((x, i) => (
          <group key={x} position={[x, 0, 1.0]}>
            <mesh material={mat(CREAM)} position={[0, 0.12, 0]} receiveShadow>
              <boxGeometry args={[0.95, 0.24, 0.95]} />
            </mesh>
            <mesh
              material={busy && i === msg % 4 ? mat('#c5741a', { emissive: '#c5741a', emissiveIntensity: 0.6 }) : mat('#9fc0bd')}
              position={[0, 0.25, 0]}
            >
              <boxGeometry args={[0.72, 0.04, 0.72]} />
            </mesh>
          </group>
        ))}
      </group>
    </Pick>
  );
}

function Integration() {
  const s = SERVICES.integ;
  const at = new THREE.Vector3(s.x, s.h, s.z);
  const yaw = Math.atan2(BRIDGE.dir.x, BRIDGE.dir.y);
  return (
    <Pick sel={{ kind: 'service', id: 'integ' }}>
      <group position={at} rotation={[0, yaw, 0]}>
        {[-1.1, 1.1].map((x) => (
          <mesh key={x} material={mat('#6a4634')} position={[x, 1.1, 1.2]} castShadow>
            <boxGeometry args={[0.45, 2.2, 0.45]} />
          </mesh>
        ))}
        <mesh material={mat('#4f3527')} position={[0, 2.35, 1.2]} castShadow>
          <boxGeometry args={[3.0, 0.4, 0.6]} />
        </mesh>
        {/* merge bench: where branches are combined into one tree on the server */}
        <mesh material={mat(CREAM)} position={[0, 0.35, -0.6]} castShadow receiveShadow>
          <boxGeometry args={[2.4, 0.7, 1.4]} />
        </mesh>
        <mesh material={mat('#8c7a5c')} position={[0, 0.06, 0.4]} receiveShadow>
          <boxGeometry args={[0.9, 0.08, 2.6]} />
        </mesh>
      </group>
    </Pick>
  );
}

function Grader() {
  const s = SERVICES.grader;
  const at = new THREE.Vector3(s.x, s.h, s.z);
  const { m, t } = useSwarm();
  const sent = m.messages.find((x) => x.to === 'grader');
  const back = m.messages.find((x) => x.from === 'grader');
  // the sample's shared graders are all busy; a live swarm has one, lit while it grades
  const busy = m.pipeline.queue?.busy ?? 1;
  const lit = !!m.pipeline.queue || (!!sent && t >= sent.at && !(back && t >= back.at));
  return (
    <Pick sel={{ kind: 'service', id: 'grader' }}>
      <group position={at}>
        <mesh material={WALL} position={[0, 0.55, 0]} castShadow receiveShadow>
          <cylinderGeometry args={[3.0, 3.0, 1.1, 6, 1, true]} />
        </mesh>
        <mesh material={mat('#cfc3a4')} position={[0, 1.12, 0]}>
          <torusGeometry args={[3.0, 0.08, 4, 6]} />
        </mesh>
        <mesh material={mat(CREAM)} position={[0, 1.1, 0]} castShadow>
          <boxGeometry args={[1.6, 2.2, 1.6]} />
        </mesh>
        <mesh material={mat(INK)} position={[0, 2.55, 0]} rotation={[0, Math.PI / 4, 0]} castShadow>
          <coneGeometry args={[1.35, 0.8, 4]} />
        </mesh>
        {/* one post per grader */}
        {Array.from({ length: busy }, (_, i) => {
          const a = (i / busy) * Math.PI * 2 + 0.5;
          return (
            <group key={i} position={[Math.cos(a) * 2.1, 0, Math.sin(a) * 2.1]}>
              <mesh material={mat('#f7f2e6')} position={[0, 0.45, 0]} castShadow>
                <boxGeometry args={[0.32, 0.9, 0.32]} />
              </mesh>
              <mesh material={lit ? mat('#c5741a', { emissive: '#c5741a', emissiveIntensity: 0.35 }) : mat('#9fc0bd')} position={[0, 0.95, 0]}>
                <boxGeometry args={[0.36, 0.08, 0.36]} />
              </mesh>
            </group>
          );
        })}
      </group>
    </Pick>
  );
}

function Bridge() {
  const { m } = useSwarm();
  const len = BRIDGE.a.distanceTo(BRIDGE.b);
  const n = Math.round(len / 0.45);
  const yaw = Math.atan2(BRIDGE.dir.x, BRIDGE.dir.y);
  const pitch = Math.atan2(BRIDGE.b.y - BRIDGE.a.y, len);
  const planks = useMemo(() => Array.from({ length: n }, (_, i) => onBridge((i + 0.5) / n)), [n]);
  return (
    <group>
      {planks.map((p, i) => (
        <mesh key={i} material={mat(i % 3 ? '#8c7254' : '#7a6248')} position={p} rotation={[-pitch, yaw, 0, 'YXZ']} castShadow receiveShadow>
          <boxGeometry args={[1.4, 0.1, 0.38]} />
        </mesh>
      ))}
      {[-0.75, 0.75].map((off) =>
        [0, 0.25, 0.5, 0.75, 1].map((t) => {
          const p = onBridge(t);
          p.x += Math.cos(yaw) * off;
          p.z -= Math.sin(yaw) * off;
          return (
            <mesh key={off + ':' + t} material={mat('#5d4c37')} position={[p.x, p.y + 0.35, p.z]} castShadow>
              <cylinderGeometry args={[0.05, 0.06, 0.8, 5]} />
            </mesh>
          );
        }),
      )}
      {/* other jobs' finalists ahead of yours: opaque, you see only that they are there */}
      {(m.pipeline.queue ? QUEUE_SLOTS.slice(0, 2) : []).map((t) => {
        const p = onBridge(t);
        return (
          <mesh key={t} material={mat('#9a917c')} position={[p.x, p.y + 0.35, p.z]} rotation={[0, yaw, 0]} castShadow>
            <boxGeometry args={[0.6, 0.6, 0.6]} />
          </mesh>
        );
      })}
    </group>
  );
}

function Machines() {
  const { L } = useSwarm();
  return (
    <group>
      {L.machines.map((m) => {
        const at = V3(m.x, m.z);
        const community = m.small;
        return (
          <Pick key={m.id} sel={{ kind: 'machine', id: m.id }}>
            <group position={at}>
              <mesh material={mat(community ? '#4f6b3a' : '#2f6268')} position={[0, community ? 0.45 : 0.9, 0]} castShadow receiveShadow>
                <boxGeometry args={community ? [0.9, 0.9, 0.7] : [1.2, 1.8, 0.9]} />
              </mesh>
              {(community ? [0.3, 0.55] : [0.4, 0.75, 1.1, 1.45]).map((y) => (
                <mesh key={y} material={mat('#f4eedd', { emissive: '#f4eedd', emissiveIntensity: 0.3 })} position={[0.12, y, community ? 0.36 : 0.46]}>
                  <boxGeometry args={[community ? 0.4 : 0.8, 0.05, 0.02]} />
                </mesh>
              ))}
              {community && (
                <mesh material={mat(INK)} position={[0.3, 1.15, 0]}>
                  <cylinderGeometry args={[0.02, 0.02, 0.5, 4]} />
                </mesh>
              )}
            </group>
          </Pick>
        );
      })}
    </group>
  );
}

/** A slowly turning beacon over whichever service the current message touches. */
function Beacon() {
  const ref = useRef<THREE.Mesh>(null);
  const { m, msg } = useSwarm();
  const cur = m.messages[msg];
  const hub = m.hubs.find((h) => h === cur.to || h === cur.from);
  useFrame(({ clock }) => {
    if (!ref.current || !hub) return;
    const s = SERVICES[hub];
    ref.current.position.set(s.x, s.h + 0.12, s.z);
    ref.current.rotation.set(Math.PI / 2, 0, clock.elapsedTime * 0.6);
  });
  if (!hub) return null;
  return (
    <mesh ref={ref}>
      <torusGeometry args={[SERVICES[hub].r * 0.95, 0.05, 4, 48]} />
      <meshBasicMaterial color="#2b2720" transparent opacity={0.45} />
    </mesh>
  );
}

export function Places() {
  const { m } = useSwarm();
  return (
    <group>
      <Controller />
      <Board />
      <Sandbox />
      {m.hubs.includes('integ') && <Integration />}
      <Bridge />
      <Grader />
      <Machines />
      <Beacon />
    </group>
  );
}
