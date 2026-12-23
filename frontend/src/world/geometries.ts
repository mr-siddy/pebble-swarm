import * as THREE from 'three';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';
import type { Theme } from '../data/types';
import { rng } from '../lib/rng';

/*
 * One unit-radius landform per work shape. Every swarm on the plateau is an
 * instance of one of these, scaled by its radius and tinted at the rim by its
 * trust policy. The landform says how the swarm works:
 *   grove   search with feedback (lineages grow like trees)
 *   fields  independent trials (one plot per partition)
 *   summit  sequential investigation (one route, a cairn per restart)
 *   village shared repository (huts around one integration store)
 *   dome    sealed: contents hidden, even from the platform
 *   fort    owner only: runs in the customer's own cluster
 */

type Part = { g: THREE.BufferGeometry; color: string; plinth?: boolean; x?: number; y?: number; z?: number; ry?: number };

function finish(parts: Part[]): THREE.BufferGeometry {
  const gs = parts.map(({ g, color, plinth, x = 0, y = 0, z = 0, ry = 0 }) => {
    let geo = g.index ? g.toNonIndexed() : g;
    geo.deleteAttribute('uv');
    geo.rotateY(ry);
    geo.translate(x, y, z);
    const n = geo.attributes.position.count;
    const c = new THREE.Color(color);
    const col = new Float32Array(n * 3);
    for (let i = 0; i < n; i++) col.set([c.r, c.g, c.b], i * 3);
    geo.setAttribute('aCol', new THREE.BufferAttribute(col, 3));
    geo.setAttribute('aPlinth', new THREE.BufferAttribute(new Float32Array(n).fill(plinth ? 1 : 0), 1));
    return geo;
  });
  const merged = mergeGeometries(gs, false)!;
  merged.computeBoundingSphere();
  return merged;
}

const cyl = (rt: number, rb: number, h: number, seg = 20) => new THREE.CylinderGeometry(rt, rb, h, seg);
const cone = (r: number, h: number, seg = 6) => new THREE.ConeGeometry(r, h, seg);
const box = (w: number, h: number, d: number) => new THREE.BoxGeometry(w, h, d);

const PLINTH: Part = { g: cyl(1.06, 1.12, 0.12, 22), color: '#ffffff', plinth: true, y: 0.06 };
export const TOP = 0.16; // height of the walkable top, in units of radius

function grove(): THREE.BufferGeometry {
  const R = rng(3);
  const parts: Part[] = [PLINTH, { g: cyl(0.97, 0.99, 0.04, 20), color: '#5f7f45', y: 0.14 }];
  for (let i = 0; i < 7; i++) {
    const a = (i / 7) * 6.283 + R() * 0.5;
    const q = 0.5 + R() * 0.32;
    const k = 0.7 + R() * 0.5;
    parts.push({ g: cone(0.15 * k, 0.46 * k, 6), color: i % 2 ? '#3c6637' : '#587f3b', x: Math.cos(a) * q, y: TOP + 0.23 * k, z: Math.sin(a) * q });
  }
  return finish(parts);
}

function fields(): THREE.BufferGeometry {
  const parts: Part[] = [PLINTH, { g: cyl(0.99, 1.0, 0.04, 20), color: '#b99a63', y: 0.14 }];
  const cols = ['#c9a94e', '#7f9a4a', '#8a6a44', '#a8b85e'];
  let i = 0;
  for (let gx = -1; gx <= 1; gx++)
    for (let gz = -1; gz <= 1; gz++) {
      if (!gx && !gz) continue;
      parts.push({ g: box(0.4, 0.035, 0.4), color: cols[i++ % 4], x: gx * 0.46, y: TOP + 0.017, z: gz * 0.46 });
    }
  parts.push({ g: box(0.2, 0.13, 0.16), color: '#8c4a32', y: TOP + 0.065 });
  parts.push({ g: cone(0.17, 0.1, 4), color: '#4f3527', y: TOP + 0.18, ry: Math.PI / 4 });
  return finish(parts);
}

function summit(): THREE.BufferGeometry {
  const parts: Part[] = [
    PLINTH,
    { g: cyl(0.96, 0.99, 0.05, 14), color: '#9a927d', y: 0.14 },
    { g: cone(0.55, 1.15, 6), color: '#7d7566', x: -0.12, y: TOP + 0.575, z: -0.1 },
    { g: cone(0.2, 0.39, 6), color: '#f3eee2', x: -0.12, y: TOP + 1.15 - 0.19, z: -0.1 },
    { g: cone(0.3, 0.55, 5), color: '#8a8170', x: 0.4, y: TOP + 0.275, z: 0.1, ry: 0.7 },
  ];
  for (let i = 0; i < 6; i++) {
    const a = 1.1 + i * 0.62;
    const q = 0.82 - 0.05 * i;
    parts.push({ g: new THREE.DodecahedronGeometry(0.05 + 0.008 * i, 0), color: '#59524a', x: Math.cos(a) * q, y: TOP + 0.03, z: Math.sin(a) * q });
  }
  return finish(parts);
}

function village(): THREE.BufferGeometry {
  const parts: Part[] = [
    PLINTH,
    { g: cyl(0.99, 1.0, 0.04, 20), color: '#cdb98c', y: 0.14 },
    { g: cyl(0.3, 0.3, 0.012, 20), color: '#b5a077', y: TOP + 0.006 },
    { g: cyl(0.14, 0.14, 0.18, 10), color: '#ece3cc', y: TOP + 0.09 },
    { g: cone(0.2, 0.12, 10), color: '#9a4f32', y: TOP + 0.24 },
  ];
  for (let i = 0; i < 7; i++) {
    const a = (i / 7) * 6.283;
    const q = 0.66;
    parts.push({ g: box(0.17, 0.11, 0.14), color: '#e2d6b8', x: Math.cos(a) * q, y: TOP + 0.055, z: Math.sin(a) * q, ry: -a });
    parts.push({ g: cone(0.14, 0.09, 4), color: '#a85a38', x: Math.cos(a) * q, y: TOP + 0.155, z: Math.sin(a) * q, ry: -a + Math.PI / 4 });
  }
  return finish(parts);
}

function dome(): THREE.BufferGeometry {
  return finish([
    PLINTH,
    { g: new THREE.SphereGeometry(0.8, 14, 7, 0, 6.283, 0, Math.PI / 2), color: '#6a4634', y: 0.12 },
    { g: new THREE.TorusGeometry(0.72, 0.03, 6, 28).rotateX(Math.PI / 2), color: '#3e281d', y: 0.12 + 0.35 },
    { g: cyl(0.06, 0.08, 0.07, 6), color: '#3e281d', y: 0.12 + 0.82 },
  ]);
}

function fort(): THREE.BufferGeometry {
  const parts: Part[] = [
    PLINTH,
    { g: new THREE.CylinderGeometry(0.85, 0.85, 0.26, 6, 1, true), color: '#a8771f', y: TOP + 0.08 },
    { g: cyl(0.83, 0.83, 0.03, 6), color: '#d6b35e', y: TOP + 0.2 },
    { g: box(0.42, 0.16, 0.42), color: '#c29a45', y: TOP + 0.29, ry: 0.5 },
    { g: cone(0.36, 0.14, 4), color: '#7a4f1c', y: TOP + 0.44, ry: 0.5 + Math.PI / 4 },
  ];
  for (let i = 0; i < 6; i++) {
    const a = i * 1.0472;
    parts.push({ g: cyl(0.06, 0.07, 0.36, 6), color: '#8f6418', x: Math.sin(a) * 0.85, y: TOP + 0.13, z: Math.cos(a) * 0.85 });
    parts.push({ g: cone(0.085, 0.11, 6), color: '#5d3f12', x: Math.sin(a) * 0.85, y: TOP + 0.365, z: Math.cos(a) * 0.85 });
  }
  return finish(parts);
}

export const THEME_GEOMETRY: Record<Theme, () => THREE.BufferGeometry> = { grove, fields, summit, village, dome, fort };

/** Unit box with a coloured body and an optional cap, for racks and graders. */
export function rackGeometry(cap: string | null): THREE.BufferGeometry {
  const parts: Part[] = [{ g: box(1, 1, 1), color: '#ffffff', plinth: true, y: 0.5 }];
  if (cap) parts.push({ g: box(1.08, 0.08, 1.08), color: cap, y: 1.02 });
  return finish(parts);
}
