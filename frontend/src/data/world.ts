import type { Policy, Pool } from './types';

/*
 * World geometry. Three terraces stacked front to back:
 * demand plateau (swarms), control ledge (scheduler, graders), supply plain (machines).
 * Everything else in the scene reads its height from these functions.
 */

export const DEMAND = { x0: -40, x1: 40, z0: -46, z1: -6, y: 6, yb: 3.2 };
export const LEDGE = { x0: -40, x1: 40, z0: -2.5, z1: 4, y: 2.6, yb: 0.6 };
export const SUPPLY = { x0: -40, x1: 40, z0: 8, z1: 40, y: -0.8, yb: -3.4 };

export const demandY = (x: number, z: number): number =>
  DEMAND.y - 0.0011 * (x * x + 1.6 * (z + 26) * (z + 26));
export const ledgeY = (x: number): number => LEDGE.y - 0.0011 * x * x;
export const supplyY = (x: number, z: number): number =>
  SUPPLY.y - 0.0011 * (x * x + 1.4 * (z - 24) * (z - 24));

export interface Band<K extends string> {
  key: K;
  name: string;
  x0: number;
  x1: number;
}

export const POLICY_BANDS: Band<Policy>[] = [
  { key: 'public', name: 'Public', x0: -40, x1: -2 },
  { key: 'managed', name: 'Managed private', x0: -2, x1: 22 },
  { key: 'sealed', name: 'Sealed', x0: 22, x1: 33 },
  { key: 'owner', name: 'Owner only', x0: 33, x1: 40 },
];

export const POOL_BANDS: Band<Pool>[] = [
  { key: 'community', name: 'Community contributors', x0: -40, x1: -4 },
  { key: 'managed', name: 'Managed pool', x0: -4, x1: 22 },
  { key: 'tee', name: 'Attested hosts', x0: 22, x1: 33 },
  { key: 'customer', name: 'Customer clusters', x0: 33, x1: 40 },
];

/** Which pools may serve which policy. Mirrors §7 of the plan. */
export const ELIGIBLE: Record<Policy, Pool[]> = {
  public: ['community', 'managed'],
  managed: ['managed'],
  sealed: ['tee'],
  owner: ['customer'],
};

export const POLICY_READS: Record<Policy, string> = {
  public: 'Selected volunteers, platform services and authorised providers can read the content.',
  managed: 'Designated platform services and named processors can read the content. No public workers.',
  sealed: 'Only the requester and approved code inside attested execution environments can read the content.',
  owner: 'Data and keys stay in the customer cluster. Only agreed status and billing fields come back.',
};
