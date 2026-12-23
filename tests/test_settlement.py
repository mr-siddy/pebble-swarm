"""swarm.settlement: reconcile -> release_all -> close."""
import threading
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from swarm import ledger, metering, settlement, store
from swarm.db import connect
from swarm.jobs import add_task
from swarm.leases import complete, fence, resolve_token
from swarm.scheduler import DispatchRefused, dispatch
from tests.conftest import TEST_DATABASE_URL


@dataclass(frozen=True)
class FakeReceipt:
    payload: dict
    signature: str
    public_key: str = "pk"
    extra: dict = field(default_factory=dict)


def _settling(db, job):
    state = store.job_row(db, job)["state"]
    if state != "settling":
        assert store.set_state(db, job, state, "settling")


def _receipts(db, job):
    return db.execute("SELECT * FROM receipts WHERE job_id = %s", (job,)).fetchall()


def _settle(db, job, now):
    for a in store.running_attempts(db, job):
        fence(db, a["id"], "settle")
    s = settlement.reconcile(db, job, now + timedelta(seconds=661))
    assert s.done and s.waiting_on == []
    settlement.release_all(db, job)


# ---- jobs that never explored ----

@pytest.mark.parametrize("outcome", ["baseline_failed", "cancelled"])
def test_job_without_attempts_settles_and_closes(db, make_job, now, outcome):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    _settling(db, job)
    assert settlement.reconcile(db, job, now) == settlement.Settled(True, [])
    assert settlement.release_all(db, job) == 1_000_000
    assert settlement.close(db, job, outcome, "broken build", FakeReceipt({"outcome": outcome}, "sig"))
    row = store.job_row(db, job)
    assert (row["state"], row["outcome"], row["outcome_reason"]) == ("closed", outcome, "broken build")
    (r,) = _receipts(db, job)
    assert r["candidate_digest"] is None and r["verdict"] == outcome
    assert r["payload"] == {"outcome": outcome} and r["signature"] == "sig"
    t = ledger.totals(db, job)
    assert (t.charges, t.committed) == (0, 0)
    topics = [e["topic"] for e in db.execute("SELECT topic FROM outbox ORDER BY id").fetchall()]
    assert topics[-1] == "job.closed"


def test_close_without_receipt(db, make_job, now):
    job = make_job()
    _settling(db, job)
    settlement.release_all(db, job)
    assert settlement.close(db, job, "cancelled", None, None)
    assert _receipts(db, job) == []


# ---- reconcile ----

def test_unsettled_reservation_blocks_reconcile_until_stale(db, make_job, now):
    job = make_job()
    d = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    lease = resolve_token(db, d.token, now)
    rid = metering.reserve(db, lease, 300_000, model="m", now=now)
    assert rid is not None
    fence(db, d.attempt_id, "cancel")
    _settling(db, job)

    s = settlement.reconcile(db, job, now + timedelta(seconds=30))
    assert s == settlement.Settled(False, [d.attempt_id])
    with pytest.raises(settlement.NotSettled):
        settlement.release_all(db, job)
    with pytest.raises(settlement.NotSettled):
        settlement.close(db, job, "cancelled", None, None)

    s = settlement.reconcile(db, job, now + timedelta(seconds=660))  # exactly stale
    assert s == settlement.Settled(True, [])
    assert ledger.totals(db, job).charges == 300_000  # worst case charged
    settlement.release_all(db, job)
    assert settlement.close(db, job, "cancelled", None, None)
    assert ledger.check_invariants(db, job, settled=True) == []


def test_reservation_settled_by_usage_unblocks_reconcile(db, make_job, now):
    job = make_job()
    d = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    lease = resolve_token(db, d.token, now)
    rid = metering.reserve(db, lease, 300_000, now=now)
    fence(db, d.attempt_id, "cancel")
    _settling(db, job)
    assert not settlement.reconcile(db, job, now).done
    ledger.charge(db, job, d.attempt_id, 120_000, str(rid))
    metering.release_reservation(db, d.attempt_id, rid)
    assert settlement.reconcile(db, job, now).done
    assert ledger.totals(db, job).charges == 120_000


def test_running_attempt_blocks_reconcile(db, make_job, now):
    job = make_job()
    d = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    _settling(db, job)
    assert settlement.reconcile(db, job, now) == settlement.Settled(False, [d.attempt_id])
    with pytest.raises(settlement.NotSettled):
        settlement.release_all(db, job)
    fence(db, d.attempt_id, "settle")
    assert settlement.reconcile(db, job, now).done


@pytest.mark.parametrize("state", ["open", "grading"])
def test_settlement_needs_settling(db, make_job, now, state):
    job = make_job()
    if state == "grading":
        store.set_state(db, job, "open", "grading")
    with pytest.raises(ValueError):
        settlement.reconcile(db, job, now)
    with pytest.raises(ValueError):
        settlement.release_all(db, job)
    with pytest.raises(ValueError):
        settlement.close(db, job, "cancelled", None, None)


def test_closed_job_is_settled(db, make_job, now):
    job = make_job()
    _settling(db, job)
    settlement.release_all(db, job)
    settlement.close(db, job, "cancelled", None, None)
    assert settlement.reconcile(db, job, now) == settlement.Settled(True, [])
    assert settlement.release_all(db, job) == 0


# ---- close ----

def test_close_refuses_open_holds(db, make_job, now):
    job = make_job()
    d = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    fence(db, d.attempt_id, "x")
    _settling(db, job)
    with pytest.raises(settlement.NotSettled) as e:
        settlement.close(db, job, "no_candidate", None, None)
    assert any("open hold" in p for p in e.value.problems)
    assert store.job_row(db, job)["state"] == "settling" and _receipts(db, job) == []


def test_close_is_idempotent(db, make_job, now):
    job = make_job()
    _settling(db, job)
    settlement.release_all(db, job)
    rec = FakeReceipt({"verdict": "pass"}, "s1")
    assert settlement.close(db, job, "accepted", None, rec, candidate_digest="c" * 64)
    assert not settlement.close(db, job, "accepted", None, rec, candidate_digest="c" * 64)
    assert not settlement.close(db, job, "rejected", None, FakeReceipt({}, "s2"))  # first close wins
    (r,) = _receipts(db, job)
    assert (r["candidate_digest"], r["signature"]) == ("c" * 64, "s1")
    assert store.job_row(db, job)["outcome"] == "accepted"
    closed = [e for e in db.execute("SELECT topic FROM outbox").fetchall() if e["topic"] == "job.closed"]
    assert len(closed) == 1


def test_candidate_digest_from_receipt_attribute_or_payload(db, make_job, now):
    @dataclass(frozen=True)
    class WithDigest:
        payload: dict
        signature: str
        candidate_digest: str

    a, b = make_job(), make_job()
    for job in (a, b):
        _settling(db, job)
        settlement.release_all(db, job)
    settlement.close(db, a, "accepted", None, WithDigest({}, "s", "a" * 64))
    settlement.close(db, b, "rejected", None, FakeReceipt({"candidate_digest": "b" * 64}, "s"))
    assert _receipts(db, a)[0]["candidate_digest"] == "a" * 64
    assert _receipts(db, b)[0]["candidate_digest"] == "b" * 64


def test_close_rejects_unknown_outcome(db, make_job):
    job = make_job()
    _settling(db, job)
    settlement.release_all(db, job)
    with pytest.raises(ValueError):
        settlement.close(db, job, "great", None, None)


def test_concurrent_double_close_makes_one_receipt(db, make_job, now):
    job = make_job()
    _settling(db, job)
    settlement.release_all(db, job)
    barrier = threading.Barrier(4)
    results, errors = [], []

    def worker(i):
        try:
            with connect(TEST_DATABASE_URL) as conn:
                barrier.wait()
                results.append(settlement.close(conn, job, "rejected", None, FakeReceipt({"i": i}, f"s{i}")))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(results) == [False, False, False, True]
    assert len(_receipts(db, job)) == 1


# ---- full paths ----

def test_graded_job_settles(db, make_job, now):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    d = dispatch(db, add_task(db, job, "explore"), "claude", 2_000_000, now)
    ledger.charge(db, job, d.attempt_id, 800_000, "r1")
    assert store.finish_session(db, d.attempt_id, d.epoch, None, "a" * 64, None, {"ended_by": "completed"}, now)
    ledger.release_remaining(db, job, d.attempt_id)
    store.set_state(db, job, "open", "grading")
    g = dispatch(db, store.open_grade_task(db, job, "a" * 64), "grader", 0, now)
    ledger.charge(db, job, g.attempt_id, 50_000, "grade")
    assert complete(db, g.attempt_id, g.epoch, "r" * 64, "a" * 64, now)
    store.set_state(db, job, "grading", "settling")
    _settle(db, job, now)
    assert settlement.close(db, job, "accepted", None, FakeReceipt({}, "s"), candidate_digest="a" * 64)
    t = ledger.totals(db, job)
    assert t.charges == 850_000 and t.committed == t.charges


# ---- random sequences ----

OPS = st.lists(
    st.tuples(st.sampled_from(["dispatch", "charge", "reserve", "settle_res", "fence", "release"]),
              st.integers(0, 5), st.integers(0, 2_500_000)),
    max_size=20,
)


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops=OPS, grade=st.booleans(), grade_cost=st.integers(0, 1_500_000))
def test_random_sequences_keep_books_sound(db, make_job, now, ops, grade, grade_cost):
    cap, reserve = 5_000_000, 1_000_000
    job = make_job(cap=cap, reserve=reserve)
    attempts, leases_, reservations = [], {}, []

    def sound():
        assert ledger.check_invariants(db, job) == []
        t = ledger.totals(db, job)
        assert t.committed <= cap and t.charges <= cap

    for i, (op, idx, amount) in enumerate(ops):
        if op == "dispatch":
            try:
                d = dispatch(db, add_task(db, job, "explore"), "claude", amount, now)
            except DispatchRefused as e:
                assert e.reason == "budget"
            else:
                attempts.append(d.attempt_id)
                leases_[d.attempt_id] = resolve_token(db, d.token, now)
        elif not attempts:
            continue
        else:
            att = attempts[idx % len(attempts)]
            if op == "charge":
                ledger.charge(db, job, att, amount, f"c{i}")
            elif op == "reserve" and leases_.get(att) is not None:
                rid = metering.reserve(db, leases_[att], amount // 4, now=now)
                if rid is not None:
                    reservations.append((att, rid))
            elif op == "settle_res" and reservations:
                a, rid = reservations.pop(idx % len(reservations))
                metering.release_reservation(db, a, rid)
            elif op == "fence":
                fence(db, att, "random")
                leases_[att] = None
            elif op == "release":
                ledger.release_remaining(db, job, att)
        sound()

    if grade:
        for a in store.running_attempts(db, job):
            fence(db, a["id"], "freeze")
        store.set_state(db, job, "open", "grading")
        g = dispatch(db, store.open_grade_task(db, job, "f" * 64), "grader", 0, now)
        ledger.charge(db, job, g.attempt_id, grade_cost, "grade")
        complete(db, g.attempt_id, g.epoch, "r" * 64, "f" * 64, now)
        sound()
        store.set_state(db, job, "grading", "settling")
    else:
        store.set_state(db, job, "open", "settling")

    for a in store.running_attempts(db, job):
        fence(db, a["id"], "settle")
    if reservations:
        assert not settlement.reconcile(db, job, now).done
    assert settlement.reconcile(db, job, now + timedelta(seconds=660)).done
    settlement.release_all(db, job)
    sound()
    assert ledger.check_invariants(db, job, settled=True) == []
    assert settlement.close(db, job, "rejected", None, FakeReceipt({}, "s"))
    t = ledger.totals(db, job)
    assert t.committed == t.charges <= cap
    assert len(_receipts(db, job)) == 1
