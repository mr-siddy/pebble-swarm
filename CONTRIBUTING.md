# Contributing

Bug reports, results with local models, example tasks and code are all welcome. For a larger change, open an issue first. [How it works](docs/architecture.md) says where things are.

## Set up a checkout

You need git, [uv](https://docs.astral.sh/uv/getting-started/installation/), [Node.js](https://nodejs.org/) 22.12 or later with npm, and Docker, running.

```sh
git clone https://github.com/mr-siddy/pebble-swarm
cd pebble-swarm
uv sync
(cd frontend && npm ci && npm run build)
uv run swarm tasks seed      # makes the example tasks in tasks/ ready to use
```

## Run the app from it

```sh
export SWARM_HOME=~/.pebble-swarm-dev      # so that it does not share data with an installed app
uv run pebble-swarm start --port 8701
uv run pebble-swarm stop
```

Every command in the [README](README.md) works with `uv run` in front. After you change Python code, stop the app and start it again.

To see the service's output while you work, run it by hand instead, with the database of `docker-compose.yml`. It uses `~/.swarm` and port 8700, so do this in a terminal where `SWARM_HOME` is not set:

```sh
docker compose up -d
uv run swarmd              # stop it with Ctrl-C
uv run swarm ui            # in another terminal
```

On Linux, start `swarmd` like this, because containers cannot reach that database otherwise:

```sh
SWARM_GATEWAY_NETWORKS=swarm-dev-db \
SWARM_GATEWAY_DATABASE_URL=postgresql://swarm:swarm@postgres:5432/swarm uv run swarmd
```

## Tests

The tests need Postgres and the built web app. On a Mac, `docker compose up -d` starts Postgres. On Linux, run `.github/scripts/postgres.sh` instead, because the tests' containers cannot reach the other one.

**The tests delete everything in their database.** So they refuse to run unless its name contains `_test` at the end or before another `_`. The default is `swarm_test` on the server of `docker-compose.yml`; it is created if it is missing. For another one, or for two runs at once, set `SWARM_TEST_DATABASE_URL`:

```sh
export SWARM_TEST_DATABASE_URL=postgresql://swarm:swarm@localhost:5435/mine_test
```

| Group | Command | Needs |
| - | - | - |
| fast | `uv run pytest -m "not docker"` | Postgres |
| Docker | `uv run pytest -m "docker and not slow and not live"` | Docker |
| slow | `uv run pytest -m slow` | Docker, more time |
| web app | `cd frontend && npm test` | Node.js |
| live | see below | **real keys; costs money** |

For two Docker runs at once, also give each its own `SWARM_E2E_PREFIX`, for example `mine-test`. No test but the live ones calls a real provider, and none downloads a model.

The live tests send real requests to Anthropic and OpenAI and **are billed to you**: up to $1 for each of the two keys, if the prices in [`rates/`](rates/) are right. They never run by themselves, and nobody has to run them for a pull request.

```sh
SWARM_LIVE=1 ANTHROPIC_API_KEY=... uv run pytest -m live tests/test_live.py -s
```

Write a test first where you can. A pull request needs the fast tests, and the Docker tests if it touches containers, the grader, the gateway or sessions.

## Dependencies

After a change of `uv.lock` or `frontend/package-lock.json`, also one by Dependabot, write the list of licences again, or the checks fail:

```sh
uv sync && (cd frontend && npm ci)
uv run python scripts/third_party.py
```

It stops at a licence nobody has looked at yet.

## The web app

It is in [`frontend`](frontend/README.md), in React and TypeScript. With the app running from your checkout on port 8701:

```sh
cd frontend
SWARM_API_URL=http://127.0.0.1:8701 npm run dev
uv run pebble-swarm ui --url http://127.0.0.1:5180      # in another terminal, with the same SWARM_HOME
```

If port 5180 is taken, use the address that `npm run dev` prints.

Before a pull request: `npm test` and `npm run build`, which also checks the types.

## Test a local model

The models in [`models/catalog.toml`](models/catalog.toml) are marked "not tested by us" until somebody has done this. A model passes if, of nine jobs (three example tasks, three times each), **at least six are accepted, and each task at least once**. Results that do not pass help too.

```sh
pebble-swarm setup --model gpt-oss:20b      # prints the name for --source
for i in 1 2 3; do
  for t in csv-escaped-quotes invoice-rounding pagination-last-page; do
    pebble-swarm submit tasks/$t --source gpt-oss-20b --strategy restarted_solo \
      --session-timeout 15m --idle-timeout 15m --ttl 40m --wait
  done
done
```

This can take up to six hours. Do not use the computer for heavy work meanwhile, and do not leave out runs that failed. Then open an issue with the form "Local model result".

A change of the list is a pull request: put the numbers, the computer and the date in `tested`, correct `memory_gb` if needed, and link the issue.

## Add an example task

1. Make `tasks/NAME/` with `prompt.md`, `hidden/`, `task.toml` and `source/`: the project's files, not a git repository. Copy `task.toml` from [`tasks/invoice-rounding`](tasks/invoice-rounding/task.toml).
2. Run `uv run python -m swarm.seedtasks tasks/NAME` and put the commit it prints in `base_commit`. Repeat this when you change `source/`.
3. Add a correct fix as `tests/fixtures/seed_solutions/NAME.patch`. For a bug, also add `NAME.cheat.patch`: a wrong fix that passes the visible tests but not the hidden ones.
4. Add the name to `BUGFIX` or `PERF` in [`tests/test_seedtasks.py`](tests/test_seedtasks.py) and run `uv run pytest tests/test_seedtasks.py`.

Use only code that you wrote or that has a compatible licence. Everything in the task becomes public, the hidden tests too.

## Licence

The project is under [Apache-2.0](LICENSE). What you contribute comes under the same licence, with no further agreement: inbound = outbound. Contribute only what you have the right to give.
