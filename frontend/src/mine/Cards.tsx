import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api, type Result } from '../data/api';
import { actName, actOpen, agentOf, artifactOf, doing, laneOf, plain, resultAt, statusAt, whoName, type Agent, type SwarmModel } from '../data/model';
import type { StepId } from '../data/steps';
import { clock, usd } from '../lib/format';
import { useSession } from '../state/session';
import { go, useStore, type Selection } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { CancelJob } from '../views/JobsView';
import { Glyph, GlyphKey, StatusPill } from '../views/parts';
import { goBack, openThing } from './focus';
import { Changes, List, Outputs, PatchRow, resultOf, Said } from './Outputs';
import { StepMark, useSteps } from './Overlay';
import { setCardInset } from './Rig';

/*
 * The card beside whatever is open: what it is, how it is doing, and what can be opened from it.
 * Everything else sits behind "More". It shows the moment of the replay, like the world does.
 */

type Row = [string, ReactNode];
const Facts = ({ rows }: { rows: Row[] }) => (
  <dl className="kv">{rows.map(([k, v]) => <div key={k} style={{ display: 'contents' }}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>
);
const More = ({ name = 'More', children }: { name?: string; children: ReactNode }) => <details className="more"><summary>{name}</summary><div>{children}</div></details>;

/** At the end of the replay everything that is known is shown, also what came after the last message. */
const atEnd = (m: SwarmModel, msg: number) => msg === m.messages.length - 1;

/** What the agent did up to now, newest at the bottom and in view. */
function Steps({ a, t }: { a: Agent; t: number }) {
  const box = useRef<HTMLOListElement>(null);
  const stay = useRef(true);      // false once the reader scrolls up
  const seen = (a.acts ?? []).filter((x) => x.at <= t);
  useEffect(() => { if (stay.current && box.current) box.current.scrollTop = box.current.scrollHeight; });
  if (!seen.length) return null;
  return (
    <ol className="acts" ref={box} tabIndex={0} aria-label="Step by step" onScroll={(e) => { const b = e.currentTarget; stay.current = b.scrollHeight - b.scrollTop - b.clientHeight < 24; }}>
      {seen.map((x) => {
        const open = actOpen(x, t);
        return (
          <li key={x.id} data-kind={x.kind} className={open ? 'open' : x.ok === false ? 'bad' : undefined}>
            {x.kind === 'say' ? <p>{x.text}</p> : <><span>{actName(x, t)}</span> <code>{x.text}</code></>}
            {!open && x.detail && <small>{x.detail}</small>}
            {!open && x.ok === false && !x.detail && <small>failed</small>}
          </li>
        );
      })}
    </ol>
  );
}

function AgentRow({ a }: { a: Agent }) {
  const { m, t, msg } = useSwarm();
  const st = statusAt(m, a, t);
  const made = m.artifacts.filter((k) => k.by === a.id && k.place === 'field' && k.at <= t).at(-1);
  return (
    <li>
      <button className="row" onClick={() => openThing({ kind: 'agent', id: a.id })}>
        <Glyph id={a.id} size={20} status={st === 'absent' ? 'done' : st} />
        <span><b>{whoName(m, a.id)}</b><small>{(st === 'active' && doing(a, atEnd(m, msg) ? Infinity : t)) || laneOf(m, a.lane)?.name}</small></span>
        <small className={st === 'active' ? 't-now' : st === 'fenced' ? 't-bad' : undefined}>{made && st === 'done' && <StepMark state={resultOf(made, t)[1]} />}{st === 'active' ? 'Working' : st === 'fenced' ? 'Stopped' : st === 'absent' ? 'Not started' : made ? whoName(m, made.id) : 'Finished'}</small>
      </button>
    </li>
  );
}
function Receipt({ id }: { id: string }) {
  const [r, setR] = useState<Result | null>(null);
  useEffect(() => {
    let current = true;
    api.result(id).then((x) => current && setR(x), () => undefined);
    return () => void (current = false);
  }, [id]);
  return r?.bundle_path ? <More name="Where the files are"><p>The patch, the bill and the signed receipt:</p><p className="mono path">{r.bundle_path}</p></More> : null;
}

const costRows = (m: SwarmModel): Row[] => [
  ['Time', `${m.job.elapsedMin} of ${m.job.deadlineMin} min`],
  ['Charged', `${usd(m.job.settledMicros)} of ${usd(m.job.capMicros)}`],
  ...(m.job.shadowMicros > 0 ? ([['Subscription use', `about ${usd(m.job.shadowMicros)}, not charged`]] as Row[]) : []),
];

function StepCard({ id }: { id: StepId }) {
  const { m, t, msg } = useSwarm();
  const strategy = m.pills[1]?.text;
  const step = useSteps().find((s) => s.id === id)!;
  const patches = m.artifacts.filter((a) => a.place === 'field' && a.at <= t);
  const final = m.artifacts.find((a) => a.status === 'frozen' && a.at <= t);
  const winner = final && artifactOf(m, final.parents[0]);
  const state = <p className={'state s-' + step.state}><StepMark state={step.state} />{step.says}</p>;
  if (id === 'task')
    return (
      <Shell kind={m.name} title="What was asked">
        <p className="ink task">{m.goal}</p>
        <Facts rows={[...(m.live && strategy ? ([['Strategy', strategy]] as Row[]) : []), ...costRows(m)]} />
        {m.chatId && <button className="go ghost" onClick={() => go('chat-' + m.chatId)}>Open the conversation</button>}
        <More name="How it is run"><p>{m.services.ctl.what}</p><p>{m.services.ctl.why}</p><p>{m.text.policy}</p></More>
        {m.live && m.open && !m.cancelling && <div><CancelJob key={m.key} id={m.jobId!} /></div>}
      </Shell>
    );
  if (id === 'work')
    return (
      <Shell title="Agents">
        {state}
        <List empty="No agent has started yet.">{m.agents.map((a) => <AgentRow key={a.id} a={a} />)}</List>
        <Everything until={msg} />
      </Shell>
    );
  if (id === 'tests')
    return (
      <Shell title="Tests">
        {state}
        <p>Each patch is tested on a clean copy of the code.</p>
        <List empty="No patch has been handed in yet.">{patches.map((a) => <PatchRow key={a.id} a={a} />)}</List>
        <More><p>{m.services.sandbox.what}</p><p>{m.services.sandbox.why}</p></More>
      </Shell>
    );
  if (id === 'grade')
    return (
      <Shell title="Final grade">
        {state}
        <p>{m.hiddenTests ? 'The best patch is checked once more, with tests no agent has seen.' : 'The best patch is checked once more, from scratch. A task you type has no hidden tests, so look the result over yourself.'}</p>
        {winner && <List empty="">{[<PatchRow key={winner.id} a={winner} />]}</List>}
        <More><p>{m.services.grader.what}</p><p>{m.services.grader.why}</p></More>
      </Shell>
    );
  return (
    <Shell title="Outputs">
      <Outputs />
      {step.state !== 'wait' && winner?.by && agentOf(m, winner.by)?.note && <More name={`What ${whoName(m, winner.by)} says it did`}><Said text={agentOf(m, winner.by)!.note!} /></More>}
      {step.state !== 'wait' && <Facts rows={[...(winner?.by ? ([['Made by', whoName(m, winner.by)], ['Tests', winner.tests]] as Row[]) : []), ...costRows(m)]} />}
      {step.state !== 'wait' && m.jobId && <Receipt id={m.jobId} />}
    </Shell>
  );
}

/** Every message so far, as a list. */
function Everything({ until }: { until: number }) {
  const { m } = useSwarm();
  return (
    <More name="Everything that happened">
      <ol className="log">
        {m.messages.map((x, i) => (
          <li key={i}>
            <button className={i > until ? 'future' : undefined} aria-current={i === until ? 'true' : undefined} onClick={() => useStore.getState().jump(i)}>
              <span className="mono">{clock(x.at)}</span>
              <span>{whoName(m, x.from)} → {whoName(m, x.to)}: {plain(x.text)}</span>
            </button>
          </li>
        ))}
      </ol>
    </More>
  );
}

function AgentCard({ id }: { id: string }) {
  const { m, t, msg } = useSwarm();
  const a = agentOf(m, id);
  if (!a) return null;
  const st = statusAt(m, a, t);
  const made = m.artifacts.filter((k) => k.by === id && k.place === 'field' && k.at <= t);
  const last = m.messages.filter((x, i) => i <= msg && (x.from === id || x.to === id)).at(-1);
  const over = st === 'done' || st === 'fenced';
  return (
    <Shell kind={laneOf(m, a.lane)?.name} title={whoName(m, id)} icon={<Glyph id={id} size={24} status={st === 'absent' ? 'done' : st} />}>
      <div className="btnrow"><StatusPill status={st} /><span className="pill"><span>{a.role}</span></span></div>
      {a.runsOn && <Facts rows={a.runsOn} />}
      {st === 'fenced' && a.stopped && <p className="note">{a.stopped}</p>}
      <Steps a={a} t={atEnd(m, msg) ? Infinity : t} />
      {last && !a.acts?.length && <p><b>Latest, {clock(last.at)}:</b> {plain(last.text)}</p>}
      {made.length > 0 && <List empty="">{made.map((k) => <PatchRow key={k.id} a={k} />)}</List>}
      {a.note && over && (m.live ? <More name="What it says it did"><Said text={a.note} /></More> : <p>{plain(a.note)}</p>)}
      <More name="Details"><Facts rows={[...(over || a.status === 'active' ? a.facts.map(([k, v]): Row => [k, plain(v)]) : []), ['Charged', usd(a.costMicros)]]} /></More>
      <button className="go ghost" onClick={() => go('agent-' + id)}>Open its full record</button>
    </Shell>
  );
}

function PatchCard({ id }: { id: string }) {
  const { m, t } = useSwarm();
  const a = artifactOf(m, id);
  if (!a) return null;
  if (a.place === 'plaza')
    return <Shell title="Original code"><p>{plain(a.note)}</p><Facts rows={[['Visible tests', a.tests]]} /></Shell>;
  const st = resultAt(a, t);
  const [says, mark] = resultOf(a, t);
  const lane = laneOf(m, a.lane);
  return (
    <Shell kind={st === 'frozen' ? 'Finalist' : 'Patch'} title={a.place === 'bridge' ? whoName(m, a.parents[0]) : whoName(m, id)}>
      <p className={'state s-' + mark}><StepMark state={mark} />{st === 'frozen' ? m.finalist?.tag : says}</p>
      <p className="ink">{a.title}</p>
      {t < a.at && <p className="note">This patch is handed in later, at {clock(a.at)}.</p>}
      {a.note && st !== 'run' && <p>{plain(a.note)}</p>}
      <Facts rows={[
        ...(a.by ? ([['Made by', <button key="b" className="linkbtn" onClick={() => openThing({ kind: 'agent', id: a.by! })}>{whoName(m, a.by)}</button>]] as Row[]) : []),
        ...(a.ratio !== undefined && st !== 'run' ? ([['Run time', `${a.ratio.toFixed(2)}× the original`]] as Row[]) : []),
        ...(st !== 'run' ? ([['Visible tests', a.tests]] as Row[]) : []),
        ['Built on', a.parents.map((p) => whoName(m, p)).join(' and ') || 'nothing'],
      ]} />
      {a.patch && m.jobId && <Changes job={m.jobId} digest={a.patch} name={whoName(m, a.parents[0] && a.place === 'bridge' ? a.parents[0] : id)} />}
      {lane?.chosen && <button className="go ghost" onClick={() => go('lane-' + lane.id)}>Show how its patches are related</button>}
    </Shell>
  );
}

function FieldCard({ id }: { id: string }) {
  const { m, t } = useSwarm();
  const L = laneOf(m, id);
  if (!L) return null;
  const patches = m.artifacts.filter((n) => n.lane === id && n.place === 'field' && n.at <= t);
  return (
    <Shell kind="Line of work" title={L.name}>
      <p className="ink">{L.idea}</p>
      {!L.chosen && <p>This idea was written down but not built.</p>}
      <List empty="No agent works here yet.">{m.agents.filter((a) => a.lane === id).map((a) => <AgentRow key={a.id} a={a} />)}</List>
      {patches.length > 0 && <List empty="">{patches.map((a) => <PatchRow key={a.id} a={a} />)}</List>}
      {L.chosen && patches.length > 0 && <button className="go ghost" onClick={() => go('lane-' + id)}>Show how its patches are related</button>}
    </Shell>
  );
}

function ServiceCard({ id }: { id: 'board' | 'integ' }) {
  const { m, msg } = useSwarm();
  const s = m.services[id];
  const recent = m.messages.map((x, i) => ({ x, i })).filter(({ x, i }) => i <= msg && (x.from === id || x.to === id)).slice(-5).reverse();
  return (
    <Shell title={s.name}>
      <p className="ink">{s.what}</p>
      <h3>Latest</h3>
      <ol className="log">{recent.map(({ x, i }) => <li key={i}><button onClick={() => useStore.getState().jump(i)}><span className="mono">{clock(x.at)}</span><span>{plain(x.text)}</span></button></li>)}</ol>
      <More name="Why it works this way"><p>{plain(s.why)}</p></More>
    </Shell>
  );
}

function MachineCard({ id }: { id: string }) {
  const { m, t } = useSwarm();
  const x = m.machines.find((k) => k.id === id);
  if (!x) return null;
  return (
    <Shell kind={x.kind} title={x.id}>
      <Facts rows={x.facts} />
      <List empty="No agent has used it yet.">{m.agents.filter((a) => a.machine === id && statusAt(m, a, t) !== 'absent').map((a) => <AgentRow key={a.id} a={a} />)}</List>
      <More><p>{x.text}</p></More>
    </Shell>
  );
}

function Help() {
  const { m } = useSwarm();
  return (
    <Shell title="What am I looking at?">
      <p className="ink">One swarm working on one task. The coordinator sends tasks to agents, agents hand in patches, the test runner tests them, and the best one goes over the bridge to the final grader.</p>
      <ul className="legend-list">{m.text.legend.map(([k, v]) => <li key={k}><b>{k}:</b> {v}</li>)}</ul>
      <GlyphKey />
      <h3>Moving around</h3>
      <ul className="legend-list">
        <li><b>Click:</b> open anything</li><li><b>Drag:</b> move across the island</li><li><b>Right-drag or Shift-drag:</b> turn</li><li><b>Top two buttons, lower left:</b> swap those two</li><li><b>Two fingers on a touch screen:</b> zoom and turn</li><li><b>Scroll:</b> zoom</li>
        <li><b>Keys 1 to 5:</b> the steps at the top</li><li><b>Esc:</b> back</li>
      </ul>
    </Shell>
  );
}

function Shell({ kind, title, icon, children }: { kind?: string; title: string; icon?: ReactNode; children: ReactNode }) {
  const from = useStore((s) => s.trail.length > 0);
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const stage = el.parentElement!;
      const sheet = el.offsetWidth > stage.clientWidth * 0.7;
      setCardInset(sheet ? 0 : el.offsetWidth + 14, sheet ? el.offsetHeight : 0);
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => {
      ro.disconnect();
      setCardInset(0, 0);
    };
  }, []);
  return (
    <aside className="card" ref={ref} aria-label={title}>
      <header>
        <button className="card-back" onClick={goBack}>{from ? '‹ Back' : '‹ Whole swarm'}</button>
        <button className="card-x" aria-label="Close" title="Close, keep the view" onClick={() => useStore.getState().select(null)}>×</button>
      </header>
      <div className="card-body">
        <div>{kind && <small className="card-kind">{kind}</small>}<h2>{icon}{title}</h2></div>
        {children}
      </div>
    </aside>
  );
}

export function Card() {
  const sel = useStore((s) => s.sel);
  const loading = useSession((s) => s.jobId !== null && s.detail === null);
  if (!sel || loading) return null;
  const key = sel.kind + ('id' in sel ? sel.id : '');
  return <Body key={key} sel={sel} />;
}
function Body({ sel }: { sel: NonNullable<Selection> }) {
  switch (sel.kind) {
    case 'step': return <StepCard id={sel.id} />;
    case 'agent': return <AgentCard id={sel.id} />;
    case 'artifact': return <PatchCard id={sel.id} />;
    case 'community': return <FieldCard id={sel.id} />;
    case 'service': return sel.id === 'board' || sel.id === 'integ' ? <ServiceCard id={sel.id} /> : null;
    case 'machine': return <MachineCard id={sel.id} />;
    case 'help': return <Help />;
    default: return null;
  }
}
