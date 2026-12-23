import { generateNetwork, type Network } from './network';
import { sampleSwarm } from './sample';

/*
 * The whole network, for the "sample network" views: a seeded sample. The backend runs on
 * one machine and has no network to report. Real swarms come from data/live.ts.
 */

let cached: Network | null = null;

export function getNetwork(): Network {
  if (!cached) {
    cached = generateNetwork();
    const mine = cached.swarms.find((s) => s.detail?.name === sampleSwarm.name);
    if (mine?.detail) {
      mine.detail.spentMicros = sampleSwarm.job.settledMicros;
      mine.detail.heldMicros = sampleSwarm.job.heldMicros;
    }
  }
  return cached;
}
