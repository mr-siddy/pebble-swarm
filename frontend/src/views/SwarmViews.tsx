import { useEffect, useMemo, useRef, useState } from 'react';
import { whoName, type Hub, type Lane, type Message, type Stage, type SwarmModel } from '../data/model';
import { clock, usd } from '../lib/format';
import { go, useStore } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { BudgetBar, Chip, GlyphShape, Pill, freeMicros } from './parts';

const reduceMotion = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;

function SwarmHead() {
  const view = useStore((s) => s.view);
  const { m } = useSwarm();
  return (
    <>
      <div className="c-title">
        <h1 className="mono">{m.name}</h1>
        {m.pills.map((p) => <Pill key={p.text} tone={p.tone}>{p.text}</Pill>)}
      </div>
      <p className="c-sub goal" title={m.goal}>{m.goal}</p>
      <div className="tabs" role="group" aria-label="Swarm view">
        <button aria-pressed={view === 'map'} onClick={() => go('swarm')}>Colony map and messages</button>
        <button aria-pressed={view === 'pipeline'} onClick={() => go('swarm-pipeline')}>Pipeline</button>
      </div>
    </>
  );
}

/* ---------- colony map: who is talking to whom ---------- */

type Point = [number, number];
const HUB_POS: Record<Hub, Point> = { ctl: [330, 34], board: [330, 268], sandbox: [662, 150], integ: [662, 290], grader: [662, 430] };
const HUB_NAME: Record<Hub, string> = { ctl: 'Controller', board: 'Evidence board', sandbox: 'Test sandbox', integ: 'Integration', grader: 'Grader' };
const FIELD_POS: Record<Lane['slot'], Point> = { scans: [236, 186], allocation: [424, 186], lookups: [236, 356], buffering: [424, 356] };
const FEW: Point[][] = [[], [[330, 376]], [[245, 345], [415, 345]]];
/** The sample's agents, placed by hand. */
const SAMPLE_POS: Record<string, Point> = {
  'a-01': [236, 196], 'a-03': [236, 366], 'a-02': [388, 170], 'a-05': [452, 208], 'a-04': [380, 342], 'a-06': [428, 400], 'a-07': [470, 338],
};

/** Where everything goes on the map: a live community's agents fill a grid that tightens as they multiply. */
function place(m: SwarmModel) {
  const lanes = new Map(m.lanes.map((l, i) => [l.id, FEW[m.lanes.length]?.[i] ?? FIELD_POS[l.slot]]));
  const agents = new Map<string, { p: Point; k: number }>();
  for (const l of m.lanes) {
    const [cx, cy] = lanes.get(l.id)!;
    const members = m.agents.filter((a) => a.lane === l.id);
    const cols = Math.max(1, Math.ceil(Math.sqrt(members.length)));
    const rows = Math.ceil(members.length / cols);
    const step = Math.min(46, 100 / cols);
    members.forEach((a, i) =>
      agents.set(a.id, m.live ? { p: [cx + ((i % cols) - (cols - 1) / 2) * step, cy + 4 + (Math.floor(i / cols) - (rows - 1) / 2) * step], k: step / 46 } : { p: SAMPLE_POS[a.id], k: 1 }),
    );
  }
  return { lanes, agents };
}
type Places = ReturnType<typeof place>;

type Ends = { x: number; y: number; r?: number; hw?: number; hh?: number };
const edge = (at: Places, id: string): Ends => {
  const a = at.agents.get(id);
  if (a) return { x: a.p[0], y: a.p[1], r: 15 * a.k };
  const [x, y] = HUB_POS[id as Hub] ?? HUB_POS.board;
  return { x, y, hw: id === 'board' ? 54 : 64, hh: 17 };
};
function clip(n: Ends, dx: number, dy: number): [number, number] {
  const L = Math.hypot(dx, dy) || 1;
  dx /= L;
  dy /= L;
  const d = n.r ?? Math.min(n.hw! / Math.abs(dx || 1e-6), n.hh! / Math.abs(dy || 1e-6));
  return [n.x + dx * (d + 3), n.y + dy * (d + 3)];
}
function msgPath(at: Places, m: Message) {
  const a = edge(at, m.from);
  const b = edge(at, m.to);
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const L = Math.hypot(dx, dy);
  const s = clip(a, dx, dy);
  const e = clip(b, -dx, -dy);
  const cx = (s[0] + e[0]) / 2 - (dy / L) * 16;
  const cy = (s[1] + e[1]) / 2 + (dx / L) * 16;
  return `M${s[0].toFixed(1)} ${s[1].toFixed(1)}Q${cx.toFixed(1)} ${cy.toFixed(1)} ${e[0].toFixed(1)} ${e[1].toFixed(1)}`;
}

export function ColonyMap() {
  const { m: swarm, msg } = useSwarm();
  const { messages, kinds } = swarm;
  const at = useMemo(() => place(swarm), [swarm]);
  const setMsg = useStore((s) => s.setMsg);
  const [playing, setPlaying] = useState(false);
  const logRef = useRef<HTMLOListElement>(null);
  const last = messages.length - 1;
  const cur = messages[msg];

  useEffect(() => {
    if (!playing) return;
    const t = setInterval(() => {
      const i = useStore.getState().msg;
      if (i >= last) setPlaying(false);
      else setMsg(i + 1);
    }, 1200);
    return () => clearInterval(t);
  }, [playing, last, setMsg]);

  useEffect(() => {
    const l = logRef.current;
    const b = l?.querySelector<HTMLElement>('[aria-current]');
    if (l && b) l.scrollTop = b.offsetTop - l.clientHeight / 2;
  }, [msg]);

  const step = (i: number) => {
    setPlaying(false);
    setMsg(Math.max(0, Math.min(last, i)));
  };

  return (
    <>
      <SwarmHead />
      <h2 className="sec">Replay messages</h2>
      <div className="mapwrap">
        <div className="mapside">
          <div className="play">
            <button onClick={() => step(msg - 1)} aria-label="Previous message">◀</button>
            <button
              onClick={() => {
                if (playing) return setPlaying(false);
                if (msg >= last) setMsg(0);
                setPlaying(true);
              }}
            >
              {playing ? 'Pause' : 'Play'}
            </button>
            <button onClick={() => step(msg + 1)} aria-label="Next message">▶</button>
            <input type="range" min={0} max={last} value={msg} aria-label="Message position" onChange={(e) => step(+e.target.value)} />
          </div>
          <div className="cap" style={{ borderLeftColor: kinds[cur.kind].color }} aria-live="polite">
            <small>
              <span className="mono">{clock(cur.at)}</span>, {kinds[cur.kind].name.toLowerCase()}, {msg + 1} of {messages.length}
            </small>
            <b style={{ fontWeight: 500 }}>
              {whoName(swarm, cur.from)} to {whoName(swarm, cur.to)}
            </b>
            <br />
            {cur.text}
          </div>
        </div>
        <div className="mapbox">
          <svg viewBox="0 0 760 500" role="img" aria-label={`Colony map of ${swarm.name} with message arrows`}>
            <defs>
              {Object.entries(kinds).map(([k, v]) => (
                <marker key={k} id={'mk-' + k} viewBox="0 0 10 10" refX={8} refY={5} markerWidth={7} markerHeight={7} orient="auto-start-reverse">
                  <path d="M0 0L10 5L0 10z" fill={v.color} />
                </marker>
              ))}
            </defs>
            <circle cx={330} cy={270} r={192} fill="#cfdab4" stroke="var(--public)" strokeWidth={2} />
            <text x={330} y={490} textAnchor="middle" fontSize={11} style={{ fill: 'var(--muted)' }}>
              {swarm.live ? 'Inside the circle: the swarm. Outside: the checks swarmd runs.' : 'Inside the circle: the swarm. Outside: services the platform runs.'}
            </text>
            {swarm.lanes.map((L) => {
              const [x, y] = at.lanes.get(L.id)!;
              return (
                <g key={L.id} onClick={L.chosen ? () => go('lane-' + L.id) : undefined} style={{ cursor: L.chosen ? 'pointer' : undefined }}>
                  <circle cx={x} cy={y} r={70} fill={L.chosen ? '#dfe6c8' : 'none'} stroke="var(--public)" strokeWidth={1.5} strokeDasharray={L.chosen ? undefined : '4 4'} />
                  <text x={x} y={y - 48} textAnchor="middle" fontSize={12} fontWeight={500}>{L.name}</text>
                  {!L.chosen && (
                    <text x={x} y={y + 56} textAnchor="middle" fontSize={10} style={{ fill: 'var(--muted)' }}>not selected</text>
                  )}
                </g>
              );
            })}
            <g>
              {messages.map((m, i) => {
                if (i > msg) return null;
                const isCur = i === msg;
                const d = msgPath(at, m);
                return (
                  <g key={i}>
                    <path d={d} fill="none" stroke={kinds[m.kind].color} strokeWidth={isCur ? 3 : 1.3} opacity={isCur ? 1 : 0.38}
                      markerEnd={`url(#mk-${m.kind})`} strokeDasharray={m.kind === 'fence' ? '5 3' : undefined} />
                    {isCur && !reduceMotion && (
                      <circle r={5} fill={kinds[m.kind].color} stroke="var(--surface)">
                        <animateMotion dur="1.1s" repeatCount="indefinite" path={d} />
                      </circle>
                    )}
                  </g>
                );
              })}
            </g>
            {swarm.hubs.map((id) => {
              const e = edge(at, id);
              const board = id === 'board';
              return (
                <g key={id}>
                  <rect x={e.x - e.hw!} y={e.y - e.hh!} width={e.hw! * 2} height={e.hh! * 2} rx={board ? 17 : 5}
                    fill={board ? 'var(--surface)' : 'var(--ink)'} stroke="var(--ink)" strokeWidth={1.5} />
                  <text x={e.x} y={e.y + 4} textAnchor="middle" fontSize={11.5} fontWeight={500} style={{ fill: board ? 'var(--ink)' : 'var(--surface)' }}>{swarm.live && id === 'sandbox' ? 'Test runner' : HUB_NAME[id]}</text>
                </g>
              );
            })}
            {swarm.agents.map((a) => {
              const { p: [x, y], k } = at.agents.get(a.id)!;
              return (
                <g key={a.id} transform={`translate(${x} ${y}) scale(${k})`} style={{ cursor: 'pointer' }} onClick={() => go('agent-' + a.id)}>
                  <circle r={15} fill="var(--surface)" stroke="var(--line)" />
                  <GlyphShape {...a} />
                  <text y={27} textAnchor="middle" fontSize={10} style={{ fontFamily: 'var(--mono)' }}>{a.id}</text>
                </g>
              );
            })}
          </svg>
        </div>
        <div className="mapside">
          <div className="kinds">
            {Object.values(kinds).map((k) => (
              <b key={k.name}><i style={{ background: k.color }} />{k.name}</b>
            ))}
          </div>
          <ol className="log" ref={logRef}>
            {messages.map((m, i) => (
              <li key={i}>
                <button className={i > msg ? 'future' : undefined} aria-current={i === msg ? 'true' : undefined} onClick={() => step(i)}>
                  <span className="mono">{clock(m.at)}</span>
                  <span>{whoName(swarm, m.from)} to {whoName(swarm, m.to)}</span>
                </button>
              </li>
            ))}
          </ol>
        </div>
      </div>
    </>
  );
}

/* ---------- pipeline: will it finish in time and under cap ---------- */

const STAGES: Stage[] = ['plan', 'explore', 'test', 'grade', 'deliver'];

export function Pipeline() {
  const { m } = useSwarm();
  const { job, pipeline } = m;
  const used = Math.min(1, job.elapsedMin / Math.max(1, job.deadlineMin)) * 100;
  const left = Math.max(0, job.deadlineMin - job.elapsedMin);
  return (
    <>
      <SwarmHead />
      <div className="env">
        <div>
          <h2 className="sec">Budget, cap {usd(job.capMicros)}</h2>
          <BudgetBar className="bar" />
          <p>
            <span className="mono">{usd(job.settledMicros)}</span> settled, <span className="mono">{usd(job.heldMicros)}</span> held,{' '}
            <span className="mono">{usd(job.reserveMicros)}</span> reserved for final grading, <span className="mono">{usd(freeMicros(job))}</span> free
            {job.shadowMicros > 0 && <>. Subscription use would cost <span className="mono">{usd(job.shadowMicros)}</span> at list prices; it is not charged</>}
          </p>
        </div>
        <div>
          <h2 className="sec">Time limit, {job.deadlineMin} min</h2>
          <div className="bar" role="img" aria-label="Time used">
            <i style={{ width: used + '%', background: 'var(--muted)' }} />
            {(m.open || !m.live) && <i style={{ width: 100 - used + '%', background: 'repeating-linear-gradient(90deg,var(--warn) 0 4px,transparent 4px 8px)' }} />}
          </div>
          <p>
            <span className="mono">{job.elapsedMin}</span> min used{m.live && !m.open ? '. This swarm has finished.' : <>, <span className="mono">{left}</span> left. {pipeline.time}</>}
          </p>
        </div>
      </div>
      <div className="scroll">
        <div className="pipe">
          <div className="h">Community<small>{pipeline.lanes}</small></div>
          <div className="h">Plan</div>
          <div className="h">Explore<small>patches in sandboxes</small></div>
          <div className="h">Test<small>visible suite</small></div>
          <div className={'h' + (pipeline.risk ? ' risk' : '')}>
            Grade<small>{pipeline.grade}</small>
            {pipeline.queue && (
              <div className="q" aria-hidden="true">
                {Array.from({ length: pipeline.queue.busy }, (_, i) => <i key={'b' + i} className="busy" />)}
                {Array.from({ length: pipeline.queue.waiting }, (_, i) => <i key={'w' + i} />)}
              </div>
            )}
          </div>
          <div className="h">Deliver<small>signed receipt</small></div>
          {m.lanes.map((L) => (
            <Row key={L.id} lane={L} />
          ))}
        </div>
      </div>
    </>
  );
}

function Row({ lane }: { lane: Lane }) {
  const { m } = useSwarm();
  const final = lane.id === m.pipeline.gradeLane;
  return (
    <>
      <div className={'lanecell ' + (lane.chosen ? '' : 'off')}>
        {lane.chosen ? (
          <button className="lanebtn" onClick={() => go('lane-' + lane.id)}>
            {lane.name}
            <small>{lane.idea}</small>
          </button>
        ) : (
          <span>
            <b style={{ fontWeight: 500 }}>{lane.name}</b>
            <small>Proposed, not selected</small>
          </span>
        )}
      </div>
      {STAGES.map((st) => (
        <div key={st} className={lane.chosen ? '' : 'off'}>
          {m.agents.filter((a) => a.lane === lane.id && a.cells[st]).map((a) => (
            <Chip key={a.id} id={a.id} status={a.cells[st]} />
          ))}
          {final && m.finalist && st === 'grade' && (
            <>
              <button className="ag art" onClick={() => go('lane-' + lane.id)} title="The frozen finalist">{m.finalist.id}</button>
              <small style={{ color: 'var(--muted)', width: '100%', fontSize: 11 }}>{m.pipeline.gradeNote}</small>
            </>
          )}
          {final && st === 'deliver' && m.pipeline.deliver && <small style={{ color: 'var(--muted)' }}>{m.pipeline.deliver}</small>}
        </div>
      ))}
    </>
  );
}
