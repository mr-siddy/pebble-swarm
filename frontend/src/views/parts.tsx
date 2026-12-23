import { Fragment, type ReactNode } from 'react';
import { agentOf, plain, type AgentStatus, type Shape, type SwarmModel } from '../data/model';
import { go } from '../state/store';
import { useSwarm } from '../state/useSwarm';

/*
 * Agent glyph: shape is the role, fill is the state, outline is who serves it.
 *   triangle plans · square implements · diamond continues from an earlier patch
 *   filled green: holding compute now · hollow: parked or finished · red cross: lease fenced
 *   dashed or solid outline: what serves it, in the words of the swarm shown
 */
export interface Look {
  shape: Shape;
  dashed: boolean;
  status: AgentStatus;
}
export function GlyphShape({ shape, dashed, status: st }: Look) {
  const stroke = st === 'fenced' ? 'var(--bad)' : st === 'active' ? 'var(--ok)' : 'var(--ink)';
  const fill = st === 'active' ? 'var(--ok)' : 'var(--surface)';
  const common = {
    fill,
    stroke,
    strokeWidth: 2,
    strokeDasharray: dashed ? '3 2' : undefined,
    className: st === 'active' ? 'pulse' : undefined,
  };
  return (
    <>
      {shape === 'triangle' ? (
        <path d="M0 -9L9.5 7H-9.5Z" {...common} />
      ) : shape === 'square' ? (
        <rect x={-8} y={-8} width={16} height={16} rx={2} {...common} />
      ) : (
        <path d="M0 -10L10 0L0 10L-10 0Z" {...common} />
      )}
      {st === 'fenced' && <path d="M-4 -4L4 4M4 -4L-4 4" stroke="var(--bad)" strokeWidth={2} />}
    </>
  );
}

export function Glyph({ id, status, size = 16 }: { id: string; status?: AgentStatus; size?: number }) {
  const a = agentOf(useSwarm().m, id);
  return a ? <Icon look={{ ...a, status: status ?? a.status }} size={size} /> : null;
}

function Icon({ look, size = 16 }: { look: Look; size?: number }) {
  return (
    <svg viewBox="-12 -12 24 24" width={size} height={size} aria-hidden="true">
      <GlyphShape {...look} />
    </svg>
  );
}

export function Chip({ id, status }: { id: string; status?: AgentStatus }) {
  const a = agentOf(useSwarm().m, id);
  if (!a) return null;
  return (
    <button className="ag" onClick={() => go('agent-' + id)} title={`${a.role}, ${status ?? a.status}`}>
      <Glyph id={id} status={status} />
      {plain(id)}
    </button>
  );
}

export function Pill({ tone, children }: { tone: string; children: ReactNode }) {
  return (
    <span className="pill" style={{ color: `var(--${tone})` }}>
      <i />
      <span>{children}</span>
    </span>
  );
}

export function GlyphKey() {
  const { text } = useSwarm().m;
  const rows: [Look, string][] = [
    [{ shape: 'triangle', dashed: false, status: 'done' }, 'Triangle: planner'],
    [{ shape: 'square', dashed: false, status: 'done' }, 'Square: implementer'],
    [{ shape: 'diamond', dashed: false, status: 'done' }, `Diamond: ${text.diamond}`],
    [{ shape: 'square', dashed: false, status: 'active' }, 'Filled green: working now'],
    [{ shape: 'square', dashed: false, status: 'done' }, 'Hollow: finished'],
    [{ shape: 'square', dashed: false, status: 'fenced' }, 'Red cross: stopped by a problem'],
    [{ shape: 'square', dashed: true, status: 'done' }, `Dashed outline: ${text.dashed}`],
    [{ shape: 'square', dashed: false, status: 'done' }, `Solid outline: ${text.solid}`],
  ];
  return (
    <div>
      <h3>Reading an agent</h3>
      <div className="gl">
        {rows.map(([look, says]) => (
          <Fragment key={says}>
            <Icon look={look} />
            <span>{says}</span>
          </Fragment>
        ))}
      </div>
    </div>
  );
}

/** The state of an agent, as a pill. */
export function StatusPill({ status }: { status: AgentStatus | 'absent' }) {
  const { m } = useSwarm();
  if (status === 'active') return <Pill tone="ok">{m.live ? 'Working' : 'Holding compute'}</Pill>;
  if (status === 'fenced') return <Pill tone="bad">{m.live ? 'Stopped' : 'Fenced'}</Pill>;
  return <Pill tone="muted">{status === 'absent' ? 'Not started yet' : m.text.parked}</Pill>;
}

/** What an artifact measured, as the large figure on its card. */
export const figureOf = (a: { ratio?: number; status: string; label: string }) =>
  a.ratio !== undefined ? a.ratio.toFixed(2) + '×' : a.status === 'run' ? 'pending' : a.label.toLowerCase();

/** Settled, held, free and kept for grading, as shares of the cap. */
export function BudgetBar({ className }: { className: string }) {
  const { job } = useSwarm().m;
  const pc = (v: number) => (Math.max(0, v) / job.capMicros) * 100 + '%';
  return (
    <div className={className} role="img" aria-label="Budget split">
      <i style={{ width: pc(job.settledMicros), background: 'var(--managed)' }} />
      <i style={{ width: pc(job.heldMicros), background: 'var(--owner)' }} />
      <i style={{ width: pc(freeMicros(job)) }} />
      <i style={{ width: pc(job.reserveMicros), background: 'var(--sealed)' }} />
    </div>
  );
}
export const freeMicros = (job: SwarmModel['job']) => Math.max(0, job.capMicros - job.settledMicros - job.heldMicros - job.reserveMicros);
