"""What a person adds to a message: images, files from outside the project, and files of the project they point at.

The bytes are in the object store, and `chat_messages.files` lists them: {"label", "name", "digest", "size"}, or
{"label", "path"} for what is in the project's copy anyway. `label` is what stands for it in the text: [Image #1] or
@~/notes.pdf. An agent finds them in its container under FOLDER, outside the project, so that they are never a part of
its result; only root can change them there. `noted` tells it where.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable

import psycopg

from swarm.objects import CorruptObject, MissingObject, ObjectStore

log = logging.getLogger("swarm.attached")

FOLDER = "/work/attached"
MAX_FILES = 20                   # with one message
MAX_BYTES = 20_000_000           # of one message together; it stays in an agent's memory
MAX_SENT = 64_000_000            # of a conversation, in one container: the newest first
MAX_LABEL = 1_000
START = "With this message the person gave you the following. Open what you need of it with your tools, images too:"
_NOTE = re.compile(r"\n\n" + re.escape(START) + r"(?:\n- [^\n]*)+")


@dataclass(frozen=True)
class Given:
    """`path`: in the project; else `data`, called `name`."""
    label: str
    name: str = ""
    data: bytes = b""
    path: str | None = None


def problem(given: Iterable[Given]) -> str | None:
    given = list(given)
    if len(given) > MAX_FILES:
        return f"a message can have at most {MAX_FILES} files"
    if sum(len(g.data) for g in given) > MAX_BYTES:
        return f"the files of a message can have at most {MAX_BYTES // 1_000_000} MB together"
    if any(not g.label.strip() or len(g.label) > MAX_LABEL or len(g.path or "") > MAX_LABEL for g in given):
        return "each file needs a label"
    return None


def keep(objects: ObjectStore, given: Iterable[Given]) -> list[dict[str, Any]]:
    out = []
    for nth, g in enumerate(given, 1):
        if g.path is not None:
            out.append({"label": _line(g.label), "path": _line(g.path)})
        else:
            clean = re.sub(r"[^\w.-]+", "-", g.name.replace("\\", "/").rsplit("/", 1)[-1])[-80:]
            out.append({"label": _line(g.label), "name": f"{nth}-{clean or 'file'}", "digest": objects.put(g.data), "size": len(g.data)})
    return out


def _line(text: str) -> str:
    return " ".join(text.replace("\0", "").split())


def noted(text: str, files: list[dict], position: int) -> str:
    """The message as agents get it."""
    if not files:
        return text
    return text.strip() + "\n\n" + START + "".join(
        f"\n- {f['label']}: " + (f"{f['path']} in the project" if "path" in f else f"{FOLDER}/{position}/{f['name']}") for f in files)


def without(text: str) -> str:
    """The message as the person wrote it."""
    return _NOTE.sub("", text)


def clip(text: str, limit: int) -> str:
    """Shortened, but it still says where the files are."""
    text = text.strip()
    said = without(text)
    if len(said) <= limit:
        return text
    return said[:limit].rstrip() + "…" + "".join(_NOTE.findall(text))


def load(objects: ObjectStore, messages: Iterable[dict]) -> dict[str, bytes]:
    """{path under FOLDER: content} of messages with `position` and `files`, the newest first, up to MAX_SENT."""
    out, room = {}, MAX_SENT
    for m in messages:
        for f in m["files"]:
            if "digest" not in f:
                continue
            if f["size"] > room:
                return out
            try:
                out[f"{m['position']}/{f['name']}"] = objects.get(f["digest"])
                room -= f["size"]
            except (MissingObject, CorruptObject, OSError) as e:       # the agent says that it is not there
                log.warning("a file of a message can no longer be read: %r", e)
    return out


def of_turn(conn: psycopg.Connection, objects: ObjectStore, chat_id: Any, job_id: Any) -> dict[str, bytes]:
    """What an agent gets when it starts: the files of this round's message, and of those before that still count."""
    return load(objects, conn.execute(
        "SELECT m.position, m.files FROM chat_messages m JOIN chats c ON c.id = m.chat_id WHERE m.chat_id = %s AND m.files <> '[]' "
        "AND m.position > c.fresh_from AND m.dropped_at IS NULL "
        "AND (m.told_at IS NOT NULL OR m.position <= (SELECT position FROM chat_messages WHERE job_id = %s)) ORDER BY m.position DESC",
        (chat_id, job_id)).fetchall())
