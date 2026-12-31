"""swarm.runner with the swarm strategies: parallel sessions of one job, fake sessions and grader,
real Postgres."""
from __future__ import annotations

import threading
from datetime import timedelta
from uuid import uuid4

import pytest

from swarm import faults, ledger, store
from swarm.agents import CliResult
from swarm.db import connect
from swarm.jobs import InvalidJob, JobSpec, create_job, request_cancel
from swarm.session import SessionResult
from swarm.strategies import ADAPTIVE, INDEPENDENT, PLANNING, STRATEGIES
from tests.test_runner import (BAD, FIX, FakeGrader, assert_closed, bugfix, clock, home,  # noqa: F401
                               new_runner, perf, run, state)
from tests.conftest import TEST_DATABASE_URL

SWARMS = (INDEPENDENT, PLANNING, ADAPTIVE)
A, B, C = b"A\n", b"B\n", b"C\n"


class Script:
    """session_fn driven by what the session is for: script(role, lane, wave) -> (patch, handoff)."""

    def __init__(self, fn, block=None, charge=0):
        self.fn, self.block, self.charge = fn, block or {}, charge
        self.seen, self.lock = [], threading.Lock()
        self.now = self.peak = 0

    def __call__(self, sandbox, db_url, spec, clock=None, *, image=None, **kw):
        with connect(db_url) as conn:
            t = conn.execute("SELECT t.role, t.lane, t.wave, a.job_id, a.hold_micros FROM attempts a "
                             "JOIN tasks t ON t.id = a.task_id WHERE a.id = %s", (spec.attempt_id,)).fetchone()
            if self.charge:
                ledger.charge(conn, t["job_id"], spec.attempt_id, t["hold_micros"] * self.charge // 100, "s")
        key = (t["role"], t["lane"], t["wave"])
        with self.lock:
            self.seen.append((key, spec))
            self.now += 1
            self.peak = max(self.peak, self.now)
        try:
            if key in self.block:
                self.block[key].wait(10)
            patch, handoff = self.fn(*key)
        finally:
            with self.lock:
                self.now -= 1
        return SessionResult(patch, handoff, CliResult(True, {}, "done"), 0, "completed", 1.0)


@pytest.fixture
def start(db, home, clock, bugfix):  # noqa: F811
    made = []

    def _start(name, sessions, grader=None, task=None, parallel=2, max_sessions=8, cap=5_000_000):
        task = task or bugfix
        spec = JobSpec(tenant="local", task_digest=task.digest, agent="claude", auth_mode="api",
                       rate_card_version="v1", cap_micros=cap, grading_reserve_micros=1_000_000,
                       deadline=clock() + timedelta(hours=4), idempotency_key=uuid4().hex, strategy=name,
                       task_path=str(task.root), model="m1",
                       settings={"max_sessions": max_sessions, "session_timeout_s": 600})
        job = create_job(db, spec, clock())[0]
        runner = new_runner(home, clock, grader or FakeGrader(), sessions, max_parallel=parallel)
        made.append(runner)
        return job, runner

    yield _start
    for r in made:
        r.close()


def wait_for(runner, cond):
    for _ in range(400):
        runner.step()
        if cond():
            return
        runner._wake.wait(0.01)
        runner._wake.clear()
    raise AssertionError("condition never met")


def test_unknown_strategy_is_refused(db, start):
    with pytest.raises(InvalidJob):
        start("magic", Script(lambda *k: (FIX, "")))


def test_branches_run_in_parallel_and_the_best_is_frozen(db, start, home, perf):  # noqa: F811
    patches = {0: A, 1: B, 2: C, 3: BAD}
    gate = threading.Event()
    sessions = Script(lambda role, lane, wave: (patches[lane], f"notes {lane}"),
                      block={("work", i, 0): gate for i in range(4)}, charge=50)
    grader = FakeGrader(screen={A: ("inconclusive", 0.9), B: ("inconclusive", 0.6), C: ("inconclusive", 0.8)},
                        final={B: "pass"})
    job, runner = start(INDEPENDENT, sessions, grader, perf, parallel=4)
    wait_for(runner, lambda: sessions.now == 4)
    assert ledger.committed(db, job) == 5_000_000       # four equal shares plus the reserve: exactly the cap
    gate.set()
    run(db, runner, job)
    row, payload = assert_closed(db, job, runner, "accepted", home)
    assert payload["strategy"] == INDEPENDENT and sessions.peak == 4
    assert [p for m, p in grader.calls if m == "final"] == [B]
    assert all(spec.parent_patch == b"" and "notes" not in spec.handoff.split("## Current best")[1]
               for _, spec in sessions.seen)


def test_parallel_limit_is_across_the_job(db, start, home):  # noqa: F811
    sessions = Script(lambda *k: (BAD, ""))
    job, runner = start(INDEPENDENT, sessions, parallel=2)
    run(db, runner, job)
    assert_closed(db, job, runner, "no_candidate", home)
    assert len(sessions.seen) == 4 and sessions.peak <= 2


def test_winner_stops_the_other_branches(db, start, home):  # noqa: F811
    never = threading.Event()
    both = threading.Event()        # the winner must not finish before there is a loser to stop

    def script(role, lane, wave):
        assert lane != 0 or both.wait(10)
        return (FIX if lane == 0 else BAD), ""

    class Both(Script):
        def __call__(self, sandbox, db_url, spec, clock=None, **kw):
            with connect(db_url) as conn:
                if conn.execute("SELECT count(*) AS n FROM attempts a JOIN tasks t ON t.id = a.task_id "
                                "WHERE t.role = 'work' AND a.state = 'running'").fetchone()["n"] == 2:
                    both.set()
            return super().__call__(sandbox, db_url, spec, clock, **kw)

    sessions = Both(script, block={("work", 1, 0): never})
    job, runner = start(INDEPENDENT, sessions)
    try:
        wait_for(runner, lambda: state(db, job) != "open")
        lost = db.execute("SELECT result FROM attempts WHERE job_id = %s AND state = 'lost'", (job,)).fetchall()
        assert [r["result"]["ended_by"] for r in lost] == ["superseded"]
        assert len([h for h in runner.sandbox.destroyed if h.startswith("swarm-agent-")]) == 1
        run(db, runner, job)        # closes although the loser's thread is still running
        assert_closed(db, job, runner, "accepted", home)
    finally:
        never.set()
    wait_for(runner, lambda: not runner._sessions)
    assert db.execute("SELECT count(*) AS n FROM attempts WHERE job_id = %s AND state = 'succeeded' "
                      "AND output_digest <> ''", (job,)).fetchone()["n"] == 2   # the winner and its grade


def test_planners_only_plan(db, start, home):  # noqa: F811
    """A planner that edits code, even correctly, has its patch thrown away."""
    sessions = Script(lambda role, lane, wave: (FIX, f"PLAN-{lane}" if role == "plan" else "done"))
    grader = FakeGrader()
    job, runner = start(PLANNING, sessions, grader)
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    roles = [k[0] for k, _ in sessions.seen]
    assert roles == ["plan"] * 4 + ["work"]
    assert all(f"PLAN-{i}" in sessions.seen[-1][1].handoff for i in range(4))
    assert [s.session_timeout_s for _, s in sessions.seen] == [300] * 4 + [600]
    assert sum(1 for m, _ in grader.calls if m == "screen") == 1
    assert db.execute("SELECT count(*) AS n FROM job_artifacts WHERE job_id = %s AND kind = 'patch'",
                      (job,)).fetchone()["n"] == 1


def test_adaptive_builds_on_the_best_patch(db, start, home, perf):  # noqa: F811
    patches = {(0, 0): A, (0, 1): BAD, (1, 0): B, (1, 1): C}
    sessions = Script(lambda role, lane, wave: (patches[wave, lane], f"notes {wave}.{lane}"))
    grader = FakeGrader(screen={A: ("inconclusive", 0.9), B: ("pass", 0.4), C: ("inconclusive", 0.8)},
                        final={B: "pass"})
    job, runner = start(ADAPTIVE, sessions, grader, perf)
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    spec = {k: x for k, x in sessions.seen}
    assert spec["work", 0, 1].parent_patch == A
    assert "notes 0.0" in spec["work", 0, 1].handoff and "notes 0.1" in spec["work", 0, 1].handoff
    if ("work", 1, 1) in spec:
        assert spec["work", 1, 1].parent_patch == b""


@pytest.mark.parametrize("name", SWARMS)
def test_cancel_with_several_sessions_running(db, start, home, clock, name):  # noqa: F811
    never = threading.Event()
    role = "plan" if name == PLANNING else "work"
    sessions = Script(lambda *k: (FIX, ""), block={(role, i, 0): never for i in range(4)})
    job, runner = start(name, sessions)
    try:
        wait_for(runner, lambda: sessions.now == 2)
        request_cancel(db, job, clock())
        run(db, runner, job)
        assert_closed(db, job, runner, "cancelled", home)
    finally:
        never.set()


def test_a_swarm_does_not_starve_another_job(db, start):
    gates = {("work", i, 0): threading.Event() for i in range(4)}
    sessions = Script(lambda *k: (BAD, ""), block=gates)
    big, runner = start(INDEPENDENT, sessions)
    wait_for(runner, lambda: sessions.now == 2)
    small, _ = start("restarted_solo", sessions)
    wait_for(runner, lambda: store.baseline(db, small) is not None)
    gates["work", 1, 0].set()                                # one slot frees up
    wait_for(runner, lambda: len(sessions.seen) >= 3)
    with connect(TEST_DATABASE_URL) as conn:
        assert len(store.running_attempts(conn, small)) == 1  # it goes to the waiting job
    for g in gates.values():
        g.set()


@pytest.mark.parametrize("name", SWARMS)
@pytest.mark.parametrize("point", faults.POINTS)
def test_swarm_recovers_after_a_crash_at_each_point(db, start, home, clock, monkeypatch, name, point):  # noqa: F811
    def play(role, lane, wave):
        return (FIX if role == "work" else b"", f"PLAN-{lane}")

    job, runner = start(name, Script(play), FakeGrader(final_errors=1 if point == "rehold" else 0))
    monkeypatch.setenv("SWARM_FAULT", f"after:{point}")
    monkeypatch.setenv("SWARM_FAULT_MODE", "raise")
    with pytest.raises(faults.FaultInjected):
        for _ in range(400):
            if not runner.step():
                runner._wake.wait(0.05)
                runner._wake.clear()
    monkeypatch.delenv("SWARM_FAULT")
    runner.close()
    again = new_runner(home, clock, FakeGrader(), Script(play))
    try:
        again.recover()
        run(db, again, job)
        assert_closed(db, job, again, "accepted", home)
    finally:
        again.close()
    assert db.execute("SELECT count(*) AS n FROM receipts").fetchone()["n"] == 1


def test_every_strategy_is_known_to_the_runner_and_jobs():
    assert set(SWARMS) < set(STRATEGIES)
