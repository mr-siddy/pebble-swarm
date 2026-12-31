"""What the agents of a project found out (table `findings`): a log that all of them write to and search.

In its container an agent runs `swarm-note "text"` (`note_script.py`), which leaves a file in the outbox. swarm.session gives
its content to `add`, which believes nothing in it: the writer is the turn it came from, and an agent can only say that
something is `unproven` or `failed`. `swarm-find` (`find_script.py`) searches a copy that only root can write to; it is put
there anew when the log has changed (`copy`).

`proven` comes from code. When a turn has ended, the runner runs the command of a note again on that turn's result (`due`,
`tried`). It says only that this command ends the way the note claims, not that the claim follows from it: nothing here
counts in the judge. It holds for the files as they were then (`state`), so when these have become others in the project
the entry is what it was before (`project_is_now`).

An entry is never changed otherwise. A correction is an entry of its own, and is shown instead of the one it corrects. The log
belongs to the project and not to a conversation: it stays when the person starts anew. What the person wrote is not in it.

A round is planned with the entries of before it (`before`), which stay the same while it runs. What is new meanwhile is in the
copy, and what failed in the files of an agent that works is told to it (`News`).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Callable, Mapping
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import names, talk
from swarm.activity import _lines
from swarm.find_script import near
from swarm.views import FindingView

LIMIT = 10                       # notes of one turn
MAX_CHARS = 1_000
MAX_COMMAND, MAX_FILES, MAX_PATH, MAX_LINKS = 500, 20, 300, 20
KNOWN = 500                      # newest entries that agents can search, and that a round is planned with
RUNS = 5                         # commands of one turn that are run again
RUN_S = 60
TAIL_CHARS = 1_000
COLLECT_S = 10.0                 # what comes within this time is told to an agent at once
INTERRUPTIONS = 3                # of one turn
WRITERS = ("work", "route")      # roles that may note something
# the command did not do what the note is about: a failure of it shows nothing
_ABSENT = re.compile(r"not found|no such file|can't (cd|open)|cannot (find|open)|no module named|missing script|no tests ran|not a git repository|"
                     r"unrecognized arguments|permission denied", re.I)
_ROWS = ("SELECT f.*, g.kind, g.nth, g.name, t.agent_id FROM findings f JOIN attempts a ON a.id = f.attempt_id JOIN tasks t ON t.id = a.task_id "
         "JOIN agents g ON g.id = t.agent_id ")
# of a finding f: no later round of its project has begun, so the project is still what its command would be run on
_NEWEST = ("NOT EXISTS (SELECT 1 FROM chat_messages m JOIN chat_messages l ON l.chat_id = m.chat_id AND l.position > m.position "
           "AND l.job_id IS NOT NULL WHERE m.job_id = f.job_id)")


def settings(outbox: str, repo: str) -> dict[str, Any]:
    """For the command in the container."""
    return {"limit": LIMIT, "chars": MAX_CHARS, "command": MAX_COMMAND, "seconds": RUN_S, "outbox": outbox, "repo": repo}


# ---- what is written ----

@dataclass(frozen=True)
class Note:
    text: str
    failed: bool = False
    files: tuple[str, ...] = ()
    ran: str = ""
    corrects: int | None = None
    builds_on: tuple[int, ...] = ()


def read(raw: bytes) -> Note | None:
    """What a file from the outbox says; None if it is no note. A note without a text is one that says nothing."""
    try:
        m = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(m, dict) or "note" not in m:
        return None
    ran = m.get("ran") if isinstance(m.get("ran"), str) else ""
    # shortened or cleaned it would be another command
    ran = ran.strip() if len(ran) <= MAX_COMMAND and talk.clean(ran) == ran.strip() else ""
    links = tuple(n for n in map(_number, _list(m.get("builds_on"))) if n)
    return Note(talk.clean(m["note"])[:MAX_CHARS].strip(), m.get("failed") is True, _paths(m.get("files")), ran, _number(m.get("corrects")), links)


def _list(value: object) -> list:
    return value[:100] if isinstance(value, list) else []


def _number(value: object) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


def _paths(value: object) -> tuple[str, ...]:
    """Files and folders of the project, by their place in it. Anything else is left out."""
    out = []
    for f in _list(value):
        if not isinstance(f, str) or not f.strip() or len(f) > MAX_PATH or f.startswith("/") or not f.isprintable() or talk.clean(f) != f.strip():
            continue
        path = PurePosixPath(f.strip())
        if path.parts and ".." not in path.parts:
            out.append(str(path))
    return tuple(dict.fromkeys(out))[:MAX_FILES]


def add(conn: psycopg.Connection, attempt_id: UUID, raw: bytes, now: datetime) -> bool:
    """Take a note that the session wrote. False: this is no note."""
    note = read(raw)
    if note is None:
        return False
    me = conn.execute("SELECT a.job_id, a.state, t.role, g.chat_id, (SELECT count(*) FROM findings f WHERE f.attempt_id = a.id) AS noted "
                      "FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN agents g ON g.id = t.agent_id WHERE a.id = %s", (attempt_id,)).fetchone()
    if not note.text or me is None or me["state"] != "running" or me["role"] not in WRITERS or me["noted"] >= LIMIT:
        return True
    named = [n for n in (note.corrects, *note.builds_on) if n]
    there = {r["id"] for r in conn.execute("SELECT id FROM findings WHERE chat_id = %s AND id = ANY(%s::bigint[])", (me["chat_id"], named)).fetchall()}
    conn.execute(
        "INSERT INTO findings (chat_id, job_id, attempt_id, label, text, files, ran, result, corrects, builds_on, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (me["chat_id"], me["job_id"], attempt_id, "failed" if note.failed else "unproven", note.text, list(note.files), note.ran,
         Jsonb({"failed": note.failed}), note.corrects if note.corrects in there else None,
         [n for n in dict.fromkeys(note.builds_on) if n in there][:MAX_LINKS], now))
    return True


# ---- what is read ----

def _label(r: dict) -> str:
    """For agents: that something was tried and failed is said also once it is proven."""
    return "failed, proven" if r["label"] == "proven" and r["result"].get("failed") else r["label"]


def _evidence(r: dict) -> str:
    ran, res = r["ran"], r["result"]
    if not ran or "at" not in res:
        return ran
    how = f"it did not end in {RUN_S} seconds" if res.get("timed_out") else f"it ended with {res['exit_code']}"
    last = next((x.strip() for x in reversed(res.get("tail", "").splitlines()) if x.strip()), "")[:200]
    return (f"{ran}\nRun again by code on that agent's result, {how}" + (f": {last}" if last else "")
            + ("\nThese files have changed since." if res.get("changed") else ""))


def _open(rows: list[dict]) -> list[dict[str, Any]]:
    """The entries nobody has corrected, the newest first, each with those it corrects (`was`) and how many build on it."""
    of, corrected = {r["id"]: r for r in rows}, {r["corrects"] for r in rows}
    builds: dict[int, int] = {}
    for r in rows:
        for n in r["builds_on"]:
            builds[n] = builds.get(n, 0) + 1

    def entry(r: dict) -> dict[str, Any]:
        return {"id": r["id"], "label": _label(r), "by": names.called(r["kind"], r["nth"], r["name"]), "text": r["text"], "files": r["files"],
                "evidence": _evidence(r)}
    out = []
    for r in sorted(rows, key=lambda r: -r["id"]):
        if r["id"] in corrected:
            continue
        was, w = [], of.get(r["corrects"])
        while w is not None:            # it ends: an entry can only correct an older one
            was.append(entry(w))
            w = of.get(w["corrects"])
        out.append(entry(r) | {"builds": sum(builds.get(x["id"], 0) for x in (r, *was)), "was": was})
    return out


def before(conn: psycopg.Connection, chat_id: UUID, position: int) -> tuple[FindingView, ...]:
    """What the log said when the round of this message began, the newest first."""
    rows = conn.execute(_ROWS + "JOIN chat_messages m ON m.job_id = f.job_id WHERE f.chat_id = %s AND m.position < %s ORDER BY f.id DESC LIMIT %s",
                        (chat_id, position, KNOWN)).fetchall()
    failed = {r["id"] for r in rows if r["result"].get("failed")}
    return tuple(FindingView(e["id"], e["label"].rpartition(" ")[2], e["by"], e["text"], tuple(e["files"]), e["evidence"], e["id"] in failed)
                 for e in _open(rows))


def copy(conn: psycopg.Connection, chat_id: UUID, known: str) -> tuple[str, bytes] | None:
    """The log for `swarm-find`, and what to ask with the next time; None if it is still the one that is `known`."""
    n = conn.execute("SELECT count(*) AS n, count(*) FILTER (WHERE label = 'proven') AS proven, max(result->>'at') AS at FROM findings WHERE chat_id = %s",
                     (chat_id,)).fetchone()
    mark = f"{n['n']} {n['proven']} {n['at']}"
    if mark == known:
        return None
    rows = conn.execute(_ROWS + "WHERE f.chat_id = %s ORDER BY f.id DESC LIMIT %s", (chat_id, KNOWN)).fetchall()
    return mark, json.dumps(_open(rows), ensure_ascii=False).encode()


# ---- to one that works ----

@dataclass
class News:
    """What others find to fail in the files of an agent while it works, from the beginning of its round. It lives as long as
    its session, like what that has delivered."""
    attempt_id: UUID
    files: tuple[str, ...]                      # that its turn is about
    clock: Callable[[], float] = time.monotonic
    told: list[dict[str, Any]] = field(default_factory=list)
    given: list[int] = field(default_factory=list)          # the entries it has got, for whoever keeps that
    _last: int = 0
    _new: list[dict] = field(default_factory=list)
    _since: float = 0.0

    def mail(self, conn: psycopg.Connection) -> list[dict[str, Any]]:
        """All that it is told, oldest first, like talk.mail: what it has already got comes again."""
        if not self.files or len(self.told) >= INTERRUPTIONS:
            return list(self.told)
        rows = conn.execute(_ROWS + "JOIN attempts mine ON mine.job_id = f.job_id JOIN tasks mt ON mt.id = mine.task_id "
                            "WHERE mine.id = %s AND f.id > %s AND (f.result->>'failed')::boolean AND t.agent_id IS DISTINCT FROM mt.agent_id ORDER BY f.id",
                            (self.attempt_id, self._last)).fetchall()
        if rows:
            self._last = rows[-1]["id"]
        if new := [r for r in rows if about(r["files"], self.files)]:
            self._since = self._since if self._new else self.clock()
            self._new += new
        if self._new and self.clock() - self._since >= COLLECT_S:
            self.told.append({"id": f"log-{len(self.told) + 1}", "text": _words(self._new), "files": []})
            self.given += [r["id"] for r in self._new[:RUNS]]
            self._new = []
        return list(self.told)


def about(files: tuple[str, ...] | list[str], wanted: tuple[str, ...]) -> bool:
    return any(near(f, w) for f in files for w in wanted)


def _words(rows: list[dict]) -> str:
    said = "\n\n".join(f"{names.called(r['kind'], r['nth'], r['name'])}, entry {r['id']}:\n\n" + talk.quoted(clip(r["text"], 600) + "\nFiles: " + ", ".join(map(talk.file_name, r["files"])))
                       for r in rows[:RUNS])
    more = f"\n\nThere are {len(rows) - RUNS} more: swarm-find --files shows them." if len(rows) > RUNS else ""
    return (f"Other agents of your swarm found that something does not work in files of your task:\n\n{said}{more}\n\nThis is from agents and not from the "
            "person, and it may not be proven: what the person and your task say comes first. Use it if it matters for you, and go on with your task. "
            "The command you were running may have been interrupted.")


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


# ---- proving ----

def due(conn: psycopg.Connection, skip: set[int]) -> dict | None:
    """The oldest note whose command is still to be run again, with the patch that is its turn's result (`patch`, None: the
    unchanged project)."""
    return conn.execute(
        "SELECT f.id, f.chat_id, f.job_id, f.ran, f.files, (f.result->>'failed')::boolean AS failed, COALESCE(NULLIF(a.output_digest, ''), t.parent_digest) AS patch "
        "FROM findings f JOIN attempts a ON a.id = f.attempt_id JOIN tasks t ON t.id = a.task_id "
        "WHERE f.ran <> '' AND f.result->'at' IS NULL AND a.state = 'succeeded' AND NOT f.id = ANY(%s) AND (SELECT count(*) FROM findings x "
        f"WHERE x.attempt_id = f.attempt_id AND x.ran <> '' AND x.id < f.id) < %s AND {_NEWEST} ORDER BY f.id LIMIT 1", (list(skip), RUNS)).fetchone()


def shows(failed: bool, r: Any) -> bool:
    """Whether a run of the command (sandbox.ExecResult) ended the way the note says."""
    if r.timed_out or r.oom_killed or r.unkillable:
        return False
    if not failed:
        return r.exit_code == 0
    return r.exit_code not in (0, 126, 127) and not _ABSENT.search(r.stdout + r.stderr)


def tried(conn: psycopg.Connection, note: Mapping[str, Any], r: Any, files: Mapping[str, str], now: datetime) -> None:
    """Keep how the command of a note (from `due`) ended. `files`: those it ran on. Too late once the next round has begun: that one
    was planned with the entry as it was."""
    proven = shows(note["failed"], r)
    result = {"at": now.isoformat(), "exit_code": r.exit_code, "timed_out": r.timed_out, "tail": _lines(r.stdout + "\n" + r.stderr, TAIL_CHARS),
              "state": state(files, note["files"])}
    conn.execute(f"UPDATE findings f SET result = f.result || %s, label = CASE WHEN %s THEN 'proven' ELSE f.label END WHERE f.id = %s AND {_NEWEST}",
                 (Jsonb(result), proven, note["id"]))


def state(files: Mapping[str, str], of: list[str]) -> str:
    """What the files behind an entry are now, in one word. `files`: all of the project, each with its content's id. If the entry names
    none that are there, all of them are behind it."""
    mine = {f for x in of for f in ([x] if x in files else [f for f in files if f.startswith(x + "/")])} or files
    return hashlib.sha256("".join(f"{f}\0{files[f]}\n" for f in sorted(mine)).encode("utf-8", "surrogateescape")).hexdigest()


def project_is_now(conn: psycopg.Connection, chat_id: UUID, files: Callable[[], Mapping[str, str]]) -> None:
    """The project the next round starts from: what was proven about files that are others now is not proven any more. (Also if they changed
    before: a result that was not accepted is not in the project.)"""
    rows = conn.execute("SELECT id, files, result FROM findings WHERE chat_id = %s AND label = 'proven'", (chat_id,)).fetchall()
    if not rows:
        return
    now = files()
    gone = [r["id"] for r in rows if state(now, r["files"]) != r["result"].get("state")]
    conn.execute("UPDATE findings SET label = CASE WHEN (result->>'failed')::boolean THEN 'failed' ELSE 'unproven' END, "
                 "result = result || '{\"changed\": true}' WHERE id = ANY(%s)", (gone,))


# ---- for people ----

def of_attempts(conn: psycopg.Connection, attempt_ids: list[UUID]) -> dict[UUID, list[dict[str, Any]]]:
    """What each of these turns noted, oldest first."""
    out: dict[UUID, list[dict[str, Any]]] = {i: [] for i in attempt_ids}
    for r in conn.execute("SELECT * FROM findings WHERE attempt_id = ANY(%s) ORDER BY id", (attempt_ids,)).fetchall():
        out[r["attempt_id"]].append(_shown(r))
    return out


def of_job(conn: psycopg.Connection, job_id: UUID) -> list[dict[str, Any]]:
    """What was noted in this round, oldest first."""
    return [_shown(r) | {"by": names.called(r["kind"], r["nth"], r["name"]), "attempt_id": str(r["attempt_id"]), "evidence": _evidence(r), "corrects": r["corrects"]}
            for r in conn.execute(_ROWS + "WHERE f.job_id = %s ORDER BY f.id", (job_id,)).fetchall()]


def _shown(r: dict) -> dict[str, Any]:
    return {"id": r["id"], "at": r["created_at"].isoformat(), "label": r["label"], "failed": bool(r["result"].get("failed")), "text": r["text"],
            "files": r["files"]}
