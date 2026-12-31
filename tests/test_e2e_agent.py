"""End to end on real Docker: the real `claude` / `codex` CLIs in the agent
image on an internal network -> the gateway container (alias `gateway`) -> the fake provider on a
normal bridge. No real provider is ever called and no real credential is used.

Everything is created under the `swarm-pkge-test` prefix (or $SWARM_E2E_PREFIX-pkge-test) with label swarm=1 and removed after the
module. Jobs and leases are seeded at wall-clock time (the gateway container uses the real clock).
"""
from __future__ import annotations

import json
import os
import shlex
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from psycopg.conninfo import make_conninfo

from swarm import activity, leases, metering, scheduler
from swarm.agents import AgentRun, build_run
from swarm.gate import build_candidate
from swarm.gateway import build_image
from swarm.grader import Grader
from swarm.jobs import JobSpec, create_job
from swarm.money import Rate, Usage, price
from swarm.network import attach, ensure_internal_network, remove_network
from swarm.session import SessionSpec, run_session
from tests.conftest import TEST_DATABASE_URL
from tests.task_factory import CALC_BUGGY, CALC_FIXED, bugfix_task
from tests.test_agents import agent_image  # noqa: F401 - fixture

pytestmark = pytest.mark.docker

PREFIX = os.environ.get("SWARM_E2E_PREFIX", "swarm") + "-pkge-test"
LABELS = {"swarm": "1"}
GATEWAY_TAG = f"{PREFIX}-gateway:1"
INTERNAL = f"{PREFIX}-internal"
BRIDGE = f"{PREFIX}-bridge"
FAKE = f"{PREFIX}-fake"
GATEWAY = f"{PREFIX}-gateway"
# Dummy keys: the fake provider accepts anything; these only prove which key reached upstream.
KEYS = {"anthropic": "sk-ant-pkge-DUMMY-not-a-real-key", "openai": "sk-oai-pkge-DUMMY-not-a-real-key"}
RATE = Rate(input_per_mtok=3_000_000, output_per_mtok=15_000_000,
            cache_read_per_mtok=300_000, cache_write_per_mtok=3_750_000)
A_MODEL = "claude-sonnet-4-5"
O_MODEL = "gpt-5.5"
RATE_VERSION = "pkge-v1"
UPSTREAM_PATHS = {"anthropic": "/v1/messages", "openai": "/v1/responses"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- the stack


class Stack:
    def __init__(self, client, gateway, fake, fake_url, internal):
        self.client, self.gateway, self.fake, self.fake_url, self.internal = client, gateway, fake, fake_url, internal

    def script(self, **values) -> None:
        r = httpx.put(f"{self.fake_url}/_fake/script", json=values, timeout=10)
        assert r.status_code == 200, r.text
        assert httpx.delete(f"{self.fake_url}/_fake/requests", timeout=10).status_code == 200

    def requests(self) -> list[dict]:
        return httpx.get(f"{self.fake_url}/_fake/requests", timeout=10).json()

    def logs(self, since: datetime) -> str:
        return self.gateway.logs(since=since - timedelta(seconds=1)).decode()


def _host_port(container, port: int) -> str:
    for _ in range(100):   # published ports appear shortly after start
        container.reload()
        bound = (container.attrs["NetworkSettings"]["Ports"] or {}).get(f"{port}/tcp")
        if bound:
            return bound[0]["HostPort"]
        if container.status == "exited":
            break
        time.sleep(0.1)
    pytest.fail(f"{container.name} has no published port: " + container.logs().decode()[-2000:])


def _wait_http(url: str, what: str, logs) -> None:
    for _ in range(150):
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    pytest.fail(f"{what} did not start: " + logs()[-2000:])


def _cleanup(client) -> None:
    for c in client.containers.list(all=True, filters={"name": PREFIX}):
        c.remove(force=True)
    remove_network(client, INTERNAL)
    remove_network(client, BRIDGE)


@pytest.fixture(scope="module")
def stack(sandbox, agent_image):  # noqa: F811
    client = sandbox.client
    _cleanup(client)   # leftovers of an interrupted run
    build_image(client, GATEWAY_TAG)
    try:
        internal = ensure_internal_network(client, INTERNAL)
        client.networks.create(BRIDGE, driver="bridge", labels=LABELS)
        fake = client.containers.run(
            GATEWAY_TAG, ["python", "-m", "swarm.fakeprovider", "--host", "0.0.0.0", "--port", "9999"],
            name=FAKE, labels=LABELS, network=BRIDGE, detach=True, ports={"9999/tcp": ("127.0.0.1", None)})
        gateway = client.containers.run(
            GATEWAY_TAG, name=GATEWAY, labels=LABELS, network=BRIDGE, detach=True,
            environment={
                # From inside Docker the host's Postgres is host.docker.internal (same port).
                "SWARM_DATABASE_URL": make_conninfo(TEST_DATABASE_URL, host="host.docker.internal"),
                "ANTHROPIC_API_KEY": KEYS["anthropic"],
                "OPENAI_API_KEY": KEYS["openai"],
                "SWARM_UPSTREAM_ANTHROPIC": f"http://{FAKE}:9999",
                "SWARM_UPSTREAM_OPENAI": f"http://{FAKE}:9999",
            },
            extra_hosts={"host.docker.internal": "host-gateway"},
            ports={"8787/tcp": ("127.0.0.1", None)}, read_only=True, cap_drop=["ALL"],
            security_opt=["no-new-privileges"])
        attach(client, internal, GATEWAY, ["gateway"])
        fake_url = f"http://127.0.0.1:{_host_port(fake, 9999)}"
        _wait_http(f"{fake_url}/_fake/requests", "fake provider", lambda: fake.logs().decode())
        _wait_http(f"http://127.0.0.1:{_host_port(gateway, 8787)}/healthz", "gateway",
                   lambda: gateway.logs().decode())
        yield Stack(client, gateway, fake, fake_url, internal)
    finally:
        _cleanup(client)


# ---------------------------------------------------------------- helpers


@pytest.fixture
def rates(db):
    for supplier, model in (("anthropic", A_MODEL), ("openai", O_MODEL)):
        metering.upsert_rate(db, RATE_VERSION, supplier, model, RATE)


def lease_now(db, supplier: str, hold: int, agent: str = "claude"):
    """A job and a leased baseline attempt at wall-clock time (the gateway uses the real clock)."""
    now = utcnow()
    spec = JobSpec(tenant="local", task_digest="e" * 64, agent=agent, auth_mode="api",
                   rate_card_version=RATE_VERSION, cap_micros=5_000_000, grading_reserve_micros=1_000_000,
                   deadline=now + timedelta(minutes=30), idempotency_key=uuid4().hex)
    job_id = create_job(db, spec, now)[0]
    task_id = db.execute("SELECT id FROM tasks WHERE job_id = %s", (job_id,)).fetchone()["id"]
    return scheduler.dispatch(db, task_id, supplier=supplier, hold_micros=hold, now=now)


@pytest.fixture
def task(tmp_path, task_image):
    return bugfix_task(tmp_path, task_image)


def session(sandbox, image, task, attempt, run, network, timeout_s=240):
    spec = SessionSpec(task=task, parent_patch=b"", handoff="start notes\n", run=run,
                       attempt_id=attempt.attempt_id, network=network, session_timeout_s=timeout_s,
                       idle_timeout_s=120)
    return run_session(sandbox, TEST_DATABASE_URL, spec, utcnow, image=image,
                       name=f"{PREFIX}-agent-{uuid4().hex[:8]}", poll_s=1.0)


def steps(db, attempt) -> list[tuple]:
    return [(s["kind"], s["text"], s["detail"], s["ok"])
            for s in activity.of_attempts(db, [attempt.attempt_id]).get(attempt.attempt_id, [])]


def settled(db, attempt_id, timeout_s=10.0) -> None:
    """Usage is recorded just after the last byte is sent: wait for every reservation to settle."""
    deadline = time.monotonic() + timeout_s
    while metering.unsettled_reservations(db, attempt_id) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert metering.unsettled_reservations(db, attempt_id) == 0


def ledger_sums(db, attempt_id) -> dict[str, int]:
    rows = db.execute("SELECT entry_type, sum(amount_micros) AS s FROM ledger WHERE attempt_id = %s "
                      "GROUP BY entry_type", (attempt_id,)).fetchall()
    return {r["entry_type"]: int(r["s"]) for r in rows}


def usage_rows(db, attempt_id):
    return db.execute("SELECT * FROM usage_events WHERE attempt_id = %s ORDER BY id", (attempt_id,)).fetchall()


def rejections(logs: str) -> list[str]:
    return [ln for ln in logs.splitlines() if "-> 400" in ln]


def check_upstream_requests(reqs: list[dict], supplier: str, token: str) -> None:
    """Every request reached the fake through the gateway with the dummy key, never the lease token."""
    assert reqs
    for r in reqs:
        assert r["path"] == UPSTREAM_PATHS[supplier]
        if supplier == "anthropic":
            assert r["headers"].get("x-api-key") == KEYS["anthropic"]
            assert "authorization" not in r["headers"]
        else:
            assert r["headers"].get("authorization") == f"Bearer {KEYS['openai']}"
        assert token not in json.dumps(r)


def check_metering(db, attempt, n_requests: int, expected: list[Usage]) -> None:
    settled(db, attempt.attempt_id)
    rows = usage_rows(db, attempt.attempt_id)
    assert len(rows) == n_requests
    assert all(not r["estimated"] and not r["shadow"] for r in rows)
    assert [Usage(r["input_tokens"], r["output_tokens"], r["cache_read_tokens"], r["cache_write_tokens"])
            for r in rows] == expected
    priced = sum(price(u, RATE) for u in expected)
    assert sum(int(r["cost_micros"]) for r in rows) == priced
    sums = ledger_sums(db, attempt.attempt_id)
    assert sums.get("charge", 0) == priced and sums.get("platform_absorbed", 0) == 0


def grade_screen(sandbox, task, patch: bytes):
    return Grader(sandbox, command_timeout_s=120).grade(task, patch, "screen")


# ---------------------------------------------------------------- 1. Claude Code, api mode


CLAUDE_TURNS = [
    {"thinking": "Start by looking at the code.",
     "tool_calls": [{"name": "Bash", "input": {"command": "cat src/calc.py", "description": "Show calc.py"}}],
     "input_tokens": 1200, "output_tokens": 60},
    {"tool_calls": [{"name": "Read", "input": {"file_path": "/work/repo/src/calc.py"}}],
     "input_tokens": 300, "output_tokens": 30, },
    {"text": "add() subtracts; fixing it.",
     "tool_calls": [{"name": "Write", "input": {"file_path": "/work/repo/src/calc.py", "content": CALC_FIXED}}],
     "input_tokens": 400, "output_tokens": 90},
    {"tool_calls": [{"name": "Bash", "input": {
        "command": "PYTHONDONTWRITEBYTECODE=1 python -c 'from src.calc import add; assert add(2, 2) == 4; "
                   "print(\"CHECK-OK\")'", "description": "Check the fix"}}],
     "input_tokens": 500, "output_tokens": 50},
    {"text": "Fixed add() in src/calc.py.", "input_tokens": 600, "output_tokens": 25},
]


def _tool_results_text(body: dict) -> str:
    out = []
    for m in body.get("messages", []):
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                if b.get("type") == "tool_result":
                    c = b.get("content")
                    out.append(c if isinstance(c, str) else json.dumps(c))
    return "\n".join(out)


def test_claude_code_api_mode_multi_turn_fixes_the_bug(sandbox, agent_image, stack, db, rates, task):  # noqa: F811
    t, repo = task
    since = utcnow()
    stack.script(cache_read_tokens=700, turns=CLAUDE_TURNS)
    attempt = lease_now(db, "anthropic", hold=3_000_000)
    run = build_run("claude", "api", "Fix the bug in src/calc.py so that add() adds.", A_MODEL,
                    gateway_url="http://gateway:8787", lease_token=attempt.token, owner_token=None,
                    timeout_s=180, max_turns=10)
    result = session(sandbox, agent_image, t, attempt, run, stack.internal)
    logs = stack.logs(since)
    print(f"claude: ended_by={result.ended_by} exit={result.exit_code} requests={len(stack.requests())} "
          f"session={result.duration_s:.1f}s usage={result.cli.usage_by_model}")

    assert (result.ended_by, result.exit_code) == ("completed", 0), (result, logs[-3000:])
    assert result.cli.ok and result.cli.summary == "Fixed add() in src/calc.py."
    assert rejections(logs) == [] and "-> 404" not in logs
    reqs = stack.requests()
    assert len(reqs) == len(CLAUDE_TURNS)   # one upstream call per scripted turn
    check_upstream_requests(reqs, "anthropic", attempt.token)
    bodies = [json.loads(r["body"]) for r in reqs]
    assert all(b["model"] == A_MODEL and b["stream"] is True for b in bodies)
    # the tools really ran in the container: their results came back in later requests
    assert CALC_BUGGY.strip().splitlines()[1].strip() in _tool_results_text(bodies[1])   # Bash cat
    assert "CHECK-OK" in _tool_results_text(bodies[4])
    assert "thinking" in json.dumps(bodies[1]["messages"][1]["content"])   # thinking echoed back
    # gateway lines say "-> 200" for every call; never a lease token or the key
    assert logs.count(f"anthropic /v1/messages attempt {attempt.attempt_id} model {A_MODEL} -> 200") == len(reqs)
    assert attempt.token not in logs and KEYS["anthropic"] not in logs

    check_metering(db, attempt, len(reqs),
                   [Usage(x["input_tokens"], x["output_tokens"], 700, 0) for x in CLAUDE_TURNS])
    check = CLAUDE_TURNS[3]["tool_calls"][0]["input"]["command"]
    assert steps(db, attempt) == [
        ("run", "cat src/calc.py", "", True), ("read", "src/calc.py", "", True),
        ("say", "add() subtracts; fixing it.", "", True), ("edit", "src/calc.py", "+1 −1", True),
        ("run", check, "", True), ("say", "Fixed add() in src/calc.py.", "", True)]

    assert result.handoff == "start notes\n"
    gate = build_candidate(repo, t.base_commit, result.patch, t.allowed_paths, t.protected)
    assert gate.ok, (gate.reason, result.patch)
    assert {c.path: c.status for c in gate.changes} == {"src/calc.py": "M"}
    grade = grade_screen(sandbox, t, result.patch)
    assert grade.verdict == "pass", grade


# ---------------------------------------------------------------- 2. Codex, api mode


CODEX_PATCH = ("*** Begin Patch\n*** Update File: src/calc.py\n@@\n def add(a, b):\n"
               "-    return a - b\n+    return a + b\n*** End Patch\n")
CODEX_TURNS = [
    {"thinking": "Look at calc.py first.", "tool_calls": [{"name": "exec_command", "input": {"cmd": "cat src/calc.py"}}],
     "input_tokens": 900, "output_tokens": 40},
    {"tool_calls": [{"name": "apply_patch", "input": CODEX_PATCH}], "input_tokens": 300, "output_tokens": 80},
    {"tool_calls": [{"name": "exec_command", "input": {
        "cmd": "PYTHONDONTWRITEBYTECODE=1 python -c 'from src.calc import add; assert add(2, 2) == 4; print(\"CHECK-OK\")'"}}],
     "input_tokens": 350, "output_tokens": 45},
    {"text": "Fixed add() in src/calc.py.", "input_tokens": 400, "output_tokens": 20},
]


def _openai_outputs(body: dict) -> str:
    return "\n".join(json.dumps(i.get("output")) for i in body.get("input", [])
                     if isinstance(i, dict) and i.get("type") in ("function_call_output", "custom_tool_call_output"))


def test_codex_api_mode_multi_turn_fixes_the_bug(sandbox, agent_image, stack, db, rates, task):  # noqa: F811
    t, repo = task
    since = utcnow()
    stack.script(cache_read_tokens=500, turns=CODEX_TURNS)
    attempt = lease_now(db, "openai", hold=3_000_000, agent="codex")
    run = build_run("codex", "api", "Fix the bug in src/calc.py so that add() adds.", O_MODEL,
                    gateway_url="http://gateway:8787", lease_token=attempt.token, owner_token=None,
                    timeout_s=180, max_turns=10)
    result = session(sandbox, agent_image, t, attempt, run, stack.internal)
    logs = stack.logs(since)
    print(f"codex: ended_by={result.ended_by} exit={result.exit_code} requests={len(stack.requests())} "
          f"session={result.duration_s:.1f}s usage={result.cli.usage_by_model}")

    assert (result.ended_by, result.exit_code) == ("completed", 0), (result, logs[-3000:])
    assert result.cli.ok and result.cli.summary == "Fixed add() in src/calc.py.", result.cli
    assert rejections(logs) == []
    # only /v1/responses was ever called: no remote compaction (/v1/responses/compact), no models list
    assert "-> 404" not in logs
    reqs = stack.requests()
    assert len(reqs) == len(CODEX_TURNS)
    check_upstream_requests(reqs, "openai", attempt.token)
    bodies = [json.loads(r["body"]) for r in reqs]
    assert all(b["model"] == O_MODEL and b["store"] is False for b in bodies)
    assert all(b["max_output_tokens"] == 32_000 for b in bodies)   # the gateway's default bound
    assert "return a - b" in _openai_outputs(bodies[1])
    assert "CHECK-OK" in _openai_outputs(bodies[3])
    assert attempt.token not in logs and KEYS["openai"] not in logs

    check_metering(db, attempt, len(reqs),
                   [Usage(x["input_tokens"], x["output_tokens"], 500, 0) for x in CODEX_TURNS])
    assert [x[:2] for x in steps(db, attempt)] == [
        ("run", "cat src/calc.py"), ("edit", "src/calc.py"), ("run", CODEX_TURNS[2]["tool_calls"][0]["input"]["cmd"]),
        ("say", "Fixed add() in src/calc.py.")]

    gate = build_candidate(repo, t.base_commit, result.patch, t.allowed_paths, t.protected)
    assert gate.ok, (gate.reason, result.patch)
    assert {c.path: c.status for c in gate.changes} == {"src/calc.py": "M"}
    grade = grade_screen(sandbox, t, result.patch)
    assert grade.verdict == "pass", grade


# ---------------------------------------------------------------- 3. isolation


PROBE = r'''
import json, socket, sys, urllib.request, urllib.error
targets = json.loads(sys.argv[1])
out = {}
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=4).close()
        return "open"
    except Exception as e:
        return type(e).__name__
for name, (host, port) in targets.items():
    out[name] = tcp(host, port)
def http(url, data=None, headers=None):
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers or {}), timeout=6)
        return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return type(e).__name__
out["http_example"] = http("http://example.com/")
out["https_example"] = http("https://example.com/")
out["gateway_healthz"] = http("http://gateway:8787/healthz")
body = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}).encode()
out["gateway_bad_token"] = http("http://gateway:8787/anthropic/v1/messages", body,
                                {"x-api-key": "made-up-token", "content-type": "application/json",
                                 "anthropic-version": "2023-06-01"})
print(json.dumps(out))
'''


def test_agent_network_reaches_only_the_gateway(sandbox, agent_image, stack, db, rates, task):  # noqa: F811
    t, _ = task
    stack.script()
    attempt = lease_now(db, "anthropic", hold=100_000)
    stack.fake.reload()
    fake_ip = stack.fake.attrs["NetworkSettings"]["Networks"][BRIDGE]["IPAddress"]
    stack.gateway.reload()
    gateway_bridge_ip = stack.gateway.attrs["NetworkSettings"]["Networks"][BRIDGE]["IPAddress"]
    internal_gw = (stack.client.networks.get(INTERNAL).attrs["IPAM"]["Config"] or [{}])[0].get("Gateway")
    targets = {
        "example_com_443": ["example.com", 443],
        "one_one_443": ["1.1.1.1", 443],
        "one_one_53": ["1.1.1.1", 53],
        "postgres_host_docker_internal": ["host.docker.internal", 5435],
        "postgres_docker_desktop_host": ["192.168.65.254", 5435],
        "fake_by_name": [FAKE, 9999],
        "fake_by_ip": [fake_ip, 9999],
        "gateway_bridge_ip": [gateway_bridge_ip, 8787],
        "gateway_internal": ["gateway", 8787],
    }
    if internal_gw:
        targets["postgres_internal_bridge_gw"] = [internal_gw, 5435]
    script = f"python3 -c {shlex.quote(PROBE)} {shlex.quote(json.dumps(targets))}"
    run = AgentRun(argv=["sh", "-c", script], env={"HOME": "/home/runner"}, files={},
                   output_path="/work/cli-output.json")
    result = session(sandbox, agent_image, t, attempt, run, stack.internal, timeout_s=120)
    assert result.ended_by == "completed" and result.exit_code == 0, result
    out = json.loads(result.cli.summary)
    print(json.dumps(out, indent=1))
    assert out.pop("gateway_internal") == "open"
    assert out.pop("gateway_healthz") == 200
    assert out.pop("gateway_bad_token") == 401
    assert all(v != "open" and v not in (200, 301, 302, 401, 403, 404) for v in out.values()), out
    assert stack.requests() == []   # the 401 never reached upstream


# ---------------------------------------------------------------- 4. budget stop


BUDGET_TURNS = [
    # an expensive first call: 20k output tokens cost 300_000 micros, leaving less than the
    # second call's worst case (its 32k max_tokens alone are 480_000)
    {"tool_calls": [{"name": "Bash", "input": {"command": "echo step1 > src/step1.py", "description": "s"}}],
     "input_tokens": 1000, "output_tokens": 20_000},
    {"text": "never served"},
]
BUDGET_HOLD = 750_000


def test_budget_exhaustion_stops_claude_code(sandbox, agent_image, stack, db, rates, task):  # noqa: F811
    t, _ = task
    since = utcnow()
    stack.script(turns=BUDGET_TURNS)
    attempt = lease_now(db, "anthropic", hold=BUDGET_HOLD)
    run = build_run("claude", "api", "Fix the bug in src/calc.py.", A_MODEL, gateway_url="http://gateway:8787",
                    lease_token=attempt.token, owner_token=None, timeout_s=180, max_turns=10)
    result = session(sandbox, agent_image, t, attempt, run, stack.internal)
    logs = stack.logs(since)
    print(f"budget stop: ended_by={result.ended_by} exit={result.exit_code} "
          f"402s={logs.count(f'-> 402 attempt {attempt.attempt_id}')} "
          f"cli={result.cli}")

    reqs = stack.requests()
    assert len(reqs) == 1, len(reqs)   # the second call was refused before reaching upstream
    assert f"-> 402 attempt {attempt.attempt_id}" in logs
    assert logs.count(f"-> 402 attempt {attempt.attempt_id}") == 1   # Claude Code does not retry a 402
    assert result.ended_by == "completed"       # the CLI exited by itself (exit status 1)
    assert result.exit_code == 1 and not result.cli.ok
    assert "402" in result.cli.summary or "budget" in result.cli.summary.lower(), result.cli
    assert b"src/step1.py" in result.patch     # work done before the stop is still collected

    check_metering(db, attempt, 1, [Usage(1000, 20_000, 0, 0)])
    sums = ledger_sums(db, attempt.attempt_id)
    assert sums["hold"] == BUDGET_HOLD and sums["charge"] <= BUDGET_HOLD
    assert leases.renew(db, attempt.attempt_id, utcnow())   # the lease itself is still valid


COMPACTION_PROMPT = "CONTEXT CHECKPOINT COMPACTION"


def test_codex_compacts_through_responses_and_stops_on_budget(sandbox, agent_image, stack, db, rates, task):  # noqa: F811
    """Codex 0.179.0 with a custom provider compacts inline: a summarisation request through the
    same metered /v1/responses endpoint (never /v1/responses/compact). With a low auto-compact
    limit every reply (50k input tokens) triggers a compaction, and the stateless fake restarts
    its script after each one, so the session runs until the hold no longer covers a request."""
    t, _ = task
    since = utcnow()
    stack.script(turns=[{"tool_calls": [{"name": "exec_command", "input": {"cmd": "echo step"}}],
                         "input_tokens": 50_000, "output_tokens": 40}])
    attempt = lease_now(db, "openai", hold=1_000_000, agent="codex")
    run = build_run("codex", "api", "Do the steps.", O_MODEL, gateway_url="http://gateway:8787",
                    lease_token=attempt.token, owner_token=None, timeout_s=120, max_turns=10)
    key = "/home/runner/.codex/config.toml"
    cfg = "model_auto_compact_token_limit = 20000\n" + run.files[key].decode()
    run = AgentRun(run.argv, run.env, {**run.files, key: cfg.encode()}, run.output_path)
    result = session(sandbox, agent_image, t, attempt, run, stack.internal)
    logs = stack.logs(since)
    reqs = stack.requests()
    print(f"codex budget stop: ended_by={result.ended_by} exit={result.exit_code} requests={len(reqs)} "
          f"402s={logs.count(f'-> 402 attempt {attempt.attempt_id}')} cli={result.cli}")

    assert any(COMPACTION_PROMPT in r["body"] for r in reqs)   # compaction went through /v1/responses
    assert rejections(logs) == [] and "-> 404" not in logs
    check_upstream_requests(reqs, "openai", attempt.token)
    assert f"-> 402 attempt {attempt.attempt_id}" in logs
    # codex retries a 402 (5 retries with backoff, ~6 s) before giving up
    assert 1 <= logs.count(f"-> 402 attempt {attempt.attempt_id}") <= 6
    assert result.ended_by == "completed" and result.exit_code != 0 and not result.cli.ok
    assert "402" in result.cli.summary
    # the fake's script: the tool call (50k input) while the history has no tool output, after
    # that its default reply (100 in, 20 out); every forwarded call is metered exactly
    expected = [Usage(50_000, 40, 0, 0) if _openai_outputs(json.loads(r["body"])) == "" else Usage(100, 20, 0, 0)
                for r in reqs]
    check_metering(db, attempt, len(reqs), expected)
    assert sum(price(u, RATE) for u in expected) <= 1_000_000


@pytest.mark.parametrize("used, compacts", [(44_000, False), (46_000, True)])
def test_codex_compacts_before_a_local_models_context_is_full(sandbox, agent_image, stack, db, rates, task,  # noqa: F811
                                                              used, compacts):
    """model_auto_compact_token_limit is 45 056 for a window of 64k; codex by itself would wait for 58 982."""
    t, _ = task
    stack.script(turns=[{"tool_calls": [{"name": "exec_command", "input": {"cmd": "echo step"}}],
                         "input_tokens": used, "output_tokens": 40}, {"text": "done"}])
    # after each compaction the fake starts again, until the hold is spent
    attempt = lease_now(db, "openai", hold=1_000_000, agent="codex")
    run = build_run("codex", "api", "Do the steps.", O_MODEL, gateway_url="http://gateway:8787",
                    lease_token=attempt.token, owner_token=None, timeout_s=120, max_turns=10, context_window=65_536)
    result = session(sandbox, agent_image, t, attempt, run, stack.internal)
    reqs = stack.requests()
    print(f"codex at {used} tokens: requests={len(reqs)} cli={result.cli}")
    assert (COMPACTION_PROMPT in reqs[1]["body"]) is compacts
    assert result.cli.ok is not compacts and (compacts or len(reqs) == 2)
    settled(db, attempt.attempt_id)
