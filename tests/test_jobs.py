from dataclasses import replace
from datetime import timedelta, timezone
from uuid import uuid4

import pytest

from swarm import ledger
from swarm.jobs import (
    IdempotencyConflict, InvalidJob, JobSpec, add_task, create_job, get_job, request_cancel,
)


@pytest.fixture
def spec(now):
    return JobSpec(
        tenant="t1", task_digest="d" * 64, agent="claude", auth_mode="api",
        rate_card_version="v1", cap_micros=5_000_000, grading_reserve_micros=1_000_000,
        deadline=now + timedelta(minutes=30), idempotency_key="k1",
    )


def test_create_job_holds_reserve_and_queues_baseline(db, spec, now):
    job_id, created = create_job(db, spec, now)
    assert created
    assert get_job(db, job_id)["state"] == "open"
    assert ledger.remaining(db, job_id, None) == 1_000_000
    tasks = db.execute("SELECT kind, state FROM tasks WHERE job_id = %s", (job_id,)).fetchall()
    assert tasks == [{"kind": "baseline", "state": "ready"}]
    topics = [r["topic"] for r in db.execute("SELECT topic FROM outbox").fetchall()]
    assert topics == ["job.created"]


def test_same_key_same_content_returns_existing(db, spec, now):
    first, _ = create_job(db, spec, now)
    again, created = create_job(db, spec, now)
    assert (again, created) == (first, False)
    assert ledger.totals(db, first).holds == 1_000_000  # reserve not held twice


def test_same_key_different_content_conflicts(db, spec, now):
    create_job(db, spec, now)
    with pytest.raises(IdempotencyConflict):
        create_job(db, replace(spec, cap_micros=6_000_000), now)


@pytest.mark.parametrize("change", [
    {"agent": "gpt"}, {"auth_mode": "cookie"}, {"cap_micros": 0},
    {"grading_reserve_micros": 5_000_000}, {"grading_reserve_micros": 0},
    {"grading_reserve_micros": -1},
])
def test_invalid_jobs_rejected(db, spec, now, change):
    with pytest.raises(InvalidJob):
        create_job(db, replace(spec, **change), now)


def test_deadline_must_be_future(db, spec, now):
    with pytest.raises(InvalidJob):
        create_job(db, replace(spec, deadline=now), now)


def test_add_task(db, spec, now):
    job_id, _ = create_job(db, spec, now)
    task_id = add_task(db, job_id, "explore", parent_digest="p" * 64)
    row = db.execute("SELECT kind, parent_digest, epoch FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == {"kind": "explore", "parent_digest": "p" * 64, "epoch": 0}
    with pytest.raises(ValueError):
        add_task(db, job_id, "dance")


def test_retry_after_deadline_returns_existing_job(db, spec, now):
    first, _ = create_job(db, spec, now)
    again, created = create_job(db, spec, spec.deadline + timedelta(hours=1))
    assert (again, created) == (first, False)


def test_same_deadline_in_another_time_zone_is_same_job(db, spec, now):
    first, _ = create_job(db, spec, now)
    shifted = replace(spec, deadline=spec.deadline.astimezone(timezone(timedelta(hours=5))))
    assert shifted.content_digest() == spec.content_digest()
    assert create_job(db, shifted, now) == (first, False)


def test_get_job_unknown_returns_none(db):
    assert get_job(db, uuid4()) is None


def test_new_optional_fields_do_not_change_old_digests(spec):
    # Pinned value: a spec without task_path/model/settings hashes exactly as it did in 1c.
    import hashlib, json
    d = {"tenant": "t1", "task_digest": "d" * 64, "agent": "claude", "auth_mode": "api",
         "rate_card_version": "v1", "cap_micros": 5_000_000, "grading_reserve_micros": 1_000_000,
         "deadline": spec.deadline.astimezone(timezone.utc).isoformat(), "strategy": "restarted_solo"}
    assert spec.content_digest() == hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize("change", [
    {"task_path": "/tasks/x"}, {"model": "claude-x"}, {"settings": {"max_sessions": 3}},
])
def test_new_optional_fields_count_in_digest_when_set(spec, change):
    assert replace(spec, **change).content_digest() != spec.content_digest()


def test_create_job_stores_task_path_model_settings(db, spec, now):
    full = replace(spec, task_path="/tasks/x", model="claude-x",
                   settings={"max_sessions": 3, "grade_micros_per_second": 0})
    job_id, _ = create_job(db, full, now)
    row = get_job(db, job_id)
    assert (row["task_path"], row["model"]) == ("/tasks/x", "claude-x")
    assert row["settings"] == {"max_sessions": 3, "grade_micros_per_second": 0}
    assert create_job(db, full, now) == (job_id, False)
    with pytest.raises(IdempotencyConflict):
        create_job(db, replace(full, model="other"), now)


def test_create_job_defaults_for_new_fields(db, spec, now):
    row = get_job(db, create_job(db, spec, now)[0])
    assert (row["task_path"], row["model"], row["settings"]) == (None, None, {})
    assert row["cancel_requested_at"] is None


def test_request_cancel(db, spec, now):
    job_id, _ = create_job(db, spec, now)
    assert request_cancel(db, job_id, now)
    assert get_job(db, job_id)["cancel_requested_at"] == now
    later = now + timedelta(seconds=5)
    assert request_cancel(db, job_id, later)  # repeat: still requested, first time kept
    assert get_job(db, job_id)["cancel_requested_at"] == now
    topics = [r["topic"] for r in db.execute("SELECT topic FROM outbox ORDER BY id").fetchall()]
    assert topics == ["job.created", "job.cancel_requested"]


def test_request_cancel_unknown_or_closed(db, spec, now):
    assert not request_cancel(db, uuid4(), now)
    job_id, _ = create_job(db, spec, now)
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'accepted' WHERE id = %s", (job_id,))
    assert not request_cancel(db, job_id, now)
    assert get_job(db, job_id)["cancel_requested_at"] is None
