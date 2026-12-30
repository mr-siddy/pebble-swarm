import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';
import { api } from '../data/api';
import { UNTESTED } from '../data/live';
import { agentOf, artifactOf, plain, resultAt, statusAt, whoName, type Artifact } from '../data/model';
import { stepsOf } from '../data/steps';
import { Asked } from './Asked';
import { useSwarm } from '../state/useSwarm';
import { showFile, showPatch } from '../views/PatchDialog';
import { openThing } from './focus';
import { StepMark } from './Overlay';

/*
 * What a swarm produced, in two rows: the final result above, everything made on the way below.
 * Used by the Outputs card in the world and under each answer in the chat.
 */

/** What a click on a patch does: in the world the camera goes to it; the chat shows its code. */
export const OpenPatch = createContext<(a: Artifact) => void>((a) => openThing({ kind: 'artifact', id: a.id }));

/** An agent's own words come as Markdown; this only drops the marks. */
export const Said = ({ text }: { text: string }) => <p className="said">{text.replace(/\*\*|`/g, '')}</p>;
export const List = ({ children, empty }: { children: ReactNode[]; empty: string }) => (children.length ? <ul className="rows">{children}</ul> : <p>{empty}</p>);

export const RESULT: Record<Artifact['status'], [string, 'ok' | 'bad' | 'now' | 'off']> = {
  ok: ['Passed the tests', 'ok'], bad: ['Failed', 'bad'], run: ['Being tested', 'now'], flat: ['No gain', 'off'], frozen: ['Chosen as the finalist', 'now'],
};
/** A patch's result in words, and its mark. A typed task may have no tests: that is not a pass. */
export function resultOf(a: Artifact, t: number): [string, 'ok' | 'bad' | 'now' | 'off' | 'warn'] {
  const st = resultAt(a, t);
  if (st === 'ok' && a.label === UNTESTED) return [UNTESTED, 'warn'];
  return st === 'bad' || st === 'flat' ? [a.label, RESULT[st][1]] : RESULT[st];
}

export function PatchRow({ a, chosen }: { a: Artifact; chosen?: boolean }) {
  const { m, t } = useSwarm();
  const open = useContext(OpenPatch);
  const [says, mark] = resultOf(a, t);
  return (
    <li>
      <button className="row" onClick={() => open(a)}>
        <StepMark state={mark} />
        <span><b>{whoName(m, a.id)}</b><small>{says}{a.ratio !== undefined && resultAt(a, t) !== 'run' ? `, ${a.ratio.toFixed(2)}× the run time` : ''}</small></span>
        <small>{chosen ? 'Chosen' : a.by ? whoName(m, a.by) : ''}</small>
      </button>
    </li>
  );
}

const count = (text: string) => {
  const out: { path: string; add: number; del: number; gone: boolean }[] = [];
  let body = false;
  for (const l of text.split('\n')) {
    const head = /^diff --git a\/.* b\/(.*)$/.exec(l);
    if (head) {
      out.push({ path: head[1], add: 0, del: 0, gone: false });
      body = false;
    } else if (l.startsWith('@@')) body = true;
    else if (!body && l.startsWith('deleted file')) out[out.length - 1].gone = true;
    else if (body && l[0] === '+') out[out.length - 1].add++;
    else if (body && l[0] === '-') out[out.length - 1].del++;
  }
  return out;
};

/** Files a patch changes, each of which opens, and ways to take them away. */
export function Changes({ job, digest, name }: { job: string; digest: string; name: string }) {
  const [files, setFiles] = useState<ReturnType<typeof count> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  useEffect(() => {
    let current = true;
    setFiles(null);
    api.patch(job, digest).then((text) => current && setFiles(count(text)), (e: Error) => current && setError(e.message));
    return () => void (current = false);
  }, [job, digest]);
  const save = () =>
    api.project(job, digest).then((blob) => {
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'project.zip';
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
      setError(null);
    }, (e: Error) => setError(e.message));
  return (
    <div>
      {files && (
        <ul className="files">
          {(all ? files : files.slice(0, 8)).map((f) => (
            <li key={f.path}>
              {f.gone ? <span className="mono">{f.path} (deleted)</span> : <button className="mono linkbtn" title="Open this file" onClick={() => showFile(job, digest, f.path)}>{f.path}</button>}
              <b className="add">+{f.add}</b><b className="del">−{f.del}</b>
            </li>
          ))}
          {!all && files.length > 8 && <li><button className="linkbtn" onClick={() => setAll(true)}>Show {files.length - 8} more</button></li>}
        </ul>
      )}
      <div className="btnrow">
        <button className="go" onClick={() => showPatch(job, digest, name)}>See the code change</button>
        <button className="go ghost" onClick={save} title="The whole project with this change, as a zip file">Download project</button>
      </div>
      {error && <p className="note" role="alert">{error}</p>}
    </div>
  );
}

/** Notes or a plan an agent left without handing in a patch. */
function NotesRow({ id }: { id: string }) {
  const { m } = useSwarm();
  const a = agentOf(m, id)!;
  return (
    <li>
      <details className="row-notes">
        <summary><span><b>{a.role === 'Planner' ? 'Plan' : 'Notes'}</b><small>No code change</small></span><small>{whoName(m, id)}</small></summary>
        <Said text={a.notes || a.note || ''} />
      </details>
    </li>
  );
}

export function Outputs() {
  const { m, t, msg } = useSwarm();
  const step = stepsOf(m, t, msg === m.messages.length - 1)[4];
  const over = step.state !== 'wait';
  const patches = m.artifacts.filter((a) => a.place === 'field' && a.at <= t);
  const final = m.artifacts.find((a) => a.status === 'frozen' && a.at <= t);
  const winner = final && artifactOf(m, final.parents[0]);
  const words = m.agents.filter((a) => a.lane !== 'orchestrator' && !a.helper && (a.notes || a.note) && ['done', 'fenced'].includes(statusAt(m, a, t)) && !a.patch && !m.artifacts.some((k) => k.by === a.id));
  const ready = over && winner;
  return (
    <div className="outputs">
      <section className="out-final" aria-label="Final result">
        <h3>Final result</h3>
        <p className={'state s-' + step.state}><StepMark state={step.state} />{over ? step.says : 'Not ready yet'}</p>
        {over && m.headline && <p className="ink">{plain(m.headline)}</p>}
        {!over && <p>{!m.live ? 'The sample swarm never finishes.' : m.open ? 'It appears here when the swarm has finished.' : 'It appears here at the end of the replay.'}{winner ? ` ${whoName(m, winner.id)} is chosen and being checked once more.` : ''}</p>}
        {m.card && (over || (!m.live && final)) && <Asked card={m.card} job={m.jobId} sample={!m.live} chat={!!m.chatId} />}
        {ready && winner.patch && m.jobId ? <Changes job={m.jobId} digest={winner.patch} name={whoName(m, winner.id)} /> : null}
      </section>
      <section className="out-mid" aria-label="Intermediate outcomes">
        <h3>Intermediate outcomes{patches.length + words.length > 0 && <small>{patches.length + words.length}</small>}</h3>
        <List empty={over ? 'Nothing was handed in along the way.' : 'Patches, plans and notes appear here as agents hand them in.'}>
          {[...words.map((a) => <NotesRow key={a.id} id={a.id} />), ...patches.map((a) => <PatchRow key={a.id} a={a} chosen={a.id === winner?.id} />)]}
        </List>
      </section>
    </div>
  );
}
