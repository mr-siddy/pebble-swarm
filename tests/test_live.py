"""Live smoke (spec §10.5). CALLS REAL PROVIDERS AND COSTS MONEY.

Never runs by default: every test is marked `live` and skipped unless SWARM_LIVE=1.

What it does: a real `swarmd` subprocess (own database `<test db>_e2e`, temporary SWARM_HOME,
containers prefixed `swarm-1dx-test`, all removed afterwards) whose gateway talks to the REAL
Anthropic / OpenAI APIs, and the real `swarm` CLI submitting one cheap seed bugfix task:

  1. Claude Code, api mode        (needs ANTHROPIC_API_KEY)
  2. Codex, api mode              (needs OPENAI_API_KEY)
  3. owner_subscription mode      (needs SWARM_OWNER_TOKEN_CLAUDE or SWARM_OWNER_TOKEN_CODEX;
                                   one run per token present; billed $0, uses the subscription)

Each asserts a closed job (any outcome: a real model may fail the task; the smoke tests the
machinery), a signed bundle that verifies, charges <= cap and the settled-books invariants.

How to run (from the repo root, Docker and Postgres up, agent image built):

    SWARM_LIVE=1 ANTHROPIC_API_KEY=... OPENAI_API_KEY=... SWARM_OWNER_TOKEN_CLAUDE=... \\
    SWARM_TEST_DATABASE_URL=postgresql://swarm:swarm@localhost:5435/swarm_test \\
        uv run pytest -m live tests/test_live.py -s

Optional: SWARM_LIVE_TASK (seed task, default pagination-last-page), SWARM_LIVE_CLAUDE_MODEL /
SWARM_LIVE_CODEX_MODEL (default: the rate file's default models), SWARM_LIVE_RATE_FILE (default
rates/2026-12-23.2.toml; CHECK ITS PRICES FIRST: metering, holds and the cap all use them).

Cost bound: each api-mode job has cap $1.00 (grading reserve $0.20, at most 2 sessions), so the
api runs cost at most $2.00 in total at the rate file's prices; the owner_subscription runs are
billed $0 but use the subscription's quota. The cap holds only if the rate file's prices are
not lower than the providers' real prices.
"""
from __future__ import annotations

import json
import os

import pytest

from swarm import db as dbmod
from swarm.rates import DEFAULT_RATE_FILE
from tests.swarmd_stack import (INTERNAL, GATEWAY_TAG, Swarmd, e2e_db, job_checks,  # noqa: F401
                                remove_attempt_containers, remove_test_containers, reset_database, seed_task)
from tests.test_agents import agent_image  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.live, pytest.mark.docker,
    pytest.mark.skipif(os.environ.get("SWARM_LIVE") != "1", reason="live smoke costs money: set SWARM_LIVE=1"),
]

CAP_USD = "1.00"
RESERVE_USD = "0.20"
MAX_SESSIONS = "2"
TTL = "20m"
SECRETS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SWARM_OWNER_TOKEN_CLAUDE", "SWARM_OWNER_TOKEN_CODEX")
OWNER_ENV = {"claude": "SWARM_OWNER_TOKEN_CLAUDE", "codex": "SWARM_OWNER_TOKEN_CODEX"}
API_KEY_ENV = {"claude": "ANTHROPIC_API_KEY", "codex": "OPENAI_API_KEY"}


@pytest.fixture
def live_swarmd(e2e_db, tmp_path, agent_image, sandbox):  # noqa: F811
    """A function starting a live swarmd (called after the test's own skip checks)."""
    from swarm.network import remove_network

    reset_database(e2e_db)
    logdir = tmp_path / "logs"
    logdir.mkdir()
    rate_file = os.environ.get("SWARM_LIVE_RATE_FILE") or str(DEFAULT_RATE_FILE)
    d = Swarmd(e2e_db, tmp_path / "home", rate_file, logdir,
               live={k: os.environ[k] for k in SECRETS if os.environ.get(k)})
    def start() -> Swarmd:
        d.start()
        return d

    try:
        yield start
    finally:
        d.stop()
        with dbmod.connect(e2e_db) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM attempts").fetchall()]
        remove_attempt_containers(sandbox.client, ids)
        remove_test_containers(sandbox.client)
        remove_network(sandbox.client, INTERNAL)
        try:
            sandbox.client.images.remove(GATEWAY_TAG, force=True)
        except Exception:  # noqa: BLE001 - best effort
            pass


def _run(d: Swarmd, tmp_path, agent: str, auth: str) -> dict:
    task, _, _ = seed_task(tmp_path, os.environ.get("SWARM_LIVE_TASK", "pagination-last-page"))
    args = ["submit", str(task), "--agent", agent, "--auth", auth, "--cap", CAP_USD, "--reserve", RESERVE_USD,
            "--max-sessions", MAX_SESSIONS, "--ttl", TTL, "--wait", "--poll", "5"]
    model = os.environ.get(f"SWARM_LIVE_{agent.upper()}_MODEL")
    if model:
        args += ["--model", model]
    r = d.cli(*args, timeout=1800)
    print(r.stdout, r.stderr)
    assert r.returncode in (0, 1), (r.stdout, r.stderr, d.tail())
    job_id = r.stdout.splitlines()[0].split()[1]
    facts = job_checks(d.database_url, job_id, d.home)   # closed, books settled, bundle verifies
    assert len(facts["receipts"]) == 1
    assert facts["totals"].charges <= int(facts["job"]["cap_micros"])
    v = d.cli("verify", str(facts["bundle"]))
    assert v.returncode == 0, v.stdout
    bill = json.loads((facts["bundle"] / "bill.json").read_text())
    print(f"live {agent}/{auth}: outcome {facts['job']['outcome']} ({facts['job']['outcome_reason']}), "
          f"charged {facts['totals'].charges} micros, shadow {bill['shadow']['total_micros']} micros")
    return facts


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_live_api_mode(live_swarmd, tmp_path, agent):
    if not os.environ.get(API_KEY_ENV[agent]):
        pytest.skip(f"{API_KEY_ENV[agent]} not set")
    facts = _run(live_swarmd(), tmp_path, agent, "api")
    assert facts["totals"].charges > 0   # real usage was metered


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_live_owner_subscription(live_swarmd, tmp_path, agent):
    if not os.environ.get(OWNER_ENV[agent]):
        pytest.skip(f"{OWNER_ENV[agent]} not set")
    facts = _run(live_swarmd(), tmp_path, agent, "owner_subscription")
    assert facts["totals"].charges == 0   # the subscription pays; shadow costs are reporting only
