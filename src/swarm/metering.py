"""Rate cards, worst-case reservations, usage recording and supplier throttles.

Per metered gateway request (spec §7.3a):
  try_reserve   - one transaction with the attempt row locked: the attempt must be current, have
                  fewer than MAX_IN_FLIGHT_PER_ATTEMPT unsettled reservations, and
                  remaining(hold) - unsettled reservations >= worst case. Inserts the reservation.
  record_usage  - one transaction: the usage_events row, its ledger charge and the reservation's
                  settlement. Keyed by (attempt, provider_request_id), where provider_request_id
                  is the gateway-generated key (the reservation id), so it charges exactly once.
  release_reservation      - settle without charge (upstream refused or error; nothing billed).
  settle_stale_reservations - charge reservations that were never settled at their worst case.
An attempt's usage is reconciled when unsettled_reservations(attempt) == 0.

Shadow usage (owner-subscription mode) is recorded for reporting only and never reaches the
ledger (§9.7).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from swarm import ledger
from swarm.leases import ActiveLease
from swarm.ledger import ChargeResult
from swarm.money import Rate, Usage, price
from swarm.usage_parse import ParsedUsage

MIN_OUTPUT_TOKENS = 4_096
BYTES_PER_ESTIMATED_TOKEN = 3
MAX_IN_FLIGHT_PER_ATTEMPT = 4


class RateConflict(ValueError):
    """A (version, supplier, model) rate already exists with different prices."""


def insert_rate(conn: psycopg.Connection, version: str, supplier: str, model: str, rate: Rate) -> None:
    """Write a rate card row. Rate cards are immutable once written (jobs pin a version and
    their bills are priced from it): writing the same prices again is a no-op, different
    prices for an existing (version, supplier, model) raise RateConflict."""
    conn.execute(
        """
        INSERT INTO rate_cards (version, supplier, model, input_micros_per_mtok, output_micros_per_mtok,
                                cache_read_micros_per_mtok, cache_write_micros_per_mtok)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (version, supplier, model) DO NOTHING
        """,
        (version, supplier, model, rate.input_per_mtok, rate.output_per_mtok,
         rate.cache_read_per_mtok, rate.cache_write_per_mtok),
    )
    existing = load_rate(conn, version, supplier, model)
    if existing != rate:
        raise RateConflict(
            f"rate card {version} already prices {supplier}/{model} differently ({existing} vs {rate}); "
            f"rate cards are immutable once written: create a new version to change prices")


def upsert_rate(conn: psycopg.Connection, version: str, supplier: str, model: str, rate: Rate) -> None:
    """Kept for callers of the old name: the same insert-only rule as insert_rate (no repricing)."""
    insert_rate(conn, version, supplier, model, rate)


def load_rate(conn: psycopg.Connection, version: str, supplier: str, model: str) -> Rate | None:
    row = conn.execute(
        "SELECT * FROM rate_cards WHERE version = %s AND supplier = %s AND model = %s",
        (version, supplier, model),
    ).fetchone()
    if row is None:
        return None
    return Rate(
        input_per_mtok=int(row["input_micros_per_mtok"]),
        output_per_mtok=int(row["output_micros_per_mtok"]),
        cache_read_per_mtok=int(row["cache_read_micros_per_mtok"]),
        cache_write_per_mtok=int(row["cache_write_micros_per_mtok"]),
    )


def estimate_input_tokens(body: bytes) -> int:
    """Conservative: real tokenisers average well over 3 bytes per token for JSON requests."""
    return -(-len(body) // BYTES_PER_ESTIMATED_TOKEN)


def worst_case_cost(rate: Rate, body: bytes, max_output_tokens: int) -> int:
    """Upper bound for a request: every input token priced at the dearer of input and cache
    write (a request may write its whole prompt to the cache), plus the full output budget."""
    input_rate = max(rate.input_per_mtok, rate.cache_write_per_mtok)
    usage = Usage(input_tokens=estimate_input_tokens(body), output_tokens=max_output_tokens)
    return price(usage, Rate(input_per_mtok=input_rate, output_per_mtok=rate.output_per_mtok))


def output_limit(rate: Rate | None, hold_micros: int, ceiling: int) -> int:
    """Output tokens to allow per request in a session holding `hold_micros`: what a quarter of
    the hold buys, between MIN_OUTPUT_TOKENS and `ceiling`. A request reserves its whole output
    limit, so a session with a small share of the cap could otherwise afford only one or two."""
    if rate is None or rate.output_per_mtok <= 0:
        return ceiling
    return min(ceiling, max(MIN_OUTPUT_TOKENS, hold_micros // 4 * 1_000_000 // rate.output_per_mtok))


def _insert_usage(conn, attempt_id, provider_request_id, model, usage: Usage, cost: int,
                  shadow: bool, estimated: bool, upstream_request_id: str | None = None) -> bool:
    cur = conn.execute(
        """
        INSERT INTO usage_events (attempt_id, provider_request_id, model, input_tokens, output_tokens,
                                  cache_read_tokens, cache_write_tokens, cost_micros, shadow, estimated,
                                  upstream_request_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (attempt_id, provider_request_id) DO NOTHING
        """,
        (attempt_id, provider_request_id, model, usage.input_tokens, usage.output_tokens,
         usage.cache_read_tokens, usage.cache_write_tokens, cost, shadow, estimated, upstream_request_id),
    )
    return cur.rowcount == 1


def record_usage(conn: psycopg.Connection, lease: ActiveLease, provider_request_id: str,
                 parsed: ParsedUsage, rate: Rate, *, reservation_id: UUID | None = None,
                 upstream_request_id: str | None = None, min_cost: int = 0) -> ChargeResult:
    """Insert the usage row, charge it and settle its reservation, in one transaction.

    cost = max(price(parsed.usage, rate), min_cost): the gateway passes the reserved worst case
    as min_cost when usage is incomplete or reports a dimension we do not price.
    Idempotent per provider_request_id: a repeat (even with different usage) inserts nothing and
    returns the first ChargeResult; so does a call after settle_stale_reservations charged the
    same reservation (with provider_request_id = the reservation id).

    Like ledger.charge, this does not check the lease is still live: usage that arrives after
    a fence must still be reconciled. Raises ValueError if the attempt has no hold.
    """
    with conn.transaction():
        # Serialise writers on this attempt's account (the same lock ledger.charge takes), so a
        # duplicate waits for the first writer and then sees its row.
        conn.execute("SELECT 1 FROM attempts WHERE id = %s FOR NO KEY UPDATE", (lease.attempt_id,))
        cost = max(price(parsed.usage, rate), min_cost)
        if not _insert_usage(conn, lease.attempt_id, provider_request_id, parsed.model, parsed.usage,
                             cost, shadow=False, estimated=not parsed.complete,
                             upstream_request_id=upstream_request_id):
            prior = conn.execute(
                "SELECT cost_micros, shadow FROM usage_events "
                "WHERE attempt_id = %s AND provider_request_id = %s",
                (lease.attempt_id, provider_request_id),
            ).fetchone()
            if prior["shadow"]:
                raise ValueError(f"request {provider_request_id} was recorded as shadow usage")
            cost = int(prior["cost_micros"])
        result = ledger.charge(conn, lease.job_id, lease.attempt_id, cost, ref=provider_request_id)
        if reservation_id is not None:
            _settle(conn, reservation_id, lease.attempt_id)
        return result


# ---- reservations ----

@dataclass(frozen=True)
class Reservation:
    id: UUID | None          # None if refused
    refused: str | None      # "lease" (attempt not current) | "in_flight" | "budget" | None
    worst_case: int
    available: int           # remaining hold minus unsettled reservations, before this one


def _unsettled(conn, attempt_id) -> tuple[int, int]:
    row = conn.execute(
        "SELECT count(*) AS n, COALESCE(sum(worst_case_micros), 0) AS total FROM gateway_reservations "
        "WHERE attempt_id = %s AND settled_at IS NULL",
        (attempt_id,),
    ).fetchone()
    return int(row["n"]), int(row["total"])


def try_reserve(conn: psycopg.Connection, lease: ActiveLease, worst_case: int, *, model: str = "",
                now: datetime | None = None, max_in_flight: int = MAX_IN_FLIGHT_PER_ATTEMPT) -> Reservation:
    """Reserve a request's worst-case cost against the attempt's hold (see module docstring).

    Re-checks under the attempt lock that the attempt is still current (running, epoch matches
    the task, job open, and, if `now` is given, the lease unexpired), so a fence that committed
    before this transaction is always seen.
    """
    if worst_case < 0:
        raise ValueError("worst_case must be >= 0")
    with conn.transaction():
        row = conn.execute(
            """
            SELECT a.state, a.epoch, a.lease_expires_at, t.epoch AS task_epoch, j.state AS job_state
            FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id
            WHERE a.id = %s FOR NO KEY UPDATE OF a
            """,
            (lease.attempt_id,),
        ).fetchone()
        current = (row is not None and row["state"] == "running" and row["epoch"] == row["task_epoch"]
                   and row["job_state"] == "open" and (now is None or row["lease_expires_at"] > now))
        if not current:
            return Reservation(None, "lease", worst_case, 0)
        count, held = _unsettled(conn, lease.attempt_id)
        available = ledger.remaining(conn, lease.job_id, lease.attempt_id) - held
        if count >= max_in_flight:
            return Reservation(None, "in_flight", worst_case, available)
        if worst_case > available:
            return Reservation(None, "budget", worst_case, available)
        rid = conn.execute(
            "INSERT INTO gateway_reservations (job_id, attempt_id, model, worst_case_micros, created_at) "
            "VALUES (%s, %s, %s, %s, COALESCE(%s, now())) RETURNING id",
            (lease.job_id, lease.attempt_id, model, worst_case, now),
        ).fetchone()["id"]
        return Reservation(rid, None, worst_case, available)


def reserve(conn: psycopg.Connection, lease: ActiveLease, worst_case: int, **kwargs) -> UUID | None:
    """try_reserve, returning only the reservation id (None if refused for any reason)."""
    return try_reserve(conn, lease, worst_case, **kwargs).id


def _settle(conn, reservation_id: UUID, attempt_id: UUID) -> bool:
    cur = conn.execute(
        "UPDATE gateway_reservations SET settled_at = now() "
        "WHERE id = %s AND attempt_id = %s AND settled_at IS NULL",
        (reservation_id, attempt_id),
    )
    return cur.rowcount == 1


def release_reservation(conn: psycopg.Connection, attempt_id: UUID, reservation_id: UUID) -> bool:
    """Settle a reservation without any charge (the upstream call billed nothing)."""
    return _settle(conn, reservation_id, attempt_id)


def unsettled_reservations(conn: psycopg.Connection, attempt_id: UUID) -> int:
    return _unsettled(conn, attempt_id)[0]


def settle_stale_reservations(conn: psycopg.Connection, attempt_id: UUID, now: datetime,
                              older_than_s: float) -> int:
    """Charge every reservation of the attempt created at or before now - older_than_s and still
    unsettled at its worst case (estimated usage row, provider_request_id = reservation id).
    Settlement (1d) calls this before releasing an attempt's hold; pick older_than_s above the
    gateway's request timeout so live requests settle themselves. Returns how many it settled."""
    with conn.transaction():
        conn.execute("SELECT 1 FROM attempts WHERE id = %s FOR NO KEY UPDATE", (attempt_id,))
        job = conn.execute("SELECT job_id FROM attempts WHERE id = %s", (attempt_id,)).fetchone()
        if job is None:
            return 0
        rows = conn.execute(
            "SELECT id, model, worst_case_micros FROM gateway_reservations "
            "WHERE attempt_id = %s AND settled_at IS NULL AND created_at <= %s ORDER BY created_at",
            (attempt_id, now - timedelta(seconds=older_than_s)),
        ).fetchall()
        for r in rows:
            key, cost = str(r["id"]), int(r["worst_case_micros"])
            if not _insert_usage(conn, attempt_id, key, r["model"] or "unknown", Usage(), cost,
                                 shadow=False, estimated=True):
                cost = int(conn.execute(
                    "SELECT cost_micros FROM usage_events WHERE attempt_id = %s AND provider_request_id = %s",
                    (attempt_id, key)).fetchone()["cost_micros"])
            ledger.charge(conn, job["job_id"], attempt_id, cost, ref=key)
            _settle(conn, r["id"], attempt_id)
        return len(rows)


def record_shadow_usage(conn: psycopg.Connection, attempt_id: UUID, provider_request_id: str,
                        model: str, usage: Usage, rate: Rate | None) -> None:
    """Reporting-only usage (owner-subscription mode). Never touches the ledger. Idempotent."""
    cost = price(usage, rate) if rate is not None else 0
    _insert_usage(conn, attempt_id, provider_request_id, model, usage, cost, shadow=True, estimated=False)


def record_throttle(conn: psycopg.Connection, supplier: str, until: datetime, attempt_id: UUID | None) -> None:
    conn.execute(
        "INSERT INTO supplier_throttles (supplier, until, attempt_id) VALUES (%s, %s, %s)",
        (supplier, until, attempt_id),
    )


def throttled_until(conn: psycopg.Connection, supplier: str, now: datetime) -> datetime | None:
    row = conn.execute(
        "SELECT max(until) AS until FROM supplier_throttles WHERE supplier = %s AND until > %s",
        (supplier, now),
    ).fetchone()
    return row["until"]
