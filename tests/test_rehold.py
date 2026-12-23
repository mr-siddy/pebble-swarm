"""Decision 3: a lost grade attempt's reserve is re-held for a second grade attempt."""
import pytest

from swarm import ledger
from swarm.jobs import add_task
from swarm.leases import complete, fence
from swarm.scheduler import DispatchRefused, dispatch


def _to_grading(db, job):
    db.execute("UPDATE jobs SET state = 'grading' WHERE id = %s", (job,))


def _sound(db, job):
    assert ledger.check_invariants(db, job) == []
    t = ledger.totals(db, job)
    cap = db.execute("SELECT cap_micros FROM jobs WHERE id = %s", (job,)).fetchone()["cap_micros"]
    assert t.committed <= cap and t.charges <= cap


def test_lost_grade_attempt_rehold_and_second_grade(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    explore = dispatch(db, add_task(db, job, "explore"), "claude", 4_000_000, now)  # budget full
    ledger.charge(db, job, explore.attempt_id, 3_000_000, "r1")
    ledger.release_remaining(db, job, explore.attempt_id)
    _to_grading(db, job)
    _sound(db, job)

    first = dispatch(db, add_task(db, job, "grade", parent_digest="p" * 64), "grader", 0, now)
    assert first.hold_micros == 1_000_000
    ledger.charge(db, job, first.attempt_id, 200_000, "grade")
    _sound(db, job)

    assert fence(db, first.attempt_id, "lease_expired")
    # The lost attempt still holds 800k: re-holding now would hold the reserve twice.
    with pytest.raises(ledger.ReserveRefused) as e:
        ledger.rehold_reserve(db, job, 2)
    assert e.value.reason == "grade_hold_open"
    _sound(db, job)

    assert ledger.release_remaining(db, job, first.attempt_id) == 800_000
    ledger.rehold_reserve(db, job, 2)
    ledger.rehold_reserve(db, job, 2)  # idempotent
    assert ledger.remaining(db, job, None) == 1_000_000
    ref = db.execute(
        "SELECT ref FROM ledger WHERE job_id = %s AND attempt_id IS NULL AND entry_type = 'hold' "
        "ORDER BY id DESC LIMIT 1", (job,)).fetchone()["ref"]
    assert ref == "grading_reserve:2"
    _sound(db, job)

    second = dispatch(db, add_task(db, job, "grade", parent_digest="p" * 64), "grader", 0, now)
    assert second.hold_micros == 1_000_000
    assert ledger.remaining(db, job, None) == 0
    _sound(db, job)
    ledger.charge(db, job, second.attempt_id, 300_000, "grade")
    assert complete(db, second.attempt_id, second.epoch, "r" * 64, "p" * 64, now)
    ledger.release_remaining(db, job, second.attempt_id)

    t = ledger.totals(db, job)
    assert t.charges == 3_000_000 + 200_000 + 300_000
    assert t.committed == t.charges
    assert ledger.check_invariants(db, job, settled=True) == []


def test_rehold_refused_while_reserve_still_held(db, make_job, now):
    job = make_job()
    _to_grading(db, job)
    with pytest.raises(ledger.ReserveRefused) as e:
        ledger.rehold_reserve(db, job, 2)
    assert e.value.reason == "reserve_held"


def test_rehold_refused_outside_grading(db, make_job, now):
    job = make_job()
    with pytest.raises(ledger.ReserveRefused) as e:
        ledger.rehold_reserve(db, job, 2)
    assert e.value.reason == "job_not_grading"


def test_rehold_respects_money_rule(db, make_job, now):
    """Cap 2M, reserve 1M: the first grade attempt spends 600k, explore committed 1M,
    so a fresh 1M reserve would make committed 2.6M > cap."""
    job = make_job(cap=2_000_000, reserve=1_000_000)
    explore = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    ledger.charge(db, job, explore.attempt_id, 1_000_000, "r1")
    _to_grading(db, job)
    first = dispatch(db, add_task(db, job, "grade"), "grader", 0, now)
    ledger.charge(db, job, first.attempt_id, 600_000, "grade")
    fence(db, first.attempt_id, "lost")
    ledger.release_remaining(db, job, first.attempt_id)
    with pytest.raises(ledger.ReserveRefused) as e:
        ledger.rehold_reserve(db, job, 2)
    assert e.value.reason == "budget"
    with pytest.raises(DispatchRefused) as d:
        dispatch(db, add_task(db, job, "grade"), "grader", 0, now)
    assert d.value.reason == "no_grading_reserve"
    _sound(db, job)


@pytest.mark.parametrize("n", [0, 1, -3])
def test_rehold_generation_must_be_at_least_two(db, make_job, n):
    with pytest.raises(ValueError):
        ledger.rehold_reserve(db, make_job(), n)


def test_third_grade_attempt_after_second_rehold(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    _to_grading(db, job)
    for n in (2, 3):
        d = dispatch(db, add_task(db, job, "grade"), "grader", 0, now)
        fence(db, d.attempt_id, "lost")
        ledger.release_remaining(db, job, d.attempt_id)
        ledger.rehold_reserve(db, job, n)
        _sound(db, job)
    last = dispatch(db, add_task(db, job, "grade"), "grader", 0, now)
    assert last.hold_micros == 1_000_000
    ledger.release_remaining(db, job, last.attempt_id)
    assert ledger.check_invariants(db, job, settled=True) == []
