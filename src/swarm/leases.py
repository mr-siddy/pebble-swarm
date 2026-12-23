"""Lease tokens, renewal, fencing, conditional completion.

Lock order everywhere: jobs -> tasks -> attempts.
An attempt is *current* only while attempt.epoch == task.epoch; fencing bumps task.epoch.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from swarm import outbox

LEASE_SECONDS = 90
IDLE_TIMEOUT_SECONDS = 600


def accepts(job_state: str, task_kind: str) -> bool:
    """Grade tasks dispatch/complete only while the job is `grading`;
    every other kind only while it is `open`. (resolve_token still requires `open`.)"""
    return job_state == ("grading" if task_kind == "grade" else "open")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> tuple[str, str]:
    """Return (token, token_hash). Only the hash is stored."""
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


@dataclass(frozen=True)
class ActiveLease:
    attempt_id: UUID
    task_id: UUID
    job_id: UUID
    epoch: int
    supplier: str
    lease_expires_at: datetime


def resolve_token(conn: psycopg.Connection, token: str, now: datetime) -> ActiveLease | None:
    """The gateway's check: token -> current, unexpired attempt of an open job, else None."""
    row = conn.execute(
        """
        SELECT a.id AS attempt_id, a.task_id, a.job_id, a.epoch, a.supplier, a.lease_expires_at
        FROM attempts a
        JOIN tasks t ON t.id = a.task_id
        JOIN jobs j ON j.id = a.job_id
        WHERE a.lease_token_hash = %s AND a.state = 'running' AND a.lease_expires_at > %s
          AND a.epoch = t.epoch AND j.state = 'open'
        """,
        (hash_token(token), now),
    ).fetchone()
    return ActiveLease(**row) if row else None


def renew(conn: psycopg.Connection, attempt_id: UUID, now: datetime, lease_s: int = LEASE_SECONDS) -> bool:
    """Extend a live, current lease. False means the attempt lost its authority."""
    cur = conn.execute(
        """
        UPDATE attempts a SET lease_expires_at = %s
        FROM tasks t
        WHERE a.id = %s AND t.id = a.task_id AND a.epoch = t.epoch
          AND a.state = 'running' AND a.lease_expires_at > %s
        """,
        (now + timedelta(seconds=lease_s), attempt_id, now),
    )
    return cur.rowcount == 1


def record_progress(conn: psycopg.Connection, attempt_id: UUID, now: datetime) -> None:
    conn.execute(
        "UPDATE attempts SET last_progress_at = %s WHERE id = %s AND state = 'running'",
        (now, attempt_id),
    )


def _lock_chain(conn: psycopg.Connection, attempt_id: UUID):
    ids = conn.execute("SELECT job_id, task_id FROM attempts WHERE id = %s", (attempt_id,)).fetchone()
    if ids is None:
        return None, None, None
    job = conn.execute("SELECT * FROM jobs WHERE id = %s FOR NO KEY UPDATE", (ids["job_id"],)).fetchone()
    task = conn.execute("SELECT * FROM tasks WHERE id = %s FOR NO KEY UPDATE", (ids["task_id"],)).fetchone()
    attempt = conn.execute("SELECT * FROM attempts WHERE id = %s FOR NO KEY UPDATE", (attempt_id,)).fetchone()
    return job, task, attempt


def fence(conn: psycopg.Connection, attempt_id: UUID, reason: str) -> bool:
    """Revoke a running attempt's authority: bump the task epoch, mark the attempt lost.

    The task becomes 'interrupted'; the strategy decides whether to requeue it.
    The attempt's hold stays until usage is reconciled and the account is settled.
    """
    with conn.transaction():
        job, task, attempt = _lock_chain(conn, attempt_id)
        if attempt is None or attempt["state"] != "running":
            return False
        if task["epoch"] == attempt["epoch"]:
            conn.execute(
                "UPDATE tasks SET epoch = epoch + 1, state = 'interrupted' WHERE id = %s", (task["id"],)
            )
        conn.execute("UPDATE attempts SET state = 'lost' WHERE id = %s", (attempt_id,))
        outbox.emit(conn, "attempt.lost", {
            "attempt_id": str(attempt_id), "task_id": str(task["id"]),
            "job_id": str(job["id"]), "reason": reason,
        })
        return True


def sweep(conn: psycopg.Connection, now: datetime, idle_timeout_s: int = IDLE_TIMEOUT_SECONDS) -> list[UUID]:
    """Fence every running attempt whose lease expired or that made no progress for too long."""
    rows = conn.execute(
        """
        SELECT id, lease_expires_at <= %s AS expired FROM attempts
        WHERE state = 'running' AND (lease_expires_at <= %s OR last_progress_at <= %s)
        ORDER BY created_at
        """,
        (now, now, now - timedelta(seconds=idle_timeout_s)),
    ).fetchall()
    fenced = []
    for r in rows:
        if fence(conn, r["id"], "lease_expired" if r["expired"] else "idle"):
            fenced.append(r["id"])
    return fenced


def requeue(conn: psycopg.Connection, task_id: UUID) -> bool:
    cur = conn.execute(
        "UPDATE tasks SET state = 'ready' WHERE id = %s AND state = 'interrupted'", (task_id,)
    )
    return cur.rowcount == 1


def complete(
    conn: psycopg.Connection,
    attempt_id: UUID,
    epoch: int,
    output_digest: str,
    expected_parent: str | None,
    now: datetime,
) -> bool:
    """Compare-and-set acceptance of an attempt's output.

    Succeeds only if the attempt is running, still current (epoch), unexpired, its job is in the
    state its task kind needs (`accepts`: grading for grade tasks, open otherwise) and the task's parent is the one the caller built on. Otherwise returns False and the
    caller must treat the output as an orphan.
    """
    with conn.transaction():
        job, task, attempt = _lock_chain(conn, attempt_id)
        if attempt is None:
            return False
        ok = (
            attempt["state"] == "running"
            and attempt["epoch"] == epoch == task["epoch"]
            and attempt["lease_expires_at"] > now
            and accepts(job["state"], task["kind"])
            and task["parent_digest"] == expected_parent
        )
        if not ok:
            return False
        conn.execute(
            "UPDATE attempts SET state = 'succeeded', output_digest = %s WHERE id = %s",
            (output_digest, attempt_id),
        )
        conn.execute("UPDATE tasks SET state = 'done' WHERE id = %s", (task["id"],))
        outbox.emit(conn, "attempt.succeeded", {
            "attempt_id": str(attempt_id), "task_id": str(task["id"]),
            "job_id": str(job["id"]), "output_digest": output_digest,
        })
        return True
