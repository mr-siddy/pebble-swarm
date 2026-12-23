import { useFrame } from '@react-three/fiber';
import { useEffect, useMemo, useRef } from 'react';
import * as THREE from 'three';
import { resultAt, type Lane } from '../data/model';
import { useSwarm } from '../state/useSwarm';
import { BRIDGE, DISTRICTS, SERVICES, groundY, onBridge, type ArtifactPlace } from './layout';
import { mat, Pick } from './Pick';

/*
 * Communities and their evidence.
 * A built community is a walled, cultivated plot with a gate facing the
 * evidence board; one that was proposed and not selected is a fallow plot
 * marked out with stakes. Each tested artifact is a standing stone: the
 * taller it is, the faster the patch ran (height follows the speed-up over
 * baseline); without a benchmark, passing patches stand taller. Paths between stones are lineage, and they appear as the job
 * clock reaches the moment each artifact was reported.
 */

const STATUS_CAP: Record<ArtifactPlace['status'], string> = {
  ok: '#3f8a4b',
  bad: '#a63a2b',
  run: '#3f7f86',
  flat: '#8a8170',
  frozen: '#6a4634',
};

export const stoneHeight = (a: ArtifactPlace) => (a.ratio ? 0.55 + Math.max(0, Math.min(0.75, 1 - a.ratio)) * 10 * (a.ratio < 0.5 ? 0.6 : 1) : a.status === 'ok' ? 2.4 : 1.2);

/** Height of the ground (or the bridge) under an artifact. */
export function artifactBase(a: ArtifactPlace): number {
  if (a.place !== 'bridge') return groundY(a.x, a.z);
  return BRIDGE.a.y + ((a.x - BRIDGE.a.x) / (BRIDGE.b.x - BRIDGE.a.x)) * (BRIDGE.b.y - BRIDGE.a.y);
}

function District({ lane }: { lane: Lane }) {
  const d = DISTRICTS[lane.slot];
  const gate = Math.atan2(SERVICES.board.z - d.z, SERVICES.board.x - d.x);
  const pieces = useMemo(() => {
    const out: { x: number; z: number; a: number }[] = [];
    const n = lane.chosen ? 46 : 22;
    for (let i = 0; i < n; i++) {
      const a = (i / n) * Math.PI * 2;
      let da = Math.abs(a - gate) % (Math.PI * 2);
      if (da > Math.PI) da = Math.PI * 2 - da;
      if (da < 0.22) continue; // leave a gate toward the evidence board
      out.push({ x: d.x + Math.cos(a) * d.r, z: d.z + Math.sin(a) * d.r, a });
    }
    return out;
  }, [d, gate, lane.chosen]);
  return (
    <Pick sel={{ kind: 'community', id: lane.id }}>
      {/* an invisible disc makes the whole plot clickable */}
      <mesh position={[d.x, d.h + 0.05, d.z]} rotation={[-Math.PI / 2, 0, 0]} visible={false}>
        <circleGeometry args={[d.r, 24]} />
      </mesh>
      {pieces.map((p, i) =>
        lane.chosen ? (
          <mesh key={i} material={mat(i % 2 ? '#a79a80' : '#b8ab90')} position={[p.x, groundY(p.x, p.z) + 0.18, p.z]} rotation={[0, -p.a, 0]} castShadow receiveShadow>
            <boxGeometry args={[0.3, 0.36, 0.72]} />
          </mesh>
        ) : (
          <mesh key={i} material={mat('#7a6447')} position={[p.x, groundY(p.x, p.z) + 0.32, p.z]} castShadow>
            <cylinderGeometry args={[0.05, 0.07, 0.64, 5]} />
          </mesh>
        ),
      )}
    </Pick>
  );
}

function ribbon(points: THREE.Vector3[], width: number): THREE.BufferGeometry {
  const pos: number[] = [];
  const idx: number[] = [];
  for (let i = 0; i < points.length; i++) {
    const p = points[i];
    const q = points[Math.min(points.length - 1, i + 1)];
    const o = points[Math.max(0, i - 1)];
    const dir = new THREE.Vector3().subVectors(q, o).setY(0).normalize();
    const side = new THREE.Vector3(-dir.z, 0, dir.x).multiplyScalar(width / 2);
    pos.push(p.x + side.x, p.y, p.z + side.z, p.x - side.x, p.y, p.z - side.z);
    if (i < points.length - 1) {
      const k = i * 2;
      idx.push(k, k + 1, k + 2, k + 1, k + 3, k + 2);
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setIndex(idx);
  g.computeVertexNormals();
  return g;
}

/** Lineage paths: each artifact's parents, drawn along the ground, appearing when the child is reported. */
function Lineage() {
  const { L, t } = useSwarm();
  const links = useMemo(() => {
    const out: { key: string; at: number; geo: THREE.BufferGeometry; color: string }[] = [];
    for (const a of L.artifacts)
      for (const pid of a.parents) {
        const p = L.artifacts.find((x) => x.id === pid);
        if (!p) continue;
        const pts: THREE.Vector3[] = [];
        const ground = (x0: number, z0: number, x1: number, z1: number, n: number) => {
          for (let i = 0; i <= n; i++) {
            const u = i / n;
            const x = x0 + (x1 - x0) * u;
            const z = z0 + (z1 - z0) * u;
            pts.push(new THREE.Vector3(x, groundY(x, z) + 0.13, z));
          }
        };
        if (a.place === 'bridge') {
          // carried to the bridge and up it, to where it waits for the grader
          const u = (a.x - BRIDGE.a.x) / (BRIDGE.b.x - BRIDGE.a.x);
          ground(p.x, p.z, BRIDGE.a.x, BRIDGE.a.z, 60);
          for (let i = 1; i <= 8; i++) pts.push(onBridge((u * i) / 8).add(new THREE.Vector3(0, 0.08, 0)));
        } else ground(p.x, p.z, a.x, a.z, 48);
        const color = a.status === 'frozen' ? '#6a4634' : a.status === 'bad' ? '#b56a5a' : a.status === 'flat' ? '#a59a82' : '#efe7d2';
        out.push({ key: pid + '>' + a.id, at: a.at, geo: ribbon(pts, a.status === 'frozen' ? 0.42 : 0.34), color });
      }
    return out;
  }, [L]);
  useEffect(() => () => links.forEach((l) => l.geo.dispose()), [links]);
  return (
    <group>
      {links.map((l) => (
        <mesh key={l.key} geometry={l.geo} material={mat(l.color)} visible={t >= l.at} receiveShadow />
      ))}
    </group>
  );
}

function Stone({ a: made, t }: { a: ArtifactPlace; t: number }) {
  const a = { ...made, status: resultAt(made, t) };
  const run = useRef<THREE.Mesh>(null);
  const base = artifactBase(a);
  const h = stoneHeight(a);
  useFrame(({ clock }) => {
    if (run.current) (run.current.material as THREE.MeshStandardMaterial).emissiveIntensity = 0.35 + 0.35 * Math.sin(clock.elapsedTime * 3);
  });
  if (t < a.at) return null;
  const sel = { kind: 'artifact' as const, id: a.id };
  if (a.status === 'frozen')
    return (
      <Pick sel={sel}>
        <group position={[a.x, base, a.z]}>
          <mesh material={mat('#6a4634')} position={[0, 0.42, 0]} castShadow>
            <boxGeometry args={[0.84, 0.84, 0.84]} />
          </mesh>
          <mesh material={mat('#3e281d')} position={[0, 0.42, 0]}>
            <boxGeometry args={[0.88, 0.14, 0.88]} />
          </mesh>
          <mesh material={mat('#c5741a', { emissive: '#c5741a', emissiveIntensity: 0.4 })} position={[0, 0.9, 0]}>
            <octahedronGeometry args={[0.12]} />
          </mesh>
        </group>
      </Pick>
    );
  if (a.status === 'run') {
    const m = new THREE.MeshStandardMaterial({ color: '#3f7f86', emissive: '#3f7f86', emissiveIntensity: 0.4, wireframe: true });
    return (
      <Pick sel={sel}>
        <group position={[a.x, base, a.z]}>
          <mesh ref={run} material={m} position={[0, 0.7, 0]}>
            <boxGeometry args={[0.6, 1.4, 0.6]} />
          </mesh>
          <mesh material={mat('#d8cfb8')} position={[0, 0.08, 0]} receiveShadow>
            <cylinderGeometry args={[0.45, 0.5, 0.16, 6]} />
          </mesh>
        </group>
      </Pick>
    );
  }
  const isBase = a.place === 'plaza';
  return (
    <Pick sel={sel}>
      <group position={[a.x, base, a.z]}>
        <mesh material={mat('#cfc6ae')} position={[0, 0.06, 0]} receiveShadow>
          <cylinderGeometry args={[0.55, 0.62, 0.12, 6]} />
        </mesh>
        <mesh material={mat(isBase ? '#b8ad94' : '#e2d9c2')} position={[0, h / 2 + 0.1, 0]} castShadow>
          <cylinderGeometry args={[0.24, 0.34, h, 5]} />
        </mesh>
        <mesh material={mat(STATUS_CAP[a.status])} position={[0, h + 0.14, 0]} castShadow>
          <cylinderGeometry args={[0.18, 0.25, 0.16, 5]} />
        </mesh>
        {a.status === 'bad' && (
          // a cracked stone: fast, but it failed two tests
          <mesh material={mat('#a63a2b')} position={[0, h * 0.55, 0.2]} rotation={[0, 0, 0.6]}>
            <boxGeometry args={[0.06, h * 0.5, 0.06]} />
          </mesh>
        )}
      </group>
    </Pick>
  );
}

export function Communities() {
  const { m, L, t } = useSwarm();
  return (
    <group>
      {m.lanes.map((l) => (
        <District key={l.slot} lane={l} />
      ))}
      <Lineage />
      {L.artifacts.map((a) => (
        <Stone key={a.id} a={a} t={t} />
      ))}
    </group>
  );
}
