/*
 * Three kinds of mark, each drawn in one call however many there are: circles, curved lines, and the
 * threads from an anchor, which stands still on the screen. All are sharp at every zoom, because their edges are worked out per pixel.
 */

const VIEW = /* glsl */ `
  uniform vec2 uCenter;
  uniform vec2 uSize;
  uniform float uK;
  uniform float uPen;
  vec2 px(vec2 world) { return (world - uCenter) * uK; }
  vec4 clip(vec2 p) { return vec4(p.x / uSize.x * 2.0, -p.y / uSize.y * 2.0, 0.0, 1.0); }
`;

export const circleVertex = /* glsl */ `
  attribute vec4 aCircle; // x, y, radius, alpha
  attribute vec4 aColor;  // colour, 1 if it is a ring
  attribute float aBusy;
  ${VIEW}
  varying vec2 vP;
  varying float vR;
  varying float vAlpha;
  varying vec4 vColor;
  varying float vBusy;
  void main() {
    vR = aCircle.z * uK;
    vAlpha = aCircle.w * smoothstep(0.0, 0.55, vR);
    vR = max(vR, 0.55);
    vColor = aColor;
    vBusy = aBusy;
    float reach = vR + 2.5 + aBusy * (vR * 0.35 + 9.0);
    vP = position.xy * reach;
    gl_Position = aCircle.w <= 0.0 ? vec4(2.0, 2.0, 0.0, 1.0) : clip(px(aCircle.xy) + vP);
  }
`;

export const circleFragment = /* glsl */ `
  precision highp float;
  uniform float uTime;
  uniform vec3 uPaper;
  varying vec2 vP;
  varying float vR;
  varying float vAlpha;
  varying vec4 vColor;
  varying float vBusy;
  void main() {
    float d = length(vP);
    float rim = clamp(vR * 0.12, 0.0, 1.5);                  // the thin light edge around each circle
    float all = 1.0 - smoothstep(vR + rim - 0.6, vR + rim + 0.6, d);
    float body = 1.0 - smoothstep(vR - 0.6, vR + 0.6, d);
    float wall = clamp(vR * 0.24, 1.1, 7.0);
    float hole = vColor.a * (1.0 - smoothstep(vR - wall - 0.6, vR - wall + 0.6, d));
    vec3 c = mix(uPaper, vColor.rgb, body * (1.0 - hole));
    float a = all;
    // working now: a ring that spreads and fades
    float w = fract(uTime * 0.45);
    float at = vR + w * (vR * 0.35 + 8.0);
    float ring = vBusy * (1.0 - w) * 0.75 * (1.0 - smoothstep(0.6, 1.9, abs(d - at)));
    c = mix(vColor.rgb, c, a);
    a = max(a, ring);
    gl_FragColor = vec4(c, a * vAlpha);
  }
`;

export const lineVertex = /* glsl */ `
  attribute vec4 aEnds;    // from, to
  attribute vec4 aBend;    // the two control points
  attribute vec4 aColor;   // colour, alpha
  attribute vec3 aStyle;   // width in pixels, 1 if dotted, how much of it is drawn
  ${VIEW}
  varying float vSide;
  varying float vHalf;
  varying float vAlong;
  varying float vDotted;
  varying vec4 vColor;
  void main() {
    float t = position.x * aStyle.z;
    vec2 a = px(aEnds.xy), b = px(aBend.xy), c = px(aBend.zw), d = px(aEnds.zw);
    float u = 1.0 - t;
    vec2 p = u*u*u*a + 3.0*u*u*t*b + 3.0*u*t*t*c + t*t*t*d;
    vec2 v = 3.0*u*u*(b-a) + 6.0*u*t*(c-b) + 3.0*t*t*(d-c);
    vec2 n = normalize(vec2(-v.y, v.x) + 1e-5);
    float thick = aStyle.x * uPen;
    float w = max(thick, 1.0);
    vHalf = w * 0.5;
    vSide = position.y * (vHalf + 0.75);
    vAlong = t * 0.5 * (length(d - a) + length(b - a) + length(c - b) + length(d - c));
    vDotted = aStyle.y;
    vColor = vec4(aColor.rgb, aColor.a * min(thick, 1.0)); // thinner than a pixel: paler instead
    gl_Position = aColor.a <= 0.0 || aStyle.z <= 0.0 ? vec4(2.0, 2.0, 0.0, 1.0) : clip(p + n * vSide);
  }
`;

export const lineFragment = /* glsl */ `
  precision highp float;
  varying float vSide;
  varying float vHalf;
  varying float vAlong;
  varying float vDotted;
  varying vec4 vColor;
  void main() {
    float a = 1.0 - smoothstep(vHalf - 0.25, vHalf + 0.75, abs(vSide));
    if (vDotted > 0.5) {
      float gap = vHalf * 2.0 + 3.6;
      vec2 q = vec2((fract(vAlong / gap) - 0.5) * gap, vSide);
      a = 1.0 - smoothstep(vHalf - 0.4, vHalf + 0.6, length(q));
    }
    gl_FragColor = vec4(vColor.rgb, vColor.a * a);
  }
`;

export const HOMES = 32;
export const threadVertex = /* glsl */ `
  attribute vec3 aFrom;    // which anchor, how far along it, 0 from a bar, 1 from the side of a card, 2 from its top
  attribute vec3 aTo;      // the circle, and how much of the thread is drawn
  attribute vec4 aColor;
  uniform vec4 uHome[${HOMES}]; // of each anchor, in pixels of the screen: where it starts, and how far it reaches
  uniform float uVeil;
  ${VIEW}
  varying float vSide;
  varying float vHalf;
  varying float vAlong;
  varying float vDotted;
  varying vec4 vColor;
  void main() {
    float t = position.x * aTo.z;
    vec4 home = uHome[int(aFrom.x + 0.5)];
    vec2 a = home.xy + home.zw * aFrom.y - uSize * 0.5, d = px(aTo.xy), e = d - a;
    // straight off the anchor, then over to the circle
    vec2 b = a + (aFrom.z == 1.0 ? vec2(max(e.x * 0.5, 30.0), 0.0) : vec2(0.0, e.y * 0.52));
    vec2 c = d - (aFrom.z == 1.0 ? vec2(e.x * 0.22, e.y * 0.55) : vec2(e.x * 0.1, e.y * 0.46));
    float u = 1.0 - t;
    vec2 p = u*u*u*a + 3.0*u*u*t*b + 3.0*u*t*t*c + t*t*t*d;
    vec2 v = 3.0*u*u*(b-a) + 6.0*u*t*(c-b) + 3.0*t*t*(d-c);
    vec2 n = normalize(vec2(-v.y, v.x) + 1e-5);
    vHalf = 0.5;
    vSide = position.y * 1.25;
    vAlong = 0.0;
    vDotted = 0.0;
    // what is above the bars has no thread
    float below = aFrom.z == 0.0 ? smoothstep(0.0, 50.0, e.y) : 1.0;
    float alpha = aColor.a * uVeil * below;
    vColor = vec4(aColor.rgb, alpha * mix(1.0, 0.5, t));
    gl_Position = alpha <= 0.0 || aTo.z <= 0.0 ? vec4(2.0, 2.0, 0.0, 1.0) : clip(p + n * vSide);
  }
`;
