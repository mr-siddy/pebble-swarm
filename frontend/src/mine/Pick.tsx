import type { ThreeEvent } from '@react-three/fiber';
import { createContext, useContext, type ReactNode } from 'react';
import * as THREE from 'three';
import { useStore, type Selection } from '../state/store';
import { openThing } from './focus';

/** Wraps anything clickable in the swarm world: a click flies to it and opens its card. */
/** Inside an inert subtree (the swarm world shown as a miniature elsewhere) nothing is clickable. */
export const Inert = createContext(false);

export function Pick({ sel, children }: { sel: Selection; children: ReactNode }) {
  if (useContext(Inert)) return <group>{children}</group>;
  return (
    <group
      onClick={(e: ThreeEvent<MouseEvent>) => {
        if (e.delta > 5) return;
        e.stopPropagation();
        openThing(sel);
      }}
      onPointerOver={(e: ThreeEvent<PointerEvent>) => {
        e.stopPropagation();
        document.body.style.cursor = 'pointer';
        useStore.getState().setHoverKey(key(sel));
      }}
      onPointerOut={() => {
        document.body.style.cursor = '';
        useStore.getState().setHoverKey(null);
      }}
    >
      {children}
    </group>
  );
}

export const key = (s: Selection): string | null => {
  if (!s) return null;
  if ('id' in s) return s.kind + ':' + s.id;
  return s.kind;
};

const cache = new Map<string, THREE.MeshStandardMaterial>();
/** Flat-shaded matte material, shared per colour. */
export function mat(color: string, opts: { emissive?: string; emissiveIntensity?: number; transparent?: boolean; opacity?: number } = {}) {
  const k = color + JSON.stringify(opts);
  let m = cache.get(k);
  if (!m) {
    m = new THREE.MeshStandardMaterial({ color, flatShading: true, roughness: 0.95, metalness: 0, ...opts });
    cache.set(k, m);
  }
  return m;
}
