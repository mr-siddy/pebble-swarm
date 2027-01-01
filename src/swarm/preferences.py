"""How a person wants their orchestrator to work, always: one text for all their projects and one for each project.

Nobody but the orchestrator reads them (swarm.prompts), and they are no part of what is asked for in a message. A round
keeps those it began with, in chat_messages.known.
"""
from __future__ import annotations

from typing import Any

import psycopg

MOST = 12_000                   # characters of one


class PreferencesError(ValueError):
    """Said to the person as it is."""


def cleaned(text: str) -> str:
    """As it is kept: without control characters and halves of characters, which JSON can hold."""
    text = "".join(c for c in text if c.isprintable() or c in "\n\t").strip()
    if len(text) > MOST:
        raise PreferencesError(f"preferences can have at most {MOST:,} characters, not {len(text):,}")
    return text


def of_all(conn: psycopg.Connection, tenant: str) -> str:
    """Those for all projects of this person."""
    r = conn.execute("SELECT text FROM preferences WHERE tenant = %s", (tenant,)).fetchone()
    return r["text"] if r else ""


def keep_for_all(conn: psycopg.Connection, tenant: str, text: str) -> None:
    conn.execute("INSERT INTO preferences (tenant, text) VALUES (%s, %s) ON CONFLICT (tenant) DO UPDATE SET text = EXCLUDED.text", (tenant, text))


def for_round(conn: psycopg.Connection, chat: dict[str, Any]) -> dict[str, dict[str, str]]:
    """What a round that begins now keeps of them; {} if there are none."""
    now = {"all": of_all(conn, chat["tenant"]), "project": chat["preferences"]}
    return {"preferences": now} if any(now.values()) else {}
