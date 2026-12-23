from datetime import timedelta

import pytest

from swarm import bill, ledger, metering
from swarm.jobs import add_task
from swarm.leases import ActiveLease
from swarm.money import Rate, Usage, price
from swarm.scheduler import dispatch
from swarm.usage_parse import ParsedUsage

RATE = Rate(input_per_mtok=3_000_000, output_per_mtok=15_000_000,
            cache_read_per_mtok=300_000, cache_write_per_mtok=3_750_000)
SONNET = "claude-sonnet-4-5"
HAIKU = "claude-haiku-4-5"


def lease_of(d) -> ActiveLease:
    return ActiveLease(d.attempt_id, d.task_id, d.job_id, d.epoch, "anthropic", d.lease_expires_at)


def dispatch_grade(db, job, now):
    """Dispatch a grade task; grade tasks need the job in state 'grading'."""
    task = add_task(db, job, "grade")
    db.execute("UPDATE jobs SET state = 'grading' WHERE id = %s", (job,))
    return dispatch(db, task, "grader", 0, now)


@pytest.fixture
def rates(db):
    metering.upsert_rate(db, "v1", "anthropic", SONNET, RATE)
    metering.upsert_rate(db, "v1", "anthropic", HAIKU, Rate(1_000_000, 5_000_000))


def seeded_job(db, make_job, now):
    """Two explore attempts (one overruns its hold), a grade attempt; everything settled."""
    job = make_job(cap=5_000_000, reserve=1_000_000)
    a1 = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    metering.record_usage(db, lease_of(a1), "r1", ParsedUsage(SONNET, Usage(1_000, 2_000, 10_000, 500), True), RATE)
    metering.record_usage(db, lease_of(a1), "r2", ParsedUsage(HAIKU, Usage(100, 200), False),
                          Rate(1_000_000, 5_000_000), min_cost=7_000)
    a2 = dispatch(db, add_task(db, job, "explore"), "codex", 50_000, now)
    metering.record_usage(db, lease_of(a2), "r3", ParsedUsage(SONNET, Usage(10_000, 2_000), True), RATE)  # 60_000
    g = dispatch_grade(db, job, now)
    ledger.charge(db, job, g.attempt_id, 12_345, ref="grade")
    for a in (a1, a2, g):
        ledger.release_remaining(db, job, a.attempt_id)
    return job, a1, a2, g


def test_itemise_lines_per_attempt(db, make_job, now, rates):
    job, a1, a2, g = seeded_job(db, make_job, now)
    b = bill.itemise(db, job)
    assert [line.attempt_id for line in b.lines] == [a1.attempt_id, a2.attempt_id, g.attempt_id]
    l1, l2, lg = b.lines
    assert (l1.kind, l1.supplier, l1.models) == ("explore", "claude", (HAIKU, SONNET))
    assert l1.tokens == bill.Tokens(1_100, 2_200, 10_000, 500)
    assert l1.requests == 2 and l1.estimated == 1
    assert l1.charged == 37_875 + 7_000 and l1.absorbed == 0
    assert l1.hold == 1_000_000 and l1.released == 1_000_000 - 44_875
    assert (l2.supplier, l2.charged, l2.absorbed, l2.estimated) == ("codex", 50_000, 10_000, 0)
    assert l2.released == 0
    assert (lg.kind, lg.charged, lg.models, lg.requests) == ("grade", 12_345, (), 0)
    assert lg.hold == 1_000_000
    assert b.grading_charged == 12_345


def test_totals_reconcile_with_ledger(db, make_job, now, rates):
    job, *_ = seeded_job(db, make_job, now)
    b = bill.itemise(db, job)
    t = ledger.totals(db, job)
    assert b.total_charged == t.charges == sum(line.charged for line in b.lines) == 44_875 + 50_000 + 12_345
    assert b.total_absorbed == t.absorbed == sum(line.absorbed for line in b.lines) == 10_000
    assert b.holds == t.holds and b.releases == t.releases
    assert b.open_holds == t.holds - t.charges - t.releases == 0
    assert b.cap == 5_000_000 and b.reserve_micros == 1_000_000
    # The reserve moved onto the grade attempt: released from the reserve account, then held there.
    assert b.reserve_held == 1_000_000 and b.reserve_released == 1_000_000
    assert b.total_charged <= b.cap
    assert b.shadow_total == 0


def test_open_holds_before_settlement(db, make_job, now, rates):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    a = dispatch(db, add_task(db, job, "explore"), "claude", 500_000, now)
    metering.record_usage(db, lease_of(a), "r1", ParsedUsage(SONNET, Usage(1_000, 0), True), RATE)
    b = bill.itemise(db, job)
    assert b.open_holds == 1_000_000 + 500_000 - 3_000
    assert b.lines[0].released == 0


def test_shadow_usage_is_separate_and_never_charged(db, make_job, now, rates):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    db.execute("UPDATE jobs SET auth_mode = 'owner_subscription' WHERE id = %s", (job,))
    a = dispatch(db, add_task(db, job, "explore"), "claude", 0, now)
    metering.record_shadow_usage(db, a.attempt_id, "s1", SONNET, Usage(1_000, 2_000), RATE)
    metering.record_shadow_usage(db, a.attempt_id, "s2", SONNET, Usage(0, 1_000), RATE)
    ledger.release_remaining(db, job, a.attempt_id)
    b = bill.itemise(db, job)
    [line] = b.lines
    shadow = price(Usage(1_000, 2_000), RATE) + price(Usage(0, 1_000), RATE)
    assert b.shadow_total == line.shadow_micros == shadow
    assert line.shadow_tokens == bill.Tokens(1_000, 3_000, 0, 0)
    assert line.tokens == bill.Tokens(0, 0, 0, 0) and line.requests == 0
    assert line.models == (SONNET,)
    assert b.total_charged == line.charged == ledger.totals(db, job).charges == 0
    assert b.auth_mode == "owner_subscription"


def test_empty_job(db, make_job):
    job = make_job()
    b = bill.itemise(db, job)
    assert b.lines == () and b.total_charged == 0 and b.open_holds == 1_000_000


def test_unknown_job(db):
    from uuid import uuid4
    with pytest.raises(LookupError):
        bill.itemise(db, uuid4())


def test_to_dict_is_json_safe_ints(db, make_job, now, rates):
    import json
    job, *_ = seeded_job(db, make_job, now)
    d = bill.itemise(db, job).to_dict()
    json.dumps(d, allow_nan=False)
    assert d["job_id"] == str(job)
    assert d["totals"]["charged_micros"] == 107_220
    line = d["lines"][0]
    assert line["attempt_id"] and line["tokens"]["input"] == 1_100 and line["charged_micros"] == 44_875
    assert d["shadow"]["total_micros"] == 0
    assert bill.Bill.from_dict(d) == bill.itemise(db, job)


def test_lines_follow_dispatch_order(db, make_job, now, rates):
    job = make_job(cap=5_000_000, reserve=1_000_000)
    ids = [dispatch(db, add_task(db, job, "explore"), "claude", 10_000, now + timedelta(seconds=i)).attempt_id
           for i in range(3)]
    assert [line.attempt_id for line in bill.itemise(db, job).lines] == ids
