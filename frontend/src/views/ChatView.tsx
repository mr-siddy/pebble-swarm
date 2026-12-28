import { Fragment, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { api, ApiError, type Ask, type Chat, type ChatBrief, type ChatMessage, type JobDetail, type Source } from '../data/api';
import { conversation, fate, lastJob, noticed, onItsWay, workingNow, type Entry } from '../data/chat';
import { liveSwarm, STRATEGY } from '../data/live';
import { agentOf, artifactOf, whoName, type Artifact, type SwarmModel } from '../data/model';
import { OpenPatch, Outputs, PatchRow, Said } from '../mine/Outputs';
import { fail, openJob, useSession } from '../state/session';
import { go, useStore } from '../state/store';
import { ShowSwarm, useSwarm } from '../state/useSwarm';
import { CancelJob, SignIn } from './JobsView';
import { Glyph } from './parts';
import { showPatch } from './PatchDialog';

/*
 * Talk to a project's swarm in your own words, and read what its agents say. A project has one
 * swarm, which works on a private copy of it. A message goes to its orchestrator, or to the agent
 * you choose; one that comes while they work waits, or reaches the agent at once.
 */
export function ChatView({ id }: { id: string | null }) {
  const status = useSession((s) => s.status);
  const problem = useSession((s) => s.problem);
  const running = useSession((s) => s.jobs.filter((j) => j.typed && j.state !== 'closed').length);
  const [chats, setChats] = useState<ChatBrief[] | null>(null);
  const on = status === 'live' || status === 'offline';
  // read again when a swarm starts or ends, and when another chat is opened
  useEffect(() => {
    if (status === 'live') api.chats().then(setChats, fail);
  }, [status, id, running]);
  if (!on)
    return (
      <div className="chat"><div className="chat-out">
        <h1>Chat</h1>
        {problem && <p className="note" role="alert">{problem}</p>}
        {status === 'loading' ? <p className="c-sub">Connecting to swarmd…</p> : <SignIn />}
      </div></div>
    );
  return (
    <div className={'chat' + (id ? ' inside' : '')}>
      <nav className="chat-list" aria-label="Your projects">
        <a className="go ghost" href="#chat" aria-current={id ? undefined : 'page'}>Another project</a>
        <ul>
          {(chats ?? []).map((c) => (
            <li key={c.id}>
              <a href={'#chat-' + c.id} aria-current={c.id === id ? 'page' : undefined}>
                <b>{c.name}</b>
                <small>{c.working && <i className="dot live" aria-hidden="true" />}{c.working ? 'Working' : `${c.messages} ${c.messages === 1 ? 'message' : 'messages'}`}</small>
              </a>
            </li>
          ))}
        </ul>
      </nav>
      {id ? <Thread key={id} id={id} /> : <Start />}
    </div>
  );
}

/** The words, and whether they are about a project you already have. */
const IDEAS: [string, boolean][] = [['Write a command line tool that renames photos by the date they were taken, with tests', false], ['Make a small web page that shows a world clock for five cities', false], ['Find the slowest part of this project and make it faster', true]];

function Start() {
  const [text, setText] = useState('');
  const [copy, setCopy] = useState(false);
  const [folder, setFolder] = useState('');
  // one id per intended chat: sending again after a lost answer cannot start a second swarm
  const [id, setId] = useState(() => crypto.randomUUID());
  const changed = <T,>(f: (v: T) => void) => (v: T) => { f(v); setId(crypto.randomUUID()); };
  return (
    <section className="chat-main">
      <div className="chat-scroll">
        <div className="chat-hello">
          <h1>What should the swarm do?</h1>
          <p>Describe a task, or ask about a project. An orchestrator reads it and gives the work to agents, who hand in files here.</p>
          <ul>{IDEAS.map(([x, mine]) => <li key={x}><button onClick={() => { changed(setText)(x); setCopy(mine); }}>{x}</button></li>)}</ul>
        </div>
      </div>
      <Composer text={text} setText={changed(setText)} send={async (ask) => {
        if (copy && !folder.trim()) throw new Error('Give the folder to work on, or choose a new project.');
        const r = await api.startChat(id, ask, copy ? folder.trim() : null);
        go('chat-' + r.id);
      }}>
        <div className="chat-from" role="group" aria-label="What to work on">
          <label><input type="radio" name="from" checked={!copy} onChange={() => changed(setCopy)(false)} />A new, empty project</label>
          <label><input type="radio" name="from" checked={copy} onChange={() => changed(setCopy)(true)} />A copy of my folder</label>
          {copy && <input className="mono" autoFocus aria-label="Full path of the folder" placeholder="~/code/my-project" spellCheck={false} value={folder} onChange={(e) => changed(setFolder)(e.target.value)} />}
          {copy && <small>Your folder is only read, never changed. Files git ignores and files that look like secrets are left out; everything else can be read by the agents and the model provider. If the folder has a swarm already, your message goes to that one.</small>}
        </div>
      </Composer>
    </section>
  );
}

function Thread({ id }: { id: string }) {
  const [chat, setChat] = useState<Chat | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [text, setText] = useState('');
  const status = useSession((s) => s.status);
  const [to, setTo] = useState<string | null>(null);
  const seen = useRef('');
  const load = () => api.chat(id).then((c) => {
    const now = JSON.stringify(c);
    if (now !== seen.current) setChat(c);
    seen.current = now;
    setError(null);
    // the latest work is what is on screen everywhere: it is kept current while it runs
    const last = lastJob(c);
    if (last && useSession.getState().jobId !== last) void openJob(last);
    return c;
  }, (e: Error) => (e instanceof ApiError && e.status === 404 ? setError('This chat does not exist.') : e instanceof ApiError && e.status === 401 ? fail(e) : setError(e.message)));
  // read again and again: a message that waits starts by itself, and one may come from the terminal
  useEffect(() => {
    if (status !== 'live') return;
    let over = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      const c = document.hidden ? undefined : await load();
      if (!over) timer = setTimeout(read, c && onItsWay(c) ? 1000 : 3000);
    };
    void read();
    return () => { over = true; clearTimeout(timer); };
  }, [id, status]);

  const last = chat ? lastJob(chat) : null;
  const busy = useSession((s) => last !== null && (s.detail?.job_id !== last || s.detail?.state !== 'closed'));
  const workers = chat?.agents.filter((a) => a.kind === 'worker') ?? [];
  const agent = workers.find((a) => a.id === to);
  const scroll = useRef<HTMLDivElement>(null);
  const inner = useRef<HTMLDivElement>(null);
  // stay at the newest message, unless the reader has scrolled up
  useEffect(() => {
    const box = scroll.current, el = inner.current;
    if (!box || !el) return;
    let near = true;
    const see = () => void (near = box.scrollHeight - box.scrollTop - box.clientHeight < 120);
    const ro = new ResizeObserver(() => { if (near) box.scrollTop = box.scrollHeight; });
    box.addEventListener('scroll', see, { passive: true });
    ro.observe(el);
    return () => { ro.disconnect(); box.removeEventListener('scroll', see); };
  }, []);

  return (
    <section className="chat-main">
      <header className="chat-head">
        <a className="chat-back" href="#chat">‹ Projects</a>
        <h1>{chat?.name}</h1>
        {chat && <small>{chat.folder ? <>Copy of <span className="mono">{chat.folder}</span>{chat.left_out > 0 && `, without ${chat.left_out} ${chat.left_out === 1 ? 'file that looks' : 'files that look'} like secrets`}{chat.too_large > 0 && `, without ${chat.too_large} large ${chat.too_large === 1 ? 'file' : 'files'} git does not track`}</> : 'New project'}</small>}
        {chat && !busy && chat.agents.length > 0 && <StartAnew id={chat.id} done={load} />}
      </header>
      <div className="chat-scroll" ref={scroll}>
        <div className="chat-turns" ref={inner}>
          {error && <p className="note" role="alert">{error}</p>}
          {chat?.messages.map((x, i) => (
            <Fragment key={x.id}>
              {x.position > chat.fresh_from && (chat.messages[i - 1]?.position ?? Infinity) <= chat.fresh_from && <p className="chat-anew">You started anew here</p>}
              {x.job_id ? <Turn x={x} job={x.job_id} last={x.job_id === last} /> : <Untold x={x} back={() => api.takeBack(chat.id, x.id).then(load, load)} />}
            </Fragment>
          ))}
        </div>
      </div>
      {chat && <Composer text={text} setText={setText} to={agent?.id ?? null}
        hint={agent ? (agent.working ? `Tell ${agent.name} something while it works` : `Write to ${agent.name}`) : busy ? 'Write the next message. It waits until this work is done' : 'Ask for a change, or something new'}
        send={async (ask) => {
          await api.sendMessage(id, ask);
          setText('');
          await load();
        }}>
        {workers.length > 0 && <label className="chat-to">To
          <select value={agent?.id ?? ''} onChange={(e) => setTo(e.target.value || null)}>
            <option value="">the orchestrator</option>
            {workers.map((a) => <option key={a.id} value={a.id}>{a.name}{a.working ? ', working now' : ''}</option>)}
          </select>
        </label>}
      </Composer>}
    </section>
  );
}

/** Asks once more in place: what the agents remember is gone after it. */
function StartAnew({ id, done }: { id: string; done: () => void }) {
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!asking) return <button className="ag plain" onClick={() => setAsking(true)}>Start anew</button>;
  return (
    <span className="confirm">
      New agents, who know nothing of what was said? The project stays as it is.
      <button className="ag plain" onClick={() => api.startAnew(id).then(() => { setAsking(false); done(); }, (e: Error) => setError(e.message))}>Start anew</button>
      <button className="ag plain" onClick={() => { setAsking(false); setError(null); }}>Go on with these</button>
      {error && <small role="alert">{error}</small>}
    </span>
  );
}

/** Finished work does not change, so each is read once. */
const done = new Map<string, JobDetail>();
function useDetail(job: string, last: boolean): JobDetail | null {
  const current = useSession((s) => (s.detail?.job_id === job ? s.detail : null));
  const [read, setRead] = useState<JobDetail | null>(done.get(job) ?? null);
  useEffect(() => {
    if (last || done.has(job)) return;
    api.detail(job).then((d) => {
      if (d.state === 'closed') done.set(job, d);
      setRead(d);
    }, () => undefined);
  }, [job, last]);
  // keep it when the next message takes its place as the current one
  useEffect(() => {
    if (!current) return;
    if (current.state === 'closed') done.set(job, current);
    setRead(current);
  }, [current]);
  return current ?? read;
}

const hour = (iso: string) => new Date(iso).toLocaleTimeString([], { timeStyle: 'short' });

const You = ({ x }: { x: ChatMessage }) => <div className="you"><p>{x.text}</p><small>{x.to_name && `to ${x.to_name}, `}{hour(x.at)}</small></div>;

/** A message that started no work of its own: it waits, or an agent was told while it worked. */
function Untold({ x, back }: { x: ChatMessage; back: () => void }) {
  const f = fate(x);
  return (
    <article className="turn">
      <You x={x} />
      {f && <p className={'you-fate' + (f.tone ? ' t-' + f.tone : '')} role="status">{f.text}{x.state === 'waiting' && <> <button className="linkbtn" onClick={back}>Take it back</button></>}</p>}
    </article>
  );
}

function Turn({ x, job, last }: { x: ChatMessage; job: string; last: boolean }) {
  const d = useDetail(job, last);
  const m = useMemo(() => d && liveSwarm(d), [d]);
  return (
    <article className="turn">
      <You x={x} />
      {noticed(x).map((s) => <p key={s} className="talk-line">{s}</p>)}
      {m ? <ShowSwarm.Provider value={{ m, msg: m.messages.length - 1 }}><Answer m={m} job={job} /></ShowSwarm.Provider> : <p className="c-sub" role="status">Reading what the agents did…</p>}
    </article>
  );
}

function Answer({ m, job }: { m: SwarmModel; job: string }) {
  const entries = useMemo(() => conversation(m), [m]);
  const code = (a: Artifact) => a.patch && showPatch(job, a.patch, whoName(m, a.id));
  const world = async () => {
    await openJob(job);
    if (!m.open) useStore.getState().jump(m.messages.length - 1);   // the end, not a replay of it
    go('network');
  };
  const answered = !m.open && m.pills[0].text === 'Answered';
  return (
    <OpenPatch.Provider value={code}>
      <ol className="talk">{entries.map((e, i) => <Fragment key={i}>{e.k === 'line' ? <Line e={e} /> : <Bubble e={e} />}</Fragment>)}</ol>
      {m.open ? (
        <div className="chat-now" role="status">
          <i className="dot live" aria-hidden="true" />
          <span>{m.cancelling ? 'Stopping' : workingNow(m)}{m.job.elapsedMin > 0 && `, ${m.job.elapsedMin} min so far`}. {m.agents.some((a) => a.status === 'active') && 'Agents speak when they hand in their work.'}</span>
          {!m.cancelling && <CancelJob id={job} />}
        </div>
      ) : null}
      {m.open && m.headline && <p className="note">{m.headline}</p>}
      {!answered && (!m.open || m.artifacts.some((a) => a.place === 'field')) && <Outputs />}
      <button className="linkbtn chat-world" onClick={world}>{m.open ? 'Watch it in the swarm world' : 'See it in the swarm world'}</button>
    </OpenPatch.Provider>
  );
}

function Line({ e }: { e: Extract<Entry, { k: 'line' }> }) {
  const { m } = useSwarm();
  return (
    <li className={'talk-line' + (e.tone ? ' t-' + e.tone : '')}>
      <b>{whoName(m, e.from)}{e.to && ` → ${whoName(m, e.to)}`}</b> {e.text}
    </li>
  );
}

function Bubble({ e }: { e: Extract<Entry, { k: 'said' }> }) {
  const { m } = useSwarm();
  const a = agentOf(m, e.who)!;
  const patch = artifactOf(m, e.patch);
  return (
    <li className="talk-said">
      <Glyph id={e.who} size={26} status={a.status} />
      <div>
        <p className="talk-who"><b>{whoName(m, e.who)}</b> {a.role}{a.machine && `, on ${a.machine}`}</p>
        <Said text={e.plan && e.notes ? e.notes : e.text} />
        {patch && <ul className="rows"><PatchRow a={patch} chosen={m.artifacts.some((k) => k.status === 'frozen' && k.parents[0] === patch.id)} /></ul>}
        {e.notes && !e.plan && <details className="more"><summary>Its notes for the other agents</summary><div><Said text={e.notes} /></div></details>}
      </div>
    </li>
  );
}

const HOW = 'swarm.how', BEFORE = 'swarm.chat';   // the older one is from when there was no orchestrator
const CAP = 5;   // USD a message may spend, as in swarm.chats
const paid = (s: Source) => s.kind === 'api' || !!s.input_micros_per_mtok || !!s.output_micros_per_mtok;
interface How { strategy: string; agents: number; off: string[]; cap: number }
const kept = (): How => {
  try {
    const now = localStorage.getItem(HOW);
    const h = JSON.parse(now ?? localStorage.getItem(BEFORE) ?? '') as How;
    if (!now) h.strategy = 'orchestrated';
    if (STRATEGY[h.strategy] && h.agents >= 1 && Array.isArray(h.off)) return { ...h, cap: h.cap > 0 ? h.cap : CAP };
  } catch { /* nothing kept yet */ }
  return { strategy: 'orchestrated', agents: 4, off: [], cap: CAP };
};

function Composer({ text, setText, send, to = null, hint = 'Describe the task', children }: { text: string; setText: (s: string) => void; send: (ask: Ask) => Promise<void>; to?: string | null; hint?: string; children?: ReactNode }) {
  const [sources, setSources] = useState<Source[] | null>(null);
  const [how, setHow] = useState(kept);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const online = useSession((s) => s.status === 'live');
  const box = useRef<HTMLTextAreaElement>(null);
  // one id per intended message: sending again after a lost answer is the same one
  const mid = useRef({ of: '', id: '' });
  useEffect(() => { if (online) api.sources().then(setSources, () => undefined); }, [online]);
  useEffect(() => {
    const el = box.current!;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight + 2, 220) + 'px';
  }, [text]);
  const change = (h: Partial<How>) => {
    const next = { ...how, ...h };
    if (next.strategy !== 'restarted_solo') next.agents = Math.max(2, next.agents);
    setHow(next);
    localStorage.setItem(HOW, JSON.stringify(next));
  };
  const used = (sources ?? []).filter((s) => !how.off.includes(s.name));
  const lead = how.strategy === 'orchestrated';
  const can = online && !sending && text.trim() !== '' && used.length > 0;
  const submit = async () => {
    if (!can) return;
    setSending(true);
    setError(null);
    const of = JSON.stringify([to, text]);
    if (mid.current.of !== of) mid.current = { of, id: crypto.randomUUID() };
    try {
      await send({ text, to, message_id: mid.current.id, strategy: how.strategy, sources: used.map((s) => s.name), ...(lead ? {} : { max_sessions: how.agents }), cap_usd: how.cap });
      mid.current = { of: '', id: '' };
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSending(false);
    }
  };
  const key = (e: KeyboardEvent) => {
    if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    void submit();
  };
  return (
    <form className="composer" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
      {sources && !sources.length && <p className="note">Agents need something to run on. <a href="#jobs">Connect a free local model, a subscription or an API key</a> first.</p>}
      {error && <p className="note" role="alert">{error}</p>}
      {children}
      <div className="composer-box">
        <textarea ref={box} rows={1} value={text} aria-label="Your message" autoFocus onChange={(e) => setText(e.target.value)} onKeyDown={key}
          placeholder={hint} />
        <button className="go" disabled={!can}>{sending ? 'Sending…' : 'Send'}</button>
      </div>
      <details className="composer-how">
        <summary>{STRATEGY[how.strategy].name}{!lead && `, up to ${how.agents} ${how.agents === 1 ? 'agent' : 'agents'}`}{used.length > 0 && `, on ${used.map((s) => s.name).join(' and ')}`}{used.some(paid) && `. This message may cost up to $${how.cap}`}</summary>
        <div>
          <label>How they work
            <select value={how.strategy} onChange={(e) => change({ strategy: e.target.value })}>{Object.entries(STRATEGY).map(([k, s]) => <option key={k} value={k}>{s.name}</option>)}</select>
          </label>
          {!lead && <label>Most agents
            <input type="number" min={how.strategy === 'restarted_solo' ? 1 : 2} max={20} value={how.agents} onChange={(e) => change({ agents: Math.max(1, Math.min(20, Number(e.target.value) || 1)) })} />
          </label>}
          {used.some(paid) && <label>Most it may cost, USD
            <input type="number" min={1} max={50} value={how.cap} onChange={(e) => change({ cap: Math.max(1, Math.min(50, Number(e.target.value) || 1)) })} />
          </label>}
          <fieldset><legend>Run them on</legend>{(sources ?? []).map((s) => (
            <label key={s.name} className="check"><input type="checkbox" checked={!how.off.includes(s.name)} onChange={() => change({ off: how.off.includes(s.name) ? how.off.filter((x) => x !== s.name) : [...how.off, s.name] })} />{s.name} <small>{s.kind === 'subscription' ? 'your subscription' : s.model}{paid(s) && ', costs money'}</small></label>
          ))}</fieldset>
          <p>{STRATEGY[how.strategy].what}</p>
        </div>
      </details>
    </form>
  );
}
