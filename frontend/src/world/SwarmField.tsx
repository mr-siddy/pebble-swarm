import { useEffect, useMemo } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import type { Lens, Policy, SwarmSummary, Theme } from '../data/types';
import { demandY } from '../data/world';
import { useStore } from '../state/store';
import { THEME_GEOMETRY } from './geometries';
import { litMaterial, PALETTE } from './materials';

/*
 * Every swarm on the network as an instanced landform: six draw calls for
 * ~8,000 swarms. In the operator lens each landform is lifted by its queue
 * pressure, so the tallest hills are the swarms stuck behind a queue.
 */

const THEMES: Theme[] = ['grove', 'fields', 'summit', 'village', 'dome', 'fort'];
const POLICY_COLOR: Record<Policy, THREE.Color> = {
  public: PALETTE.public,
  managed: PALETTE.managed,
  sealed: PALETTE.sealed,
  owner: PALETTE.owner,
};

interface Bucket {
  theme: Theme;
  mesh: THREE.InstancedMesh;
  dim: THREE.InstancedBufferAttribute;
  members: SwarmSummary[];
}

export function SwarmField({ net }: { net: Network }) {
  const lens = useStore((s) => s.lens);
  const sel = useStore((s) => s.sel);

  const buckets = useMemo<Bucket[]>(() => {
    const mat = litMaterial(true);
    return THEMES.map((theme) => {
      const members = net.swarms.filter((s) => s.theme === theme);
      const geo = THEME_GEOMETRY[theme]();
      const dim = new THREE.InstancedBufferAttribute(new Float32Array(members.length), 1);
      geo.setAttribute('aDim', dim);
      const mesh = new THREE.InstancedMesh(geo, mat, Math.max(1, members.length));
      mesh.count = members.length;
      members.forEach((s, i) => mesh.setColorAt(i, POLICY_COLOR[s.policy]));
      mesh.frustumCulled = false;
      return { theme, mesh, dim, members };
    });
  }, [net]);

  useEffect(() => {
    const m = new THREE.Matrix4();
    const q = new THREE.Quaternion();
    const v = new THREE.Vector3();
    const sc = new THREE.Vector3();
    const selIndex = sel?.kind === 'swarm' ? sel.index : -1;
    for (const b of buckets) {
      b.members.forEach((s, i) => {
        const lift = lens === 'operator' ? 1 + s.pressure * 2.2 : 1;
        q.setFromAxisAngle(new THREE.Vector3(0, 1, 0), (s.index * 2.399) % 6.283);
        v.set(s.x, demandY(s.x, s.z) - 0.01, s.z);
        sc.set(s.r, s.r * lift, s.r);
        m.compose(v, q, sc);
        b.mesh.setMatrixAt(i, m);
        b.dim.setX(i, dimFor(s, lens, selIndex));
      });
      b.mesh.instanceMatrix.needsUpdate = true;
      b.dim.needsUpdate = true;
      if (b.mesh.instanceColor) b.mesh.instanceColor.needsUpdate = true;
    }
  }, [buckets, lens, sel]);

  return (
    <group>
      {buckets.map((b) => (
        <primitive key={b.theme} object={b.mesh} />
      ))}
    </group>
  );
}

function dimFor(s: SwarmSummary, lens: Lens, selIndex: number): number {
  if (s.index === selIndex) return 0;
  if (lens === 'requester') return s.mine ? 0 : 0.5;
  if (lens === 'contributor') return s.policy === 'public' ? 0.25 : 0.62;
  return 0;
}
