"""The files an agent has changed so far, while it works: read from its container for the person who looks at it.

Nothing is stored, and no decision reads it. It runs in the container with the agent's own rights (`peek_script.py`), so it can
see no more than the agent, and what comes back is not trusted: its size and form are checked, and what looks like a key is
blacked out. When the turn is over, its files come from the patch that was kept, not from here.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

import psycopg

from swarm.activity import _SECRET
from swarm.sandbox import RUNNER_UID

SCRIPT = Path(__file__).with_name("peek_script.py").read_text()
TIMEOUT_S = 10
MOST_BYTES = 16 * 1024 * 1024           # of the answer: a file of 1 MiB can be six times as long in JSON, and its diff twice
FOLDER = "/work/repo"

Look = Callable[[UUID, str], dict]


class Unseen(Exception):
    """The files cannot be read now; the message is for the person."""


def at_work(conn: psycopg.Connection, tenant: str, agent_id: UUID) -> UUID | None:
    """The turn an agent is in, if its changes are its work: those of helpers and of answers are thrown away."""
    row = conn.execute(
        "SELECT a.id FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id "
        "WHERE (t.agent_id = %(a)s OR a.id = %(a)s) AND j.tenant = %(t)s AND a.state = 'running' AND t.kind = 'explore' AND t.role = 'work' "
        "ORDER BY a.created_at DESC LIMIT 1", {"a": agent_id, "t": tenant}).fetchone()
    return row["id"] if row else None


def looker(client: Any, name: Callable[[UUID], str]) -> Look:
    """`client`: Docker's. `name`: of the container of a turn."""
    def look(attempt_id: UUID, path: str) -> dict:
        try:
            run = client.api.exec_create(name(attempt_id), ["timeout", "-s", "KILL", str(TIMEOUT_S), "python3", "-I", "-c", SCRIPT, path],
                                         user=f"{RUNNER_UID}:{RUNNER_UID}", workdir=FOLDER, stderr=False)["Id"]
            got = bytearray()
            for piece in client.api.exec_start(run, stream=True):
                got += piece
                if len(got) > MOST_BYTES:
                    raise Unseen("There is too much to show")
            return read(bytes(got), path)
        except Unseen:
            raise
        except Exception:  # noqa: BLE001 - it is being made or has just ended, or the agent broke its git: nothing depends on it
            raise Unseen("Its files cannot be read at the moment") from None
    return look


def read(said: bytes, path: str) -> dict:
    """The script's answer, piece by piece: the agent could have written it itself."""
    d = json.loads(said)
    hide = _SECRET.sub
    file = d["file"]
    return {"files": [{"path": str(f["path"])[:1_000], "plus": int(f["plus"]), "minus": int(f["minus"]), "gone": bool(f["gone"])} for f in d["files"][:500]],
            "more": int(d["more"]),
            "file": {"path": path, **{k: hide("[hidden]", str(file[k])) for k in ("text", "problem", "diff")}} if path and file else None}
