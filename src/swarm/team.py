"""The agents of a project's swarm (table `agents`): who they are, their conversations, and what is said to them.

An agent has a name, a login and a conversation that goes on over many turns; a turn is an attempt. The CLI's own files
of the conversation are kept as <home>/chats/<chat>/agents/<agent>.tgz (written by swarm.session).

A message to an agent that works now is told in the turn it is in (`chat_messages.attempt_id`); `told_at` is set when the
CLI got it. If its turn ended first, the message waits like any other, and becomes the agent's next task.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import attached, crew, names
from swarm.crew import Mate, Want
from swarm.money import Usage

ORCHESTRATOR, WORKER = "orchestrator", "worker"
MAX_AREA = 100                  # patterns of one agent


@dataclass(frozen=True)
class Member:
    id: UUID
    chat_id: UUID
    kind: str
    nth: int
    source: str
    cli: str
    session: str
    spent: dict[str, Usage]
    retired: bool
    pick: Want = Want()             # the person's choice for this agent alone
    given: Want = Want()            # what the orchestrator gave it
    area: tuple[str, ...] = ()      # file patterns it was given, the newest first
    named: str | None = None        # by the person, for a member of a crew

    @property
    def name(self) -> str:
        return names.called(self.kind, self.nth, self.named)


def _member(r: dict | None) -> Member | None:
    if r is None:
        return None
    return Member(r["id"], r["chat_id"], r["kind"], r["nth"], r["source"], r["cli"], r["session"],
                  {m: Usage(**u) for m, u in r["spent"].items()}, r["retired_at"] is not None, crew.want(r["pick"]), crew.want(r["given"]), tuple(r["area"]), r["name"])


def get(conn: psycopg.Connection, agent_id: UUID) -> Member | None:
    return _member(conn.execute("SELECT * FROM agents WHERE id = %s", (agent_id,)).fetchone())


def of_chat(conn: psycopg.Connection, chat_id: UUID, *, retired: bool = False) -> list[Member]:
    """The orchestrator first, then the others in the order they came."""
    return [_member(r) for r in conn.execute(
        "SELECT * FROM agents WHERE chat_id = %s AND (%s OR retired_at IS NULL) ORDER BY kind, nth", (chat_id, retired)).fetchall()]


def add(conn: psycopg.Connection, chat_id: UUID, kind: str, source: str, cli: str, nth: int | None = None) -> Member:
    """`nth`: its number, if that is free; else the next one."""
    return _member(conn.execute(
        "INSERT INTO agents (chat_id, kind, nth, source, cli) SELECT %(c)s, %(k)s, CASE WHEN %(n)s::int IS NULL OR %(n)s = ANY(array_agg(nth)) "
        "THEN COALESCE(max(nth) + 1, 0) ELSE %(n)s END, %(s)s, %(a)s "
        "FROM agents WHERE chat_id = %(c)s AND kind = %(k)s RETURNING *",
        {"c": chat_id, "k": kind, "s": source, "a": cli, "n": nth}).fetchone())


def follow(conn: psycopg.Connection, chat_id: UUID, mates: tuple[Mate, ...], now: datetime) -> None:
    """From now on the project has these agents and no others. One that keeps its name keeps what it remembers."""
    there, stay = [m for m in of_chat(conn, chat_id) if m.kind == WORKER], []
    for mate in crew.builders(mates):
        m = next((m for m in there if m.name.lower() == mate.name.lower()), None) or add(conn, chat_id, WORKER, "", "")
        conn.execute("UPDATE agents SET name = %s, given = '{}' WHERE id = %s", (mate.name, m.id))
        stay.append(m.id)
    conn.execute("UPDATE agents SET retired_at = %s WHERE id = ANY(%s)", (now, [m.id for m in there if m.id not in stay]))


def move(conn: psycopg.Connection, agent_id: UUID, source: str, cli: str) -> Member:
    """It goes on with another login, or starts anew with its own: with a new conversation."""
    return _member(conn.execute("UPDATE agents SET source = %s, cli = %s, session = '', spent = '{}' WHERE id = %s RETURNING *",
                                (source, cli, agent_id)).fetchone())


def give(conn: psycopg.Connection, agent_id: UUID, want: Want) -> None:
    conn.execute("UPDATE agents SET given = %s WHERE id = %s", (Jsonb(want.kept()), agent_id))


def own(conn: psycopg.Connection, m: Member, area: tuple[str, ...]) -> None:
    """These files are its own from now on, too."""
    if set(area) - set(m.area):
        conn.execute("UPDATE agents SET area = %s WHERE id = %s", (list(dict.fromkeys((*area, *m.area)))[:MAX_AREA], m.id))


def picks(conn: psycopg.Connection, chat_id: UUID) -> dict[str, dict]:
    """The person's choices for the orchestrator and for each kind of agent."""
    return conn.execute("SELECT picks FROM chats WHERE id = %s", (chat_id,)).fetchone()["picks"]


def picked(conn: psycopg.Connection, chat_id: UUID, who: str | UUID, want: Want | None) -> None:
    """`who`: "orchestrator", a kind, or an agent. None takes the choice back."""
    if isinstance(who, UUID):
        conn.execute("UPDATE agents SET pick = %s WHERE id = %s AND chat_id = %s", (Jsonb(want.kept() if want else {}), who, chat_id))
    else:
        conn.execute("UPDATE chats SET picks = (picks - %s) || %s WHERE id = %s", (who, Jsonb({who: want.kept()} if want else {}), chat_id))


def keep(conn: psycopg.Connection, agent_id: UUID, session: str, spent: dict[str, Usage]) -> None:
    conn.execute("UPDATE agents SET session = %s, spent = %s WHERE id = %s",
                 (session, Jsonb({m: asdict(u) for m, u in spent.items()}), agent_id))


def file(home: Path, m: Member) -> Path:
    return Path(home).resolve() / "chats" / str(m.chat_id) / "agents" / f"{m.id}.tgz"


def running(conn: psycopg.Connection, agent_id: UUID, *, reply: bool = False) -> UUID | None:
    """The turn it is in now. One in which it only answers another agent (swarm.talk) counts if `reply`: nothing can be told
    to it there, because what it changes is thrown away."""
    r = conn.execute("SELECT a.id FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id "
                     "WHERE t.agent_id = %s AND a.state = 'running' AND j.state = 'open' AND (%s OR t.role <> 'reply') LIMIT 1", (agent_id, reply)).fetchone()
    return r["id"] if r else None


# ---- what is said while it works ----

def mail(conn: psycopg.Connection, attempt_id: UUID) -> list[dict[str, Any]]:
    return [{"id": str(r["id"]), "text": from_person(attached.noted(r["text"], r["files"], r["position"])),
             "position": r["position"], "files": r["files"]} for r in conn.execute(
        "SELECT id, text, position, files FROM chat_messages WHERE attempt_id = %s AND told_at IS NULL AND dropped_at IS NULL "
        "ORDER BY position", (attempt_id,)).fetchall()]


def from_person(text: str) -> str:
    return ("The person writes to you while you work:\n\n" + text + "\n\nTake it into account and go on with your task; if it "
            "changes your task, follow it. The command you were running may have been interrupted.")


def told(conn: psycopg.Connection, attempt_id: UUID, message_id: str, now: datetime) -> None:
    try:
        mid = UUID(message_id)
    except ValueError:
        return
    conn.execute("UPDATE chat_messages SET told_at = %s WHERE id = %s AND attempt_id = %s AND told_at IS NULL", (now, mid, attempt_id))
