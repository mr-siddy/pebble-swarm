from datetime import timedelta

import pytest

from swarm import ledger
from swarm.jobs import add_task
from swarm.leases import complete, fence, renew, requeue, resolve_token, sweep
from swarm.scheduler import dispatch


def _dispatch(db, make_job, now, parent=None):
    job = make_job()
    task = add_task(db, job, "explore", parent_digest=parent)
    return job, task, dispatch(db, task, "claude", 1_000_000, now)


def test_resolve_token(db, make_job, now):
    _, _, d = _dispatch(db, make_job, now)
    lease = resolve_token(db, d.token, now)
    assert lease.attempt_id == d.attempt_id and lease.epoch == 1
    assert resolve_token(db, "wrong", now) is None
    assert resolve_token(db, d.token, d.lease_expires_at) is None  # expired


def test_renew_extends_only_live_leases(db, make_job, now):
    _, _, d = _dispatch(db, make_job, now)
    later = now + timedelta(seconds=60)
    assert renew(db, d.attempt_id, later)
    assert resolve_token(db, d.token, now + timedelta(seconds=120)) is not None
    assert not renew(db, d.attempt_id, now + timedelta(seconds=1000))  # already expired


def test_fence_revokes_authority_but_keeps_hold(db, make_job, now):
    job, task, d = _dispatch(db, make_job, now)
    assert fence(db, d.attempt_id, "test")
    assert resolve_token(db, d.token, now) is None
    assert not renew(db, d.attempt_id, now)
    row = db.execute("SELECT state, epoch FROM tasks WHERE id = %s", (task,)).fetchone()
    assert row == {"state": "interrupted", "epoch": 2}
    assert ledger.remaining(db, job, d.attempt_id) == 1_000_000  # held until reconciled
    assert not fence(db, d.attempt_id, "again")  # idempotent


def test_late_result_from_fenced_attempt_never_counts(db, make_job, now):
    _, task, old = _dispatch(db, make_job, now)
    fence(db, old.attempt_id, "lease_expired")
    assert requeue(db, task)
    new = dispatch(db, task, "claude", 500_000, now)
    assert new.epoch == 3
    assert not complete(db, old.attempt_id, old.epoch, "a" * 64, None, now)
    assert complete(db, new.attempt_id, new.epoch, "b" * 64, None, now)
    row = db.execute("SELECT state, output_digest FROM attempts WHERE id = %s", (new.attempt_id,)).fetchone()
    assert row == {"state": "succeeded", "output_digest": "b" * 64}
    assert db.execute("SELECT state FROM tasks WHERE id = %s", (task,)).fetchone()["state"] == "done"


def test_complete_checks_expiry_job_and_parent(db, make_job, now):
    job, _, d = _dispatch(db, make_job, now, parent="p" * 64)
    assert not complete(db, d.attempt_id, d.epoch, "o" * 64, "x" * 64, now)  # wrong parent
    assert not complete(db, d.attempt_id, d.epoch, "o" * 64, "p" * 64, d.lease_expires_at)  # expired
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'cancelled' WHERE id = %s", (job,))
    assert not complete(db, d.attempt_id, d.epoch, "o" * 64, "p" * 64, now)  # job closed
    db.execute("UPDATE jobs SET state = 'open', outcome = NULL WHERE id = %s", (job,))
    assert complete(db, d.attempt_id, d.epoch, "o" * 64, "p" * 64, now)
    assert not complete(db, d.attempt_id, d.epoch, "o" * 64, "p" * 64, now)  # only once


def test_sweep_fences_expired_and_idle(db, make_job, now):
    _, _, expired = _dispatch(db, make_job, now)
    _, _, idle = _dispatch(db, make_job, now)
    _, _, healthy = _dispatch(db, make_job, now)
    later = now + timedelta(seconds=700)
    # idle: lease still valid but no progress since dispatch; healthy: valid lease and recent progress
    db.execute("UPDATE attempts SET lease_expires_at = %s WHERE id = ANY(%s)",
               (later + timedelta(seconds=60), [idle.attempt_id, healthy.attempt_id]))
    db.execute("UPDATE attempts SET last_progress_at = %s WHERE id = %s",
               (later - timedelta(seconds=5), healthy.attempt_id))
    fenced = set(sweep(db, later, idle_timeout_s=600))
    assert fenced == {expired.attempt_id, idle.attempt_id}
    reasons = [r["payload"]["reason"] for r in db.execute(
        "SELECT payload FROM outbox WHERE topic = 'attempt.lost' ORDER BY id").fetchall()]
    assert sorted(reasons) == ["idle", "lease_expired"]


@pytest.mark.parametrize("kind", ["baseline", "explore", "grade"])
@pytest.mark.parametrize("state", ["open", "grading", "settling", "closed"])
def test_complete_state_rules(db, make_job, now, kind, state):
    """Decision 1: a grade attempt completes only while grading; every other kind only while open."""
    job = make_job()
    task = add_task(db, job, kind)
    db.execute("UPDATE jobs SET state = %s WHERE id = %s", ("grading" if kind == "grade" else "open", job))
    d = dispatch(db, task, "claude", 100, now)
    outcome = "cancelled" if state == "closed" else None
    db.execute("UPDATE jobs SET state = %s, outcome = %s WHERE id = %s", (state, outcome, job))
    allowed = state == ("grading" if kind == "grade" else "open")
    assert complete(db, d.attempt_id, d.epoch, "o" * 64, None, now) is allowed
    row = db.execute("SELECT state FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row["state"] == ("succeeded" if allowed else "running")


@pytest.mark.parametrize("state", ["grading", "settling", "closed"])
def test_resolve_token_still_requires_open(db, make_job, now, state):
    _, _, d = _dispatch(db, make_job, now)
    job = d.job_id
    outcome = "cancelled" if state == "closed" else None
    db.execute("UPDATE jobs SET state = %s, outcome = %s WHERE id = %s", (state, outcome, job))
    assert resolve_token(db, d.token, now) is None
