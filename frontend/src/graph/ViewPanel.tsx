import { useEffect, useMemo, useRef, useState, type PointerEvent, type ReactNode } from 'react';
import { toWorld } from './camera';
import type { Graph } from './model';
import type { Hands } from './Stage';

/*
 * The view panel: the whole picture in small, with a frame around what is on the screen. Drag the
 * frame to look elsewhere. Below it the zoom, and a search that flies to what it finds.
 */

const W = 250, H = 140, PAD = 8;
const KEY = 'swarm-graph-panel';

function Overview({ hands }: { hands: Hands }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const small = useRef({ k: 1, x: 0, y: 0 });
  useEffect(() => {
    const canvas = ref.current!;
    const pen = canvas.getContext('2d')!;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = W * dpr;
    canvas.height = H * dpr;
    const picture = document.createElement('canvas');
    picture.width = canvas.width;
    picture.height = canvas.height;
    const p = picture.getContext('2d')!;
    let stale = true;
    let drawn = 0;
    const paint = () => {
      const s = hands.scene.current!;
      const b = s.bounds;
      const k = Math.min((W - PAD * 2) / (b.x1 - b.x0), (H - PAD * 2) / (b.y1 - b.y0));
      const at = (small.current = { k, x: W / 2 - ((b.x0 + b.x1) / 2) * k, y: H / 2 - ((b.y0 + b.y1) / 2) * k });
      p.setTransform(dpr, 0, 0, dpr, 0, 0);
      p.clearRect(0, 0, W, H);
      p.fillStyle = '#dedbd4';
      for (const x of s.boxes) if (x.count > 0) p.fillRect(at.x + (x.tx - x.w / 2) * k, at.y + (x.ty - x.h / 2) * k, x.w * k, x.h * k);
      for (const d of s.dots) {
        if (d.tr <= 0) continue;
        p.fillStyle = `#${d.tc.getHexString('srgb-linear')}`;
        const r = Math.max(0.6, d.node.r * k);
        p.beginPath();
        p.arc(at.x + d.tx * k, at.y + d.ty * k, r, 0, 7);
        p.fill();
      }
    };
    const draw = (changed: boolean) => {
      const s = hands.scene.current;
      if (!s) return;
      stale ||= changed;
      const now = performance.now();
      if (stale && now - drawn > 120) { paint(); stale = false; drawn = now; }
      pen.setTransform(1, 0, 0, 1, 0, 0);
      pen.clearRect(0, 0, canvas.width, canvas.height);
      pen.drawImage(picture, 0, 0);
      pen.setTransform(dpr, 0, 0, dpr, 0, 0);
      const a = toWorld(s.cam, s.size, { x: 0, y: 0 }), z = toWorld(s.cam, s.size, { x: s.size.w, y: s.size.h });
      const { k, x, y } = small.current;
      const x0 = Math.max(1, a.x * k + x), y0 = Math.max(1, a.y * k + y), x1 = Math.min(W - 1, z.x * k + x), y1 = Math.min(H - 1, z.y * k + y);
      pen.fillStyle = '#1c1a1712';
      pen.beginPath();
      pen.rect(0, 0, W, H);
      pen.rect(x0, y0, x1 - x0, y1 - y0);
      pen.fill('evenodd');
      pen.strokeStyle = '#1c1a17';
      pen.lineWidth = 1.5;
      pen.strokeRect(x0, y0, x1 - x0, y1 - y0);
    };
    draw(true);
    return hands.watch(draw);
  }, [hands]);
  const to = (e: PointerEvent) => {
    const r = ref.current!.getBoundingClientRect();
    const { k, x, y } = small.current;
    hands.scene.current?.center({ x: ((e.clientX - r.left) * (W / r.width) - x) / k, y: ((e.clientY - r.top) * (H / r.height) - y) / k });
  };
  return (
    <canvas ref={ref} className="g-over" style={{ aspectRatio: `${W} / ${H}` }} aria-hidden="true"
      onPointerDown={(e) => { ref.current!.setPointerCapture(e.pointerId); to(e); }}
      onPointerMove={(e) => { if (ref.current!.hasPointerCapture(e.pointerId)) to(e); }} />
  );
}

function Zoom({ hands }: { hands: Hands }) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => hands.watch(() => {
    const s = hands.scene.current;
    if (s && ref.current && document.activeElement !== ref.current) ref.current.value = String(s.zoom());
  }), [hands]);
  return (
    <div className="g-zoom">
      <button onClick={() => hands.scene.current?.zoomBy(1 / 1.6, undefined, true)} aria-label="Zoom out" title="Zoom out">−</button>
      <input ref={ref} type="range" min={0} max={1} step={0.005} defaultValue={0} aria-label="Zoom" onChange={(e) => hands.scene.current?.setZoom(+e.target.value)} onPointerUp={(e) => e.currentTarget.blur()} />
      <button onClick={() => hands.scene.current?.zoomBy(1.6, undefined, true)} aria-label="Zoom in" title="Zoom in">+</button>
      <button className="g-all" onClick={() => hands.scene.current?.fit()} title="Show everything (0)">Show all</button>
    </div>
  );
}

function Find({ graph, onPick, what }: { graph: Graph; onPick: (id: string) => void; what: string }) {
  const [q, setQ] = useState('');
  const named = useMemo(() => graph.nodes.filter((n) => !n.dot), [graph]);
  const found = useMemo(() => {
    const s = q.trim().toLowerCase();
    return s ? named.filter((n) => n.label.toLowerCase().includes(s)).slice(-6).reverse() : [];
  }, [named, q]);
  const take = (id: string) => { setQ(''); onPick(id); };
  return (
    <form className="g-find" onSubmit={(e) => { e.preventDefault(); if (found[0]) take(found[0].id); }}>
      <input type="search" value={q} placeholder={`Find ${what}`} aria-label={`Find ${what}`} onChange={(e) => setQ(e.target.value)} />
      {q.trim() && <ul>{found.length ? found.map((n) => <li key={n.id}><button type="button" onClick={() => take(n.id)}><b>{n.label}</b><small>{n.states.at(-1)!.says ?? n.about}</small></button></li>) : <li><small>Nothing with that name</small></li>}</ul>}
    </form>
  );
}

const stored = () => { try { return localStorage.getItem(KEY); } catch { return null; } };
const narrow = () => typeof matchMedia !== 'undefined' && matchMedia('(max-width: 860px)').matches;
/** Open or shut, remembered. */
export function usePanel() {
  const [open, set] = useState(() => (stored() ? stored() === 'open' : !narrow()));
  const setOpen = (v: boolean) => {
    set(v);
    try { localStorage.setItem(KEY, v ? 'open' : 'shut'); } catch { /* it just will not be remembered */ }
  };
  return { open, setOpen };
}

export function ViewPanel({ hands, graph, onFind, what, panel, children }: { hands: Hands; graph: Graph; onFind: (id: string) => void; what: string; panel: ReturnType<typeof usePanel>; children?: ReactNode }) {
  if (!panel.open) return <button className="minimap-open g-open" onClick={() => panel.setOpen(true)}>View</button>;
  return (
    <section className="g-panel" aria-label="View">
      <Overview hands={hands} />
      <div className="g-side">
      <header><b>View</b><button onClick={() => panel.setOpen(false)} aria-label="Hide the view panel" title="Hide">×</button></header>
      <Zoom hands={hands} />
      <Find graph={graph} onPick={onFind} what={what} />
      {children}
      </div>
    </section>
  );
}
