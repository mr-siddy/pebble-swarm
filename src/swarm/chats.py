"""Tasks somebody types: a chat is a conversation about one private copy of a project.

Each message becomes one job, on an `open` task (swarm.tasks) this module writes. The agents start
from what the last message left behind, so "now add a test for it" works. Under <home>/chats/<id>:

  repo/                  a git repository swarmd owns: an empty project, or a copy of a folder
  tasks/<n>/<name>/      the task folder of message n (task.toml, prompt.md)

The folder it was copied from is only ever read; results stay in the copy until the user takes
them. A copy leaves out what git ignores, version control and dependency directories, and files
that look like secrets, because agents can read everything in it and may have internet access.

Order on disk and in the database: the repository and task folder are written first, then the job
and the message row in one transaction. A crash in between leaves unused files, never a message
without its job.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable
from uuid import UUID

import psycopg

from swarm import gate
from swarm.objects import CorruptObject, MissingObject, ObjectStore

IMAGE = "swarm-task-python:2"
MAX_TEXT = 20_000
MAX_FILES = 10_000
MAX_BYTES = 50 * 1024 * 1024
TITLE_CHARS = 80
HISTORY_CHARS = 6_000                 # of earlier messages and answers, in a follow-up's prompt
ANSWER_CHARS = 1_500
KEEP = ("accepted", "inconclusive")   # outcomes whose finalist the next message builds on

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
             ".venv", "venv", ".tox", ".ssh", ".aws", ".gnupg", ".claude", ".codex"}
SECRET_FILES = (".env", ".env.*", ".envrc", "secrets.y*ml", "secrets.json", "secrets.toml", "service-account*.json", "*.tfvars", "*.tfvars.json",
                "*.tfstate", "*.tfstate.*", ".htpasswd", "*.jks", "*.keystore", "*.kdbx", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "id_ecdsa*", ".netrc",
                ".npmrc", ".pypirc", ".git-credentials", ".credentials*", "credentials.json", "*.keychain-db")
NOT_SECRET = (".env.example", ".env.sample", ".env.template", "*.pub")

IDENTITY = {"GIT_AUTHOR_NAME": "swarm", "GIT_AUTHOR_EMAIL": "swarm@localhost",
            "GIT_COMMITTER_NAME": "swarm", "GIT_COMMITTER_EMAIL": "swarm@localhost"}

TASK_TOML = """\
[task]
kind = "open"
repo = "{repo}"
base_commit = "{commit}"
image = "{image}"
allowed_paths = ["**"]

[checks]
build = "true"
# exit status 5: there are no tests
visible_tests = "python -m pytest -q -p no:cacheprovider || [ $? -eq 5 ]"

[defaults]
cap_usd = "5"
ttl = "60m"
session_timeout = "20m"
max_sessions = 4
"""


class ChatError(ValueError):
    """The request cannot be done; the message is for the user."""


class ChatBusy(ChatError):
    pass


# ---------------------------------------------------------------- the private copy

def is_secret(name: str) -> bool:
    low = name.lower()
    return any(fnmatch(low, p) for p in SECRET_FILES) and not any(fnmatch(low, p) for p in NOT_SECRET)


def _listed(folder: Path) -> list[str]:
    """What git would track in `folder`: tracked, or new and not ignored. Empty if it is not in a
    git repository."""
    if gate._git(folder, "rev-parse", "--is-inside-work-tree", check=False).stdout.strip() != b"true":
        return []
    out = gate._git(folder, "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout
    return sorted({os.fsdecode(p) for p in out.split(b"\0") if p})


def _walked(folder: Path) -> list[str]:
    out: list[str] = []
    for base, dirs, files in os.walk(folder):      # does not follow links to directories
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        links = [d for d in dirs if os.path.islink(os.path.join(base, d))]
        out += [os.path.relpath(os.path.join(base, f), folder) for f in sorted(files) + links]
        if len(out) > MAX_FILES:
            break
    return out


def copy_folder(folder: Path, dest: Path) -> int:
    """Copy a project's files into `dest`; returns how many were left out because they look like
    secrets. Links are copied as links, never followed."""
    names = _listed(folder) or _walked(folder)     # git lists nothing in a folder it ignores
    if len(names) > MAX_FILES:
        raise ChatError(f"{folder} has more than {MAX_FILES:,} files; choose a smaller folder")
    total = secrets = 0
    for name in names:
        src, parts = folder / name, Path(name).parts
        if any(p in SKIP_DIRS for p in parts[:-1]):
            continue
        if is_secret(parts[-1]):
            secrets += 1
            continue
        to = dest / name
        if src.is_symlink():
            to.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.readlink(src), to)
        elif src.is_file():                        # deleted but still tracked, submodules, sockets: no
            total += src.stat().st_size
            if total > MAX_BYTES:
                raise ChatError(f"{folder} is larger than {MAX_BYTES // 2**20} MB; choose a smaller folder")
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, to)
            os.chmod(to, 0o755 if os.access(src, os.X_OK) else 0o644)
    return secrets


def make_repo(repo: Path, folder: Path | None) -> int:
    """Create the chat's repository. It appears complete or not at all."""
    repo.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="new-", dir=repo.parent))
    try:
        left_out = copy_folder(folder, tmp) if folder is not None else 0
        gate._git(tmp, "init", "-q", "-b", "main")
        # forced: an ignore file that came along must not silently drop files that were copied
        gate._git(tmp, "-c", "core.autocrlf=false", "add", "-A", "-f", ".")
        gate._git(tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", "Start", env=IDENTITY)
        os.rename(tmp, repo)
        return left_out
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def commit_patch(repo: Path, base: str, patch: bytes) -> str:
    """A commit of `base` with `patch` applied; the work tree is not used."""
    with tempfile.TemporaryDirectory(prefix="swarm-chat-") as tmp:
        env = {**IDENTITY, "GIT_INDEX_FILE": f"{tmp}/index"}
        gate._git(repo, "read-tree", base, env=env)
        Path(tmp, "p").write_bytes(patch)
        gate._git(repo, "apply", "--cached", "--whitespace=nowarn", f"{tmp}/p", env=env)
        tree = gate._git(repo, "write-tree", env=env).stdout.decode().strip()
        commit = gate._git(repo, "commit-tree", tree, "-p", base, "-m", "Accepted result", env=env).stdout.decode().strip()
        gate._git(repo, "update-ref", "refs/heads/main", commit)      # or git would collect it one day
        return commit


# ---------------------------------------------------------------- the task of a message

def title_of(text: str) -> str:
    line = next((x.strip() for x in text.splitlines() if x.strip()), "Chat")
    return line if len(line) <= TITLE_CHARS else line[:TITLE_CHARS - 1].rstrip() + "…"


def slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = "-".join(words[:6])[:40].strip("-")
    return out or "task"


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def build_prompt(text: str, earlier: list[dict]) -> str:
    """The message, after what was said before it (the latest first to be kept)."""
    said: list[str] = []
    room = HISTORY_CHARS
    for m in reversed(earlier):
        entry = f"They asked: {_clip(m['text'], ANSWER_CHARS)}\n{m['ended']}"
        if m["answer"]:
            entry += f" The agent said: {_clip(m['answer'], ANSWER_CHARS)}"
        if len(entry) > room:
            said.append("(earlier messages left out)")
            break
        room -= len(entry)
        said.append(entry)
    if not said:
        return text.strip() + "\n"
    return ("This request continues a conversation. What came before, oldest first:\n\n"
            + "\n\n".join(reversed(said)) + "\n\n---\n\nThe request now:\n\n" + text.strip() + "\n")


def write_task(root: Path, commit: str, prompt: str) -> None:
    root.mkdir(parents=True, exist_ok=True)       # there already after a crash or a refused job
    (root / "task.toml").write_text(TASK_TOML.format(repo="../../../repo", commit=commit, image=IMAGE))
    (root / "prompt.md").write_text(prompt, encoding="utf-8")


# ---------------------------------------------------------------- chats

ENDED = {"accepted": "It was done, and is part of the files you have.",
         "inconclusive": "A result was kept and is part of the files you have, but some tests fail as they did before.",
         "cancelled": "It was cancelled; nothing was kept.", "answered": "It was answered without changing a file."}


def messages(conn: psycopg.Connection, chat_id: UUID) -> list[dict]:
    """Oldest first, each with its job's state, finalist and the words of the agent that counts:
    the finalist's maker, else the last agent that finished."""
    rows = conn.execute(
        """
        SELECT m.position, m.text, m.base_commit, m.job_id, m.created_at, j.state, j.outcome, j.outcome_reason,
               (SELECT t.parent_digest FROM tasks t WHERE t.job_id = j.id AND t.kind = 'grade'
                ORDER BY t.created_at, t.id LIMIT 1) AS finalist
        FROM chat_messages m JOIN jobs j ON j.id = m.job_id WHERE m.chat_id = %s ORDER BY m.position
        """, (chat_id,)).fetchall()
    for r in rows:
        said = conn.execute(
            "SELECT a.result->>'summary' AS s FROM attempts a JOIN tasks t ON t.id = a.task_id "
            "WHERE a.job_id = %s AND t.kind = 'explore' AND t.role = 'work' AND a.state = 'succeeded' "
            "ORDER BY (a.output_digest = %s) DESC NULLS LAST, a.created_at DESC LIMIT 1",
            (r["job_id"], r["finalist"])).fetchone()
        r["answer"] = (said and said["s"]) or ""
        r["ended"] = ENDED.get(r["outcome_reason"]) or ENDED.get(r["outcome"], "Nothing usable came of it, and nothing was kept.")
    return rows


def _next_base(repo: Path, last: dict, objects: ObjectStore) -> str:
    if last["outcome"] not in KEEP or not last["finalist"]:
        return last["base_commit"]
    try:
        return commit_patch(repo, last["base_commit"], objects.get(last["finalist"]))
    except (MissingObject, CorruptObject, RuntimeError) as e:
        raise ChatError(f"the last result can no longer be read, so this chat cannot continue: {e}") from None


def send(conn: psycopg.Connection, home: Path, objects: ObjectStore, tenant: str, chat_id: UUID, text: str,
         folder: Path | None, submit: Callable[[psycopg.Connection, Path, str], UUID], *, new: bool) -> UUID:
    """Add a message and start its job. `submit(conn, task folder, idempotency key)` creates the
    job. `new` creates the chat with it; asking for the same new chat twice gives the same job."""
    text = text.strip()
    if not text:
        raise ChatError("write what you want done first")
    if len(text) > MAX_TEXT:
        raise ChatError(f"a message can have at most {MAX_TEXT:,} characters")
    root = Path(home).resolve() / "chats" / str(chat_id)
    repo = root / "repo"
    with conn.transaction():
        # one message at a time, also while the chat's row does not exist yet
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"chat {chat_id}",))
        chat = conn.execute("SELECT * FROM chats WHERE id = %s", (chat_id,)).fetchone()
        if chat is not None and chat["tenant"] != tenant or chat is None and not new:
            raise LookupError(str(chat_id))
        earlier = messages(conn, chat_id) if chat is not None else []
        if new and earlier:
            if earlier[0]["text"] != text:
                raise ChatBusy("this chat has already been started with another message")
            return earlier[0]["job_id"]
        if earlier and earlier[-1]["state"] != "closed":
            raise ChatBusy("the swarm is still working on your last message; wait for it or stop it")
        n = len(earlier) + 1
        task = root / "tasks" / str(n) / slug(text)
        try:
            if earlier:
                base = _next_base(repo, earlier[-1], objects)
            else:
                shutil.rmtree(root, ignore_errors=True)    # left by a crash: no chat has it
                left_out = make_repo(repo, folder)
                conn.execute("INSERT INTO chats (id, tenant, title, folder, left_out) VALUES (%s, %s, %s, %s, %s)",
                             (chat_id, tenant, title_of(text), str(folder) if folder else None, left_out))
                base = gate._git(repo, "rev-parse", "HEAD").stdout.decode().strip()
            write_task(task, base, build_prompt(text, earlier))
            job_id = submit(conn, task, f"chat-{chat_id}-{n}")
        except BaseException:          # a refused chat leaves no copy of the user's files behind
            shutil.rmtree(task.parent if earlier else root, ignore_errors=True)
            raise
        conn.execute("INSERT INTO chat_messages (chat_id, position, text, base_commit, job_id) VALUES (%s, %s, %s, %s, %s)",
                     (chat_id, n, text, base, job_id))
        return job_id


def list_chats(conn: psycopg.Connection, tenant: str) -> list[dict]:
    """Latest activity first."""
    rows = conn.execute(
        """
        SELECT c.id, c.title, c.folder, c.left_out, c.created_at, l.created_at AS last_at, l.position AS count,
               l.job_id, j.state, j.outcome
        FROM chats c JOIN LATERAL (SELECT * FROM chat_messages m WHERE m.chat_id = c.id
                                   ORDER BY position DESC LIMIT 1) l ON true
        JOIN jobs j ON j.id = l.job_id
        WHERE c.tenant = %s ORDER BY l.created_at DESC, c.id LIMIT 200
        """, (tenant,)).fetchall()
    return [{"id": str(r["id"]), "title": r["title"], "folder": r["folder"], "left_out": r["left_out"],
             "created_at": r["created_at"].isoformat(), "last_at": r["last_at"].isoformat(), "messages": r["count"],
             "job_id": str(r["job_id"]), "working": r["state"] != "closed", "outcome": r["outcome"]} for r in rows]


def show(conn: psycopg.Connection, tenant: str, chat_id: UUID) -> dict | None:
    chat = conn.execute("SELECT * FROM chats WHERE id = %s AND tenant = %s", (chat_id, tenant)).fetchone()
    if chat is None:
        return None
    return {"id": str(chat["id"]), "title": chat["title"], "folder": chat["folder"], "left_out": chat["left_out"],
            "created_at": chat["created_at"].isoformat(),
            "messages": [{"text": m["text"], "job_id": str(m["job_id"]), "at": m["created_at"].isoformat()}
                         for m in messages(conn, chat_id)]}
