import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { plain, statusAt, whoName, type Hub } from '../data/model';
import { clock } from '../lib/format';
import { useStore, type Selection } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { GlyphShape } from '../views/parts';
import { openThing } from './focus';
import { CIRCLE, mapPlaces, PILL, route, SHEET, toSheet } from './mapLayout';
import { useSteps } from './Overlay';
import { setMapInset, view } from './Rig';

/*
 * The flat map in the corner: who is talking to whom, at the moment the timeline shows. Everything
 * on it opens like it does in the world, and a marker shows where the camera is looking.
 */

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
const STEP_HUB: Record<string, Hub> = { task: 'ctl', tests: 'sandbox', grade: 'grader', result: 'grader' };
const TONE: Record<string, string> = { now: 'var(--managed)', ok: 'var(--ok)', bad: 'var(--bad)', warn: 'var(--warn)' };

function Hit({ name, sel, className, children }: { name: string; sel: Selection; className?: string; children: ReactNode }) {
  const open = () => openThing(sel);
  return (
    <g className={'mm-hit ' + (className ?? '')} role="button" tabIndex={0} aria-label={name} onClick={open}
      onKeyDown={(e: KeyboardEvent) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); } }}>
      <title>{name}</title>
      {children}
    </g>
  );
}

function Sheet({ big }: { big: boolean }) {
  const { m, msg, t } = useSwarm();
  const at = useMemo(() => mapPlaces(m), [m]);
  const steps = useSteps();
  const sel = useStore((s) => s.sel);
  const cur = m.messages[msg];
  const color = m.kinds[cur.kind].color;
  const now = route(at, cur);
  const past = useMemo(() => [...new Set(m.messages.slice(0, msg).map((x) => route(at, x)))], [m, at, msg]);
  const eye = useRef<SVGGElement>(null);
  const openHub = sel?.kind === 'service' ? sel.id : sel?.kind === 'step' ? STEP_HUB[sel.id] : undefined;
  const isOn = (kind: string, id: string) => sel?.kind === kind && 'id' in sel && sel.id === id;
  const px = big ? 7.4 : 10.5;

  useEffect(() => {
    let id = 0;
    const tick = () => {
      const [x, y] = toSheet(m, at, view.tx, view.tz);
      eye.current?.setAttribute('transform', `translate(${x.toFixed(1)} ${y.toFixed(1)}) rotate(${((-view.az * 180) / Math.PI).toFixed(1)})`);
      id = requestAnimationFrame(tick);
    };
    tick();
    return () => cancelAnimationFrame(id);
  }, [m, at]);

  return (
    <svg className="mm-sheet" viewBox={`0 0 ${SHEET.w} ${SHEET.h}`} role="group" aria-label={`Map of ${m.name}: ${whoName(m, cur.from)} to ${whoName(m, cur.to)}`} fontSize={px}>
      <defs>
        <marker id="mm-tip" viewBox="0 0 10 10" refX={8} refY={5} markerWidth={4.5} markerHeight={4.5} orient="auto"><path d="M0 0L10 5L0 10z" fill={color} /></marker>
      </defs>
      <circle cx={CIRCLE.x} cy={CIRCLE.y} r={CIRCLE.r} fill="#cfdab4" stroke="var(--public)" strokeWidth={1.5} />
      {m.lanes.map((l) => {
        const [x, y] = at.lanes.get(l.id)!;
        return (
          <Hit key={l.id} name={l.name} sel={{ kind: 'community', id: l.id }}>
            <circle className="mm-shape" cx={x} cy={y} r={at.r} fill={l.chosen ? '#e2e9cd' : '#cfdab4'} stroke={isOn('community', l.id) ? 'var(--ink)' : 'var(--public)'} strokeWidth={isOn('community', l.id) ? 2.5 : 1.2} strokeDasharray={l.chosen ? undefined : '3 3'} />
            <text x={x} y={y - at.r + 15} textAnchor="middle" fontWeight={500}>{l.name}</text>
          </Hit>
        );
      })}
      <g ref={eye} className="mm-eye"><path d="M0 22L-13 -8Q0 -15 13 -8Z" /></g>
      <g fill="none" stroke="var(--ink)" strokeWidth={0.8} opacity={0.22}>{past.map((d) => <path key={d} d={d} />)}</g>
      <path d={now} fill="none" stroke={color} strokeWidth={2.4} markerEnd="url(#mm-tip)" strokeDasharray={cur.kind === 'fence' ? '4 3' : undefined} />
      {m.hubs.map((id) => {
        const [x, y] = at.hubs[id];
        const board = id === 'board';
        const state = steps.find((s) => (id === 'sandbox' && s.id === 'tests') || (id === 'grader' && s.id === 'grade'))?.state;
        const on = openHub === id;
        return (
          <Hit key={id} name={m.services[id].name} sel={{ kind: 'service', id }}>
            <rect className="mm-shape" x={x - PILL.w / 2} y={y - PILL.h / 2} width={PILL.w} height={PILL.h} rx={board ? 9.5 : 4} fill={board ? 'var(--surface)' : on ? 'var(--accent)' : 'var(--ink)'} stroke={on && !board ? 'var(--public)' : 'var(--ink)'} strokeWidth={on ? 2.5 : 1} />
            <text x={x} y={y + px * 0.35} textAnchor="middle" fontWeight={500} style={{ fill: board ? 'var(--ink)' : 'var(--surface)' }}>{m.services[id].name}</text>
            {state && TONE[state] && <circle cx={x + PILL.w / 2 - 1} cy={y - PILL.h / 2 + 1} r={4.5} fill={TONE[state]} stroke="var(--surface)" strokeWidth={1.5} className={state === 'now' ? 'pulse' : undefined} />}
          </Hit>
        );
      })}
      {m.agents.map((a) => {
        const { p: [x, y], k } = at.agents.get(a.id)!;
        const st = statusAt(m, a, t);
        const name = whoName(m, a.id);
        return (
          <Hit key={a.id} name={`${name}, ${st === 'active' ? 'working' : st === 'fenced' ? 'stopped' : st === 'absent' ? 'not started' : 'finished'}`} sel={{ kind: 'agent', id: a.id }} className={st === 'absent' ? 'mm-absent' : ''}>
            <circle className="mm-shape" cx={x} cy={y} r={10 * k} fill="var(--surface)" stroke={isOn('agent', a.id) ? 'var(--ink)' : 'var(--line)'} strokeWidth={isOn('agent', a.id) ? 2.5 : 1} />
            <g transform={`translate(${x} ${y}) scale(${0.62 * k})`}><GlyphShape {...a} status={st === 'absent' ? 'done' : st} /></g>
            {(big ? k > 0.5 : k > 0.7) && <text x={x} y={y + 10 * k + px * 0.95} textAnchor="middle">{big && k > 0.9 ? name : name.replace('Agent ', '')}</text>}
          </Hit>
        );
      })}
      {reduceMotion ? null : <circle key={now} r={3.6} fill={color} stroke="var(--surface)" strokeWidth={1}><animateMotion dur="1.4s" repeatCount="indefinite" path={now} /></circle>}
    </svg>
  );
}

const KEY = 'swarm-map';
type Size = 'small' | 'big' | 'shut';
const narrow = () => typeof matchMedia !== 'undefined' && matchMedia('(max-width: 860px)').matches;
const saved = (): Size => {
  try {
    const was = localStorage.getItem(KEY);
    if (was === 'shut' || (was === 'small' && !narrow())) return was;
  } catch { /* no storage: use the default */ }
  return narrow() ? 'shut' : 'small';
};

export function MiniMap() {
  const [size, setSize] = useState<Size>(saved);
  const { m, msg } = useSwarm();
  const log = useRef<HTMLOListElement>(null);
  const big = size === 'big';
  const to = (s: Size) => {
    setSize(s);
    try {
      if (s !== 'big') localStorage.setItem(KEY, s);
    } catch { /* it just will not be remembered */ }
  };

  // Escape first makes the large map small again, before it means "back" in the world
  useEffect(() => {
    if (!big) return;
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== 'Escape' || document.querySelector('dialog[open]')) return;
      e.stopImmediatePropagation();
      setSize('small');
    };
    addEventListener('keydown', onKey, true);
    return () => removeEventListener('keydown', onKey, true);
  }, [big]);
  useEffect(() => {
    setMapInset(size === 'shut' || narrow() ? 0 : 336);
    return () => setMapInset(0);
  }, [size]);
  useEffect(() => {
    const l = log.current;
    const b = l?.querySelector<HTMLElement>('[aria-current]');
    if (l && b) l.scrollTop = b.offsetTop - l.clientHeight / 2;
  }, [msg, big]);

  if (size === 'shut') return <button className="minimap-open" onClick={() => to('small')}>Map</button>;
  return (
    <section className={'minimap' + (big ? ' large' : '')} aria-label="Map">
      <header>
        <b>{big ? 'Who is talking to whom' : 'Map'}</b>
        <button onClick={() => to(big ? 'small' : 'big')}>{big ? 'Make smaller' : 'Enlarge'}</button>
        <button onClick={() => to('shut')} aria-label="Hide the map" title="Hide the map">×</button>
      </header>
      <div className="mm-body">
        <Sheet big={big} />
        {big && (
          <div className="mm-side">
            <small className="mm-note">Click a line to go to that moment. The dashed wedge is where the camera is looking.</small>
            <div className="kinds">{Object.values(m.kinds).map((k) => <b key={k.name}><i style={{ background: k.color }} />{k.name}</b>)}</div>
            <ol className="log" ref={log}>
              {m.messages.map((x, i) => (
                <li key={i}>
                  <button className={i > msg ? 'future' : undefined} aria-current={i === msg ? 'true' : undefined} onClick={() => useStore.getState().jump(i)} title={plain(x.text)}>
                    <span className="mono">{clock(x.at)}</span><span>{whoName(m, x.from)} → {whoName(m, x.to)}</span>
                  </button>
                </li>
              ))}
            </ol>
          </div>
        )}
      </div>
    </section>
  );
}
