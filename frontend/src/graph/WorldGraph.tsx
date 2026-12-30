import { useEffect, useMemo, useState } from 'react';
import type { World, WorldSwarm } from '../data/api';
import { strategyName } from '../data/live';
import { getNetwork } from '../data/source';
import { count, usd } from '../lib/format';
import { openSample, useSession } from '../state/session';
import { go, useStore } from '../state/store';
import { useWorldFeed } from '../state/world';
import { Anchors } from './Anchors';
import { Legend, Title, useInset } from './Frame';
import type { Graph } from './model';
import { stateAt } from './model';
import { Stage, useHands } from './Stage';
import { usePanel, ViewPanel } from './ViewPanel';
import { moments, networkFacts, networkGraph, swarmResult, teamOf, worldFacts, worldGraph, type ColorBy } from './world';

/* Every swarm in one picture: your own, or the invented network of many. */

const many = (n: number, one: string, more = one + 's') => `${n.toLocaleString('en-US')} ${n === 1 ? one : more}`;

export function WorldGraph({ sample }: { sample: boolean }) {
  const signedIn = useSession((s) => s.status !== 'sample');
  const own = !sample && signedIn;
  const world = useWorldFeed(own);
  if (!own) return <Network />;
  if (!world) return <div className="g-empty" role="status">Reading your swarms…</div>;
  if (!world.swarms.length)
    return (
      <div className="g-empty">
        <h1>Your world is empty</h1>
        <p>Every swarm you start appears here as a circle, with its agents around it.</p>
        <p className="btnrow"><a className="go" href="#chat">Start one</a><a className="go ghost" href="#graph-all">See a sample network</a></p>
      </div>
    );
  return <Own world={world} />;
}

function Own({ world }: { world: World }) {
  const [by, setBy] = useState<ColorBy>('result');
  const graph = useMemo(() => worldGraph(world, by), [world, by]);
  const clock = useClock(graph);
  const f = worldFacts(world, clock.t);
  const swarms = useMemo(() => new Map(world.swarms.map((s) => [s.id, s])), [world]);
  const home = useMemo(() => new Map(world.swarms.flatMap((s) => s.agents.map((a) => [a.id, s.id] as const))), [world]);
  return (
    <Picture graph={graph} clock={clock} what="a swarm" name="Every swarm you have run"
      title="Your swarms"
      lead={`${many(f.swarms, 'swarm')} started ${many(f.agents, 'agent')}. ${f.passed === 1 ? '1 patch' : `${f.passed.toLocaleString('en-US')} patches`} passed the checks${f.working ? `, and ${many(f.working, 'agent')} ${f.working === 1 ? 'is' : 'are'} working` : ''}.`}
      explain={`Each large circle is a swarm: a project has one, and bigger ones have more agents. The dots around it are its agents.${world.total > world.swarms.length ? ` Showing the newest ${world.swarms.length} of ${world.total}.` : ''}`}
      card={(id) => {
        const s = swarms.get(home.get(id) ?? id);
        return s && <SwarmFacts s={s} />;
      }}
      owner={(id) => home.get(id) ?? id}
      open={(id) => go('graph-job-' + swarms.get(id)!.job_id)}
      marks={[['solid', 'built on another agent’s patch, or next in the same experiment'], ['fan', 'model it used'], ['big', 'its patch passed'], ['ring', 'stopped or failed'], ['busy', 'working now']]}>
      <fieldset className="g-by"><legend>Colour by</legend>
        <div className="seg">{(['result', 'strategy'] as const).map((k) => <button key={k} aria-pressed={by === k} onClick={() => setBy(k)}>{k === 'result' ? 'Result' : 'Strategy'}</button>)}</div>
      </fieldset>
    </Picture>
  );
}

function SwarmFacts({ s }: { s: WorldSwarm }) {
  const passed = s.agents.filter((a) => a.verdict === 'pass').length;
  return (
    <>
      <div><small className="card-kind">{swarmResult(s).text}</small><h2>{s.name}</h2></div>
      <dl className="kv">
        {s.typed ? <><dt>Messages</dt><dd>{s.rounds.length}</dd><dt>The latest</dt><dd>{s.rounds.at(-1)!.text}</dd></> : <><dt>Strategy</dt><dd>{strategyName(s.strategy)}</dd></>}
        <dt>Agents</dt><dd>{teamOf(s).length}</dd>
        <dt>Patches that passed</dt><dd>{passed}</dd>
        <dt>Charged</dt><dd>{usd(s.spent_micros)}</dd>
        <dt>Started</dt><dd>{new Date(s.created_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}</dd>
        {s.experiment && <><dt>Experiment</dt><dd>{s.experiment}</dd></>}
      </dl>
      <div className="btnrow">
        <button className="go" onClick={() => go('graph-job-' + s.job_id)}>{s.typed ? 'Open its latest work' : 'Open this swarm'}</button>
        {s.chat_id && <button className="go ghost" onClick={() => go('chat-' + s.chat_id)}>Write to it</button>}
      </div>
    </>
  );
}

function Network() {
  const net = useMemo(() => getNetwork(), []);
  const graph = useMemo(() => networkGraph(net), [net]);
  const clock = useClock(graph);
  const signedIn = useSession((s) => s.status !== 'sample');
  const n = useMemo(() => new Map(net.swarms.map((s) => [s.id, s])), [net]);
  const f = useMemo(() => networkFacts(net, graph, clock.t), [net, graph, clock.t]);
  return (
    <Picture graph={graph} clock={clock} what="a swarm" name="A sample network of many swarms"
      title="A world of swarms"
      lead={`${many(f.swarms, 'swarm')} over ${many(f.days, 'day')}, running ${count(f.sessions)} agent sessions.`}
      explain="Each circle is a swarm, and bigger ones ran more agents. Colour shows who may read its work."
      banner={<><b>Sample.</b> This network is invented. {signedIn ? <a href="#graph">See your swarms</a> : <a href="#jobs">Connect to see your own</a>}</>}
      card={(id) => {
        const s = n.get(id);
        return s && (
          <>
            <div><small className="card-kind">Invented swarm</small><h2>{s.detail?.name ?? graph.nodes.find((x) => x.id === id)!.label}</h2></div>
            {s.detail && <p className="ink">{s.detail.goal}</p>}
            <dl className="kv"><dt>Sessions</dt><dd>{count(s.sessions)}</dd><dt>Working</dt><dd>{count(s.active)}</dd></dl>
            {s.detail?.opens && <button className="go" onClick={() => { openSample(); go('graph-swarm'); }}>Open this swarm</button>}
          </>
        );
      }}
      open={(id) => { if (n.get(id)?.detail?.opens) { openSample(); go('graph-swarm'); } }}
      marks={[['solid', 'results shared between swarms'], ['fan', 'machines it runs on']]} />
  );
}

/* ---- time ---- */

const PLAY_MS = 22_000;
interface Clock { t: number; at: number; last: number; playing: boolean; step: number[]; go: (i: number) => void; play: () => void; pause: () => void }

/** Which moment is shown: the latest, unless someone goes back. New events move it on by themselves. */
function useClock(graph: Graph): Clock {
  const step = useMemo(() => moments(graph), [graph]);
  const last = step.length - 1;
  const [at, setAt] = useState<number | null>(null); // null: the latest
  const [playing, setPlaying] = useState(false);
  useEffect(() => {
    if (!playing) return;
    const from = performance.now();
    const begin = at ?? 0;
    const ms = Math.min(PLAY_MS, 1600 + last * 260) * (1 - begin / Math.max(1, last));
    let id = requestAnimationFrame(function tick(now) {
      const u = (now - from) / Math.max(1, ms);
      if (u >= 1) { setAt(null); setPlaying(false); return; }
      setAt(Math.floor(begin + (last - begin) * u));
      id = requestAnimationFrame(tick);
    });
    return () => cancelAnimationFrame(id);
  }, [playing, last]); // eslint-disable-line react-hooks/exhaustive-deps
  const i = Math.min(at ?? last, last);
  return {
    t: at === null || i >= last ? Infinity : step[i], at: i, last, playing, step,
    go: (k) => { setPlaying(false); setAt(k >= last ? null : Math.max(0, k)); },
    play: () => { if (at === null || at >= last) setAt(0); setPlaying(true); },
    pause: () => setPlaying(false),
  };
}

function TimeBar({ c, live }: { c: Clock; live: boolean }) {
  const now = c.t === Infinity;
  const when = new Date(c.step[c.at] ?? 0);
  const long = (c.step[c.last] ?? 0) - (c.step[0] ?? 0) > 86_400_000;
  const text = when.toLocaleString([], long ? { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } : { timeStyle: 'short' });
  return (
    <div className="timeline g-time" role="group" aria-label="Time">
      <div className="tl-controls"><button className="tl-play" onClick={c.playing ? c.pause : c.play} disabled={c.last < 1}>{c.playing ? 'Pause' : now ? 'Watch it grow' : 'Play'}</button></div>
      <div className="tl-track"><input type="range" min={0} max={Math.max(1, c.last)} value={now ? Math.max(1, c.last) : c.at} aria-label="Time" aria-valuetext={now ? 'Now' : text} onChange={(e) => c.go(+e.target.value)} /></div>
      <span className="tl-clock num">{now ? (live ? 'Now, live' : 'Latest') : text}</span>
      {!now && !c.playing && <button className="linkbtn" onClick={() => c.go(c.last)}>Back to now</button>}
    </div>
  );
}

/* ---- the picture and everything around it ---- */

function Picture({ graph, clock, title, lead, explain, banner, card, owner = (id) => id, open, marks, what, name, children }: {
  graph: Graph; clock: Clock; title: string; lead: string; explain: string; banner?: React.ReactNode; what: string; name: string;
  card: (id: string) => React.ReactNode; owner?: (id: string) => string; open: (id: string) => void; marks: Parameters<typeof Legend>[0]['marks']; children?: React.ReactNode;
}) {
  const hands = useHands();
  const [group, setGroup] = useState<string | null>(null);
  const panel = usePanel();
  const [source, setSource] = useState<string | null>(null);
  const { inset, top } = useInset(panel.open, false, graph.boxes.length > 0);
  // kept in the store so that Escape and Back know about it
  const sel = useStore((s) => s.graphPick);
  const pick = (id: string | null) => useStore.setState({ graphPick: id && owner(id) });
  useEffect(() => () => useStore.setState({ graphPick: null }), []);
  const here = sel && graph.nodes.find((x) => x.id === sel);
  const shown = here && stateAt(here, clock.t) ? sel : null;
  const own = graph.key !== 'network';
  return (
    <>
      <Stage hands={hands} graph={graph} t={clock.t} inset={inset} picked={shown} group={group} source={source} name={name} onPick={pick} onOpen={(id) => open(owner(id))} />
      <Title hands={hands} title={title} lead={lead} explain={explain} banner={banner} />
      <Anchors hands={hands} graph={graph} t={clock.t} top={top} panel={panel.open} onGroup={setGroup} onSource={setSource} />
      <Legend marks={marks} />
      <TimeBar c={clock} live={own} />
      <ViewPanel hands={hands} graph={graph} what={what} panel={panel} onFind={(id) => { clock.go(clock.last); pick(id); hands.scene.current?.look([id]); }}>{children}</ViewPanel>
      {shown && card(shown) && (
        <aside className="card g-card" aria-label="About this swarm">
          <header><button className="card-back" onClick={() => hands.scene.current?.look([shown])}>Zoom to it</button><button className="card-x" aria-label="Close" onClick={() => pick(null)}>×</button></header>
          <div className="card-body">{card(shown)}</div>
        </aside>
      )}
    </>
  );
}
