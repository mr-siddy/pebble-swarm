from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from swarm import ledger
from swarm.db import connect
from tests.conftest import TEST_DATABASE_URL


def test_hold_charge_release(db, seed_job, seed_attempt):
    job = seed_job(cap=5_000_000)
    att = seed_attempt(job)
    ledger.hold(db, job, att, 2_000_000)
    assert ledger.remaining(db, job, att) == 2_000_000
    assert ledger.charge(db, job, att, 500_000, "req-1") == ledger.ChargeResult(500_000, 0)
    assert ledger.remaining(db, job, att) == 1_500_000
    assert ledger.committed(db, job) == 2_000_000
    assert ledger.release_remaining(db, job, att) == 1_500_000
    assert ledger.remaining(db, job, att) == 0
    assert ledger.committed(db, job) == 500_000
    assert ledger.check_invariants(db, job, settled=True) == []


def test_overrun_is_absorbed_not_charged(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    ledger.hold(db, job, att, 1_000)
    assert ledger.charge(db, job, att, 1_500, "req-1") == ledger.ChargeResult(1_000, 500)
    assert ledger.charge(db, job, att, 10, "req-2") == ledger.ChargeResult(0, 10)
    t = ledger.totals(db, job)
    assert (t.charges, t.absorbed) == (1_000, 510)


def test_charge_and_release_are_idempotent(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    ledger.hold(db, job, att, 1_000)
    ledger.hold(db, job, att, 1_000)  # duplicate hold ignored
    first = ledger.charge(db, job, att, 300, "req-1")
    again = ledger.charge(db, job, att, 300, "req-1")
    assert first == again == ledger.ChargeResult(300, 0)
    assert ledger.release_remaining(db, job, att) == 700
    assert ledger.release_remaining(db, job, att) == 0
    assert ledger.totals(db, job).charges == 300


def test_hold_with_different_amount_raises(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    ledger.hold(db, job, att, 1_000)
    ledger.hold(db, job, att, 1_000)  # same amount: idempotent
    with pytest.raises(ValueError):
        ledger.hold(db, job, att, 2_000)
    ledger.hold(db, job, None, 500)
    with pytest.raises(ValueError):
        ledger.hold(db, job, None, 600)
    assert ledger.totals(db, job).holds == 1_500


def test_reserve_account(db, seed_job):
    job = seed_job(cap=5_000_000, reserve=1_000_000)
    ledger.hold(db, job, None, 1_000_000)
    assert ledger.remaining(db, job, None) == 1_000_000
    assert ledger.committed(db, job) == 1_000_000
    assert ledger.release_remaining(db, job, None) == 1_000_000
    assert ledger.committed(db, job) == 0


def test_invariants_flag_open_holds(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    ledger.hold(db, job, att, 100)
    assert ledger.check_invariants(db, job) == []
    assert any("open hold" in p for p in ledger.check_invariants(db, job, settled=True))


def test_same_ref_in_two_attempts_is_charged_twice(db, seed_job, seed_attempt):
    job = seed_job()
    a, b = seed_attempt(job), seed_attempt(job)
    ledger.hold(db, job, a, 1_000)
    ledger.hold(db, job, b, 1_000)
    assert ledger.charge(db, job, a, 300, "req-1") == ledger.ChargeResult(300, 0)
    assert ledger.charge(db, job, b, 400, "req-1") == ledger.ChargeResult(400, 0)
    assert ledger.remaining(db, job, a) == 700
    assert ledger.remaining(db, job, b) == 600
    assert ledger.totals(db, job).charges == 700


def test_attempt_from_another_job_is_rejected(db, seed_job, seed_attempt):
    job, other = seed_job(), seed_job()
    att = seed_attempt(other)
    ledger.hold(db, other, att, 1_000)
    with pytest.raises(ValueError):
        ledger.hold(db, job, att, 1_000)
    with pytest.raises(ValueError):
        ledger.charge(db, job, att, 10, "req-1")
    with pytest.raises(ValueError):
        ledger.release_remaining(db, job, att)
    assert ledger.totals(db, job) == ledger.Totals(0, 0, 0, 0)


def test_unknown_job_reserve_is_rejected(db):
    with pytest.raises(LookupError):
        ledger.hold(db, uuid4(), None, 1)
    with pytest.raises(LookupError):
        ledger.release_remaining(db, uuid4(), None)


def test_charge_without_hold_raises(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    with pytest.raises(ValueError):
        ledger.charge(db, job, att, 10, "req-1")
    assert ledger.totals(db, job) == ledger.Totals(0, 0, 0, 0)


def test_same_ref_different_cost_raises(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    ledger.hold(db, job, att, 1_000)
    assert ledger.charge(db, job, att, 1_200, "req-1") == ledger.ChargeResult(1_000, 200)
    assert ledger.charge(db, job, att, 1_200, "req-1") == ledger.ChargeResult(1_000, 200)
    with pytest.raises(ValueError):
        ledger.charge(db, job, att, 1_000, "req-1")


def test_check_invariants_unknown_job(db):
    with pytest.raises(LookupError):
        ledger.check_invariants(db, uuid4())


def _in_own_connection(fn, *args):
    with connect(TEST_DATABASE_URL) as conn:
        return fn(conn, *args)


def test_concurrent_reserve_release_releases_once(db, seed_job):
    job = seed_job(reserve=1_000_000)
    ledger.hold(db, job, None, 1_000_000)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: _in_own_connection(ledger.release_remaining, job, None), range(4)))
    assert sum(results) == 1_000_000
    assert ledger.totals(db, job).releases == 1_000_000
    assert ledger.check_invariants(db, job, settled=True) == []


def test_concurrent_charges_never_exceed_hold(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    ledger.hold(db, job, att, 1_000)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(
            lambda i: _in_own_connection(ledger.charge, job, att, 300, f"req-{i}"), range(8)
        ))
    assert sum(r.charged for r in results) == 1_000
    assert sum(r.charged + r.absorbed for r in results) == 8 * 300
    t = ledger.totals(db, job)
    assert (t.charges, t.absorbed) == (1_000, 1_400)
    assert ledger.check_invariants(db, job) == []


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    ops=st.lists(
        st.tuples(
            st.sampled_from(["charge", "release"]), st.integers(0, 3),
            st.integers(0, 2_000_000), st.integers(0, 5),
        ),
        max_size=25,
    ),
    holds=st.lists(st.integers(0, 1_500_000), min_size=1, max_size=4),
)
def test_random_operations_keep_books_sound(db, seed_job, seed_attempt, ops, holds):
    """Refs are drawn from a small pool, so some charges are retries of an earlier request."""
    job = seed_job(cap=10_000_000)
    attempts = []
    for amount in holds:
        att = seed_attempt(job)
        ledger.hold(db, job, att, amount)
        attempts.append(att)
    requested: dict[tuple, int] = {}  # (attempt, ref) -> cost first requested
    results: dict[tuple, ledger.ChargeResult] = {}
    for op, idx, amount, ref_idx in ops:
        att = attempts[idx % len(attempts)]
        if op == "charge":
            key = (att, f"r{ref_idx}")
            cost = requested.setdefault(key, amount)
            result = ledger.charge(db, job, att, cost, key[1])
            assert result.charged + result.absorbed == cost
            assert results.setdefault(key, result) == result  # a retry returns the first result
        else:
            ledger.release_remaining(db, job, att)
        assert ledger.check_invariants(db, job) == []
        assert ledger.totals(db, job).charges <= sum(holds)
    t = ledger.totals(db, job)
    assert t.charges + t.absorbed == sum(requested.values())
    for att in attempts:
        ledger.release_remaining(db, job, att)
    assert ledger.check_invariants(db, job, settled=True) == []
