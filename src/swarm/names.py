"""What people call an agent: Flint, Opal, Jasper, ... in the order a project's agents came, or those of a job
that belongs to no project.

A name says nothing about the login or model behind it; that is the agent's `source`. It follows
from the order, so it is the same everywhere and never changes. Only the members of a crew (swarm.crew) are called as the person
named them (`agents.name`), and so are the turns of the one that tests.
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
TESTS = ("proof", "check")
HELPERS = {"proof": "Proof writer", "check": "Checker", "merge": "Put together"}


def called(kind: str, nth: int, name: str | None = None) -> str:
    """The name of one of a project's agents. `name`: the one the person gave it."""
    return ORCHESTRATOR if kind == "orchestrator" else name or agent_name(nth)


def testers(conn: psycopg.Connection, job_ids: list[UUID]) -> dict[UUID, str]:
    """Who writes the hidden tests and checks the results of these rounds, where the person named somebody for it."""
    return {r["job_id"]: r["name"] for r in conn.execute(
        "SELECT m.job_id, x->>'name' AS name FROM chat_messages m, jsonb_array_elements(m.known->'crew') x "
        "WHERE m.job_id = ANY(%s) AND (x->>'tests')::boolean", (job_ids,)).fetchall()}


def helper(role: str, tester: str | None) -> str | None:
    """What a turn is called that is no agent's; None if it is one. `tester`: of its round."""
    return tester if tester and role in TESTS else HELPERS.get(role)


def of_job(conn: psycopg.Connection, job_id: UUID) -> dict[UUID, str]:
    rows = conn.execute("SELECT a.id, g.kind, g.nth, g.name, t.role FROM attempts a JOIN tasks t ON t.id = a.task_id "
                        "LEFT JOIN agents g ON g.id = t.agent_id "
                        "WHERE a.job_id = %s AND t.kind IN ('explore', 'merge') ORDER BY a.created_at, a.id", (job_id,)).fetchall()
    out, nth, tester = {}, 0, testers(conn, [job_id]).get(job_id)
    for r in rows:
        other = r["kind"] is None and helper(r["role"], tester)
        out[r["id"]] = other or (agent_name(nth) if r["kind"] is None else called(r["kind"], r["nth"], r["name"]))
        nth += not other
    return out
