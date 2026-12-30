import { useEffect, useState, type ReactNode } from 'react';
import { api, type Card } from '../data/api';

/*
 * What a result does of what was asked, as swarmd worked it out from its own checks: nothing here
 * says "proven" that the card does not. A round of before there were requirements shows only what
 * failed.
 */
type Wish = Card['requirements'][number];
const STATES = [['failed', 'Failed'], ['proven', 'Proven'], ['unproven', 'Unproven']] as const;

function why(r: Wish, shot: boolean): string {
  if (r.state === 'proven') return r.proof === 'keeps' ? 'still as before' : '';
  const said = r.why || (r.expect && `expected: ${r.expect}`);
  return [said, shot ? 'see the screenshot' : ''].filter(Boolean).join(', ');
}

const Row = ({ name, tone, children }: { name: string; tone?: string; children: ReactNode }) => <><dt className={tone && 't-' + tone}>{name}</dt><dd>{children}</dd></>;

export function Asked({ card: c, job, sample, chat }: { card: Card; job?: string; sample?: boolean; chat?: boolean }) {
  const asked = c.requirements.length > 0;
  const bad = c.checks.some((x) => x.ok === false);
  const nothing = <span className="quiet">nothing</span>;
  const words = (r: Wish) => {
    const more = why(r, c.shots.some((s) => s.n === r.n));
    return <li key={r.n}>{c.requirements.length > 1 && <small className="no">{r.n}</small>}<span>{r.words}{more && <small> ({more})</small>}</span></li>;
  };
  return (
    <div className="asked">
      {sample && <p><span className="sample">Sample</span> Invented, like the rest of this swarm. This is how a result says what it does of what was asked.</p>}
      <dl>
        {sample && <Row name="Changed"><ul>{c.changed.paths.map((x) => <li key={x} className="mono">{x}</li>)}</ul></Row>}
        {STATES.map(([state, name]) => {
          const those = c.requirements.filter((r) => r.state === state);
          if (!those.length) return state === 'unproven' && asked ? <Row key={state} name={name}>{nothing}</Row> : null;
          return <Row key={state} name={name} tone={state}><ul>{those.map(words)}</ul></Row>;
        })}
        {asked && <Row name="Assumed">{c.assumed.length ? <ul>{c.assumed.map((x) => <li key={x}>{x}</li>)}</ul> : nothing}</Row>}
        {c.risks.length > 0 && <Row name="Risk" tone="unproven"><ul>{c.risks.map((x, n) => <li key={x}><span>{x}{n >= (c.known ?? 0) && <>{' '}<small>(the checker thinks so, no test shows it)</small></>}</span></li>)}</ul></Row>}
        {c.checks.length > 0 && (asked || bad) && <Row name="Checks"><ul className="checks">{c.checks.map((x) => <li key={x.name} className={x.ok === false ? 't-failed' : x.ok === null ? 'quiet' : undefined}>{x.name}: {x.text}</li>)}</ul></Row>}
      </dl>
      {job && c.shots.map((s) => <Shot key={s.n + s.digest} job={job} digest={s.digest} of={c.requirements.find((r) => r.n === s.n)?.words ?? 'the app'} />)}
      {c.left_out > 0 && <p>{c.left_out.toLocaleString('en-US')} {c.left_out === 1 ? 'file' : 'files'} that git ignores {c.left_out === 1 ? 'was' : 'were'} left out.</p>}
      {c.tag === 'failed' && chat && <p>The next message starts without this result.</p>}
    </div>
  );
}

/** Read with the sign-in, so it cannot be a plain address. */
function Shot({ job, digest, of }: { job: string; digest: string; of: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let made: string | null = null;
    let current = true;
    setUrl(null);
    setError(null);
    api.shot(job, digest).then((b) => { if (current) setUrl((made = URL.createObjectURL(b))); }, (e: Error) => { if (current) setError(e.message); });
    return () => { current = false; if (made) URL.revokeObjectURL(made); };
  }, [job, digest]);
  if (error) return <p className="note" role="alert">The screenshot of “{of}” cannot be read: {error}</p>;
  return (
    <figure className="shot">
      {url && <a href={url} target="_blank" rel="noreferrer" title="Open it in full size"><img src={url} alt={`Screenshot: ${of}`} /></a>}
      <figcaption>{url ? `Screenshot: ${of}` : 'Reading the screenshot…'}</figcaption>
    </figure>
  );
}
