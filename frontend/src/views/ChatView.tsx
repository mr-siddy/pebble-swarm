import { Fragment, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { api, ApiError, type Ask, type Chat, type ChatBrief, type JobDetail, type Source } from '../data/api';
import { conversation, workingNow, type Entry } from '../data/chat';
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
 * Give the swarm a task in your own words, and read what its agents say. A chat works on one
 * private copy of a project; every message starts a swarm that begins from the last result.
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
      <nav className="chat-list" aria-label="Your chats">
        <a className="go ghost" href="#chat" aria-current={id ? undefined : 'page'}>New chat</a>
        <ul>
          {(chats ?? []).map((c) => (
            <li key={c.id}>
              <a href={'#chat-' + c.id} aria-current={c.id === id ? 'page' : undefined}>
                <b>{c.title}</b>
                <small>{c.working && <i className="dot live" aria-hidden="true" />}{c.working ? 'Working' : c.folder ? c.folder.split('/').at(-1) : 'New project'}</small>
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
          <p>Describe a task, or ask about a project. Agents work on it and hand in files here.</p>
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
          {copy && <small>Your folder is only read, never changed. Files git ignores and files that look like secrets are left out; everything else can be read by the agents and the model provider.</small>}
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
  const load = () => api.chat(id).then((c) => {
    setChat(c);
    setError(null);
    // the swarm of the last message is the one on screen everywhere: it is kept current while it runs
    const last = c.messages.at(-1)!.job_id;
    if (useSession.getState().jobId !== last) void openJob(last);
  }, (e: Error) => (e instanceof ApiError && e.status === 404 ? setError('This chat does not exist.') : e instanceof ApiError && e.status === 401 ? fail(e) : setError(e.message)));
  useEffect(() => { if (status === 'live') void load(); }, [id, status]);

  const last = chat?.messages.at(-1)?.job_id;
  const busy = useSession((s) => s.detail?.job_id !== last || s.detail?.state !== 'closed');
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
        <a className="chat-back" href="#chat">‹ Chats</a>
        <h1>{chat?.title}</h1>
        {chat && <small>{chat.folder ? <>Copy of <span className="mono">{chat.folder}</span>{chat.left_out > 0 && `, without ${chat.left_out} ${chat.left_out === 1 ? 'file that looks' : 'files that look'} like secrets`}{chat.too_large > 0 && `, without ${chat.too_large} large ${chat.too_large === 1 ? 'file' : 'files'} git does not track`}</> : 'New project'}</small>}
      </header>
      <div className="chat-scroll" ref={scroll}>
        <div className="chat-turns" ref={inner}>
          {error && <p className="note" role="alert">{error}</p>}
          {chat?.messages.map((x) => <Turn key={x.job_id} job={x.job_id} text={x.text} at={x.at} last={x.job_id === last} />)}
        </div>
      </div>
      {chat && <Composer text={text} setText={setText} busy={busy} followUp send={async (ask) => {
        await api.sendMessage(id, ask);
        setText('');
        await load();
      }} />}
    </section>
  );
}

/** Finished swarms do not change, so each is read once. */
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
  return current ?? read;
}

const hour = (iso: string) => new Date(iso).toLocaleTimeString([], { timeStyle: 'short' });

function Turn({ job, text, at, last }: { job: string; text: string; at: string; last: boolean }) {
  const d = useDetail(job, last);
  const m = useMemo(() => d && liveSwarm(d), [d]);
  return (
    <article className="turn">
      <div className="you"><p>{text}</p><small>{hour(at)}</small></div>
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

const HOW = 'swarm.chat';
const CAP = 5;   // USD a message may spend, as in swarm.chats
const paid = (s: Source) => s.kind === 'api' || !!s.input_micros_per_mtok || !!s.output_micros_per_mtok;
interface How { strategy: string; agents: number; off: string[]; cap: number }
const kept = (): How => {
  try {
    const h = JSON.parse(localStorage.getItem(HOW) ?? '') as How;
    if (STRATEGY[h.strategy] && h.agents >= 1 && Array.isArray(h.off)) return { ...h, cap: h.cap > 0 ? h.cap : CAP };
  } catch { /* nothing kept yet */ }
  return { strategy: 'adaptive_swarm', agents: 4, off: [], cap: CAP };
};

function Composer({ text, setText, send, busy, followUp, children }: { text: string; setText: (s: string) => void; send: (ask: Ask) => Promise<void>; busy?: boolean; followUp?: boolean; children?: ReactNode }) {
  const [sources, setSources] = useState<Source[] | null>(null);
  const [how, setHow] = useState(kept);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const online = useSession((s) => s.status === 'live');
  const box = useRef<HTMLTextAreaElement>(null);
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
  const can = online && !busy && !sending && text.trim() !== '' && used.length > 0;
  const submit = async () => {
    if (!can) return;
    setSending(true);
    setError(null);
    try {
      await send({ text, strategy: how.strategy, sources: used.map((s) => s.name), max_sessions: how.agents, cap_usd: how.cap });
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
          placeholder={busy ? 'You can write the next message when this one is finished' : followUp ? 'Ask for a change, or something new' : 'Describe the task'} />
        <button className="go" disabled={!can}>{sending ? 'Sending…' : 'Send'}</button>
      </div>
      <details className="composer-how">
        <summary>{STRATEGY[how.strategy].name}, up to {how.agents} {how.agents === 1 ? 'agent' : 'agents'}{used.length > 0 && `, on ${used.map((s) => s.name).join(' and ')}`}{used.some(paid) && `. This message may cost up to $${how.cap}`}</summary>
        <div>
          <label>How they work
            <select value={how.strategy} onChange={(e) => change({ strategy: e.target.value })}>{Object.entries(STRATEGY).map(([k, s]) => <option key={k} value={k}>{s.name}</option>)}</select>
          </label>
          <label>Most agents
            <input type="number" min={how.strategy === 'restarted_solo' ? 1 : 2} max={20} value={how.agents} onChange={(e) => change({ agents: Math.max(1, Math.min(20, Number(e.target.value) || 1)) })} />
          </label>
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
