"""Settlement: reconcile -> release_all -> close.

The runner, with the job in `settling`:
  1. fences every running attempt (and removes its container);
  2. calls reconcile(job, now) until done: stale gateway reservations (older than
     stale_after_s, default 660 s = above the gateway's request timeout) are charged at worst
     case; live ones are left to settle themselves, so reconcile reports `waiting_on`;
  3. release_all(job): releases every remaining hold, the grading reserve included;
  4. builds and signs the receipt, then close(job, outcome, reason, receipt): one transaction
     that checks the invariants, inserts the receipt, settles the requirements and closes the job.
Every step is safe to repeat after a crash.

The receipt is duck-typed so this module does not import swarm.receipts: any object with
`.payload` (dict) and `.signature` (str) works (receipts.SignedReceipt does). The candidate
digest is taken from, in order: close's `candidate_digest` argument, the receipt's
`.candidate_digest` attribute, `receipt.payload["candidate_digest"]`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import environment, ledger, metering, outbox, requirements

STALE_AFTER_S = 660
OUTCOMES = ("accepted", "rejected", "inconclusive", "no_candidate", "baseline_failed", "cancelled")


class Receipt(Protocol):
    payload: dict[str, Any]
    signature: str


class NotSettled(RuntimeError):
    """The job's books are not settled: running attempts, unsettled reservations or open holds."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Settled:
    done: bool
    waiting_on: list[UUID] = field(default_factory=list)   # attempts still running or with unsettled reservations


def _lock_job(conn: psycopg.Connection, job_id: UUID) -> dict:
    job = conn.execute("SELECT * FROM jobs WHERE id = %s FOR NO KEY UPDATE", (job_id,)).fetchone()
    if job is None:
        raise LookupError(f"unknown job {job_id}")
    return job


def _require_settling(job: dict) -> None:
    if job["state"] not in ("settling", "closed"):
        raise ValueError(f"job {job['id']} is {job['state']}, not settling")


def _blockers(conn: psycopg.Connection, job_id: UUID) -> tuple[list[UUID], list[str]]:
    """Attempts that block settlement, and why."""
    rows = conn.execute(
        """
        SELECT a.id, a.state = 'running' AS running,
               (SELECT count(*) FROM gateway_reservations r
                WHERE r.attempt_id = a.id AND r.settled_at IS NULL) AS unsettled
        FROM attempts a WHERE a.job_id = %s ORDER BY a.created_at, a.id
        """,
        (job_id,),
    ).fetchall()
    ids, problems = [], []
    for r in rows:
        if r["running"]:
            problems.append(f"attempt {r['id']} is still running")
        if r["unsettled"]:
            problems.append(f"attempt {r['id']} has {r['unsettled']} unsettled reservations")
        if r["running"] or r["unsettled"]:
            ids.append(r["id"])
    return ids, problems


def reconcile(conn: psycopg.Connection, job_id: UUID, now: datetime,
              stale_after_s: int = STALE_AFTER_S) -> Settled:
    """Charge stale reservations of every attempt; done iff no attempt is running and none has
    an unsettled reservation. One short transaction per attempt (settle_stale_reservations)
    plus one read. Raises ValueError unless the job is settling (closed -> done)."""
    job = conn.execute("SELECT id, state FROM jobs WHERE id = %s", (job_id,)).fetchone()
    if job is None:
        raise LookupError(f"unknown job {job_id}")
    _require_settling(job)
    if job["state"] == "closed":
        return Settled(True, [])
    for a in conn.execute("SELECT id FROM attempts WHERE job_id = %s ORDER BY created_at, id",
                          (job_id,)).fetchall():
        metering.settle_stale_reservations(conn, a["id"], now, stale_after_s)
    waiting, _ = _blockers(conn, job_id)
    return Settled(not waiting, waiting)


def release_all(conn: psycopg.Connection, job_id: UUID) -> int:
    """Release every account's remaining hold, the grading reserve included, in one
    transaction. Returns the total released. Raises NotSettled if an attempt is still running
    or has an unsettled reservation (call reconcile first), ValueError unless settling."""
    with conn.transaction():
        job = _lock_job(conn, job_id)
        _require_settling(job)
        _, problems = _blockers(conn, job_id)
        if problems:
            raise NotSettled(problems)
        accounts = conn.execute(
            "SELECT DISTINCT attempt_id FROM ledger WHERE job_id = %s", (job_id,)
        ).fetchall()
        return sum(ledger.release_remaining(conn, job_id, a["attempt_id"]) for a in accounts)


def close(conn: psycopg.Connection, job_id: UUID, outcome: str, reason: str | None,
          receipt: Receipt | None, *, candidate_digest: str | None = None) -> bool:
    """In ONE transaction: check the books (check_invariants(settled=True), no running attempt,
    no unsettled reservation) else raise NotSettled; insert the receipt (if any); set
    state 'closed', outcome and outcome_reason (reason, or the one set_state stored), and what became of
    each requirement; emit `job.closed`. Idempotent: returns False, changing nothing, if the job is already closed
    (concurrent closes serialise on the job row: exactly one wins).
    Raises ValueError for an unknown outcome or a job that is not settling."""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES}")
    with conn.transaction():
        job = _lock_job(conn, job_id)
        if job["state"] == "closed":
            return False
        _require_settling(job)
        _, problems = _blockers(conn, job_id)
        problems += ledger.check_invariants(conn, job_id, settled=True)
        if problems:
            raise NotSettled(problems)
        if receipt is not None:
            digest = (candidate_digest or getattr(receipt, "candidate_digest", None)
                      or receipt.payload.get("candidate_digest"))
            conn.execute(
                "INSERT INTO receipts (job_id, candidate_digest, verdict, payload, signature) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (job_id) DO NOTHING",
                (job_id, digest, outcome, Jsonb(receipt.payload), receipt.signature),
            )
        conn.execute(
            "UPDATE jobs SET state = 'closed', outcome = %s, outcome_reason = COALESCE(%s, outcome_reason) "
            "WHERE id = %s",
            (outcome, reason, job_id),
        )
        requirements.settle(conn, job_id, outcome)
        if outcome in requirements.KEPT:        # only now: a result that the project does not go on from says nothing of the next
            _keep_start(conn, job_id)
        outbox.emit(conn, "job.closed", {"job_id": str(job_id), "outcome": outcome, "reason": reason})
        return True


def _keep_start(conn: psycopg.Connection, job_id: UUID) -> None:
    """How the final check could start the project (evidence.metrics["proof"]["start"]), for later rounds."""
    row = conn.execute("SELECT m.chat_id, e.metrics->'proof'->'start' AS start FROM evidence e JOIN chat_messages m ON m.job_id = e.job_id "
                       "WHERE e.job_id = %s AND e.stage = 'final' ORDER BY e.id DESC LIMIT 1", (job_id,)).fetchone()
    if row and row["start"]:
        environment.keep_start(conn, row["chat_id"], environment.Start(row["start"]["command"], row["start"]["url"]))
