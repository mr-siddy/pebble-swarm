"""Crash matrix (spec §10.3): swarmd is killed (`os._exit(137)`, like SIGKILL:
no cleanup) right after each fault point of the job runner, then restarted without the fault.

Each case runs the e2e job (seed task invoice-rounding; Claude Code scripted through the gateway
to the fake provider to write the reference fix) in a real `swarmd` subprocess. After the restart
the job must close with exactly one terminal outcome, at most one receipt, charges within the cap,
no open hold, every gateway reservation settled, no fenced attempt's output counted, final
evidence only on the frozen digest, and a bundle that verifies (`swarmd_stack.job_checks`).

Expected outcome: `accepted` at every point. Before the explore session's output is recorded
(reserve, dispatch_commit, container_start, mid_session, artifacts: the session thread wrote the
patch/handoff objects and job_artifacts but not finish_session) the restart fences the
interrupted attempt (if any) and the strategy runs a fresh session from the base; after it
(screen, freeze)
the job continues from the database; a crash after the final grade but before its result is
stored (grade) loses that grade attempt, so recovery re-holds the reserve (`grading_reserve:2`)
and grades again; rehold is reached only after a lost grade attempt, so that case first crashes
at grade, then (second run) right after the reserve is re-held, then recovers: the re-hold is
idempotent and the job is graded once more; sign / settle re-run settlement idempotently;
notify happens after close.
A second crash during grading would give `inconclusive` (grader_unavailable) by design; that
case is covered by tests/test_runner.py, not here.

Reservations orphaned by the kill (a request in flight when the gateway container is replaced)
are charged at worst case once older than SWARM_STALE_AFTER_S (5 s here, 660 s by default).
"""
from __future__ import annotations

import time
from uuid import uuid4

import httpx
import pytest

from swarm import db as dbmod
from swarm import faults
from tests.swarmd_stack import GATEWAY as GATEWAY_NAME
from tests.swarmd_stack import e2e_db, fake_stack, fix_turns, job_checks, seed_task, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import CHECKS, FIRST, Swarm, checked, work

pytestmark = [pytest.mark.docker, pytest.mark.slow]

CAP_USD = "3"
DEATH_TIMEOUT_S = 300
CLOSE_TIMEOUT_S = 300

# explore attempts after recovery: (lost, succeeded)
EXPLORES = {"reserve": (0, 1), "dispatch_commit": (1, 1), "container_start": (1, 1), "mid_session": (1, 1),
            "artifacts": (1, 1)}
GRADES = {"grade": ("lost", "succeeded"), "rehold": ("lost", "succeeded")}
PRE_FAULT = {"rehold": "grade"}   # rehold needs a lost grade attempt: crash at grade first


def _wait_for_death(d, job_id: str) -> bool:
    """True once swarmd has exited; False if the job closed and swarmd kept running."""
    deadline = time.monotonic() + DEATH_TIMEOUT_S
    closed_since = None
    while time.monotonic() < deadline:
        if not d.alive():
            return True
        try:
            if d.status(job_id)["state"] == "closed":
                closed_since = closed_since or time.monotonic()
                if time.monotonic() - closed_since > 10:
                    return False
        except httpx.HTTPError:
            pass   # dying
        time.sleep(0.2)
    raise AssertionError(f"swarmd neither died nor closed the job in {DEATH_TIMEOUT_S}s:\n{d.dump(job_id)}")


@pytest.mark.parametrize("point", faults.POINTS)
def test_crash_after(point, swarmd, fake_stack, tmp_path):  # noqa: F811
    task, path, fixed = seed_task(tmp_path)
    fake_stack.script(turns=fix_turns(path, fixed))
    t0 = time.monotonic()
    first = PRE_FAULT.get(point, point)
    swarmd.start(SWARM_FAULT=f"after:{first}")
    job_id = swarmd.submit(task, cap_usd=CAP_USD, ttl="20m", idempotency_key=f"crash-{point}-{uuid4().hex[:6]}")
    if first != point:
        assert _wait_for_death(swarmd, job_id), f"fault point {first} was never reached:\n{swarmd.dump(job_id)}"
        assert swarmd.proc.returncode == faults.EXIT_CODE, swarmd.tail()
        swarmd.start(may_die=True, SWARM_FAULT=f"after:{point}")   # recovery may reach it at once
    died = _wait_for_death(swarmd, job_id)
    assert died, f"fault point {point} was never reached:\n{swarmd.dump(job_id)}"
    assert swarmd.proc.returncode == faults.EXIT_CODE, swarmd.tail()
    with dbmod.connect(swarmd.database_url) as conn:
        state_at_crash = conn.execute("SELECT state FROM jobs WHERE id = %s", (job_id,)).fetchone()["state"]
    t_crash = time.monotonic() - t0

    swarmd.start()   # no fault: recover and finish
    s = swarmd.wait_closed(job_id, CLOSE_TIMEOUT_S)
    t_total = time.monotonic() - t0
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    grades = [a for a in facts["attempts"] if a["kind"] == "grade"]
    print(f"\n{point}: died in state {state_at_crash} after {t_crash:.1f}s; closed {s['outcome']} "
          f"({s['reason']}) after {t_total:.1f}s; explores {[a['state'] for a in explores]}, "
          f"grades {[a['state'] for a in grades]}, charged {facts['totals'].charges} micros")

    assert (s["outcome"], s["reason"]) == ("accepted", "pass"), swarmd.dump(job_id)
    assert len(facts["receipts"]) == 1
    lost, ok = EXPLORES.get(point, (0, 1))
    assert sorted(a["state"] for a in explores) == ["lost"] * lost + ["succeeded"] * ok, explores
    assert [a["state"] for a in grades] == list(GRADES.get(point, ("succeeded",))), grades
    if point in ("grade", "rehold"):
        with dbmod.connect(swarmd.database_url) as conn:
            refs = {r["ref"] for r in conn.execute(
                "SELECT ref FROM ledger WHERE job_id = %s AND attempt_id IS NULL AND entry_type = 'hold'",
                (job_id,)).fetchall()}
        assert "grading_reserve:2" in refs, refs
    if point == "notify":
        assert state_at_crash == "closed"


SLEEP_TURNS = [
    {"tool_calls": [{"name": "Bash", "input": {"command": "sleep 240", "description": "Wait",
                                                "timeout": 300000}}],
     "input_tokens": 800, "output_tokens": 30},
    {"text": "never reached"},
]


def test_sigkill_while_an_agent_container_runs(swarmd, fake_stack, tmp_path, sandbox):  # noqa: F811
    """Not a named fault point: SIGKILL swarmd while a live agent container is mid-session (it has
    made a metered request and is running a tool). The container outlives swarmd; the restart
    fences its attempt (its lease token stops working), removes the container, bills the request
    it made, and a fresh session (now scripted to fix the bug) gets the job accepted."""
    from swarm.runner import agent_container

    task, path, fixed = seed_task(tmp_path)
    fake_stack.script(turns=SLEEP_TURNS)
    swarmd.start()
    job_id = swarmd.submit(task, cap_usd=CAP_USD, ttl="20m")
    deadline = time.monotonic() + 240
    while not (swarmd.status(job_id)["running_sessions"] and fake_stack.requests()):
        assert time.monotonic() < deadline, swarmd.dump(job_id)
        time.sleep(0.3)
    with dbmod.connect(swarmd.database_url) as conn:
        (first,) = [r["id"] for r in conn.execute(
            "SELECT id FROM attempts WHERE job_id = %s AND state = 'running'", (job_id,)).fetchall()]
    swarmd.proc.kill()
    swarmd.proc.wait(30)
    assert sandbox.client.containers.list(filters={"name": agent_container(first)})   # still running

    fake_stack.script(turns=fix_turns(path, fixed))
    swarmd.start()
    s = swarmd.wait_closed(job_id, CLOSE_TIMEOUT_S)
    assert (s["outcome"], s["reason"]) == ("accepted", "pass"), swarmd.dump(job_id)
    facts = job_checks(swarmd.database_url, job_id, swarmd.home)
    explores = [a for a in facts["attempts"] if a["kind"] == "explore"]
    assert [a["state"] for a in explores] == ["lost", "succeeded"] and explores[0]["id"] == first
    assert not sandbox.client.containers.list(all=True, filters={"name": agent_container(first)})
    with dbmod.connect(swarmd.database_url) as conn:
        n = conn.execute("SELECT count(*) AS n FROM usage_events WHERE attempt_id = %s", (first,)).fetchone()["n"]
    assert n == 1   # the one request the killed session made is billed


@pytest.mark.parametrize("point", (*faults.ROUND_POINTS, "while the checker works"))
def test_crash_while_a_round_is_put_together_or_checked(point, swarmd, fake_stack, tmp_path):  # noqa: F811
    """Two parts, put together by code, then a checker: killed in the middle, it ends like one that was not. Whatever was
    lost is done once more, and nothing of it is there twice."""
    (folder := tmp_path / "shop").mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    s.routes("Make a shop", "Two do it.", **work(("new", "The front"), ("new", "The back")))
    for name in ("front", "back"):
        s.does(FIRST + f"The {name}", f"echo {name} > {name}.py", says="Done.")
    s.does(CHECKS, *(["sleep 240"] if point not in faults.ROUND_POINTS else []), says=checked("It has no index page."))
    if point in faults.ROUND_POINTS:
        swarmd.proc.kill()
        swarmd.proc.wait(30)
        swarmd.start(SWARM_FAULT=f"after:{point}")
        job_id = s.say("Make a shop")["job_id"]
        assert _wait_for_death(swarmd, job_id), f"fault point {point} was never reached:\n{swarmd.dump(job_id)}"
        assert swarmd.proc.returncode == faults.EXIT_CODE, swarmd.tail()
    else:
        job_id = s.say("Make a shop")["job_id"]
        s.until(lambda: any(CHECKS in q["body"] for q in fake_stack.requests()), 240)
        swarmd.proc.kill()
        swarmd.proc.wait(30)
        s.does(CHECKS, says=checked("It has no index page."))
        fake_stack.script(cases=s.cases)
    swarmd.start()
    d = s.end(job_id)
    assert (s.file(d, "front.py"), s.file(d, "back.py")) == ("front\n", "back\n") and d["card"]["risks"] == ["It has no index page."]
    states = {role: [a["state"] for a in d["attempts"] if a.get("role") == role and a["kind"] in ("explore", "merge")] for role in ("work", "merge", "check")}
    again = {"merge": "merge", "while the checker works": "check"}.get(point)
    assert states == {"work": ["succeeded"] * 2, **{r: ["lost"] * (r == again) + ["succeeded"] for r in ("merge", "check")}}


def _running_session(swarmd, fake_stack, tmp_path):  # noqa: F811
    task, _path, _fixed = seed_task(tmp_path)
    fake_stack.script(turns=SLEEP_TURNS)
    swarmd.start()
    job_id = swarmd.submit(task, cap_usd=CAP_USD, ttl="20m")
    deadline = time.monotonic() + 240
    while not (swarmd.status(job_id)["running_sessions"] and fake_stack.requests()):
        assert time.monotonic() < deadline, swarmd.dump(job_id)
        time.sleep(0.3)
    with dbmod.connect(swarmd.database_url) as conn:
        (attempt,) = [r["id"] for r in conn.execute(
            "SELECT id FROM attempts WHERE job_id = %s AND state = 'running'", (job_id,)).fetchall()]
    return job_id, attempt


def test_sigterm_while_an_agent_container_runs(swarmd, fake_stack, tmp_path, sandbox):  # noqa: F811
    """I6: SIGTERM mid-session: swarmd exits 0 promptly (no waiting for the 240 s tool call), its
    agent container and its gateway are gone; the restart fences the attempt."""
    import signal

    from swarm.runner import agent_container

    job_id, attempt = _running_session(swarmd, fake_stack, tmp_path)
    assert sandbox.client.containers.list(filters={"name": agent_container(attempt)})
    t0 = time.monotonic()
    swarmd.proc.send_signal(signal.SIGTERM)
    code = swarmd.proc.wait(60)
    elapsed = time.monotonic() - t0
    assert code == 0 and elapsed < 30, (code, elapsed, swarmd.tail())
    assert not sandbox.client.containers.list(all=True, filters={"name": agent_container(attempt)})
    assert not sandbox.client.containers.list(all=True, filters={"name": GATEWAY_NAME})
    swarmd.start()
    swarmd.cli("cancel", job_id)
    swarmd.wait_closed(job_id, CLOSE_TIMEOUT_S)
    with dbmod.connect(swarmd.database_url) as conn:
        state = conn.execute("SELECT state FROM attempts WHERE id = %s", (attempt,)).fetchone()["state"]
    assert state == "lost"


def test_local_api_needs_the_token_and_a_loopback_host(swarmd):  # noqa: F811
    """I4 against a real swarmd: the token file is private; requests without it, or with a
    rebound Host, are refused; the CLI (SWARM_HOME) gets through."""
    import stat

    swarmd.start()
    token = swarmd.home / "api-token"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600 and stat.S_IMODE(swarmd.home.stat().st_mode) == 0o700
    some = "00000000-0000-0000-0000-000000000000"
    assert httpx.get(f"{swarmd.api}/jobs/{some}", timeout=10).status_code == 401
    assert httpx.get(f"{swarmd.api}/healthz", headers={"Host": "evil.example:80"}, timeout=10).status_code == 421
    assert httpx.get(f"{swarmd.api}/jobs/{some}", headers=swarmd.headers, timeout=10).status_code == 404
    r = swarmd.cli("status", some)
    assert r.returncode == 1 and "unknown job" in r.stderr, r.stderr


def test_second_swarmd_on_the_same_database_exits_3(swarmd, tmp_path):  # noqa: F811
    """I3: a second swarmd (same database and home, another port) exits 3 with a clear message
    and leaves the first one's gateway alone."""
    import subprocess
    import sys

    from tests.swarmd_stack import ROOT, free_port

    swarmd.start()
    gw_before = sandbox_gateway_id()
    env = swarmd.env(SWARM_API_PORT=str(free_port()))
    second = subprocess.run([sys.executable, "-m", "swarm.daemon"], cwd=ROOT, env=env, capture_output=True,
                            text=True, timeout=60)
    assert second.returncode == 3, second.stdout + second.stderr
    assert "another swarmd is running" in second.stdout + second.stderr
    assert swarmd.alive() and sandbox_gateway_id() == gw_before


def sandbox_gateway_id() -> str:
    import docker

    client = docker.from_env()
    try:
        return client.containers.get(GATEWAY_NAME).id
    finally:
        client.close()
