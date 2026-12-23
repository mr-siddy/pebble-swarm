import type { ReactNode } from 'react';
import type { SwarmSummary } from '../data/types';
import { POLICY_READS } from '../data/world';
import { count, pct, short, usd } from '../lib/format';
import { flyTo as flyMine, PRESETS as MINE_PRESETS } from '../mine/Rig';
import { go, useStore } from '../state/store';
import { Kv, THEMES } from '../ui/DetailPanel';
import { Pill } from '../views/parts';
import { allPresets, allRig, flyToIsle } from './Archipelago';
import { HUB, POLICY_HEX, POLICY_NAME, archipelago } from './layout';

/* Overlay, panel and navigator for the all-swarms archipelago, plus the switch between the two worlds. */

/** Switch between your swarm's world and the whole network's archipelago. */
export function ScopeToggle() {
  const scope = useStore((s) => s.scope);
  return (
    <div className="scope-toggle" role="group" aria-label="Which world to show">
      <button aria-pressed={scope === 'mine'} onClick={() => go('network')}>
        Your swarm
      </button>
      <button aria-pressed={scope === 'all'} onClick={() => go('all')}>
        Sample network
      </button>
    </div>
  );
}

/** Into the one swarm of the sample network that has a world of its own. */
export function enterYourSwarm() {
  go('sample');
  setTimeout(() => flyMine(MINE_PRESETS.whole.view, 0), 0);
}

const bucket = (n: number) => (n > 1e6 ? 'Very large' : n > 1e4 ? 'Large' : n > 300 ? 'Medium' : 'Small');

export function AllReadout() {
  const t = archipelago().net.totals;
  return (
    <div className="readout swarm-readout">
      <div className="ro-title">
        <b>The whole network</b>
      </div>
      <div className="totals">
        <div><b>{count(t.sessions)}</b> <span>sessions</span></div>
        <div><b>{count(t.active)}</b> <span>holding compute</span></div>
        <div><b>{t.swarms.toLocaleString('en-US')}</b> <span>swarms, one island each</span></div>
      </div>
      <p className="hint">Drag to orbit, scroll to zoom, W A S D to fly. Hover an island to see what it is; double-click to fly to it.</p>
    </div>
  );
}

export function AllViewpoints() {
  return (
    <nav className="viewpoints" aria-label="Viewpoints">
      {Object.entries(allPresets()).map(([k, p]) => (
        <button key={k} onClick={() => allRig().flyTo(p.view)}>{p.name}</button>
      ))}
    </nav>
  );
}

export function AllLegend() {
  return (
    <div className="legend arch-legend">
      {(['public', 'managed', 'sealed', 'owner'] as const).map((p) => (
        <b key={p}><i style={{ background: POLICY_HEX[p] }} />{POLICY_NAME[p]} rim</b>
      ))}
      <b><i style={{ background: '#ffd889', boxShadow: '0 0 4px #e9a64a' }} />Holding compute</b>
      <b><i style={{ background: '#c0412f', borderRadius: 0, clipPath: 'polygon(50% 0,100% 100%,0 100%)' }} />Leases fenced</b>
      <b><i style={{ background: '#bf8726', borderRadius: 0 }} />Your flag</b>
    </div>
  );
}

function YourSwarm({ s }: { s: SwarmSummary }) {
  const d = s.detail!;
  const o = archipelago().isles.find((x) => x.s.index === s.index)!;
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
        <button className="go ghost" onClick={() => flyToIsle(o)}>Fly to it</button>
      </div>
      {!d.opens && <p>A detailed world exists for parser-opt-v1 only in this sample.</p>}
      <p>{POLICY_READS[s.policy]}</p>
    </>
  );
}

function OtherSwarm({ s }: { s: SwarmSummary }) {
  const o = archipelago().isles.find((x) => x.s.index === s.index)!;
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
          ['Holding compute', s.active ? bucket(s.active).toLowerCase() === 'small' ? 'A few sessions' : bucket(s.active) : 'None'],
          ['Leases fenced recently', s.fenced ? 'Yes' : 'No'],
        ]}
      />
      <button className="go ghost" onClick={() => flyToIsle(o)}>Fly to it</button>
      <p><b style={{ fontWeight: 500, color: 'var(--ink)' }}>{THEMES[s.theme].name}.</b> {THEMES[s.theme].d}</p>
      <p className="note q">
        You see coarse aggregates only. Names, goals, budgets and individual agents stay with the owning tenant
        {hidden ? ', and here even the platform sees only status and usage' : ''}.
      </p>
    </>
  );
}

function Overview() {
  const { net, sectors } = archipelago();
  const c = net.control;
  return (
    <>
      <div>
        <h3>The whole network</h3>
        <h2>{short(net.totals.sessions)} sessions</h2>
      </div>
      <p className="ink">
        Every swarm is a floating island. What grows on it says how the swarm works; its rim is its trust policy. Islands are grouped into four skies around the control island.
      </p>
      <dl className="kv">
        {Object.values(sectors).map((s) => (
          <div key={s.policy} style={{ display: 'contents' }}>
            <dt><i className="dot" style={{ background: POLICY_HEX[s.policy], display: 'inline-block', width: 8, height: 8, borderRadius: 4, marginRight: 6 }} />{POLICY_NAME[s.policy]}</dt>
            <dd>{s.count.toLocaleString('en-US')} swarms, {pct(s.active / Math.max(1, s.sessions))} active</dd>
          </div>
        ))}
      </dl>
      <p className="note ink">
        All {c.graders.toLocaleString('en-US')} graders are busy and {c.gradingQueue.toLocaleString('en-US')} finalists are waiting, with a {c.graderWaitP95Min} min tail. The queue spirals round the grader keep on the control island.
      </p>
      <div className="btnrow">
        <button className="go" onClick={enterYourSwarm}>Enter your swarm</button>
      </div>
      <div>
        <h3>Reading the islands</h3>
        <ul className="legend-list">
          {(['grove', 'fields', 'village', 'summit', 'dome', 'fort'] as const).map((t) => (
            <li key={t}><b>{THEMES[t].name}:</b> {THEMES[t].shape.toLowerCase()}</li>
          ))}
          <li><b>Island width:</b> grows with the log of a swarm’s sessions</li>
          <li><b>Warm lights:</b> share of sessions holding compute now</li>
          <li><b>Red beacon:</b> leases were fenced recently</li>
        </ul>
      </div>
      <p>Other tenants are never named. You see each island’s policy, shape and rough size, as the network aggregate reports them.</p>
    </>
  );
}

export function AllPanel() {
  const sel = useStore((s) => s.sel);
  const select = useStore((s) => s.select);
  const { net } = archipelago();
  const c = net.control;
  let body: ReactNode;
  if (sel?.kind === 'swarm') {
    const s = net.swarms[sel.index];
    body = s.mine ? <YourSwarm s={s} /> : <OtherSwarm s={s} />;
  } else if (sel?.kind === 'grader')
    body = (
      <>
        <div><h3>Control island</h3><h2>Independent graders</h2></div>
        <div className="big">{c.gradingQueue.toLocaleString('en-US')} <small>finalists waiting</small></div>
        <Kv rows={[['Graders', c.graders.toLocaleString('en-US')], ['Busy', c.gradersBusy.toLocaleString('en-US')], ['Wait p95', `${c.graderWaitP95Min} min`], ['Each lit window', '100 graders']]} />
        <p>Graders run on separate identities and hardware, and never serve the swarm they grade. Each crate in the spiral is one frozen finalist in line.</p>
        <p className="note">Every grader is busy. Adding inference supply will not shorten this line; adding graders will.</p>
      </>
    );
  else if (sel?.kind === 'scheduler')
    body = (
      <>
        <div><h3>Control island</h3><h2>Scheduler and budget ledger</h2></div>
        <Kv rows={[['Shards', String(c.schedulerShards)], ['Dispatch p95', `${c.dispatchP95Ms} ms`], ['Leases per second', count(net.totals.leasesPerSec)]]} />
        <p>One budget authority per job. Shards split by region, trust policy and tenant. Every lease passes a locked budget check before any network call, and the scheduler never reads sealed content.</p>
      </>
    );
  else body = <Overview />;
  return (
    <aside className="panel" id="panel" aria-live="polite">
      {body}
      {sel && <button className="go ghost" onClick={() => select(null)}>Back to the network summary</button>}
    </aside>
  );
}

export function AllNavigator() {
  const { isles, sectors, reach } = archipelago();
  const sel = useStore((s) => s.sel);
  const select = useStore((s) => s.select);
  const largest = isles.filter((o) => !o.s.mine).sort((a, b) => b.s.sessions - a.s.sessions).slice(0, 8);
  const visit = (o: (typeof isles)[number]) => {
    select({ kind: 'swarm', index: o.s.index });
    flyToIsle(o);
  };
  const on = (o: (typeof isles)[number]) => sel?.kind === 'swarm' && sel.index === o.s.index;
  return (
    <nav className="nav" id="nav" aria-label="Navigator">
      <ul>
        <li className="grp">Your swarms</li>
        {isles.filter((o) => o.s.mine).map((o) => (
          <li key={o.s.id}>
            <button className="navbtn" aria-current={on(o) ? 'true' : undefined} onClick={() => visit(o)}>
              <i className="dot" style={{ background: POLICY_HEX[o.s.policy] }} />
              <span className="mono">{o.s.detail!.name}</span>
              <span className="count">{short(o.s.sessions)}</span>
            </button>
          </li>
        ))}
        <li>
          <button className="navbtn" onClick={enterYourSwarm}>Enter parser-opt-v1</button>
        </li>
        <li className="grp">Skies</li>
        {Object.values(sectors).map((s) => {
          const a = (s.a0 + s.a1) / 2;
          return (
            <li key={s.policy}>
              <button
                className="navbtn"
                onClick={() => allRig().flyTo({ tx: Math.cos(a) * reach * 0.55, tz: Math.sin(a) * reach * 0.55, dist: reach * 0.8, el: 0.55, az: Math.atan2(Math.cos(a), Math.sin(a)) })}
              >
                <i className="dot" style={{ background: POLICY_HEX[s.policy] }} />
                {POLICY_NAME[s.policy]}
                <span className="count">{short(s.count)}</span>
              </button>
            </li>
          );
        })}
        <li>
          <button className="navbtn" onClick={() => { select({ kind: 'grader' }); allRig().flyTo({ tx: 2, ty: HUB.y, tz: 2, dist: 44, el: 0.5 }); }}>
            Control island
          </button>
        </li>
        <li className="grp">Largest swarms</li>
        {largest.map((o) => (
          <li key={o.s.id}>
            <button className="navbtn" aria-current={on(o) ? 'true' : undefined} onClick={() => visit(o)}>
              <i className="dot" style={{ background: POLICY_HEX[o.s.policy] }} />
              {POLICY_NAME[o.s.policy]} swarm
              <span className="count">{bucket(o.s.sessions).toLowerCase()}</span>
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
