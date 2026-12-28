# Connected sources and mixed swarms — design

The user connects the compute they already have; a job's sessions are spread over it. Local only: the
web app will later drive the same engine through a connector on the user's machine.

## Sources

| Kind | Connect | Runs in | Where the secret lives |
| - | - | - | - |
| `subscription` | `swarm connect claude` / `codex` | That CLI, on a normal network | The CLI's own login, in a Docker volume on this machine |
| `api` | `swarm connect claude --api` / `codex --api` | That CLI, through the gateway | Provider key in swarmd's environment |
| `endpoint` | `swarm connect ollama --model M`, `lmstudio`, or `endpoint --name N --base-url U --model M` | Codex, through the gateway | Nothing, or a key in an environment variable the user names |

- A row in `sources` never holds a secret. Our code never reads a subscription login: the user signs in
  inside the unmodified CLI, and sessions mount the volume at `/login`. Only the login is shared;
  config, history and memory are new for every session.
- Several logins per CLI, each with a name (see [agent sessions](2026-12-27-agent-sessions-design.md)).
  Switching between accounts of one provider to get round its limits is not supported.
- Endpoints must speak the OpenAI Responses API. They run in Codex because Anthropic does not support
  non-Claude models in Claude Code. An endpoint's supplier id contains a digest of its URL, model and
  prices, so its prices cannot change under a running job.

## Choosing a source

`swarm submit T --source claude --source codex`, or by role: `--source plan=claude --source work=codex`.
With neither `--source` nor `--agent`, every connected source is used. The job stores a snapshot.

A session's preferred source is number `(lane + wave) mod n` of the sources allowed for its role: parallel
branches alternate, and adaptive waves hand one source's result to the next source. A single agent uses the first.

- Preferred source at its own parallel limit: wait for it.
- Preferred source blocked (rate limit, subscription limit, login expired): use the next one.
- All blocked: wait. The deadline guard still freezes the best candidate in time.

A subscription session that stops on a limit or a lost login blocks its source for 15 minutes. With no
patch it counts as lost; a patch it had already made is kept and tested.

## Money

Subscription and free endpoint sessions charge nothing. They still take a hold, so the cap, session limits
and timeouts bound them the same way. Subscription usage is shadow-priced. Paid endpoints need prices.

## Risks accepted

- A subscription session has internet access and its agent can read the login. Use it only with
  repositories you trust. `api` and `endpoint` agents see neither keys nor the internet.
- `CLAUDE_SECURESTORAGE_CONFIG_DIR` (separate login folder) is undocumented; checked with the pinned Claude Code.

## Codex tools

For models without their own tool set (`gpt-5-codex`, any local model) Codex 0.179.0 sends grouped
`namespace` tools, which the gateway refuses. Gateway sessions switch off Codex's own sub-agents and goals,
and the gateway drops the remaining "ask the user" group. Before this, API-key jobs on the default
Codex model failed.

## Not verified

No real login, provider or model server has been used: tests use dummy logins and a fake server.
