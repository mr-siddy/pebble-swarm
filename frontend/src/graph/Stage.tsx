import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode, type RefObject } from 'react';
import type { Inset } from './camera';
import { stateAt, type Graph, type GraphNode } from './model';
import { GraphScene, type Signal } from './scene';

/* The canvas with the camera under the hand: drag to move, scroll or pinch to zoom, point at anything to see what it is. */

export interface Hands {
  scene: RefObject<GraphScene | null>;
  /** Called on every frame, and with true when the picture itself changed. */
  watch: (f: (changed: boolean) => void) => () => void;
}

export function useHands(): Hands {
  const scene = useRef<GraphScene | null>(null);
  const watchers = useRef(new Set<(changed: boolean) => void>());
  return useMemo(() => ({
    scene,
    watch: (f) => {
      watchers.current.add(f);
      return () => void watchers.current.delete(f);
    },
    tell: (changed: boolean) => watchers.current.forEach((f) => f(changed)),
  }), []);
}

interface Props {
  hands: Hands;
  graph: Graph;
  t: number;
  inset: Inset;
  picked: string | null;
  /** Only this colour, while someone points at its name. */
  group?: string | null;
  /** Only what hangs from this card. */
  source?: string | null;
  signal?: Signal | null;
  name: string;
  /** null: the empty paper was clicked. */
  onPick: (id: string | null) => void;
  onOpen?: (id: string) => void;
  /** More for the tooltip. */
  tip?: (n: GraphNode) => ReactNode;
}

const STEP = 70;
interface Tip { x: number; y: number; title: string; about?: string; says?: string; extra?: ReactNode }

export function Stage({ hands, graph, t, inset, picked, group, source, signal, name, onPick, onOpen, tip }: Props) {
  const box = useRef<HTMLDivElement>(null);
  const gl = useRef<HTMLCanvasElement>(null);
  const ink = useRef<HTMLCanvasElement>(null);
  const [over, setOver] = useState<string | null>(null);
  const [hint, setHint] = useState<Tip | null>(null);
  const [broken, setBroken] = useState(false);
  const props = useRef({ graph, t });
  props.current = { graph, t };

  useEffect(() => {
    let scene: GraphScene;
    const tell = (hands as Hands & { tell: (c: boolean) => void }).tell;
    try {
      scene = new GraphScene(gl.current!, ink.current!, { frame: () => tell(false), changed: () => tell(true), moved: () => setHint(null) });
    } catch {
      setBroken(true);
      return;
    }
    hands.scene.current = scene;
    const el = box.current!;
    const size = () => scene.resize(el.clientWidth, el.clientHeight);
    const ro = new ResizeObserver(size);
    ro.observe(el);
    size();
    // the page scrolls or zooms itself unless the listener may stop it, which React's cannot
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      const lines = e.deltaMode === 1 ? 16 : 1;
      // a pinch on a trackpad arrives as a scroll with ctrl held
      scene.zoomBy(Math.exp(-Math.max(-240, Math.min(240, e.deltaY * lines)) * (e.ctrlKey ? 0.01 : 0.0022)), { x: e.clientX - r.left, y: e.clientY - r.top });
    };
    el.addEventListener('wheel', wheel, { passive: false });
    void document.fonts?.ready.then(() => scene.wake());
    return () => {
      el.removeEventListener('wheel', wheel);
      ro.disconnect();
      hands.scene.current = null;
      scene.dispose();
    };
  }, [hands]);

  useEffect(() => hands.scene.current?.setInset(inset), [hands, inset.left, inset.right, inset.top, inset.bottom]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => hands.scene.current?.show(graph, t), [hands, graph, t]);
  useEffect(() => {
    if (group) {
      const ids = graph.nodes.filter((n) => stateAt(n, props.current.t)?.group === group).map((n) => n.id);
      return hands.scene.current?.light(ids, picked, true);
    }
    if (source) {
      const ids = graph.boxes.find((b) => b.id === source)?.links.filter((l) => l.at <= props.current.t).map((l) => l.node) ?? [];
      return hands.scene.current?.light(ids, picked, true, source);
    }
    const on = [over, picked].filter((x): x is string => x !== null);
    hands.scene.current?.light(on.length ? [over ?? picked!] : null, picked);
  }, [hands, over, picked, graph, group, source]);
  useEffect(() => {
    if (picked && box.current!.clientWidth > 860) hands.scene.current?.reveal(picked, 364);
  }, [hands, picked]);
  useEffect(() => hands.scene.current?.send(signal ?? null), [hands, signal]);

  /* ---- fingers and mouse ---- */
  const down = useRef(new Map<number, { x: number; y: number }>());
  const drag = useRef({ moved: 0, vx: 0, vy: 0, at: 0 });
  const place = (e: { clientX: number; clientY: number }) => {
    const r = box.current!.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  };
  const point = (e: PointerEvent) => {
    const scene = hands.scene.current;
    if (!scene) return;
    const p = place(e);
    const n = scene.at(p);
    setOver(n?.id ?? null);
    box.current!.style.cursor = n ? 'pointer' : '';
    if (n) {
      const s = stateAt(n, props.current.t);
      setHint({ ...p, title: n.label, about: n.about, says: s?.says, extra: tip?.(n) });
    } else setHint(null);
  };
  const onDown = (e: PointerEvent) => {
    if (e.button !== 0) return;
    box.current!.setPointerCapture(e.pointerId);
    down.current.set(e.pointerId, place(e));
    if (down.current.size === 1) drag.current = { moved: 0, vx: 0, vy: 0, at: e.timeStamp };
  };
  const onMove = (e: PointerEvent) => {
    const scene = hands.scene.current;
    const was = down.current.get(e.pointerId);
    if (!scene) return;
    if (!was) { if (e.pointerType !== 'touch') point(e); return; }
    const p = place(e);
    const d = drag.current;
    if (down.current.size === 2) {
      const other = [...down.current].find(([id]) => id !== e.pointerId)![1];
      const f = Math.hypot(p.x - other.x, p.y - other.y) / Math.max(1, Math.hypot(was.x - other.x, was.y - other.y));
      d.moved += 10;
      scene.pan((p.x - was.x) / 2, (p.y - was.y) / 2);
      scene.zoomBy(f, { x: (p.x + other.x) / 2, y: (p.y + other.y) / 2 });
    } else {
      const dx = p.x - was.x, dy = p.y - was.y;
      d.moved += Math.hypot(dx, dy);
      if (d.moved < 4) return; // still a click
      box.current!.classList.add('held');
      setOver(null);
      setHint(null);
      scene.pan(dx, dy);
      const dt = Math.max(1, e.timeStamp - d.at) / 1000;
      d.vx += (dx / dt - d.vx) * 0.5;
      d.vy += (dy / dt - d.vy) * 0.5;
      d.at = e.timeStamp;
    }
    down.current.set(e.pointerId, p);
  };
  const onUp = (e: PointerEvent) => {
    if (!down.current.delete(e.pointerId)) return;
    box.current!.classList.remove('held');
    const scene = hands.scene.current;
    const d = drag.current;
    if (!scene || down.current.size > 0) return;
    if (d.moved >= 4) {
      if (e.timeStamp - d.at < 60) scene.fling(d.vx, d.vy);
      return;
    }
    if (e.type !== 'pointerup') return;
    const p = place(e);
    const n = scene.at(p);
    onPick(n?.id ?? null);
  };
  const onKey = (e: KeyboardEvent) => {
    const scene = hands.scene.current;
    if (!scene || e.metaKey || e.ctrlKey || e.altKey) return;
    const move = { ArrowLeft: [STEP, 0], ArrowRight: [-STEP, 0], ArrowUp: [0, STEP], ArrowDown: [0, -STEP] }[e.key];
    if (move) scene.pan(move[0], move[1]);
    else if (e.key === '+' || e.key === '=') scene.zoomBy(1.4, undefined, true);
    else if (e.key === '-') scene.zoomBy(1 / 1.4, undefined, true);
    else if (e.key === '0') scene.fit();
    else return;
    e.preventDefault();
  };

  if (broken) return <div className="world-fallback">This browser cannot draw the graph, because WebGL is switched off. The list of swarms works without it.</div>;
  return (
    <div className="g-stage" ref={box} tabIndex={0} role="application" aria-label={`${name}. Arrow keys move, plus and minus zoom, 0 shows everything.`}
      onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onUp}
      onPointerLeave={() => { setOver(null); setHint(null); }} onKeyDown={onKey}
      onDoubleClick={(e) => { const n = hands.scene.current?.at(place(e)); if (n) onOpen?.(n.id); else hands.scene.current?.zoomBy(1.9, place(e), true); }}>
      <canvas ref={gl} aria-hidden="true" />
      <canvas ref={ink} aria-hidden="true" />
      {hint && (
        <div className="g-tip" style={{ left: hint.x, top: hint.y, transform: `translate(${hint.x > (box.current?.clientWidth ?? 0) - 270 ? 'calc(-100% - 14px)' : '16px'}, ${hint.y > (box.current?.clientHeight ?? 0) - 130 ? 'calc(-100% - 8px)' : '14px'})` }}>
          <b>{hint.title}</b>{hint.says && <span>{hint.says}</span>}{hint.about && <small>{hint.about}</small>}{hint.extra}
        </div>
      )}
    </div>
  );
}
