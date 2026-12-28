import { useEffect, useMemo, useState } from 'react';
import { agentOf, artifactOf, type Hub } from '../data/model';
import { openThing } from '../mine/focus';
import { Card } from '../mine/Cards';
import { Timeline } from '../mine/Overlay';
import { useStore, type Selection } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { Anchors } from './Anchors';
import { Legend, Title, useInset } from './Frame';
import type { Signal } from './scene';
import { Stage, useHands } from './Stage';
import { swarmFacts, swarmGraph } from './swarm';
import { usePanel, ViewPanel } from './ViewPanel';

/* The swarm that is open, as a graph. It shows the moment of the replay, and opens the same cards as the island. */

const STEP_NODE: Record<string, Hub> = { task: 'ctl', tests: 'sandbox', grade: 'grader', result: 'grader' };
const nodeOf = (sel: Selection): string | null =>
  sel?.kind === 'step' ? (STEP_NODE[sel.id] ?? null) : sel?.kind === 'agent' || sel?.kind === 'artifact' || sel?.kind === 'service' ? sel.id : null;
const many = (n: number, one: string, more = one + 's') => `${n} ${n === 1 ? one : more}`;
const css = (v: string) => getComputedStyle(document.documentElement).getPropertyValue(v.slice(4, -1)).trim();

export function SwarmGraph() {
  const { m, msg, t } = useSwarm();
  const graph = useMemo(() => swarmGraph(m), [m]);
  const hands = useHands();
  const [group, setGroup] = useState<string | null>(null);
  const [source, setSource] = useState<string | null>(null);
  const panel = usePanel();
  const { inset, top } = useInset(panel.open, true, graph.boxes.length > 0);
  const sel = useStore((s) => s.sel);
  const cam = useStore((s) => s.followCam);
  const id = nodeOf(sel);
  const picked = id && graph.nodes.some((n) => n.id === id) ? id : null;
  const atEnd = msg === m.messages.length - 1;
  // at the end everything that is known is shown, also what came after the last message
  const now = atEnd ? Infinity : t;
  const f = swarmFacts(m, now);
  const cur = m.messages[msg];
  const signal = useMemo<Signal | null>(() => (atEnd && !m.open ? null : { from: cur.from, to: cur.to, color: css(m.kinds[cur.kind].color) }), [cur.from, cur.to, cur.kind, atEnd, m.open, msg]); // eslint-disable-line react-hooks/exhaustive-deps

  const open = (node: string) => {
    const own = node.split('/')[0]; // a model call belongs to its agent
    if (agentOf(m, own)) openThing({ kind: 'agent', id: own });
    else if (artifactOf(m, own)) openThing({ kind: 'artifact', id: own });
    else if (m.hubs.includes(own as Hub)) openThing({ kind: 'service', id: own as Hub });
  };
  useEffect(() => {
    if (cam) hands.scene.current?.look([cur.from, cur.to], 1.6);
  }, [cam, hands, msg, cur.from, cur.to]);

  return (
    <>
      <Stage hands={hands} graph={graph} t={now} inset={inset} picked={picked} group={group} source={source} signal={signal} name={`Graph of ${m.name}`}
        onPick={(n) => (n ? open(n) : useStore.getState().select(null))} onOpen={(n) => hands.scene.current?.look([n.split('/')[0]])} />
      <Title hands={hands} title={m.name}
        lead={`${many(f.agents, 'agent')} and the swarm’s services exchanged ${many(f.messages, 'message')}. ${f.patches ? `${f.passed} of ${many(f.patches, 'patch', 'patches')} passed the tests` : 'No patch yet'}${f.working ? `, and ${many(f.working, 'agent')} ${f.working === 1 ? 'is' : 'are'} working` : ''}.`}
        explain="Bigger circles had more messages. Colour shows the line of work."
        banner={m.live ? undefined : <><b>Sample.</b> This swarm is invented. <a href="#jobs">See your swarms</a></>} />
      <Anchors hands={hands} graph={graph} t={now} top={top} panel={panel.open} counted={false} onGroup={setGroup} onSource={setSource} onOpen={(b) => openThing({ kind: 'machine', id: b })} />
      <Legend marks={[['solid', 'messages; thicker means more'], ['fan', 'model it runs on'], ['dot', 'one model call, file or command'], ['ring', 'failed, stopped or not tested yet'], ['busy', 'working now']]} />
      <Timeline />
      <ViewPanel hands={hands} graph={graph} what="an agent or patch" panel={panel} onFind={(n) => { open(n); hands.scene.current?.look([n]); }} />
      <Card />
    </>
  );
}
