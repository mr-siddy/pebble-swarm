import { useEffect, useMemo } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import type { Pool } from '../data/types';
import { useStore } from '../state/store';
import { rackGeometry } from './geometries';
import { getLayout } from './layout';
import { litMaterial, PALETTE } from './materials';

const POOL_BOX: Record<Pool, string> = { community: '#4f6b3a', managed: '#2f6268', tee: '#553626', customer: '#8f6418' };

function instanced(geo: THREE.BufferGeometry, n: number) {
  const dim = new THREE.InstancedBufferAttribute(new Float32Array(n), 1);
  geo.setAttribute('aDim', dim);
  const mesh = new THREE.InstancedMesh(geo, litMaterial(true), Math.max(1, n));
  mesh.count = n;
  mesh.frustumCulled = false;
  return { mesh, dim };
}

const tmp = new THREE.Matrix4();
const place = (mesh: THREE.InstancedMesh, i: number, x: number, y: number, z: number, w: number, h: number, d: number) => {
  tmp.makeScale(w, h, d);
  tmp.setPosition(x, y, z);
  mesh.setMatrixAt(i, tmp);
};

/** Supply plain: one box per rack of machines. Height is how busy the rack is. */
export function Supply({ net }: { net: Network }) {
  const lens = useStore((s) => s.lens);
  const sel = useStore((s) => s.sel);
  const L = getLayout(net);

  const groups = useMemo(() => {
    return (['community', 'managed', 'tee', 'customer'] as Pool[]).map((pool) => {
      const list = L.racksByPool[pool];
      const g = instanced(rackGeometry(pool === 'tee' ? '#fbf6e6' : null), list.length);
      list.forEach((r, i) => {
        place(g.mesh, i, r.x, r.y, r.z, r.w, r.h, r.d);
        g.mesh.setColorAt(i, new THREE.Color(POOL_BOX[pool]));
      });
      g.mesh.instanceMatrix.needsUpdate = true;
      return { pool, list, ...g };
    });
  }, [L]);

  useEffect(() => {
    const selRack = sel?.kind === 'pool' ? sel.rack : -1;
    for (const g of groups) {
      g.list.forEach((r, i) => {
        const mineHere = lens === 'contributor' && r.mine;
        g.mesh.setColorAt(i, mineHere || r.i === selRack ? PALETTE.bad : new THREE.Color(POOL_BOX[g.pool]));
        g.dim.setX(i, lens === 'contributor' && !r.mine ? 0.35 : 0);
      });
      g.mesh.instanceColor!.needsUpdate = true;
      g.dim.needsUpdate = true;
    }
  }, [groups, lens, sel]);

  return (
    <group>
      {groups.map((g) => (
        <primitive key={g.pool} object={g.mesh} />
      ))}
    </group>
  );
}

/** Control ledge: scheduler shards, the grader bank and every finalist waiting to be graded. */
export function Control({ net }: { net: Network }) {
  const L = getLayout(net);
  const parts = useMemo(() => {
    const shards = instanced(rackGeometry(null), L.shards.length);
    L.shards.forEach((p, i) => {
      place(shards.mesh, i, p.x, p.y, p.z, 1.2, 0.34, 1.3);
      shards.mesh.setColorAt(i, new THREE.Color('#3a362e'));
    });
    const graders = instanced(rackGeometry('#c5741a'), L.graders.length);
    const busy = net.control.gradersBusy / net.control.graders;
    L.graders.forEach((p, i) => {
      place(graders.mesh, i, p.x, p.y, p.z, 0.16, 0.9, 0.16);
      graders.mesh.setColorAt(i, new THREE.Color(i / L.graders.length < busy ? '#f7f2e6' : '#bdb4a0'));
    });
    const queue = instanced(rackGeometry(null), L.queue.length);
    L.queue.forEach((p, i) => {
      place(queue.mesh, i, p.x, p.y, p.z, 0.13, 0.13, 0.13);
      queue.mesh.setColorAt(i, PALETTE.sealed);
    });
    return [shards.mesh, graders.mesh, queue.mesh];
  }, [L, net]);

  return (
    <group>
      {parts.map((m, i) => (
        <primitive key={i} object={m} />
      ))}
    </group>
  );
}
