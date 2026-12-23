import { agentOf, artifactOf, plain, type SwarmModel } from './model';

/*
 * A swarm's messages as a conversation: what each agent said when it handed in its work, with
 * short lines in between for tasks given out and test results. Pure, and nothing is made up: an
 * agent's words are its own final message, and an agent that has not reported has said nothing.
 */
export type Entry =
  | { k: 'line'; at: number; from: string; to?: string; text: string; tone?: 'ok' | 'bad' }
  | { k: 'said'; at: number; who: string; text: string; notes?: string; plan: boolean; patch?: string };

const withoutMoney = (s: string) => s.replace(/\. \$[\d.,]+ reserved$/, '');

export function conversation(m: SwarmModel): Entry[] {
  const out: Entry[] = [];
  for (const x of m.messages) {
    const agent = agentOf(m, x.from);
    if (agent) {
      out.push({ k: 'said', at: x.at, who: agent.id, text: agent.note || plain(x.text), notes: agent.notes, plan: agent.role === 'Planner', patch: agent.patch });
    } else if (x.to === 'sandbox') continue; // its result follows
    else if (x.from === 'ctl' && x.to === 'board') {
      if (/^You asked/.test(x.text)) out.push({ k: 'line', at: x.at, from: 'ctl', text: x.text });
    } else if (x.from === 'sandbox') {
      const a = artifactOf(m, /^(?:Patch )?(p\d+):/.exec(x.text)?.[1]);
      out.push({ k: 'line', at: x.at, from: 'sandbox', text: plain(x.text), tone: a?.status === 'ok' && a.label === 'Passes' ? 'ok' : a?.status === 'bad' ? 'bad' : undefined });
    } else out.push({ k: 'line', at: x.at, from: x.from, to: agentOf(m, x.to) ? x.to : undefined, text: plain(withoutMoney(x.text)), tone: x.kind === 'fence' ? 'bad' : undefined });
  }
  return out;
}

/** Who is working now, in words. */
export function workingNow(m: SwarmModel): string {
  const who = m.agents.filter((a) => a.status === 'active').map((a) => plain(a.id));
  if (who.length) return `${who.length > 1 ? `${who.slice(0, -1).join(', ')} and ${who.at(-1)} are` : `${who[0]} is`} working`;
  if (m.artifacts.some((a) => a.status === 'frozen')) return 'Checking the chosen result once more';
  if (m.artifacts.some((a) => a.status === 'run')) return 'Testing';
  return m.artifacts.length ? 'Choosing what to do next' : 'Getting the project ready';
}
