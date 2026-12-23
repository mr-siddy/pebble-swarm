import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Experiment, Run } from '../src/data/api';
import { bar, DIFFERENCE, grid, intervalText, RATIO, signedPct, times } from '../src/data/experiment';

test('intervals sit where their axis says, and past its ends are marked as cut', () => {
  assert.deepEqual(bar({ value: 0, low: -0.5, high: 0.5 }, DIFFERENCE), { at: 0.5, from: 0.25, to: 0.75, cut: { low: false, high: false } });
  assert.deepEqual(bar({ value: 1, low: 0.5, high: 2 }, RATIO), { at: 0.5, from: 0.25, to: 0.75, cut: { low: false, high: false } });
  assert.deepEqual(bar({ value: 8, low: 2, high: null }, RATIO), { at: null, from: 0.75, to: 1, cut: { low: false, high: true } });
  assert.deepEqual(bar({ value: 0, low: 0, high: 1 }, RATIO), { at: null, from: 0, to: 0.5, cut: { low: true, high: false } });
});

test('nothing is drawn for what is not known', () => {
  const none = { value: null, low: null, high: null };
  assert.equal(bar(none, RATIO), null);
  assert.equal(intervalText(none, times), 'cannot be worked out yet');
  assert.deepEqual(bar({ value: 0.5, low: null, high: null }, DIFFERENCE), { at: 0.75, from: 0.75, to: 0.75, cut: { low: false, high: false } });
  assert.deepEqual(bar({ value: 5, low: null, high: null }, RATIO), { at: null, from: 1, to: 1, cut: { low: false, high: true } });
  assert.equal(intervalText({ value: 0.5, low: null, high: null }, signedPct), '+50% (no interval yet)');
  assert.equal(intervalText({ value: null, low: 1.2, high: null }, times), '? (1.20× to no upper limit)');
});

test('the grid keeps strategies in their columns whatever order they ran in', () => {
  const run = (position: number, task: string, strategy: string, repeat = 1): Run => ({ position, task, repeat, strategy, state: 'waiting', tries: [] });
  const rows = grid({ strategies: ['a', 'b'], runs: [run(1, 'y', 'b'), run(2, 'y', 'a'), run(3, 'x', 'a'), run(4, 'x', 'b'), run(5, 'y', 'a', 2)] } as unknown as Experiment);
  assert.deepEqual(rows.map((r) => [r.task, r.repeat, ...r.cells.map((c) => c?.position)]), [['y', 1, 2, 1], ['x', 1, 3, 4], ['y', 2, 5, undefined]]);
});
