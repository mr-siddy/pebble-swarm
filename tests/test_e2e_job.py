"""Full end to end: `swarmd` as a subprocess, the real `swarm` CLI, real
Claude Code in the agent image through the gateway container to the fake provider, the real
grader, settlement, signed receipt and bundle. No real provider or credential is ever used.

The fake provider is scripted so Claude Code reads the seed task's buggy file and writes the
reference fix (tests/fixtures/seed_solutions/invoice-rounding.patch applied), so the job is
accepted; a cancel test and a never-fixes test cover the other outcomes.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from swarm import db as dbmod
from tests.swarmd_stack import (FAKE, MODEL, e2e_db, fake_stack, fix_turns, job_checks, seed_task,  # noqa: F401
                                swarmd)
from tests.test_agents import agent_image  # noqa: F401 - fixture

pytestmark = pytest.mark.docker

CAP = "3"           # USD: Claude Code reserves its max_tokens at worst case per request
TTL = "20m"


def _job_id(stdout: str) -> str:
    first = stdout.splitlines()[0].split()
    assert first[0] == "job", stdout
    return first[1]


def test_submit_wait_accepted_verify_and_replay(swarmd, fake_stack, tmp_path):  # noqa: F811
    task, path, fixed = seed_task(tmp_path)
    fake_stack.script(turns=fix_turns(path, fixed))
    swarmd.start()
    t0 = time.monotonic()
    r = swarmd.cli("submit", str(task), "--agent", "claude", "--auth", "api", "--cap", CAP, "--ttl", TTL,
                   "--wait", "--poll", "1")
    elapsed = time.monotonic() - t0
    print(f"submit --wait: exit {r.returncode} in {elapsed:.1f}s\n{r.stdout}\n{r.stderr}")
    job_id = _job_id(r.stdout)
    if r.returncode != 0:
        print(swarmd.dump(job_id))
    assert r.returncode == 0
    assert "outcome  accepted (pass)" in r.stdout

    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    assert facts["job"]["outcome"] == "accepted" and facts["frozen"] is not None
    assert len(facts["receipts"]) == 1
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    assert len(explores) == 1 and explores[0]["state"] == "succeeded"
    assert explores[0]["result"]["ended_by"] == "completed" and explores[0]["result"]["cli_ok"]
    # every request went through the gateway and was metered exactly; the bill equals the ledger
    reqs = fake_stack.requests()
    assert len(reqs) == 3 and all(json.loads(q["body"])["model"] == MODEL for q in reqs)
    with dbmod.connect(swarmd.database_url) as conn:
        usage = conn.execute("SELECT * FROM usage_events WHERE attempt_id = %s",
                             (explores[0]["id"],)).fetchall()
    assert len(usage) == 3 and not any(u["estimated"] or u["shadow"] for u in usage)
    charged = sum(int(u["cost_micros"]) for u in usage)
    assert charged > 0 and facts["totals"].charges == charged

    # swarm result -> bundle; swarm verify -> OK
    res = swarmd.cli("result", job_id)
    assert res.returncode == 0, res.stderr
    assert f"bundle   {facts['bundle']}" in res.stdout and "outcome  accepted" in res.stdout
    rj = json.loads(swarmd.cli("result", job_id, "--json").stdout)
    assert rj["outcome"] == "accepted" and rj["receipt"]["payload"]["verdict"] == "pass"
    v = swarmd.cli("verify", rj["bundle_path"])
    assert v.returncode == 0 and v.stdout.startswith("OK "), (v.stdout, v.stderr)
    payload = rj["receipt"]["payload"]
    assert payload["usage"]["real"]["charged_micros"] == charged
    assert (facts["bundle"] / "patch.diff").read_bytes()

    # replay.sh re-applies the patch to the base commit and runs build + visible tests
    rep = subprocess.run(["sh", str(facts["bundle"] / "replay.sh"), str(task)], capture_output=True,
                         text=True, timeout=300, env={**os.environ, "TMPDIR": str(tmp_path)})
    print(rep.stdout[-1500:], rep.stderr[-1500:])
    assert rep.returncode == 0, (rep.stdout[-3000:], rep.stderr[-3000:])
    assert "passed" in rep.stdout

    # a tampered bundle fails verification
    (facts["bundle"] / "patch.diff").write_bytes(b"tampered\n")
    assert swarmd.cli("verify", rj["bundle_path"]).returncode == 1


SLEEP_TURNS = [
    {"tool_calls": [{"name": "Bash", "input": {"command": "sleep 240", "description": "Wait",
                                                "timeout": 300000}}],
     "input_tokens": 800, "output_tokens": 30},
    {"text": "never reached"},
]


def test_cancel_while_the_session_runs(swarmd, fake_stack, tmp_path):  # noqa: F811
    task, _, _ = seed_task(tmp_path)
    fake_stack.script(turns=SLEEP_TURNS)
    swarmd.start()
    r = swarmd.cli("submit", str(task), "--agent", "claude", "--cap", CAP, "--ttl", TTL)
    assert r.returncode == 0, r.stderr
    job_id = _job_id(r.stdout)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:   # the session is running and has made its one request
        s = swarmd.status(job_id)
        if s["running_sessions"] and fake_stack.requests():
            break
        assert s["state"] == "open", s
        time.sleep(0.5)
    else:
        pytest.fail(f"session never started: {swarmd.status(job_id)}\n{swarmd.tail()}")
    c = swarmd.cli("cancel", job_id)
    assert c.returncode == 0 and "cancel requested" in c.stdout, (c.stdout, c.stderr)
    t0 = time.monotonic()
    s = swarmd.wait_closed(job_id, 120)
    print(f"cancelled -> closed in {time.monotonic() - t0:.1f}s")
    assert (s["outcome"], s["reason"]) == ("cancelled", "cancelled")
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    assert len(facts["receipts"]) == 1 and facts["frozen"] is None
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    assert len(explores) == 1 and explores[0]["state"] == "lost"
    bill = json.loads((facts["bundle"] / "bill.json").read_text())
    assert bill["totals"]["charged_micros"] == facts["totals"].charges > 0   # the one request is billed
    assert not (facts["bundle"] / "patch.diff").exists()
    assert swarmd.cli("verify", str(facts["bundle"])).returncode == 0
    res = swarmd.cli("result", job_id)
    assert "outcome  cancelled" in res.stdout
    assert swarmd.cli("cancel", job_id).returncode == 1   # already closed


def test_never_fixed_is_no_candidate(swarmd, fake_stack, tmp_path):  # noqa: F811
    task, _, _ = seed_task(tmp_path)
    fake_stack.script(turns=[{"text": "I could not find the bug.", "input_tokens": 500, "output_tokens": 15}])
    swarmd.start()
    r = swarmd.cli("submit", str(task), "--agent", "claude", "--cap", CAP, "--ttl", TTL, "--max-sessions", "2",
                   "--wait", "--poll", "1")
    print(r.stdout, r.stderr)
    assert r.returncode == 1, (r.stdout, r.stderr, swarmd.tail())
    job_id = _job_id(r.stdout)
    assert "outcome  no_candidate" in r.stdout
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    assert facts["job"]["outcome"] == "no_candidate" and facts["frozen"] is None
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    assert len(explores) == 2 and all(a["state"] == "succeeded" and not a["output_digest"] for a in explores)
    assert len(fake_stack.requests()) == 2
    assert len(facts["receipts"]) == 1
    assert swarmd.cli("verify", str(facts["bundle"])).returncode == 0


@pytest.mark.parametrize("strategy", ["independent_branches", "planning_team", "adaptive_swarm"])
def test_swarm_strategies_accepted(swarmd, fake_stack, tmp_path, strategy):  # noqa: F811
    """Real parallel Claude Code sessions of one job. Every session writes the fix and a plan."""
    task, path, fixed = seed_task(tmp_path)
    turns = fix_turns(path, fixed)
    turns.insert(2, {"tool_calls": [{"name": "Bash", "input": {
        "command": "echo THE-PLAN: round once at the end > /work/repo/HANDOFF.md", "description": "Write notes"}}],
        "input_tokens": 700, "output_tokens": 50})
    fake_stack.script(turns=turns)
    swarmd.start()
    r = swarmd.cli("submit", str(task), "--agent", "claude", "--strategy", strategy, "--cap", CAP, "--ttl", "1h",
                   "--wait", "--poll", "1")
    print(r.stdout, r.stderr)
    job_id = _job_id(r.stdout)
    assert r.returncode == 0, swarmd.dump(job_id)
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    assert facts["job"]["strategy"] == strategy
    assert facts["receipts"][0]["payload"]["strategy"] == strategy
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    first, second = explores[:2]                      # they overlapped: 2 started before 1 was graded
    with dbmod.connect(swarmd.database_url) as conn:
        roles = [x["role"] for x in conn.execute(
            "SELECT role FROM tasks WHERE job_id = %s AND kind = 'explore' ORDER BY created_at", (job_id,)).fetchall()]
    assert (second["created_at"] - first["created_at"]).total_seconds() < 3
    if strategy == "planning_team":
        assert roles == ["plan"] * 4 + ["work"]
        assert all(a["state"] == "succeeded" and not a["output_digest"] for a in explores[:4])
        assert swarmd.status(job_id)["best"]["role"] == "work"
    else:
        assert len(explores) >= 2 and set(roles) == {"work"}
    print(swarmd.cli("status", job_id).stdout)
    assert swarmd.cli("verify", str(facts["bundle"])).returncode == 0


def _codex_fix_turns(path: str, content: str) -> list[dict]:
    """Codex writes the reference fix with its shell tool (it knows no special tools of this model)."""
    cmd = f"cat > {path} <<'SWARM_EOF'\n{content}SWARM_EOF\n"
    return [{"tool_calls": [{"name": "exec_command", "input": {"cmd": cmd}}], "input_tokens": 900, "output_tokens": 400},
            {"text": "Fixed the rounding.", "input_tokens": 600, "output_tokens": 20}]


def test_newer_codex_model_with_an_api_key(swarmd, fake_stack, tmp_path):  # noqa: F811
    """gpt-6.2-sol gets its tools as `additional_tools` and runs commands by writing JavaScript for `exec`."""
    task, path, fixed = seed_task(tmp_path)
    cmd = _codex_fix_turns(path, fixed)[0]["tool_calls"][0]["input"]
    fake_stack.script(turns=[
        {"tool_calls": [{"name": "exec", "input": f"text(await tools.exec_command({json.dumps(cmd)}));"}],
         "input_tokens": 900, "output_tokens": 400},
        {"text": "Fixed the rounding.", "input_tokens": 600, "output_tokens": 20}])
    swarmd.start()
    r = swarmd.cli("submit", str(task), "--agent", "codex", "--model", "gpt-6.2-sol", "--cap", CAP, "--ttl", "1h",
                   "--wait", "--poll", "1")
    job_id = _job_id(r.stdout)
    assert r.returncode == 0, swarmd.dump(job_id)
    bodies = [json.loads(q["body"]) for q in fake_stack.requests()]
    assert {b["model"] for b in bodies} == {"gpt-6.2-sol"}
    (tools,) = [i for i in bodies[0]["input"] if i["type"] == "additional_tools"]
    assert {g["name"]: [t["name"] for t in g["tools"]] for g in tools["tools"]} == {"functions": ["exec", "wait"], "clock": ["sleep"]}
    assert job_checks(swarmd.database_url, job_id, swarmd.home)["job"]["outcome"] == "accepted"


def _connect_local_model(swarmd) -> None:
    r = swarmd.cli("connect", "endpoint", "--name", "local", "--base-url", f"http://{FAKE}:9999/v1",
                   "--model", "qwen3-coder", "--context", "65536")
    assert r.returncode == 0 and "connected local" in r.stdout, r.stdout + r.stderr


def test_local_model_through_real_codex(swarmd, fake_stack, tmp_path):  # noqa: F811
    """A keyless endpoint with a model Codex does not know: accepted, metered, and free."""
    task, path, fixed = seed_task(tmp_path)
    fake_stack.script(turns=_codex_fix_turns(path, fixed))
    swarmd.start()
    _connect_local_model(swarmd)
    r = swarmd.cli("submit", str(task), "--cap", CAP, "--ttl", "1h", "--wait", "--poll", "1")
    job_id = _job_id(r.stdout)
    assert r.returncode == 0, swarmd.dump(job_id)
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    assert [s["name"] for s in facts["receipts"][0]["payload"]["sources"]] == ["local"]
    reqs = fake_stack.requests()
    assert len(reqs) == 2 and all(json.loads(q["body"])["model"] == "qwen3-coder" for q in reqs)
    assert not any(k.lower() == "authorization" for q in reqs for k in dict(q["headers"]))
    with dbmod.connect(swarmd.database_url) as conn:
        usage = conn.execute("SELECT input_tokens, cost_micros, estimated FROM usage_events").fetchall()
    assert len(usage) == 2 and all(u["input_tokens"] > 0 and u["cost_micros"] == 0 and not u["estimated"] for u in usage)


def test_mixed_swarm_claude_and_local_model(swarmd, fake_stack, tmp_path):  # noqa: F811
    """Branches of one job on real Claude Code (API key) and real Codex (local model) at once."""
    task, path, fixed = seed_task(tmp_path)
    slow = {"command": "sleep 8", "cmd": "sleep 8", "description": "Wait"}     # both CLIs' shell argument
    fake_stack.script(turns=[{"tool_calls": [{"name": "Bash", "input": slow}], "input_tokens": 10, "output_tokens": 5},
                             {"text": "Nothing found.", "input_tokens": 10, "output_tokens": 5}])
    swarmd.start()
    assert swarmd.cli("connect", "claude", "--api").returncode == 0
    _connect_local_model(swarmd)
    r = swarmd.cli("submit", str(task), "--strategy", "independent_branches", "--max-sessions", "2",
                   "--cap", CAP, "--ttl", "1h", "--wait", "--poll", "1")
    job_id = _job_id(r.stdout)
    assert r.returncode == 1 and "no_candidate" in r.stdout, swarmd.dump(job_id)
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    assert facts["job"]["agent"] == "mixed" and facts["job"]["auth_mode"] == "api"
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    assert len(explores) == 2 and all(a["result"]["cli_ok"] for a in explores), swarmd.dump(job_id)
    assert abs((explores[1]["created_at"] - explores[0]["created_at"]).total_seconds()) < 3
    assert {json.loads(q["body"])["model"] for q in fake_stack.requests()} == {MODEL, "qwen3-coder"}
    out = swarmd.cli("status", job_id).stdout
    assert "claude-api" in out and "local" in out
    print(out)


def test_default_codex_model_with_an_api_key(swarmd, fake_stack, tmp_path):  # noqa: F811
    """The rate file's default model, with the real Codex, through swarmd and the gateway."""
    task, path, fixed = seed_task(tmp_path)
    fake_stack.script(turns=_codex_fix_turns(path, fixed))
    swarmd.start()
    r = swarmd.cli("submit", str(task), "--agent", "codex", "--cap", CAP, "--ttl", "1h", "--wait", "--poll", "1")
    job_id = _job_id(r.stdout)
    assert r.returncode == 0, swarmd.dump(job_id)
    assert {json.loads(q["body"])["model"] for q in fake_stack.requests()} == {"gpt-5.5"}
    assert job_checks(swarmd.database_url, job_id, swarmd.home)["job"]["outcome"] == "accepted"
