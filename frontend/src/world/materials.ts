import * as THREE from 'three';

/*
 * Shared shaders. One flat-lit material for terrain, landforms, racks and
 * graders so everything takes the same light; one point shader for grains;
 * one for lease arcs and one for the pulses that travel along them.
 * Grains and pulses animate entirely in the vertex shader: the CPU does no
 * per-frame work for them, which is what lets a million of them stay smooth.
 */

export const PALETTE = {
  bg: new THREE.Color('#ece6d8'),
  sand: new THREE.Color('#e9dfc4'),
  ink: new THREE.Color('#2b2720'),
  public: new THREE.Color('#6b8e4e'),
  managed: new THREE.Color('#3f7f86'),
  sealed: new THREE.Color('#6a4634'),
  owner: new THREE.Color('#bf8726'),
  bad: new THREE.Color('#a63a2b'),
  warn: new THREE.Color('#c5741a'),
  active: new THREE.Color('#fbf6e6'),
  parked: new THREE.Color('#3a352c'),
  muted: new THREE.Color('#988e76'),
};

const LIGHT = /* glsl */ `
  uniform vec3 uBg;
  uniform float uFogNear;
  uniform float uFogFar;
  vec3 shade(vec3 col, vec3 n, float dist) {
    vec3 sun = normalize(vec3(-6.0, 12.0, 7.0));
    float ndl = max(dot(normalize(n), sun), 0.0);
    vec3 c = col * (0.64 + vec3(0.5, 0.48, 0.43) * ndl);
    float f = smoothstep(uFogNear, uFogFar, dist) * 0.55;
    return mix(c, uBg, f);
  }
`;

export const fogUniforms = {
  uBg: { value: PALETTE.bg },
  uFogNear: { value: 60 },
  uFogFar: { value: 220 },
};

/**
 * Flat-lit surface. Per-vertex colour in `aCol`; where `aPlinth` is 1 the
 * colour comes from the instance colour instead (the swarm's trust policy).
 * `aDim` per instance fades the surface toward sand: how a lens says
 * "not yours" without hiding the shape.
 */
export function litMaterial(instanced: boolean): THREE.ShaderMaterial {
  return new THREE.ShaderMaterial({
    defines: instanced ? { INST: '' } : {},
    uniforms: { ...fogUniforms, uSand: { value: PALETTE.sand } },
    vertexShader: /* glsl */ `
      attribute vec3 aCol;
      attribute float aPlinth;
      #ifdef INST
      attribute float aDim;
      #endif
      uniform vec3 uSand;
      varying vec3 vCol;
      varying vec3 vN;
      varying float vDist;
      void main() {
        vec3 c = aCol;
        mat4 m = modelMatrix;
        #ifdef INST
          c = mix(aCol, instanceColor, aPlinth);
          c = mix(c, uSand, aDim);
          m = modelMatrix * instanceMatrix;
        #endif
        vCol = c;
        vN = mat3(m) * normal;
        vec4 wp = m * vec4(position, 1.0);
        vec4 mv = viewMatrix * wp;
        vDist = -mv.z;
        gl_Position = projectionMatrix * mv;
      }
    `,
    fragmentShader: /* glsl */ `
      ${LIGHT}
      varying vec3 vCol;
      varying vec3 vN;
      varying float vDist;
      void main() {
        gl_FragColor = vec4(shade(vCol, vN, vDist), 1.0);
      }
    `,
    side: THREE.DoubleSide,
  });
}

/*
 * Grains. aInfo = (state, class, seed, swarm index)
 *   state: 0 parked, 1 active, 2 fenced
 *   class: 0 the viewer's own swarm, 1 another tenant's open swarm, 2 sealed or owner-only
 * uLens: 0 requester, 1 contributor, 2 operator
 * Whether a grain shows its state is decided here, per pixel, from the lens:
 * a requester never sees another tenant's agents individually.
 */
export function grainMaterial(): THREE.ShaderMaterial {
  return new THREE.ShaderMaterial({
    uniforms: {
      ...fogUniforms,
      uTime: { value: 0 },
      uPx: { value: 600 },
      uSize: { value: 0.03 },
      uFocus: { value: -1 },
      uSkipFocus: { value: 1 },
      uLens: { value: 0 },
      uActive: { value: PALETTE.active },
      uParked: { value: PALETTE.parked },
      uFenced: { value: PALETTE.bad },
      uMuted: { value: PALETTE.muted },
      uMotion: { value: 1 },
      uLift: { value: 0 },
    },
    vertexShader: /* glsl */ `
      attribute vec4 aInfo;
      attribute vec2 aLift; // (top of landform, queue pressure)
      uniform float uTime, uPx, uSize, uFocus, uSkipFocus, uLens, uMotion, uLift;
      uniform vec3 uActive, uParked, uFenced, uMuted;
      varying vec3 vCol;
      varying float vDist;
      void main() {
        float state = aInfo.x, cls = aInfo.y, seed = aInfo.z, sw = aInfo.w;
        if (uSkipFocus > 0.5 && abs(sw - uFocus) < 0.5) {
          gl_Position = vec4(2.0, 2.0, 2.0, 1.0);
          gl_PointSize = 0.0;
          return;
        }
        bool showState = (cls < 0.5 && abs(uLens - 1.0) > 0.5) || (cls > 0.5 && cls < 1.5 && uLens > 1.5);
        vec3 p = position;
        p.y += aLift.x * (1.0 + uLift * aLift.y);
        float sz = 0.85;
        vec3 c = uMuted;
        if (showState) {
          if (state > 1.5) { c = uFenced; sz = 1.25 + 0.35 * sin(uTime * 5.0 + seed * 20.0) * uMotion; }
          else if (state > 0.5) { c = uActive; sz = 1.15; p.y += 0.006 * (1.0 + sin(uTime * 2.6 + seed * 40.0)) * uMotion; }
          else { c = uParked; sz = 0.8; }
        }
        vCol = c;
        vec4 mv = modelViewMatrix * vec4(p, 1.0);
        vDist = -mv.z;
        gl_PointSize = clamp(uSize * sz * uPx / vDist, 1.1, 14.0);
        gl_Position = projectionMatrix * mv;
      }
    `,
    fragmentShader: /* glsl */ `
      ${LIGHT}
      varying vec3 vCol;
      varying float vDist;
      void main() {
        vec2 q = gl_PointCoord - 0.5;
        float d = length(q);
        if (d > 0.5) discard;
        float lit = 1.0 - smoothstep(0.0, 0.5, length(q - vec2(-0.12, -0.14))) * 0.35;
        gl_FragColor = vec4(shade(vCol * lit * 1.18, vec3(0.0, 1.0, 0.0), vDist), 1.0);
      }
    `,
  });
}

/*
 * Lease arcs. aCls: 0 from the viewer's swarm, 1 other tenants, 2 served by the viewer's machines, 3 grading.
 */
export function arcMaterial(): THREE.ShaderMaterial {
  return new THREE.ShaderMaterial({
    uniforms: { uLens: { value: 0 }, uSel: { value: -1 } },
    vertexShader: /* glsl */ `
      attribute vec3 aColor;
      attribute vec2 aMeta; // (class, swarm index)
      uniform float uLens, uSel;
      varying vec3 vCol;
      varying float vA;
      void main() {
        float cls = aMeta.x;
        float a = 0.05;
        if (uLens < 0.5) a = cls < 0.5 ? 0.9 : 0.0; // a requester sees only their own leases
        else if (uLens < 1.5) a = cls > 1.5 && cls < 2.5 ? 0.95 : 0.05;
        else a = cls > 2.5 ? 0.22 : 0.07;
        if (abs(aMeta.y - uSel) < 0.5) a = 1.0;
        vA = a;
        vCol = aColor;
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
      }
    `,
    fragmentShader: /* glsl */ `
      varying vec3 vCol;
      varying float vA;
      void main() { gl_FragColor = vec4(vCol, vA); }
    `,
    transparent: true,
    depthWrite: false,
  });
}

export function pulseMaterial(): THREE.ShaderMaterial {
  return new THREE.ShaderMaterial({
    uniforms: { uTime: { value: 0 }, uLens: { value: 0 }, uSel: { value: -1 }, uPx: { value: 600 }, uMotion: { value: 1 } },
    vertexShader: /* glsl */ `
      attribute vec3 aP0;
      attribute vec3 aP1;
      attribute vec3 aP2;
      attribute vec4 aPh; // (phase, speed, class, swarm index)
      uniform float uTime, uLens, uSel, uPx, uMotion;
      varying float vA;
      void main() {
        float cls = aPh.z;
        bool on = uLens < 0.5 ? cls < 0.5 : (uLens < 1.5 ? (cls > 1.5 && cls < 2.5) : true);
        if (abs(aPh.w - uSel) < 0.5) on = true;
        if (!on) { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); gl_PointSize = 0.0; return; }
        float u = uMotion > 0.5 ? fract(uTime * aPh.y + aPh.x) : aPh.x;
        float v = 1.0 - u;
        vec3 p = v * v * aP0 + 2.0 * v * u * aP1 + u * u * aP2;
        vec4 mv = modelViewMatrix * vec4(p, 1.0);
        vA = smoothstep(0.0, 0.08, u) * smoothstep(1.0, 0.9, u);
        gl_PointSize = clamp(0.16 * uPx / -mv.z, 2.0, 7.0);
        gl_Position = projectionMatrix * mv;
      }
    `,
    fragmentShader: /* glsl */ `
      varying float vA;
      void main() {
        if (length(gl_PointCoord - 0.5) > 0.5) discard;
        gl_FragColor = vec4(0.17, 0.15, 0.13, vA);
      }
    `,
    transparent: true,
    depthWrite: false,
  });
}
