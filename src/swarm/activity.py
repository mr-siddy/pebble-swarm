"""What an agent is doing, step by step, read from its CLI's output while it runs.

Both CLIs print one JSON object a line. A `Reader` turns them into steps: something it said, a file read or
edited, a command, a test run. A step is reported when it starts and again, with the same key, when it ends.

The output belongs to the agent, so nothing here trusts it: lines, texts and the number of steps are bounded,
what cannot be read is dropped, and strings that look like logins or keys are blacked out. Steps are only
shown to the user. No decision about the job, its money or its result reads them.

A new CLI needs one function in READERS: (JSON object, Reader) -> steps.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Iterable
from uuid import UUID

import psycopg

KINDS = ("say", "read", "edit", "search", "run", "test", "other")
MAX_LINE = 1024 * 1024
MAX_STEPS = 2_000                # of one agent; later ones are not recorded
MAX_TEXT = 400
MAX_DETAIL = 160
SHOWN = 300                      # the newest steps of an agent that the web app gets

_SECRET = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+")
_TEST = re.compile(r"\b(pytest|unittest|tox|nox|(npm|pnpm|yarn)( run)? test|(go|cargo|make) test)\b")
_RESULT = re.compile(r"\b\d+ (passed|failed|errors?|skipped|passing|failing)\b|\bno tests ran\b|^OK\b|^FAILED \(|^(ok|FAIL)\s+\S+\s|^test result:")
_FAILED = re.compile(r"\b[1-9]\d* (failed|errors?|failing)\b|^FAILED \(|^FAIL\s|^test result: FAILED")
_HERE = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
_SHELL = re.compile(r"(/\S+/)?(ba|z)?sh")


@dataclass(frozen=True)
class Step:
    key: str                     # the CLI's own id of it
    kind: str                    # one of KINDS
    text: str                    # what was said, the file, or the command
    detail: str = ""             # `+2 −1`, or the last line a test printed
    ok: bool | None = None       # None: still running


def _clean(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    text = " ".join("".join(c for c in text[:limit * 8] if c.isprintable() or c.isspace()).split())
    text = _SECRET.sub("[hidden]", text)
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _short(command: str, repo: str) -> str:
    """A command without the text of the files it writes (`cat > a.py <<'E'`), and without going to the project,
    where it is anyway."""
    out, until = [], None
    for line in command.splitlines():
        if until is not None:
            until = None if line.strip() == until else until
        elif found := _HERE.search(line):
            until = found[2]
            out.append(line[:found.start()].rstrip() + line[found.end():].rstrip() + ";")
        else:
            out.append(line)
    text = "\n".join(out).strip()
    for home in (repo, repo.rstrip("/")):
        for sep in ("&&", ";", "\n"):
            text = re.sub(rf"^cd {re.escape(home)}[ \t]*{sep}\s*", "", text)
    return text.rstrip("; \n") or command


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _tested(output: Any, ok: bool) -> tuple[bool, str]:
    """What a test run said: the last line with a count or a verdict, wherever other commands printed after it. The
    exit code is that of the last command, so tests that failed before it are failed all the same."""
    lines = [x.strip(" =") for x in output[-20_000:].splitlines()] if isinstance(output, str) else []
    line = next((x for x in reversed(lines) if _RESULT.search(x)), "")
    return ok and not _FAILED.search(line), _clean(line, MAX_DETAIL)


class Reader:
    def __init__(self, agent: str, repo: str = "/work/repo", also: Callable[[dict], None] = lambda event: None) -> None:
        """`also` gets every event, too (swarm.vitals)."""
        self._also = also
        self._read, self._repo = READERS[agent], repo.rstrip("/") + "/"
        self._rest, self._skipping = b"", False
        self._open: dict[str, Step] = {}
        self._count = 0

    def feed(self, chunk: bytes) -> list[Step]:
        """The steps in the next piece of output, which may end anywhere."""
        *lines, rest = (self._rest + chunk).split(b"\n")
        out: list[Step] = []
        for line in lines:
            if self._skipping:               # the end of a line that was too long
                self._skipping = False
            elif len(line) <= MAX_LINE:
                out += self._line(line)
        if len(rest) > MAX_LINE:
            self._skipping, rest = True, b""
        self._rest = b"" if self._skipping else rest
        return out

    def _line(self, line: bytes) -> list[Step]:
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                return []
            self._also(event)
            return list(self._read(event, self))
        except (ValueError, TypeError, RecursionError):
            return []

    # ---- for the functions in READERS ----

    def start(self, key: Any, kind: str, text: Any) -> Iterable[Step]:
        text = _clean(text, MAX_TEXT)
        if isinstance(key, str) and 0 < len(key) <= 100 and text and key not in self._open and self._count < MAX_STEPS:
            self._count += 1
            self._open[key] = Step(key, kind, text)
            yield self._open[key]

    def end(self, key: Any, ok: bool, detail: str = "") -> Iterable[Step]:
        if isinstance(key, str) and (step := self._open.pop(key, None)):
            yield replace(step, ok=ok, detail=detail)

    def say(self, text: Any) -> Iterable[Step]:
        key = f"say-{self._count}"
        if list(self.start(key, "say", text)):
            yield from self.end(key, True)

    def running(self, key: Any) -> Step | None:
        return self._open.get(key) if isinstance(key, str) else None

    def file(self, path: Any) -> str:
        return path.removeprefix(self._repo) if isinstance(path, str) else ""

    def command(self, key: Any, command: Any) -> Iterable[Step]:
        if isinstance(command, str):
            command = _short(command, self._repo)
            yield from self.start(key, "test" if _TEST.search(command) else "run", command)


# ---- Claude Code: --output-format stream-json ----

_CLAUDE_TOOLS = {"Read": ("read", "file_path"), "Edit": ("edit", "file_path"), "Write": ("edit", "file_path"),
                 "NotebookEdit": ("edit", "notebook_path"), "Grep": ("search", "pattern"), "Glob": ("search", "pattern"),
                 "WebSearch": ("search", "query"), "WebFetch": ("search", "url")}


def _claude(event: dict, r: Reader) -> Iterable[Step]:
    blocks = _dicts(_dict(event.get("message")).get("content"))
    if event.get("type") == "assistant":
        for b in blocks:
            if b.get("type") == "text":
                yield from r.say(b.get("text"))
            elif b.get("type") == "tool_use":
                name, given = b.get("name"), _dict(b.get("input"))
                if name == "Bash":
                    yield from r.command(b.get("id"), given.get("command"))
                elif isinstance(name, str):
                    kind, field = _CLAUDE_TOOLS.get(name, ("other", ""))
                    yield from r.start(b.get("id"), kind, r.file(given.get(field)) or name)
    elif event.get("type") == "user":
        for b in blocks:
            if b.get("type") == "tool_result" and (step := r.running(b.get("tool_use_id"))):
                detail, ok = "", b.get("is_error") is not True
                if step.kind == "edit":
                    detail = _changed(_dict(event.get("tool_use_result")))
                elif step.kind == "test":
                    said = b.get("content")
                    ok, detail = _tested(said if isinstance(said, str) else "\n".join(str(x.get("text", "")) for x in _dicts(said)), ok)
                yield from r.end(step.key, ok, detail)


def _changed(result: dict) -> str:
    lines = [x for h in _dicts(result.get("structuredPatch")) for x in (h.get("lines") or []) if isinstance(x, str)]
    if not lines and result.get("type") == "create" and isinstance(result.get("content"), str):
        lines = ["+"] * len(result["content"].splitlines())
    plus, minus = (sum(x.startswith(sign) for x in lines) for sign in "+-")
    return " ".join(x for x in (f"+{plus}" if plus else "", f"−{minus}" if minus else "") if x)


# ---- Codex: exec --json ----

def _codex(event: dict, r: Reader) -> Iterable[Step]:
    item, over = _dict(event.get("item")), event.get("type") == "item.completed"
    if not over and event.get("type") != "item.started":
        return
    key, kind = item.get("id"), item.get("type")
    if kind == "agent_message":
        if over:
            yield from r.say(item.get("text"))
        return
    if r.running(key) is None:
        if kind == "command_execution":
            yield from r.command(key, _unwrapped(item.get("command")))
        elif kind == "file_change":
            files = [f for c in _dicts(item.get("changes")) if (f := r.file(c.get("path")))]
            yield from r.start(key, "edit", ", ".join(files))
        elif kind == "web_search":
            yield from r.start(key, "search", item.get("query"))
    if over and (step := r.running(key)):
        failed = item.get("status") == "failed" or item.get("exit_code") not in (None, 0)
        yield from r.end(key, *(_tested(item.get("aggregated_output"), not failed) if step.kind == "test" else (not failed, "")))


def _unwrapped(command: Any) -> Any:
    """Codex runs everything as `/bin/sh -lc '...'`: only the inner command says something."""
    try:
        words = shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return command
    return words[2] if len(words) == 3 and _SHELL.fullmatch(words[0]) and words[1] in ("-c", "-lc") else command


READERS: dict[str, Callable[[dict, Reader], Iterable[Step]]] = {"claude": _claude, "codex": _codex}


# ---- storage ----

def store(conn: psycopg.Connection, attempt_id: UUID, steps: list[Step], now: datetime) -> None:
    with conn.transaction():
        for s in steps:
            conn.execute(
                """
                INSERT INTO activity (attempt_id, key, kind, text, detail, ok, started_at, ended_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (attempt_id, key) DO UPDATE
                SET detail = EXCLUDED.detail, ok = EXCLUDED.ok, ended_at = EXCLUDED.ended_at
                """, (attempt_id, s.key, s.kind, s.text, s.detail, s.ok, now, None if s.ok is None else now))


def of_attempts(conn: psycopg.Connection, attempt_ids: list[UUID], limit: int = SHOWN) -> dict[UUID, list[dict]]:
    """Each agent's newest steps, oldest first."""
    out: dict[UUID, list[dict]] = {}
    for r in conn.execute(
            """
            SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY attempt_id ORDER BY id DESC) AS n
                           FROM activity WHERE attempt_id = ANY(%s)) x WHERE n <= %s ORDER BY id
            """, (attempt_ids, limit)).fetchall():
        out.setdefault(r["attempt_id"], []).append({
            "id": r["id"], "kind": r["kind"], "text": r["text"], "detail": r["detail"], "ok": r["ok"],
            "started_at": r["started_at"].isoformat(), "ended_at": r["ended_at"].isoformat() if r["ended_at"] else None})
    return out
