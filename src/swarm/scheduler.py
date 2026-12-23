"""The dispatch transaction: the only place that creates leases and holds."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from swarm import ledger, money, outbox
from swarm.leases import LEASE_SECONDS, accepts, new_token


class DispatchRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Dispatched:
    attempt_id: UUID
    task_id: UUID
    job_id: UUID
    epoch: int
    token: str
    hold_micros: int
    lease_expires_at: datetime


def dispatch(
    conn: psycopg.Connection,
    task_id: UUID,
    supplier: str,
    hold_micros: int,
    now: datetime,
    lease_s: int = LEASE_SECONDS,
) -> Dispatched:
    """Lease a ready task to a supplier, reserving funds, before any network call.

    Explore/baseline tasks hold `hold_micros` under the money rule.
    Grade tasks ignore `hold_micros` and move the job's grading reserve onto the attempt.
    A negative `hold_micros` for any other task is refused as "invalid_hold".
    State rule: a grade task needs the job in `grading` ("job_not_grading"),
    any other kind needs `open` ("job_not_open").
    The lease token is returned only to the caller; the database stores its hash.
    Raises DispatchRefused(reason) and changes nothing if any check fails.
    """
    with conn.transaction():
        ref = conn.execute("SELECT job_id, kind FROM tasks WHERE id = %s", (task_id,)).fetchone()
        if ref is None:
            raise DispatchRefused("unknown_task")
        if ref["kind"] != "grade" and hold_micros < 0:
            raise DispatchRefused("invalid_hold")
        job = conn.execute("SELECT * FROM jobs WHERE id = %s FOR NO KEY UPDATE", (ref["job_id"],)).fetchone()
        task = conn.execute(
            "SELECT * FROM tasks WHERE id = %s FOR NO KEY UPDATE SKIP LOCKED", (task_id,)
        ).fetchone()
        if task is None:
            raise DispatchRefused("task_busy")
        if not accepts(job["state"], task["kind"]):
            raise DispatchRefused("job_not_grading" if task["kind"] == "grade" else "job_not_open")
        if task["state"] != "ready":
            raise DispatchRefused("task_not_ready")
        if now >= job["deadline"]:
            raise DispatchRefused("deadline_passed")

        is_grade = task["kind"] == "grade"
        if not is_grade and not money.fits(ledger.committed(conn, job["id"]), hold_micros, job["cap_micros"]):
            raise DispatchRefused("budget")

        epoch = task["epoch"] + 1
        token, token_hash = new_token()
        expires = now + timedelta(seconds=lease_s)
        conn.execute("UPDATE tasks SET epoch = %s, state = 'leased' WHERE id = %s", (epoch, task_id))
        attempt_id = conn.execute(
            """
            INSERT INTO attempts (task_id, job_id, epoch, supplier, lease_token_hash,
                                  lease_expires_at, last_progress_at, hold_micros)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 0) RETURNING id
            """,
            (task_id, job["id"], epoch, supplier, token_hash, expires, now),
        ).fetchone()["id"]

        if is_grade:
            hold_micros = ledger.release_remaining(conn, job["id"], None)
            if hold_micros == 0:
                raise DispatchRefused("no_grading_reserve")
        ledger.hold(conn, job["id"], attempt_id, hold_micros)
        conn.execute("UPDATE attempts SET hold_micros = %s WHERE id = %s", (hold_micros, attempt_id))
        outbox.emit(conn, "attempt.start", {
            "attempt_id": str(attempt_id), "task_id": str(task_id), "job_id": str(job["id"]),
            "epoch": epoch, "supplier": supplier, "hold_micros": hold_micros,
        })
        return Dispatched(attempt_id, task_id, job["id"], epoch, token, hold_micros, expires)
