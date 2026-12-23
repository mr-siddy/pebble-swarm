import logging

import psycopg
import pytest

from swarm.db import connect
from swarm.outbox import deliver_pending, emit
from tests.conftest import TEST_DATABASE_URL


def test_emit_and_deliver_in_order(db):
    emit(db, "a", {"n": 1})
    emit(db, "b", {"n": 2})
    seen = []
    assert deliver_pending(db, lambda e: seen.append((e.topic, e.payload["n"]))) == 2
    assert seen == [("a", 1), ("b", 2)]
    assert deliver_pending(db, lambda e: seen.append(e)) == 0


def test_failed_handler_leaves_event_pending(db):
    emit(db, "a", {})
    emit(db, "b", {})

    def boom(event):
        raise RuntimeError("down")

    assert deliver_pending(db, boom) == 0
    seen = []
    assert deliver_pending(db, lambda e: seen.append(e.topic)) == 2
    assert seen == ["a", "b"]


def test_emit_rolls_back_with_its_transaction(db):
    try:
        with db.transaction():
            emit(db, "lost", {})
            raise RuntimeError("abort")
    except RuntimeError:
        pass
    assert db.execute("SELECT count(*) AS n FROM outbox").fetchone()["n"] == 0


def test_handler_failure_is_logged(db, caplog):
    emit(db, "a", {})

    def boom(event):
        raise RuntimeError("down")

    with caplog.at_level(logging.ERROR, logger="swarm.outbox"):
        assert deliver_pending(db, boom) == 0
    assert any(r.exc_info and "down" in str(r.exc_info[1]) for r in caplog.records)


@pytest.mark.parametrize("error", [psycopg.OperationalError, psycopg.InterfaceError])
def test_database_errors_propagate(db, error):
    emit(db, "a", {})

    def dead(event):
        raise error("connection lost")

    with pytest.raises(error):
        deliver_pending(db, dead)
    assert db.execute("SELECT count(*) AS n FROM outbox WHERE delivered_at IS NULL").fetchone()["n"] == 1


def test_concurrent_deliverer_waits_instead_of_skipping(db):
    emit(db, "a", {})
    emit(db, "b", {})
    other = connect(TEST_DATABASE_URL)
    try:
        with other.transaction():
            other.execute("SELECT id FROM outbox ORDER BY id LIMIT 1 FOR UPDATE")
            db.execute("SET lock_timeout = '200ms'")
            try:
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    deliver_pending(db, lambda e: None)  # must wait on "a", never jump to "b"
            finally:
                db.execute("SET lock_timeout = 0")
    finally:
        other.close()
    seen = []
    assert deliver_pending(db, lambda e: seen.append(e.topic)) == 2
    assert seen == ["a", "b"]
