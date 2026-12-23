import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError, type Comparison, type Experiment, type ExperimentBrief, type Interval, type Run } from '../data/api';
import { bar, DIFFERENCE, grid, intervalText, minutes, RATIO, signedPct, times, type Axis } from '../data/experiment';
import { OUTCOME, strategyName } from '../data/live';
import { pct, usd } from '../lib/format';
import { exampleTasks, useCommand } from '../state/command';
import { fail, openJob, useSession } from '../state/session';
import { go } from '../state/store';
import { Cmd, SignIn } from './JobsView';
import { Pill } from './parts';

/*
 * Experiments: the same tasks run with each strategy. Every number, verdict and caution comes from
 * swarmd's report (src/swarm/experiment_report.py); nothing here is worked out or invented.
 */

const EVERY_MS = 3000;
const STATE: Record<ExperimentBrief['state'], { text: string; tone: string }> = {
  running: { text: 'Running', tone: 'ok' },
  paused: { text: 'Paused', tone: 'warn' },
  done: { text: 'Finished', tone: 'muted' },
  cancelled: { text: 'Cancelled', tone: 'muted' },
};
const cost = (e: ExperimentBrief, micros: number) => (e.cost_is_estimate ? 'about ' : '') + usd(micros);

export function ExperimentsView({ id }: { id: string | null }) {
  const status = useSession((s) => s.status);
  const problem = useSession((s) => s.problem);
  return (
    <>
      {problem && <p className="note ink" role="alert">{problem}</p>}
      {status === 'sample' ? <><div className="c-title"><h1>Experiments</h1></div><SignIn /></>
        : status === 'loading' ? <p className="c-sub">Connecting to swarmd…</p>
        : id ? <One id={id} /> : <List />}
    </>
  );
}

/** Reads now, and again every few seconds while the page is visible. What was read last stays on screen. */
function usePolled<T>(read: () => Promise<T>) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const again = useRef<() => Promise<void>>(async () => {});
  useEffect(() => {
    let live = true;
    let round = 0;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async (force = false) => {
      const mine = ++round;
      clearTimeout(timer);
      if (force || !document.hidden) {
        try {
          const d = await read();
          if (!live || mine !== round) return;
          setData(d);
          setError(null);
        } catch (e) {
          if (!live || mine !== round) return;
          if (e instanceof ApiError && (e.status === 401 || e.status === 0)) fail(e);
          else setError((e as Error).message);
        }
      }
      if (live && mine === round && api.signedIn()) timer = setTimeout(tick, EVERY_MS);
    };
    again.current = () => tick(true);
    void tick(true);
    return () => { live = false; clearTimeout(timer); };
  }, [read]);
  return { data, error, reload: () => again.current() };
}

function List() {
  const command = useCommand();
  const start = `${command} experiment start ${exampleTasks(command)}`;
  const { data, error } = usePolled(api.experiments);
  return (
    <>
      <div className="c-title"><h1>Experiments</h1></div>
      <p className="c-sub">An experiment runs the same tasks with each strategy, one swarm at a time, and compares what an accepted result costs.</p>
      <div className="jobs">
        {error && <p className="note" role="alert">{error}</p>}
        {data && (data.length ? (
          <div className="scroll">
            <table>
              <thead><tr><th>Experiment</th><th>State</th><th>Kind</th><th>Model</th><th className="n">Runs</th><th className="n">Cost</th><th>Started</th></tr></thead>
              <tbody>
                {data.map((e) => (
                  <tr key={e.id}>
                    <td><a className="mono" href={'#experiment-' + e.id}>{e.name}</a></td>
                    <td><Pill tone={STATE[e.state].tone}>{STATE[e.state].text}</Pill></td>
                    <td>{e.mode === 'trial' ? 'Trial, subscription' : 'API'}</td>
                    <td>{e.model}</td>
                    <td className="n">{e.counted_runs} of {e.total_runs}</td>
                    <td className="n">{cost(e, e.cost_micros)}</td>
                    <td>{new Date(e.created_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <p className="c-sub">No experiment has run here yet.</p>)}
        <section>
          <h2 className="sec">Start one from a terminal</h2>
          <p className="c-sub">It shows how many runs it will make and the most they can cost or take, then asks before starting.</p>
          <ul className="xp-cmds">
            <li>On your subscription, as a trial: <Cmd>{`${start} --source claude --trial`}</Cmd></li>
            <li>On an API key: <Cmd>{`${start} --source claude-api`}</Cmd></li>
          </ul>
        </section>
      </div>
    </>
  );
}

function One({ id }: { id: string }) {
  const read = useCallback(() => api.experiment(id), [id]);
  const { data: e, error, reload } = usePolled(read);
  return (
    <>
      <a className="xp-back" href="#experiments">All experiments</a>
      {error && <p className="note" role="alert">{error}</p>}
      {e ? <Report e={e} reload={reload} /> : !error && <p className="c-sub">Reading the experiment…</p>}
    </>
  );
}

function Report({ e, reload }: { e: Experiment; reload: () => Promise<void> }) {
  const r = e.report;
  return (
    <>
      <div className="c-title">
        <h1>{e.name}</h1>
        <Pill tone={STATE[e.state].tone}>{STATE[e.state].text}</Pill>
      </div>
      <p className="c-sub">
        {e.counted_runs} of {e.total_runs} runs finished with {e.model}. Cost{e.state === 'done' || e.state === 'cancelled' ? '' : ' so far'}: {cost(e, e.cost_micros)}, interrupted runs included.
      </p>
      {e.pause_reason && <p className="note xp-note">{e.pause_reason.startsWith('paused') ? 'P' + e.pause_reason.slice(1) : 'Paused: ' + e.pause_reason}.</p>}
      {e.mode === 'trial' && <p className="note q xp-note"><b>Trial on a subscription.</b> Costs are estimates from list prices. Do not combine these results with API results.</p>}
      <Controls e={e} reload={reload} />
      <div className="jobs xp">
        <section>
          <h2 className="sec">Results by strategy</h2>
          <div className="scroll">
            <table>
              <thead><tr><th>Strategy</th><th className="n">Accepted</th><th className="n">Cost per accepted{e.cost_is_estimate && ', est.'}</th><th className="n">Total cost{e.cost_is_estimate && ', est.'}</th><th className="n">Median time</th></tr></thead>
              <tbody>
                {r.strategies.map((s) => (
                  <tr key={s.strategy}>
                    <td>{strategyName(s.strategy)}</td>
                    <td className="n">{s.accepted} of {s.runs}</td>
                    <td className="n">{s.cost_per_accepted_micros === null ? '–' : usd(s.cost_per_accepted_micros)}</td>
                    <td className="n">{usd(s.cost_micros)}</td>
                    <td className="n">{minutes(s.median_s)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
        <section>
          <h2 className="sec">Compared with {strategyName(r.reference).toLowerCase()}</h2>
          <p className="c-sub">The dot is what was measured; the line is the 95% interval. A line that crosses the middle means the difference could be chance.</p>
          <div className="xp-plots">
            <Plot title="Share of runs accepted" ends={['fewer', 'more']} axis={DIFFERENCE} text={signedPct} rows={r.comparisons} pick={(c) => [c.accepted_difference, c.acceptance]} />
            <Plot title="Cost per accepted result" ends={['cheaper', 'dearer']} axis={RATIO} text={times} rows={r.comparisons} pick={(c) => [c.cost_ratio, c.cost]} />
          </div>
        </section>
        <section>
          <h2 className="sec">Before you rely on this</h2>
          <ul className="xp-notes">{r.notes.map((n) => <li key={n}>{n[0].toUpperCase() + n.slice(1)}.</li>)}</ul>
        </section>
        <Runs e={e} />
        <Within e={e} />
      </div>
    </>
  );
}

/** One row per strategy, all in one colour: the row's name says which it is. */
function Plot({ title, ends, axis, text, rows, pick }: { title: string; ends: [string, string]; axis: Axis; text: (v: number) => string; rows: Comparison[]; pick: (c: Comparison) => [Interval, string] }) {
  const at = (v: number) => `${v * 100}%`;
  return (
    <figure className="xp-plot">
      <figcaption>{title}</figcaption>
      {rows.map((c) => {
        const [x, verdict] = pick(c);
        const b = bar(x, axis);
        return (
          <div className="xp-row" key={c.strategy}>
            <div className="xp-name"><span>{strategyName(c.strategy)}</span><b>{verdict[0].toUpperCase() + verdict.slice(1)}</b></div>
            <div className="xp-track" aria-hidden="true">
              {axis.ticks.map((t) => <i key={t} className={t === axis.neutral ? 'mid' : 'tick'} style={{ left: at(axis.pos(t)) }} />)}
              {b && (b.to > b.from || b.cut.low || b.cut.high) && <i className={`span${b.cut.low ? ' cut-l' : ''}${b.cut.high ? ' cut-r' : ''}`} style={{ left: at(b.from), width: at(b.to - b.from) }} />}
              {b && b.at !== null && <i className="dot" style={{ left: at(b.at) }} />}
            </div>
            <small className="num">{intervalText(x, text)}</small>
          </div>
        );
      })}
      <div className="xp-axis" aria-hidden="true">{axis.ticks.map((t) => <span key={t} style={{ left: at(axis.pos(t)) }}>{axis.label(t)}</span>)}</div>
      <div className="xp-ends"><span>← {ends[0]}</span><span>{ends[1]} →</span></div>
    </figure>
  );
}

function Runs({ e }: { e: Experiment }) {
  return (
    <section>
      <h2 className="sec">Every run</h2>
      <p className="c-sub">Open one to see its swarm.</p>
      <div className="scroll">
        <table className="xp-runs">
          <thead><tr><th>Task</th>{e.strategies.map((s) => <th key={s}>{strategyName(s)}</th>)}</tr></thead>
          <tbody>
            {grid(e).map((row) => (
              <tr key={row.repeat + row.task}>
                <td><span className="mono">{row.task}</span>{e.repeats > 1 && <small> repeat {row.repeat}</small>}</td>
                {row.cells.map((r, i) => <td key={e.strategies[i]}>{r && <Cell r={r} />}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Cell({ r }: { r: Run }) {
  const last = r.tries[r.tries.length - 1];
  const interrupted = r.tries.filter((t) => t.state === 'interrupted');
  const look = r.state === 'counted' ? OUTCOME[last.outcome ?? ''] : undefined;
  const label = r.state === 'counted' ? <Pill tone={look?.tone ?? 'muted'}>{look?.text ?? last.outcome}</Pill>
    : r.state === 'running' ? <Pill tone="ok">Working</Pill> : <span className="xp-wait">Waiting</span>;
  return (
    <>
      {last?.job_id && r.state !== 'waiting'
        ? <button className="xp-open" aria-label={`Open ${r.task}, ${strategyName(r.strategy)}`} onClick={() => { void openJob(last.job_id!); go('network'); }}>{label}</button>
        : label}
      {r.state === 'counted' && <small className="num">{usd(last.cost_micros)}, {minutes(last.elapsed_s)}</small>}
      {interrupted.length > 0 && <small title={interrupted.map((t) => t.reason).join('; ')}>{r.state === 'waiting' ? 'Interrupted, will be repeated' : `Interrupted ${interrupted.length === 1 ? 'once' : interrupted.length + ' times'} before`}</small>}
    </>
  );
}

function Within({ e }: { e: Experiment }) {
  const shares = e.report.strategies[0]?.accepted_within.map((w) => w.share) ?? [];
  const cells = (k: 'time' | 'spend') => e.report.strategies.map((s) => (
    <tr key={s.strategy}><td>{strategyName(s.strategy)}</td>{s.accepted_within.map((w) => <td className="n" key={w.share}>{w[k]}</td>)}<td className="n">{s.runs}</td></tr>
  ));
  const table = (title: string, k: 'time' | 'spend') => (
    <div className="scroll">
      <table>
        <caption>{title}</caption>
        <thead><tr><th>Strategy</th>{shares.map((x) => <th className="n" key={x}>{pct(x)}</th>)}<th className="n">Runs</th></tr></thead>
        <tbody>{cells(k)}</tbody>
      </table>
    </div>
  );
  return (
    <section>
      <h2 className="sec">With less time or money</h2>
      <p className="c-sub">How many runs were accepted using at most this share of their limit.</p>
      <div className="xp-plots">{table('Of the time limit', 'time')}{table('Of the spending cap', 'spend')}</div>
    </section>
  );
}

/** Cancelling asks once more in place: it cannot be undone. */
function Controls({ e, reload }: { e: Experiment; reload: () => Promise<void> }) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (e.state === 'done' || e.state === 'cancelled') return null;
  const act = async (action: 'pause' | 'resume' | 'cancel') => {
    setBusy(true);
    setError(null);
    try {
      await api.changeExperiment(e.id, action);
      setAsking(false);
    } catch (x) {
      setError((x as Error).message);
    }
    await reload();
    setBusy(false);
  };
  return (
    <div className="btnrow xp-controls">
      {asking ? (
        <span className="confirm">
          Stop for good? The run in progress is cancelled; finished runs stay.
          <button className="ag plain danger" disabled={busy} onClick={() => act('cancel')}>Cancel experiment</button>
          <button className="ag plain" onClick={() => setAsking(false)}>Keep it</button>
        </span>
      ) : (
        <>
          {e.state === 'running'
            ? <button className="go ghost" disabled={busy} title="The run in progress finishes and counts" onClick={() => act('pause')}>Pause after this run</button>
            : <button className="go" disabled={busy} onClick={() => act('resume')}>Resume</button>}
          <button className="go ghost" onClick={() => setAsking(true)}>Cancel…</button>
        </>
      )}
      {error && <small role="alert">{error}</small>}
    </div>
  );
}
