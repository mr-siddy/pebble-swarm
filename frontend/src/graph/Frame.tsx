import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { Inset } from './camera';
import { groupCounts, type Graph, type GraphNode } from './model';
import type { Hands } from './Stage';

/* What stands around both graphs: the title, and the key to the marks. */

export function useWide() {
  const [wide, setWide] = useState(() => matchMedia('(min-width: 861px)').matches);
  useEffect(() => {
    const q = matchMedia('(min-width: 861px)');
    const on = () => setWide(q.matches);
    q.addEventListener('change', on);
    return () => q.removeEventListener('change', on);
  }, []);
  return wide;
}

/** What the title, the panel and the time bar leave free. */
export function useInset(open: boolean, tall: boolean): Inset {
  const wide = useWide();
  const panel = open && wide;
  return useMemo(() => ({ left: wide ? 26 : 14, right: wide ? 26 : 14, top: panel ? 196 : wide ? 160 : 128, bottom: (tall ? 158 : 124) + (wide ? 0 : 24) }), [panel, tall, wide]);
}

/** Over the picture while all of it is in view; out of the way once you zoom in. */
export function Title({ hands, title, lead, explain, banner }: { hands: Hands; title: string; lead: string; explain: string; banner?: ReactNode }) {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => hands.watch(() => {
    const s = hands.scene.current;
    ref.current?.classList.toggle('away', !!s && s.zoom() > 0.1);
  }), [hands]);
  return (
    <header className="g-title" ref={ref}>
      <h1>{title}</h1>
      <div><p className="g-lead">{lead}</p><p>{explain}</p></div>
      {banner && <p className="g-banner">{banner}</p>}
    </header>
  );
}

export type Mark = 'solid' | 'dotted' | 'big' | 'ring' | 'busy' | 'dot';
/** What the colours and the marks mean. Pointing at a colour shows only its circles. */
export function Legend({ marks, graph, t, count, onGroup }: { marks: [Mark, string][]; graph: Graph; t: number; count?: (n: GraphNode) => boolean; onGroup: (id: string | null) => void }) {
  const all = useMemo(() => groupCounts(graph, t), [graph, t]);
  const shown = useMemo(() => (count ? groupCounts(graph, t, count) : null), [graph, t]); // eslint-disable-line react-hooks/exhaustive-deps
  return <div className="g-legend"><ul className="g-key" aria-label="Colours">{graph.groups.filter((x) => all.get(x.id)).map((x) => (
    <li key={x.id}><button onPointerEnter={() => onGroup(x.id)} onPointerLeave={() => onGroup(null)} onFocus={() => onGroup(x.id)} onBlur={() => onGroup(null)}><i style={{ background: x.color }} aria-hidden="true" />{x.name}{shown && <span className="num">{shown.get(x.id)!.toLocaleString('en-US')}</span>}</button></li>
  ))}</ul><ul aria-label="Marks">{marks.map(([k, text]) => <li key={k}><i className={'k-' + k} aria-hidden="true" />{text}</li>)}</ul></div>;
}
