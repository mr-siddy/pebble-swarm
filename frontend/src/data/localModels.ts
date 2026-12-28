import type { LocalModels, Source } from './api';

/* What the connect form says about the models Ollama has on this computer. Pure, so it can be tested. */

export interface ModelRow {
  tag: string;
  name: string;
  /** Size, licence and what we know of it, in words. */
  facts: string;
  note: string;
  suggested: boolean;
  connected: boolean;
}

/** Either models to choose from, or what is in the way, with the command that helps, or whether to say where Ollama is from. */
export type LocalView = { k: 'list'; rows: ModelRow[] } | { k: 'fix'; message: string; command: string | null; download: boolean };

const IN_THE_WAY: Record<LocalModels['state'], string> = {
  ready: 'Ollama has no model yet.',
  not_running: 'Ollama is not running on this computer.',
  too_old: 'The Ollama on this computer is too old.',
};

/** As Ollama counts: 1 GB is a thousand million bytes. */
export function modelSize(bytes: number): string {
  if (bytes < 1e9) return `${Math.max(1, Math.round(bytes / 1e6))} MB`;
  const gb = bytes / 1e9;
  return `${gb < 10 ? Number(gb.toFixed(1)) : Math.round(gb)} GB`;
}

export function localView(a: LocalModels): LocalView {
  if (a.state !== 'ready' || !a.models.length) {
    return { k: 'fix', message: a.message || IN_THE_WAY[a.state], command: a.setup_command, download: a.state === 'not_running' && !a.setup_command };
  }
  return {
    k: 'list',
    rows: a.models.map((m) => ({
      tag: m.tag,
      name: m.name || m.tag,
      facts: [m.name && m.name !== m.tag ? m.tag : '', m.size_bytes ? modelSize(m.size_bytes) : '', m.licence ? `licence ${m.licence}` : ''].filter(Boolean).join(', '),
      note: (m.tested ? `Tested: ${m.tested}` : 'Not tested by us') + (m.memory_gb && !m.suggested ? `. Made for computers with ${m.memory_gb} GB of memory or more; may be very slow on this one` : ''),
      suggested: m.suggested,
      connected: m.connected,
    })),
  };
}

/** Where to type a command: `uv run` works only in the project's own folder. */
export const whereToRun = (command: string) => (command.startsWith('uv run ') ? 'in a terminal, in the project folder' : 'in a terminal');

/** What the connect form opens with: the free model for someone who has nothing connected. Null: not known yet. */
export const firstChoice = (sources: Source[] | null): 'local' | 'claude-login' => (sources && !sources.length ? 'local' : 'claude-login');

/** The name for one more login of a CLI: the CLI's own, then claude-2, claude-3 and so on. */
export function loginName(agent: string, sources: Source[]): string {
  const taken = new Set(sources.map((s) => s.name));
  let name = agent;
  for (let n = 2; taken.has(name); n++) name = `${agent}-${n}`;
  return name;
}
