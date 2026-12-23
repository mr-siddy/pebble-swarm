# Working on Pebble Swarm

For agents that change this repository. To **use** Pebble Swarm on another project, read [`skills/pebble-swarm/SKILL.md`](skills/pebble-swarm/SKILL.md) instead.

A Python service (`src/swarm`, Python 3.12) runs coding agents in Docker containers and grades their patches. The web app is in `frontend` (React, TypeScript, Three.js). [How it works](docs/architecture.md) says what each module does. [Contributing](CONTRIBUTING.md) has the setup and every test command.

## Commands

```sh
uv sync && (cd frontend && npm ci && npm run build)      # set up
uv run pytest -m "not docker" tests/test_money.py        # one file
uv run pytest -m "not docker"                            # fast tests; need Postgres
uv run pytest -m "docker and not slow and not live"      # need Docker
(cd frontend && npm test && npm run build)               # web app; the build checks the types
uv run python scripts/third_party.py                     # after any change of a lock file
```

To run the app, first `export SWARM_HOME=~/.pebble-swarm-dev`, then `uv run pebble-swarm start --port 8701`. Without that it uses the person's own swarms and logins.

## Ask the person first

- `pytest -m live` or `SWARM_LIVE=1`: real requests, billed to them.
- `pebble-swarm setup`, `ollama pull`: downloads of many gigabytes.
- `pebble-swarm connect`, or a job on a real source: uses their plan or money.
- Deleting `~/.pebble-swarm`, or Docker volumes named `pebble-swarm-*` or `swarm-login-*`: their results and logins.

## Rules

- Tests delete everything in their database. Never get around the check that its name contains `_test`.
- Tests use the fake provider (`src/swarm/fakeprovider.py`), never a real one.
- `gateway_policy.py` is a list of what is allowed. Add only what a recorded request needs, with a test that the dangerous neighbour is still refused.
- Money is whole micro-dollars (`money.py`), rounded up. No floats.
- A rate file never changes once it is published. For new prices, add a file with a new `version`.
- The web app shows only what was recorded. Sample data stays labelled as sample.
- Text for people is short and plain. Say what was not tested.
- Write the test first where you can, and run the Docker tests if you touch containers, the grader, the gateway or sessions.
