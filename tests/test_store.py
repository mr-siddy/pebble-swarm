"""swarm.store: runner-facing DB helpers."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from swarm import ledger, store
from swarm.jobs import add_task
from swarm.leases import fence
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.tasks import Checks, Defaults, PerfSpec, Task
from swarm.views import BaselineRecord, JobView, SessionRecord


def make_task(kind="bugfix", pairs=8, max_sessions=4, session_timeout_s=900):
    perf = None
    if kind == "perf":
        perf = PerfSpec(bench="b", screen_bench=None, pairs=pairs, screen_pairs=2, target_ratio=0.8,
                        mem_ratio_max=1.5, warmup_runs=1)
    return Task(
        root=Path("/tasks/x"), name="x", kind=kind, repo="repo", base_commit="c" * 40, image="img",
        allowed_paths=("src",), protected=(), checks=Checks("build", "vt", "ht", (), 0), perf=perf,
        defaults=Defaults(cap_micros=5_000_000, ttl_s=3600, session_timeout_s=session_timeout_s,
                          max_sessions=max_sessions),
        prompt="Fix the bug.", digest="d" * 64,
    )


def _explore(db, job, now, parent=None, hold=500_000):
    return dispatch(db, add_task(db, job, "explore", parent_digest=parent), "claude", hold, now)


def _state(db, job):
    return db.execute("SELECT state FROM jobs WHERE id = %s", (job,)).fetchone()["state"]


# ---- jobs and states ----

def test_active_jobs_and_job_row(db, make_job):
    a, b = make_job(), make_job()
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'cancelled' WHERE id = %s", (b,))
    assert store.active_jobs(db) == [a]
    assert store.job_row(db, a)["id"] == a
    with pytest.raises(LookupError):
        store.job_row(db, uuid4())


def test_set_state_is_a_cas(db, make_job):
    job = make_job()
    assert store.set_state(db, job, "open", "grading")
    assert not store.set_state(db, job, "open", "grading")  # already moved
    assert _state(db, job) == "grading"
    assert store.set_state(db, job, "grading", "settling", reason="grader_unavailable")
    row = store.job_row(db, job)
    assert (row["state"], row["outcome_reason"]) == ("settling", "grader_unavailable")
    topics = [r["topic"] for r in db.execute("SELECT topic FROM outbox ORDER BY id").fetchall()]
    assert topics[-2:] == ["job.state", "job.state"]


@pytest.mark.parametrize("pair", [("open", "closed"), ("settling", "open"), ("grading", "open"),
                                  ("closed", "open"), ("open", "open"), ("open", "nonsense")])
def test_set_state_rejects_illegal_transitions(db, make_job, pair):
    with pytest.raises(ValueError):
        store.set_state(db, make_job(), *pair)


def test_request_cancel(db, make_job, now):
    job = make_job()
    assert store.request_cancel(db, job, now)
    assert store.job_row(db, job)["cancel_requested_at"] == now


# ---- baseline ----

def test_record_baseline_marks_task_done_and_is_idempotent(db, make_job):
    job = make_job()
    assert store.baseline(db, job) is None
    rec = BaselineRecord(ok=True, check_seconds=12.5, visible_tests=7, detail={"build": "ok"})
    store.record_baseline(db, job, rec)
    store.record_baseline(db, job, BaselineRecord(ok=False, check_seconds=1.0, visible_tests=None))
    assert store.baseline(db, job) == rec  # first record wins
    tasks = db.execute("SELECT kind, state FROM tasks WHERE job_id = %s", (job,)).fetchall()
    assert tasks == [{"kind": "baseline", "state": "done"}]


# ---- artifacts and evidence ----

def test_put_artifact_is_idempotent(db, make_job, now):
    job = make_job()
    d = _explore(db, job, now)
    store.put_artifact(db, job, "a" * 64, "patch", ["p" * 64], d.attempt_id)
    store.put_artifact(db, job, "a" * 64, "patch", ["p" * 64], d.attempt_id)
    rows = db.execute("SELECT * FROM artifacts").fetchall()
    assert len(rows) == 1
    assert rows[0]["parent_digests"] == ["p" * 64] and rows[0]["producing_attempt_id"] == d.attempt_id
    store.put_artifact(db, job, "b" * 64, "report", [], None, label="public")


def test_record_evidence(db, make_job, now):
    job = make_job()
    store.put_artifact(db, job, "a" * 64, "patch", [], None)
    store.record_evidence(db, job, "a" * 64, "screen", "pass", {"ratio": 0.7}, "ev1")
    row = db.execute("SELECT * FROM evidence").fetchone()
    assert (row["stage"], row["verdict"], row["metrics"], row["evaluator_version"]) == (
        "screen", "pass", {"ratio": 0.7}, "ev1")


def test_put_artifact_attributes_the_digest_to_each_job(db, make_job, now):
    j1, j2 = make_job(), make_job()
    d1, d2 = _explore(db, j1, now), _explore(db, j2, now)
    store.put_artifact(db, j1, "a" * 64, "patch", [], d1.attempt_id)
    store.put_artifact(db, j2, "a" * 64, "patch", [], d2.attempt_id)
    assert db.execute("SELECT count(*) AS n FROM artifacts").fetchone()["n"] == 1   # one global object
    links = db.execute("SELECT job_id, producing_attempt_id FROM job_artifacts ORDER BY created_at").fetchall()
    assert {(r["job_id"], r["producing_attempt_id"]) for r in links} == {(j1, d1.attempt_id), (j2, d2.attempt_id)}


def test_build_view_reads_only_its_own_jobs_screen_evidence(db, make_job, now, tmp_path):
    objects = ObjectStore(tmp_path / "objects")
    j1, j2 = make_job(), make_job()
    _finish(db, j1, now, objects, patch="a" * 64)
    _finish(db, j2, now, objects, patch="a" * 64)
    store.record_evidence(db, j1, "a" * 64, "screen", "pass", {"visible": "5/5"}, "ev")
    (s2,) = store.build_view(db, j2, make_task(), now, objects=objects).sessions
    assert s2.patch_digest == "a" * 64 and s2.screen_verdict is None
    (s1,) = store.build_view(db, j1, make_task(), now, objects=objects).sessions
    assert s1.screen_verdict == "pass"


# ---- grade task ----

def test_open_grade_task_is_idempotent_until_lost(db, make_job, now):
    job = make_job()
    store.set_state(db, job, "open", "grading")
    t1 = store.open_grade_task(db, job, "f" * 64)
    assert store.open_grade_task(db, job, "f" * 64) == t1  # retry after a crash: same task
    row = db.execute("SELECT kind, parent_digest, state FROM tasks WHERE id = %s", (t1,)).fetchone()
    assert row == {"kind": "grade", "parent_digest": "f" * 64, "state": "ready"}
    d = dispatch(db, t1, "grader", 0, now)
    assert store.open_grade_task(db, job, "f" * 64) == t1  # leased: still the same task
    fence(db, d.attempt_id, "lost")
    t2 = store.open_grade_task(db, job, "f" * 64)
    assert t2 != t1


def test_open_grade_task_needs_grading(db, make_job):
    with pytest.raises(ValueError):
        store.open_grade_task(db, make_job(), "f" * 64)


# ---- running attempts ----

def test_running_attempts(db, make_job, now):
    a, b = make_job(), make_job()
    da, db_ = _explore(db, a, now), _explore(db, b, now)
    fence(db, _explore(db, a, now).attempt_id, "x")
    rows = store.running_attempts(db)
    assert {r["id"] for r in rows} == {da.attempt_id, db_.attempt_id}
    only_a = store.running_attempts(db, a)
    assert [r["id"] for r in only_a] == [da.attempt_id]
    assert only_a[0]["kind"] == "explore" and only_a[0]["job_id"] == a
    assert only_a[0]["epoch"] == 1 and only_a[0]["task_id"] == da.task_id


# ---- finish_session ----

def test_finish_session_with_patch(db, make_job, now):
    job = make_job()
    d = _explore(db, job, now, parent="p" * 64)
    result = {"ended_by": "completed", "cli_ok": True, "exit_code": 0}
    assert store.finish_session(db, d.attempt_id, d.epoch, "p" * 64, "a" * 64, "h" * 64, result, now)
    row = db.execute("SELECT state, output_digest, result FROM attempts WHERE id = %s",
                     (d.attempt_id,)).fetchone()
    assert row["state"] == "succeeded" and row["output_digest"] == "a" * 64
    assert row["result"]["ended_by"] == "completed" and row["result"]["handoff_digest"] == "h" * 64


def test_finish_session_without_patch_still_finishes(db, make_job, now):
    job = make_job()
    d = _explore(db, job, now)
    assert store.finish_session(db, d.attempt_id, d.epoch, None, None, None,
                                {"ended_by": "timeout", "cli_ok": False}, now)
    row = db.execute("SELECT state, output_digest FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row == {"state": "succeeded", "output_digest": ""}
    assert db.execute("SELECT state FROM tasks WHERE id = %s", (d.task_id,)).fetchone()["state"] == "done"


def test_finish_session_orphan_stores_result_and_fences(db, make_job, now):
    job = make_job()
    d = _explore(db, job, now, parent="p" * 64)
    # wrong parent: CAS fails -> orphan; the attempt is fenced so it does not look running forever
    assert not store.finish_session(db, d.attempt_id, d.epoch, "x" * 64, "a" * 64, None,
                                    {"ended_by": "completed", "cli_ok": True}, now)
    row = db.execute("SELECT state, output_digest, result FROM attempts WHERE id = %s",
                     (d.attempt_id,)).fetchone()
    assert row["state"] == "lost" and row["output_digest"] is None
    assert row["result"]["ended_by"] == "completed" and row["result"]["orphan"] is True
    assert store.running_attempts(db, job) == []
    # already-fenced attempt: still an orphan, result still stored
    d2 = _explore(db, job, now)
    fence(db, d2.attempt_id, "lease_expired")
    assert not store.finish_session(db, d2.attempt_id, d2.epoch, None, "b" * 64, None,
                                    {"ended_by": "lease_lost", "cli_ok": False}, now)
    assert db.execute("SELECT result FROM attempts WHERE id = %s",
                      (d2.attempt_id,)).fetchone()["result"]["ended_by"] == "lease_lost"


def test_finish_session_unknown_attempt(db, now):
    assert not store.finish_session(db, uuid4(), 1, None, None, None, {}, now)


def test_finish_session_after_job_left_open_is_orphan(db, make_job, now):
    job = make_job()
    d = _explore(db, job, now)
    store.set_state(db, job, "open", "settling")
    assert not store.finish_session(db, d.attempt_id, d.epoch, None, "a" * 64, None, {"ended_by": "completed"}, now)


# ---- build_view ----

def _finish(db, job, now, objects, parent=None, patch=None, handoff="", result=None, charge=0, ref="r"):
    d = _explore(db, job, now, parent=parent)
    if charge:
        ledger.charge(db, job, d.attempt_id, charge, ref)
    hd = None
    if handoff:
        hd = objects.put(handoff.encode())
        store.put_artifact(db, job, hd, "handoff", [], d.attempt_id)
    if patch is not None:
        store.put_artifact(db, job, patch, "patch", [parent] if parent else [], d.attempt_id)
    store.finish_session(db, d.attempt_id, d.epoch, parent, patch, hd,
                         result or {"ended_by": "completed", "cli_ok": True}, now)
    return d


def test_build_view_fills_every_field(db, make_job, now, tmp_path):
    objects = ObjectStore(tmp_path / "objects")
    job = make_job(cap=5_000_000, reserve=1_000_000)
    db.execute("UPDATE jobs SET settings = %s WHERE id = %s",
               ('{"max_sessions": 6, "session_timeout_s": 300}', job))
    store.record_baseline(db, job, BaselineRecord(True, 3.0, 5))

    s1 = _finish(db, job, now, objects, patch="a" * 64, handoff="tried X", charge=120_000)
    store.record_evidence(db, job, "a" * 64, "screen", "fail", {"visible": "1/5"}, "ev")
    store.record_evidence(db, job, "a" * 64, "screen", "pass", {"visible": "5/5"}, "ev")  # latest wins
    store.record_evidence(db, job, "a" * 64, "final", "fail", {}, "ev")                   # not a screen
    s2 = _finish(db, job, now + timedelta(seconds=1), objects, parent="a" * 64, patch=None,
                 result={"ended_by": "timeout", "cli_ok": False}, charge=50_000)
    lost = _explore(db, job, now)
    ledger.charge(db, job, lost.attempt_id, 30_000, "l")
    fence(db, lost.attempt_id, "lease_expired")
    running = _explore(db, job, now)

    view = store.build_view(db, job, make_task(), now, objects=objects)
    assert isinstance(view, JobView)
    assert view.job_id == job and view.kind == "bugfix" and view.prompt == "Fix the bug."
    assert view.perf_pairs == 0
    assert (view.cap_micros, view.grading_reserve_micros) == (5_000_000, 1_000_000)
    assert view.committed_micros == ledger.committed(db, job)
    assert view.deadline == store.job_row(db, job)["deadline"] and view.now == now
    assert (view.max_sessions, view.session_timeout_s) == (6, 300)
    assert view.baseline == BaselineRecord(True, 3.0, 5)
    assert view.running_attempts == 1
    assert view.cancel_requested is False
    assert view.sessions == (
        SessionRecord(attempt_id=s1.attempt_id, parent_digest=None, patch_digest="a" * 64,
                      handoff="tried X", ended_by="completed", cli_ok=True, cost_micros=120_000,
                      screen_verdict="pass", screen_metrics={"visible": "5/5"}, lost=False),
        SessionRecord(attempt_id=s2.attempt_id, parent_digest="a" * 64, patch_digest=None,
                      handoff="", ended_by="timeout", cli_ok=False, cost_micros=50_000,
                      screen_verdict=None, screen_metrics={}, lost=False),
        SessionRecord(attempt_id=lost.attempt_id, parent_digest=None, patch_digest=None,
                      handoff="", ended_by="lease_lost", cli_ok=False, cost_micros=30_000,
                      screen_verdict=None, screen_metrics={}, lost=True),
    )
    assert running.attempt_id not in {s.attempt_id for s in view.sessions}


def test_build_view_defaults_and_perf(db, make_job, now):
    job = make_job()
    store.request_cancel(db, job, now)
    view = store.build_view(db, job, make_task("perf", pairs=12, max_sessions=3, session_timeout_s=600), now)
    assert view.kind == "perf" and view.perf_pairs == 12
    assert (view.max_sessions, view.session_timeout_s) == (3, 600)
    assert view.baseline is None and view.sessions == () and view.running_attempts == 0
    assert view.cancel_requested is True
    assert view.committed_micros == 1_000_000  # the reserve


def test_build_view_same_patch_twice_and_grade_attempts_excluded(db, make_job, now, tmp_path):
    """A session that changes nothing from its parent reproduces the parent's patch digest;
    it must still show that patch. Grade attempts are not sessions."""
    objects = ObjectStore(tmp_path / "o")
    job = make_job()
    _finish(db, job, now, objects, patch="a" * 64, handoff="same")
    s2 = _finish(db, job, now, objects, parent="a" * 64, patch="a" * 64, handoff="same")
    store.set_state(db, job, "open", "grading")
    dispatch(db, store.open_grade_task(db, job, "a" * 64), "grader", 0, now)
    view = store.build_view(db, job, make_task(), now, objects=objects)
    assert len(view.sessions) == 2
    assert view.sessions[1].attempt_id == s2.attempt_id
    assert view.sessions[1].patch_digest == "a" * 64 and view.sessions[1].handoff == "same"
    assert view.running_attempts == 0


def test_build_view_orphan_patch_never_counts(db, make_job, now, tmp_path):
    objects = ObjectStore(tmp_path / "o")
    job = make_job()
    d = _explore(db, job, now)
    fence(db, d.attempt_id, "lease_expired")
    store.put_artifact(db, job, "o" * 64, "patch", [], d.attempt_id)  # orphan kept for debugging
    store.finish_session(db, d.attempt_id, d.epoch, None, "o" * 64, None,
                         {"ended_by": "completed", "cli_ok": True}, now)
    (s,) = store.build_view(db, job, make_task(), now, objects=objects).sessions
    assert s.lost and s.patch_digest is None and s.ended_by == "completed"
