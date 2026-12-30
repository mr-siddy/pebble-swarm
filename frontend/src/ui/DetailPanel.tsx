import type { Network } from '../data/network';
import { activeCount, agentOf, laneOf, team } from '../data/model';
import type { SwarmSummary, Theme } from '../data/types';
import { POLICY_BANDS, POLICY_READS } from '../data/world';
import { count, pct, usd } from '../lib/format';
import { go, useStore } from '../state/store';
import { GRADERS_PER_PILLAR, getLayout } from '../world/layout';
import { GlyphKey, Pill, figureOf } from '../views/parts';
import { showPatch } from '../views/PatchDialog';

export const THEMES: Record<Theme, { name: string; shape: string; d: string }> = {
  grove: { name: 'Grove', shape: 'Search with feedback', d: 'Trees are tested artifacts. The search keeps growing from the strongest ones.' },
  fields: { name: 'Fields', shape: 'Independent trials', d: 'Each plot is one partition of inputs or seeds, worked separately and reduced at the barn.' },
  summit: { name: 'Summit', shape: 'Sequential investigation', d: 'One strong agent climbs a single route and leaves a cairn at each fresh-context restart.' },
  village: { name: 'Village', shape: 'Shared repository', d: 'Communities keep their own huts and bring changes to one central store, the integration queue.' },
  dome: { name: 'Dome', shape: 'Contents hidden', d: 'A sealed swarm. The control service knows it only by opaque IDs, resource class, status and usage.' },
  fort: { name: 'Fort', shape: 'Contents hidden', d: 'Runs in the customer’s own cluster. Only agreed status and billing fields come back.' },
};

const policyName = (p: string) => POLICY_BANDS.find((b) => b.key === p)!.name;
const policyTone = (p: string) => p;

export function Kv({ rows }: { rows: [string, React.ReactNode, boolean?][] }) {
  return (
    <dl className="kv">
      {rows.map(([k, v, mono]) => (
        <div key={k} style={{ display: 'contents' }}>
          <dt>{k}</dt>
          <dd className={mono ? 'mono' : undefined}>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

function Landscape() {
  return (
    <div>
      <h3>Reading the landscape</h3>
      <p>Each small world is a swarm. Its landform says how the swarm works; its rim keeps the trust-policy colour.</p>
      <dl className="kv" style={{ marginTop: 6 }}>
        {(['grove', 'fields', 'summit', 'village', 'dome'] as Theme[]).map((t) => (
          <div key={t} style={{ display: 'contents' }}>
            <dt style={{ color: 'var(--ink)' }}>{t === 'dome' ? 'Dome, fort' : THEMES[t].name}</dt>
            <dd>{THEMES[t].shape}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function MySwarm({ s }: { s: SwarmSummary }) {
  const d = s.detail!;
  const flyTo = useStore((st) => st.flyTo);
  const spentPct = (d.spentMicros / d.capMicros) * 100;
  const heldPct = (d.heldMicros / d.capMicros) * 100;
  const resPct = (d.gradingReserveMicros / d.capMicros) * 100;
  return (
    <>
      <div>
        <h3>Your swarm</h3>
        <h2 className="mono">{d.name}</h2>
      </div>
      <div><Pill tone={policyTone(s.policy)}>{policyName(s.policy)}</Pill></div>
      <p className="ink">{d.goal}</p>
      <div>
        <div className="meter" role="img" aria-label={`Spent ${usd(d.spentMicros)} of ${usd(d.capMicros)}`}>
          <i style={{ width: spentPct + '%', background: 'var(--managed)' }} />
          <i style={{ width: heldPct + '%', background: 'var(--owner)' }} />
          <i style={{ flex: 1 }} />
          <i style={{ width: resPct + '%', background: 'var(--sealed)' }} />
        </div>
        <p style={{ marginTop: 4, fontSize: 12 }}>
          <span className="mono">{usd(d.spentMicros)}</span> settled, <span className="mono">{usd(d.heldMicros)}</span> held, <span className="mono">{usd(d.gradingReserveMicros)}</span> kept for grading, of a <span className="mono">{usd(d.capMicros)}</span> cap
        </p>
      </div>
      <Kv
        rows={[
          ['Work shape', THEMES[s.theme].shape],
          ['Strategy', d.strategy],
          ['Sessions', `${count(s.active)} active of ${count(s.sessions)}`],
          ['Time', `${d.elapsedMin} of ${d.deadlineMin} min`],
          ['Queue pressure', pct(s.pressure)],
        ]}
      />
      <div className="btnrow">
        {d.opens ? (
          <button className="go" onClick={() => flyTo(s.index, true)}>Open this swarm</button>
        ) : (
          <button className="go" disabled title="Detailed views exist for parser-opt-v1 only in this sample">Open this swarm</button>
        )}
        <button className="go ghost" onClick={() => flyTo(s.index)}>Fly to it</button>
      </div>
      {!d.opens && <p>Detailed views exist for parser-opt-v1 only in this sample.</p>}
      <p><b style={{ fontWeight: 500, color: 'var(--ink)' }}>{THEMES[s.theme].name}.</b> {THEMES[s.theme].d}</p>
      <p>{POLICY_READS[s.policy]}</p>
    </>
  );
}

function OtherSwarm({ s }: { s: SwarmSummary }) {
  const lens = useStore((st) => st.lens);
  const flyTo = useStore((st) => st.flyTo);
  const hidden = s.policy === 'sealed' || s.policy === 'owner';
  const exact = lens === 'operator';
  const bucket = (n: number) => (n > 1e6 ? 'Very high' : n > 1e4 ? 'High' : n > 300 ? 'Medium' : 'Low');
  return (
    <>
      <div>
        <h3>{hidden ? policyName(s.policy) + ' swarm' : 'Another tenant’s swarm'}</h3>
        <h2>{exact && !hidden ? <span className="mono">{s.id}</span> : THEMES[s.theme].shape}</h2>
      </div>
      <div><Pill tone={s.policy}>{policyName(s.policy)}</Pill></div>
      <Kv
        rows={[
          ['Work shape', THEMES[s.theme].shape],
          ['Sessions', exact ? count(s.sessions) : bucket(s.sessions)],
          ['Holding compute', exact ? count(s.active) : bucket(s.active)],
          ...(exact ? ([['Queue pressure', pct(s.pressure)], ['Fenced recently', count(s.fenced)]] as [string, string][]) : []),
        ]}
      />
      <div className="btnrow">
        <button className="go ghost" onClick={() => flyTo(s.index)}>Fly to it</button>
      </div>
      <p><b style={{ fontWeight: 500, color: 'var(--ink)' }}>{THEMES[s.theme].name}.</b> {THEMES[s.theme].d}</p>
      <p className="note q">
        {exact
          ? hidden
            ? 'Even as operator you see counts and usage only. Contents, names and agent states never reach the control service.'
            : 'Operators see counts and states to run the network. Goals and artifacts stay with the tenant.'
          : `You see coarse aggregates only. Names, goals, budgets and individual agents stay with the owning tenant${hidden ? ', and here even the platform sees only status and usage' : ''}.`}
      </p>
    </>
  );
}

function NetworkOverview({ net }: { net: Network }) {
  const lens = useStore((s) => s.lens);
  const t = net.totals;
  const c = net.control;
  return (
    <>
      <div>
        <h3>The whole network</h3>
        <div className="big">{count(t.sessions)} <small>sessions</small></div>
      </div>
      <p className="ink">
        {count(t.active)} are holding a model slot or sandbox right now. The rest are parked: saved sessions waiting on a timer or a result, holding no compute.
      </p>
      <Kv
        rows={[
          ['Swarms', t.swarms.toLocaleString('en-US')],
          ['Machines', count(t.machines)],
          ['Model calls per second', count(t.leasesPerSec)],
          ['Dispatch p95', `${c.dispatchP95Ms} ms`],
        ]}
      />
      {lens === 'requester' && (
        <p>Your three swarms carry red flags. Click one, or pick it in the navigator, to fly there. Other tenants appear as density only.</p>
      )}
      {lens === 'contributor' && (
        <div>
          <h3>Your machines</h3>
          <Kv rows={[['Enrolled', '3'], ['Requests served today', '1,284'], ['Audits pending', '6'], ['Credits earned', '412']]} />
          <p style={{ marginTop: 6 }}>Red racks on the supply plain hold your machines. The bright arcs show the public swarms they serve right now.</p>
        </div>
      )}
      {lens === 'operator' && (
        <div>
          <h3>Network queues</h3>
          <Kv
            rows={[
              ...net.pools.map((p) => [p.name, `${pct(p.slotsBusy / p.slotsTotal)} busy`] as [string, string]),
              ['Graders', `${c.gradersBusy.toLocaleString('en-US')} of ${c.graders.toLocaleString('en-US')} busy`],
              ['Grading queue', `${c.gradingQueue.toLocaleString('en-US')} finalists`],
              ['Grader wait p95', `${c.graderWaitP95Min} min`],
            ]}
          />
          <p className="note" style={{ marginTop: 8 }}>
            Landforms rise with queue pressure in this lens. The tallest are swarms stuck behind the graders, not short of inference.
          </p>
        </div>
      )}
      <Landscape />
    </>
  );
}

function NodePanel({ net }: { net: Network }) {
  const sel = useStore((s) => s.sel);
  const lens = useStore((s) => s.lens);
  const c = net.control;
  if (sel?.kind === 'grader')
    return (
      <>
        <div><h3>Control ledge</h3><h2>Independent graders</h2></div>
        <div className="big">{c.gradingQueue.toLocaleString('en-US')} <small>finalists waiting</small></div>
        <Kv rows={[['Graders', c.graders.toLocaleString('en-US')], ['Busy', c.gradersBusy.toLocaleString('en-US')], ['Wait p95', `${c.graderWaitP95Min} min`], ['Each pillar', `${GRADERS_PER_PILLAR} graders`]]} />
        <p>Graders run on separate identities and hardware, and never serve the swarm they grade. Each small block in front of the bank is one frozen finalist in line.</p>
        <p className="note">Every grader is busy. Adding inference supply will not shorten this line; adding graders will.</p>
      </>
    );
  if (sel?.kind === 'scheduler')
    return (
      <>
        <div><h3>Control ledge</h3><h2>Scheduler and budget ledger</h2></div>
        <Kv rows={[['Shards', String(c.schedulerShards)], ['Dispatch p95', `${c.dispatchP95Ms} ms`], ['Leases per second', count(net.totals.leasesPerSec)]]} />
        <p>One budget authority per job. Shards split by region, trust policy and tenant. Every lease passes a locked budget check before any network call, and the scheduler never reads sealed content.</p>
      </>
    );
  if (sel?.kind === 'pool') {
    const L = getLayout(net);
    const r = L.racks[sel.rack];
    const p = net.pools.find((x) => x.pool === sel.pool)!;
    const txt = {
      community: 'A contributed machine runs a signed outbound worker with a fixed inference service. Generated code never runs here.',
      managed: 'Runs sandboxes, private endpoints and the integration queue.',
      tee: 'Keys are released only after attestation of hardware and measured software. The cream cap marks an attested host.',
      customer: 'The customer’s own cluster. Data and keys never leave it.',
    }[sel.pool];
    return (
      <>
        <div><h3>{p.name}</h3><h2>Rack of {count(r.machines)} machines</h2></div>
        {r.mine && lens === 'contributor' && <div><Pill tone="bad">Includes your machine</Pill></div>}
        <Kv rows={[['Busy', pct(r.util)], ['Pool machines', count(p.machines)], ['Pool slots busy', pct(p.slotsBusy / p.slotsTotal)]]} />
        <p>{txt}</p>
        <p>Box height is how busy the rack is.</p>
      </>
    );
  }
  return null;
}

export function DetailPanel({ net }: { net: Network | null }) {
  const s = useStore();
  const m = s.swarm;
  let body: React.ReactNode;
  if (s.level === 'network' && net) {
    if (s.sel?.kind === 'swarm') {
      const sw = net.swarms[s.sel.index];
      body = sw.mine ? <MySwarm s={sw} /> : <OtherSwarm s={sw} />;
    } else if (s.sel) body = <NodePanel net={net} />;
    else body = <NetworkOverview net={net} />;
    if (s.sel) body = (
      <>
        {body}
        <button className="go ghost" onClick={() => s.select(null)}>Back to the network summary</button>
      </>
    );
  } else if (s.level === 'swarm') {
    body = (
      <>
        <div><h3>Swarm level</h3><h2>{s.view === 'map' ? 'Who is talking to whom?' : 'Will it finish in time and under cap?'}</h2></div>
        {s.view === 'map' ? <p>{m.text.map}</p> : m.headline && <p className="note ink">{m.headline}</p>}
        <Kv rows={[
          ['Agents', `${team(m.agents).length}, ${activeCount(m)} active`],
          ['Communities', m.lanes.length === m.lanes.filter((l) => l.chosen).length ? String(m.lanes.length) : `${m.lanes.length} proposed, ${m.lanes.filter((l) => l.chosen).length} built`],
          ['Messages', String(m.messages.length)],
          ['Finalist', m.finalist ? <span className="mono">{m.finalist.id}</span> : 'none yet'],
          [m.live ? 'Compute' : 'Machines', m.machines.map((x) => x.id).join(', '), true],
        ]} />
        <GlyphKey />
      </>
    );
  } else if (s.level === 'lane' && s.lane) {
    const L = laneOf(m, s.lane);
    const n = L?.nodes.find((x) => x.id === s.artifact) ?? L?.nodes[L.nodes.length - 1];
    const patch = m.artifacts.find((x) => x.id === n?.id)?.patch;
    body = (
      <>
        <div><h3>Community level</h3><h2>Which approach is winning, and on what evidence?</h2></div>
        {n ? (<>
        <div><h3>Selected artifact</h3><h2 className="mono">{n.id}</h2></div>
        <p className="ink">{n.title}</p>
        <Kv rows={[[n.ratio !== undefined || !m.live ? 'Runtime ratio' : 'Result', figureOf(n), true], ['Visible tests', n.tests, true], ['Parent', n.parent ?? 'none', true], ['Author', n.by ?? (n.parent ? 'server merge' : 'pinned')], ...(m.live ? ([['Check', n.label]] as [string, string][]) : [])]} />
        <p>{n.note}</p>
        <div className="btnrow">
          {n.by && <button className="go" onClick={() => go('agent-' + n.by)}>Open {n.by} timeline</button>}
          {patch && m.jobId && <button className="go ghost" onClick={() => showPatch(m.jobId!, patch, `Patch ${n.id}`)}>Read the patch</button>}
        </div>
        </>) : <p>Nothing has been tested here yet.</p>}
      </>
    );
  } else if (s.agent) {
    const a = agentOf(m, s.agent);
    body = a && (
      <>
        <div><h3>Agent level</h3><h2>What did it do, and why was it stopped or retried?</h2></div>
        <Kv rows={[
          ['Role', a.role],
          ['Community', laneOf(m, a.lane)?.name],
          ['Served by', a.machine ?? 'unknown', true],
          ...(m.live ? a.facts : ([['Model and test turns', String(a.turns.filter((t) => t.k === 'model' || t.k === 'test').length)]] as [string, string][])),
          ['Settled cost', usd(a.costMicros), true],
        ]} />
        {a.stopped && <p className="note">{a.stopped}</p>}
        {a.note && <p className="note q">{a.note}</p>}
        <GlyphKey />
      </>
    );
  }
  return (
    <aside className="panel" id="panel" aria-live="polite">
      {body}
    </aside>
  );
}
