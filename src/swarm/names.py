"""What people call an agent: Flint, Opal, Jasper, ... in the order a job's agents started.

A name says nothing about the login or model behind it; that is the agent's `source`. It follows
from the order, so it is the same everywhere and never changes.
"""
from __future__ import annotations

from uuid import UUID

import psycopg

NAMES = ("Flint", "Opal", "Jasper", "Slate", "Amber", "Onyx", "Coral", "Basalt", "Pearl", "Quartz",
         "Garnet", "Marble", "Topaz", "Agate", "Cobalt", "Granite", "Jade", "Beryl", "Sienna", "Pumice")


def agent_name(nth: int) -> str:
    """The name of a job's nth agent, from 0. After the last name they start again: Flint-2, Opal-2."""
    again, i = divmod(nth, len(NAMES))
    return NAMES[i] + (f"-{again + 1}" if again else "")


def of_job(conn: psycopg.Connection, job_id: UUID) -> dict[UUID, str]:
    rows = conn.execute("SELECT a.id FROM attempts a JOIN tasks t ON t.id = a.task_id "
                        "WHERE a.job_id = %s AND t.kind = 'explore' ORDER BY a.created_at, a.id", (job_id,))
    return {r["id"]: agent_name(i) for i, r in enumerate(rows.fetchall())}
