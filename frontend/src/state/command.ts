import { useEffect } from 'react';
import { create } from 'zustand';
import { api } from '../data/api';

/** How this swarmd's commands start in a terminal. swarmd says so also to a browser that is signed out; one
 *  that does not answer is most likely the installed app, stopped. */
const useSaid = create<{ command: string }>(() => ({ command: 'pebble-swarm' }));

export function useCommand(): string {
  useEffect(() => void api.command().then((command) => { if (command) useSaid.setState({ command }); }, () => undefined), []);
  return useSaid((s) => s.command);
}

/** The commands that start the service and sign this browser in. `start` does both. */
export const startCommands = (command: string) => (command === 'uv run swarm' ? ['uv run swarmd', 'uv run swarm ui'] : [`${command} start`]);

/** The app copies its example tasks into its own folder. */
export const exampleTasks = (command: string) => (command === 'uv run swarm' ? 'tasks/*' : '~/.pebble-swarm/tasks/*');
