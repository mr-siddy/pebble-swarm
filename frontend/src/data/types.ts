/*
 * Types shared by the world view and the 2D views.
 *
 * Field names follow the core-loop schema (src/swarm/schema.sql) where a
 * concept already exists there: money is integer micro-dollars, tasks carry
 * an epoch, attempts carry a supplier and a state. Network-wide aggregates
 * (populations, pools, flows) are not in the schema yet; they are shaped the
 * way a read-only control-service endpoint would most likely return them.
 */

export type Micros = number; // 1 USD = 1_000_000. Always an integer.

export type Policy = 'public' | 'managed' | 'sealed' | 'owner';
export type Pool = 'community' | 'managed' | 'tee' | 'customer';
export type Theme = 'grove' | 'fields' | 'summit' | 'village' | 'dome' | 'fort';
export type Lens = 'requester' | 'contributor' | 'operator';

export type JobState = 'open' | 'grading' | 'settling' | 'closed';
export type JobOutcome =
  | 'accepted'
  | 'rejected'
  | 'inconclusive'
  | 'no_candidate'
  | 'baseline_failed'
  | 'cancelled';
export type TaskKind = 'baseline' | 'explore' | 'merge' | 'grade';
export type AttemptState = 'pending' | 'running' | 'succeeded' | 'failed' | 'lost';

/** A swarm is a job seen from the network. Coarse fields only, unless it is yours. */
export interface SwarmSummary {
  index: number;
  id: string;
  policy: Policy;
  theme: Theme;
  /** Logical sessions: saved agent sessions with a next action. Most are parked. */
  sessions: number;
  /** Sessions holding a model slot or sandbox right now. */
  active: number;
  /** Sessions whose lease was fenced in the last window. */
  fenced: number;
  /** 0..1, share of the swarm's work waiting in a queue. */
  pressure: number;
  /** Position on the demand plateau, world units. */
  x: number;
  z: number;
  r: number;
  mine: boolean;
  /** Only present for the viewer's own swarms. */
  detail?: OwnSwarm;
}

export interface OwnSwarm {
  name: string;
  goal: string;
  state: JobState;
  outcome?: JobOutcome;
  spentMicros: Micros;
  heldMicros: Micros;
  capMicros: Micros;
  gradingReserveMicros: Micros;
  deadlineMin: number;
  elapsedMin: number;
  strategy: string;
  /** Whether the 2D swarm views have data for this swarm. */
  opens: boolean;
}

export interface PoolSummary {
  pool: Pool;
  name: string;
  machines: number;
  slotsBusy: number;
  slotsTotal: number;
  x0: number;
  x1: number;
}

export interface ControlSummary {
  schedulerShards: number;
  graders: number;
  gradersBusy: number;
  gradingQueue: number;
  graderWaitP95Min: number;
  dispatchP95Ms: number;
}

export interface NetworkTotals {
  swarms: number;
  sessions: number;
  active: number;
  fenced: number;
  machines: number;
  leasesPerSec: number;
  spendPerHourMicros: Micros;
}

/** A flow aggregates every live lease between one region and one pool. */
export interface Flow {
  policy: Policy;
  pool: Pool;
  leases: number;
}
