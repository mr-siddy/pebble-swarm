"""Lock interleavings between the gateway's charge path and fence/complete.

The gateway records a usage event and charges it in one transaction. The usage_events insert
takes a FOR KEY SHARE lock on the attempt (foreign key) and the ledger insert takes one on the
job. fence/complete lock jobs -> tasks -> attempts. With FOR UPDATE row locks these two paths
deadlocked; with FOR NO KEY UPDATE they do not conflict with the foreign-key locks.
"""
import threading
import time
from datetime import timedelta

import psycopg
import pytest

from swarm import ledger
from swarm.db import connect
from swarm.jobs import add_task
from swarm.leases import complete, fence
from swarm.scheduler import dispatch
from tests.conftest import TEST_DATABASE_URL

TIMEOUT_S = 10


def _conn():
    conn = connect(TEST_DATABASE_URL)
    conn.execute("SET lock_timeout = '5s'")  # a regression fails fast instead of hanging
    return conn


def _wait_until_blocked_or_done(db, pid: int, thread: threading.Thread) -> None:
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        if not thread.is_alive():
            return
        if db.execute("SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted", (pid,)).fetchone():
            return
        time.sleep(0.02)
    raise AssertionError("other session neither finished nor blocked")


@pytest.mark.parametrize("first", ["usage_event", "charge"])
@pytest.mark.parametrize("op", ["fence", "complete"])
def test_charge_in_gateway_transaction_does_not_deadlock(db, make_job, now, op, first):
    """A (gateway) locks the attempt, B runs fence/complete on it, then A charges and commits.

    first="usage_event": A's first statement is the usage_events insert (KEY SHARE on the
    attempt); this is the interleaving that deadlocked under FOR UPDATE.
    first="charge": A has already charged once (attempt locked, ledger rows inserted).
    """
    job = make_job()
    d = dispatch(db, add_task(db, job, "explore"), "claude", 1_000_000, now)
    a, b = _conn(), _conn()
    result: dict = {}

    def run_b():
        try:
            if op == "fence":
                result["b"] = fence(b, d.attempt_id, "test")
            else:
                result["b"] = complete(b, d.attempt_id, d.epoch, "o" * 64, None, now + timedelta(seconds=1))
        except Exception as e:  # noqa: BLE001 - reported by the assertion below
            result["b"] = e

    worker = threading.Thread(target=run_b)
    try:
        try:
            with a.transaction():
                if first == "usage_event":
                    a.execute(
                        "INSERT INTO usage_events (attempt_id, provider_request_id, model, cost_micros) "
                        "VALUES (%s, 'req-1', 'm', 100)",
                        (d.attempt_id,),
                    )
                else:
                    ledger.charge(a, job, d.attempt_id, 50, "req-0")
                worker.start()
                _wait_until_blocked_or_done(db, b.info.backend_pid, worker)
                result["a"] = ledger.charge(a, job, d.attempt_id, 100, "req-1")
        except Exception as e:  # noqa: BLE001
            result["a"] = e
        worker.join(TIMEOUT_S)
        assert not worker.is_alive(), f"{op} still blocked"
    finally:
        a.close()
        b.close()

    for side in ("a", "b"):
        assert not isinstance(result[side], psycopg.errors.DeadlockDetected), f"{side}: {result[side]!r}"
        assert not isinstance(result[side], Exception), f"{side}: {result[side]!r}"
    assert result["b"] is True
    assert result["a"] == ledger.ChargeResult(100, 0)
    assert ledger.totals(db, job).charges == (100 if first == "usage_event" else 150)
    assert ledger.check_invariants(db, job) == []
