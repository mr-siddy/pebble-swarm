import { useFrame, useThree } from '@react-three/fiber';
import { useEffect, useMemo } from 'react';
import * as THREE from 'three';
import type { Network } from '../data/network';
import { useStore } from '../state/store';
import { focusGrains, networkGrains } from './grainBuffers';
import { grainMaterial } from './materials';

export const LENS_CODE = { requester: 0, contributor: 1, operator: 2 } as const;
const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

export function Grains({ net, focus }: { net: Network; focus: number | null }) {
  const lens = useStore((s) => s.lens);
  const size = useThree((s) => s.size);

  const network = useMemo(() => networkGrains(net.swarms, net.totals.sessions), [net]);
  const netMat = useMemo(() => grainMaterial(), []);
  const focusMat = useMemo(() => {
    const m = grainMaterial();
    m.uniforms.uSkipFocus.value = 0;
    m.uniforms.uSize.value = 0.018;
    return m;
  }, []);

  const focused = useMemo(() => (focus == null ? null : focusGrains(net.swarms[focus])), [net, focus]);
  useEffect(() => () => focused?.geometry.dispose(), [focused]);
  useEffect(() => {
    if (!focused || focus == null) return;
    const s = net.swarms[focus];
    // spacing between grains, so a resolved swarm reads as a crowd rather than a blob
    focusMat.uniforms.uSize.value = Math.min(0.02, Math.max(0.0025, (s.r * 1.3) / Math.sqrt(focused.count)));
  }, [focused, focus, net, focusMat]);

  useEffect(() => {
    useStore.getState().setLod({
      perGrain: focused ? focused.perGrain : network.perGrain,
      grains: network.count + (focused ? focused.count : 0),
      focus,
    });
  }, [focused, network, focus]);

  useFrame(({ clock, camera }) => {
    const cam = camera as THREE.PerspectiveCamera;
    const px = size.height / (2 * Math.tan(THREE.MathUtils.degToRad(cam.fov) / 2));
    for (const m of [netMat, focusMat]) {
      m.uniforms.uTime.value = clock.elapsedTime;
      m.uniforms.uPx.value = px * Math.min(window.devicePixelRatio || 1, 2);
      m.uniforms.uLens.value = LENS_CODE[lens];
      m.uniforms.uFocus.value = focus ?? -1;
      m.uniforms.uMotion.value = reduceMotion ? 0 : 1;
      m.uniforms.uLift.value = lens === 'operator' ? 2.2 : 0;
    }
  });

  return (
    <group>
      <points geometry={network.geometry} material={netMat} frustumCulled={false} />
      {focused && <points geometry={focused.geometry} material={focusMat} frustumCulled={false} />}
    </group>
  );
}
