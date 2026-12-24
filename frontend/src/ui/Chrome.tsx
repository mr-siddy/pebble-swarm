import { useMemo } from 'react';
import type { Network } from '../data/network';
import { sampleSwarm } from '../data/sample';
import { laneOf } from '../data/model';
import type { Lens, Policy } from '../data/types';
import { count, short } from '../lib/format';
import { useSession } from '../state/session';
import { go, useStore, WORLD_MODE } from '../state/store';
import { flyCam, HOME } from '../world/CameraRig';
import { NETWORK_BUDGET } from '../world/grainBuffers';
import { Glyph } from '../views/parts';

const LENSES: { key: Lens; name: string }[] = [
  { key: 'requester', name: 'Requester' },
  { key: 'contributor', name: 'Contributor' },
  { key: 'operator', name: 'Operator' },
];

function Mark() {
  // three terraces, back to front
  return (
    <svg width="20" height="18" viewBox="0 0 20 18" aria-hidden="true">
      <path d="M3 2h14l-1.5 3h-11z" fill="var(--public)" />
      <path d="M2 7.5h16l-1.5 3h-13z" fill="var(--ink)" />
      <path d="M1 13h18l-1.5 3h-15z" fill="var(--managed)" />
    </svg>
  );
}

const Name = () => <span className="brand-name">Pebble Swarm<small>Open Decentral Swarm Intelligence for Humankind</small></span>;

/** The way around: your swarms, your experiments, and the swarm that is open. */
function MineBar() {
  const s = useStore();
  const status = useSession((x) => x.status);
  const problem = useSession((x) => x.problem);
  const listing = s.level === 'chat' || s.level === 'jobs' || s.level === 'experiments';
  const world = s.level === 'graph' && s.graph !== 'swarm';
  const all = (s.scope === 'all' && !listing) || (world && s.graph === 'all');
  const inside = !listing && !all && !world;
  const drawn = s.level === 'graph';
  const { swarm } = s;
  const real = world ? status !== 'sample' && !all : listing ? status !== 'sample' : swarm.live && !all;
  return (
    <header className="top">
      <a className="brand" href="#jobs"><Mark /><Name /></a>
      <nav className="places" aria-label="Main">
        <a href={s.chat && s.level !== 'chat' ? '#chat-' + s.chat : '#chat'} aria-current={s.level === 'chat' ? 'page' : undefined}>Chat</a>
        <a href="#jobs" aria-current={s.level === 'jobs' ? 'page' : undefined}>Swarms</a>
        <a href="#experiments" aria-current={s.level === 'experiments' ? 'page' : undefined}>Experiments</a>
        <a href="#graph" aria-current={world && !all ? 'page' : undefined}>World</a>
        <a className="this" href={drawn && inside ? '#graph-swarm' : '#network'} aria-current={inside ? 'page' : undefined}>
          <i className={'dot ' + (swarm.open ? 'live' : '')} aria-hidden="true" />
          <b>{swarm.name}</b>
          <span>{swarm.live ? swarm.pills[1]?.text : 'sample'}</span>
        </a>
        {all && <a href={drawn ? '#graph-all' : '#all'} aria-current="page">Sample network</a>}
      </nav>
      {(inside || all) && (
        <div className="seg" role="group" aria-label="How to show it">
          <button aria-pressed={!drawn} onClick={() => go(all ? 'all' : 'network')}>Island</button>
          <button aria-pressed={drawn} onClick={() => go(all ? 'graph-all' : 'graph-swarm')}>Graph</button>
        </div>
      )}
      {all && !drawn && <button className="tog" aria-pressed={s.navOpen} aria-controls="nav" onClick={s.toggleNav}>Navigator</button>}
      {real ? (
        status === 'offline' ? <span className="sample bad" title={problem ?? ''}>Service not answering, retrying</span>
        : <span className="sample on" title="Read from swarmd on this machine">{status !== 'live' ? 'Connecting' : listing || world ? 'Your data' : swarm.open ? 'Live' : 'Finished'}</span>
      ) : <a className="sample" href="#jobs" title="Invented data, not one of your swarms">Sample data</a>}
      {all && !drawn && <button className="tog" aria-pressed={s.panelOpen} aria-controls="panel" onClick={s.togglePanel}>Details</button>}
    </header>
  );
}

export const TopBar = () => (WORLD_MODE === 'mine' ? <MineBar /> : <NetworkBar />);

function NetworkBar() {
  const s = useStore();
  const levels: [string | null, string, string][] = [
    ['network', 'Network', ''],
    ['swarm', 'Swarm', s.swarm.name],
    [s.lastLane && 'lane-' + s.lastLane, 'Community', laneOf(s.swarm, s.lastLane)?.name ?? ''],
    [s.lastAgent && 'agent-' + s.lastAgent, 'Agent', s.lastAgent ?? ''],
  ];
  const at = { chat: -1, jobs: -1, experiments: -1, graph: -1, network: 0, swarm: 1, lane: 2, agent: 3 }[s.level];
  return (
    <header className="top">
      <button className="tog" aria-pressed={s.navOpen} aria-controls="nav" onClick={s.toggleNav}>Navigator</button>
      <span className="brand"><Mark /><Name /></span>
      <nav className="levels" aria-label="Zoom level">
        {levels.map(([h, t, sub], i) => (
          <a key={t} href={h ? '#' + h : undefined} aria-disabled={!h || undefined} aria-current={i === at ? 'page' : undefined}>
            <kbd>{i + 1}</kbd>
            {t}
            {sub && <span>{sub}</span>}
          </a>
        ))}
      </nav>
      <div className="lens" role="group" aria-label="Lens: whose view of the network">
        {LENSES.map((l) => (
          <button key={l.key} aria-pressed={s.lens === l.key} onClick={() => s.setLens(l.key)}>{l.name}</button>
        ))}
      </div>
      <span className="sample" title="Invented data">Sample data</span>
      <button className="tog" aria-pressed={s.panelOpen} aria-controls="panel" onClick={s.togglePanel}>Details</button>
    </header>
  );
}

const DOT: Record<Policy, string> = { public: 'var(--public)', managed: 'var(--managed)', sealed: 'var(--sealed)', owner: 'var(--owner)' };

export function Navigator({ net }: { net: Network }) {
  const level = useStore((s) => s.level);
  const view = useStore((s) => s.view);
  const lane = useStore((s) => s.lane);
  const agent = useStore((s) => s.agent);
  const lens = useStore((s) => s.lens);
  const flyTo = useStore((s) => s.flyTo);
  const mine = useMemo(() => net.swarms.filter((s) => s.mine), [net]);
  const largest = useMemo(() => [...net.swarms].filter((s) => !s.mine).sort((a, b) => b.sessions - a.sessions).slice(0, 6), [net]);
  const cur = (h: string) => {
    if (h === 'network') return level === 'network';
    if (h === 'swarm') return level === 'swarm' && view === 'map';
    if (h === 'swarm-pipeline') return level === 'swarm' && view === 'pipeline';
    if (h.startsWith('lane-')) return level === 'lane' && lane === h.slice(5);
    if (h.startsWith('agent-')) return level === 'agent' && agent === h.slice(6);
    return false;
  };
  const A = (h: string, body: React.ReactNode) => (
    <a href={'#' + h} aria-current={cur(h) ? 'page' : undefined}>{body}</a>
  );
  const anon = (p: Policy) => (p === 'sealed' ? 'Sealed swarm' : p === 'owner' ? 'Owner-only swarm' : p === 'managed' ? 'Managed swarm' : 'Public swarm');

  return (
    <nav className="nav" id="nav" aria-label="Navigator">
      <ul>
        <li>
          <a href="#network" aria-current={cur('network') ? 'page' : undefined} onClick={() => level === 'network' && flyCam(HOME, 1100)}>
            Network<span className="count">{short(net.totals.sessions)}</span>
          </a>
        </li>
        <li className="grp">Your swarms</li>
        {mine.map((s) => (
          <li key={s.id}>
            <button className="navbtn" onClick={() => (level === 'network' ? flyTo(s.index) : (go('network'), setTimeout(() => flyTo(s.index), 50)))}>
              <i className="dot" style={{ background: DOT[s.policy] }} />
              <span className="mono">{s.detail!.name}</span>
              <span className="count">{short(s.sessions)}</span>
            </button>
            {s.detail!.opens && (
              <ul>
                <li>{A('swarm', 'Colony map')}</li>
                <li>{A('swarm-pipeline', 'Pipeline')}</li>
                <li className="grp">Communities</li>
                {sampleSwarm.lanes.map((l) => (
                  <li key={l.id}>
                    {l.chosen ? A('lane-' + l.id, l.name) : <span className="navbtn dis">{l.name}, not built</span>}
                    <ul>
                      {sampleSwarm.agents.filter((a) => a.lane === l.id).map((a) => (
                        <li key={a.id}>{A('agent-' + a.id, <><Glyph id={a.id} size={14} /><span className="mono">{a.id}</span></>)}</li>
                      ))}
                    </ul>
                  </li>
                ))}
              </ul>
            )}
          </li>
        ))}
        <li className="grp">Largest swarms</li>
        {largest.map((s) => (
          <li key={s.id}>
            <button className="navbtn" onClick={() => (level === 'network' ? flyTo(s.index) : (go('network'), setTimeout(() => flyTo(s.index), 50)))}>
              <i className="dot" style={{ background: DOT[s.policy] }} />
              <span>{lens === 'operator' && (s.policy === 'public' || s.policy === 'managed') ? <span className="mono">{s.id}</span> : anon(s.policy)}</span>
              <span className="count">{short(s.sessions)}</span>
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}

/** Keeps the scale honest: how many sessions each grain stands for, right now. */
export function ScaleBar({ net }: { net: Network }) {
  const lod = useStore((s) => s.lod);
  const tier = lod.focus == null ? 0 : lod.perGrain <= 1 ? 2 : 1;
  const focusS = lod.focus != null ? net.swarms[lod.focus] : null;
  const focusName = focusS ? (focusS.detail?.name ?? (focusS.policy === 'sealed' || focusS.policy === 'owner' ? 'this swarm' : 'this swarm')) : '';
  return (
    <div className="scalebar" aria-live="polite">
      <div className="row">
        <span className="grain" aria-hidden="true" />
        <b>{lod.perGrain <= 1 ? 'One grain is one session' : `One grain ≈ ${Math.round(lod.perGrain).toLocaleString('en-US')} sessions`}</b>
      </div>
      <p>
        {tier === 0 && `${count(net.totals.sessions)} sessions in ${short(NETWORK_BUDGET)} grains. Zoom into a swarm to resolve it.`}
        {tier === 1 && `Close-up of ${focusName}: ${count(focusS!.sessions)} sessions. Zoom further for less, not more, per grain.`}
        {tier === 2 && `Every session in ${focusName} is drawn. Pale grains hold compute now; dark ones are parked.`}
      </p>
      <div className="ladder" aria-hidden="true">
        <i className={tier >= 0 ? 'on' : ''} />
        <i className={tier >= 1 ? 'on' : ''} />
        <i className={tier >= 2 ? 'on' : ''} />
      </div>
    </div>
  );
}

export function Totals({ net }: { net: Network }) {
  const t = net.totals;
  return (
    <div className="totals">
      <div><b>{count(t.sessions)}</b> <span>sessions</span></div>
      <div><b>{count(t.active)}</b> <span>holding compute</span></div>
      <div><b>{t.swarms.toLocaleString('en-US')}</b> <span>swarms</span></div>
      <div><b>{count(t.machines)}</b> <span>machines</span></div>
    </div>
  );
}

export function Legend() {
  return (
    <div className="legend">
      <b><i style={{ background: 'var(--public)' }} />Public</b>
      <b><i style={{ background: 'var(--managed)' }} />Managed private</b>
      <b><i style={{ background: 'var(--sealed)' }} />Sealed</b>
      <b><i style={{ background: 'var(--owner)' }} />Owner only</b>
      <b><i style={{ background: 'var(--bad)', borderRadius: 0, clipPath: 'polygon(0 0,100% 50%,0 100%)' }} />Your flag</b>
      <b><i style={{ background: '#fbf6e6', border: '1px solid var(--muted)' }} />Holding compute</b>
      <b><i style={{ background: '#3a352c' }} />Parked</b>
      <b><i style={{ background: '#988e76', width: 7, height: 7 }} />Density only, not yours to see</b>
    </div>
  );
}
