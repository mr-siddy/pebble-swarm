"""Transactional outbox: events are written in the same transaction as the state change."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    id: int
    topic: str
    payload: dict[str, Any]
    created_at: datetime


def emit(conn: psycopg.Connection, topic: str, payload: dict[str, Any]) -> int:
    row = conn.execute(
        "INSERT INTO outbox (topic, payload) VALUES (%s, %s) RETURNING id",
        (topic, Jsonb(payload)),
    ).fetchone()
    return row["id"]


def deliver_pending(
    conn: psycopg.Connection, handler: Callable[[Event], None], limit: int = 50
) -> int:
    """Deliver undelivered events in strict id order, at least once.

    Each event is locked (plain FOR UPDATE), handled, and marked delivered in one transaction.
    Concurrent deliverers therefore wait on the oldest pending event instead of skipping
    ahead, so no event is ever delivered before an earlier one.
    If the handler raises, the error is logged, that event stays pending and delivery stops
    so order is kept; the count so far is returned. Database errors (OperationalError,
    InterfaceError) are re-raised so a dead database never looks like "nothing to deliver".
    Handlers must be idempotent on event.id.
    """
    delivered = 0
    for _ in range(limit):
        try:
            with conn.transaction():
                row = conn.execute(
                    "SELECT id, topic, payload, created_at FROM outbox "
                    "WHERE delivered_at IS NULL ORDER BY id LIMIT 1 FOR UPDATE"
                ).fetchone()
                if row is None:
                    return delivered
                handler(Event(**row))
                conn.execute("UPDATE outbox SET delivered_at = now() WHERE id = %s", (row["id"],))
        except (psycopg.OperationalError, psycopg.InterfaceError):
            raise
        except Exception:
            log.exception("outbox delivery failed; event stays pending")
            return delivered
        delivered += 1
    return delivered
