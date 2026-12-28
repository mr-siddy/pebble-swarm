import { Fragment } from 'react';
import { actName, agentOf, laneOf, plain, whoName, type ArtifactNode } from '../data/model';
import { clock, usdFine } from '../lib/format';
import { go, useStore, WORLD_MODE } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { Chip, Glyph, Pill, StatusPill } from './parts';

/* ---------- community: which approach is winning, on what evidence ---------- */

export function Lineage({ laneId }: { laneId: string }) {
  const { m } = useSwarm();
  const L = laneOf(m, laneId);
  const artifact = useStore((s) => s.artifact);
  const setArtifact = useStore((s) => s.setArtifact);
  if (!L) return null;
  const CW = 214;
  const RH = 122;
  const cols = Math.max(0, ...L.nodes.map((n) => n.col)) + 1;
  const rows = Math.max(0, ...L.nodes.map((n) => n.row)) + 1;
  const px = (n: ArtifactNode) => n.col * CW;
  const py = (n: ArtifactNode) => n.row * RH;

  return (
    <>
      <div className="c-title">
        <h1>{L.name}</h1>
        {!m.live && <Pill tone="public">Public</Pill>}
      </div>
      <p className="c-sub">
        {L.idea} {m.text.lineage}
      </p>
      <div className="tabs">
        <span className="lab">Lines of work</span>
        {m.lanes.filter((l) => l.chosen).map((l) => (
          <button key={l.id} aria-pressed={l.id === laneId} onClick={() => go('lane-' + l.id)}>{l.name}</button>
        ))}
        <span className="lab">Agents</span>
        {m.agents.filter((a) => a.lane === laneId).map((a) => (
          <Chip key={a.id} id={a.id} />
        ))}
      </div>
      {L.nodes.length === 0 && <p className="c-sub">Nothing has been tested here yet.</p>}
      <div className="scroll">
        <div className="tree" style={{ width: (cols - 1) * CW + 190, height: (rows - 1) * RH + 106 }}>
          <svg width="100%" height="100%" aria-hidden="true">
            {L.nodes.map((n) => {
              if (!n.parent) return null;
              const p = L.nodes.find((x) => x.id === n.parent);
              if (!p) return null;
              const x1 = px(p) + 186;
              const y1 = py(p) + 48;
              const x2 = px(n);
              const y2 = py(n) + 48;
              const mx = (x1 + x2) / 2;
              const frozen = n.status === 'frozen';
              return (
                <path key={n.id} d={`M${x1} ${y1}C${mx} ${y1} ${mx} ${y2} ${x2} ${y2}`} fill="none"
                  stroke={frozen ? 'var(--sealed)' : 'var(--muted)'} strokeWidth={frozen ? 2.5 : 1.5} />
              );
            })}
          </svg>
          {L.nodes.map((n) => (
            <button key={n.id + n.row} className={'node ' + n.status} style={{ left: px(n), top: py(n) }}
              aria-pressed={artifact === n.id} onClick={() => setArtifact(n.id)}>
              <small className="mono" style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                {n.by && <Glyph id={n.by} size={13} />}
                {whoName(m, n.id)}
                {n.by ? `, by ${whoName(m, n.by)}` : ''}
              </small>
              <b>{n.title}</b>
              <span style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginTop: 'auto' }}>
                <span className="r">{n.ratio !== undefined ? n.ratio.toFixed(2) + '×' : (n.figure ?? '…')}</span>
                <small>{n.figure ? '' : n.label + ', '}{n.tests}</small>
              </span>
            </button>
          ))}
        </div>
      </div>
    </>
  );
}

/* ---------- agent: what did it do, and why was it stopped or retried ---------- */

export function AgentTimeline({ id }: { id: string }) {
  const { m: swarm } = useSwarm();
  const a = agentOf(swarm, id);
  if (!a) return null;
  const { kinds } = swarm;
  let t = a.startSec;
  const events: { at: number; kind: string; detail: string; cost?: string; mono?: boolean }[] = [];
  for (const it of a.turns) {
    t = it.at ?? t;
    if (it.k === 'model' || it.k === 'test') {
      events.push({
        at: t,
        kind: it.k === 'model' ? `Model call on ${it.on}` : 'Sandbox test',
        detail: it.label,
        cost: usdFine(it.costMicros) + (it.open ? ' held' : ''),
      });
      t += it.sec;
    } else if (it.k === 'work') {
      events.push({ at: t, kind: 'Working', detail: it.label });
      t += it.sec;
    } else if (it.k === 'park') {
      events.push({ at: t, kind: 'Parked', detail: `${it.label}. No model slot or sandbox is held.` });
      t += it.sec;
    } else if (it.k === 'artifact') events.push({ at: t, kind: 'Patch', detail: `${whoName(swarm, it.id)} handed in` });
    else events.push({ at: t, kind: it.bad ? 'Lease' : 'Note', detail: it.label });
  }
  for (const x of a.acts ?? []) events.push({ at: x.at, kind: actName(x), detail: x.detail ? `${x.text} (${x.detail})` : x.text, mono: x.kind !== 'say' });
  if (a.acts?.length) events.sort((x, y) => x.at - y.at);
  const msgs = swarm.messages.map((m, i) => ({ m, i })).filter(({ m }) => m.from === id || m.to === id);
  return (
    <>
      <div className="c-title">
        <Glyph id={id} size={26} />
        <h1>{whoName(swarm, id)}</h1>
        <StatusPill status={a.status} />
        <span className="pill">{a.role}</span>
        {a.machine && <span className="pill">{a.machine}</span>}
        <span className="pill">{laneOf(swarm, a.lane)?.name}</span>
      </div>
      <p className="c-sub">{swarm.text.timeline}</p>
      <div className="tabs">
        <span className="lab">Agents</span>
        {swarm.agents.map((x) => (
          <button key={x.id} aria-pressed={x.id === id} onClick={() => go('agent-' + x.id)}>
            <Glyph id={x.id} size={14} />
            {whoName(swarm, x.id)}
          </button>
        ))}
      </div>
      <h2 className="sec">Turns</h2>
      <div className="scroll">
        <div className="strip">
          {a.turns.map((it, i) => (
            <Fragment key={i}>
              {(it.k === 'model' || it.k === 'test') && (
                <div className={`blk ${it.k === 'model' ? 'm' : 't'} ${it.open ? 'open' : ''}`} style={{ width: Math.max(46, Math.min(420, it.sec * 7)) }} title={it.label}>
                  <b>{it.k === 'model' ? 'Model' : 'Test'}</b>
                  <span className="mono">{it.open && it.sec === 0 ? 'now' : it.sec === 0 ? '<1s' : it.sec + 's'}</span>
                </div>
              )}
              {it.k === 'work' && (
                <div className={'blk w ' + (it.open ? 'open' : '')} style={{ width: Math.max(62, Math.min(260, it.sec * 3)) }} title={it.label}>
                  <b>Working</b>
                  <span className="mono">{it.open ? 'now' : it.sec + 's'}</span>
                </div>
              )}
              {it.k === 'park' && (
                <div className="blk p" title={it.label}>
                  <b>Parked</b>
                  <span className="mono">{it.sec ? it.sec + 's' : 'end'}</span>
                </div>
              )}
              {it.k === 'artifact' && <div className="blk a">{whoName(swarm, it.id)}</div>}
              {it.k === 'flag' && <div className={'blk f ' + (it.bad ? 'bad' : '')}>{it.label}</div>}
            </Fragment>
          ))}
        </div>
      </div>
      <h2 className="sec" style={{ marginTop: 16 }}>Messages in and out</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr><th className="n">Job clock</th><th>Direction</th><th>Message</th><th /></tr>
          </thead>
          <tbody>
            {msgs.map(({ m, i }) => (
              <tr key={i}>
                <td className="n">{clock(m.at)}</td>
                <td>{m.from === id ? 'Sent to ' + whoName(swarm, m.to) : 'Received from ' + whoName(swarm, m.from)}</td>
                <td>
                  <span style={{ color: kinds[m.kind].color, fontWeight: 500 }}>{kinds[m.kind].name}.</span> {plain(m.text)}
                </td>
                <td>
                  <button className="ag" style={{ paddingLeft: 7 }} onClick={() => { useStore.getState().jump(i); go(WORLD_MODE === 'mine' ? 'network' : 'swarm'); }}>Show</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {a.notes && (
        <>
          <h2 className="sec" style={{ marginTop: 18 }}>{a.shape === 'triangle' ? 'Its plan' : 'Notes it left for later agents'}</h2>
          <pre className="notes">{a.notes}</pre>
        </>
      )}
      <h2 className="sec" style={{ marginTop: 18 }}>Events</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr><th className="n">Job clock</th><th>Event</th><th>Detail</th><th className="n">Cost</th></tr>
          </thead>
          <tbody>
            {events.map((e, i) => (
              <tr key={i}>
                <td className="n">{clock(e.at)}</td>
                <td>{e.kind}</td>
                <td className={e.mono ? 'mono' : undefined}>{e.detail}</td>
                <td className="n">{e.cost ?? ''}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
