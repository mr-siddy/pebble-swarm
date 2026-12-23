import * as THREE from 'three';

/*
 * Wind for vegetation. One shared clock; each windy material bends its
 * vertices by height above the instance's base, with a phase taken from the
 * instance's world position so neighbouring plants move together like a gust.
 */

export const windClock = { value: 0 };

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

export function windy<M extends THREE.Material>(m: M, amp = 0.08, from = 0): M {
  if (reduceMotion) return m;
  m.onBeforeCompile = (sh) => {
    sh.uniforms.uWind = windClock;
    sh.vertexShader =
      'uniform float uWind;\n' +
      sh.vertexShader.replace(
        '#include <begin_vertex>',
        `#include <begin_vertex>
#ifdef USE_INSTANCING
  vec2 wp = vec2(instanceMatrix[3][0], instanceMatrix[3][2]);
#else
  vec2 wp = vec2(0.0);
#endif
  float bend = max(0.0, position.y - ${from.toFixed(3)});
  float ph = uWind * 1.3 - wp.x * 0.22 + wp.y * 0.13;
  float gust = 0.6 + 0.4 * sin(uWind * 0.37 - wp.x * 0.05);
  transformed.x += (sin(ph) * 0.65 + sin(ph * 2.7 + 1.3) * 0.35) * ${amp.toFixed(3)} * bend * gust;
  transformed.z += cos(ph * 0.83 + 0.4) * ${(amp * 0.55).toFixed(3)} * bend * gust;`,
      );
  };
  m.customProgramCacheKey = () => 'windy' + amp + ':' + from;
  return m;
}
