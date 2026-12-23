"""The itemised bill of a job, read from the ledger and usage events (spec §8.6, §9.7).

One line per attempt (explore and grade; grade lines are the grading cost), in dispatch order.
Money comes only from the ledger, so the totals reconcile with `ledger.totals`:
    total_charged  == sum(line.charged)  == ledger charges
    total_absorbed == sum(line.absorbed) == ledger platform_absorbed (never billed to the user)
    open_holds     == holds - charges - releases (0 after settlement)
Tokens and models come from usage_events. Shadow usage (owner-subscription mode) is priced for
reporting only: it is kept in `shadow_*` fields and never appears in `charged`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg

from swarm import ledger


@dataclass(frozen=True)
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"input": self.input, "output": self.output,
                "cache_read": self.cache_read, "cache_write": self.cache_write}


@dataclass(frozen=True)
class BillLine:
    attempt_id: UUID
    kind: str                     # explore | grade | baseline (task kind)
    supplier: str
    state: str                    # attempt state at billing time
    models: tuple[str, ...]       # every model seen in this attempt's usage (real or shadow), sorted
    tokens: Tokens                # real (metered) usage
    requests: int                 # real metered requests
    estimated: int                # how many of them were estimated (incomplete usage / stale reservation)
    hold: int
    charged: int
    absorbed: int                 # platform_absorbed: overrun beyond the hold, not billed
    released: int
    shadow_micros: int = 0
    shadow_tokens: Tokens = Tokens()

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_id": str(self.attempt_id), "kind": self.kind, "supplier": self.supplier,
            "state": self.state, "models": list(self.models), "tokens": self.tokens.to_dict(),
            "requests": self.requests, "estimated_requests": self.estimated,
            "hold_micros": self.hold, "charged_micros": self.charged,
            "absorbed_micros": self.absorbed, "released_micros": self.released,
            "shadow_micros": self.shadow_micros, "shadow_tokens": self.shadow_tokens.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BillLine:
        return cls(UUID(d["attempt_id"]), d["kind"], d["supplier"], d["state"], tuple(d["models"]),
                   Tokens(**d["tokens"]), d["requests"], d["estimated_requests"], d["hold_micros"],
                   d["charged_micros"], d["absorbed_micros"], d["released_micros"],
                   d["shadow_micros"], Tokens(**d["shadow_tokens"]))


@dataclass(frozen=True)
class Bill:
    lines: tuple[BillLine, ...]
    total_charged: int
    total_absorbed: int
    shadow_total: int
    cap: int
    # Beyond the plan's contract (additive): reserve / hold summary and labels.
    job_id: UUID | None = None
    auth_mode: str = "api"
    reserve_micros: int = 0       # the job's grading reserve
    reserve_held: int = 0         # held on the reserve account (attempt_id NULL)
    reserve_released: int = 0     # released from it (incl. moving it onto the grade attempt)
    holds: int = 0                # all holds, every account
    releases: int = 0             # all releases, every account

    @property
    def open_holds(self) -> int:
        return self.holds - self.total_charged - self.releases

    @property
    def grading_charged(self) -> int:
        return sum(line.charged for line in self.lines if line.kind == "grade")

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": str(self.job_id) if self.job_id else None,
            "auth_mode": self.auth_mode,
            "cap_micros": self.cap,
            "lines": [line.to_dict() for line in self.lines],
            "totals": {"charged_micros": self.total_charged, "absorbed_micros": self.total_absorbed,
                       "grading_charged_micros": self.grading_charged},
            "holds": {"held_micros": self.holds, "released_micros": self.releases,
                      "open_micros": self.open_holds},
            "reserve": {"reserve_micros": self.reserve_micros, "held_micros": self.reserve_held,
                        "released_micros": self.reserve_released},
            "shadow": {"total_micros": self.shadow_total,
                       "note": "priced for reporting only; never charged"},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Bill:
        return cls(
            lines=tuple(BillLine.from_dict(x) for x in d["lines"]),
            total_charged=d["totals"]["charged_micros"], total_absorbed=d["totals"]["absorbed_micros"],
            shadow_total=d["shadow"]["total_micros"], cap=d["cap_micros"],
            job_id=UUID(d["job_id"]) if d["job_id"] else None, auth_mode=d["auth_mode"],
            reserve_micros=d["reserve"]["reserve_micros"], reserve_held=d["reserve"]["held_micros"],
            reserve_released=d["reserve"]["released_micros"],
            holds=d["holds"]["held_micros"], releases=d["holds"]["released_micros"],
        )


_LINES = """
SELECT a.id, t.kind, a.supplier, a.state,
  COALESCE(l.hold, 0) AS hold, COALESCE(l.charged, 0) AS charged,
  COALESCE(l.absorbed, 0) AS absorbed, COALESCE(l.released, 0) AS released,
  COALESCE(u.models, '{}') AS models,
  COALESCE(u.requests, 0) AS requests, COALESCE(u.estimated, 0) AS estimated,
  COALESCE(u.input, 0) AS input, COALESCE(u.output, 0) AS output,
  COALESCE(u.cache_read, 0) AS cache_read, COALESCE(u.cache_write, 0) AS cache_write,
  COALESCE(u.shadow_micros, 0) AS shadow_micros,
  COALESCE(u.s_input, 0) AS s_input, COALESCE(u.s_output, 0) AS s_output,
  COALESCE(u.s_cache_read, 0) AS s_cache_read, COALESCE(u.s_cache_write, 0) AS s_cache_write
FROM attempts a
JOIN tasks t ON t.id = a.task_id
LEFT JOIN (
  SELECT attempt_id,
    SUM(amount_micros) FILTER (WHERE entry_type = 'hold')              AS hold,
    SUM(amount_micros) FILTER (WHERE entry_type = 'charge')            AS charged,
    SUM(amount_micros) FILTER (WHERE entry_type = 'platform_absorbed') AS absorbed,
    SUM(amount_micros) FILTER (WHERE entry_type = 'release')           AS released
  FROM ledger WHERE job_id = %(job)s AND attempt_id IS NOT NULL GROUP BY attempt_id
) l ON l.attempt_id = a.id
LEFT JOIN (
  SELECT e.attempt_id,
    array_agg(DISTINCT e.model ORDER BY e.model)                       AS models,
    COUNT(*) FILTER (WHERE NOT e.shadow)                               AS requests,
    COUNT(*) FILTER (WHERE NOT e.shadow AND e.estimated)               AS estimated,
    SUM(e.input_tokens) FILTER (WHERE NOT e.shadow)                    AS input,
    SUM(e.output_tokens) FILTER (WHERE NOT e.shadow)                   AS output,
    SUM(e.cache_read_tokens) FILTER (WHERE NOT e.shadow)               AS cache_read,
    SUM(e.cache_write_tokens) FILTER (WHERE NOT e.shadow)              AS cache_write,
    SUM(e.cost_micros) FILTER (WHERE e.shadow)                         AS shadow_micros,
    SUM(e.input_tokens) FILTER (WHERE e.shadow)                        AS s_input,
    SUM(e.output_tokens) FILTER (WHERE e.shadow)                       AS s_output,
    SUM(e.cache_read_tokens) FILTER (WHERE e.shadow)                   AS s_cache_read,
    SUM(e.cache_write_tokens) FILTER (WHERE e.shadow)                  AS s_cache_write
  FROM usage_events e JOIN attempts x ON x.id = e.attempt_id
  WHERE x.job_id = %(job)s GROUP BY e.attempt_id
) u ON u.attempt_id = a.id
WHERE a.job_id = %(job)s
ORDER BY a.created_at, a.id
"""

_RESERVE = """
SELECT COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'hold'), 0)    AS held,
       COALESCE(SUM(amount_micros) FILTER (WHERE entry_type = 'release'), 0) AS released
FROM ledger WHERE job_id = %s AND attempt_id IS NULL
"""


def itemise(conn: psycopg.Connection, job_id: UUID) -> Bill:
    """Build the job's bill in one read-only snapshot. Raises LookupError for an unknown job."""
    outermost = conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with conn.transaction():
        if outermost:  # one consistent snapshot; inside a caller's transaction, use theirs
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        job = conn.execute("SELECT cap_micros, grading_reserve_micros, auth_mode FROM jobs WHERE id = %s",
                           (job_id,)).fetchone()
        if job is None:
            raise LookupError(f"unknown job {job_id}")
        rows = conn.execute(_LINES, {"job": job_id}).fetchall()
        reserve = conn.execute(_RESERVE, (job_id,)).fetchone()
        totals = ledger.totals(conn, job_id)
    lines = tuple(
        BillLine(
            attempt_id=r["id"], kind=r["kind"], supplier=r["supplier"], state=r["state"],
            models=tuple(r["models"]),
            tokens=Tokens(int(r["input"]), int(r["output"]), int(r["cache_read"]), int(r["cache_write"])),
            requests=int(r["requests"]), estimated=int(r["estimated"]),
            hold=int(r["hold"]), charged=int(r["charged"]), absorbed=int(r["absorbed"]),
            released=int(r["released"]), shadow_micros=int(r["shadow_micros"]),
            shadow_tokens=Tokens(int(r["s_input"]), int(r["s_output"]), int(r["s_cache_read"]),
                                 int(r["s_cache_write"])),
        )
        for r in rows
    )
    charged = sum(line.charged for line in lines)
    absorbed = sum(line.absorbed for line in lines)
    if (charged, absorbed) != (totals.charges, totals.absorbed):
        raise RuntimeError(f"bill for job {job_id} does not reconcile with the ledger")
    return Bill(
        lines=lines, total_charged=charged, total_absorbed=absorbed,
        shadow_total=sum(line.shadow_micros for line in lines), cap=int(job["cap_micros"]),
        job_id=job_id, auth_mode=job["auth_mode"], reserve_micros=int(job["grading_reserve_micros"]),
        reserve_held=int(reserve["held"]), reserve_released=int(reserve["released"]),
        holds=totals.holds, releases=totals.releases,
    )

