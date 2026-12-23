"""Append-only ledger of holds, charges, releases and platform-absorbed overruns.

An account is (job_id, attempt_id); attempt_id None is the job's grading reserve.
The reserve account is the only one that may hold more than once: after a lost grade attempt,
rehold_reserve(job, n) holds it again with ref `grading_reserve:<n>`.
    remaining(account) = holds - charges - releases
    committed(job)     = holds - releases   (charges consume holds, so they don't change it)
User charges on an account can never exceed its hold: any excess is `platform_absorbed`.

hold, charge and release_remaining lock the account's owner row (the attempt, or the job for
the reserve). Those locks last until the caller's outermost transaction commits, so callers
that wrap these calls in a larger transaction keep the account locked for its whole length.

Lock rule (here, in leases and in scheduler): row locks use FOR NO KEY UPDATE, never FOR
UPDATE. Inserting a ledger, attempt or usage_events row takes a FOR KEY SHARE lock on the
referenced jobs/tasks/attempts row (foreign key); FOR UPDATE conflicts with it, so a charge
(holding the attempt, then inserting into ledger -> KEY SHARE on the job) and a fence/complete
(holding the job, then waiting on the attempt) used to deadlock. FOR NO KEY UPDATE keeps
mutual exclusion between these transactions, which never change key columns, without
conflicting with foreign-key locks. Lock order is jobs -> tasks -> attempts everywhere: lock
the job before calling into an attempt account, never the other way round.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import psycopg

from swarm import money

RESERVE_REF = "grading_reserve"


class ReserveRefused(ValueError):
    """rehold_reserve refused: job_not_grading | reserve_held | grade_hold_open | budget."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ChargeResult:
    charged: int
    absorbed: int


@dataclass(frozen=True)
class Totals:
    holds: int
    releases: int
    charges: int
    absorbed: int

    @property
    def committed(self) -> int:
        return self.holds - self.releases


def hold_ref(attempt_id: UUID | None) -> str:
    return RESERVE_REF if attempt_id is None else f"attempt:{attempt_id}"


def _insert(conn, job_id, attempt_id, entry_type: str, amount: int, ref: str) -> bool:
    """Append an entry; False if an entry with the same (job, type, ref) already exists."""
    cur = conn.execute(
        "INSERT INTO ledger (job_id, attempt_id, entry_type, amount_micros, ref) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (job_id, entry_type, ref) DO NOTHING",
        (job_id, attempt_id, entry_type, amount, ref),
    )
    return cur.rowcount == 1


def _lock_account(conn: psycopg.Connection, job_id: UUID, attempt_id: UUID | None) -> None:
    """Lock the account's owner row and check it belongs to `job_id`. Call inside a transaction."""
    if attempt_id is None:
        if conn.execute("SELECT id FROM jobs WHERE id = %s FOR NO KEY UPDATE", (job_id,)).fetchone() is None:
            raise LookupError(f"unknown job {job_id}")
        return
    row = conn.execute("SELECT job_id FROM attempts WHERE id = %s FOR NO KEY UPDATE", (attempt_id,)).fetchone()
    if row is None or row["job_id"] != job_id:
        raise ValueError(f"attempt {attempt_id} does not belong to job {job_id}")


def hold(conn: psycopg.Connection, job_id: UUID, attempt_id: UUID | None, amount: int) -> None:
    """Place the single hold for an account. Idempotent for the same amount.

    Raises ValueError if the account already has a hold of a different amount.
    """
    if amount < 0:
        raise ValueError("hold amount must be >= 0")
    with conn.transaction():
        _lock_account(conn, job_id, attempt_id)
        if _insert(conn, job_id, attempt_id, "hold", amount, hold_ref(attempt_id)):
            return
        existing = conn.execute(
            "SELECT amount_micros FROM ledger WHERE job_id = %s AND entry_type = 'hold' AND ref = %s",
            (job_id, hold_ref(attempt_id)),
        ).fetchone()
        if int(existing["amount_micros"]) != amount:
            raise ValueError(
                f"account {hold_ref(attempt_id)} already holds {existing['amount_micros']}, not {amount}"
            )


def remaining(conn: psycopg.Connection, job_id: UUID, attempt_id: UUID | None) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(CASE entry_type
                              WHEN 'hold' THEN amount_micros
                              WHEN 'charge' THEN -amount_micros
                              WHEN 'release' THEN -amount_micros
                              ELSE 0 END), 0) AS remaining
        FROM ledger WHERE job_id = %s AND attempt_id IS NOT DISTINCT FROM %s
        """,
        (job_id, attempt_id),
    ).fetchone()
    return int(row["remaining"])


def charge(
    conn: psycopg.Connection, job_id: UUID, attempt_id: UUID, cost: int, ref: str
) -> ChargeResult:
    """Charge metered cost against an attempt's hold. Idempotent on (attempt, `ref`).

    The part of `cost` that exceeds the remaining hold is recorded as platform_absorbed.
    A retry with the same ref returns the first result; a different cost raises ValueError.
    Raises ValueError if the attempt has no hold or belongs to another job.

    charge intentionally does not check the attempt's state: usage that arrives late from a
    fenced (lost) or finished attempt must still be reconcilable against its account. Refusing
    NEW requests is the gateway's job: it must call leases.resolve_token before forwarding a
    request, which rejects a fenced or expired lease.
    """
    if cost < 0:
        raise ValueError("cost must be >= 0")
    if attempt_id is None:
        raise ValueError("charges always belong to an attempt")
    ref = f"usage:{attempt_id}:{ref}"
    with conn.transaction():
        _lock_account(conn, job_id, attempt_id)
        prior = conn.execute(
            "SELECT entry_type, amount_micros FROM ledger "
            "WHERE job_id = %s AND ref = %s AND entry_type IN ('charge', 'platform_absorbed')",
            (job_id, ref),
        ).fetchall()
        if prior:
            amounts = {r["entry_type"]: int(r["amount_micros"]) for r in prior}
            result = ChargeResult(amounts.get("charge", 0), amounts.get("platform_absorbed", 0))
            if result.charged + result.absorbed != cost:
                raise ValueError(f"charge {ref} was already recorded with a different cost")
            return result
        has_hold = conn.execute(
            "SELECT 1 FROM ledger WHERE job_id = %s AND attempt_id = %s AND entry_type = 'hold'",
            (job_id, attempt_id),
        ).fetchone()
        if has_hold is None:
            raise ValueError(f"attempt {attempt_id} has no hold to charge against")
        charged = min(cost, remaining(conn, job_id, attempt_id))
        absorbed = cost - charged
        _insert(conn, job_id, attempt_id, "charge", charged, ref)
        if absorbed:
            _insert(conn, job_id, attempt_id, "platform_absorbed", absorbed, ref)
        return ChargeResult(charged, absorbed)


def release_remaining(conn: psycopg.Connection, job_id: UUID, attempt_id: UUID | None) -> int:
    """Release whatever is left on an account. Idempotent. Returns the amount released.

    The release's ref names the account's latest hold (`release:grading_reserve:<n>` after a
    re-hold), so each re-held reserve can be released once.
    """
    with conn.transaction():
        _lock_account(conn, job_id, attempt_id)
        amount = remaining(conn, job_id, attempt_id)
        if amount <= 0:
            return 0
        latest = conn.execute(
            "SELECT ref FROM ledger WHERE job_id = %s AND attempt_id IS NOT DISTINCT FROM %s "
            "AND entry_type = 'hold' ORDER BY id DESC LIMIT 1",
            (job_id, attempt_id),
        ).fetchone()
        if not _insert(conn, job_id, attempt_id, "release", amount, f"release:{latest['ref']}"):
            return 0
        return amount


def rehold_reserve(conn: psycopg.Connection, job_id: UUID, n: int) -> None:
    """Hold the job's grading reserve again for grade attempt `n` (n >= 2), ref `grading_reserve:<n>`.

    After a grade attempt is lost, fence it, release its remaining hold,
    then call this; the next grade dispatch moves the re-held reserve onto its attempt as usual.
    Idempotent on n. Raises ReserveRefused if the job is not grading, the reserve is still held,
    a grade attempt still holds funds, or committed + reserve would exceed the cap.
    """
    if n < 2:
        raise ValueError("re-held reserve generations start at 2")
    ref = f"{RESERVE_REF}:{n}"
    with conn.transaction():
        _lock_account(conn, job_id, None)
        job = conn.execute(
            "SELECT state, cap_micros, grading_reserve_micros FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()
        done = conn.execute(
            "SELECT 1 FROM ledger WHERE job_id = %s AND entry_type = 'hold' AND ref = %s", (job_id, ref)
        ).fetchone()
        if done is not None:
            return
        if job["state"] != "grading":
            raise ReserveRefused("job_not_grading")
        if remaining(conn, job_id, None) > 0:
            raise ReserveRefused("reserve_held")
        open_grade = conn.execute(
            """
            SELECT 1 FROM attempts a JOIN tasks t ON t.id = a.task_id
            JOIN ledger l ON l.job_id = a.job_id AND l.attempt_id = a.id
            WHERE a.job_id = %s AND t.kind = 'grade'
            GROUP BY a.id
            HAVING SUM(CASE l.entry_type WHEN 'hold' THEN l.amount_micros
                                         WHEN 'charge' THEN -l.amount_micros
                                         WHEN 'release' THEN -l.amount_micros ELSE 0 END) > 0
            """,
            (job_id,),
        ).fetchone()
        if open_grade is not None:
            raise ReserveRefused("grade_hold_open")
        amount = int(job["grading_reserve_micros"])
        if not money.fits(committed(conn, job_id), amount, int(job["cap_micros"])):
            raise ReserveRefused("budget")
        _insert(conn, job_id, None, "hold", amount, ref)


def totals(conn: psycopg.Connection, job_id: UUID) -> Totals:
    row = conn.execute(
        """
        SELECT
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'hold'), 0)              AS holds,
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'release'), 0)           AS releases,
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'charge'), 0)            AS charges,
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'platform_absorbed'), 0) AS absorbed
        FROM ledger WHERE job_id = %s
        """,
        (job_id,),
    ).fetchone()
    return Totals(**{k: int(v) for k, v in row.items()})


def committed(conn: psycopg.Connection, job_id: UUID) -> int:
    return totals(conn, job_id).committed


def check_invariants(conn: psycopg.Connection, job_id: UUID, settled: bool = False) -> list[str]:
    """Return human-readable violations; empty list means the job's books are sound."""
    problems: list[str] = []
    job = conn.execute("SELECT cap_micros FROM jobs WHERE id = %s", (job_id,)).fetchone()
    if job is None:
        raise LookupError(f"unknown job {job_id}")
    cap = job["cap_micros"]
    t = totals(conn, job_id)
    if t.charges > cap:
        problems.append(f"charges {t.charges} exceed cap {cap}")
    if t.committed > cap:
        problems.append(f"committed {t.committed} exceeds cap {cap}")
    accounts = conn.execute(
        """
        SELECT attempt_id,
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'hold'), 0)    AS holds,
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'charge'), 0)  AS charges,
          COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'release'), 0) AS releases,
          COUNT(*) FILTER (WHERE entry_type = 'hold')                           AS n_holds
        FROM ledger WHERE job_id = %s GROUP BY attempt_id
        """,
        (job_id,),
    ).fetchall()
    for a in accounts:
        name = a["attempt_id"] or RESERVE_REF
        if a["n_holds"] != 1 and not (a["attempt_id"] is None and a["n_holds"] > 1):
            problems.append(f"account {name} has {a['n_holds']} holds")
        if a["charges"] + a["releases"] > a["holds"]:
            problems.append(f"account {name} charges+releases exceed its hold")
        if settled and a["holds"] - a["charges"] - a["releases"] != 0:
            problems.append(f"account {name} still has an open hold after settlement")
    return problems
