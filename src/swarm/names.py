"""What people call an agent: Flint, Opal, Jasper, ... in the order a project's agents came, or those of a job
that belongs to no project.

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


ORCHESTRATOR = "Orchestrator"
# turns that are no agent's: they are called by what they do, and nobody can write to them
HELPERS = {"proof": "Proof writer", "check": "Checker", "merge": "Put together"}


def called(kind: str, nth: int) -> str:
    """The name of one of a project's agents."""
    return ORCHESTRATOR if kind == "orchestrator" else agent_name(nth)


def of_job(conn: psycopg.Connection, job_id: UUID) -> dict[UUID, str]:
    rows = conn.execute("SELECT a.id, g.kind, g.nth, t.role FROM attempts a JOIN tasks t ON t.id = a.task_id "
                        "LEFT JOIN agents g ON g.id = t.agent_id "
                        "WHERE a.job_id = %s AND t.kind IN ('explore', 'merge') ORDER BY a.created_at, a.id", (job_id,)).fetchall()
    out, nth = {}, 0
    for r in rows:
        out[r["id"]] = helper if (helper := r["kind"] is None and HELPERS.get(r["role"])) else agent_name(nth) if r["kind"] is None else called(r["kind"], r["nth"])
        nth += not helper
    return out
