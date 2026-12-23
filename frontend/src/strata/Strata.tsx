import { Canvas, useFrame, useThree, type ThreeEvent } from '@react-three/fiber';
import { EffectComposer, N8AO, SMAA, Vignette } from '@react-three/postprocessing';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import * as THREE from 'three';
import type { Policy, Pool } from '../data/types';
import { short } from '../lib/format';
import { buildItems, geometries as isleGeometries, THEME_WORD } from '../archipelago/Archipelago';
import type { Isle } from '../archipelago/layout';
import { POLICY_NAME } from '../archipelago/layout';
import { Instanced, type Item } from '../mine/Decor';
import { Decor } from '../mine/Decor';
import { Agents } from '../mine/Agents';
import { Communities } from '../mine/Communities';
import { Birds, Clouds, HORIZON, Sky, WindTicker, type CloudSpec } from '../mine/Environment';
import { Inert } from '../mine/Pick';
import { Places } from '../mine/Places';
import { createRig, type View } from '../mine/Rig';
import { Terrain } from '../mine/Terrain';
import { Water } from '../mine/Water';
import { windy } from '../mine/wind';
import { sampleSwarm } from '../data/sample';
import { useStore } from '../state/store';
import { ShowSwarm } from '../state/useSwarm';
import { labelDefs, labelEls, setLabels, type LabelDef } from '../world/labels';
import { LAYER, QUEUE, groundAt, strata, surface, swarmCubeOf, z0, z1, type LayerKey, type SwarmCube } from './layout';

/*
 * The network as stacked strata of packed cubes. Demand on top (one cube per
 * swarm), control in the middle, supply as bedrock. Lease flows arc from each
 * policy band down to the pools allowed to serve it. Opening a cube raises that
 * swarm's world above it: your own swarm's real world in miniature, or, for
 * another tenant, an island showing only what the network aggregate exposes.
 */

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

export const POLICY_CUBE: Record<Policy, string> = { public: '#86a05a', managed: '#4f8a8f', sealed: '#7d5541', owner: '#c4923a' };
export const POOL_CUBE: Record<Pool, string> = { community: '#a3a36c', managed: '#6e9598', tee: '#8f6f58', customer: '#c9a35a' };
export const POOL_NAME: Record<Pool, string> = { community: 'Community contributors', managed: 'Managed pool', tee: 'Attested hosts', customer: 'Customer clusters' };

/* ---------- camera ---------- */

const HOME: View = { az: -0.4, el: 0.58, dist: 300, tx: 2, ty: 2, tz: -18 };
let rigCache: ReturnType<typeof createRig> | null = null;
export function strataRig() {
  if (rigCache) return rigCache;
  const w = strata().width / 2 + 10;
  rigCache = createRig({
    home: HOME,
    ground: groundAt,
    bounds: [-w, w, -100, 70],
    minDist: 3,
    maxDist: 360,
    drift: 0.00018,
    // while a cube is open the camera stays on the world floating above it
    followGround: () => useStore.getState().sel?.kind !== 'swarm',
  });
  if (import.meta.env.DEV) (window as unknown as { __strata: unknown }).__strata = { view: () => rigCache!.view, flyTo: (v: Partial<View>) => rigCache!.flyTo(v, 0) };
  return rigCache;
}

export function strataPresets(): Record<string, { name: string; view: Partial<View> }> {
  const { scheduler, graderBank } = strata();
  return {
    whole: { name: 'All three strata', view: HOME },
    demand: { name: 'Demand', view: { tx: 0, ty: LAYER.demand.y, tz: LAYER.demand.zc, dist: 120, el: 0.62, az: -0.2 } },
    close: { name: 'Look inside', view: { tx: -14, ty: LAYER.demand.y, tz: LAYER.demand.zc + 10, dist: 30, el: 0.5, az: -0.35 } },
    control: { name: 'Control', view: { tx: (scheduler.x + graderBank.x1) / 2, ty: LAYER.control.y, tz: LAYER.control.zc, dist: 95, el: 0.45, az: -0.2 } },
    supply: { name: 'Supply', view: { tx: 0, ty: LAYER.supply.y, tz: LAYER.supply.zc, dist: 120, el: 0.55, az: -0.2 } },
    side: { name: 'Cross-section', view: { tx: 0, ty: 3, tz: -18, dist: 230, el: 0.14, az: -1.5708 } },
  };
}

/** Where a swarm's world rises when its cube is opened. */
export const REVEAL_LIFT = 7;
export function flyToCube(c: SwarmCube) {
  strataRig().flyTo({ tx: c.x, ty: c.y + 1.3 + REVEAL_LIFT + 0.8, tz: c.z, dist: c.s.detail?.opens ? 17 : 18, el: 0.3 });
}

/* ---------- materials ---------- */

/** Matte box with darkened edges, so packed cubes read as separate boxes at any distance. */
function boxMaterial(o: THREE.MeshStandardMaterialParameters = {}) {
  const m = new THREE.MeshStandardMaterial({ roughness: 0.92, metalness: 0, ...o });
  m.defines = { ...(m.defines ?? {}), USE_UV: '' };
  m.onBeforeCompile = (sh) => {
    sh.fragmentShader = sh.fragmentShader.replace(
      '#include <color_fragment>',
      `#include <color_fragment>
  float e = min(min(vUv.x, 1.0 - vUv.x), min(vUv.y, 1.0 - vUv.y));
  diffuseColor.rgb *= mix(0.68, 1.0, smoothstep(0.0, 0.1, e));`,
    );
  };
  m.customProgramCacheKey = () => 'edgebox';
  return m;
}

/*
 * Focus. Where the camera is looking, close in, swarm cubes turn to glass and the
 * world inside each one shows. Further out they stay solid earth. The focus is
 * the camera's target; its radius and strength follow the zoom.
 */
export const focus = { p: new THREE.Vector3(), radius: { value: 8 }, strength: { value: 0 }, at: { value: new THREE.Vector3() } };

export function focusFromView(v: View) {
  const s = 1 - THREE.MathUtils.smoothstep(v.dist, 55, 100);
  focus.strength.value = s;
  focus.radius.value = THREE.MathUtils.clamp(v.dist * 0.36, 5, 16);
  focus.at.value.set(v.tx, v.ty, v.tz);
}

function glassMaterial() {
  const m = new THREE.MeshStandardMaterial({ roughness: 0.6, metalness: 0, transparent: true });
  m.defines = { USE_UV: '' };
  m.onBeforeCompile = (sh) => {
    sh.uniforms.uFocus = focus.at;
    sh.uniforms.uRadius = focus.radius;
    sh.uniforms.uStrength = focus.strength;
    sh.vertexShader =
      'uniform vec3 uFocus; uniform float uRadius; uniform float uStrength; varying float vFade;\n' +
      sh.vertexShader.replace(
        '#include <begin_vertex>',
        `#include <begin_vertex>
#ifdef USE_INSTANCING
  vec3 ic = (modelMatrix * instanceMatrix * vec4(0.0, 0.0, 0.0, 1.0)).xyz;
#else
  vec3 ic = (modelMatrix * vec4(0.0, 0.0, 0.0, 1.0)).xyz;
#endif
  vFade = uStrength * (1.0 - smoothstep(uRadius * 0.55, uRadius, distance(ic, uFocus)));`,
      );
    sh.fragmentShader =
      'varying float vFade;\n' +
      sh.fragmentShader.replace(
        '#include <color_fragment>',
        `#include <color_fragment>
  float e = min(min(vUv.x, 1.0 - vUv.x), min(vUv.y, 1.0 - vUv.y));
  diffuseColor.rgb *= mix(0.68, 1.0, smoothstep(0.0, 0.1, e));
  // glass: pale and clear in the middle of each face, the box's edges stay as a frame
  float frame = 1.0 - smoothstep(0.02, 0.07, e);
  diffuseColor.rgb = mix(diffuseColor.rgb, mix(diffuseColor.rgb, vec3(0.97, 0.95, 0.9), 0.5), vFade);
  diffuseColor.a *= mix(1.0, max(0.07, frame * 0.9), vFade);`,
      );
  };
  m.customProgramCacheKey = () => 'glassbox';
  return m;
}

/* ---------- cubes ---------- */

function useCubeMesh(items: Item[]) {
  const ref = useRef<THREE.InstancedMesh>(null);
  useLayoutEffect(() => {
    const m = ref.current;
    if (!m) return;
    items.forEach((x, i) => {
      m.setMatrixAt(i, x.m);
      if (x.c) m.setColorAt(i, x.c);
    });
    m.instanceMatrix.needsUpdate = true;
    if (m.instanceColor) m.instanceColor.needsUpdate = true;
    m.computeBoundingSphere();
  }, [items]);
  return ref;
}

const M = (x: number, y: number, z: number, s = 0.94, sy = s) => new THREE.Matrix4().compose(new THREE.Vector3(x, y, z), new THREE.Quaternion(), new THREE.Vector3(s, sy, s));

function DemandCubes({ geo }: { geo: THREE.BufferGeometry }) {
  const { swarms } = strata();
  const mat = useMemo(glassMaterial, []);
  const v = strataRig().view;
  useFrame(() => focusFromView(v));
  const sel = useStore((s) => s.sel);
  const setHover = useStore((s) => s.setHover);
  const select = useStore((s) => s.select);
  const base = useMemo(() => {
    return swarms.map((c) => {
      const s = c.s;
      const col = new THREE.Color(POLICY_CUBE[s.policy]);
      // deeper strata darker, a little variety by how the swarm works, warmer where more sessions hold compute
      col.offsetHSL(((s.theme.charCodeAt(0) % 5) - 2) * 0.006, 0, ((s.index * 7919) % 100) / 100 * 0.06 - 0.03);
      col.lerp(new THREE.Color('#f0c46e'), Math.min(0.45, (s.active / Math.max(1, s.sessions)) * 1.8));
      col.multiplyScalar(1 - c.level * 0.14);
      if (s.mine) col.set('#d39a32');
      return col;
    });
  }, [swarms]);
  const items = useMemo(() => swarms.map((c, i) => ({ m: M(c.x, c.y + (c.s.mine ? 0.35 : 0), c.z, 0.94, c.s.mine ? 1.6 : 0.94), c: base[i] })), [swarms, base]);
  const ref = useCubeMesh(items);
  const hovered = useRef<number | null>(null);
  const opened = sel?.kind === 'swarm' ? swarms.findIndex((c) => c.s.index === sel.index) : -1;
  // the opened cube is pulled up out of the surface, like a drawer
  useEffect(() => {
    const m = ref.current;
    if (!m) return;
    swarms.forEach((c, i) => {
      if (i === opened || c.s.mine) m.setMatrixAt(i, M(c.x, c.y + (i === opened ? 0.7 : 0.35), c.z, 0.94, i === opened ? 1.9 : c.s.mine ? 1.6 : 0.94));
      else m.setMatrixAt(i, items[i].m);
    });
    m.instanceMatrix.needsUpdate = true;
  }, [opened, items, swarms, ref]);
  const tint = (i: number | null, on: boolean) => {
    const m = ref.current;
    if (!m || i == null) return;
    m.setColorAt(i, on ? base[i].clone().lerp(new THREE.Color('#fbf6e6'), 0.45) : base[i]);
    m.instanceColor!.needsUpdate = true;
  };
  return (
    <instancedMesh
      ref={ref}
      args={[geo, mat, items.length]}
      castShadow
      receiveShadow
      onPointerMove={(e: ThreeEvent<PointerEvent>) => {
        e.stopPropagation();
        const i = e.instanceId ?? null;
        if (i === hovered.current) return;
        tint(hovered.current, false);
        hovered.current = i;
        tint(i, true);
        setHover(i);
        document.body.style.cursor = 'pointer';
      }}
      onPointerOut={() => {
        tint(hovered.current, false);
        hovered.current = null;
        setHover(null);
        document.body.style.cursor = '';
      }}
      onClick={(e: ThreeEvent<MouseEvent>) => {
        e.stopPropagation();
        if (e.delta > 6 || e.instanceId == null) return;
        const c = swarms[e.instanceId];
        select({ kind: 'swarm', index: c.s.index });
        flyToCube(c);
      }}
    />
  );
}

function SupplyCubes({ geo, mat }: { geo: THREE.BufferGeometry; mat: THREE.Material }) {
  const { racks } = strata();
  const select = useStore((s) => s.select);
  const items = useMemo(
    () =>
      racks.map((c) => {
        const col = new THREE.Color(POOL_CUBE[c.pool]).lerp(new THREE.Color('#efd9a6'), c.util * 0.3).multiplyScalar(1 - c.level * 0.12);
        return { m: M(c.x, c.y, c.z), c: col };
      }),
    [racks],
  );
  const ref = useCubeMesh(items);
  return (
    <instancedMesh
      ref={ref}
      args={[geo, mat, items.length]}
      castShadow
      receiveShadow
      onClick={(e: ThreeEvent<MouseEvent>) => {
        e.stopPropagation();
        if (e.delta > 6 || e.instanceId == null) return;
        const r = racks[e.instanceId];
        select({ kind: 'pool', pool: r.pool, rack: r.rack });
      }}
      onPointerOver={() => void (document.body.style.cursor = 'pointer')}
      onPointerOut={() => void (document.body.style.cursor = '')}
    />
  );
}

function ControlCubes({ geo, mat }: { geo: THREE.BufferGeometry; mat: THREE.Material }) {
  const { base, graders, shards, queue } = strata();
  const select = useStore((s) => s.select);
  const items = useMemo(() => {
    const stone = new THREE.Color('#cdc2a4');
    return {
      base: base.map((c, i) => ({ m: M(c.x, c.y, c.z), c: stone.clone().offsetHSL(0, 0, ((i * 2654435761) % 100) / 100 * 0.05 - 0.025) })),
      graders: graders.map((c, i) => ({ m: M(c.x, c.y, c.z, 0.86), c: new THREE.Color(i % 7 ? '#e9b55c' : '#f1c877') })),
      shards: shards.map((c, i) => ({ m: M(c.x, c.y, c.z, 1.86), c: new THREE.Color(i % 2 ? '#3a362e' : '#e6ddc6') })),
      queue: queue.map((c, i) => ({ m: M(c.x, c.y, c.z, 0.44), c: new THREE.Color('#8a7a62').offsetHSL(0, 0, ((i * 37) % 10) / 10 * 0.08 - 0.04) })),
    };
  }, [base, graders, shards, queue]);
  const lit = useMemo(() => boxMaterial({ emissive: '#e29a3c', emissiveIntensity: 0.35 }), []);
  const rBase = useCubeMesh(items.base);
  const rG = useCubeMesh(items.graders);
  const rS = useCubeMesh(items.shards);
  const rQ = useCubeMesh(items.queue);
  const click = (k: 'grader' | 'scheduler') => (e: ThreeEvent<MouseEvent>) => {
    e.stopPropagation();
    if (e.delta <= 6) select({ kind: k });
  };
  const ptr = { onPointerOver: () => void (document.body.style.cursor = 'pointer'), onPointerOut: () => void (document.body.style.cursor = '') };
  return (
    <group>
      <instancedMesh ref={rBase} args={[geo, mat, items.base.length]} receiveShadow castShadow />
      <instancedMesh ref={rG} args={[geo, lit, items.graders.length]} castShadow onClick={click('grader')} {...ptr} />
      <instancedMesh ref={rQ} args={[geo, mat, items.queue.length]} castShadow onClick={click('grader')} {...ptr} />
      <instancedMesh ref={rS} args={[geo, mat, items.shards.length]} castShadow onClick={click('scheduler')} {...ptr} />
    </group>
  );
}

/* ---------- lease flows ---------- */

const flowVert = /* glsl */ `
#include <common>
#include <fog_pars_vertex>
varying vec2 vUv;
void main() {
  vUv = uv;
  vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
  gl_Position = projectionMatrix * mvPosition;
  #include <fog_vertex>
}`;
const flowFrag = /* glsl */ `
#include <common>
#include <fog_pars_fragment>
uniform float uTime; uniform vec3 uColor; uniform float uRate;
varying vec2 vUv;
void main() {
  float pulse = smoothstep(0.55, 0.95, fract(vUv.x * 14.0 - uTime * uRate));
  float a = 0.55 + pulse * 0.4;
  gl_FragColor = vec4(mix(uColor * 0.85, vec3(1.0, 0.95, 0.82), pulse * 0.7), a);
  #include <tonemapping_fragment>
  #include <colorspace_fragment>
  #include <fog_fragment>
}`;

function Flows() {
  const { net, policyBands, poolBands } = strata();
  const max = Math.max(...net.flows.map((f) => f.leases));
  const tubes = useMemo(
    () =>
      net.flows.map((f) => {
        const pb = policyBands.find((b) => b.key === f.policy)!;
        const sb = poolBands.find((b) => b.key === f.pool)!;
        const ax = (pb.x0 + pb.x1) / 2 + (f.pool === 'managed' && f.policy === 'public' ? (pb.x1 - pb.x0) * 0.25 : 0);
        const bx = (sb.x0 + sb.x1) / 2 + (f.pool === 'managed' ? (f.policy === 'public' ? -2 : 2) : 0);
        const a = new THREE.Vector3(ax, surface('demand', ax, z1('demand')) + 0.2, z1('demand') - 0.5);
        const b = new THREE.Vector3(bx, surface('supply', bx, z0('supply')) + 0.2, z0('supply') + 0.5);
        // every lease passes the control ledge, so the flows arc over it
        const c1 = new THREE.Vector3(ax, LAYER.control.y + 15, LAYER.control.zc - 2);
        const c2 = new THREE.Vector3(bx, LAYER.control.y + 11, LAYER.control.zc + 4);
        const curve = new THREE.CubicBezierCurve3(a, c1, c2, b);
        const r = 0.1 + 0.5 * Math.sqrt(f.leases / max);
        const mat = new THREE.ShaderMaterial({
          vertexShader: flowVert,
          fragmentShader: flowFrag,
          transparent: true,
          depthWrite: false,
          fog: true,
          uniforms: THREE.UniformsUtils.merge([THREE.UniformsLib.fog, { uTime: { value: 0 }, uColor: { value: new THREE.Color(POLICY_CUBE[f.policy]) }, uRate: { value: 0.5 } }]),
        });
        return { key: f.policy + f.pool, geo: new THREE.TubeGeometry(curve, 80, r, 10, false), mat };
      }),
    [net, policyBands, poolBands, max],
  );
  useFrame(({ clock }) => {
    const t = reduceMotion ? 0 : clock.elapsedTime;
    for (const tb of tubes) tb.mat.uniforms.uTime.value = t;
  });
  return (
    <group>
      {tubes.map((t) => (
        <mesh key={t.key} geometry={t.geo} material={t.mat} renderOrder={4} />
      ))}
    </group>
  );
}

/* ---------- opening a cube ---------- */

const ease = (u: number) => 1 - Math.pow(1 - u, 3);

const SAMPLE_VIEW = { m: sampleSwarm, msg: sampleSwarm.messages.length - 1 };
/** The sample swarm's world, at miniature scale and not clickable. */
function MyWorldMiniature({ scale = 0.13, lift = 1.8 }: { scale?: number; lift?: number }) {
  return (
    <ShowSwarm.Provider value={SAMPLE_VIEW}>
    <Inert.Provider value={true}>
      <group scale={scale} position={[0, lift, 0]}>
        <Terrain />
        <Decor />
        <Places />
        <Communities />
        <Agents />
        <Water />
      </group>
    </Inert.Provider>
    </ShowSwarm.Provider>
  );
}

function OtherWorld({ c }: { c: SwarmCube }) {
  const geo = useMemo(isleGeometries, []);
  const items = useMemo(() => {
    const isle: Isle = { i: 0, s: c.s, x: 0, y: 0, z: 0, r: 3.6, yaw: 0.6 };
    return buildItems([isle]);
  }, [c]);
  const mats = useMemo(() => {
    const std = (o: THREE.MeshStandardMaterialParameters = {}) => new THREE.MeshStandardMaterial({ roughness: 0.95, metalness: 0, ...o });
    return {
      top: std({ vertexColors: true }),
      under: std({ vertexColors: true, flatShading: true, roughness: 1 }),
      std: std(),
      flat: std({ flatShading: true }),
      pine: windy(std({ flatShading: true }), 0.03, 0.4),
      leaf: windy(std(), 0.03, 0.5),
      dome: std({ roughness: 0.35, metalness: 0.05 }),
      wall: std({ flatShading: true, side: THREE.DoubleSide }),
      light: new THREE.MeshBasicMaterial({ color: '#ffd889' }),
      beacon: new THREE.MeshBasicMaterial({ color: '#c0412f' }),
    };
  }, []);
  return (
    <group>
      <Instanced geo={geo.top} mat={mats.top} items={items.tops} />
      <Instanced geo={geo.under} mat={mats.under} items={items.unders} />
      <Instanced geo={geo.rim} mat={mats.std} items={items.rims} />
      <Instanced geo={geo.pine} mat={mats.pine} items={items.pines} />
      <Instanced geo={geo.leaf} mat={mats.leaf} items={items.leaves} />
      <Instanced geo={geo.strip} mat={mats.std} items={items.strips} />
      <Instanced geo={geo.house} mat={mats.std} items={items.houses} />
      <Instanced geo={geo.roof} mat={mats.flat} items={items.roofs} />
      <Instanced geo={geo.peak} mat={mats.flat} items={items.peaks} />
      <Instanced geo={geo.dome} mat={mats.dome} items={items.domes} />
      <Instanced geo={geo.wall} mat={mats.wall} items={items.walls} />
      <Instanced geo={geo.keep} mat={mats.flat} items={items.keeps} />
      <Instanced geo={geo.light} mat={mats.light} items={items.lights} />
      <Instanced geo={geo.beacon} mat={mats.beacon} items={items.beacons} />
    </group>
  );
}

function Reveal() {
  const sel = useStore((s) => s.sel);
  const c = sel?.kind === 'swarm' ? swarmCubeOf(sel.index) : null;
  const group = useRef<THREE.Group>(null);
  const beam = useRef<THREE.Mesh>(null);
  const t0 = useRef(0);
  useEffect(() => {
    t0.current = performance.now();
  }, [c]);
  useFrame(({ clock }) => {
    const g = group.current;
    if (!g || !c) return;
    const u = reduceMotion ? 1 : Math.min(1, (performance.now() - t0.current) / 900);
    const k = ease(u);
    g.scale.setScalar(Math.max(0.001, k));
    g.position.set(c.x, c.y + 1.3 + REVEAL_LIFT * k + Math.sin(clock.elapsedTime * 0.8) * 0.12 * k, c.z);
    g.rotation.y = 0.15 * Math.sin(clock.elapsedTime * 0.2);
    if (beam.current) {
      beam.current.scale.set(1, REVEAL_LIFT * k, 1);
      beam.current.position.set(c.x, c.y + 1.4 + (REVEAL_LIFT * k) / 2, c.z);
    }
  });
  if (!c) return null;
  return (
    <group>
      <mesh ref={beam}>
        <cylinderGeometry args={[0.08, 0.3, 1, 12, 1, true]} />
        <meshBasicMaterial color="#f6e2b0" transparent opacity={0.45} depthWrite={false} side={THREE.DoubleSide} />
      </mesh>
      <group ref={group}>{c.s.detail?.opens ? <MyWorldMiniature /> : <OtherWorld c={c} />}</group>
    </group>
  );
}

/* ---------- small things ---------- */

function YourFlags() {
  const { swarms } = strata();
  const mine = swarms.filter((c) => c.s.mine);
  return (
    <group>
      {mine.map((c) => (
        <group key={c.s.id} position={[c.x, c.y + 1.15, c.z]}>
          <mesh position={[0, 1.4, 0]}>
            <cylinderGeometry args={[0.04, 0.04, 2.8, 6]} />
            <meshStandardMaterial color="#3a362e" />
          </mesh>
          <mesh position={[0.42, 2.5, 0]}>
            <boxGeometry args={[0.8, 0.5, 0.04]} />
            <meshStandardMaterial color="#bf8726" emissive="#bf8726" emissiveIntensity={0.3} />
          </mesh>
        </group>
      ))}
    </group>
  );
}

function FogFollow() {
  const { scene } = useThree();
  const v = strataRig().view;
  useFrame(() => {
    const f = scene.fog as THREE.Fog | null;
    if (!f) return;
    f.near = v.dist * 1.2 + 30;
    f.far = v.dist * 3.5 + 200;
  });
  return null;
}

/* ---------- labels ---------- */

function buildLabels(): LabelDef[] {
  const { swarms, policyBands, poolBands, net, scheduler, graderBank, queueEnd, width } = strata();
  const v = strataRig().view;
  const on = () => useStore.getState().level === 'network';
  const defs: LabelDef[] = [];
  const left = -width / 2 - 3;
  const layer = (k: LayerKey, title: string, sub: string) =>
    defs.push({ id: 'layer-' + k, cls: 'tier', html: `<b>${title}</b> ${sub}`, pos: () => new THREE.Vector3(left, surface(k, left, LAYER[k].zc) - 0.5, LAYER[k].zc), visible: () => on() && v.dist > 50 });
  layer('demand', 'Demand', `${net.swarms.length.toLocaleString('en-US')} swarms, one cube each`);
  layer('control', 'Control', 'scheduler, graders and the grading queue');
  layer('supply', 'Supply', `${short(net.totals.machines)} machines, one cube per rack of 250`);
  for (const [k, b] of policyBands.entries()) {
    const x = (b.x0 + b.x1) / 2;
    const lift = k === 3 ? 4.2 : 1.2;
    defs.push({
      id: 'band-' + b.key,
      cls: 'place',
      html: `${POLICY_NAME[b.key]} <span class="lbl-sub">${b.count.toLocaleString('en-US')}</span>`,
      pos: () => new THREE.Vector3(x, surface('demand', x, z0('demand')) + lift, z0('demand') + 0.5),
      visible: () => on() && v.dist > 40 && v.dist < 260,
    });
  }
  for (const b of poolBands) {
    const x = (b.x0 + b.x1) / 2;
    defs.push({
      id: 'pool-' + b.key,
      cls: 'place',
      html: `${POOL_NAME[b.key]} <span class="lbl-sub">${short(b.count)}</span>`,
      pos: () => new THREE.Vector3(x, surface('supply', x, z1('supply')) + 0.6, z1('supply') - 0.5),
      visible: () => on() && v.dist > 40 && v.dist < 260,
    });
  }
  const cz = z0('control');
  defs.push({ id: 'c-sched', cls: 'stone', html: 'Scheduler, 32 shards', pos: () => new THREE.Vector3(scheduler.x, LAYER.control.y + 5, scheduler.z), visible: () => on() && v.dist < 130 });
  defs.push({ id: 'c-grad', cls: 'stone', html: `${net.control.graders.toLocaleString('en-US')} graders, all busy`, pos: () => new THREE.Vector3((graderBank.x0 + graderBank.x1) / 2, LAYER.control.y + 2.4, graderBank.zc), visible: () => on() && v.dist < 130 });
  defs.push({ id: 'c-queue', cls: 'stone', html: `${QUEUE.toLocaleString('en-US')} finalists waiting`, pos: () => new THREE.Vector3((graderBank.x0 + queueEnd) / 2, LAYER.control.y + 1.6, cz + 0.5), visible: () => on() && v.dist < 130 });
  for (const c of swarms.filter((x) => x.s.mine))
    defs.push({ id: 'mine-' + c.s.id, cls: 'swarm', html: c.s.detail!.name, pos: () => new THREE.Vector3(c.x, c.y + 4.4, c.z), visible: () => on() && (c.s.detail!.opens || v.dist < 120) });
  defs.push({
    id: 'hover',
    cls: 'hover',
    html: '',
    text: () => {
      const h = useStore.getState().hover;
      const c = h == null ? null : swarms[h];
      if (!c) return null;
      const s = c.s;
      const size = s.sessions > 1e6 ? 'very large' : s.sessions > 1e4 ? 'large' : s.sessions > 300 ? 'medium' : 'small';
      return s.mine ? `${s.detail!.name}, click to open` : `${POLICY_NAME[s.policy]} swarm, ${size}, ${THEME_WORD[s.theme]}`;
    },
    pos: () => {
      const h = useStore.getState().hover;
      const c = h == null ? null : swarms[h];
      return c ? new THREE.Vector3(c.x, c.y + 1.1, c.z) : null;
    },
    visible: () => on() && useStore.getState().hover != null,
  });
  return defs;
}

const CLOUDS: CloudSpec[] = [
  { count: 12, rMin: 120, rMax: 190, yMin: -20, yMax: 25, sMin: 6, sMax: 11, seed: 4 },
];

export function Strata() {
  const level = useStore((s) => s.level);
  const active = level === 'network';
  const rig = strataRig();
  const [defs] = useState(buildLabels);
  useMemo(() => setLabels(defs), [defs]);
  useEffect(() => () => void (document.body.style.cursor = ''), []);
  const { geo, mat } = useMemo(() => ({ geo: new THREE.BoxGeometry(1, 1, 1), mat: boxMaterial() }), []);
  const Rig = rig.Rig;

  return (
    <div className="world">
      <Canvas
        className="world-canvas"
        shadows
        dpr={[1, 2]}
        frameloop={active ? 'always' : 'demand'}
        gl={{ antialias: true, powerPreference: 'high-performance' }}
        camera={{ fov: 36, near: 0.3, far: 1600, position: [0, 120, 160] }}
        onCreated={({ scene, gl }) => {
          scene.background = new THREE.Color(HORIZON);
          scene.fog = new THREE.Fog(HORIZON, 200, 700);
          gl.toneMapping = THREE.NeutralToneMapping;
          gl.domElement.tabIndex = 0;
          gl.domElement.setAttribute(
            'aria-label',
            'The whole network as three stacked strata of cubes: demand on top with one cube per swarm, control in the middle, supply below with one cube per rack of machines. Click a swarm cube to open its world. Drag to orbit, W A S D to move, scroll to zoom.',
          );
        }}
        onPointerMissed={(e) => {
          if (e.type === 'click') useStore.getState().select(null);
        }}
      >
        <Sky envIntensity={0.5} />
        <WindTicker />
        <hemisphereLight args={['#f6eedb', '#7d6a4c', 0.7]} />
        <directionalLight
          position={[-60, 110, 70]}
          intensity={2.4}
          color="#fff0d2"
          castShadow
          shadow-mapSize-width={2048}
          shadow-mapSize-height={2048}
          shadow-camera-left={-110}
          shadow-camera-right={110}
          shadow-camera-top={110}
          shadow-camera-bottom={-110}
          shadow-camera-near={10}
          shadow-camera-far={400}
          shadow-bias={-0.0004}
          shadow-normalBias={0.05}
        />
        <Rig active={active} />
        <FogFollow />
        <DemandCubes geo={geo} />
        <CubeWorlds />
        <ControlCubes geo={geo} mat={mat} />
        <SupplyCubes geo={geo} mat={mat} />
        <YourFlags />
        <Reveal />
        <Clouds specs={CLOUDS} speed={0.0015} />
        <Birds count={8} radius={70} height={40} />
        <EffectComposer multisampling={0} enableNormalPass={false}>
          <N8AO aoRadius={1.4} distanceFalloff={0.5} intensity={2.6} color="#3b3226" halfRes quality="low" />
          <SMAA />
          <Vignette offset={0.32} darkness={0.3} />
        </EffectComposer>
        <Flows />
      </Canvas>
      <div className="world-labels" aria-hidden="true">
        {labelDefs.map((d) => (
          <div
            key={d.id}
            className={'lbl lbl-' + d.cls}
            style={{ display: 'none' }}
            ref={(el) => {
              if (el) labelEls.set(d.id, el);
              else labelEls.delete(d.id);
            }}
            dangerouslySetInnerHTML={{ __html: d.html }}
          />
        ))}
      </div>
    </div>
  );
}

/* ---------- worlds inside the glass ---------- */

const KINDS = ['tops', 'unders', 'rims', 'pines', 'leaves', 'strips', 'houses', 'roofs', 'peaks', 'domes', 'walls', 'keeps', 'lights', 'beacons'] as const;
type Kind = (typeof KINDS)[number];
/** Each world is built once at island scale, then shrunk into its cube. */
const INNER = 0.1;
const worldCache = new Map<number, ReturnType<typeof buildItems>>();
function worldOf(c: SwarmCube) {
  let w = worldCache.get(c.s.index);
  if (!w) {
    const isle: Isle = { i: 0, s: c.s, x: 0, y: 0, z: 0, r: 3.6, yaw: (c.s.index * 2.399) % 6.283 };
    w = buildItems([isle]);
    worldCache.set(c.s.index, w);
  }
  return w;
}

function InnerMesh({ geo, mat, kind, data }: { geo: THREE.BufferGeometry; mat: THREE.Material; kind: Kind; data: Record<Kind, Item[]> }) {
  const items = data[kind];
  const cap = Math.max(64, 2 ** Math.ceil(Math.log2(items.length + 1)));
  const ref = useRef<THREE.InstancedMesh>(null);
  useLayoutEffect(() => {
    const m = ref.current;
    if (!m) return;
    items.forEach((x, i) => {
      m.setMatrixAt(i, x.m);
      m.setColorAt(i, x.c ?? WHITE);
    });
    m.count = items.length;
    m.instanceMatrix.needsUpdate = true;
    if (m.instanceColor) m.instanceColor.needsUpdate = true;
    m.computeBoundingSphere();
  }, [items]);
  return <instancedMesh key={cap} ref={ref} args={[geo, mat, cap]} frustumCulled={false} raycast={() => null} />;
}
const WHITE = new THREE.Color('#ffffff');

/** The worlds inside every cube in focus. Rebuilt only when the focus moves enough to matter. */
function CubeWorlds() {
  const { swarms } = strata();
  const geo = useMemo(isleGeometries, []);
  const mats = useMemo(() => {
    const std = (o: THREE.MeshStandardMaterialParameters = {}) => new THREE.MeshStandardMaterial({ roughness: 0.95, metalness: 0, ...o });
    return {
      top: std({ vertexColors: true }),
      under: std({ vertexColors: true, flatShading: true, roughness: 1 }),
      std: std(),
      flat: std({ flatShading: true }),
      dome: std({ roughness: 0.35, metalness: 0.05 }),
      wall: std({ flatShading: true, side: THREE.DoubleSide }),
      light: new THREE.MeshBasicMaterial({ color: '#ffd889' }),
      beacon: new THREE.MeshBasicMaterial({ color: '#c0412f' }),
    };
  }, []);
  const [state, setState] = useState<{ data: Record<Kind, Item[]>; mine: SwarmCube | null }>(() => ({
    data: Object.fromEntries(KINDS.map((k) => [k, []])) as unknown as Record<Kind, Item[]>,
    mine: null,
  }));
  const last = useRef({ x: 1e9, z: 1e9, r: 0, on: false });
  useFrame(() => {
    const on = focus.strength.value > 0.05;
    const f = focus.at.value;
    const R = focus.radius.value;
    const L = last.current;
    const moved = Math.hypot(f.x - L.x, f.z - L.z) > R * 0.12 || Math.abs(R - L.r) > R * 0.1;
    if (on === L.on && (!on || !moved)) return;
    last.current = { x: f.x, z: f.z, r: R, on };
    const data = Object.fromEntries(KINDS.map((k) => [k, [] as Item[]])) as unknown as Record<Kind, Item[]>;
    let mine: SwarmCube | null = null;
    if (on) {
      const T = new THREE.Matrix4();
      for (const c of swarms) {
        const dx = c.x - f.x;
        const dz = c.z - f.z;
        if (dx * dx + dz * dz > R * R || Math.abs(c.y - f.y) > R) continue;
        const lift = c.s.mine ? 0.35 : 0;
        if (c.s.detail?.opens) {
          mine = c;
          continue;
        }
        T.compose(new THREE.Vector3(c.x, c.y + lift - 0.02, c.z), new THREE.Quaternion(), new THREE.Vector3(INNER, INNER, INNER));
        const w = worldOf(c);
        for (const k of KINDS) for (const it of w[k]) data[k].push({ m: T.clone().multiply(it.m), c: it.c });
      }
    }
    setState({ data, mine });
  });
  const { data, mine } = state;
  return (
    <group>
      <InnerMesh geo={geo.top} mat={mats.top} kind="tops" data={data} />
      <InnerMesh geo={geo.under} mat={mats.under} kind="unders" data={data} />
      <InnerMesh geo={geo.rim} mat={mats.std} kind="rims" data={data} />
      <InnerMesh geo={geo.pine} mat={mats.flat} kind="pines" data={data} />
      <InnerMesh geo={geo.leaf} mat={mats.std} kind="leaves" data={data} />
      <InnerMesh geo={geo.strip} mat={mats.std} kind="strips" data={data} />
      <InnerMesh geo={geo.house} mat={mats.std} kind="houses" data={data} />
      <InnerMesh geo={geo.roof} mat={mats.flat} kind="roofs" data={data} />
      <InnerMesh geo={geo.peak} mat={mats.flat} kind="peaks" data={data} />
      <InnerMesh geo={geo.dome} mat={mats.dome} kind="domes" data={data} />
      <InnerMesh geo={geo.wall} mat={mats.wall} kind="walls" data={data} />
      <InnerMesh geo={geo.keep} mat={mats.flat} kind="keeps" data={data} />
      <InnerMesh geo={geo.light} mat={mats.light} kind="lights" data={data} />
      <InnerMesh geo={geo.beacon} mat={mats.beacon} kind="beacons" data={data} />
      {mine && (
        <group position={[mine.x, mine.y + 0.35, mine.z]}>
          <MyWorldMiniature scale={0.0125} lift={-0.05} />
        </group>
      )}
    </group>
  );
}
