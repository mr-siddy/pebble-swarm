import type { ReactNode } from 'react';
import type { SwarmSummary } from '../data/types';
import { POLICY_READS } from '../data/world';
import { count, pct, short, usd } from '../lib/format';
import { POLICY_NAME } from '../archipelago/layout';
import { enterYourSwarm } from '../archipelago/AllUi';
import { useStore } from '../state/store';
import { Kv, THEMES } from '../ui/DetailPanel';
import { Pill } from '../views/parts';
import { LAYER, MACHINES_PER_RACK, GRADERS_PER_CUBE, QUEUE, strata, swarmCubeOf } from './layout';
import { POLICY_CUBE, POOL_CUBE, POOL_NAME, flyToCube, strataPresets, strataRig } from './Strata';

/* Overlay, panel and navigator for the strata view of the whole network. */

const bucket = (n: number) => (n > 1e6 ? 'Very large' : n > 1e4 ? 'Large' : n > 300 ? 'Medium' : 'Small');

export function StrataReadout() {
  const t = strata().net.totals;
  return (
    <div className="readout swarm-readout">
      <div className="ro-title">
        <b>The whole network</b>
      </div>
      <div className="totals">
        <div><b>{count(t.sessions)}</b> <span>sessions</span></div>
        <div><b>{t.swarms.toLocaleString('en-US')}</b> <span>swarms, one cube each</span></div>
        <div><b>{count(t.machines)}</b> <span>machines</span></div>
      </div>
      <p className="hint">Click a cube to open that swarm’s world. Drag to orbit, scroll to zoom, W A S D to fly.</p>
    </div>
  );
}

export function StrataViewpoints() {
  return (
    <nav className="viewpoints" aria-label="Viewpoints">
      {Object.entries(strataPresets()).map(([k, p]) => (
        <button key={k} onClick={() => { useStore.getState().select(null); strataRig().flyTo(p.view); }}>{p.name}</button>
      ))}
    </nav>
  );
}

export function StrataLegend() {
  return (
    <div className="legend arch-legend">
      {(['public', 'managed', 'sealed', 'owner'] as const).map((p) => (
        <b key={p}><i style={{ background: POLICY_CUBE[p], borderRadius: 1 }} />{POLICY_NAME[p]}</b>
      ))}
      <b><i style={{ background: '#e9b55c', borderRadius: 1 }} />Warmer: more holding compute</b>
      <b><i style={{ background: '#d39a32', borderRadius: 1 }} />Your swarm</b>
      <b><i style={{ background: 'linear-gradient(90deg,#86a05a,#fbf6e6)', borderRadius: 3, width: 16, height: 4 }} />Lease flow</b>
    </div>
  );
}

function YourSwarm({ s }: { s: SwarmSummary }) {
  const d = s.detail!;
  const c = swarmCubeOf(s.index)!;
  return (
    <>
      <div>
        <h3>Your swarm</h3>
        <h2 className="mono">{d.name}</h2>
      </div>
      <div><Pill tone={s.policy}>{POLICY_NAME[s.policy]}</Pill></div>
      <p className="ink">{d.goal}</p>
      <Kv
        rows={[
          ['Work shape', THEMES[s.theme].shape],
          ['Sessions', `${count(s.active)} active of ${count(s.sessions)}`],
          ['Spent', `${usd(d.spentMicros)} of ${usd(d.capMicros)}`],
          ['Time', `${d.elapsedMin} of ${d.deadlineMin} min`],
        ]}
      />
      <div className="btnrow">
        {d.opens ? (
          <button className="go" onClick={enterYourSwarm}>Enter this world</button>
        ) : (
          <button className="go" disabled title="A detailed world exists for parser-opt-v1 only in this sample">Enter this world</button>
        )}
        <button className="go ghost" onClick={() => flyToCube(c)}>Fly to it</button>
      </div>
      {d.opens ? (
        <p>Above its cube is your swarm’s world in miniature: the same island, communities, stones and agents you can walk through inside.</p>
      ) : (
        <p>A detailed world exists for parser-opt-v1 only in this sample. Above its cube is the outline any viewer would see.</p>
      )}
      <p>{POLICY_READS[s.policy]}</p>
    </>
  );
}

function OtherSwarm({ s }: { s: SwarmSummary }) {
  const c = swarmCubeOf(s.index)!;
  const hidden = s.policy === 'sealed' || s.policy === 'owner';
  return (
    <>
      <div>
        <h3>Another tenant’s swarm</h3>
        <h2>{THEMES[s.theme].shape}</h2>
      </div>
      <div><Pill tone={s.policy}>{POLICY_NAME[s.policy]}</Pill></div>
      <Kv
        rows={[
          ['Size', bucket(s.sessions)],
          ['Holding compute', s.active ? (bucket(s.active) === 'Small' ? 'A few sessions' : bucket(s.active)) : 'None'],
          ['Leases fenced recently', s.fenced ? 'Yes' : 'No'],
          ['Depth in the stratum', c.level === 0 ? 'Surface' : c.level === 1 ? 'Second row down' : 'Third row down'],
        ]}
      />
      <button className="go ghost" onClick={() => flyToCube(c)}>Fly to it</button>
      <p><b style={{ fontWeight: 500, color: 'var(--ink)' }}>{THEMES[s.theme].name}.</b> {THEMES[s.theme].d}</p>
      <p className="note q">
        The world above its cube is drawn only from the network aggregate: shape, rough size and activity. Names, goals, budgets and agents stay with the owning tenant
        {hidden ? ', and here even the platform sees only status and usage' : ''}.
      </p>
    </>
  );
}

function Overview() {
  const { net, policyBands } = strata();
  const c = net.control;
  return (
    <>
      <div>
        <h3>The whole network</h3>
        <h2>{short(net.totals.sessions)} sessions</h2>
      </div>
      <p className="ink">
        Three strata, like layers of earth. Demand on top holds one cube per swarm, in bands by trust policy. Control in the middle schedules and grades. Supply below is the machines, one cube per rack.
      </p>
      <dl className="kv">
        {policyBands.map((b) => {
          const ss = net.swarms.filter((s) => s.policy === b.key);
          const sess = ss.reduce((a, s) => a + s.sessions, 0);
          const act = ss.reduce((a, s) => a + s.active, 0);
          return (
            <div key={b.key} style={{ display: 'contents' }}>
              <dt><i style={{ background: POLICY_CUBE[b.key], display: 'inline-block', width: 9, height: 9, borderRadius: 1, marginRight: 6 }} />{POLICY_NAME[b.key]}</dt>
              <dd>{b.count.toLocaleString('en-US')} swarms, {pct(act / Math.max(1, sess))} active</dd>
            </div>
          );
        })}
      </dl>
      <p className="note ink">
        All {c.graders.toLocaleString('en-US')} graders are busy and {c.gradingQueue.toLocaleString('en-US')} finalists are waiting, with a {c.graderWaitP95Min} min tail. The pile of small crates in front of the lit grader bank is that queue.
      </p>
      <div className="btnrow">
        <button className="go" onClick={() => {
          const c0 = strata().swarms.find((x) => x.s.detail?.opens)!;
          useStore.getState().select({ kind: 'swarm', index: c0.s.index });
          flyToCube(c0);
        }}>Open your swarm’s cube</button>
      </div>
      <div>
        <h3>Reading the strata</h3>
        <ul className="legend-list">
          <li><b>Surface cubes:</b> the largest swarms; smaller ones lie beneath</li>
          <li><b>Warmer cube:</b> more of its sessions hold compute now</li>
          <li><b>Lease flows:</b> from each policy band to the pools allowed to serve it; width is leases</li>
          <li><b>Lit cubes on the ledge:</b> ten graders each</li>
          <li><b>Supply cube:</b> a rack of {MACHINES_PER_RACK} machines; lighter is busier</li>
        </ul>
      </div>
      <p>Nothing about a swarm is shown until you open its cube, and other tenants are never named.</p>
    </>
  );
}

export function StrataPanel() {
  const sel = useStore((s) => s.sel);
  const select = useStore((s) => s.select);
  const { net } = strata();
  const c = net.control;
  let body: ReactNode;
  if (sel?.kind === 'swarm') {
    const s = net.swarms[sel.index];
    body = s.mine ? <YourSwarm s={s} /> : <OtherSwarm s={s} />;
  } else if (sel?.kind === 'grader')
    body = (
      <>
        <div><h3>Control stratum</h3><h2>Independent graders</h2></div>
        <div className="big">{QUEUE.toLocaleString('en-US')} <small>finalists waiting</small></div>
        <Kv rows={[['Graders', c.graders.toLocaleString('en-US')], ['Busy', c.gradersBusy.toLocaleString('en-US')], ['Wait p95', `${c.graderWaitP95Min} min`], ['Each lit cube', `${GRADERS_PER_CUBE} graders`]]} />
        <p>Graders run on separate identities and hardware, and never serve the swarm they grade. Each small crate in the pile is one frozen finalist in line.</p>
        <p className="note">Every grader is busy. Adding inference supply will not shorten this line; adding graders will.</p>
      </>
    );
  else if (sel?.kind === 'scheduler')
    body = (
      <>
        <div><h3>Control stratum</h3><h2>Scheduler and budget ledger</h2></div>
        <Kv rows={[['Shards', String(c.schedulerShards)], ['Dispatch p95', `${c.dispatchP95Ms} ms`], ['Leases per second', count(net.totals.leasesPerSec)]]} />
        <p>One budget authority per job. Shards split by region, trust policy and tenant. Every lease passes a locked budget check before any network call, and the scheduler never reads sealed content.</p>
      </>
    );
  else if (sel?.kind === 'pool') {
    const p = net.pools.find((x) => x.pool === sel.pool)!;
    const txt = {
      community: 'Contributed machines run a signed outbound worker with a fixed inference service. Generated code never runs here.',
      managed: 'Runs sandboxes, private endpoints and the integration queue.',
      tee: 'Keys are released only after attestation of hardware and measured software.',
      customer: 'The customer’s own clusters. Data and keys never leave them.',
    }[sel.pool];
    body = (
      <>
        <div><h3>Supply stratum</h3><h2>{POOL_NAME[sel.pool]}</h2></div>
        <Kv rows={[['Machines', count(p.machines)], ['This cube', `a rack of ${MACHINES_PER_RACK}`], ['Slots busy', pct(p.slotsBusy / p.slotsTotal)]]} />
        <p>{txt}</p>
      </>
    );
  } else body = <Overview />;
  return (
    <aside className="panel" id="panel" aria-live="polite">
      {body}
      {sel && <button className="go ghost" onClick={() => select(null)}>Back to the network summary</button>}
    </aside>
  );
}

export function StrataNavigator() {
  const { swarms, policyBands, poolBands } = strata();
  const sel = useStore((s) => s.sel);
  const select = useStore((s) => s.select);
  const mine = swarms.filter((c) => c.s.mine);
  const largest = swarms.filter((c) => !c.s.mine).sort((a, b) => b.s.sessions - a.s.sessions).slice(0, 6);
  const open = (c: (typeof swarms)[number]) => {
    select({ kind: 'swarm', index: c.s.index });
    flyToCube(c);
  };
  const on = (c: (typeof swarms)[number]) => sel?.kind === 'swarm' && sel.index === c.s.index;
  const rig = strataRig();
  const P = strataPresets();
  return (
    <nav className="nav" id="nav" aria-label="Navigator">
      <ul>
        <li className="grp">Your swarms</li>
        {mine.map((c) => (
          <li key={c.s.id}>
            <button className="navbtn" aria-current={on(c) ? 'true' : undefined} onClick={() => open(c)}>
              <i className="dot" style={{ background: POLICY_CUBE[c.s.policy] }} />
              <span className="mono">{c.s.detail!.name}</span>
              <span className="count">{short(c.s.sessions)}</span>
            </button>
          </li>
        ))}
        <li><button className="navbtn" onClick={enterYourSwarm}>Enter parser-opt-v1</button></li>
        <li className="grp">Strata</li>
        <li><button className="navbtn" onClick={() => rig.flyTo(P.demand.view)}>Demand<span className="count">swarms</span></button></li>
        <ul>
          {policyBands.map((b) => (
            <li key={b.key}>
              <button className="navbtn" onClick={() => rig.flyTo({ tx: (b.x0 + b.x1) / 2, ty: LAYER.demand.y, tz: LAYER.demand.zc, dist: Math.max(40, (b.x1 - b.x0) * 2.2), el: 0.6, az: -0.15 })}>
                <i className="dot" style={{ background: POLICY_CUBE[b.key] }} />
                {POLICY_NAME[b.key]}
                <span className="count">{short(b.count)}</span>
              </button>
            </li>
          ))}
        </ul>
        <li><button className="navbtn" onClick={() => { select({ kind: 'grader' }); rig.flyTo(P.control.view); }}>Control<span className="count">graders</span></button></li>
        <li><button className="navbtn" onClick={() => rig.flyTo(P.supply.view)}>Supply<span className="count">machines</span></button></li>
        <ul>
          {poolBands.map((b) => (
            <li key={b.key}>
              <button className="navbtn" onClick={() => rig.flyTo({ tx: (b.x0 + b.x1) / 2, ty: LAYER.supply.y, tz: LAYER.supply.zc, dist: Math.max(30, (b.x1 - b.x0) * 2), el: 0.55, az: -0.15 })}>
                <i className="dot" style={{ background: POOL_CUBE[b.key] }} />
                {POOL_NAME[b.key]}
                <span className="count">{short(b.count)}</span>
              </button>
            </li>
          ))}
        </ul>
        <li className="grp">Largest swarms</li>
        {largest.map((c) => (
          <li key={c.s.id}>
            <button className="navbtn" aria-current={on(c) ? 'true' : undefined} onClick={() => open(c)}>
              <i className="dot" style={{ background: POLICY_CUBE[c.s.policy] }} />
              {POLICY_NAME[c.s.policy]} swarm
              <span className="count">{bucket(c.s.sessions).toLowerCase()}</span>
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
