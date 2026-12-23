import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from swarm import ledger, metering
from swarm.db import connect
from swarm.leases import ActiveLease
from swarm.money import Rate, Usage, price
from swarm.usage_parse import ParsedUsage
from tests.conftest import TEST_DATABASE_URL

RATE = Rate(input_per_mtok=3_000_000, output_per_mtok=15_000_000,
            cache_read_per_mtok=300_000, cache_write_per_mtok=3_750_000)
PARSED = ParsedUsage("claude-sonnet-4-5", Usage(1_000, 2_000, 10_000, 500), complete=True)
PARSED_COST = price(PARSED.usage, RATE)  # 3000 + 30000 + 3000 + 1875 = 37875


@pytest.fixture
def lease(db, seed_job, seed_attempt, now):
    def _make(hold=1_000_000):
        job = seed_job()
        att = seed_attempt(job)
        ledger.hold(db, job, att, hold)
        row = db.execute("SELECT task_id, epoch FROM attempts WHERE id = %s", (att,)).fetchone()
        return ActiveLease(attempt_id=att, task_id=row["task_id"], job_id=job, epoch=row["epoch"],
                           supplier="anthropic", lease_expires_at=now + timedelta(seconds=90))
    return _make


def usage_rows(db, attempt_id):
    return db.execute("SELECT * FROM usage_events WHERE attempt_id = %s ORDER BY id",
                      (attempt_id,)).fetchall()


# ---- rate cards ----

def test_rate_round_trip(db):
    assert metering.load_rate(db, "v1", "anthropic", "claude-sonnet-4-5") is None
    metering.upsert_rate(db, "v1", "anthropic", "claude-sonnet-4-5", RATE)
    assert metering.load_rate(db, "v1", "anthropic", "claude-sonnet-4-5") == RATE
    assert metering.load_rate(db, "v2", "anthropic", "claude-sonnet-4-5") is None
    assert metering.load_rate(db, "v1", "openai", "claude-sonnet-4-5") is None


def test_rates_are_immutable_once_written(db):
    """M2: a (version, supplier, model) row is never repriced; same prices again is a no-op."""
    metering.insert_rate(db, "v1", "anthropic", "claude-sonnet-4-5", RATE)
    metering.insert_rate(db, "v1", "anthropic", "claude-sonnet-4-5", RATE)        # idempotent
    metering.upsert_rate(db, "v1", "anthropic", "claude-sonnet-4-5", RATE)        # same signature, same rule
    for write in (metering.insert_rate, metering.upsert_rate):
        with pytest.raises(metering.RateConflict, match="new version"):
            write(db, "v1", "anthropic", "claude-sonnet-4-5", Rate(1, 2, 3, 4))
    assert metering.load_rate(db, "v1", "anthropic", "claude-sonnet-4-5") == RATE


# ---- worst case ----

def test_estimate_input_tokens():
    assert metering.estimate_input_tokens(b"") == 0
    assert metering.estimate_input_tokens(b"abc") == 1
    assert metering.estimate_input_tokens(b"abcd") == 2


def test_worst_case_prices_input_at_cache_write_when_higher():
    body = b"x" * 300  # 100 tokens
    # 100 * 3.75 + 1000 * 15 = 375 + 15000
    assert metering.worst_case_cost(RATE, body, 1_000) == 15_375
    cheap_cache = Rate(input_per_mtok=3_000_000, output_per_mtok=15_000_000, cache_write_per_mtok=1)
    assert metering.worst_case_cost(cheap_cache, body, 1_000) == 15_300


def test_worst_case_rounds_up():
    assert metering.worst_case_cost(Rate(1, 1), b"x", 1) == 1


# ---- record_usage ----

def test_record_usage_charges_and_inserts(db, lease):
    ls = lease()
    result = metering.record_usage(db, ls, "req_1", PARSED, RATE)
    assert result == ledger.ChargeResult(PARSED_COST, 0)
    [row] = usage_rows(db, ls.attempt_id)
    assert (row["provider_request_id"], row["model"]) == ("req_1", "claude-sonnet-4-5")
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"],
            row["cache_write_tokens"]) == (1_000, 2_000, 10_000, 500)
    assert row["cost_micros"] == PARSED_COST
    assert (row["shadow"], row["estimated"]) == (False, False)
    assert ledger.remaining(db, ls.job_id, ls.attempt_id) == 1_000_000 - PARSED_COST


def test_record_usage_estimated_flag(db, lease):
    ls = lease()
    metering.record_usage(db, ls, "req_1", ParsedUsage("m", Usage(1, 2), complete=False), RATE)
    assert usage_rows(db, ls.attempt_id)[0]["estimated"] is True


def test_record_usage_idempotent(db, lease):
    ls = lease()
    first = metering.record_usage(db, ls, "req_1", PARSED, RATE)
    again = metering.record_usage(db, ls, "req_1", PARSED, RATE)
    # a repeat with different (e.g. estimated) usage still returns the first result
    other = metering.record_usage(db, ls, "req_1", ParsedUsage("m", Usage(1, 1), False), RATE)
    assert first == again == other
    assert len(usage_rows(db, ls.attempt_id)) == 1
    assert ledger.totals(db, ls.job_id).charges == PARSED_COST


def test_distinct_requests_charge_separately(db, lease):
    ls = lease()
    metering.record_usage(db, ls, "req_1", PARSED, RATE)
    metering.record_usage(db, ls, "req_2", PARSED, RATE)
    assert len(usage_rows(db, ls.attempt_id)) == 2
    assert ledger.totals(db, ls.job_id).charges == 2 * PARSED_COST


def test_overrun_is_absorbed(db, lease):
    ls = lease(hold=10_000)
    result = metering.record_usage(db, ls, "req_1", PARSED, RATE)
    assert result == ledger.ChargeResult(10_000, PARSED_COST - 10_000)
    assert usage_rows(db, ls.attempt_id)[0]["cost_micros"] == PARSED_COST
    t = ledger.totals(db, ls.job_id)
    assert (t.charges, t.absorbed) == (10_000, PARSED_COST - 10_000)
    assert ledger.check_invariants(db, ls.job_id) == []


def test_failed_charge_rolls_back_usage_row(db, seed_job, seed_attempt, now):
    job = seed_job()
    att = seed_attempt(job)  # no hold
    ls = ActiveLease(att, uuid_of_task(db, att), job, 1, "anthropic", now)
    with pytest.raises(ValueError):
        metering.record_usage(db, ls, "req_1", PARSED, RATE)
    assert usage_rows(db, att) == []


def uuid_of_task(db, att):
    return db.execute("SELECT task_id FROM attempts WHERE id = %s", (att,)).fetchone()["task_id"]


def test_concurrent_duplicate_record_usage_charges_once(db, lease):
    ls = lease()
    barrier = threading.Barrier(2)

    def run(_):
        with connect(TEST_DATABASE_URL) as conn:
            barrier.wait()
            return metering.record_usage(conn, ls, "req_dup", PARSED, RATE)

    for _ in range(5):
        with ThreadPoolExecutor(2) as pool:
            a, b = pool.map(run, range(2))
        assert a == b == ledger.ChargeResult(PARSED_COST, 0)
    assert len(usage_rows(db, ls.attempt_id)) == 1
    assert ledger.totals(db, ls.job_id).charges == PARSED_COST


def test_concurrent_distinct_requests_never_exceed_hold(db, lease):
    ls = lease(hold=100_000)

    def run(i):
        with connect(TEST_DATABASE_URL) as conn:
            return metering.record_usage(conn, ls, f"req_{i}", PARSED, RATE)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(run, range(8)))
    assert sum(r.charged for r in results) == 100_000
    assert sum(r.charged + r.absorbed for r in results) == 8 * PARSED_COST
    assert ledger.check_invariants(db, ls.job_id) == []


# ---- shadow usage ----

def test_shadow_usage_writes_no_ledger_rows(db, seed_job, seed_attempt):
    job = seed_job()
    att = seed_attempt(job)
    metering.record_shadow_usage(db, att, "cli:1", "claude-sonnet-4-5", PARSED.usage, RATE)
    metering.record_shadow_usage(db, att, "cli:2", "unknown-model", Usage(5, 5), None)
    metering.record_shadow_usage(db, att, "cli:1", "claude-sonnet-4-5", PARSED.usage, RATE)  # repeat
    rows = usage_rows(db, att)
    assert [(r["provider_request_id"], r["cost_micros"], r["shadow"]) for r in rows] == [
        ("cli:1", PARSED_COST, True), ("cli:2", 0, True)]
    assert db.execute("SELECT count(*) AS n FROM ledger WHERE job_id = %s", (job,)).fetchone()["n"] == 0


# ---- throttles ----

def test_throttles(db, seed_job, seed_attempt, now):
    att = seed_attempt(seed_job())
    assert metering.throttled_until(db, "anthropic", now) is None
    metering.record_throttle(db, "anthropic", now + timedelta(seconds=30), att)
    metering.record_throttle(db, "anthropic", now + timedelta(seconds=10), None)
    metering.record_throttle(db, "openai", now - timedelta(seconds=1), None)
    assert metering.throttled_until(db, "anthropic", now) == now + timedelta(seconds=30)
    assert metering.throttled_until(db, "anthropic", now + timedelta(seconds=30)) is None
    assert metering.throttled_until(db, "openai", now) is None
    row = db.execute("SELECT attempt_id FROM supplier_throttles WHERE until = %s",
                     (now + timedelta(seconds=30),)).fetchone()
    assert row["attempt_id"] == att


def test_record_usage_refuses_request_id_already_shadow(db, lease):
    ls = lease()
    metering.record_shadow_usage(db, ls.attempt_id, "req_1", "m", PARSED.usage, RATE)
    with pytest.raises(ValueError):
        metering.record_usage(db, ls, "req_1", PARSED, RATE)
    assert ledger.totals(db, ls.job_id).charges == 0


# ---- reservations (spec §7.3a) ----

def test_reserve_subtracts_unsettled_reservations(db, lease, now):
    ls = lease(hold=10_000)
    first = metering.try_reserve(db, ls, 6_000, model="m", now=now)
    assert first.id is not None and first.available == 10_000
    second = metering.try_reserve(db, ls, 6_000, model="m", now=now)
    assert second.id is None and second.refused == "budget" and second.available == 4_000
    assert metering.reserve(db, ls, 4_000, now=now) is not None
    assert metering.unsettled_reservations(db, ls.attempt_id) == 2


def test_reserve_caps_in_flight_requests(db, lease, now):
    ls = lease()
    ids = [metering.reserve(db, ls, 1, now=now) for _ in range(metering.MAX_IN_FLIGHT_PER_ATTEMPT)]
    assert all(ids)
    refused = metering.try_reserve(db, ls, 1, now=now)
    assert refused.refused == "in_flight"
    assert metering.release_reservation(db, ls.attempt_id, ids[0])
    assert not metering.release_reservation(db, ls.attempt_id, ids[0])
    assert metering.reserve(db, ls, 1, now=now) is not None


def test_reserve_refuses_fenced_or_expired_attempt(db, lease, now):
    from swarm import leases
    ls = lease()
    assert metering.try_reserve(db, ls, 1, now=now + timedelta(seconds=91)).refused == "lease"
    assert leases.fence(db, ls.attempt_id, "test")
    assert metering.try_reserve(db, ls, 1, now=now).refused == "lease"


def test_concurrent_reservations_never_exceed_hold(db, lease, now):
    ls = lease(hold=10_000)

    def one(_):
        conn = connect(TEST_DATABASE_URL)
        try:
            return metering.reserve(conn, ls, 3_000, now=now, max_in_flight=100)
        finally:
            conn.close()
    with ThreadPoolExecutor(16) as pool:
        got = [r for r in pool.map(one, range(16)) if r is not None]
    assert len(got) == 3


def test_record_usage_settles_reservation_and_stores_upstream_id(db, lease, now):
    ls = lease()
    rid = metering.reserve(db, ls, 50_000, model="claude-sonnet-4-5", now=now)
    result = metering.record_usage(db, ls, str(rid), PARSED, RATE, reservation_id=rid,
                                   upstream_request_id="req_up")
    assert result.charged == PARSED_COST
    assert metering.unsettled_reservations(db, ls.attempt_id) == 0
    (row,) = usage_rows(db, ls.attempt_id)
    assert row["provider_request_id"] == str(rid) and row["upstream_request_id"] == "req_up"


def test_record_usage_min_cost(db, lease):
    ls = lease()
    partial = ParsedUsage("m", Usage(10, 1), complete=False)
    assert metering.record_usage(db, ls, "k", partial, RATE, min_cost=99_999).charged == 99_999
    assert usage_rows(db, ls.attempt_id)[0]["cost_micros"] == 99_999


def test_settle_stale_reservations_charges_worst_case(db, lease, now):
    ls = lease(hold=100_000)
    old = metering.reserve(db, ls, 30_000, model="m", now=now - timedelta(seconds=700))
    fresh = metering.reserve(db, ls, 20_000, model="m", now=now)
    assert metering.settle_stale_reservations(db, ls.attempt_id, now, older_than_s=600) == 1
    assert metering.unsettled_reservations(db, ls.attempt_id) == 1
    rows = usage_rows(db, ls.attempt_id)
    assert [(r["provider_request_id"], r["cost_micros"], r["estimated"]) for r in rows] == [(str(old), 30_000, True)]
    assert ledger.remaining(db, ls.job_id, ls.attempt_id) == 70_000
    # the gateway's late record for the same request is idempotent: no second charge
    late = metering.record_usage(db, ls, str(old), PARSED, RATE, reservation_id=old)
    assert late.charged == 30_000
    assert ledger.remaining(db, ls.job_id, ls.attempt_id) == 70_000
    # settling again changes nothing; the fresh one settles once old enough
    assert metering.settle_stale_reservations(db, ls.attempt_id, now, older_than_s=600) == 0
    assert metering.settle_stale_reservations(db, ls.attempt_id, now + timedelta(seconds=601), 600) == 1
    assert metering.unsettled_reservations(db, ls.attempt_id) == 0
    assert fresh is not None
    assert ledger.check_invariants(db, ls.job_id) == []


def test_output_limit_scales_with_the_hold():
    rate = Rate(input_per_mtok=2_000_000, output_per_mtok=10_000_000)
    assert metering.output_limit(rate, 375_000, 32_000) == 9_375          # a quarter of $0.375 at $10/Mtok
    assert metering.output_limit(rate, 50_000, 32_000) == metering.MIN_OUTPUT_TOKENS
    assert metering.output_limit(rate, 10_000_000, 32_000) == 32_000
    assert metering.output_limit(None, 50_000, 32_000) == 32_000
