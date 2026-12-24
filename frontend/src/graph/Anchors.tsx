import { useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import { CARDS, type Rail } from './rail';
import { useWide } from './Frame';
import { groupCounts, type Graph } from './model';
import type { Hands } from './Stage';

/*
 * The names on the anchors. The scene draws the threads and says where each bar is; this writes
 * the names there, as buttons: pointing at one shows only what hangs from it.
 */

const FONT = '"IBM Plex Sans", sans-serif';
let pen: CanvasRenderingContext2D | null = null;
const wide = (font: string, text: string) => {
  pen ??= document.createElement('canvas').getContext('2d')!;
  pen.font = `${font} ${FONT}`;
  return pen.measureText(text).width;
};
const num = (n: number) => n.toLocaleString('en-US');

export function Anchors({ hands, graph, t, top, panel, counted = true, onGroup, onSource, onOpen }: {
  hands: Hands; graph: Graph; t: number;
  /** Where the names stand while everything is in view. */
  top: number;
  panel: boolean; counted?: boolean;
  onGroup: (id: string | null) => void; onSource: (id: string | null) => void; onOpen?: (id: string) => void;
}) {
  const row = useRef<HTMLUListElement>(null);
  const cards = useRef<HTMLUListElement>(null);
  const large = useWide();
  const counts = useMemo(() => groupCounts(graph, t, (n) => !n.part), [graph, t]);
  const groups = graph.groups.filter((g) => counts.get(g.id));
  const sources = useMemo(() => graph.boxes.filter((b) => b.links.some((l) => l.at <= t)), [graph, t]);
  const shown = sources.slice(0, CARDS);

  // how wide each name is, and the two places of the row: under the title, and at the very top once zoomed in
  useLayoutEffect(() => {
    const measure = () => {
      const least = new Map(graph.groups.map((g) => {
        const name = wide(large ? '500 14px' : '500 12px', g.name) + 2, n = counted ? wide(large ? '400 14px' : '400 11.5px', num(graph.nodes.length)) : 0;
        return [g.id, large ? name + n + 7 : Math.max(name, n)];
      }));
      const w = row.current!.parentElement!.clientWidth, side = large ? 26 : 14, tall = large ? 29 : counted ? 38 : 23;
      const full: Rail = { x: side, w: w - side * 2, y: top + tall };
      const near: Rail = { x: side, w: w - side - (large && panel ? 548 : 92), y: 14 + tall };
      hands.scene.current?.setRail(full, near, least);
    };
    measure();
    void document.fonts?.ready.then(measure);
    const ro = new ResizeObserver(measure);
    ro.observe(row.current!.parentElement!);
    return () => ro.disconnect();
  }, [hands, graph, large, top, panel, counted]);

  useLayoutEffect(() => {
    const list = cards.current;
    const tell = () => {
      const at = new Map<string, [number, number, number, number]>();
      if (list) for (const el of list.querySelectorAll<HTMLElement>('[data-source]')) at.set(el.dataset.source!, [list.offsetLeft + el.offsetLeft, list.offsetTop + el.offsetTop, el.offsetWidth, el.offsetHeight]);
      hands.scene.current?.setCards(at, large);
    };
    tell();
    if (!list) return;
    const ro = new ResizeObserver(tell);
    ro.observe(list);
    ro.observe(list.parentElement!);
    return () => ro.disconnect();
  }, [hands, large, shown.map((s) => s.id).join('\n')]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const place = () => {
      const s = hands.scene.current;
      if (!s || !row.current) return;
      row.current.classList.toggle('near', s.nearRail);
      for (const el of row.current.children as Iterable<HTMLElement> & HTMLCollection) {
        const b = s.bars.find((x) => x.id === (el as HTMLElement).dataset.group);
        if (!b) continue;
        (el as HTMLElement).style.transform = `translate(${b.x.toFixed(1)}px, ${s.rail.y.toFixed(1)}px) translateY(-100%)`;
        (el as HTMLElement).style.width = `${b.w.toFixed(1)}px`;
      }
    };
    place();
    return hands.watch(place);
  }, [hands]);

  const over = (f: (id: string | null) => void, id: string) => ({ onPointerEnter: () => f(id), onPointerLeave: () => f(null), onFocus: () => f(id), onBlur: () => f(null) });
  return (
    <>
      <ul className="g-bars" ref={row} aria-label="Colours">{groups.map((g) => (
        <li key={g.id} data-group={g.id} style={{ width: 0 }}>
          <button title={g.name} {...over(onGroup, g.id)}><span>{g.name}</span>{counted && <span className="num">{num(counts.get(g.id)!)}</span>}<i style={{ background: g.color }} aria-hidden="true" /></button>
        </li>
      ))}</ul>
      {shown.length > 0 && (
        <ul className="g-cards" ref={cards} aria-label="What they run on">
          {shown.map((b) => <li key={b.id} data-source={b.id}><button {...over(onSource, b.id)} onClick={() => onOpen?.(b.id)} title={`${b.title}, ${b.says}`}><b>{b.title}</b><small>{b.says}</small></button></li>)}
          {sources.length > CARDS && <li className="g-rest">and {sources.length - CARDS} more</li>}
        </ul>
      )}
    </>
  );
}
