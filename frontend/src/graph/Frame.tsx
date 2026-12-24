import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { Inset } from './camera';
import type { Hands } from './Stage';

/* What stands around both graphs: the title, and the key to the marks. The key to the colours is in Anchors.tsx. */

export function useWide(px = 861) {
  const [wide, setWide] = useState(() => matchMedia(`(min-width: ${px}px)`).matches);
  useEffect(() => {
    const q = matchMedia(`(min-width: ${px}px)`);
    const on = () => setWide(q.matches);
    q.addEventListener('change', on);
    return () => q.removeEventListener('change', on);
  }, [px]);
  return wide;
}

/** What the title, the panel, the bars and the time bar leave free, and where the names on the bars begin. */
export function useInset(open: boolean, tall: boolean, cards: boolean): { inset: Inset; top: number } {
  const wide = useWide(), roomy = useWide(1240);
  const panel = open && wide;
  return useMemo(() => {
    const top = panel ? 184 : wide ? 148 : 124;
    return { top, inset: { left: !wide ? 14 : cards && !roomy ? 170 : 26, right: wide ? 26 : 14, top: top + 74, bottom: (tall ? 158 : 124) - (wide ? 6 : 0) } };
  }, [panel, tall, wide, roomy, cards]);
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

export type Mark = 'solid' | 'fan' | 'big' | 'ring' | 'busy' | 'dot';
/** What the marks mean. The colours are named on the bars. */
export function Legend({ marks }: { marks: [Mark, string][] }) {
  return <ul className="g-legend" aria-label="Marks">{marks.map(([k, text]) => <li key={k}><i className={'k-' + k} aria-hidden="true" />{text}</li>)}</ul>;
}
