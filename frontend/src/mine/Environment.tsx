import { useFrame, useThree } from '@react-three/fiber';
import { useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import * as THREE from 'three';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';
import { rng } from '../lib/rng';
import { noise2 } from './noise';
import { windClock } from './wind';

/*
 * Atmosphere shared by both 3D worlds: a sky dome with a warm sun-side glow,
 * image-based light taken from that same sky, slow clouds, a few birds and
 * chimney smoke. Nothing here is data.
 */

export const SUN = new THREE.Vector3(-28, 46, 22).normalize();
export const HORIZON = '#ece4d2';

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

const skyVert = /* glsl */ `
varying vec3 vDir;
void main() {
  vDir = normalize(position);
  vec4 p = modelViewMatrix * vec4(position, 1.0);
  gl_Position = projectionMatrix * p;
  gl_Position.z = gl_Position.w; // always behind everything
}`;
const skyFrag = /* glsl */ `
uniform vec3 uZenith; uniform vec3 uHorizon; uniform vec3 uBelow; uniform vec3 uSun; uniform vec3 uGlow;
varying vec3 vDir;
void main() {
  vec3 d = normalize(vDir);
  float h = d.y;
  vec3 c = mix(uHorizon, uZenith, smoothstep(0.0, 0.55, h));
  c = mix(c, uBelow, smoothstep(0.0, -0.35, h));
  float s = max(0.0, dot(d, normalize(uSun)));
  c += uGlow * (pow(s, 6.0) * 0.22 + pow(s, 64.0) * 0.35);
  gl_FragColor = vec4(c, 1.0);
}`;

function skyMaterial() {
  return new THREE.ShaderMaterial({
    vertexShader: skyVert,
    fragmentShader: skyFrag,
    side: THREE.BackSide,
    depthWrite: false,
    fog: false,
    uniforms: {
      uZenith: { value: new THREE.Color('#b9cacb') },
      uHorizon: { value: new THREE.Color(HORIZON) },
      uBelow: { value: new THREE.Color('#ddd3c0') },
      uSun: { value: SUN },
      uGlow: { value: new THREE.Color('#fff1cf') },
    },
  });
}

/** Sky dome that follows the camera, plus an environment map baked from it for soft image-based light. */
export function Sky({ envIntensity = 0.55 }: { envIntensity?: number }) {
  const { gl, scene, camera } = useThree();
  const dome = useRef<THREE.Mesh>(null);
  const mat = useMemo(skyMaterial, []);
  useEffect(() => {
    const pm = new THREE.PMREMGenerator(gl);
    const s = new THREE.Scene();
    s.add(new THREE.Mesh(new THREE.SphereGeometry(10, 32, 16), skyMaterial()));
    const env = pm.fromScene(s, 0.02).texture;
    scene.environment = env;
    scene.environmentIntensity = envIntensity;
    return () => {
      scene.environment = null;
      env.dispose();
      pm.dispose();
    };
  }, [gl, scene, envIntensity]);
  useFrame(() => dome.current?.position.copy(camera.position));
  return (
    <mesh ref={dome} material={mat} renderOrder={-1} frustumCulled={false}>
      <sphereGeometry args={[450, 32, 16]} />
    </mesh>
  );
}

/** Advances the wind clock that every windy material reads. */
export function WindTicker() {
  useFrame((_, dt) => {
    if (!reduceMotion) windClock.value += Math.min(dt, 0.05);
  });
  return null;
}

/** A puffy cloud: overlapping lumpy spheres, flat underneath. */
function cloudGeometry(seed: number) {
  const R = rng(seed);
  const parts: THREE.BufferGeometry[] = [];
  const n = 5 + Math.floor(R() * 5);
  for (let i = 0; i < n; i++) {
    const g = new THREE.IcosahedronGeometry(1, 2);
    const p = g.attributes.position as THREE.BufferAttribute;
    for (let k = 0; k < p.count; k++) {
      const v = new THREE.Vector3().fromBufferAttribute(p, k);
      const f = 1 + 0.16 * noise2(v.x * 2.1 + i * 7 + seed, v.z * 2.1 + v.y * 1.7);
      v.multiplyScalar(f);
      if (v.y < -0.25) v.y = -0.25 + (v.y + 0.25) * 0.25;
      p.setXYZ(k, v.x, v.y, v.z);
    }
    const s = 0.7 + R() * 0.8 * (1 - Math.abs(i / n - 0.5));
    g.scale(s, s * 0.85, s);
    g.translate((i / (n - 1) - 0.5) * n * 0.75 + (R() - 0.5) * 0.4, s * 0.25, (R() - 0.5) * 1.2);
    parts.push(g);
  }
  const m = mergeGeometries(parts)!;
  m.computeVertexNormals();
  return m;
}

export interface CloudSpec {
  count: number;
  rMin: number;
  rMax: number;
  yMin: number;
  yMax: number;
  sMin: number;
  sMax: number;
  seed?: number;
}

export function Clouds({ specs, speed = 0.004 }: { specs: CloudSpec[]; speed?: number }) {
  const group = useRef<THREE.Group>(null);
  const { geos, items, mat } = useMemo(() => {
    const geos = [11, 23, 37, 51].map(cloudGeometry);
    const items: { g: number; p: THREE.Vector3; s: number; yaw: number }[] = [];
    for (const sp of specs) {
      const R = rng(sp.seed ?? 5);
      for (let i = 0; i < sp.count; i++) {
        const th = (i / sp.count) * Math.PI * 2 + R() * 0.8;
        const r = sp.rMin + R() * (sp.rMax - sp.rMin);
        items.push({
          g: Math.floor(R() * geos.length),
          p: new THREE.Vector3(Math.cos(th) * r, sp.yMin + R() * (sp.yMax - sp.yMin), Math.sin(th) * r),
          s: sp.sMin + R() * (sp.sMax - sp.sMin),
          yaw: R() * 6.28,
        });
      }
    }
    const mat = new THREE.MeshStandardMaterial({ color: '#fbf8f1', emissive: '#fff8ea', emissiveIntensity: 0.28, roughness: 1 });
    return { geos, items, mat };
  }, [specs]);
  useFrame((_, dt) => {
    if (group.current && !reduceMotion) group.current.rotation.y += speed * Math.min(dt, 0.05);
  });
  return (
    <group ref={group}>
      {items.map((c, i) => (
        <mesh key={i} geometry={geos[c.g]} material={mat} position={c.p} scale={c.s} rotation={[0, c.yaw, 0]} />
      ))}
    </group>
  );
}

/** A few birds wheeling over the valley. */
export function Birds({ count = 7, radius = 24, height = 15 }: { count?: number; radius?: number; height?: number }) {
  const refs = useRef<(THREE.Group | null)[]>([]);
  const wings = useRef<(THREE.Mesh | null)[]>([]);
  const geo = useMemo(() => {
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute([0, 0, -0.12, 0, 0, 0.18, 0.62, 0.02, 0], 3));
    g.computeVertexNormals();
    return g;
  }, []);
  const mat = useMemo(() => new THREE.MeshStandardMaterial({ color: '#4a443a', side: THREE.DoubleSide, roughness: 1 }), []);
  const birds = useMemo(() => {
    const R = rng(9);
    return Array.from({ length: count }, () => ({ r: radius * (0.6 + R() * 0.6), h: height + R() * 6, sp: 0.12 + R() * 0.08, ph: R() * 6.28, cx: (R() - 0.5) * 10, cz: (R() - 0.5) * 10 }));
  }, [count, radius, height]);
  useFrame(({ clock }) => {
    const t = reduceMotion ? 0 : clock.elapsedTime;
    birds.forEach((b, i) => {
      const g = refs.current[i];
      if (!g) return;
      const a = b.ph + t * b.sp;
      g.position.set(b.cx + Math.cos(a) * b.r, b.h + Math.sin(t * 0.5 + b.ph) * 0.8, b.cz + Math.sin(a) * b.r);
      g.rotation.y = -a;
      const f = Math.sin(t * 9 + b.ph) * 0.55;
      const L = wings.current[i * 2];
      const Rw = wings.current[i * 2 + 1];
      if (L) L.rotation.z = f;
      if (Rw) Rw.rotation.z = Math.PI - f;
    });
  });
  return (
    <group>
      {birds.map((_, i) => (
        <group key={i} ref={(g) => void (refs.current[i] = g)} scale={0.8}>
          <mesh geometry={geo} material={mat} ref={(m) => void (wings.current[i * 2] = m)} />
          <mesh geometry={geo} material={mat} ref={(m) => void (wings.current[i * 2 + 1] = m)} />
        </group>
      ))}
    </group>
  );
}

/** Soft rising smoke from a chimney. */
export function Smoke({ at, count = 9 }: { at: THREE.Vector3; count?: number }) {
  const ref = useRef<THREE.InstancedMesh>(null);
  const geo = useMemo(() => new THREE.IcosahedronGeometry(1, 1), []);
  const mat = useMemo(() => new THREE.MeshStandardMaterial({ color: '#e9e3d6', roughness: 1, transparent: true, opacity: 0.55, depthWrite: false }), []);
  const m = useMemo(() => new THREE.Matrix4(), []);
  useLayoutEffect(() => {
    if (ref.current) ref.current.frustumCulled = false;
  }, []);
  useFrame(({ clock }) => {
    const im = ref.current;
    if (!im) return;
    const t = reduceMotion ? 0.5 : clock.elapsedTime;
    for (let i = 0; i < count; i++) {
      const u = (t * 0.12 + i / count) % 1;
      const s = 0.12 + u * 0.55;
      m.compose(
        new THREE.Vector3(at.x + u * 1.2 + Math.sin(u * 6 + i) * 0.15, at.y + u * 3.2, at.z + u * 0.5),
        new THREE.Quaternion(),
        new THREE.Vector3(s, s, s).multiplyScalar(u < 0.85 ? 1 : (1 - u) / 0.15),
      );
      im.setMatrixAt(i, m);
    }
    im.instanceMatrix.needsUpdate = true;
  });
  return <instancedMesh ref={ref} args={[geo, mat, count]} />;
}
