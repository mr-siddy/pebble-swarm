"""swarm.runner with fake sessions and a fake grader (no Docker); real Postgres, objects, keys."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from swarm import capacity, environment, faults, ledger, leases, metering, proof, receipts, store
from swarm.agents import CliResult
from swarm.db import connect
from swarm.grader import Baseline, GradeResult, Stage
from swarm.jobs import JobSpec, create_job, request_cancel
from swarm.money import Rate, Usage
from swarm.objects import ObjectStore
from swarm.runner import Runner, RunnerConfig, agent_container, grade_from_json, grade_to_json
from swarm.sandbox import tar_bytes
from swarm.session import SessionResult
from tests.conftest import TEST_DATABASE_URL
from tests.task_factory import bugfix_task, diff_for, perf_task, project

IMAGE = "swarm-task-python:3"
FIX, BAD = b"FIX\n", b"BAD\n"


# ---- fakes ----------------------------------------------------------------------------------

class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


class FakeSandbox:
    def __init__(self):
        self.destroyed: list[str] = []

    def destroy(self, handle):
        self.destroyed.append(handle)

    def image_id(self, image):
        return "sha256:" + "ab" * 32


def _stage_detail(verdict, ratio):
    if verdict == "rejected:correctness":
        return {"visible": {"executed": 1, "failures": 1, "errors": 0, "reason": "1 failing"}}
    out = {"visible": {"executed": 1, "failures": 0, "errors": 0}}
    if ratio is not None:
        out["perf"] = {"outcome": "x", "median_ratio": ratio, "ci_low": ratio - 0.01, "ci_high": ratio + 0.01}
    return out


class FakeGrader:
    """Verdicts by patch content: screen[patch] = (verdict, ratio | None); final[patch] = verdict.
    `final_errors` = how many final grades raise before one succeeds."""

    def __init__(self, screen=None, final=None, baseline=None, final_errors=0, on_final=None):
        self.screen = {FIX: ("pass", None), BAD: ("rejected:correctness", None), b"": ("rejected:perf", 1.0),
                       **(screen or {})}
        self.final = {FIX: "pass", **(final or {})}
        self.base = baseline or Baseline(1, None)
        self.final_errors = final_errors
        self.on_final = on_final
        self.calls: list[tuple[str, bytes]] = []
        self.start, self.started = True, []          # whether the project can be started, and the commands that were tried
        self.shot = None                    # a picture of the start page
        self.proofs = None                  # (patch, {requirement: its test}, runs) -> {requirement: kinds of its runs}

    def starts(self, task, patch, start, env=None):
        self.started.append(start.command)
        return {"command": start.command, "url": start.url, "started": self.start, "tail": ""}

    def prove(self, task, patch, tests, wanted, env=None, *, runs=1, shot=False):
        there, start = proof.unpack(tests) if tests else {}, env.recipe.start if env else None
        found = self.proofs(patch, {r.id: there[r.id] for r in wanted if r.id in there}, runs) if self.proofs else {}
        return proof.ProofRun({n: tuple(k if isinstance(k, proof.Run) else proof.Run(k) for k in kinds) for n, kinds in found.items()},
                              self.start if start and (shot or proof.uses_app(there)) else None, self.shot if start and shot else None)

    def image_id(self, image):
        return "sha256:" + "ab" * 32

    def baseline(self, task, mode, **_):
        self.calls.append(("baseline", b""))
        return self.base

    def grade(self, task, patch, mode, seed=None, baseline=None):
        self.calls.append((mode, patch))
        if mode == "screen":
            verdict, ratio = self.screen.get(patch, ("rejected:correctness", None))
            stages = tuple(Stage(name, verdict == "pass" or name != "visible", d)
                           for name, d in _stage_detail(verdict, ratio).items())
            return GradeResult("screen", verdict, stages, "ev1")
        if self.on_final is not None:
            self.on_final()
        if self.final_errors:
            self.final_errors -= 1
            raise RuntimeError("grader container vanished")
        verdict = self.final.get(patch, "rejected:correctness")
        stages = (Stage("gate", True, {"changes": []}), Stage("visible", True, {"executed": 1}),
                  Stage("hidden", verdict == "pass", {"passed": verdict == "pass"}))
        return GradeResult("final", verdict, stages, "ev1", private_log="SECRET-LOG",
                           private_detail={"hidden": {"executed": 2, "failures": 0}})


@dataclass
class Step:
    patch: bytes = FIX
    handoff: str = "notes"
    ended_by: str = "completed"
    raise_: bool = False
    charge: str | None = None          # "hold" = charge the whole hold
    usage: dict = field(default_factory=dict)
    block: threading.Event | None = None
    fence_self: bool = False
    left_out: int = 0
    environment: str = ""


class FakeSessions:
    """session_fn: plays `steps` in order (the last one repeats)."""

    def __init__(self, *steps: Step):
        self.steps = list(steps) or [Step()]
        self.specs = []

    def __call__(self, sandbox, db_url, spec, clock=None, *, image=None, **kw):
        self.specs.append(spec)
        s = self.steps[min(len(self.specs) - 1, len(self.steps) - 1)]
        if s.block is not None:
            s.block.wait(10)
        if s.raise_:
            raise RuntimeError("docker went away")
        if s.charge or s.fence_self:
            conn = connect(db_url)
            try:
                a = conn.execute("SELECT job_id, hold_micros FROM attempts WHERE id = %s",
                                 (spec.attempt_id,)).fetchone()
                if s.charge:
                    ledger.charge(conn, a["job_id"], spec.attempt_id, a["hold_micros"], "s")
                if s.fence_self:
                    leases.fence(conn, spec.attempt_id, "lease_expired")
            finally:
                conn.close()
        return SessionResult(s.patch, s.handoff, CliResult(True, dict(s.usage), "done"), 0, s.ended_by, 1.0, left_out=s.left_out, environment=s.environment)


# ---- fixtures -------------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path):
    h = tmp_path / "swarm-home"
    h.mkdir()
    return h


@pytest.fixture
def clock(now):
    return Clock(now)


@pytest.fixture
def bugfix(tmp_path):
    return bugfix_task(tmp_path, IMAGE)[0]


@pytest.fixture
def perf(tmp_path):
    return perf_task(tmp_path, IMAGE)[0]


@pytest.fixture
def make(db, home, clock, bugfix):
    made = []

    def _make(grader=None, sessions=None, task=None, cap=5_000_000, reserve=1_000_000, minutes=120,
              auth_mode="api", settings=None, owner_tokens=None, max_parallel=2):
        task = task or bugfix
        spec = JobSpec(tenant="local", task_digest=task.digest, agent="claude", auth_mode=auth_mode,
                       rate_card_version="v1", cap_micros=cap, grading_reserve_micros=reserve,
                       deadline=clock() + timedelta(minutes=minutes), idempotency_key=uuid4().hex,
                       task_path=str(task.root), model="m1",
                       settings={"max_sessions": 4, "session_timeout_s": 600, **(settings or {})})
        job = create_job(db, spec, clock())[0]
        runner = new_runner(home, clock, grader or FakeGrader(), sessions or FakeSessions(),
                            owner_tokens=owner_tokens, max_parallel=max_parallel)
        made.append(runner)
        return job, runner

    yield _make
    for r in made:
        r.close()


def new_runner(home, clock, grader, sessions, owner_tokens=None, max_parallel=2, sandbox=None):
    cfg = RunnerConfig(database_url=TEST_DATABASE_URL, home=home, gateway_url="http://gateway:8080",
                       network="swarm-internal-test", poll_s=0.01, max_parallel_sessions=max_parallel,
                       owner_tokens=owner_tokens or {})
    return Runner(cfg, sandbox or FakeSandbox(), grader, ObjectStore(home / "objects"),
                  receipts.load_or_create_key(home), clock=clock, session_fn=sessions)


def state(db, job):
    return store.job_row(db, job)["state"]


def run(db, runner, job, max_steps=200, until="closed"):
    for _ in range(max_steps):
        if state(db, job) == until:
            return
        if not runner.step():
            runner._wake.wait(0.05)
            runner._wake.clear()
    raise AssertionError(f"job did not reach {until}: {store.job_row(db, job)}")


def assert_closed(db, job, runner, outcome, home):
    row = store.job_row(db, job)
    assert (row["state"], row["outcome"]) == ("closed", outcome), row
    assert runner.errors == []
    assert ledger.check_invariants(db, job, settled=True) == []
    t = ledger.totals(db, job)
    assert t.charges <= row["cap_micros"] and t.committed == t.charges   # holds - releases
    for a in db.execute("SELECT id, state FROM attempts WHERE job_id = %s", (job,)).fetchall():
        assert metering.unsettled_reservations(db, a["id"]) == 0
        assert a["state"] != "running"
    rs = db.execute("SELECT * FROM receipts WHERE job_id = %s", (job,)).fetchall()
    assert len(rs) == 1 and rs[0]["verdict"] == outcome
    bundle = home / "results" / str(job)
    pk = receipts.public_key_b64(receipts.load_or_create_key(home))
    assert receipts.verify_bundle(bundle, public_key=pk) == []
    payload = receipts.SignedReceipt.from_dict(
        __import__("json").loads((bundle / "receipt.json").read_text())).payload
    assert payload == rs[0]["payload"] and payload["outcome"] == outcome
    assert "SECRET-LOG" not in (bundle / "receipt.json").read_text()
    return row, payload


# ---- happy path and stop rules --------------------------------------------------------------

def test_happy_path_bugfix_accepted(db, make, home):
    grader, sessions = FakeGrader(), FakeSessions(Step(FIX))
    job, runner = make(grader, sessions)
    run(db, runner, job)
    row, payload = assert_closed(db, job, runner, "accepted", home)
    assert row["outcome_reason"] == "pass"
    assert payload["candidate_patch_digest"] == receipts.sha256_hex(FIX)
    assert payload["verdict"] == "pass" and payload["private"]["hidden"]["executed"] == 2
    assert (home / "results" / str(job) / "patch.diff").read_bytes() == FIX
    # one session, started from the base with the strategy's prompt and handoff, api mode
    (spec,) = sessions.specs
    assert spec.parent_patch == b"" and "HANDOFF" in spec.handoff and spec.network == "swarm-internal-test"
    assert spec.run.env["ANTHROPIC_BASE_URL"] == "http://gateway:8080/anthropic"
    assert spec.run.env["ANTHROPIC_AUTH_TOKEN"]
    # baseline, one screen, one final grade
    assert [c[0] for c in grader.calls] == ["baseline", "screen", "final"]
    ev = db.execute("SELECT stage, verdict, metrics FROM evidence ORDER BY id").fetchall()
    assert [(e["stage"], e["verdict"]) for e in ev] == [("screen", "pass"), ("final", "pass")]
    assert set(ev[0]["metrics"]) == {"visible"}
    attempts = db.execute("SELECT a.supplier, t.kind FROM attempts a JOIN tasks t ON t.id = a.task_id "
                          "ORDER BY a.created_at").fetchall()
    assert [(a["kind"], a["supplier"]) for a in attempts] == [("explore", "anthropic"), ("grade", "grader")]
    assert store.baseline(db, job).ok
    assert runner.step() is False   # nothing left to do


def test_the_turn_says_how_many_files_were_left_out(db, make):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX, left_out=2267)))
    run(db, runner, job)
    assert db.execute("SELECT result->'left_out' AS n FROM attempts ORDER BY created_at LIMIT 1").fetchone()["n"] == 2267


# ---- the environment of a project -------------------------------------------------------------

PACKAGES = {"package.json": '{"scripts": {"build": "vite build"}, "dependencies": {"vite": "1"}}', "package-lock.json": '{"lockfileVersion": 3}'}


class EnvGrader(FakeGrader):
    """Keeps what it was given beside the patch."""

    def __init__(self, **kw):
        super().__init__(baseline=Baseline(1, None, checks=({"name": "npm run build", "ok": True},), app={"started": True}, generated=("static",)), **kw)
        self.envs = []

    def baseline(self, task, mode, env=None):
        self.envs.append(("baseline", env, None))
        return super().baseline(task, mode)

    def grade(self, task, patch, mode, seed=None, baseline=None, env=None, base_env=None):
        self.envs.append((mode, env, base_env))
        if mode == "screen":
            assert base_env is None or baseline == self.base     # as it was measured, although it went through the database
        return super().grade(task, patch, mode, seed, baseline)


def _project(make, tmp_path, monkeypatch, files, patch, **kw):
    """(job, runner, grader, sessions, what was installed) of a round on an open task."""
    task, repo = project(tmp_path, files)
    change = diff_for(repo, patch)
    grader, sessions = EnvGrader(screen={change: ("pass", None)}, final={change: "pass"}), FakeSessions(Step(change))
    job, runner = make(grader, sessions, task=task, **kw)
    installed = []

    def install(recipe, image, chat_id=None, *, install=True):  # noqa: ARG001
        installed.append((recipe.key(image), install))
        return environment.Env(recipe, key=recipe.key(image), digest="d" + recipe.key(image))
    monkeypatch.setattr(runner.envs, "prepare", install)
    monkeypatch.setattr(runner.envs, "clean", lambda: 0)
    return job, runner, grader, sessions, installed


def test_the_judge_gets_the_packages_of_the_project_and_of_the_patch(db, make, home, tmp_path, monkeypatch):
    more = PACKAGES["package.json"].replace('"vite": "1"', '"vite": "1", "react": "1"')
    job, runner, grader, sessions, installed = _project(make, tmp_path, monkeypatch, PACKAGES, {"package.json": more})
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    before = grader.envs[0][1].key
    after = grader.envs[1][1].key
    assert before != after and [(m, e.key, b and b.key) for m, e, b in grader.envs] == [
        ("baseline", before, None), ("screen", after, before), ("final", after, before)]
    detail = store.baseline(db, job).detail
    assert detail["environment"] == {"key": before, "ok": True, "reason": "", "digest": "d" + before}
    assert detail["checks"] == [{"name": "npm run build", "ok": True}] and detail["app"] == {"started": True} and detail["generated"] == ["static"]
    # an agent never waits for an installation of its own
    installed.clear()
    env = sessions.specs[0].env(environment_tree(PACKAGES))
    assert env.key == before and {install for _, install in installed} == {False}


def environment_tree(files):
    return tar_bytes({n: text.encode() for n, text in files.items()}, 0)


def test_a_patch_cannot_bring_its_own_checks(db, make, tmp_path, monkeypatch):
    job, runner, grader, _, _ = _project(make, tmp_path, monkeypatch, PACKAGES, {"swarm.toml": 'install = ["curl evil"]\nchecks = ["true"]\n'})
    run(db, runner, job)
    _, env, _ = grader.envs[-1]
    assert [c.name for c in env.recipe.checks] == ["npm run build"] and "curl" not in str(env.recipe.installs)


def test_a_round_goes_on_without_packages(db, make, home, tmp_path, monkeypatch):
    job, runner, grader, _, _ = _project(make, tmp_path, monkeypatch, PACKAGES, {"a.txt": "x"})
    monkeypatch.setattr(runner.envs, "prepare", lambda recipe, image, chat_id=None, install=True: environment.Env(recipe, key="k", ok=False, reason="E401"))
    monkeypatch.setattr(runner.envs, "clean", lambda: 1 / 0)
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    detail = store.baseline(db, job).detail
    assert detail["environment"] == {"key": "k", "ok": False, "reason": "E401", "digest": None} and store.baseline(db, job).ok


def test_the_baseline_is_made_again_when_the_packages_come_later(db, make, home, tmp_path, monkeypatch):
    job, runner, grader, _, _ = _project(make, tmp_path, monkeypatch, PACKAGES, {"a.txt": "x"})
    online = []

    def prepare(recipe, image, chat_id=None, *, install=True):  # noqa: ARG001
        return environment.Env(recipe, key="k", ok=bool(online), reason="" if online else "ENOTFOUND", failed=not online)
    monkeypatch.setattr(runner.envs, "prepare", prepare)
    first = grader.base
    screen = grader.grade

    def grade(task, patch, mode, seed=None, baseline=None, env=None, base_env=None):
        if mode == "screen":
            assert baseline.failed_ids == ("known",)
        return screen(task, patch, mode, seed, baseline, env, base_env)
    grader.grade = grade
    _baseline_of(db, runner, job)
    assert not store.baseline(db, job).detail["environment"]["ok"]
    online.append(True)
    grader.base = replace(first, visible=2, failed_ids=("known",), failed_total=1)
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    assert [m for m, _ in grader.calls] == ["baseline", "baseline", "screen", "final"]
    now = store.baseline(db, job)
    assert now.detail["environment"]["ok"] and now.detail["failed_ids"] == ["known"] and now.visible_tests == 2


def test_a_project_without_packages_is_judged_as_before(db, make, home, tmp_path, monkeypatch):
    job, runner, grader, sessions, installed = _project(make, tmp_path, monkeypatch, {"a.py": "x = 1\n"}, {"a.txt": "x"})
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    assert {(e, b) for _, e, b in grader.envs} == {(None, None)} and installed == [] and "environment" not in store.baseline(db, job).detail
    assert sessions.specs[0].env(environment_tree({"a.py": ""})) is None


def test_only_open_tasks_get_an_environment(db, make):
    sessions = FakeSessions(Step(FIX))
    job, runner = make(FakeGrader(), sessions)         # it would refuse the argument
    run(db, runner, job)
    assert sessions.specs[0].env is None


def test_the_turn_says_which_packages_it_had(db, make):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX, environment="abc")))
    run(db, runner, job)
    assert db.execute("SELECT result->>'environment' AS e FROM attempts ORDER BY created_at LIMIT 1").fetchone()["e"] == "abc"


def test_stall_freezes_best_then_rejected(db, make, home, perf):
    a, b, c = b"A\n", b"B\n", b"C\n"
    grader = FakeGrader(screen={a: ("rejected:perf", 0.95)}, final={a: "rejected:perf"})
    sessions = FakeSessions(Step(a), Step(b), Step(c))
    job, runner = make(grader, sessions, task=perf, settings={"max_sessions": 6})
    run(db, runner, job)
    row, payload = assert_closed(db, job, runner, "rejected", home)
    assert row["outcome_reason"] == "rejected:perf"
    assert len(sessions.specs) == 3
    assert sessions.specs[1].parent_patch == a and sessions.specs[2].parent_patch == a   # restart from best
    assert payload["candidate_patch_digest"] == receipts.sha256_hex(a)


def test_no_candidate_still_gets_receipt_and_bill(db, make, home):
    sessions = FakeSessions(Step(BAD), Step(b""))
    job, runner = make(FakeGrader(), sessions, settings={"max_sessions": 2})
    run(db, runner, job)
    row, payload = assert_closed(db, job, runner, "no_candidate", home)
    assert row["outcome_reason"] == "no_candidate"
    assert payload["candidate_patch_digest"] is None and payload["grade"] is None
    assert len(payload["usage"]) and (home / "results" / str(job) / "bill.json").exists()
    assert not (home / "results" / str(job) / "patch.diff").exists()
    assert len(sessions.specs) == 2


def test_baseline_failed(db, make, home):
    grader = FakeGrader(baseline=Baseline(None, None, "baseline build failed"))
    sessions = FakeSessions()
    job, runner = make(grader, sessions)
    run(db, runner, job)
    row, _ = assert_closed(db, job, runner, "baseline_failed", home)
    assert row["outcome_reason"] == "baseline_failed"
    assert sessions.specs == [] and ledger.totals(db, job).charges == 0
    rec = store.baseline(db, job)
    assert not rec.ok and rec.detail["reason"] == "baseline build failed"
    assert db.execute("SELECT state FROM tasks WHERE kind = 'baseline'").fetchone()["state"] == "done"


def test_perf_baseline_requires_bench_to_run(db, make, home, perf):
    grader = FakeGrader(screen={b"": ("baseline_failed", None)})
    job, runner = make(grader, FakeSessions(), task=perf)
    run(db, runner, job)
    assert_closed(db, job, runner, "baseline_failed", home)
    assert "bench" in store.baseline(db, job).detail["reason"]


def _baseline_of(db, runner, job):
    for _ in range(100):           # the baseline runs in the background; a later step records it
        rec = store.baseline(db, job)
        if rec is not None:
            return rec
        if not runner.step():
            runner._wake.wait(0.05)
            runner._wake.clear()
    raise AssertionError("no baseline recorded")


def test_perf_baseline_ok_records_check_time_and_bench(db, make, perf):
    job, runner = make(FakeGrader(), FakeSessions(), task=perf)
    assert runner.step()
    rec = _baseline_of(db, runner, job)
    assert rec.ok and rec.visible_tests == 1 and rec.check_seconds >= 0
    assert rec.detail["perf_verdict"] == "rejected:perf" and rec.detail["perf"]["median_ratio"] == 1.0


def test_failing_visible_tests_on_baseline_are_not_a_broken_baseline(db, make):
    # Baseline only needs a usable report with a count: Baseline(1, None) even if tests fail.
    job, runner = make(FakeGrader(baseline=Baseline(3, None)), FakeSessions())
    rec = _baseline_of(db, runner, job)
    assert rec.ok and rec.visible_tests == 3


# ---- cancellation ---------------------------------------------------------------------------

def test_cancel_mid_explore(db, make, home, clock):
    gate = threading.Event()
    sessions = FakeSessions(Step(FIX, block=gate))
    job, runner = make(FakeGrader(), sessions)
    for _ in range(100):                # baseline (background), then dispatch + session thread
        if runner._sessions:
            break
        if not runner.step():
            runner._wake.wait(0.05)
            runner._wake.clear()
    (a,) = store.running_attempts(db, job)
    request_cancel(db, job, clock())
    run(db, runner, job)
    assert agent_container(a["id"]) in runner.sandbox.destroyed
    gate.set()
    for _ in range(50):                 # the stray session finishes: stored as an orphan only
        runner.step()
        if not runner._sessions:
            break
        time.sleep(0.02)
    row, payload = assert_closed(db, job, runner, "cancelled", home)
    att = db.execute("SELECT state, result FROM attempts WHERE id = %s", (a["id"],)).fetchone()
    assert att["state"] == "lost" and att["result"]["orphan"] is True
    assert db.execute("SELECT count(*) AS n FROM evidence").fetchone()["n"] == 0
    assert payload["candidate_patch_digest"] is None


def test_cancel_in_grading_state(db, make, home, clock):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)))
    run(db, runner, job, until="grading")
    request_cancel(db, job, clock())
    run(db, runner, job)
    _, payload = assert_closed(db, job, runner, "cancelled", home)
    assert payload["candidate_patch_digest"] == receipts.sha256_hex(FIX) and payload["grade"] is None


def test_cancel_while_grader_runs_discards_the_grade(db, make, home, clock):
    holder = {}
    grader = FakeGrader(on_final=lambda: request_cancel(holder["db"], holder["job"], clock()))
    job, runner = make(grader, FakeSessions(Step(FIX)))
    holder.update(db=connect(TEST_DATABASE_URL), job=job)
    try:
        run(db, runner, job)
    finally:
        holder["db"].close()
    assert_closed(db, job, runner, "cancelled", home)
    assert db.execute("SELECT count(*) AS n FROM evidence WHERE stage = 'final'").fetchone()["n"] == 0


# ---- lost sessions and grade attempts -------------------------------------------------------

def test_lost_session_retries_from_best(db, make, home, perf):
    a = b"A\n"
    grader = FakeGrader(screen={a: ("rejected:perf", 0.9)})
    sessions = FakeSessions(Step(a), Step(raise_=True), Step(BAD, fence_self=True, ended_by="lease_lost"),
                            Step(FIX))
    job, runner = make(grader, sessions, task=perf, settings={"max_sessions": 6})
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    assert [s.parent_patch for s in sessions.specs] == [b"", a, a, a]
    states = [r["state"] for r in db.execute(
        "SELECT a.state FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE t.kind = 'explore' "
        "ORDER BY a.created_at").fetchall()]
    assert states == ["succeeded", "lost", "lost", "succeeded"]
    # the fenced session's BAD patch never counted and was never screened
    assert db.execute("SELECT count(*) AS n FROM evidence WHERE artifact_digest = %s",
                      (receipts.sha256_hex(BAD),)).fetchone()["n"] == 0
    handoff = sessions.specs[3].handoff
    assert "lost" in handoff


def test_lost_grade_attempt_reholds_and_grades_again(db, make, home):
    grader = FakeGrader(final_errors=1)
    job, runner = make(grader, FakeSessions(Step(FIX)))
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    refs = [r["ref"] for r in db.execute(
        "SELECT ref FROM ledger WHERE job_id = %s AND attempt_id IS NULL AND entry_type = 'hold' ORDER BY id",
        (job,)).fetchall()]
    assert refs == ["grading_reserve", "grading_reserve:2"]
    grades = db.execute("SELECT a.state FROM attempts a JOIN tasks t ON t.id = a.task_id "
                        "WHERE t.kind = 'grade' ORDER BY a.created_at").fetchall()
    assert [g["state"] for g in grades] == ["lost", "succeeded"]


def test_second_grade_loss_is_inconclusive(db, make, home):
    job, runner = make(FakeGrader(final_errors=2), FakeSessions(Step(FIX)))
    run(db, runner, job)
    row, payload = assert_closed(db, job, runner, "inconclusive", home)
    assert row["outcome_reason"] == "grader_unavailable"
    assert payload["grade"] is None and payload["candidate_patch_digest"] == receipts.sha256_hex(FIX)


# ---- deadline and budget --------------------------------------------------------------------

def test_deadline_guard_stops_before_any_session(db, make, home):
    sessions = FakeSessions()
    job, runner = make(FakeGrader(), sessions, minutes=10, settings={"session_timeout_s": 3600})
    run(db, runner, job)
    assert_closed(db, job, runner, "no_candidate", home)
    assert sessions.specs == []


def test_grade_after_deadline_is_inconclusive(db, make, home, clock):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)), minutes=60)
    run(db, runner, job, until="grading")
    clock.advance(3601)
    run(db, runner, job)
    row, _ = assert_closed(db, job, runner, "inconclusive", home)
    assert row["outcome_reason"] == "deadline_passed"


def test_budget_exhaustion_freezes_best(db, make, home, perf):
    ratios = [0.99, 0.98, 0.97, 0.96, 0.95]
    patches = [f"P{i}\n".encode() for i in range(5)]
    grader = FakeGrader(screen={p: ("rejected:perf", r) for p, r in zip(patches, ratios)},
                        final={patches[3]: "pass"})
    sessions = FakeSessions(*[Step(p, charge="hold") for p in patches])
    job, runner = make(grader, sessions, task=perf, cap=1_200_000, reserve=1_000_000,
                       settings={"max_sessions": 10})
    run(db, runner, job)
    _, payload = assert_closed(db, job, runner, "accepted", home)
    assert len(sessions.specs) == 4                       # 4 x 50_000 = the whole headroom
    assert ledger.totals(db, job).charges == 200_000
    assert payload["candidate_patch_digest"] == receipts.sha256_hex(patches[3])
    assert payload["usage"]["real"]["charged_micros"] == 200_000


def test_grading_cost_is_charged_to_the_grade_attempt(db, make, home):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)), settings={"grade_micros_per_second": 1e9})
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    charge = db.execute("SELECT amount_micros, ref FROM ledger WHERE entry_type = 'charge'").fetchone()
    assert charge["ref"].endswith(":grade") and charge["amount_micros"] > 0


# ---- owner subscription ---------------------------------------------------------------------

def test_owner_subscription_records_shadow_usage_and_charges_nothing(db, make, home):
    metering.upsert_rate(db, "v1", "anthropic", "m1", Rate(3_000_000, 15_000_000))
    sessions = FakeSessions(Step(FIX, usage={"m1": Usage(1000, 500)}))
    job, runner = make(FakeGrader(), sessions, auth_mode="owner_subscription",
                       owner_tokens={"claude": "owner-tok"})
    run(db, runner, job)
    _, payload = assert_closed(db, job, runner, "accepted", home)
    (spec,) = sessions.specs
    assert spec.network == "bridge" and spec.run.env["CLAUDE_CODE_OAUTH_TOKEN"] == "owner-tok"
    assert "ANTHROPIC_BASE_URL" not in spec.run.env and "ANTHROPIC_AUTH_TOKEN" not in spec.run.env
    (u,) = db.execute("SELECT * FROM usage_events").fetchall()
    assert u["shadow"] and u["cost_micros"] == 3_000 + 7_500 and u["model"] == "m1"
    assert ledger.totals(db, job).charges == 0
    assert payload["usage"]["shadow"]["cost_micros"] == 10_500
    assert payload["usage"]["real"]["charged_micros"] == 0


def test_owner_subscription_without_token_loses_the_session(db, make, home):
    sessions = FakeSessions()
    job, runner = make(FakeGrader(), sessions, auth_mode="owner_subscription", settings={"max_sessions": 2})
    run(db, runner, job)
    assert_closed(db, job, runner, "no_candidate", home)
    assert sessions.specs == []
    results = [r["result"] for r in db.execute("SELECT result FROM attempts").fetchall()]
    assert len(results) == 2 and all("owner" in r["error"] for r in results)


# ---- idempotency and parallelism ------------------------------------------------------------

def _snapshot(db, job):
    q = lambda sql: db.execute(sql, (job,)).fetchone()["n"]  # noqa: E731
    return (state(db, job),
            q("SELECT count(*) AS n FROM tasks WHERE job_id = %s"),
            q("SELECT count(*) AS n FROM attempts WHERE job_id = %s"),
            q("SELECT count(*) AS n FROM ledger WHERE job_id = %s"),
            q("SELECT count(*) AS n FROM receipts WHERE job_id = %s"),
            q("SELECT count(*) AS n FROM job_baselines WHERE job_id = %s"))


def test_each_step_is_one_transition_and_a_second_runner_never_duplicates(db, make, home, clock):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)))
    seen = [state(db, job)]
    for _ in range(100):
        before = state(db, job)
        if before == "closed":
            break
        if not runner.step():
            runner._wake.wait(0.05)
            runner._wake.clear()
        after = state(db, job)
        order = ["open", "grading", "settling", "closed"]
        assert order.index(after) - order.index(before) <= 1
        if after != seen[-1]:
            seen.append(after)
        if after == "closed":   # a second runner refuses to run at all (one runner per database)
            other = new_runner(home, clock, FakeGrader(), FakeSessions(Step(FIX)))
            try:
                snap = _snapshot(db, job)
                with pytest.raises(RuntimeError, match="another swarmd is running"):
                    other.step()
                assert _snapshot(db, job) == snap
            finally:
                other.close()
    assert seen == ["open", "grading", "settling", "closed"]
    snap = _snapshot(db, job)
    assert runner.step() is False and _snapshot(db, job) == snap
    assert_closed(db, job, runner, "accepted", home)


def test_repeated_steps_after_close_change_nothing(db, make, home):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)))
    run(db, runner, job)
    snap = _snapshot(db, job)
    receipt = db.execute("SELECT * FROM receipts").fetchone()
    for _ in range(3):
        assert runner.step() is False
    assert _snapshot(db, job) == snap and db.execute("SELECT * FROM receipts").fetchone() == receipt


def test_two_jobs_run_in_parallel(db, make, home, clock):
    gate = threading.Event()
    sessions = FakeSessions(Step(FIX, block=gate))
    job1, runner = make(FakeGrader(), sessions)
    job2, _ = make(FakeGrader(), sessions)
    for _ in range(4):
        runner.step()
    assert len(runner._sessions) == 2 and len(store.running_attempts(db)) == 2
    gate.set()
    run(db, runner, job1)
    run(db, runner, job2)
    assert_closed(db, job1, runner, "accepted", home)
    assert_closed(db, job2, runner, "accepted", home)


def test_max_parallel_sessions_is_respected(db, make, home):
    gate = threading.Event()
    sessions = FakeSessions(Step(FIX, block=gate))
    job1, runner = make(FakeGrader(), sessions, max_parallel=1)
    job2, _ = make(FakeGrader(), sessions)
    for _ in range(6):
        runner.step()
    assert len(store.running_attempts(db)) == 1
    gate.set()
    run(db, runner, job1)
    run(db, runner, job2)
    assert_closed(db, job2, runner, "accepted", home)


def crowd(db, make, host, n=5, need=None):
    """`n` jobs whose sessions do not end by themselves; how many run at once on `host`, and their specs."""
    gate = threading.Event()
    sessions = FakeSessions(Step(FIX, block=gate))
    room = capacity.Capacity(lambda: "", lambda: 1)
    room.host = lambda: host
    made = [make(FakeGrader(), sessions, max_parallel=None) for _ in range(n)]
    runner = made[0][1]
    runner.room = room
    for _ in range(6 * n):
        if not runner.step():
            runner._wake.wait(0.05)
            runner._wake.clear()
    running = len(store.running_attempts(db))
    gate.set()
    return running, sessions.specs


GB = capacity.GB


@pytest.mark.parametrize("host,agents", [
    (capacity.Host(16, 64 * GB, 60 * GB, 0.5), 5),        # room for all
    (capacity.Host(8, 8 * GB, 4 * GB, 0.5), 3),           # memory for three
    (capacity.Host(2, 64 * GB, 60 * GB, 0.5), 2),         # a second one, then the processors have enough to do
    (capacity.Host(8, 8 * GB, 0, 99.0), 1),               # a full computer still works, one at a time
    (None, 1),                                            # it cannot be asked
])
def test_the_computer_decides_how_many_agents_run(db, make, host, agents):
    running, specs = crowd(db, make, host)
    assert running == agents
    assert all(s.size == capacity.container(host, s.usage.need - GB, s.usage.need) for s in specs[:agents])


def test_what_agents_took_is_remembered(db, make, home):
    assert capacity.learned(db, "claude") == capacity.FIRST_GUESS

    class Measured(FakeSessions):
        def __call__(self, sandbox, db_url, spec, clock=None, **kw):
            spec.usage.seen({"anon": 400_000_000, "shmem": 7})
            return super().__call__(sandbox, db_url, spec, clock, **kw)
    job, runner = make(FakeGrader(), Measured(Step(FIX)))
    run(db, runner, job)
    assert capacity.learned(db, "claude") == capacity.learned(db, "another") == 500_000_000


# ---- crash recovery -------------------------------------------------------------------------

@pytest.mark.parametrize("point", faults.POINTS)
def test_recover_after_crash_at_each_fault_point(db, make, home, clock, monkeypatch, point):
    # rehold is only reached after a lost grade attempt: the first final grade fails there
    job, runner = make(FakeGrader(final_errors=1 if point == "rehold" else 0), FakeSessions(Step(FIX)))
    monkeypatch.setenv("SWARM_FAULT", f"after:{point}")
    monkeypatch.setenv("SWARM_FAULT_MODE", "raise")
    with pytest.raises(faults.FaultInjected) as e:
        for _ in range(200):
            if not runner.step():
                runner._wake.wait(0.05)
                runner._wake.clear()
    assert e.value.name == point
    monkeypatch.delenv("SWARM_FAULT")
    runner.close()

    sessions = FakeSessions(Step(FIX))
    again = new_runner(home, clock, FakeGrader(), sessions)
    try:
        again.recover()
        assert store.running_attempts(db, job) == []
        run(db, again, job)
        _, payload = assert_closed(db, job, again, "accepted", home)
    finally:
        again.close()
    assert db.execute("SELECT count(*) AS n FROM receipts").fetchone()["n"] == 1
    finals = db.execute("SELECT count(*) AS n FROM evidence WHERE stage = 'final'").fetchone()["n"]
    assert finals == 1      # never graded twice once final evidence exists
    # nothing fenced was accepted
    bad = db.execute("SELECT count(*) AS n FROM attempts WHERE state = 'lost' AND output_digest IS NOT NULL "
                     "AND output_digest <> ''").fetchone()["n"]
    assert bad == 0


def test_crash_after_sign_reproduces_the_same_receipt(db, make, home, clock, monkeypatch):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)))
    monkeypatch.setenv("SWARM_FAULT", "after:sign")
    monkeypatch.setenv("SWARM_FAULT_MODE", "raise")
    with pytest.raises(faults.FaultInjected):
        run(db, runner, job)
    first = (home / "results" / str(job) / "receipt.json").read_bytes()
    monkeypatch.delenv("SWARM_FAULT")
    runner.close()
    again = new_runner(home, clock, FakeGrader(), FakeSessions())
    try:
        again.recover()
        run(db, again, job)
        assert (home / "results" / str(job) / "receipt.json").read_bytes() == first
        assert_closed(db, job, again, "accepted", home)
    finally:
        again.close()


@pytest.mark.parametrize("setup,outcome,reason", [
    ("cancel", "cancelled", "cancelled"),
    ("baseline", "baseline_failed", "baseline_failed"),
    ("no_candidate", "no_candidate", "no_candidate"),
    ("grader_unavailable", "inconclusive", "grader_unavailable"),
    ("rejected", "rejected", "rejected:correctness"),
])
def test_outcome_is_rederived_after_a_crash_in_settling(db, make, home, clock, monkeypatch, setup, outcome,
                                                        reason):
    grader = {"baseline": FakeGrader(baseline=Baseline(None, None, "broken")),
              "grader_unavailable": FakeGrader(final_errors=2),
              "rejected": FakeGrader(final={FIX: "rejected:correctness"})}.get(setup, FakeGrader())
    sessions = FakeSessions(Step(BAD)) if setup == "no_candidate" else FakeSessions(Step(FIX))
    job, runner = make(grader, sessions, settings={"max_sessions": 1})
    if setup == "cancel":
        request_cancel(db, job, clock())
    monkeypatch.setenv("SWARM_FAULT", "after:settle")
    monkeypatch.setenv("SWARM_FAULT_MODE", "raise")
    with pytest.raises(faults.FaultInjected):
        run(db, runner, job)
    assert state(db, job) == "settling" and store.job_row(db, job)["outcome"] is None
    monkeypatch.delenv("SWARM_FAULT")
    runner.close()
    again = new_runner(home, clock, grader, FakeSessions())
    try:
        assert again._outcome(store.job_row(db, job)) == (outcome, reason)
        run(db, again, job)
        row, _ = assert_closed(db, job, again, outcome, home)
        assert row["outcome_reason"] == reason
    finally:
        again.close()


def test_untracked_running_attempt_is_fenced(db, make, home, clock, monkeypatch):
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX)))
    monkeypatch.setenv("SWARM_FAULT", "after:dispatch_commit")
    monkeypatch.setenv("SWARM_FAULT_MODE", "raise")
    with pytest.raises(faults.FaultInjected):
        run(db, runner, job)
    monkeypatch.delenv("SWARM_FAULT")
    (a,) = store.running_attempts(db, job)
    runner.step()                      # same runner, no recover(): the attempt has no thread
    assert db.execute("SELECT state FROM attempts WHERE id = %s", (a["id"],)).fetchone()["state"] == "lost"
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)


# ---- helpers --------------------------------------------------------------------------------

def test_grade_json_round_trip_drops_private_log():
    g = GradeResult("final", "pass", (Stage("gate", True, {"changes": [("a", "b")]}),), "ev",
                    private_log="secret", private_detail={"perf": {"seed": 7, "cand_seconds": (0.1, 0.2)}})
    back = grade_from_json(grade_to_json(g))
    assert back.private_log == "" and back.verdict == "pass" and back.stages[0].detail == {"changes": [["a", "b"]]}
    assert back.private_detail == {"perf": {"seed": 7, "cand_seconds": [0.1, 0.2]}}


def test_fault_point_exit_and_raise(monkeypatch):
    monkeypatch.delenv("SWARM_FAULT", raising=False)
    faults.point("grade")              # unarmed: nothing
    monkeypatch.setenv("SWARM_FAULT", "after:grade")
    monkeypatch.setenv("SWARM_FAULT_MODE", "raise")
    faults.point("sign")               # another point: nothing
    with pytest.raises(faults.FaultInjected):
        faults.point("grade")
    with pytest.raises(ValueError):
        faults.point("nope")


def test_fault_point_exits_the_process(tmp_path):
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-c", "from swarm import faults; faults.point('notify'); print('alive')"],
                       env={**__import__("os").environ, "SWARM_FAULT": "after:notify"},
                       capture_output=True, text=True)
    assert r.returncode == 137 and "alive" not in r.stdout
