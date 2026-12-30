"""What the person asked for in a round, one by one (table `requirements`), and what else was agreed when the plan was taken
(`jobs.plan`), so that nobody has to read the orchestrator's plan again."""
from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm.plans import Plan


def keep(conn: psycopg.Connection, job_id: UUID, plan: Plan) -> None:
    """Write down the plan of a round, with who does what (orchestrator.agreed). The first one stays; all of it is there or
    nothing, so a runner that was stopped writes it again."""
    called = {p.label: p.name for p in plan.parts}
    rest = {"assumed": list(plan.assumed), "start": plan.start, "url": plan.url,
            "interfaces": [{"name": x.name, "between": [called[n] for n in x.between], "spec": x.spec} for x in plan.interfaces],
            "owners": [[str(p.agent.id) if p.agent else None, p.why, p.fresh] for p in plan.parts]}
    with conn.transaction():
        if conn.execute("UPDATE jobs SET plan = %s WHERE id = %s AND plan IS NULL", (Jsonb(rest), job_id)).rowcount:
            for r in plan.requirements:
                conn.execute("INSERT INTO requirements (job_id, number, words, proof, expect) VALUES (%s, %s, %s, %s, %s)",
                             (job_id, r.id, r.words, r.proof, r.expect))


def of_job(conn: psycopg.Connection, job_id: UUID) -> list[dict[str, Any]]:
    """As the card shows them: n, words, proof, expect, state, why."""
    return conn.execute("SELECT number AS n, words, proof, expect, state, why FROM requirements WHERE job_id = %s ORDER BY number", (job_id,)).fetchall()


def agreed(conn: psycopg.Connection, job_id: UUID) -> dict[str, Any]:
    """The rest of the plan: `assumed`, `interfaces` with the names of the agents, `start` and `url`. {} if there was none."""
    r = conn.execute("SELECT plan FROM jobs WHERE id = %s", (job_id,)).fetchone()
    return {k: v for k, v in ((r and r["plan"]) or {}).items() if k != "owners"}
