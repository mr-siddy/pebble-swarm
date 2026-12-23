"""The plan's 'one failure, end to end' scenario at the foundation level."""
from datetime import timedelta

from swarm import ledger
from swarm.jobs import add_task
from swarm.leases import complete, requeue, resolve_token, sweep
from swarm.scheduler import dispatch


def test_lost_worker_retry_grade_and_settle(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    task = add_task(db, job, "explore")

    # Lease 1 starts, spends, then stops reporting.
    first = dispatch(db, task, "claude", 2_000_000, now)
    ledger.charge(db, job, first.attempt_id, 700_000, "req-a")
    t1 = now + timedelta(seconds=120)
    assert sweep(db, t1) == [first.attempt_id]
    assert resolve_token(db, first.token, t1) is None
    # Its uncertain bill stays held until reconciled; then the rest is released.
    assert ledger.remaining(db, job, first.attempt_id) == 1_300_000
    ledger.release_remaining(db, job, first.attempt_id)

    # Lease 2 resumes only because a second hold fits.
    assert requeue(db, task)
    second = dispatch(db, task, "codex", 2_000_000, t1)
    ledger.charge(db, job, second.attempt_id, 900_000, "req-b")
    assert not complete(db, first.attempt_id, first.epoch, "a" * 64, None, t1)  # late, ignored
    assert complete(db, second.attempt_id, second.epoch, "b" * 64, None, t1)
    ledger.release_remaining(db, job, second.attempt_id)

    # Freeze: the job enters grading; grade from the reserve, then settle.
    db.execute("UPDATE jobs SET state = 'grading' WHERE id = %s", (job,))
    grade = dispatch(db, add_task(db, job, "grade", parent_digest="b" * 64), "grader", 0, t1)
    ledger.charge(db, job, grade.attempt_id, 250_000, "grade-1")
    assert complete(db, grade.attempt_id, grade.epoch, "r" * 64, "b" * 64, t1)
    ledger.release_remaining(db, job, grade.attempt_id)

    t = ledger.totals(db, job)
    assert t.charges == 700_000 + 900_000 + 250_000
    assert t.absorbed == 0
    assert t.committed == t.charges  # nothing left held
    assert ledger.check_invariants(db, job, settled=True) == []
