import { useEffect, useMemo } from 'react';
import { getNetwork } from './data/source';
import { go, useStore, WORLD_MODE } from './state/store';
import { DetailPanel } from './ui/DetailPanel';
import type { StepId } from './data/steps';
import { Legend, Navigator, ScaleBar, Totals, TopBar } from './ui/Chrome';
import { flyCam, HOME } from './world/CameraRig';
import { World } from './world/World';
import { AgentTimeline, Lineage } from './views/DeepViews';
import { ColonyMap, Pipeline } from './views/SwarmViews';
import { Card } from './mine/Cards';
import { goBack, openThing } from './mine/focus';
import { MiniMap } from './mine/MiniMap';
import { MyWorld } from './mine/MyWorld';
import { CameraButtons, FirstHint, StepStrip, Timeline } from './mine/Overlay';
import { ChatView } from './views/ChatView';
import { ExperimentsView } from './views/ExperimentsView';
import { SwarmGraph } from './graph/SwarmGraph';
import { WorldGraph } from './graph/WorldGraph';
import { JobsView } from './views/JobsView';
import { PatchDialog } from './views/PatchDialog';
import { route, useSession } from './state/session';
import { ScopeToggle } from './archipelago/AllUi';
import { Strata, strataRig } from './strata/Strata';
import { StrataLegend, StrataNavigator, StrataPanel, StrataReadout, StrataViewpoints } from './strata/StrataUi';

/*
 * Level 1 is a 3D world. By default it is your own swarm (src/mine); the
 * billion-session network view (src/world) is kept and opens with ?world=network.
 */
const MINE = WORLD_MODE === 'mine';

export function App() {
  // the network aggregate is only generated when its world is shown
  const net = useMemo(() => (MINE ? null : getNetwork()), []);
  const level = useStore((s) => s.level);
  const view = useStore((s) => s.view);
  const experiment = useStore((s) => s.experiment);
  const listing = level === 'chat' || level === 'jobs' || level === 'experiments';
  const chat = useStore((s) => s.chat);
  const lane = useStore((s) => s.lane);
  const agent = useStore((s) => s.agent);
  const navOpen = useStore((s) => s.navOpen);
  const panelOpen = useStore((s) => s.panelOpen);
  const scope = useStore((s) => s.scope);
  const graph = useStore((s) => s.graph);
  const drawn = MINE && level === 'graph';
  const ALL = MINE && scope === 'all';
  const waiting = useSession((s) => s.status === 'loading' || (s.jobId !== null && s.detail === null && s.status === 'live'));
  const swarmKey = useStore((s) => s.swarm.key);

  useEffect(() => {
    const apply = () => {
      if (MINE && route(location.hash)) return;
      useStore.getState().applyHash(location.hash);
    };
    apply();
    addEventListener('hashchange', apply);
    return () => removeEventListener('hashchange', apply);
  }, []);

  // your swarm: 1–5 open its steps. Network world: 1–4 jump between levels. Escape goes back
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement).matches('input, textarea, select, dialog, dialog *')) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const s = useStore.getState();
      if (e.key === 'Escape') {
        if (s.level === 'graph') {
          if (s.graph !== 'swarm') useStore.setState({ graphPick: null });
          else if (s.sel) s.back();
          else go(s.swarm.live ? 'graph' : 'graph-all');
        } else if (MINE && (s.level === 'agent' || s.level === 'lane')) go('network');
        else if (s.level === 'agent') go(s.lane && s.swarm.lanes.some((l) => l.id === s.lane && l.chosen) ? 'lane-' + s.lane : 'swarm');
        else if (s.level === 'lane') go('swarm');
        else if (s.level === 'experiments' && s.experiment) go('experiments');
        else if (s.level === 'swarm' || s.level === 'chat' || s.level === 'jobs' || (s.level === 'experiments' && !s.experiment)) go('network');
        else if (MINE && s.scope === 'mine') goBack();
        else if (s.sel) s.select(null);
        else if (MINE && s.scope === 'all') strataRig().flyTo({ az: -0.42, el: 0.5, dist: 175, tx: 0, ty: 3, tz: -8 }, 1000);
        else flyCam(HOME, 1000);
      } else if (MINE) {
        const step = (['task', 'work', 'tests', 'grade', 'result'] as StepId[])[+e.key - 1];
        if (step && s.level === 'network' && s.scope === 'mine') openThing({ kind: 'step', id: step });
      } else if (e.key >= '1' && e.key <= '4') {
        const to = ['network', 'swarm', s.lastLane && 'lane-' + s.lastLane, s.lastAgent && 'agent-' + s.lastAgent][+e.key - 1];
        if (to) go(to);
      }
    };
    addEventListener('keydown', onKey);
    return () => removeEventListener('keydown', onKey);
  }, []);

  return (
    <div className="app">
      <TopBar />
      <main className="main">
        {navOpen && (MINE ? ALL && level === 'network' && <StrataNavigator /> : <Navigator net={net!} />)}
        <section className="stage" aria-label="World view">
          {drawn ? (graph === 'swarm' ? <SwarmGraph key={swarmKey} /> : <WorldGraph key={graph} sample={graph === 'all'} />) : ALL ? <Strata /> : MINE ? <MyWorld /> : <World net={net!} />}
          {level === 'network' &&
            (ALL ? (
              <>
                <StrataReadout />
                <ScopeToggle />
                <StrataViewpoints />
                <StrataLegend />
              </>
            ) : MINE ? (
              <>
                <StepStrip />
                <CameraButtons />
                <FirstHint />
                <Timeline />
                <Card />
                <MiniMap />
              </>
            ) : (
              <>
                <div className="readout">
                  <Totals net={net!} />
                  <p className="hint">Drag to orbit, right-drag to pan, scroll to zoom. Click a swarm for details; double-click to fly in.</p>
                </div>
                <ScaleBar net={net!} />
                <Legend />
              </>
            ))}
          {level === 'chat' && <ChatView id={chat} />}
          {level !== 'network' && level !== 'chat' && level !== 'graph' && (
            <div className="chart" key={(listing ? experiment ?? '' : swarmKey) + level + view + (lane ?? '') + (agent ?? '')}>
              {MINE && (level === 'lane' || level === 'agent') && <a className="xp-back" href="#network">‹ Back to the swarm</a>}
              {level === 'jobs' && <JobsView />}
              {level === 'experiments' && <ExperimentsView id={experiment} />}
              {level === 'swarm' && (view === 'map' ? <ColonyMap /> : <Pipeline />)}
              {level === 'lane' && lane && <Lineage laneId={lane} />}
              {level === 'agent' && agent && <AgentTimeline id={agent} />}
            </div>
          )}
          {MINE && waiting && !listing && !ALL && !(drawn && graph !== 'swarm') && <div className="loading" role="status">Reading your swarm from swarmd…</div>}
        </section>
        {panelOpen && !listing && (MINE ? ALL && level === 'network' && <StrataPanel /> : <DetailPanel net={net} />)}
      </main>
      <PatchDialog />
    </div>
  );
}
