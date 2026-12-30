import type { Chat, ChatMessage, JobBrief } from './api';
import { agentOf, artifactOf, HELPERS, plain, team, type SwarmModel } from './model';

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
    if (agent && x.kind === 'order') out.push({ k: 'line', at: x.at, from: agent.id, to: x.to, text: x.text });
    else if (agent?.helper) {   // what these hand in is for the swarm, not for you
      out.push({ k: 'line', at: x.at, from: agent.id, text: plain(x.text) });
    } else if (agent) {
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
  const active = m.agents.filter((a) => a.status === 'active');
  const who = team(active).map((a) => plain(a.id));
  if (who.length) return `${who.length > 1 ? `${who.slice(0, -1).join(', ')} and ${who.at(-1)} are` : `${who[0]} is`} working`;
  if (active.length) return HELPERS[active.at(-1)!.helper!].now;
  if (m.artifacts.some((a) => a.status === 'frozen')) return 'Checking the chosen result once more';
  if (m.artifacts.some((a) => a.status === 'run')) return 'Testing';
  return m.artifacts.length ? 'Choosing what to do next' : 'Getting the project ready';
}

/** What became of a message that started nothing of its own. */
export function fate(x: ChatMessage): { text: string; tone?: 'ok' | 'bad' } | null {
  const who = x.to_name ?? 'The orchestrator';
  switch (x.state) {
    case 'telling': return { text: `${who} gets this in a moment` };
    case 'told': return { text: `${who} was told`, tone: 'ok' };
    case 'waiting': return { text: 'Waits until the swarm is done with what it does now' };
    case 'dropped': return { text: 'Taken back' };
    case 'failed': return { text: x.facts.failed ?? 'This could not be started', tone: 'bad' };
    default: return null;
  }
}

/** What the swarm noticed in your folder before it began. */
export function noticed(x: ChatMessage): string[] {
  const files = x.facts.changed ?? [];
  return [
    ...(files.length ? [`You changed ${files.slice(0, 3).join(', ')}${files.length > 3 ? ` and ${files.length - 3} more` : ''}`] : []),
    ...(x.facts.set_aside ? ['Earlier results did not fit to that, so the swarm goes on with your files as they are'] : []),
  ];
}

/** The newest message that started work, and whether any is still on its way. */
export const lastJob = (c: Chat): string | null => c.messages.filter((x) => x.job_id).at(-1)?.job_id ?? null;
export const onItsWay = (c: Chat): boolean => c.messages.some((x) => x.state === 'waiting' || x.state === 'telling');

export interface ProjectJobs { id: string; name: string; latest: JobBrief; messages: number }
/** Jobs, newest first, as swarms: a project has one, however many messages it got. */
export function swarmsOf(jobs: JobBrief[]): ProjectJobs[] {
  const out = new Map<string, ProjectJobs>();
  for (const j of jobs) {
    const id = j.chat_id ?? j.job_id;
    const old = out.get(id);
    if (old) old.messages++;
    else out.set(id, { id, name: j.project ?? j.name, latest: j, messages: 1 });
  }
  return [...out.values()];
}
