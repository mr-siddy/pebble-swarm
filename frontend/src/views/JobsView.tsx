import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { api, type JobBrief, type Source, type TaskInfo } from '../data/api';
import { swarmsOf } from '../data/chat';
import { briefOutcome, STRATEGY, strategyName } from '../data/live';
import { firstChoice, localView, loginName, whereToRun, type LocalView } from '../data/localModels';
import { stepsOfBrief } from '../data/steps';
import { usd } from '../lib/format';
import { StepMark } from '../mine/Overlay';
import { startCommands, useCommand } from '../state/command';
import { connectLocal, forget, poll, readLocal, useLocalConnect } from '../state/localConnect';
import { openJob, openSample, refresh, useSession } from '../state/session';
import { go, useStore } from '../state/store';
import { Pill } from './parts';

/* Your swarms: one for every project, and one for every task that belongs to none; a form to start one, and the compute it may use. */

export const Cmd = ({ children }: { children: string }) => <code className="cmd">{children}</code>;
const KIND: Record<Source['kind'], string> = { subscription: 'Your subscription', api: 'API key', endpoint: 'Model server' };
const CLI: Record<string, string> = { claude: 'Claude Code', codex: 'Codex' };

export function JobsView() {
  const status = useSession((s) => s.status);
  const problem = useSession((s) => s.problem);
  return (
    <>
      <div className="c-title"><h1>Swarms</h1></div>
      {problem && <p className="note ink" role="alert">{problem}</p>}
      {status === 'sample' ? <SignIn /> : status === 'loading' ? <p className="c-sub">Connecting to swarmd…</p> : <Connected />}
    </>
  );
}

export function SignIn() {
  const [first, second] = startCommands(useCommand());
  return (
    <div className="signin">
      <p className="c-sub">
        This page is not connected to a running swarm service, so it shows a sample swarm. To connect it, run {whereToRun(first)}: {!second && <Cmd>{first}</Cmd>}
      </p>
      {second && <ol>
        <li>Start the service: <Cmd>{first}</Cmd></li>
        <li>Open this page signed in: <Cmd>{second}</Cmd></li>
      </ol>}
      <button className="go ghost" onClick={() => { openSample(); go('network'); }}>Look around the sample swarm</button>
    </div>
  );
}

function Connected() {
  const jobs = useSession((s) => s.jobs);
  const online = useSession((s) => s.status === 'live');
  const [sources, setSources] = useState<Source[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => api.sources().then((s) => { setSources(s); setError(null); }, (e: Error) => setError(e.message));
  useEffect(() => {
    if (!online) return;
    void load();
    // a source connected in the terminal shows up when you come back here
    addEventListener('focus', load);
    return () => removeEventListener('focus', load);
  }, [online]);
  return (
    <div className="jobs">
      <section>
        {jobs.length ? <JobCards jobs={jobs} /> : <p className="c-sub">{online ? 'No swarm has run here yet. Start one below.' : 'They appear here once swarmd answers.'}</p>}
        <p className="c-sub samples">To look around: <button className="linkbtn" onClick={() => { openSample(); go('network'); }}>a sample swarm</button> or <a className="linkbtn" href="#all">a sample network of many</a>, both invented.</p>
      </section>
      {online && <div className="jobs-forms">
        <section>
          <h2 className="sec">Start a swarm</h2>
          <StartForm sources={sources} />
        </section>
        <section>
          <h2 className="sec">Connected compute</h2>
          {error && <p className="note">{error}</p>}
          <Sources sources={sources} reload={load} />
        </section>
      </div>}
    </div>
  );
}

const when = (iso: string) => {
  const d = new Date(iso);
  const today = d.toDateString() === new Date().toDateString();
  return today ? `today, ${d.toLocaleTimeString([], { timeStyle: 'short' })}` : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
};

/** One card per swarm: which it is, and how far its latest work got. */
function JobCards({ jobs }: { jobs: JobBrief[] }) {
  const last = useSession((s) => s.jobId);
  return (
    <ul className="swarms">
      {swarmsOf(jobs).map(({ id, name, latest: j, messages }) => {
        const running = j.state !== 'closed';
        const steps = stepsOfBrief(j);
        const now = steps.filter((x) => x.state === 'now').at(-1);
        const out = briefOutcome(j);
        return (
          <li key={id} className={running ? 'running' : undefined}>
            <button className="swarm-open" onClick={() => { useStore.getState().select(null); void openJob(j.job_id); go('network'); }}>
              <span className="sw-head">
                <b>{name}</b>
                {running ? <Pill tone={j.cancel_requested ? 'warn' : 'managed'}>{j.cancel_requested ? 'Cancelling' : now ? `${now.name}: ${now.says.toLowerCase()}` : 'Starting'}</Pill>
                  : <Pill tone={out?.tone ?? 'muted'}>{out?.text ?? j.outcome ?? 'Closed'}</Pill>}
              </span>
              <small>{j.typed ? `${messages} ${messages === 1 ? 'message' : 'messages'}` : strategyName(j.strategy)}, {when(j.created_at)}{j.spent_micros > 0 ? `, ${usd(j.spent_micros)} of ${usd(j.cap_micros)}` : ''}{last === j.job_id ? ', last opened' : ''}</small>
              <span className="mini">
                {steps.map((x) => (
                  <span key={x.id} className={'s-' + x.state}><StepMark state={x.state} /><b>{x.name}</b><small>{x.id === 'result' ? '' : x.says}</small></span>
                ))}
              </span>
            </button>
            {j.chat_id && <button className="ag plain" onClick={() => go('chat-' + j.chat_id)}>Write to it</button>}
            {running && !j.cancel_requested && <CancelJob id={j.job_id} />}
          </li>
        );
      })}
    </ul>
  );
}

/** Asks once more in place: stopping cannot be undone. */
export function CancelJob({ id }: { id: string }) {
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!asking) return <button className="ag plain" onClick={() => setAsking(true)}>Cancel</button>;
  return (
    <span className="confirm">
      Stop all its agents?
      <button className="ag plain danger" onClick={() => api.cancel(id).then(() => { setAsking(false); void refresh(); }, (e: Error) => setError(e.message))}>Stop swarm</button>
      <button className="ag plain" onClick={() => { setAsking(false); setError(null); }}>Keep running</button>
      {error && <small role="alert">{error}</small>}
    </span>
  );
}

const Field = ({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) => (
  <label className="field">
    <span>{label}</span>
    {children}
    {hint && <small>{hint}</small>}
  </label>
);

function StartForm({ sources }: { sources: Source[] | null }) {
  const [tasks, setTasks] = useState<TaskInfo[] | null>(null);
  const [path, setPath] = useState('');
  const [strategy, setStrategy] = useState('adaptive_swarm');
  const [off, setOff] = useState<Set<string>>(new Set());
  const [cap, setCap] = useState('');
  const [agents, setAgents] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // one key per intended swarm, so pressing twice or retrying after a lost answer cannot start two
  const [key, setKey] = useState(() => 'web-' + crypto.randomUUID());
  useEffect(() => void api.tasks().then((t) => { setTasks(t); setPath((p) => p || t[0]?.path || ''); }, (e: Error) => setError(e.message)), []);
  const changed = <T,>(f: (v: T) => void) => (v: T) => { f(v); setKey('web-' + crypto.randomUUID()); };

  if (sources && !sources.length) return <p className="c-sub">Connect some compute first: a free model on this computer, a subscription or an API key.</p>;
  if (tasks && !tasks.length) return <p className="c-sub">swarmd found no task folders. It looks in <span className="mono">tasks/</span> where it was started, or in the folders named in <span className="mono">SWARM_TASK_ROOTS</span>.</p>;
  const task = tasks?.find((t) => t.path === path);
  const used = (sources ?? []).filter((s) => !off.has(s.name));

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const { job_id } = await api.submit({
        task_path: path, strategy, sources: used.map((s) => s.name), idempotency_key: key,
        ...(cap.trim() ? { cap_usd: cap.trim() } : {}), ...(agents ? { max_sessions: Number(agents) } : {}),
      });
      void openJob(job_id);
      go('network');
    } catch (x) {
      setError((x as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="form" onSubmit={submit}>
      <Field label="Task" hint={task?.goal}>
        <select value={path} onChange={(e) => changed(setPath)(e.target.value)}>
          {(tasks ?? []).map((t) => <option key={t.path} value={t.path}>{t.name}</option>)}
        </select>
      </Field>
      <Field label="Strategy" hint={STRATEGY[strategy].what}>
        <select value={strategy} onChange={(e) => changed(setStrategy)(e.target.value)}>
          {Object.entries(STRATEGY).filter(([k]) => k !== 'orchestrated').map(([k, s]) => <option key={k} value={k}>{s.name}</option>)}
        </select>
      </Field>
      <fieldset>
        <legend>Use this compute</legend>
        {(sources ?? []).map((s) => (
          <label key={s.name} className="check">
            <input type="checkbox" checked={!off.has(s.name)} onChange={() => changed(setOff)(new Set(off.has(s.name) ? [...off].filter((x) => x !== s.name) : [...off, s.name]))} />
            <span className="mono">{s.name}</span> <small>{CLI[s.agent] ?? s.agent}, {s.model}</small>
          </label>
        ))}
      </fieldset>
      <div className="two">
        <Field label="Spending cap, USD" hint="Covers metered calls. Subscription use is not charged."><input inputMode="decimal" value={cap} placeholder={task ? (task.cap_micros / 1e6).toFixed(2) : ''} onChange={(e) => changed(setCap)(e.target.value)} /></Field>
        <Field label="Most agents"><input type="number" min={1} value={agents} placeholder={task ? String(task.max_sessions) : ''} onChange={(e) => changed(setAgents)(e.target.value)} /></Field>
      </div>
      {error && <p className="note" role="alert">{error}</p>}
      <button className="go" disabled={busy || !task || !used.length}>{busy ? 'Starting…' : 'Start swarm'}</button>
    </form>
  );
}

function Sources({ sources, reload }: { sources: Source[] | null; reload: () => void }) {
  // back on this page while a local model loads, or after that failed: show the form again
  const [adding, setAdding] = useState(() => localPending());
  const connected = useLocalConnect((s) => s.connected);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    // one may be loading since before this page was opened, or in another tab
    poll();
    return useLocalConnect.subscribe((s, before) => {
      if (s.tag !== before.tag && s.tag || s.error && !before.error) setAdding(true);
      if (!s.connected || s.connected === before.connected) return;
      setAdding(false);
      reload();
    });
  }, []);
  const show = (open: boolean) => { forget(); setAdding(open); };
  return (
    <>
      <ul className="srcs">
        {(sources ?? []).map((s) => (
          <li key={s.name}>
            <div>
              <b className="mono">{s.name}</b> <small>{KIND[s.kind]}</small>
              <p>{CLI[s.agent] ?? s.agent} with {s.model}, {s.max_parallel ? `up to ${s.max_parallel}` : 'any number'} at once</p>
              {!s.key_loaded && <p className="warn">Needs {s.key_env} in swarmd’s environment. Set it, then restart swarmd.</p>}
              {s.blocked_until && <p className="warn">Paused until {new Date(s.blocked_until).toLocaleTimeString([], { timeStyle: 'short' })}: limit reached or signed out.</p>}
            </div>
            <button className="ag plain" onClick={() => api.disconnect(s.name).then(() => { setError(null); reload(); }, (e: Error) => setError(e.message))}>Disconnect</button>
          </li>
        ))}
      </ul>
      {error && <p className="note" role="alert">{error}</p>}
      <div role="status">{connected && <p className={connected.message ? 'note' : 'c-sub'}>{connected.name} is connected. {connected.message && `${connected.message}.`}</p>}</div>
      {connected && <TryIt key={connected.source} source={connected.source} />}
      {adding ? <ConnectForm sources={sources} done={() => { show(false); reload(); }} cancel={() => show(false)} /> : <button className="go ghost" onClick={() => show(true)}>Connect a free local model, subscription or API key</button>}
    </>
  );
}

/** Connecting only checked that the model answers. This gives it a first real task, with a local model's time limits. */
function TryIt({ source }: { source: string }) {
  const [task, setTask] = useState<TaskInfo | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [key] = useState(() => 'web-' + crypto.randomUUID());
  useEffect(() => void api.tasks().then((all) => setTask(all.find((t) => t.path.endsWith('/first-check')) ?? null), () => undefined), []);
  const start = async () => {
    setBusy(true);
    try {
      const { job_id } = await api.submit({ task_path: task!.path, sources: [source], max_sessions: 2, session_timeout: '15m', idle_timeout: '15m', ttl: '40m', idempotency_key: key });
      forget();
      void openJob(job_id);
      go('network');
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };
  return (
    <div className="tryit">
      <span>Not tried on a real task yet.</span>
      {task && <button className="go" disabled={busy} onClick={() => void start()}>{busy ? 'Starting…' : 'Try it on a small bug'}</button>}
      {error && <p className="note" role="alert">{error}</p>}
    </div>
  );
}

const localPending = () => {
  const s = useLocalConnect.getState();
  return s.tag !== null || s.error !== null;
};

const PRESET = {
  local: { kind: 'local', agent: 'codex', url: '' },
  'claude-login': { kind: 'subscription', agent: 'claude', url: '' },
  'codex-login': { kind: 'subscription', agent: 'codex', url: '' },
  claude: { kind: 'api', agent: 'claude', url: '' },
  codex: { kind: 'api', agent: 'codex', url: '' },
  ollama: { kind: 'endpoint', agent: 'codex', url: 'http://localhost:11434/v1' },
  lmstudio: { kind: 'endpoint', agent: 'codex', url: 'http://localhost:1234/v1' },
  endpoint: { kind: 'endpoint', agent: 'codex', url: '' },
} as const;

/** Keys are never typed here: swarmd reads them from its own environment, by name. */
function ConnectForm({ sources, done, cancel }: { sources: Source[] | null; done: () => void; cancel: () => void }) {
  const [what, setWhat] = useState<keyof typeof PRESET>(() => (localPending() ? 'local' : firstChoice(sources)));
  const loading = useLocalConnect((s) => s.tag !== null);
  // it may have been started in another tab
  useEffect(() => { if (loading) setWhat('local'); }, [loading]);
  const [v, setV] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const p = PRESET[what];
  const server = p.kind === 'endpoint';
  const login = p.kind === 'subscription';
  const local = p.kind === 'local';
  const text = (k: string, placeholder = '') => <input value={v[k] ?? ''} placeholder={placeholder} spellCheck={false} onChange={(e) => setV({ ...v, [k]: e.target.value })} />;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const given = (k: string) => v[k]?.trim() || undefined;
    api.connect({
      kind: p.kind, agent: p.agent, model: given('model'), name: given('name') ?? (server && what !== 'endpoint' ? what : undefined),
      ...(server ? { base_url: given('url') ?? p.url, key_env: given('key'), input_usd_per_mtok: given('in'), output_usd_per_mtok: given('out') } : {}),
      ...(given('context') ? { context_window: Number(given('context')) } : {}),
    }).then(done, (x: Error) => setError(x.message));
  };
  return (
    <form className="form" onSubmit={submit}>
      <Field label="What to connect">
        <select value={what} disabled={loading} onChange={(e) => { setWhat(e.target.value as keyof typeof PRESET); setV({}); setError(null); forget(); }}>
          <option value="local">A free model on this computer</option>
          <option value="claude-login">Claude Code with your subscription</option>
          <option value="codex-login">Codex with your subscription</option>
          <option value="lmstudio">LM Studio on this machine</option>
          <option value="ollama">Ollama, with your own settings</option>
          <option value="endpoint">Another model server</option>
          <option value="claude">Claude Code with an Anthropic API key</option>
          <option value="codex">Codex with an OpenAI API key</option>
        </select>
      </Field>
      {what === 'endpoint' && <Field label="Name">{text('name', 'my-server')}</Field>}
      {login && sources && <SubscriptionLogin key={p.agent} agent={p.agent} sources={sources} done={done} />}
      {local && <LocalModelList />}
      {!login && !local && <Field label="Model" hint={server ? undefined : 'Leave empty for the default in the rate file.'}>{text('model', server ? 'the name your server uses' : '')}</Field>}
      {server && (
        <>
          <Field label="Address, up to /v1">{text('url', p.url || 'https://example.com/v1')}</Field>
          <Field label="Context window, tokens">{text('context')}</Field>
          {what === 'endpoint' && (
            <>
              <Field label="Key variable" hint="The name of the variable in swarmd’s environment, not the key itself.">{text('key', 'MY_SERVER_KEY')}</Field>
              <div className="two">
                <Field label="USD per million input tokens">{text('in')}</Field>
                <Field label="USD per million output tokens">{text('out')}</Field>
              </div>
            </>
          )}
        </>
      )}
      {p.kind === 'api' && <p className="c-sub">swarmd reads the key from its own environment: <span className="mono">{what === 'claude' ? 'ANTHROPIC_API_KEY' : 'OPENAI_API_KEY'}</span>. It is never typed into this page.</p>}
      {error && <p className="note" role="alert">{error}</p>}
      <div className="btnrow">
        {!login && !local && <button className="go">Connect</button>}
        <button type="button" className="go ghost" disabled={loading} onClick={cancel}>Not now</button>
      </div>
    </form>
  );
}

/** The models Ollama already has, each one click from connected, or how to get there. */
function LocalModelList() {
  const [view, setView] = useState<LocalView | null>(null);
  const [checking, setChecking] = useState(true);
  const [unread, setUnread] = useState<string | null>(null);
  const loading = useLocalConnect((s) => s.tag);
  const failed = useLocalConnect((s) => s.error);
  const round = useRef(0);
  // only the newest answer counts
  const check = () => {
    const mine = ++round.current;
    readLocal()
      .then((a) => { if (mine === round.current) { setView(localView(a)); setUnread(null); } }, (e: Error) => { if (mine === round.current) setUnread(e.message); })
      .finally(() => { if (mine === round.current) setChecking(false); });
  };
  useEffect(() => {
    check();
    // Ollama started, or a model fetched, in another window
    addEventListener('focus', check);
    return () => { round.current++; removeEventListener('focus', check); };
  }, []);
  // a failed try may have been because Ollama stopped
  useEffect(() => { if (failed) check(); }, [failed]);

  const fix = view?.k === 'fix' ? view : null;
  const inTheWay = unread ?? fix?.message;
  return (
    <div className="local">
      <p className="c-sub">It runs on this computer for free. A small local model solves fewer tasks than Claude or Codex.</p>
      <p className={inTheWay && !checking && !loading ? 'note' : 'c-sub'} role="status">
        {loading ? 'Loading the model. This can take a few minutes.' : checking ? 'Looking for models…' : inTheWay}
      </p>
      {failed && !loading && <p className="note" role="alert">{failed}</p>}
      {fix?.command && !unread && <p>To set it up, run {whereToRun(fix.command)}: <Cmd>{fix.command}</Cmd></p>}
      {fix?.download && !unread && <p>No Ollama yet? Get it from <a className="linkbtn" href="https://ollama.com/download" target="_blank" rel="noreferrer">ollama.com/download</a>.</p>}
      {view?.k === 'list' && !unread && (
        <ul className="srcs">
          {view.rows.map((m) => (
            <li key={m.tag}>
              <div>
                <b>{m.name}</b> {m.suggested && <small>Suggested</small>}
                <p>{m.facts}</p>
                <p>{m.note}</p>
              </div>
              {m.connected ? <Pill tone="ok">Connected</Pill>
                : <button type="button" className="go" disabled={loading !== null} aria-label={`${loading === m.tag ? 'Loading' : 'Connect'} ${m.name}`} onClick={() => void connectLocal(m.tag)}>{loading === m.tag ? 'Loading…' : 'Connect'}</button>}
            </li>
          ))}
        </ul>
      )}
      {inTheWay && <button type="button" className="go" disabled={checking || loading !== null} onClick={() => { setChecking(true); check(); }}>Check again</button>}
    </div>
  );
}

/** The CLI's own login needs a terminal, so this shows the command and waits for the source to appear. */
function SubscriptionLogin({ agent, sources, done }: { agent: 'claude' | 'codex'; sources: Source[]; done: () => void }) {
  // fixed when the form opens: the list may be read again before `done`
  const [{ name, have }] = useState(() => ({
    name: loginName(agent, sources),
    have: sources.filter((s) => s.kind === 'subscription' && s.agent === agent).map((s) => s.name),
  }));
  const command = `${useCommand()} connect ${agent}${name === agent ? '' : ` --name ${name}`}`;
  useEffect(() => {
    const t = setInterval(() => {
      api.sources().then((all) => { if (all.some((s) => s.name === name)) done(); }, () => undefined);
    }, 3000);
    return () => clearInterval(t);
  }, [name]);
  return (
    <div className="signin">
      <ol>
        <li>Run {whereToRun(command)}: <Cmd>{command}</Cmd></li>
        <li>Open the link it shows and sign in with your {agent === 'claude' ? 'Claude' : 'ChatGPT'} account.</li>
        <li>{agent === 'claude' ? 'If it asks for a code, paste it into the terminal.' : 'Enter the code from the terminal on that page.'}</li>
      </ol>
      <p className="c-sub" role="status">Waiting for your sign-in. This page updates by itself.</p>
      {have.length > 0 && <p className="c-sub">You already have {have.join(', ')}. This adds another login, {name}, which can work at the same time.</p>}
      <p className="c-sub">This login is kept in Docker on this machine, separate from the {CLI[agent]} you already use. Agents have internet access and can read it, so use it only with code you trust.</p>
    </div>
  );
}
