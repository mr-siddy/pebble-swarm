from datetime import timedelta

import pytest

from swarm import ledger
from swarm.db import connect
from swarm.jobs import add_task
from swarm.leases import hash_token
from swarm.scheduler import DispatchRefused, dispatch


def _set_state(db, job, state):
    outcome = "cancelled" if state == "closed" else None
    db.execute("UPDATE jobs SET state = %s, outcome = %s WHERE id = %s", (state, outcome, job))


def test_dispatch_creates_attempt_hold_and_event(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    task = add_task(db, job, "explore")
    d = dispatch(db, task, "claude", 1_500_000, now)
    assert d.epoch == 1 and d.hold_micros == 1_500_000
    assert d.lease_expires_at == now + timedelta(seconds=90)
    attempt = db.execute("SELECT * FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert attempt["state"] == "running"
    assert attempt["lease_token_hash"] == hash_token(d.token)
    assert d.token not in str(attempt)  # plaintext token never stored
    assert db.execute("SELECT state, epoch FROM tasks WHERE id = %s", (task,)).fetchone() == {
        "state": "leased", "epoch": 1}
    assert ledger.remaining(db, job, d.attempt_id) == 1_500_000
    assert ledger.committed(db, job) == 2_500_000
    events = db.execute("SELECT topic, payload FROM outbox ORDER BY id").fetchall()
    assert [e["topic"] for e in events] == ["job.created", "attempt.start"]
    assert events[1]["payload"]["hold_micros"] == 1_500_000


def test_money_rule_protects_grading_reserve(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    dispatch(db, add_task(db, job, "explore"), "claude", 3_000_000, now)
    with pytest.raises(DispatchRefused) as e:
        dispatch(db, add_task(db, job, "explore"), "claude", 1_000_001, now)
    assert e.value.reason == "budget"
    dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)  # exactly fits
    assert ledger.committed(db, job) == 5_000_000


def test_refusal_changes_nothing(db, make_job, now):
    job = make_job(cap=2_000_000, reserve=1_000_000)
    task = add_task(db, job, "explore")
    before = db.execute("SELECT count(*) AS n FROM ledger").fetchone()["n"]
    with pytest.raises(DispatchRefused):
        dispatch(db, task, "claude", 5_000_000, now)
    assert db.execute("SELECT count(*) AS n FROM ledger").fetchone()["n"] == before
    assert db.execute("SELECT count(*) AS n FROM attempts").fetchone()["n"] == 0
    assert db.execute("SELECT state, epoch FROM tasks WHERE id = %s", (task,)).fetchone() == {
        "state": "ready", "epoch": 0}


def test_grade_task_moves_reserve_to_attempt(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    dispatch(db, add_task(db, job, "explore"), "claude", 4_000_000, now)  # budget now full
    _set_state(db, job, "grading")
    d = dispatch(db, add_task(db, job, "grade"), "grader", 0, now)
    assert d.hold_micros == 1_000_000
    assert ledger.remaining(db, job, None) == 0
    assert ledger.remaining(db, job, d.attempt_id) == 1_000_000
    assert ledger.committed(db, job) == 5_000_000
    with pytest.raises(DispatchRefused) as e:
        dispatch(db, add_task(db, job, "grade"), "grader", 0, now)
    assert e.value.reason == "no_grading_reserve"


def test_negative_hold_is_refused(db, make_job, now):
    job = make_job()
    task = add_task(db, job, "explore")
    before = db.execute("SELECT count(*) AS n FROM ledger").fetchone()["n"]
    with pytest.raises(DispatchRefused) as e:
        dispatch(db, task, "claude", -1, now)
    assert e.value.reason == "invalid_hold"
    assert db.execute("SELECT count(*) AS n FROM ledger").fetchone()["n"] == before
    assert db.execute("SELECT count(*) AS n FROM attempts").fetchone()["n"] == 0
    _set_state(db, job, "grading")
    d = dispatch(db, add_task(db, job, "grade"), "grader", -1, now)  # grade tasks ignore hold_micros
    assert d.hold_micros == 1_000_000


@pytest.mark.parametrize("setup,reason", [
    ("closed", "job_not_open"),
    ("leased", "task_not_ready"),
    ("late", "deadline_passed"),
])
def test_refusal_reasons(db, make_job, now, setup, reason):
    job = make_job()
    task = add_task(db, job, "explore")
    when = now
    if setup == "closed":
        db.execute("UPDATE jobs SET state = 'closed', outcome = 'cancelled' WHERE id = %s", (job,))
    elif setup == "leased":
        dispatch(db, task, "claude", 100, now)
    else:
        when = now + timedelta(hours=1)
    with pytest.raises(DispatchRefused) as e:
        dispatch(db, task, "claude", 100, when)
    assert e.value.reason == reason


def test_concurrent_dispatch_of_same_task(db, make_job, now):
    from tests.conftest import TEST_DATABASE_URL

    job = make_job()
    task = add_task(db, job, "explore")
    other = connect(TEST_DATABASE_URL)
    try:
        with other.transaction():
            other.execute("SELECT id FROM tasks WHERE id = %s FOR UPDATE", (task,))
            with pytest.raises(DispatchRefused) as e:
                dispatch(db, task, "claude", 100, now)
            assert e.value.reason == "task_busy"
    finally:
        other.close()
    dispatch(db, task, "claude", 100, now)  # free again once the other session commits


@pytest.mark.parametrize("kind", ["baseline", "explore", "grade"])
@pytest.mark.parametrize("state", ["open", "grading", "settling", "closed"])
def test_dispatch_state_rules(db, make_job, now, kind, state):
    """Decision 1: grade tasks dispatch only while grading; every other kind only while open."""
    job = make_job()
    task = add_task(db, job, kind)
    _set_state(db, job, state)
    allowed = state == ("grading" if kind == "grade" else "open")
    if allowed:
        d = dispatch(db, task, "claude", 100, now)
        assert db.execute("SELECT state FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()["state"] == "running"
        return
    before = db.execute("SELECT count(*) AS n FROM ledger").fetchone()["n"]
    with pytest.raises(DispatchRefused) as e:
        dispatch(db, task, "claude", 100, now)
    assert e.value.reason == ("job_not_grading" if kind == "grade" else "job_not_open")
    assert db.execute("SELECT count(*) AS n FROM ledger").fetchone()["n"] == before
    assert db.execute("SELECT state, epoch FROM tasks WHERE id = %s", (task,)).fetchone() == {
        "state": "ready", "epoch": 0}
