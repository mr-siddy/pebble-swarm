import { useFrame } from '@react-three/fiber';
import { useMemo, useRef } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import { demandY } from '../data/world';
import { useStore } from '../state/store';
import { cam } from './CameraRig';
import { TOP } from './geometries';
import { PALETTE } from './materials';

export const flagHeight = (r: number) => Math.max(r * 2.0, cam.dist * 0.022);

/** Flags on your own swarms, and rings for the selected and hovered swarm. Both keep a minimum screen size. */
export function Markers({ net }: { net: Network }) {
  const mine = useMemo(() => net.swarms.filter((s) => s.mine), [net]);
  const sel = useStore((s) => s.sel);
  const hover = useStore((s) => s.hover);
  const selRing = useRef<THREE.Mesh>(null);
  const hovRing = useRef<THREE.Mesh>(null);
  const flags = useRef<(THREE.Group | null)[]>([]);

  const flagShape = useMemo(() => {
    const s = new THREE.Shape();
    s.moveTo(0, 0);
    s.lineTo(0.34, -0.1);
    s.lineTo(0, -0.2);
    return new THREE.ShapeGeometry(s);
  }, []);
  const ringGeo = useMemo(() => new THREE.TorusGeometry(1, 0.018, 6, 96).rotateX(Math.PI / 2), []);

  useFrame(() => {
    // flags grow when zoomed out so your swarms stay findable among eight thousand
    mine.forEach((s, i) => {
      const g = flags.current[i];
      if (!g) return;
      g.position.set(s.x, demandY(s.x, s.z) + s.r * TOP, s.z);
      g.scale.setScalar(flagHeight(s.r));
    });
    const place = (m: THREE.Mesh | null, index: number | null) => {
      if (!m) return;
      if (index == null) {
        m.visible = false;
        return;
      }
      const s = net.swarms[index];
      m.visible = true;
      m.position.set(s.x, demandY(s.x, s.z) + 0.03, s.z);
      const rr = Math.max(s.r * 1.25, cam.dist * 0.012);
      m.scale.setScalar(rr);
    };
    place(selRing.current, sel?.kind === 'swarm' ? sel.index : null);
    place(hovRing.current, hover != null && !(sel?.kind === 'swarm' && sel.index === hover) ? hover : null);
  });

  return (
    <group>
      {mine.map((s, i) => (
        <group key={s.id} ref={(g) => void (flags.current[i] = g)}>
          <mesh position={[0, 0.5, 0]}>
            <cylinderGeometry args={[0.012, 0.012, 1, 6]} />
            <meshBasicMaterial color={PALETTE.ink} />
          </mesh>
          <mesh geometry={flagShape} position={[0.012, 1, 0]}>
            <meshBasicMaterial color={PALETTE.bad} side={THREE.DoubleSide} />
          </mesh>
        </group>
      ))}
      <mesh ref={selRing} geometry={ringGeo}>
        <meshBasicMaterial color={PALETTE.ink} />
      </mesh>
      <mesh ref={hovRing} geometry={ringGeo}>
        <meshBasicMaterial color={PALETTE.ink} transparent opacity={0.4} />
      </mesh>
    </group>
  );
}
