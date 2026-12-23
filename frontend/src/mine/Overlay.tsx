import { useEffect, useRef } from 'react';
import { plain, whoName } from '../data/model';
import { stepsOf, type Step, type StepId } from '../data/steps';
import { clock, usd } from '../lib/format';
import { startCommands, useCommand } from '../state/command';
import { useSession } from '../state/session';
import { useStore } from '../state/store';
import { useSwarm } from '../state/useSwarm';
import { frame, goHome, openThing } from './focus';
import { flyTo, view } from './Rig';

/** The steps of the swarm on screen, at the moment shown. */
export function useSteps(): Step[] {
  const { m, msg, t } = useSwarm();
  return stepsOf(m, t, msg === m.messages.length - 1);
}

export function StepMark({ state }: { state: Step['state'] }) {
  return (
    <svg className={'mark m-' + state} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <circle cx="8" cy="8" r="7" />
      {state === 'ok' && <path d="M4.6 8.3l2.3 2.3 4.5-5" />}
      {state === 'bad' && <path d="M5.4 5.4l5.2 5.2M10.6 5.4l-5.2 5.2" />}
      {state === 'warn' && <path d="M8 4.2v4.6M8 11.4v.2" />}
      {state === 'off' && <path d="M5 8h6" />}
    </svg>
  );
}
const SAID: Record<Step['state'], string> = { wait: 'not reached', now: 'in progress', ok: 'done', bad: 'failed', warn: 'needs attention', off: 'not reached' };

/** Top: where the swarm stands, and the way to each part of it. */
export function StepStrip() {
  const steps = useSteps();
  const { m } = useSwarm();
  const sel = useStore((s) => s.sel);
  const problem = useSession((s) => s.problem);
  const command = useCommand();
  const signedOut = useSession((s) => s.status === 'sample');
  const pick = (id: StepId) => openThing({ kind: 'step', id });
  const { job } = m;
  return (
    <div className="top-stack">
      <nav className="steps" aria-label="Steps of this swarm">
        <ol>
          {steps.map((s) => (
            <li key={s.id}>
              <button className={'step s-' + s.state} aria-pressed={sel?.kind === 'step' && sel.id === s.id} onClick={() => pick(s.id)}>
                <StepMark state={s.state} />
                <span><b>{s.name}</b><small>{s.says}</small></span>
                <span className="vh">, {SAID[s.state]}</span>
              </button>
            </li>
          ))}
        </ol>
        <p className="meters">
          <span title="Time used, of the time limit"><b>{job.elapsedMin}</b> of {job.deadlineMin} min</span>
          <span title="Charged so far, of the spending cap"><b>{usd(job.settledMicros)}</b> of {usd(job.capMicros)}</span>
        </p>
      </nav>
      {!m.live ? (
        <p className="banner"><b>Sample swarm.</b> This is invented data. {signedOut && problem ? <>You are signed out: run <code className="cmd">{startCommands(command).at(-1)}</code> to see your own.</> : <a href="#jobs">See your swarms</a>}</p>
      ) : m.open && m.headline ? <p className="banner warn">{m.headline}</p> : m.cancelling ? <p className="banner warn">Cancelling this swarm…</p> : null}
    </div>
  );
}

const Icon = ({ d }: { d: string }) => <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d={d} /></svg>;

/** Right: the camera, for those who would rather press a button. */
export function CameraButtons() {
  const drag = useStore((s) => s.drag);
  const { setDrag } = useStore.getState();
  const zoom = (k: number) => flyTo({ dist: Math.max(4, Math.min(150, view.dist * k)) }, 350);
  const turn = (d: number) => flyTo({ az: view.az + d }, 500);
  const B = ({ name, d, on }: { name: string; d: string; on: () => void }) => <button onClick={on} aria-label={name} title={name}><Icon d={d} /></button>;
  return (
    <div className="cam" role="group" aria-label="Camera">
      <button className="cam-mode" aria-pressed={drag === 'move'} onClick={() => setDrag('move')} aria-label="Drag to move" title="Drag to move (right-drag turns)"><Icon d="M10 2.5v15M2.5 10h15M7.8 4.7L10 2.5l2.2 2.2M7.8 15.3l2.2 2.2 2.2-2.2M4.7 7.8L2.5 10l2.2 2.2M15.3 7.8l2.2 2.2-2.2 2.2" /></button>
      <button className="cam-mode" aria-pressed={drag === 'turn'} onClick={() => setDrag('turn')} aria-label="Drag to turn" title="Drag to turn (right-drag moves)"><Icon d="M3 10c0-2 3.1-3.6 7-3.6s7 1.6 7 3.6-3.1 3.6-7 3.6M12 11.2l-2.4 2.4 2.4 2.4" /></button>
      <B name="Zoom in" d="M10 4v12M4 10h12" on={() => zoom(0.65)} />
      <B name="Zoom out" d="M4 10h12" on={() => zoom(1.5)} />
      <B name="Turn left" d="M5 8a6 6 0 1 1-.6 4.6M5 3.5V8h4.5" on={() => turn(Math.PI / 5)} />
      <B name="Turn right" d="M15 8a6 6 0 1 0 .6 4.6M15 3.5V8h-4.5" on={() => turn(-Math.PI / 5)} />
      <B name="View from above" d="M10 3v9M6.5 8.7L10 12l3.5-3.3M4 16.5h12" on={() => flyTo({ el: view.el > 1.2 ? 0.72 : 1.45, ...(view.el > 1.2 ? {} : { az: 0 }) }, 800)} />
      <B name="Show the whole swarm" d="M3.5 7.5v-4h4M16.5 7.5v-4h-4M3.5 12.5v4h4M16.5 12.5v4h-4" on={goHome} />
      <button onClick={() => openThing({ kind: 'help', id: 'help' })} aria-label="What am I looking at?" title="What am I looking at?"><span aria-hidden="true">?</span></button>
    </div>
  );
}

const STEP_MS = 2300;
/** Plays messages one by one until the latest, and takes the camera along if asked. */
function useFollow() {
  const { m, msg } = useSwarm();
  const following = useStore((s) => s.following);
  const cam = useStore((s) => s.followCam);
  const last = m.messages.length - 1;
  useEffect(() => {
    if (!following || msg >= last) return;
    const t = setTimeout(() => useStore.getState().setMsg(msg + 1), STEP_MS);
    return () => clearTimeout(t);
  }, [following, msg, last]);
  const cur = m.messages[msg];
  const { from, to } = cur;
  const shown = useRef(m);
  shown.current = m;
  useEffect(() => {
    if (cam) frame(shown.current, from, to);
  }, [cam, msg, from, to]);
}

/** Bottom: what is happening, and the replay. Scrubbing moves the whole world to that moment. */
export function Timeline() {
  useFollow();
  const { m: swarm, msg } = useSwarm();
  const { messages, kinds } = swarm;
  const following = useStore((s) => s.following);
  const cam = useStore((s) => s.followCam);
  const { jump, replay, pause, setFollowCam } = useStore.getState();
  const last = messages.length - 1;
  const cur = messages[msg];
  const end = Math.max(1, messages[last].at);
  const playing = following && msg < last;

  return (
    <div className="timeline" role="group" aria-label="What happened, and replay">
      <div className="tl-cap" aria-live="polite">
        <span className="tl-kind" style={{ background: kinds[cur.kind].color }}>{cur.kind === 'order' && cur.to === 'board' ? 'Status' : kinds[cur.kind].name}</span>
        <span className="tl-route"><b>{whoName(swarm, cur.from)}</b> <span aria-label="to">→</span> <b>{whoName(swarm, cur.to)}</b></span>
        <span className="tl-text">{plain(cur.text)}</span>
      </div>
      <div className="tl-controls">
        <button onClick={() => jump(msg - 1)} disabled={msg === 0} aria-label="Previous event">◀</button>
        <button className="tl-play" onClick={playing ? pause : replay}>{playing ? 'Pause' : msg >= last ? 'Replay' : 'Play'}</button>
        <button onClick={() => jump(msg + 1)} disabled={msg >= last} aria-label="Next event">▶</button>
      </div>
      <div className="tl-track">
        <div className="tl-ticks">
          {messages.map((m, i) => (
            <button key={i} tabIndex={-1} aria-hidden="true" className={i === msg ? 'on' : i > msg ? 'future' : ''}
              style={{ left: (m.at / end) * 100 + '%', background: kinds[m.kind].color }}
              title={`${clock(m.at)} ${plain(m.text)}`} onClick={() => jump(i)} />
          ))}
        </div>
        <input type="range" min={0} max={end} step="any" value={cur.at} aria-label="Time"
          onChange={(e) => {
            const at = +e.target.value;
            jump(messages.reduce((best, m, i) => (Math.abs(m.at - at) < Math.abs(messages[best].at - at) ? i : best), 0));
          }}
          onKeyDown={(e) => {
            const d = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1 }[e.key];
            if (d) { e.preventDefault(); e.stopPropagation(); jump(msg + d); }
          }}
          aria-valuetext={`${clock(cur.at)}, ${plain(cur.text)}`} />
      </div>
      <span className="mono tl-clock">{clock(cur.at)} / {clock(end)}</span>
      <label className="tl-follow"><input type="checkbox" checked={cam} onChange={(e) => { setFollowCam(e.target.checked); if (e.target.checked && msg >= last && !swarm.open) replay(); }} />Follow the action</label>
    </div>
  );
}

export function FirstHint() {
  return <p className="first-hint">Click anything to open it. Drag to move, right-drag to turn, scroll to zoom.</p>;
}
