import { useFrame } from '@react-three/fiber';
import { useRef } from 'react';
import * as THREE from 'three';
import { statusAt, type Agent } from '../data/model';
import { useSwarm } from '../state/useSwarm';
import { V3 } from './layout';
import { mat, Pick } from './Pick';

/*
 * Agents keep the glyph language of the 2D views, now as solids:
 *   tetrahedron plans, cube implements, octahedron continues from an earlier patch.
 * Green and bobbing: holding compute now. Cream and still: parked, holding nothing.
 * Red and fallen over: its lease was fenced, so nothing it says can be accepted.
 * A dashed ring of stakes at the foot, or a solid ring: what serves it (model.text).
 */

const COLOR = { active: '#3f8a4b', done: '#f1ead8', fenced: '#a63a2b' } as const;

const still = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

/** Rings spreading from the foot of an agent that is working now. */
function Working() {
  const refs = [useRef<THREE.Mesh>(null), useRef<THREE.Mesh>(null)];
  useFrame(({ clock }) => {
    refs.forEach((r, i) => {
      if (!r.current) return;
      const u = still ? 0.4 : (clock.elapsedTime * 0.55 + i * 0.5) % 1;
      r.current.scale.setScalar(0.7 + u * 1.7);
      (r.current.material as THREE.MeshBasicMaterial).opacity = 0.85 * (1 - u);
    });
  });
  return (
    <>
      {refs.map((r, i) => (
        <mesh key={i} ref={r} position={[0, 0.16, 0]} rotation={[-Math.PI / 2, 0, 0]}>
          <ringGeometry args={[0.86, 1, 40]} />
          <meshBasicMaterial color="#4fae5f" transparent depthWrite={false} side={THREE.DoubleSide} />
        </mesh>
      ))}
    </>
  );
}

function Figure({ a }: { a: Agent }) {
  const { m: swarm, L, t } = useSwarm();
  const body = useRef<THREE.Group>(null);
  const status = statusAt(swarm, a, t);
  const [x, z] = L.agentXZ(a.id);
  const base = V3(x, z);
  const seed = a.id.charCodeAt(3);
  useFrame(({ clock }) => {
    const g = body.current;
    if (!g) return;
    if (status === 'active') {
      g.position.y = 1.0 + 0.12 * Math.sin(clock.elapsedTime * 2.4 + seed);
      g.rotation.y = clock.elapsedTime * 0.8;
    } else if (status === 'fenced') {
      g.position.y = 0.32;
      g.rotation.set(0, 0.4, Math.PI / 2.3);
    } else {
      g.position.y = 0.95;
      g.rotation.set(0, seed, 0);
    }
  });
  if (status === 'absent') return null;
  const color = COLOR[status];
  const m = mat(color, status === 'active' ? { emissive: color, emissiveIntensity: 0.35 } : {});
  return (
    <Pick sel={{ kind: 'agent', id: a.id }}>
      <group position={base}>
        {a.dashed ? (
          Array.from({ length: 10 }, (_, i) => {
            const ang = (i / 10) * Math.PI * 2;
            return (
              <mesh key={i} material={mat('#4f6b3a')} position={[Math.cos(ang) * 0.62, 0.08, Math.sin(ang) * 0.62]} rotation={[0, -ang, 0]}>
                <boxGeometry args={[0.07, 0.16, 0.2]} />
              </mesh>
            );
          })
        ) : (
          <mesh material={mat('#2f6268')} position={[0, 0.06, 0]} rotation={[Math.PI / 2, 0, 0]}>
            <torusGeometry args={[0.62, 0.05, 4, 32]} />
          </mesh>
        )}
        <mesh material={mat('#cfc6ae')} position={[0, 0.04, 0]} receiveShadow>
          <cylinderGeometry args={[0.45, 0.5, 0.08, 12]} />
        </mesh>
        {status === 'active' && <Working />}
        <group ref={body} position={[0, 0.95, 0]}>
          {a.shape === 'triangle' ? (
            <mesh material={m} castShadow>
              <tetrahedronGeometry args={[0.5]} />
            </mesh>
          ) : a.shape === 'square' ? (
            <mesh material={m} castShadow>
              <boxGeometry args={[0.62, 0.62, 0.62]} />
            </mesh>
          ) : (
            <mesh material={m} castShadow>
              <octahedronGeometry args={[0.46]} />
            </mesh>
          )}
          {status === 'fenced' && (
            <group position={[0, 0, 0.34]}>
              <mesh material={mat('#f1ead8')} rotation={[0, 0, Math.PI / 4]}>
                <boxGeometry args={[0.6, 0.08, 0.04]} />
              </mesh>
              <mesh material={mat('#f1ead8')} rotation={[0, 0, -Math.PI / 4]}>
                <boxGeometry args={[0.6, 0.08, 0.04]} />
              </mesh>
            </group>
          )}
        </group>
      </group>
    </Pick>
  );
}

export function Agents() {
  const { m } = useSwarm();
  return (
    <group>
      {m.agents.map((a) => (
        <Figure key={a.id} a={a} />
      ))}
    </group>
  );
}
