/*
 * The anchors stand still at the edge of the screen while the circles move behind them: a bar for
 * every colour along the top, and a card for every machine or model at the lower left. They have
 * no say in where a circle is. Pure.
 */

export const GAP = 20;
/** The cards that fit; the rest are counted. */
export const CARDS = 5;

/** The row the bars stand in, in pixels of the screen; y is where the threads leave it. */
export interface Rail { x: number; w: number; y: number }

/** Shares the row by count, but no bar is narrower than its name. */
export function shares(counts: number[], least: number[], width: number, gap = GAP): number[] {
  const room = width - gap * Math.max(0, counts.length - 1);
  const names = least.reduce((a, b) => a + b, 0);
  if (names >= room) return least.map((x) => (x * room) / names);
  const out = counts.map(() => 0);
  const open = new Set(counts.keys());
  let left = room;
  // those whose share is too small get what their name needs, and the others share the rest
  for (;;) {
    const all = [...open].reduce((a, i) => a + counts[i], 0) || 1;
    const small = [...open].filter((i) => (left * counts[i]) / all < least[i]);
    if (!small.length) {
      for (const i of open) out[i] = (left * counts[i]) / all;
      return out;
    }
    for (const i of small) { out[i] = least[i]; open.delete(i); }
    left -= small.reduce((a, i) => a + least[i], 0);
  }
}

/** Paler the more there are, so that thousands make a veil and a few can still be followed. */
export const pale = (n: number) => Math.max(0.05, Math.min(0.5, 3.6 / Math.sqrt(Math.max(1, n))));
/** How much paper is mixed into their colour: however many lie on top of each other, it stays a mist. */
export const mist = (n: number) => Math.max(0, Math.min(0.7, Math.log10(Math.max(1, n) / 12) * 0.32));
