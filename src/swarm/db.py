from __future__ import annotations

from importlib import resources

import psycopg
from psycopg.rows import dict_row

TABLES = (
    "rate_cards", "jobs", "tasks", "attempts", "usage_events",
    "artifacts", "evidence", "ledger", "receipts", "outbox", "supplier_throttles", "gateway_reservations",
    "job_baselines", "job_artifacts", "sources", "experiments", "experiment_runs", "experiment_tries",
    "chats", "chat_messages", "agents", "activity", "vitals", "agent_messages",
    "environments", "requirements", "findings", "preferences",
)


def connect(url: str) -> psycopg.Connection:
    """Autocommit connection; callers group writes with `with conn.transaction():`."""
    return psycopg.connect(url, autocommit=True, row_factory=dict_row)


def apply_schema(conn: psycopg.Connection) -> None:
    """Create or update the schema in one transaction; safe to re-apply."""
    sql = resources.files("swarm").joinpath("schema.sql").read_text()
    with conn.transaction():
        conn.execute(sql)
