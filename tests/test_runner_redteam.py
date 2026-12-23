"""Regression tests for the red-team findings on the runner.
Fake sessions and grader (no Docker); real Postgres, objects and keys."""
from __future__ import annotations

import shutil
import threading
import time
from datetime import timedelta
from uuid import uuid4

import pytest

from swarm import ledger, metering, receipts, runner as runner_mod, store
from swarm.db import connect
from swarm.grader import Baseline
from swarm.jobs import JobSpec, create_job, request_cancel
from swarm.money import Rate, Usage
from tests.conftest import TEST_DATABASE_URL
from tests.test_runner import (BAD, FIX, FakeGrader, FakeSessions, Step, assert_closed, home, clock,  # noqa: F401
                               bugfix, perf, make, new_runner, run, state)


def _receipt(db, job):
    return db.execute("SELECT payload FROM receipts WHERE job_id = %s", (job,)).fetchone()


def _wait_sessions(runner, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if all(r.future.done() for r in runner._sessions.values()):
            return
        time.sleep(0.01)
    raise AssertionError("session threads did not finish")


def _until(runner, cond, steps=200):
    for _ in range(steps):
        if cond():
            return
        if not runner.step():
            runner._wake.wait(0.05)
            runner._wake.clear()
    raise AssertionError("condition not reached")


# ---- C1: evidence and artifacts are per job ----------------------------------------------------

def test_another_jobs_final_evidence_never_decides_the_outcome(db, make, home):
    ja, ra = make(FakeGrader(), FakeSessions(Step(FIX)))
    run(db, ra, ja)
    assert_closed(db, ja, ra, "accepted", home)

    gb = FakeGrader(final={FIX: "rejected:correctness"})
    jb, rb = make(gb, FakeSessions(Step(FIX)))
    ra.close()
    run(db, rb, jb)
    row, payload = assert_closed(db, jb, rb, "rejected", home)
    assert [c[0] for c in gb.calls] == ["baseline", "screen", "final"]   # B screened its own patch
    assert payload["verdict"] == "rejected:correctness" and row["outcome_reason"] == "rejected:correctness"
    ev = db.execute("SELECT job_id, stage, verdict FROM evidence ORDER BY id").fetchall()
    assert [(e["job_id"], e["stage"]) for e in ev] == [(ja, "screen"), (ja, "final"), (jb, "screen"), (jb, "final")]
    links = db.execute("SELECT job_id, producing_attempt_id FROM job_artifacts WHERE digest = %s AND kind = 'patch' "
                       "ORDER BY created_at", (receipts.sha256_hex(FIX),)).fetchall()
    assert [lk["job_id"] for lk in links] == [ja, jb]
    for lk in links:   # each job's link names that job's own attempt
        att = db.execute("SELECT job_id FROM attempts WHERE id = %s", (lk["producing_attempt_id"],)).fetchone()
        assert att["job_id"] == lk["job_id"]


def test_cancel_during_grading_is_cancelled_even_if_another_job_accepted_the_patch(db, make, home, clock):
    ja, ra = make(FakeGrader(), FakeSessions(Step(FIX)))
    run(db, ra, ja)
    ra.close()
    holder = {}
    gb = FakeGrader(on_final=lambda: request_cancel(holder["db"], holder["job"], clock()))
    jb, rb = make(gb, FakeSessions(Step(FIX)))
    holder.update(db=connect(TEST_DATABASE_URL), job=jb)
    try:
        run(db, rb, jb)
    finally:
        holder["db"].close()
    _, payload = assert_closed(db, jb, rb, "cancelled", home)
    assert payload["grade"] is None


def test_build_view_ignores_other_jobs_screen_evidence(db, make, clock):
    ja, ra = make(FakeGrader(), FakeSessions(Step(FIX)))
    run(db, ra, ja)
    ra.close()
    jb, rb = make(FakeGrader(screen={FIX: ("rejected:correctness", None)}), FakeSessions(Step(FIX)))
    _until(rb, lambda: db.execute(
        "SELECT 1 FROM attempts WHERE job_id = %s AND state = 'succeeded'", (jb,)).fetchone() is not None)
    task = rb._tasks[jb]
    view = store.build_view(db, jb, task, clock())
    (s,) = view.sessions
    assert s.patch_digest == receipts.sha256_hex(FIX)
    assert s.screen_verdict in (None, "rejected:correctness")   # never A's "pass"


def test_settling_refuses_to_sign_an_inconsistent_receipt(db, make, home, monkeypatch):
    job, runner = make(FakeGrader(final={FIX: "rejected:correctness"}), FakeSessions(Step(FIX)))
    run(db, runner, job, until="settling")
    monkeypatch.setattr(runner, "_outcome", lambda j: ("accepted", "pass"))
    for _ in range(5):
        runner.step()
    assert state(db, job) == "settling" and _receipt(db, job) is None
    assert runner.errors and "inconsistent" in str(runner.errors[-1][1])


# ---- C2: a busy step thread never orphans a finished session; checks run off the step thread --

def test_finished_session_is_recorded_by_its_worker_not_the_step_thread(db, make, clock):
    gate = threading.Event()
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX, block=gate)))
    _until(runner, lambda: runner._sessions)
    (a,) = store.running_attempts(db, job)
    gate.set()
    _wait_sessions(runner)
    att = db.execute("SELECT state, output_digest FROM attempts WHERE id = %s", (a["id"],)).fetchone()
    assert att["state"] == "succeeded" and att["output_digest"] == receipts.sha256_hex(FIX)
    clock.advance(120)       # the step thread was busy for two minutes: nothing is orphaned
    runner.step()
    assert db.execute("SELECT state FROM attempts WHERE id = %s", (a["id"],)).fetchone()["state"] == "succeeded"


def test_step_never_blocks_on_a_slow_baseline(db, make, home):
    release = threading.Event()

    class SlowFirstBaseline(FakeGrader):
        n = 0

        def baseline(self, task, mode):
            self.n += 1
            if self.n == 1:              # the older job's baseline hangs (a slow build)
                release.wait(10)
            return super().baseline(task, mode)

    grader = SlowFirstBaseline()
    jx, runner = make(grader, FakeSessions(Step(FIX)))
    ja, _ = make(FakeGrader(), FakeSessions())
    db.execute("UPDATE jobs SET created_at = created_at - interval '1 hour' WHERE id = %s", (jx,))
    try:
        t0 = time.monotonic()
        runner.step()
        assert time.monotonic() - t0 < 2
        run(db, runner, ja)              # A runs to the end while X's baseline is still running
        assert_closed(db, ja, runner, "accepted", home)
        assert state(db, jx) == "open"
    finally:
        release.set()
    run(db, runner, jx)
    assert_closed(db, jx, runner, "accepted", home)


def test_step_returns_while_a_screen_is_running(db, make, home):
    release = threading.Event()

    class SlowScreen(FakeGrader):
        def grade(self, task, patch, mode, seed=None, baseline=None):
            if mode == "screen":
                release.wait(10)
            return super().grade(task, patch, mode, seed=seed, baseline=baseline)

    job, runner = make(SlowScreen(), FakeSessions(Step(FIX)))
    _until(runner, lambda: any(c.kind == "screen" for c in runner._checks.values()))
    t0 = time.monotonic()
    for _ in range(5):
        runner.step()
    assert time.monotonic() - t0 < 2 and state(db, job) == "open"
    release.set()
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)


# ---- I1 / I2: task folder unavailable or changed ------------------------------------------------

def test_task_folder_removed_job_can_still_be_cancelled(db, make, home, clock, bugfix):
    gate = threading.Event()
    job, r1 = make(FakeGrader(), FakeSessions(Step(FIX, block=gate)))
    _until(r1, lambda: r1._sessions)
    r1.close()
    shutil.rmtree(bugfix.root)
    r2 = new_runner(home, clock, FakeGrader(), FakeSessions(Step(FIX)))
    try:
        r2.recover()
        request_cancel(db, job, clock())
        run(db, r2, job)
        row, payload = assert_closed(db, job, r2, "cancelled", home)
        assert payload["task"]["digest"] == row["task_digest"]
        assert ledger.committed(db, job) == ledger.totals(db, job).charges
    finally:
        gate.set()
        r2.close()


def test_task_folder_removed_settles_inconclusive(db, make, home, clock, bugfix):
    job, r1 = make(FakeGrader(), FakeSessions(Step(FIX)))
    r1.close()
    shutil.rmtree(bugfix.root)
    r2 = new_runner(home, clock, FakeGrader(), FakeSessions(Step(FIX)))
    try:
        r2.recover()
        run(db, r2, job)
        row, _ = assert_closed(db, job, r2, "inconclusive", home)
        assert row["outcome_reason"] == "task_unavailable"
    finally:
        r2.close()


def test_task_changed_after_submit_is_never_graded(db, make, home, clock, bugfix):
    job, r1 = make(FakeGrader(), FakeSessions(Step(FIX)))
    r1.close()
    (bugfix.root / "prompt.md").write_text("totally different task prompt\n")
    grader = FakeGrader()
    r2 = new_runner(home, clock, grader, FakeSessions(Step(FIX)))
    try:
        run(db, r2, job)
        row, payload = assert_closed(db, job, r2, "inconclusive", home)
        assert row["outcome_reason"] == "task_changed"
        assert payload["task"]["digest"] == row["task_digest"]
        assert grader.calls == []
    finally:
        r2.close()


# ---- I3: one runner per database ---------------------------------------------------------------

def test_second_runner_refuses_to_start_and_never_fences_the_first(db, make, home, clock):
    gate = threading.Event()
    job, r1 = make(FakeGrader(), FakeSessions(Step(FIX, block=gate)))
    _until(r1, lambda: r1._sessions)
    (a,) = store.running_attempts(db, job)
    r2 = new_runner(home, clock, FakeGrader(), FakeSessions(Step(FIX)))
    try:
        with pytest.raises(RuntimeError, match="another swarmd is running"):
            r2.recover()
        with pytest.raises(RuntimeError, match="another swarmd is running"):
            r2.step()
    finally:
        r2.close()
    gate.set()
    _wait_sessions(r1)
    att = db.execute("SELECT state, result FROM attempts WHERE id = %s", (a["id"],)).fetchone()
    assert att["state"] == "succeeded" and not att["result"].get("orphan")
    r1.close()
    r3 = new_runner(home, clock, FakeGrader(), FakeSessions(Step(FIX)))   # the lock is released on close
    try:
        r3.recover()
        run(db, r3, job)
        assert_closed(db, job, r3, "accepted", home)
    finally:
        r3.close()


# ---- I5: deadline, baseline errors, lease sweep --------------------------------------------------

def test_deadline_in_open_without_candidate_is_no_candidate(db, make, home, clock):
    gate = threading.Event()
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX, block=gate)), minutes=60)
    _until(runner, lambda: runner._sessions)
    (a,) = store.running_attempts(db, job)
    clock.advance(3600)
    try:
        run(db, runner, job)
    finally:
        gate.set()
    _wait_sessions(runner)
    runner.step()
    row, _ = assert_closed(db, job, runner, "no_candidate", home)
    assert row["outcome_reason"] == "deadline_passed"
    assert db.execute("SELECT state FROM attempts WHERE id = %s", (a["id"],)).fetchone()["state"] == "lost"


def test_deadline_in_open_with_a_screened_candidate_is_inconclusive(db, make, home, clock, perf):
    a = b"A\n"
    gate = threading.Event()
    grader = FakeGrader(screen={a: ("rejected:perf", 0.95)})
    job, runner = make(grader, FakeSessions(Step(a), Step(FIX, block=gate)), task=perf, minutes=60,
                       settings={"max_sessions": 6})
    _until(runner, lambda: len(db.execute("SELECT id FROM attempts WHERE job_id = %s", (job,)).fetchall()) == 2
           and runner._sessions)
    clock.advance(3600)
    try:
        run(db, runner, job)
    finally:
        gate.set()
    _wait_sessions(runner)
    runner.step()
    row, payload = assert_closed(db, job, runner, "inconclusive", home)
    assert row["outcome_reason"] == "deadline_passed" and payload["grade"] is None


def test_three_baseline_errors_settle_baseline_failed(db, make, home):
    class Broken(FakeGrader):
        def baseline(self, task, mode):
            self.calls.append(("baseline", b""))
            raise RuntimeError("docker build exploded")

    grader = Broken()
    job, runner = make(grader, FakeSessions())
    run(db, runner, job)
    row, _ = assert_closed(db, job, runner, "baseline_failed", home)
    assert row["outcome_reason"] == "baseline_error"
    assert [c[0] for c in grader.calls] == ["baseline"] * 3


def test_step_sweeps_expired_leases(db, make, home, clock):
    gate = threading.Event()
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX, block=gate), Step(FIX)))
    _until(runner, lambda: runner._sessions)
    (a,) = store.running_attempts(db, job)
    clock.advance(200)       # the fake session never renews: its 90 s lease expired
    runner.step()
    assert db.execute("SELECT state FROM attempts WHERE id = %s", (a["id"],)).fetchone()["state"] == "lost"
    gate.set()
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)


# ---- M1: screen errors are retried ---------------------------------------------------------------

class FlakyScreen(FakeGrader):
    def __init__(self, failures, **kw):
        super().__init__(**kw)
        self.failures = failures

    def grade(self, task, patch, mode, seed=None, baseline=None):
        if mode == "screen" and self.failures:
            self.failures -= 1
            self.calls.append((mode, patch))
            raise RuntimeError("screen container vanished")
        return super().grade(task, patch, mode, seed=seed, baseline=baseline)


def test_screen_error_is_retried_and_not_stored(db, make, home):
    grader = FlakyScreen(2)
    job, runner = make(grader, FakeSessions(Step(FIX)))
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    assert [c[0] for c in grader.calls] == ["baseline", "screen", "screen", "screen", "final"]
    verdicts = [r["verdict"] for r in db.execute("SELECT verdict FROM evidence WHERE stage = 'screen'").fetchall()]
    assert verdicts == ["pass"]


def test_screen_error_is_recorded_after_three_tries(db, make, home):
    grader = FlakyScreen(100)
    job, runner = make(grader, FakeSessions(Step(FIX)), settings={"max_sessions": 1})
    run(db, runner, job)
    assert_closed(db, job, runner, "no_candidate", home)
    assert [c[0] for c in grader.calls].count("screen") == 3
    verdicts = [r["verdict"] for r in db.execute("SELECT verdict FROM evidence WHERE stage = 'screen'").fetchall()]
    assert verdicts == ["error:screen"]


# ---- M5, M8, M9 ----------------------------------------------------------------------------------

def test_shadow_usage_is_recorded_even_after_the_job_closed(db, make, home, clock):
    metering.upsert_rate(db, "v1", "anthropic", "m1", Rate(3_000_000, 15_000_000))
    gate = threading.Event()
    job, runner = make(FakeGrader(), FakeSessions(Step(FIX, block=gate, usage={"m1": Usage(1000, 500)})),
                       auth_mode="owner_subscription", owner_tokens={"claude": "owner-tok"})
    _until(runner, lambda: runner._sessions)
    request_cancel(db, job, clock())
    run(db, runner, job)
    gate.set()
    _wait_sessions(runner)
    runner.step()
    assert_closed(db, job, runner, "cancelled", home)
    (u,) = db.execute("SELECT shadow, cost_micros FROM usage_events").fetchall()
    assert u["shadow"] and u["cost_micros"] == 10_500


def test_errors_are_capped(db, make, monkeypatch):
    job, runner = make(FakeGrader(), FakeSessions())
    monkeypatch.setattr(runner, "_step_open", lambda job, task: (_ for _ in ()).throw(ValueError("boom")))
    for _ in range(runner_mod.MAX_ERRORS + 30):
        runner.step()
    assert len(runner.errors) == runner_mod.MAX_ERRORS


def test_sessions_of_closed_jobs_do_not_count_toward_max_parallel(db, make, home, clock):
    gate = threading.Event()
    sessions = FakeSessions(Step(FIX, block=gate), Step(FIX))
    job1, runner = make(FakeGrader(), sessions, max_parallel=1)
    job2, _ = make(FakeGrader(), sessions)
    _until(runner, lambda: runner._sessions)
    request_cancel(db, job1, clock())
    try:
        run(db, runner, job1)
        run(db, runner, job2)        # job1's session thread is still blocked
        assert_closed(db, job2, runner, "accepted", home)
    finally:
        gate.set()
