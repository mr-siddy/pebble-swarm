import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Connecting, LocalModels, Source } from '../src/data/api';
import { firstChoice, localView, loginName, modelSize, whereToRun } from '../src/data/localModels';

// the client reads the browser's storage when it is loaded; Node has none that works
const kept: Record<string, string> = {};
Object.defineProperty(globalThis, 'localStorage', { value: { getItem: (k: string) => kept[k] ?? null, setItem: (k: string, v: string) => { kept[k] = v; }, removeItem: (k: string) => { delete kept[k]; } }, configurable: true });
const { connectLocal, forget, readLocal, useLocalConnect } = await import('../src/state/localConnect');
const { startCommands } = await import('../src/state/command');

const model = (over: Partial<LocalModels['models'][number]> = {}): LocalModels['models'][number] => ({
  tag: 'gpt-oss:20b', name: 'gpt-oss 20B', size_bytes: 13_793_441_244, licence: 'Apache-2.0', tested: '', memory_gb: 24, suggested: true, connected: false, ...over,
});
const answer = (over: Partial<LocalModels> = {}): LocalModels => ({ state: 'ready', message: null, setup_command: 'pebble-swarm setup', connecting: null, models: [model()], ...over });

test('a model says its size, licence and that we have not tested it', () => {
  assert.deepEqual(localView(answer()), {
    k: 'list',
    rows: [{ tag: 'gpt-oss:20b', name: 'gpt-oss 20B', facts: 'gpt-oss:20b, 14 GB, licence Apache-2.0', note: 'Not tested by us', suggested: true, connected: false }],
  });
});

test('a model that is not in our list claims nothing we do not know', () => {
  const v = localView(answer({ models: [model({ tag: 'llama:8b', name: 'llama:8b', size_bytes: 4_661_224_676, licence: null, tested: null, memory_gb: null, suggested: false, connected: true })] }));
  assert.deepEqual(v.k === 'list' && v.rows, [{ tag: 'llama:8b', name: 'llama:8b', facts: '4.7 GB', note: 'Not tested by us', suggested: false, connected: true }]);
});

test('test results are shown, and the order is the server’s', () => {
  const v = localView(answer({ models: [model({ tag: 'b', tested: '7 of 9 accepted' }), model({ tag: 'a' })] }));
  assert.deepEqual(v.k === 'list' && v.rows.map((r) => [r.tag, r.note]), [['b', 'Tested: 7 of 9 accepted'], ['a', 'Not tested by us']]);
});

test('what is in the way comes in the server’s words, with the setup command', () => {
  for (const state of ['not_running', 'too_old'] as const) {
    assert.deepEqual(localView(answer({ state, message: 'Start Ollama.', models: [] })), { k: 'fix', message: 'Start Ollama.', command: 'pebble-swarm setup', download: false });
  }
  // models are never offered while Ollama cannot run them
  assert.equal(localView(answer({ state: 'too_old', message: 'Update Ollama.' })).k, 'fix');
});

test('no model at all is explained even without a message', () => {
  assert.deepEqual(localView(answer({ models: [] })), { k: 'fix', message: 'Ollama has no model yet.', command: 'pebble-swarm setup', download: false });
});

test('without a command that helps, only what is wrong and where to get Ollama', () => {
  const off = localView(answer({ state: 'not_running', message: 'Start Ollama.', setup_command: null, models: [] }));
  assert.deepEqual(off, { k: 'fix', message: 'Start Ollama.', command: null, download: true });
  // this message has the address itself
  const old = localView(answer({ state: 'too_old', message: 'Update it.', setup_command: null, models: [] }));
  assert.deepEqual(old, { k: 'fix', message: 'Update it.', command: null, download: false });
});

test('sizes read as Ollama shows them', () => {
  assert.deepEqual([274_302_450, 1_000_000_000, 6_594_474_711, 9_960_000_000, 23_938_331_200].map(modelSize), ['274 MB', '1 GB', '6.6 GB', '10 GB', '24 GB']);
});

test('a size Ollama does not give is left out', () => {
  const v = localView(answer({ models: [model({ size_bytes: 0 })] }));
  assert.equal(v.k === 'list' && v.rows[0].facts, 'gpt-oss:20b, licence Apache-2.0');
});

test('a model of ours that is too large says so', () => {
  const v = localView(answer({ models: [model({ memory_gb: 48, suggested: false })] }));
  assert.match(v.k === 'list' ? v.rows[0].note : '', /^Not tested by us\. Made for computers with 48 GB/);
});

test('the start commands fit how swarmd is run', () => {
  assert.deepEqual(startCommands('pebble-swarm'), ['pebble-swarm start']);
  assert.deepEqual(startCommands('uv run pebble-swarm'), ['uv run pebble-swarm start']);
  assert.deepEqual(startCommands('uv run swarm'), ['uv run swarmd', 'uv run swarm ui']);
});

test('only a checkout needs its folder for a command', () => {
  assert.equal(whereToRun('pebble-swarm connect claude'), 'in a terminal');
  assert.equal(whereToRun('uv run swarm connect claude'), 'in a terminal, in the project folder');
});

test('the free model is the first choice only when nothing is connected', () => {
  assert.equal(firstChoice([]), 'local');
  assert.equal(firstChoice([{ name: 'claude' } as Source]), 'claude-login');
  assert.equal(firstChoice(null), 'claude-login');
});

const last = (over: Partial<Connecting> = {}): Connecting => ({ tag: 'gpt-oss:20b', state: 'loading', message: null, source: null, started_at: 't1', ...over });
const idle = { tag: null, error: null, connected: null };

/** swarmd, answering each request with what `replies` has for it. */
async function against(replies: { post?: () => Response | Promise<Response>; get?: () => LocalModels }, run: (posts: unknown[]) => Promise<void>) {
  const real = globalThis.fetch;
  const posts: unknown[] = [];
  globalThis.fetch = (async (_url: string, init: RequestInit) => {
    if (init.method === 'GET') return Response.json(replies.get!());
    posts.push(JSON.parse(String(init.body)));
    return replies.post!();
  }) as typeof fetch;
  useLocalConnect.setState(idle);
  for (const k of Object.keys(kept)) delete kept[k];
  try {
    await run(posts);
  } finally {
    globalThis.fetch = real;
  }
}

test('two quick clicks connect once, and the result is swarmd’s', async () => {
  let now = last();
  await against({ post: () => Response.json(last(), { status: 202 }), get: () => answer({ connecting: now }) }, async (posts) => {
    const first = connectLocal('gpt-oss:20b');
    await connectLocal('llama:8b');
    await first;
    assert.deepEqual(posts, [{ tag: 'gpt-oss:20b' }]);
    assert.equal(useLocalConnect.getState().tag, 'gpt-oss:20b');
    now = last({ state: 'failed', message: 'It gave no tool call.' });
    await readLocal();
    assert.deepEqual(useLocalConnect.getState(), { ...idle, error: 'It gave no tool call.' });
    forget();
    await readLocal();
    assert.deepEqual(useLocalConnect.getState(), idle);
  });
});

test('a page opened while a model loads, or after, shows it, and the result once', async () => {
  let now = last();
  await against({ get: () => answer({ connecting: now }) }, async () => {
    await readLocal();
    assert.equal(useLocalConnect.getState().tag, 'gpt-oss:20b');
    now = last({ state: 'connected', message: 'It will be slow', source: 'gpt-oss-20b' });
    await readLocal();
    const { connected } = useLocalConnect.getState();
    assert.deepEqual(connected, { name: 'gpt-oss 20B', source: 'gpt-oss-20b', message: 'It will be slow' });
    useLocalConnect.setState(idle);         // reloaded
    await readLocal();
    assert.deepEqual(useLocalConnect.getState(), idle);
    now = { ...now, started_at: 't2' };     // another one, that finished while the page was closed
    await readLocal();
    assert.equal(useLocalConnect.getState().connected?.source, 'gpt-oss-20b');
  });
});

test('a refusal is shown, and an old result does not replace it', async () => {
  const old = last({ state: 'connected', source: 'x', started_at: 't0' });
  await against({ post: () => Response.json({ detail: 'It is in use.' }, { status: 409 }), get: () => answer({ connecting: old }) }, async () => {
    kept['swarm.local'] = 't0';
    await connectLocal('gpt-oss:20b');
    await readLocal();
    assert.deepEqual(useLocalConnect.getState(), { ...idle, error: 'It is in use.' });
  });
});

test('an answer from before the click does not end the waiting', async () => {
  let reply = (_: Response) => {};
  const old = last({ state: 'failed', message: 'old', started_at: 't0' });
  await against({ post: () => new Promise<Response>((ok) => { reply = ok; }), get: () => answer({ connecting: old }) }, async () => {
    const click = connectLocal('gpt-oss:20b');
    await readLocal();
    assert.equal(useLocalConnect.getState().tag, 'gpt-oss:20b');
    reply(Response.json(last(), { status: 202 }));
    await click;
    assert.deepEqual(useLocalConnect.getState(), { ...idle, tag: 'gpt-oss:20b' });
  });
});

test('a swarmd that was restarted has forgotten the model', async () => {
  await against({ get: () => answer() }, async () => {
    useLocalConnect.setState({ ...idle, tag: 'gpt-oss:20b' });
    await readLocal();
    assert.match(useLocalConnect.getState().error ?? '', /Connect it again/);
  });
});

test('one more login gets the next free name', () => {
  const have = (...names: string[]) => names.map((name) => ({ name }) as Source);
  assert.equal(loginName('claude', []), 'claude');
  assert.equal(loginName('claude', have('claude', 'codex')), 'claude-2');
  assert.equal(loginName('claude', have('claude', 'claude-2', 'claude-4')), 'claude-3');
  assert.equal(loginName('codex', have('work')), 'codex');
});
