"""A project's swarm, and what a person says to it.

A chat is one project's swarm: there is one for each folder, for as long as the project lives. A message to it either

  starts a round     one job, on an `open` task (swarm.tasks) this module writes; the orchestrator reads it first
                     (swarm.orchestrator), or the agent it is for;
  is told            to an agent that works now, in the middle of its turn (swarm.team);
  waits              while a round is open. `Driver` starts it after that, also when no window is open.

Under <home>/chats/<id>:

  repo/                  a git repository swarmd owns, without a work tree
  tasks/<n>/<name>/      the task folder of message n (task.toml, prompt.md)
  agents/<agent>.tgz     an agent's conversation

The person's folder is only ever read; results stay in the repository until the person takes them. The repository has
two branches: `folder` is the folder when it was last looked at, `main` what the next round starts from: the folder and
the results so far. Before each round the folder is read again and its changes are merged into `main`. If both changed the
same lines, the folder wins as it is, and the person is told.

A copy leaves out what git ignores, version control and dependency directories, and files that look like secrets,
because agents can read everything in it and may have internet access.

No size is fixed. Every agent holds the project in memory, so the room for it is what this computer can
give (swarm.capacity). A project that is larger loses its large files that git does not track, such as
videos and data, and the user is told; if that is not enough it is refused with what takes the space.

Order on disk and in the database: the repository and task folder are written first, then the job
and the message row in one transaction. A crash in between leaves unused files, never a message
without its job.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Mapping, Sequence
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb

from swarm import attached, card, crew, findings, gate, library, names, people, preferences, requirements, skills, talk, team
from swarm.attached import clip as _clip
from swarm.objects import CorruptObject, MissingObject, ObjectStore
from swarm.sandbox import FSIZE_LIMIT

log = logging.getLogger("swarm.chats")

IMAGE = "swarm-task-python:3"
MAX_TEXT = 20_000
LARGE_FILE = 1_000_000                # only files above this are left out for their size
TITLE_CHARS = 80
HISTORY_CHARS = 6_000                 # of earlier messages and answers, in a follow-up's prompt
ANSWER_CHARS = 1_500
CHANGED_SHOWN = 20                    # files the person changed, in what the agents are told
STEP_S = 1.0                          # how often the driver looks for a message that can start
REST_S = 3.0                          # after a round, before the next message starts: the result goes into the folder first
FINALIST = "(SELECT g.parent_digest FROM tasks g WHERE g.job_id = j.id AND g.kind = 'grade' ORDER BY g.created_at, g.id LIMIT 1)"       # of job j
KEEP = ("accepted", "inconclusive")   # outcomes whose finalist the next message builds on, unless it failed (swarm.card)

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
ttl = "4h"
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


@dataclass(frozen=True)
class LeftOut:
    secrets: int = 0
    large: int = 0


@dataclass(frozen=True)
class _File:
    name: str
    mode: str
    size: int

    @property
    def takes(self) -> int:
        """In an agent's memory: whole pages."""
        return gate.PAGE * (self.size // gate.PAGE + 1)


def _listed(folder: Path) -> tuple[list[str], set[str]]:
    """What git would track in `folder`: tracked, or new and not ignored; and which of them are new. Empty if it
    is not in a git repository."""
    if gate._git(folder, "rev-parse", "--is-inside-work-tree", check=False).stdout.strip() != b"true":
        return [], set()

    def ls(*which: str) -> set[str]:
        out = gate._git(folder, "-c", "core.fsmonitor=false", "ls-files", "-z", *which).stdout
        return {os.fsdecode(p) for p in out.split(b"\0") if p}
    tracked, new = ls("--cached"), ls("--others", "--exclude-standard")
    return sorted(tracked | new), new - tracked


def _walked(folder: Path, most: int) -> list[str]:
    out: list[str] = []
    for base, dirs, files in os.walk(folder):      # does not follow links to directories
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        links = [d for d in dirs if os.path.islink(os.path.join(base, d))]
        out += [os.path.relpath(os.path.join(base, f), folder) for f in sorted(files) + links]
        if len(out) > most:
            raise ChatError(f"{folder} has more than {most:,} files, too many for the memory this computer can give to "
                            "agents now; choose a smaller folder")
    return out


def _size(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{max(1, round(n / 1e6))} MB"


def _too_large(folder: Path, files: list[_File], room: int) -> ChatError:
    parts: dict[str, int] = {}
    for f in files:
        top = f.name.split("/")[0]
        parts[top] = parts.get(top, 0) + f.takes
    most = sorted(parts.items(), key=lambda x: -x[1])[:3]
    return ChatError(f"{folder} has {_size(sum(parts.values()))} of files, and this computer can give agents room for {_size(room)} "
                     f"now. The largest: {', '.join(f'{n} ({_size(s)})' for n, s in most)}. Choose a smaller folder")


def choose_files(folder: Path, room: int | None) -> tuple[list[_File], LeftOut]:
    """The files of a project that agents get. None: any size."""
    names, new = _listed(folder)
    if not names:                                  # git lists nothing in a folder it ignores
        names = _walked(folder, room // gate.PAGE if room is not None else sys.maxsize)
        new = set(names)
    files, secrets = [], 0
    for name in names:
        parts = name.split("/")
        if any(p in SKIP_DIRS for p in parts[:-1]):
            continue
        if is_secret(parts[-1]):
            secrets += 1
            continue
        try:
            st = os.lstat(folder / name)
        except OSError:                            # deleted but still tracked
            continue
        if stat.S_ISLNK(st.st_mode):
            files.append(_File(name, "120000", st.st_size))
        elif stat.S_ISREG(st.st_mode):             # submodules, sockets: no
            files.append(_File(name, "100755" if st.st_mode & 0o100 else "100644", st.st_size))
    if room is None or sum(f.takes for f in files) <= room and all(f.size <= FSIZE_LIMIT for f in files):
        return files, LeftOut(secrets)
    kept = [f for f in files if f.name not in new or f.size <= LARGE_FILE]
    if not kept or sum(f.takes for f in kept) > room:
        raise _too_large(folder, kept or files, room)
    if big := next((f for f in kept if f.size > FSIZE_LIMIT), None):
        raise ChatError(f"{big.name} has {_size(big.size)}; a file of a project can have at most {_size(FSIZE_LIMIT)}")
    return kept, LeftOut(secrets, len(files) - len(kept))


def _quoted(name: str) -> bytes:
    return b'"' + os.fsencode(name).replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n") + b'"'


def _import(repo: Path, folder: Path, files: list[_File], *, first: bool, shared: bool = False) -> None:
    """The folder as it is, as a commit on the branch `folder`: read once, and no second copy next to git's own.
    `shared`: it is one of several people's (swarm.people), who may change what is above it, too."""
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(gate._command(repo, "-c", "pack.compression=1", "-c", "core.compression=1", "fast-import",
                                           "--quiet", "--done", "--force", "--depth=0"),
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, env=gate._env())
        try:
            with _opened(folder, shared) as there, p.stdin as to:
                to.write(b"commit refs/heads/folder\ncommitter %s <%s> %d +0000\ndata 6\nFolder\n" % (
                    IDENTITY["GIT_COMMITTER_NAME"].encode(), IDENTITY["GIT_COMMITTER_EMAIL"].encode(), int(time.time())))
                if not first:
                    to.write(b"from refs/heads/folder^0\ndeleteall\n")
                for f in files:
                    data = _content(there, folder / f.name, f)
                    to.write(b"M %s inline %s\ndata %d\n" % (f.mode.encode(), _quoted(f.name), len(data)))
                    to.write(data)
                    to.write(b"\n")
                to.write(b"done\n")
        except BrokenPipeError:
            pass                       # it says why below
        except BaseException:
            p.kill()
            p.wait()
            raise
        if p.wait() != 0:
            err.seek(0)
            raise RuntimeError(f"git fast-import failed: {err.read()[-500:].decode('utf-8', 'replace')}")


@contextmanager
def _opened(folder: Path, shared: bool) -> Iterator[people.Beneath]:
    try:
        there = people.Beneath(folder, from_top=shared)
    except OSError as e:
        raise ChatError(f"cannot read {folder}: {e.strerror}") from None
    with closing(there):
        yield there


def _content(there: people.Beneath, path: Path, f: _File) -> bytes:
    try:
        if f.mode == "120000":
            return os.fsencode(there.link(f.name))
        # not a link that took its place since, or that of a folder above it; and not more than was counted
        with open(there.open(f.name, os.O_NONBLOCK), "rb") as src:
            return src.read(f.size)
    except OSError as e:
        raise ChatError(f"cannot read {path}: {e.strerror}") from None


def make_repo(repo: Path, folder: Path | None, room: int | None = None, *, shared: bool = False) -> LeftOut:
    """Create the chat's repository; it has commits, and no work tree. It appears complete or not at all."""
    files, left_out = choose_files(folder, room) if folder is not None else ([], LeftOut())
    repo.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="new-", dir=repo.parent))
    try:
        gate._git(tmp, "init", "-q", "-b", "main")
        if folder is not None:
            _import(tmp, folder, files, first=True, shared=shared)
            gate._git(tmp, "update-ref", "refs/heads/main", "refs/heads/folder")
        else:
            gate._git(tmp, "commit", "-q", "--no-verify", "--allow-empty", "-m", "Start", env=IDENTITY)
        os.rename(tmp, repo)
        return left_out
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _rev(repo: Path, name: str) -> str | None:
    return gate._git(repo, "rev-parse", "--verify", "--quiet", name, check=False).stdout.decode().strip() or None


def _commit(repo: Path, tree: str, parents: list[str], message: str) -> str:
    args = [x for p in parents for x in ("-p", p)]
    return gate._git(repo, "commit-tree", tree, *args, "-m", message, env=IDENTITY).stdout.decode().strip()


def _files(repo: Path, commit: str) -> dict[bytes, tuple[str, str]]:
    out = {}
    for rec in filter(None, gate._git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).stdout.split(b"\0")):
        meta, path = rec.split(b"\t", 1)
        mode, _, sha = meta.decode().split(" ")
        out[path] = (mode, sha)
    return out


def contents(repo: Path, commit: str) -> dict[str, str]:
    """Each file with its content's id, for swarm.findings."""
    return {os.fsdecode(path): f"{mode} {sha}" for path, (mode, sha) in _files(repo, commit).items()}


def merge(repo: Path, base: str, ours: str, theirs: str) -> tuple[str, list[str]]:
    """(tree, files that do not fit together) of two commits that both come from `base`. A text file with a conflict
    has both versions in it, between git's marks; of any other it is theirs. (`git merge-tree` does this too, but
    only from git 2.38 on.)"""
    b, o, t = (_files(repo, c) for c in (base, ours, theirs))
    new, conflicts = [], []
    for path in sorted(b.keys() | o.keys() | t.keys()):
        was, a, z = b.get(path), o.get(path), t.get(path)
        if z in (was, a):
            continue                                # they left it alone, or did the same
        found = z
        if a != was:
            merged, clean = _merge_file(repo, was, a, z)
            if not clean:
                conflicts.append(os.fsdecode(path))
            found = merged or z or a                # one removed what the other changed: keep it
        new.append(b"0 " + b"0" * 40 + b"\t" + path + b"\0" if found is None else f"{found[0]} {found[1]}\t".encode() + path + b"\0")
    new.sort(key=lambda rec: not rec.startswith(b"0 "))        # a folder may take the place of a file
    with tempfile.TemporaryDirectory(prefix="swarm-chat-") as tmp:
        env = {**IDENTITY, "GIT_INDEX_FILE": f"{tmp}/index"}
        gate._git(repo, "read-tree", ours, env=env)
        gate._git(repo, "update-index", "--add", "--replace", "-z", "--index-info", env=env, stdin=b"".join(new))
        return gate._git(repo, "write-tree", env=env).stdout.decode().strip(), conflicts


def _merge_file(repo: Path, was, a, z) -> tuple[tuple[str, str] | None, bool]:
    """(mode and blob, whether it is without conflicts); no blob if it cannot be merged as text."""
    if a is None or z is None or "120000" in (a[0], z[0]):
        return None, False
    with tempfile.TemporaryDirectory(prefix="swarm-chat-") as tmp:
        for name, x in (("ours", a), ("base", was), ("theirs", z)):
            Path(tmp, name).write_bytes(gate._git(repo, "cat-file", "blob", x[1]).stdout if x else b"")
        r = gate._git(repo, "merge-file", "-p", "-L", "one", "-L", "before", "-L", "other", f"{tmp}/ours", f"{tmp}/base", f"{tmp}/theirs", check=False)
        if r.returncode > 127:                      # not text
            return None, False
        sha = gate._git(repo, "hash-object", "-w", "--stdin", stdin=r.stdout).stdout.decode().strip()
    return (z[0] if was and a[0] == was[0] else a[0], sha), r.returncode == 0


def commit_patch(repo: Path, base: str, patch: bytes) -> str:
    """A commit of `base` with `patch` applied; the work tree is not used."""
    with tempfile.TemporaryDirectory(prefix="swarm-chat-") as tmp:
        env = {**IDENTITY, "GIT_INDEX_FILE": f"{tmp}/index"}
        gate._git(repo, "read-tree", base, env=env)
        Path(tmp, "p").write_bytes(patch)
        gate._git(repo, "apply", "--cached", "--whitespace=nowarn", f"{tmp}/p", env=env)
        tree = gate._git(repo, "write-tree", env=env).stdout.decode().strip()
    return _commit(repo, tree, [base], "Accepted result")


@dataclass(frozen=True)
class Synced:
    base: str                           # the commit the next round starts from
    left_out: LeftOut
    changed: list[str] = field(default_factory=list)       # by the person, since the folder was last looked at
    set_aside: bool = False             # earlier results that are not in the folder did not fit to it any more

    def facts(self) -> dict[str, Any]:
        return {k: v for k, v in (("changed", self.changed), ("set_aside", self.set_aside)) if v}


def sync(repo: Path, folder: Path, room: int | None, *, shared: bool = False) -> Synced:
    """Take over what changed in the person's folder."""
    files, left_out = choose_files(folder, room)
    main = _rev(repo, "refs/heads/main")
    before = _rev(repo, "refs/heads/folder")
    if before is None:                  # made before there was this branch: the first commit is the folder
        before = gate._git(repo, "rev-list", "--max-parents=0", main).stdout.decode().split()[0]
        gate._git(repo, "update-ref", "refs/heads/folder", before)
    _import(repo, folder, files, first=False, shared=shared)
    now = _rev(repo, "refs/heads/folder")

    def tree(commit: str) -> str:
        return _rev(repo, f"{commit}^{{tree}}")
    if tree(now) == tree(before):       # nothing new: no commit for it either
        gate._git(repo, "update-ref", "refs/heads/folder", before)
        return Synced(main, left_out)
    names_ = gate._git(repo, "diff", "--name-only", "-z", "--no-renames", main, now).stdout.split(b"\0")
    theirs = set(gate._git(repo, "diff", "--name-only", "-z", "--no-renames", before, now).stdout.split(b"\0"))
    changed = [os.fsdecode(n) for n in names_ if n and n in theirs]      # not what is a result they put there
    aside = False
    if tree(main) in (tree(before), tree(now)):
        merged = tree(now)
    else:
        merged, conflicts = merge(repo, before, main, now)
        if conflicts:
            aside, merged = True, tree(now)
    base = main if merged == tree(main) else _commit(repo, merged, [main, now], "Changes in the folder")
    gate._git(repo, "update-ref", "refs/heads/main", base)
    return Synced(base, left_out, changed, aside)


def same_files(repo: Path, a: str, b: str) -> bool:
    return _rev(repo, f"{a}^{{tree}}") == _rev(repo, f"{b}^{{tree}}")


MARKS = (b"<<<<<<< one", b">>>>>>> other")      # around the two versions of what does not fit together (_merge_file)


def merged_patch(repo: Path, base: str, patches: Sequence[bytes], starts: Sequence[bytes | None] = (), leave_out: Sequence[str] = ()) -> tuple[bytes, list[str]]:
    """Several results of the same base as one patch, and the files in which they do not fit together: those have both
    versions in them, with git's marks.

    `starts`: for each result the patch its work began with, if it did not begin with `base`. A patch is always the whole
    difference to `base`, so it has that in it, too; only what was changed since is taken from it, and nothing comes in twice.
    So what one began with has to come before it.

    `leave_out`: folders that stay as in `base`, because a build writes them (`with_folders`)."""
    def commit(patch: bytes) -> str:
        made = commit_patch(repo, base, patch)
        return _with(repo, base, made, leave_out, {k: x for k, x in _files(repo, base).items() if _below(k, leave_out)}) if leave_out else made
    ours, conflicts = base, set()
    for p, start in zip(patches, starts or [None] * len(patches), strict=True):
        theirs, began = commit(p), commit(start) if start else base
        if conflicts:               # one that began with both versions has settled what it changed
            was, now = _files(repo, began), _files(repo, theirs)
            conflicts = {c for c in conflicts if was.get(os.fsencode(c)) == now.get(os.fsencode(c))}
        if same_files(repo, ours, began):
            ours = theirs
            continue
        tree, found = merge(repo, began, ours, theirs)
        conflicts |= set(found)
        ours = _commit(repo, tree, [ours, theirs], "Put together")
    patch = _difference(repo, base, ours)
    return patch, sorted(conflicts | set(unsettled(patch)))


def with_folders(repo: Path, base: str, patch: bytes, folders: Sequence[str], files: Mapping[str, bytes]) -> bytes:
    """`patch` with nothing in these folders but `files`: what a build made anew."""
    made = commit_patch(repo, base, patch)
    was, now = _files(repo, made), {}
    for name, content in files.items():
        path = os.fsencode(name)
        mode = was[path][0] if path in was and was[path][0] != "120000" else "100644"
        now[path] = (mode, gate._git(repo, "hash-object", "-w", "--stdin", stdin=content).stdout.decode().strip())
    return _difference(repo, base, _with(repo, base, made, folders, now))


def documents(repo: Path, base: str, patch: bytes) -> tuple[bytes, dict[str, bytes]]:
    """What is left of the orchestrator's changes, and each file: only its new and changed documents count (swarm.skills)."""
    if not patch.strip():
        return b"", {}
    try:
        was, now = _files(repo, base), _files(repo, commit_patch(repo, base, patch))
    except RuntimeError as e:
        log.warning("the documents of the orchestrator cannot be read: %s", e)
        return b"", {}
    kept: dict[bytes, tuple[str, str]] = {}
    texts = {}
    for path, (mode, sha) in sorted(now.items()):
        if was.get(path) != (mode, sha) and mode in ("100644", "100755") and path.endswith(b".md") and _below(path, skills.FOLDERS) and len(kept) < skills.MOST_FILES:
            content = gate._git(repo, "cat-file", "blob", sha).stdout
            if len(content) <= skills.MOST_BYTES and b"\0" not in content:
                kept[path], texts[os.fsdecode(path)] = ("100644", sha), content
    return (_difference(repo, base, _with(repo, base, base, (), kept)), texts) if kept else (b"", {})


def documents_in(repo: Path, commit: str) -> dict[str, bytes]:
    """All designs and plans that the project has."""
    return {os.fsdecode(path): gate._git(repo, "cat-file", "blob", sha).stdout for path, (mode, sha) in _files(repo, commit).items()
            if mode in ("100644", "100755") and path.endswith(b".md") and _below(path, skills.FOLDERS)}


def ignored(repo: Path, commit: str, names: Collection[str]) -> set[str]:
    """Those of these files that the project tells git to ignore, and that are not in `commit` all the same."""
    there = _files(repo, commit)
    new = [n for n in names if os.fsencode(n) not in there]
    with tempfile.TemporaryDirectory(prefix="swarm-chat-") as tmp:
        for path, (mode, sha) in there.items():
            if os.path.basename(path) == b".gitignore" and mode != "120000":
                to = Path(tmp) / os.fsdecode(path)
                to.parent.mkdir(parents=True, exist_ok=True)
                to.write_bytes(gate._git(repo, "cat-file", "blob", sha).stdout)
        gate._git(Path(tmp), "init", "-q")
        out = gate._git(Path(tmp), "check-ignore", "--no-index", "--stdin", "-z", stdin=b"\0".join(map(os.fsencode, new)), check=False)
    return {os.fsdecode(n) for n in out.stdout.split(b"\0") if n}


def unsettled(patch: bytes) -> list[str]:
    """The files to which a patch adds one of MARKS."""
    out, name, inside = [], "", False
    for line in patch.split(b"\n"):
        if line.startswith(b"diff --git "):
            name, inside = "", False
        elif not inside and line.startswith(b"+++ "):
            name = os.fsdecode(line[4:].strip(b'"\t')).removeprefix("b/")
        elif line.startswith(b"@@ "):
            inside = True
        elif inside and line[1:].rstrip(b"\r") in MARKS and line[:1] == b"+":
            out.append(name)
    return list(dict.fromkeys(out))


def _below(path: bytes, folders: Sequence[str]) -> bool:
    return any(path.startswith(os.fsencode(f) + b"/") for f in folders)


def _with(repo: Path, base: str, commit: str, folders: Sequence[str], files: Mapping[bytes, tuple[str, str]]) -> str:
    """`commit` with nothing in these folders but `files`."""
    gone = [k for k in _files(repo, commit) if _below(k, folders) and k not in files]
    with tempfile.TemporaryDirectory(prefix="swarm-chat-") as tmp:
        env = {**IDENTITY, "GIT_INDEX_FILE": f"{tmp}/index"}
        gate._git(repo, "read-tree", commit, env=env)
        gate._git(repo, "update-index", "--add", "--replace", "-z", "--index-info", env=env, stdin=b"".join(
            [b"0 " + b"0" * 40 + b"\t" + k + b"\0" for k in gone] + [f"{mode} {sha}\t".encode() + k + b"\0" for k, (mode, sha) in files.items()]))
        tree = gate._git(repo, "write-tree", env=env).stdout.decode().strip()
    return _commit(repo, tree, [base], "Accepted result")


def _difference(repo: Path, base: str, commit: str) -> bytes:
    return gate._git(repo, "diff", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv", base, commit).stdout


# ---------------------------------------------------------------- the task of a message

def title_of(text: str) -> str:
    line = next((x.strip() for x in text.splitlines() if x.strip()), "Chat")
    return line if len(line) <= TITLE_CHARS else line[:TITLE_CHARS - 1].rstrip() + "…"


def slug(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = "-".join(words[:6])[:40].strip("-")
    return out or "task"


def build_prompt(text: str, earlier: list[dict], too_large: int = 0) -> str:
    """The message, after what was said before it (the latest first to be kept)."""
    if too_large:
        text = text.strip() + f"\n\n(Not in this copy of the project: {too_large} large file(s) that git does not track.)"
    said: list[str] = []
    room = HISTORY_CHARS
    for m in reversed(earlier):
        entry = f"They asked: {_clip(m['text'], ANSWER_CHARS)}\n{m['ended']}"
        if m["answer"]:
            entry += f" The agent said: {talk.by_agent(_clip(m['answer'], ANSWER_CHARS))}"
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
NOTHING = "Nothing usable came of it, and nothing was kept."
FAILED = "The result failed its checks, so it is not part of the files you have, unless they put it there themselves."
FAILED_IN = "The result failed its checks, but the person put it in all the same, so it is part of the files you have."
TAKEN_OUT = "There was a result, but the person took it out of the project again, so it is not part of the files you have."
DOCUMENTS = " These documents were written, and are part of the files you have: {files}."
UNGRADED = "A result was kept and is part of the files you have, but it was not checked to the end."


def rounds(conn: psycopg.Connection, chat_id: UUID, after: int = 0, folder: Mapping[str, bool] | None = None) -> list[dict]:
    """The messages that started one, oldest first, each with its job's state, finalist and the words of the agent that
    counts: the finalist's maker, else the last agent that finished. `folder`: which results the person had put in or taken
    out, if not as it is now."""
    rows = conn.execute(
        """
        SELECT m.id, m.position, m.text, m.files, m.base_commit, m.job_id, m.to_agent, m.created_at, m.in_folder, m.known, j.state, j.outcome, j.outcome_reason,
               (SELECT t.parent_digest FROM tasks t WHERE t.job_id = j.id AND t.kind = 'grade'
                ORDER BY t.created_at, t.id LIMIT 1) AS finalist
        FROM chat_messages m JOIN jobs j ON j.id = m.job_id WHERE m.chat_id = %s AND m.position > %s ORDER BY m.position
        """, (chat_id, after)).fetchall()
    for r in rows:
        if folder is not None:
            r["in_folder"] = folder.get(str(r["job_id"]))
        said = conn.execute(
            "SELECT a.result->>'summary' AS s FROM attempts a JOIN tasks t ON t.id = a.task_id "
            "WHERE a.job_id = %s AND t.kind IN ('explore', 'merge') AND t.role IN ('work', 'route', 'merge') AND a.state = 'succeeded' "
            "ORDER BY (a.output_digest = %s) DESC NULLS LAST, t.role <> 'route' DESC, a.created_at DESC LIMIT 1",
            (r["job_id"], r["finalist"])).fetchone()
        r["text"] = attached.noted(r["text"], r["files"], r["position"])
        r["answer"] = _plain((said and said["s"]) or "")
        r["ended"] = _ended(conn, r)
    return rows


def documents_left(conn: psycopg.Connection, job_id: UUID) -> dict[str, Any] | None:
    """{"digest", "paths"} of the design or plan from a closed round, if its result does not bring them into the project: nobody
    built, it was stopped, or it failed. They become a part of the project all the same."""
    row = conn.execute(
        f"SELECT a.result->>'documents' AS digest, a.result->'document_paths' AS paths, j.outcome, {FINALIST} AS finalist "
        "FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id WHERE j.id = %s AND j.state = 'closed' AND t.role = 'route' "
        "AND a.state = 'succeeded' AND a.result ? 'documents' ORDER BY a.created_at DESC, a.id DESC LIMIT 1", (job_id,)).fetchone()
    if row is None or row["outcome"] in KEEP and row["finalist"] and not card.failed(conn, job_id):
        return None
    return {"digest": row["digest"], "paths": row["paths"] or []}


def _ended(conn: psycopg.Connection, r: dict) -> str:
    left = documents_left(conn, r["job_id"])
    if left is None:
        return _result_of(conn, r)
    if not r["finalist"]:
        if r["in_folder"] is False:
            return TAKEN_OUT
        return ("It was answered." if r["outcome_reason"] == "answered" else "Nothing usable was built.") + DOCUMENTS.format(files=", ".join(left["paths"]))
    return _result_of(conn, r) + DOCUMENTS.format(files=", ".join(left["paths"]))


def _result_of(conn: psycopg.Connection, r: dict) -> str:
    if r["outcome_reason"] == "answered":
        return ENDED["answered"]
    if r["finalist"] and r["in_folder"] is False:
        return TAKEN_OUT
    if r["finalist"] and (r["outcome"] == "rejected" or card.failed(conn, r["job_id"])):
        return FAILED_IN if r["in_folder"] else FAILED
    if r["outcome"] == "inconclusive" and r["outcome_reason"] not in (None, "inconclusive"):
        return UNGRADED
    return ENDED.get(r["outcome"], NOTHING)


def _plain(said: str) -> str:
    from swarm import orchestrator      # it needs the strategies, which need nothing of this
    return orchestrator.without_plan(said)


class Refused(ChatError):
    """The job cannot be made as it was asked for; `status` is for the API."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# (connection, task folder, idempotency key, the message's `request`) -> the job
Submit = Callable[[psycopg.Connection, Path, str, dict], UUID]
OPEN_ROUND = "SELECT 1 FROM chat_messages m JOIN jobs j ON j.id = m.job_id WHERE m.chat_id = %s AND j.state <> 'closed' LIMIT 1"
# of a message m: it has not started a round, and no agent has got it or can still get it
WAITS = ("m.job_id IS NULL AND m.told_at IS NULL AND m.dropped_at IS NULL AND NOT EXISTS "
         "(SELECT 1 FROM attempts a WHERE a.id = m.attempt_id AND a.state = 'running')")


@dataclass(frozen=True)
class Sent:
    chat_id: UUID
    message_id: UUID
    job_id: UUID | None = None          # the round it started
    state: str = "started"              # started | telling | waiting


def _lock(conn: psycopg.Connection, what: object) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"chat {what}",))


def find(conn: psycopg.Connection, tenant: str, chat_id: UUID) -> dict | None:
    """The chat, or the one it became a part of."""
    chat = conn.execute("SELECT * FROM chats WHERE id = %s AND tenant = %s", (chat_id, tenant)).fetchone()
    return find(conn, tenant, chat["merged_into"]) if chat and chat["merged_into"] else chat


def of_folder(conn: psycopg.Connection, tenant: str, folder: Path) -> UUID | None:
    r = conn.execute("SELECT id FROM chats WHERE tenant = %s AND folder = %s AND merged_into IS NULL", (tenant, str(folder))).fetchone()
    return r["id"] if r else None


class Chats:
    """`submit` creates a round's job. `room()`: the largest project agents can get now, in bytes."""

    def __init__(self, home: Path, objects: ObjectStore, tenant: str, submit: Submit, clock: Callable[[], datetime],
                 room: Callable[[], int | None] = lambda: None) -> None:
        self.home, self.objects, self.tenant, self.submit, self.clock, self.room = Path(home).resolve(), objects, tenant, submit, clock, room

    @property
    def shared(self) -> bool:
        return self.tenant != people.LOCAL

    def _root(self, chat_id: UUID) -> Path:
        return self.home / "chats" / str(chat_id)

    def send(self, conn: psycopg.Connection, chat_id: UUID, text: str, *, new: bool = False, folder: Path | None = None,
             to: UUID | None = None, message_id: UUID | None = None, request: dict | None = None,
             files: Sequence[attached.Given] = (), picks: dict[str, dict] | None = None,
             mates: list[dict] | None = None, wishes: str | None = None) -> Sent:
        """Take a message. `new`: make the chat if it is not there; the swarm of `folder` if it has one already.
        `to`: the agent it is for; None is the orchestrator. The same `message_id` twice is one message.
        `picks`: the models chosen before there was a chat (swarm.crew). `mates`: the crew from the next round on (crew.enlist); None leaves it.
        `wishes`: the same for what the person wants of the orchestrator in this project (preferences.cleaned)."""
        text = text.strip()
        if not text:
            raise ChatError("write what you want done first")
        if len(text) > MAX_TEXT:
            raise ChatError(f"a message can have at most {MAX_TEXT:,} characters")
        if wrong := attached.problem(files):
            raise ChatError(wrong)
        with conn.transaction():
            if new and folder is not None:
                _lock(conn, folder)
                chat_id = of_folder(conn, self.tenant, folder) or chat_id
            _lock(conn, chat_id)
            chat = find(conn, self.tenant, chat_id)
            if chat is None and (not new or conn.execute("SELECT 1 FROM chats WHERE id = %s", (chat_id,)).fetchone()):
                raise LookupError(str(chat_id))
            if message_id is not None and (old := self._known(conn, message_id, text)):
                return old
            made = chat is None
            if made:
                chat = self._make(conn, chat_id, text, folder)
            elif chat["id"] != chat_id:
                chat_id = chat["id"]
                _lock(conn, chat_id)
            for who, pick in (picks or {}).items():
                team.picked(conn, chat_id, who, crew.want(pick))
            if wishes is not None:
                chat["preferences"] = wishes
                conn.execute("UPDATE chats SET preferences = %s WHERE id = %s", (wishes, chat_id))
            if mates is not None:           # said last, so it counts more than an earlier /model
                chat["crew"] = mates
                conn.execute("UPDATE chats SET crew = %s WHERE id = %s", (Jsonb(mates), chat_id))
                conn.execute("UPDATE agents SET pick = '{}' WHERE chat_id = %s AND kind = %s", (chat_id, team.WORKER))
            member = self._member(conn, chat_id, to)
            # what is for the orchestrator reaches it at once only while it decides; later it is a round of its own
            hears = member or next((m for m in team.of_chat(conn, chat_id) if m.kind == team.ORCHESTRATOR), None)
            attempt = team.running(conn, hears.id) if hears else None
            if attempt is None and chat["crew"] and member and member.kind == team.WORKER and not crew.named(crew.builders(crew.mates(chat["crew"])), member.name):
                raise ChatError(f"{member.name} is not in the crew any more, and takes no more messages")
            waits = not made and (conn.execute(OPEN_ROUND, (chat_id,)).fetchone() is not None or self._next(conn, chat_id) is not None)
            m = conn.execute(
                "INSERT INTO chat_messages (id, chat_id, position, text, to_agent, attempt_id, request, files, created_at) "
                "SELECT %(id)s, %(c)s, COALESCE(max(position), 0) + 1, %(t)s, %(to)s, %(a)s, %(r)s, %(f)s, clock_timestamp() "
                "FROM chat_messages WHERE chat_id = %(c)s RETURNING *",
                {"id": message_id or uuid4(), "c": chat_id, "t": text, "to": member and member.id, "a": attempt,
                 "r": Jsonb(request or {}), "f": Jsonb(attached.keep(self.objects, files))}).fetchone()
            if attempt is not None:
                return Sent(chat_id, m["id"], None, "telling")
            if waits:
                return Sent(chat_id, m["id"], None, "waiting")
            try:
                return Sent(chat_id, m["id"], self._start(conn, chat, m, look=not made))
            except BaseException:          # a refused chat leaves no copy of the user's files behind
                shutil.rmtree(self._root(chat_id) if made else self._root(chat_id) / "tasks" / str(m["position"]), ignore_errors=True)
                raise

    def _known(self, conn: psycopg.Connection, message_id: UUID, text: str) -> Sent | None:
        m = conn.execute(f"SELECT m.*, {WAITS} AS waits, (SELECT c.tenant FROM chats c WHERE c.id = m.chat_id) AS tenant "
                         "FROM chat_messages m WHERE m.id = %s", (message_id,)).fetchone()
        if m is None:
            return None
        if m["tenant"] != self.tenant or m["text"] != text:
            raise ChatBusy("this id is that of another message already")
        return Sent(m["chat_id"], m["id"], m["job_id"], "started" if m["job_id"] else "waiting" if m["waits"] else "telling")

    def pick(self, conn: psycopg.Connection, chat_id: UUID, who: str, want: crew.Want | None) -> None:
        """The person chooses a model for the orchestrator, a kind of agents, or one agent. It counts from the next turn."""
        with conn.transaction():
            _lock(conn, chat_id)
            chat = find(conn, self.tenant, chat_id)
            if chat is None:
                raise LookupError(str(chat_id))
            try:
                member = self._member(conn, chat["id"], UUID(who))
            except ValueError as e:         # not an id
                if isinstance(e, ChatError):
                    raise
                member = None
            if member is not None and member.kind == team.ORCHESTRATOR:
                who, member = crew.ORCHESTRATOR, None
            team.picked(conn, chat["id"], member.id if member else who, want)

    def prefer(self, conn: psycopg.Connection, chat_id: UUID, wishes: str) -> None:
        """How the person wants the orchestrator to work in this project, from the next round on."""
        with conn.transaction():
            _lock(conn, chat_id)
            chat = find(conn, self.tenant, chat_id)
            if chat is None:
                raise LookupError(str(chat_id))
            conn.execute("UPDATE chats SET preferences = %s WHERE id = %s", (wishes, chat["id"]))

    def _member(self, conn: psycopg.Connection, chat_id: UUID, to: UUID | None) -> team.Member | None:
        if to is None:
            return None
        m = team.get(conn, to)
        if m is None or m.chat_id != chat_id:
            raise ChatError("this project's swarm has no such agent")
        if m.retired:
            raise ChatError(f"{m.name} is from before you started anew, and takes no more messages")
        return m

    def _make(self, conn: psycopg.Connection, chat_id: UUID, text: str, folder: Path | None) -> dict:
        root = self._root(chat_id)
        shutil.rmtree(root, ignore_errors=True)    # left by a crash: no chat has it
        try:
            left_out = make_repo(root / "repo", folder, self.room() if folder else None, shared=self.shared)
            self._keep_documents(root, "refs/heads/main")
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
        return conn.execute(
            "INSERT INTO chats (id, tenant, title, folder, left_out, too_large) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (chat_id, self.tenant, title_of(text), str(folder) if folder else None, left_out.secrets, left_out.large)).fetchone()

    def _next(self, conn: psycopg.Connection, chat_id: UUID) -> dict | None:
        return conn.execute(f"SELECT m.* FROM chat_messages m WHERE m.chat_id = %s AND {WAITS} ORDER BY m.position LIMIT 1", (chat_id,)).fetchone()

    def _keep_last(self, conn: psycopg.Connection, repo: Path, chat_id: UUID) -> None:
        """The last round's result becomes a part of `main`, unless it failed: once, because then `main` is no longer what it started from."""
        last = conn.execute(
            f"SELECT m.job_id, m.base_commit, m.in_folder, j.outcome, {FINALIST} AS finalist "
            "FROM chat_messages m JOIN jobs j ON j.id = m.job_id "
            "WHERE m.chat_id = %s ORDER BY m.position DESC LIMIT 1", (chat_id,)).fetchone()
        if last is None or last["base_commit"] != _rev(repo, "refs/heads/main"):
            return
        if left := documents_left(conn, last["job_id"]):         # only the design or the plan, unless that was all and they took it out
            if last["in_folder"] is False and not last["finalist"]:
                return
            last["finalist"] = left["digest"]
        # a failed one waits; if the person takes it, it is a change of theirs (`sync`). Or they took it out before anybody looked
        elif last["outcome"] not in KEEP or not last["finalist"] or card.failed(conn, last["job_id"]) or last["in_folder"] is False:
            return
        try:
            commit = commit_patch(repo, last["base_commit"], self.objects.get(last["finalist"]))
        except (MissingObject, CorruptObject, RuntimeError) as e:
            raise ChatError(f"the last result can no longer be read, so this chat cannot continue: {e}") from None
        gate._git(repo, "update-ref", "refs/heads/main", commit)

    @staticmethod
    def _keep_documents(root: Path, commit: str) -> None:
        """The versions that the person or the agents made of a design or a plan."""
        library.make(root)
        library.keep(root, documents_in(root / "repo", commit), "Changed in the project")

    def documents(self, conn: psycopg.Connection, chat_id: UUID) -> dict[str, Any]:
        """All designs and plans of a project with their versions, and the folder that they are kept in (swarm.library)."""
        root = self._of(conn, chat_id)
        there = _files(root / "repo", "refs/heads/main")
        return {"folder": str(root / library.NAME), "documents": [d | {"in_project": os.fsencode(d["path"]) in there} for d in library.listed(root)]}

    def document(self, conn: psycopg.Connection, chat_id: UUID, version: str, path: str) -> bytes | None:
        return library.read(self._of(conn, chat_id), version, path)

    def _of(self, conn: psycopg.Connection, chat_id: UUID) -> Path:
        chat = find(conn, self.tenant, chat_id)
        if chat is None:
            raise LookupError(str(chat_id))
        return self._root(chat["id"])

    def _look(self, conn: psycopg.Connection, chat: dict) -> Synced:
        """What the next round starts from. No round may be open."""
        repo = self._root(chat["id"]) / "repo"
        self._keep_last(conn, repo, chat["id"])
        if not chat["folder"]:
            main = _rev(repo, "refs/heads/main")
            findings.project_is_now(conn, chat["id"], lambda: contents(repo, main))
            self._keep_documents(repo.parent, main)
            return Synced(main, LeftOut(chat["left_out"], chat["too_large"]))
        if not Path(chat["folder"]).is_dir():
            raise ChatError(f"there is no folder {chat['folder']} any more")
        if self.shared and os.path.realpath(chat["folder"]) != chat["folder"]:      # a link now, maybe to somebody else's
            raise ChatError(f"{chat['folder']} is not the folder it was")
        found = sync(repo, Path(chat["folder"]), self.room(), shared=self.shared)
        findings.project_is_now(conn, chat["id"], lambda: contents(repo, found.base))
        self._keep_documents(repo.parent, found.base)
        conn.execute("UPDATE chats SET left_out = %s, too_large = %s WHERE id = %s", (found.left_out.secrets, found.left_out.large, chat["id"]))
        return found

    def _start(self, conn: psycopg.Connection, chat: dict, m: dict, *, look: bool = True) -> UUID:
        repo = self._root(chat["id"]) / "repo"
        now = self._look(conn, chat) if look else Synced(_rev(repo, "refs/heads/main"), LeftOut(chat["left_out"], chat["too_large"]))
        task = self._root(chat["id"]) / "tasks" / str(m["position"]) / slug(m["text"])
        write_task(task, now.base, build_prompt(attached.noted(m["text"], m["files"], m["position"]), rounds(conn, chat["id"], chat["fresh_from"]), now.left_out.large))
        if chat["crew"]:
            from swarm.orchestrator import ORCHESTRATED      # as in _plain
            if m["request"].get("strategy", ORCHESTRATED) != ORCHESTRATED:
                raise ChatError(f"this project has a crew, and that works only with the strategy {ORCHESTRATED}")
            team.follow(conn, chat["id"], crew.mates(chat["crew"]), self.clock())
            # one that waited for somebody who is not there any more is for the orchestrator
            conn.execute("UPDATE chat_messages m SET to_agent = NULL FROM agents g WHERE m.id = %s AND g.id = m.to_agent AND g.retired_at IS NOT NULL", (m["id"],))
        job_id = self.submit(conn, task, f"chat-{chat['id']}-{m['position']}", m["request"])
        # ahead: it starts from earlier results that are not in the folder, so its own one needs them there first
        facts = now.facts() | ({"ahead": not same_files(repo, now.base, "refs/heads/folder")} if chat["folder"] else {})
        known = {"folder": {str(r["job_id"]): r["in_folder"] for r in conn.execute(
                     "SELECT job_id, in_folder FROM chat_messages WHERE chat_id = %s AND position > %s AND in_folder IS NOT NULL", (chat["id"], chat["fresh_from"])).fetchall()},
                 "open": requirements.open_of(conn, chat["id"], m["position"])} | ({"crew": chat["crew"]} if chat["crew"] else {}) | preferences.for_round(conn, chat)
        conn.execute("UPDATE chat_messages SET job_id = %s, base_commit = %s, attempt_id = NULL, facts = %s, known = %s WHERE id = %s",
                     (job_id, now.base, Jsonb(facts), Jsonb(known), m["id"]))
        return job_id

    def look_at_folder(self, conn: psycopg.Connection, chat_id: UUID, applied: Collection[UUID] = (), undone: Collection[UUID] = ()) -> bool:
        """Take over the folder now, because the person took a result or took one back: `applied` and `undone` are those rounds'
        jobs, and the next round hears of them. False: later, a round is open."""
        with conn.transaction():
            _lock(conn, chat_id)
            chat = find(conn, self.tenant, chat_id)
            if chat is None:
                raise LookupError(str(chat_id))
            requirements.mark(conn, chat["id"], applied, undone)
            if not chat["folder"] or conn.execute(OPEN_ROUND, (chat["id"],)).fetchone():
                return False
            self._look(conn, chat)
            return True

    def drop(self, conn: psycopg.Connection, chat_id: UUID, message_id: UUID) -> bool:
        """Take back a message that waits. False if it is too late."""
        with conn.transaction():
            _lock(conn, chat_id)
            if find(conn, self.tenant, chat_id) is None:
                return False
            return conn.execute(f"UPDATE chat_messages m SET dropped_at = %s WHERE m.chat_id = %s AND m.id = %s AND {WAITS}",
                                (self.clock(), chat_id, message_id)).rowcount == 1

    def start_anew(self, conn: psycopg.Connection, chat_id: UUID) -> None:
        """Forget what was said: the next message goes to new agents. What was made stays."""
        with conn.transaction():
            _lock(conn, chat_id)
            chat = find(conn, self.tenant, chat_id)
            if chat is None:
                raise LookupError(str(chat_id))
            if conn.execute(OPEN_ROUND, (chat["id"],)).fetchone() or self._next(conn, chat["id"]):
                raise ChatBusy("the swarm is still working; wait for it or stop it, then start anew")
            conn.execute("UPDATE chats SET fresh_from = COALESCE((SELECT max(position) FROM chat_messages WHERE chat_id = %s), 0) WHERE id = %s",
                         (chat["id"], chat["id"]))
            conn.execute("UPDATE agents SET retired_at = %s WHERE chat_id = %s AND retired_at IS NULL", (self.clock(), chat["id"]))

    def start_waiting(self, conn: psycopg.Connection) -> int:
        """Start the next message of every swarm that has none open. How many started."""
        started = 0
        for r in conn.execute(f"SELECT DISTINCT m.chat_id FROM chat_messages m JOIN chats c ON c.id = m.chat_id WHERE c.tenant = %s AND {WAITS}",
                              (self.tenant,)).fetchall():
            m = None
            try:
                with conn.transaction():
                    _lock(conn, r["chat_id"])
                    m = self._next(conn, r["chat_id"])
                    if m and not conn.execute(OPEN_ROUND, (r["chat_id"],)).fetchone() and not self._just_ended(conn, r["chat_id"]):
                        self._start(conn, find(conn, self.tenant, r["chat_id"]), m)
                        started += 1
            except (ChatError, OSError, RuntimeError) as e:     # nobody waits for an answer: it is kept with the message
                log.warning("a message of chat %s could not be started: %r", r["chat_id"], e)
                conn.execute("UPDATE chat_messages SET dropped_at = %s, facts = %s WHERE id = %s", (self.clock(), Jsonb({"failed": str(e)}), m["id"]))
        return started

    def _just_ended(self, conn: psycopg.Connection, chat_id: UUID) -> bool:
        return conn.execute(
            "SELECT 1 FROM outbox o JOIN chat_messages m ON m.job_id::text = o.payload->>'job_id' WHERE m.chat_id = %s "
            "AND o.topic = 'job.closed' AND o.created_at > %s LIMIT 1", (chat_id, self.clock() - timedelta(seconds=REST_S))).fetchone() is not None


class Driver:
    """Starts the messages that waited, in swarmd."""

    def __init__(self, conn_factory: Callable[[], psycopg.Connection], of: Callable[[str], Chats]) -> None:
        """`of`: the projects of one person (swarm.people)."""
        self.conn_factory, self.of = conn_factory, of

    def step(self, conn: psycopg.Connection) -> int:
        started = 0
        for r in conn.execute(f"SELECT DISTINCT c.tenant FROM chat_messages m JOIN chats c ON c.id = m.chat_id WHERE {WAITS}").fetchall():
            try:
                started += self.of(r["tenant"]).start_waiting(conn)
            except psycopg.OperationalError:
                raise
            except Exception:  # noqa: BLE001 - what one person sent holds up nobody else
                log.exception("a waiting message could not be started")
        return started

    def run_forever(self, stop: threading.Event) -> None:
        conn = None
        while not stop.is_set():
            try:
                conn = conn or self.conn_factory()
                self.step(conn)
            except Exception:  # noqa: BLE001 - keep going; the next step retries
                log.exception("a waiting message could not be started")
                if conn is not None:
                    conn.close()
                conn = None
            stop.wait(STEP_S)
        if conn is not None:
            conn.close()


def list_chats(conn: psycopg.Connection, tenant: str) -> list[dict]:
    """Latest activity first."""
    rows = conn.execute(
        """
        SELECT c.id, c.title, c.folder, c.left_out, c.created_at, l.created_at AS last_at, n.count,
               l.job_id, j.state, j.outcome
        FROM chats c JOIN LATERAL (SELECT * FROM chat_messages m WHERE m.chat_id = c.id AND m.job_id IS NOT NULL
                                   ORDER BY position DESC LIMIT 1) l ON true
        JOIN LATERAL (SELECT count(*) FROM chat_messages m WHERE m.chat_id = c.id AND m.job_id IS NOT NULL) n ON true
        JOIN jobs j ON j.id = l.job_id
        WHERE c.tenant = %s AND c.merged_into IS NULL ORDER BY l.created_at DESC, c.id LIMIT 200
        """, (tenant,)).fetchall()
    return [{"id": str(r["id"]), "title": r["title"], "name": name_of(r), "folder": r["folder"], "left_out": r["left_out"],
             "created_at": r["created_at"].isoformat(), "last_at": r["last_at"].isoformat(), "messages": r["count"],
             "job_id": str(r["job_id"]), "working": r["state"] != "closed", "outcome": r["outcome"]} for r in rows]


def name_of(chat: dict) -> str:
    """A project is called like its folder."""
    return Path(chat["folder"]).name or chat["folder"] if chat["folder"] else chat["title"]


def show(conn: psycopg.Connection, tenant: str, chat_id: UUID) -> dict | None:
    chat = find(conn, tenant, chat_id)
    if chat is None:
        return None
    said = conn.execute(
        f"SELECT m.*, {WAITS} AS waits, j.state AS round, g.kind, g.nth, g.name FROM chat_messages m LEFT JOIN jobs j ON j.id = m.job_id "
        "LEFT JOIN agents g ON g.id = m.to_agent WHERE m.chat_id = %s ORDER BY m.position", (chat["id"],)).fetchall()
    return {"id": str(chat["id"]), "title": chat["title"], "name": name_of(chat), "folder": chat["folder"], "left_out": chat["left_out"],
            "too_large": chat["too_large"], "fresh_from": chat["fresh_from"], "picks": chat["picks"], "preferences": chat["preferences"],
            "created_at": chat["created_at"].isoformat(),
            "agents": [{"id": str(m.id), "name": m.name, "kind": m.kind, "source": m.source, "cli": m.cli, "pick": m.pick.kept(), "given": m.given.kept(),
                        "working": team.running(conn, m.id, reply=True) is not None}
                       for m in team.of_chat(conn, chat["id"])],
            "messages": [message(m) for m in said]}


def message(m: dict) -> dict:
    state = ("started" if m["job_id"] else "told" if m["told_at"] else "failed" if m["facts"].get("failed") else
             "dropped" if m["dropped_at"] else "waiting" if m["waits"] else "telling")
    return {"id": str(m["id"]), "position": m["position"], "text": m["text"], "at": m["created_at"].isoformat(), "state": state,
            "job_id": str(m["job_id"]) if m["job_id"] else None,
            "attempt_id": str(m["attempt_id"]) if m["attempt_id"] else None,
            "to": str(m["to_agent"]) if m["to_agent"] else None, "to_name": names.called(m["kind"], m["nth"], m["name"]) if m["to_agent"] else None,
            "told_at": m["told_at"].isoformat() if m["told_at"] else None, "facts": m["facts"],
            "files": [{k: f[k] for k in ("label", "path", "size") if k in f} for f in m["files"]]}
