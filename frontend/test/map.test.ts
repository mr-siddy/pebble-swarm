import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Agent, SwarmModel } from '../src/data/model';
import { sampleSwarm } from '../src/data/sample';
import { DISTRICTS, SERVICES } from '../src/mine/layout';
import { CIRCLE, mapPlaces, PILL, route, SHEET, toSheet } from '../src/mine/mapLayout';

const swarm = (lanes: number, perLane: number): SwarmModel => {
  const kept = sampleSwarm.lanes.slice(0, lanes);
  return { ...sampleSwarm, lanes: kept, agents: kept.flatMap((l) => Array.from({ length: perLane }, (_, i) => ({ ...sampleSwarm.agents[0], id: `${l.id}-${i}`, lane: l.id }) as Agent)) };
};
const apart = (a: readonly number[], b: readonly number[]) => Math.hypot(a[0] - b[0], a[1] - b[1]);

test('every agent is inside its line of work, and none covers another, however many there are', () => {
  for (const lanes of [1, 2, 4])
    for (const n of [1, 2, 3, 7, 25, 50]) {
      const m = swarm(lanes, n);
      const at = mapPlaces(m);
      for (const p of at.lanes.values()) assert.ok(apart(p, [CIRCLE.x, CIRCLE.y]) + at.r <= CIRCLE.r + 6, 'line of work is on the island');
      const all = m.agents.map((a) => ({ lane: at.lanes.get(a.lane)!, ...at.agents.get(a.id)! }));
      all.forEach((a, i) => {
        assert.ok(apart(a.p, a.lane) + 10 * a.k <= at.r + 6, `${n} agents fit`);
        all.slice(i + 1).forEach((b) => assert.ok(apart(a.p, b.p) >= 20 * a.k - 0.01));
      });
    }
});

test('places are on the sheet, and every message has a line', () => {
  const at = mapPlaces(sampleSwarm);
  for (const [x, y] of Object.values(at.hubs)) assert.ok(x - PILL.w / 2 >= 0 && x + PILL.w / 2 <= SHEET.w && y - PILL.h / 2 >= 0 && y + PILL.h / 2 <= SHEET.h);
  for (const x of sampleSwarm.messages) assert.doesNotMatch(route(at, x), /NaN|Infinity/);
});

test('the camera marker lands on what the camera looks at', () => {
  const at = mapPlaces(sampleSwarm);
  assert.ok(apart(toSheet(sampleSwarm, at, SERVICES.grader.x, SERVICES.grader.z), at.hubs.grader) < 2);
  const lane = sampleSwarm.lanes[0];
  assert.ok(apart(toSheet(sampleSwarm, at, DISTRICTS[lane.slot].x, DISTRICTS[lane.slot].z), at.lanes.get(lane.id)!) < 2);
});
