"""What the person asked for in a round, one by one (table `requirements`), and what else was agreed when the plan was taken
(`jobs.plan`), so that nobody has to read the orchestrator's plan again.

When a round ends, each gets the state that the final check of its result found (`settle`). What a result that the project now
has did not prove stays open for the project (`open_of`), until a later round takes it up in the same words, or the person
starts anew. Then the old row says which round that was."""
from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm.plans import Plan, key

KEPT = ("accepted", "inconclusive")     # outcomes whose result the project goes on from
LOOK_ROUNDS = 5                         # what only the person can tell is not repeated for longer
OPEN_SHOWN = 30
NO_RESULT, FAILS = "the round ended without a result that was checked", "not tested, because the result fails other checks"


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


def note_ends(conn: psycopg.Connection, job_id: UUID, ends: dict[str, list]) -> None:
    """What is left open in the result that is frozen (orchestrator.open_ends)."""
    if ends:
        conn.execute("UPDATE jobs SET plan = plan || %s WHERE id = %s AND plan IS NOT NULL", (Jsonb({"ends": ends}), job_id))


def agreed(conn: psycopg.Connection, job_id: UUID) -> dict[str, Any]:
    """The rest of the plan: `assumed`, `interfaces` with the names of the agents, `start` and `url`, and once there is a result
    `ends`, if anything is left open: `undone` (requirements of parts that nobody did) and `risks`. {} if there was none."""
    r = conn.execute("SELECT plan FROM jobs WHERE id = %s", (job_id,)).fetchone()
    return {k: v for k, v in ((r and r["plan"]) or {}).items() if k != "owners"}


def states(conn: psycopg.Connection, job_id: UUID) -> list[dict[str, Any]]:
    """What the final check of the round's result found: n, words, proof, state, why. Nothing is proven that it does not say so of."""
    row = conn.execute("SELECT verdict, metrics FROM evidence WHERE job_id = %s AND stage = 'final' ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
    found = ((row["metrics"].get("proof") or {}).get("requirements") or {}) if row else {}
    out = []
    for r in of_job(conn, job_id):
        own = found.get(str(r["n"]))
        why = NO_RESULT if row is None else "" if r["proof"] == "look" else FAILS if row["verdict"].startswith("rejected") else ""
        out.append({"n": r["n"], "words": r["words"], "proof": r["proof"], "state": own["state"] if own else "unproven", "why": own["why"] if own else why})
    return out


def settle(conn: psycopg.Connection, job_id: UUID, outcome: str) -> None:
    """Write down what became of each requirement, in the transaction that ends the round. If the project goes on from the
    result, a row of an earlier round in the same words is settled by this one: only the newest stays open."""
    mine = states(conn, job_id)
    for r in mine:
        conn.execute("UPDATE requirements SET state = %s, why = %s WHERE job_id = %s AND number = %s", (r["state"], r["why"], job_id, r["n"]))
    if outcome not in KEPT or not mine:
        return
    now = {key(r["words"]): r["state"] for r in mine}
    at = conn.execute("SELECT chat_id, position FROM chat_messages WHERE job_id = %s", (job_id,)).fetchone()
    for old in _open(conn, at["chat_id"], at["position"]) if at else ():
        if state := now.get(key(old["words"])):
            conn.execute("UPDATE requirements SET state = %s, settled_by = %s WHERE job_id = %s AND number = %s",
                         ("proven" if state == "proven" else old["state"], job_id, old["job_id"], old["number"]))


def _open(conn: psycopg.Connection, chat_id: UUID, before: int) -> list[dict[str, Any]]:
    """The newest first; `ago`: how many rounds have ended since, with this one."""
    return conn.execute(
        """
        SELECT r.*, w.ago FROM requirements r JOIN (
            SELECT j.id, row_number() OVER (ORDER BY m.position DESC) AS ago FROM chat_messages m JOIN jobs j ON j.id = m.job_id JOIN chats c ON c.id = m.chat_id
            WHERE m.chat_id = %s AND m.position < %s AND m.position > c.fresh_from AND j.outcome = ANY(%s)) w ON w.id = r.job_id
        WHERE r.state = 'unproven' AND r.settled_by IS NULL ORDER BY w.ago, r.number
        """, (chat_id, before, list(KEPT))).fetchall()


def open_of(conn: psycopg.Connection, chat_id: UUID, before: int = 2**31 - 1) -> tuple[tuple[str, str], ...]:
    """What the project has and nobody proved, the newest first: the person's words, and why. `before`: only of messages before this one."""
    return tuple((r["words"], r["why"] or "only the person can tell") for r in _open(conn, chat_id, before)
                 if r["proof"] != "look" or r["ago"] <= LOOK_ROUNDS)[:OPEN_SHOWN]
