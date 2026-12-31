"""swarm.runner with a real Grader and DockerSandbox; the session is faked (it returns a real
fixing patch). The real agent session path is package X's end-to-end test."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from swarm import ledger, receipts, store
from swarm.agents import CliResult
from swarm.grader import Grader
from swarm.jobs import JobSpec, create_job
from swarm.objects import ObjectStore
from swarm.runner import Runner, RunnerConfig
from swarm.session import SessionResult
from tests.conftest import TEST_DATABASE_URL
from tests.task_factory import CALC_FIXED, bugfix_task, diff_for

pytestmark = pytest.mark.docker


def test_real_grader_accepts_a_real_fix(db, sandbox, task_image, tmp_path):
    task, repo = bugfix_task(tmp_path, task_image)
    fix = diff_for(repo, {"src/calc.py": CALC_FIXED})
    home = tmp_path / "home"
    home.mkdir()
    now = datetime.now(timezone.utc)
    spec = JobSpec(tenant="local", task_digest=task.digest, agent="claude", auth_mode="api",
                   rate_card_version="v1", cap_micros=5_000_000, grading_reserve_micros=1_000_000,
                   deadline=now + timedelta(hours=2), idempotency_key=uuid4().hex, task_path=str(task.root),
                   model="m1", settings={"max_sessions": 2, "session_timeout_s": 600})
    job = create_job(db, spec, now)[0]
    calls = []

    def session_fn(sb, db_url, spec, clock=None, *, image=None, **kw):
        calls.append(spec)
        return SessionResult(fix, "fixed add()", CliResult(True, {}, "done"), 0, "completed", 1.0)

    cfg = RunnerConfig(database_url=TEST_DATABASE_URL, home=home, gateway_url="http://gateway:8080",
                       network="swarm-internal-test", poll_s=0.01)
    runner = Runner(cfg, sandbox, Grader(sandbox), ObjectStore(home / "objects"),
                    receipts.load_or_create_key(home), session_fn=session_fn)
    try:
        end = time.monotonic() + 60         # real containers: seconds when idle, longer on a busy machine
        while time.monotonic() < end:
            if store.job_row(db, job)["state"] == "closed":
                break
            if not runner.step():
                runner._wake.wait(0.05)
                runner._wake.clear()
    finally:
        runner.close()
    row = store.job_row(db, job)
    assert runner.errors == []
    assert (row["state"], row["outcome"]) == ("closed", "accepted"), row
    assert len(calls) == 1
    rec = store.baseline(db, job)
    assert rec.ok and rec.visible_tests == 1 and rec.check_seconds > 0
    assert ledger.check_invariants(db, job, settled=True) == []
    bundle = home / "results" / str(job)
    pk = receipts.public_key_b64(receipts.load_or_create_key(home))
    assert receipts.verify_bundle(bundle, public_key=pk) == []
    payload = json.loads((bundle / "receipt.json").read_text())["payload"]
    assert payload["verdict"] == "pass" and payload["private"]["hidden"]["executed"] == 1
    assert payload["task"]["image_digest"] == sandbox.image_id(task_image)
    assert (bundle / "patch.diff").read_bytes() == fix
