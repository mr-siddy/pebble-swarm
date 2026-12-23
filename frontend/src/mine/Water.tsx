import { useFrame } from '@react-three/fiber';
import { useMemo, useRef } from 'react';
import * as THREE from 'three';
import { POND, STREAM, pondY, streamBed, streamMeander } from './layout';

/*
 * The pond, the stream and the falls off the island's west edge. Water is a
 * small shader: sky-coloured at grazing angles, deep green-grey looking down,
 * with moving ripples, a sun glint and foam where it runs fast.
 */

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
const clock = { value: 0 };

const waterVert = /* glsl */ `
#include <common>
#include <fog_pars_vertex>
varying vec3 vWorld; varying vec2 vUv;
void main() {
  vUv = uv;
  vec4 w = modelMatrix * vec4(position, 1.0);
  vWorld = w.xyz;
  vec4 mvPosition = viewMatrix * w;
  gl_Position = projectionMatrix * mvPosition;
  #include <fog_vertex>
}`;

const waterFrag = /* glsl */ `
#include <common>
#include <fog_pars_fragment>
uniform float uTime; uniform vec3 uDeep; uniform vec3 uSky; uniform vec3 uSun; uniform float uFlow; uniform float uOpacity;
varying vec3 vWorld; varying vec2 vUv;
void main() {
  vec2 p = vWorld.xz;
  float t = uTime;
  vec2 q = p + vec2(t * uFlow * -1.2, 0.0);
  float nx = sin(q.x * 3.1 + t * 1.1) * 0.5 + sin(q.x * 7.3 - q.y * 4.1 + t * 1.9) * 0.25 + sin((q.x + q.y) * 11.0 + t * 2.7) * 0.12;
  float nz = sin(q.y * 2.7 - t * 0.9) * 0.5 + sin(q.y * 6.1 + q.x * 3.3 - t * 1.6) * 0.25 + sin((q.y - q.x) * 12.0 - t * 2.3) * 0.12;
  vec3 n = normalize(vec3(nx * 0.09, 1.0, nz * 0.09));
  vec3 v = normalize(cameraPosition - vWorld);
  float fres = pow(1.0 - max(dot(n, v), 0.0), 3.0);
  vec3 c = mix(uDeep, uSky, 0.18 + fres * 0.75);
  vec3 h = normalize(normalize(uSun) + v);
  c += vec3(1.0, 0.96, 0.86) * pow(max(dot(n, h), 0.0), 180.0) * 0.9;
  // foam streaks where the stream runs
  float foam = smoothstep(0.62, 0.95, sin(vUv.x * 40.0 - t * 4.0 * uFlow + sin(vUv.y * 9.0) * 1.4) * 0.5 + 0.5) * uFlow * 0.18;
  float edge = 1.0 - smoothstep(0.0, 0.12, min(vUv.y, 1.0 - vUv.y));
  c = mix(c, vec3(0.95, 0.94, 0.9), foam + edge * 0.15 * uFlow);
  gl_FragColor = vec4(c, uOpacity);
  #include <tonemapping_fragment>
  #include <colorspace_fragment>
  #include <fog_fragment>
}`;

function waterMaterial(flow: number, opacity = 0.92) {
  return new THREE.ShaderMaterial({
    vertexShader: waterVert,
    fragmentShader: waterFrag,
    transparent: true,
    fog: true,
    depthWrite: false,
    uniforms: THREE.UniformsUtils.merge([
      THREE.UniformsLib.fog,
      {
        uTime: { value: 0 },
        uDeep: { value: new THREE.Color('#4f6f63') },
        uSky: { value: new THREE.Color('#cfdad3') },
        uSun: { value: new THREE.Vector3(-28, 46, 22) },
        uFlow: { value: flow },
        uOpacity: { value: opacity },
      },
    ]),
  });
}

const fallFrag = /* glsl */ `
#include <common>
#include <fog_pars_fragment>
uniform float uTime;
varying vec3 vWorld; varying vec2 vUv;
float h(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
float vn(vec2 p) { vec2 i = floor(p), f = fract(p); f = f * f * (3.0 - 2.0 * f);
  return mix(mix(h(i), h(i + vec2(1, 0)), f.x), mix(h(i + vec2(0, 1)), h(i + vec2(1, 1)), f.x), f.y); }
void main() {
  float y = vUv.y; // 0 at the lip, 1 at the bottom
  float s = vn(vec2(vUv.x * 14.0, y * 5.0 - uTime * 2.6)) * 0.6 + vn(vec2(vUv.x * 31.0, y * 11.0 - uTime * 4.1)) * 0.4;
  vec3 c = mix(vec3(0.62, 0.74, 0.71), vec3(0.97, 0.97, 0.94), smoothstep(0.35, 0.75, s));
  float side = smoothstep(0.0, 0.2, vUv.x) * smoothstep(1.0, 0.8, vUv.x);
  float a = side * (0.55 + 0.4 * s) * (1.0 - smoothstep(0.6, 1.0, y));
  gl_FragColor = vec4(c, a);
  #include <tonemapping_fragment>
  #include <colorspace_fragment>
  #include <fog_fragment>
}`;

/** A ribbon through centre points, its width across the given side vectors. */
function ribbon(centres: THREE.Vector3[], sides: THREE.Vector3[], widths: number[]) {
  const pos: number[] = [];
  const uv: number[] = [];
  const idx: number[] = [];
  centres.forEach((c, i) => {
    const s = sides[i].clone().multiplyScalar(widths[i] / 2);
    pos.push(c.x - s.x, c.y - s.y, c.z - s.z, c.x + s.x, c.y + s.y, c.z + s.z);
    const u = i / (centres.length - 1);
    uv.push(0, u, 1, u);
    if (i) {
      const a = (i - 1) * 2;
      idx.push(a, a + 1, a + 2, a + 1, a + 3, a + 2);
    }
  });
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute('uv', new THREE.Float32BufferAttribute(uv, 2));
  g.setIndex(idx);
  g.computeVertexNormals();
  return g;
}

/** The lip of the falls, where the stream leaves the island. */
export const LIP = () => new THREE.Vector3(STREAM.b.x - 0.7, streamBed(1) - 0.03, STREAM.b.y + streamMeander(1));

export function Water() {
  const spray = useRef<THREE.Points>(null);
  const { pond, stream, fall, mats, sprayGeo } = useMemo(() => {
    const L = pondY();
    const pond = new THREE.CircleGeometry(POND.r + 0.35, 48);
    pond.rotateX(-Math.PI / 2);
    pond.translate(POND.x, L, POND.z);

    // stream: across-vectors in uv.y, so foam runs along the flow
    const cs: THREE.Vector3[] = [];
    const ss: THREE.Vector3[] = [];
    const ws: number[] = [];
    const N = 40;
    for (let i = 0; i <= N; i++) {
      const t = i / N;
      cs.push(new THREE.Vector3(STREAM.a.x + (STREAM.b.x - 0.7 - STREAM.a.x) * t, streamBed(Math.min(1, t)) - 0.03, STREAM.a.y + streamMeander(t)));
    }
    cs.forEach((_c, i) => {
      const n = cs[Math.min(cs.length - 1, i + 1)].clone().sub(cs[Math.max(0, i - 1)]);
      ss.push(new THREE.Vector3(-n.z, 0, n.x).normalize());
      ws.push(i === 0 ? 1.4 : 0.95);
    });
    // swap uv axes for the stream so the shader's vUv.x runs along it
    const stream = ribbon(cs, ss, ws);
    const suv = stream.attributes.uv as THREE.BufferAttribute;
    for (let i = 0; i < suv.count; i++) suv.setXY(i, suv.getY(i), suv.getX(i));

    // the falls: out from the lip, then straight down into the cloud below
    const lip = LIP();
    const fc: THREE.Vector3[] = [];
    const fs: THREE.Vector3[] = [];
    const fw: number[] = [];
    for (let i = 0; i <= 30; i++) {
      const u = i / 30;
      fc.push(new THREE.Vector3(lip.x - 1.3 * Math.sqrt(u) - u * 0.4, lip.y - u * u * 2 - u * 15, lip.z));
      fs.push(new THREE.Vector3(0, 0, 1));
      fw.push(0.9 + u * 1.3);
    }
    const fall = ribbon(fc, fs, fw);

    const fallMat = new THREE.ShaderMaterial({
      vertexShader: waterVert,
      fragmentShader: fallFrag,
      transparent: true,
      depthWrite: false,
      side: THREE.DoubleSide,
      fog: true,
      uniforms: THREE.UniformsUtils.merge([THREE.UniformsLib.fog, { uTime: { value: 0 } }]),
    });

    const sp = new Float32Array(90 * 3);
    const sprayGeo = new THREE.BufferGeometry();
    sprayGeo.setAttribute('position', new THREE.BufferAttribute(sp, 3));
    return { pond, stream, fall, sprayGeo, mats: { pond: waterMaterial(0.0, 0.9), stream: waterMaterial(1.0, 0.95), fall: fallMat } };
  }, []);

  useFrame((_, dt) => {
    if (!reduceMotion) clock.value += Math.min(dt, 0.05);
    mats.pond.uniforms.uTime.value = clock.value;
    mats.stream.uniforms.uTime.value = clock.value;
    mats.fall.uniforms.uTime.value = clock.value;
    // spray where the water leaves the lip
    const p = sprayGeo.attributes.position as THREE.BufferAttribute;
    const lip = LIP();
    for (let i = 0; i < p.count; i++) {
      const u = (clock.value * 0.6 + i / p.count) % 1;
      const a = i * 2.39996;
      p.setXYZ(i, lip.x - 0.4 - u * 1.4, lip.y - 0.6 - u * 2.4 + Math.sin(a) * 0.2, lip.z + Math.cos(a) * (0.3 + u * 0.9));
    }
    p.needsUpdate = true;
  });

  return (
    <group>
      <mesh geometry={pond} material={mats.pond} renderOrder={2} />
      <mesh geometry={stream} material={mats.stream} renderOrder={2} />
      <mesh geometry={fall} material={mats.fall} renderOrder={3} />
      <points ref={spray} geometry={sprayGeo} frustumCulled={false}>
        <pointsMaterial color="#f6f4ee" size={0.28} transparent opacity={0.55} depthWrite={false} />
      </points>
    </group>
  );
}
