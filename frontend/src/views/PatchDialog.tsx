import { useEffect, useRef, useState } from 'react';
import { create } from 'zustand';
import { api } from '../data/api';

/** A patch's text, or one file of the result, over everything else. Open it with showPatch or showFile. */
interface Shown {
  job: string;
  digest: string;
  name: string;
  /** A file as it is with the patch applied, rather than the patch. */
  path?: string;
}
const useShown = create<{ patch: Shown | null }>(() => ({ patch: null }));
export const showPatch = (job: string, digest: string, name: string) => useShown.setState({ patch: { job, digest, name } });
export const showFile = (job: string, digest: string, path: string) => useShown.setState({ patch: { job, digest, name: path, path } });

const tone = (line: string) =>
  line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ') || line.startsWith('index ') ? 'file' : line.startsWith('@@') ? 'hunk' : line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : undefined;
const MAX_LINES = 5000;

export function PatchDialog() {
  const patch = useShown((s) => s.patch);
  const ref = useRef<HTMLDialogElement>(null);
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!patch) return;
    let current = true;
    setText(null);
    setError(null);
    ref.current?.showModal();
    (patch.path ? api.file(patch.job, patch.digest, patch.path) : api.patch(patch.job, patch.digest)).then(
      (t) => current && setText(t),
      (e: Error) => current && setError(e.message),
    );
    return () => void (current = false);
  }, [patch]);

  const lines = (text ?? '').split('\n');
  return (
    <dialog ref={ref} className="patch" aria-label={patch?.path ? 'File' : 'Patch'} onClose={() => useShown.setState({ patch: null })}>
      <header>
        <h2 className={patch?.path ? 'mono' : undefined}>{patch?.name}</h2>
        {patch?.path ? <button className="linkbtn digest" onClick={() => showPatch(patch.job, patch.digest, 'Code change')}>See what changed</button> : <span className="mono digest">{patch?.digest.slice(0, 12)}</span>}
        <button className="go ghost" onClick={() => ref.current?.close()}>Close</button>
      </header>
      {error ? <p className="note">{error}</p> : text === null ? <p>Reading…</p> : (
        <pre>
          {lines.slice(0, MAX_LINES).map((l, i) => <span key={i} className={patch?.path ? undefined : tone(l)}>{l + '\n'}</span>)}
          {lines.length > MAX_LINES && `… ${lines.length - MAX_LINES} more lines`}
        </pre>
      )}
    </dialog>
  );
}
