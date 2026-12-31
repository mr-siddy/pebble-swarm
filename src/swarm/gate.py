"""Stage 1 of grading (spec §8.2): git, not a patch parser, decides what a patch touches.

Runs on the host; no candidate code runs. The patch is applied with `git apply --cached` to a
temporary index built from the base commit. Objects git writes go to a temporary object
directory (the task repo's objects are reachable read-only as an alternate), so the task repo
is never modified. The authoritative change list is `git diff --cached --raw -z <base>`; the
candidate tree is the index's `git write-tree`, exported by `tree_archive` straight from git
objects (not `git archive`, which would honour export-ignore/export-subst attributes that a
candidate could add).
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
import tarfile
import tempfile
import threading
import time
import zlib
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

FILE_MODES = {"100644": 0o644, "100755": 0o755}  # the only modes a candidate may produce
DELETED = "000000"
# control characters, other line ends, and what turns the direction of writing: a name with these does not read as it is
_UNSEEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")
MAX_PATCH_BYTES = 8 * 1024 * 1024
GIT_TIMEOUT_S = 120
KEEP_TREE_S = 120.0       # a built tree that nobody asked for since is dropped after this
PAGE = 4096


@dataclass(frozen=True)
class Change:
    status: str            # git raw status letter: A, M, D, T
    path: str
    old_mode: str
    new_mode: str


@dataclass(frozen=True)
class GateResult:
    verdict: str | None    # None, "rejected:apply" or "rejected:gate"
    reason: str | None
    changes: tuple[Change, ...] = ()
    tree: str | None = None
    archive: bytes | None = None  # candidate tree as tar (root-owned entries)

    @property
    def ok(self) -> bool:
        return self.verdict is None


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """`**` matches across directories, `*` and `?` stay within one path segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(_glob_regex(p).match(path) for p in patterns)


# We never fetch. But a repository's own settings can make git do that for an object that is missing, with a command they name.
# GIT_ALLOW_PROTOCOL counts more than those settings; git older than 2.44 knows only that one
NO_FETCH = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none"}


def _env(env: dict[str, str] | None = None) -> dict[str, str]:
    return {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C", **NO_FETCH, **(env or {})}


def _command(repo: Path, *args: str) -> list[str]:
    return ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args]


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, stdin: bytes | None = None,
         check: bool = True, timeout: float | None = GIT_TIMEOUT_S) -> subprocess.CompletedProcess[bytes]:
    r = subprocess.run(_command(repo, *args), input=stdin, capture_output=True, env=_env(env), timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace')[-500:]}")
    return r


def write_blob(objects: Path, data: bytes) -> str:
    """Store `data` as a loose object; returns its id."""
    raw = b"blob %d\0" % len(data) + data
    sha = hashlib.sha1(raw).hexdigest()
    path = objects / sha[:2] / sha[2:]
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, "wb") as f:
            f.write(zlib.compress(raw, 1))
        os.chmod(tmp, 0o444)
        os.replace(tmp, path)
    return sha


def _raw_changes(raw: bytes) -> tuple[Change, ...]:
    """Parse `git diff --raw -z --no-renames`: `:old new sha sha S\\0path\\0` per entry."""
    tokens, changes, i = raw.split(b"\0"), [], 0
    while i + 1 < len(tokens) and tokens[i]:
        old_mode, new_mode, _, _, status = tokens[i].decode().lstrip(":").split(" ")
        changes.append(Change(status[0], tokens[i + 1].decode("utf-8", "surrogateescape"), old_mode, new_mode))
        i += 2
    return tuple(changes)


def _violation(c: Change, allowed: tuple[str, ...], protected: tuple[str, ...]) -> str | None:
    if matches(c.path, protected):
        return f"protected path {c.path!r}"
    if not matches(c.path, allowed):
        return f"path outside allowed_paths {c.path!r}"
    if c.new_mode not in FILE_MODES and not (c.status == "D" and c.new_mode == DELETED):
        return f"file mode {c.new_mode} not allowed for {c.path!r}"
    return None


def _odd_name(repo: Path, base: str, changes: tuple[Change, ...]) -> str | None:
    """A name that does not read as it is, unless the project has it already, also elsewhere."""
    odd = {part: c.path for c in changes if c.status == "A" for part in c.path.split("/") if _UNSEEN.search(part)}
    if odd:
        there = _git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", base).stdout.decode("utf-8", "surrogateescape")
        for known in {part for path in there.split("\0") for part in path.split("/")}:
            odd.pop(known, None)
    return f"the name of the new file {next(iter(odd.values()))!r} has signs that nobody can see" if odd else None


class _Trees:
    """The trees built last, for a short time: agents that start together, and the checks of what they start from,
    all need the same one. The result depends only on the key. Two that ask at once wait for one build."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: dict[tuple, tuple[Future, float]] = {}

    def get(self, key: tuple, build: Callable[[], GateResult]) -> GateResult:
        self.forget_old()
        with self._lock:
            found = self._kept.get(key)
            mine = found is None
            future = Future() if found is None else found[0]
            self._kept[key] = (future, time.monotonic())
        if mine:
            try:
                future.set_result(build())
            except BaseException as e:
                with self._lock:
                    self._kept.pop(key, None)       # trouble is not kept: the next one tries again
                future.set_exception(e)
                raise
        return future.result()

    def forget_old(self) -> None:
        """Also bounded in size, by the memory of this computer; the newest one always stays."""
        now, room = time.monotonic(), os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 32
        with self._lock:
            for nth, (key, (future, used)) in enumerate(sorted(self._kept.items(), key=lambda x: -x[1][1])):
                if not future.done() or future.exception() is not None:
                    continue
                room -= len(future.result().archive or b"")
                if now - used > KEEP_TREE_S or nth and room < 0:
                    del self._kept[key]


trees = _Trees()


def build_candidate(repo: Path, base: str, patch: bytes, allowed: tuple[str, ...],
                    protected: tuple[str, ...]) -> GateResult:
    """Apply `patch` to `base` in a scratch index and judge the resulting change list."""
    key = (os.path.realpath(repo), base, hashlib.sha256(patch).digest(), tuple(allowed), tuple(protected))
    return trees.get(key, lambda: _build_candidate(repo, base, patch, allowed, protected))


def _build_candidate(repo: Path, base: str, patch: bytes, allowed: tuple[str, ...],
                     protected: tuple[str, ...]) -> GateResult:
    if len(patch) > MAX_PATCH_BYTES:
        return GateResult("rejected:apply", f"patch larger than {MAX_PATCH_BYTES} bytes")
    objects = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.decode().strip()
    with tempfile.TemporaryDirectory(prefix="swarm-gate-") as tmp:
        os.mkdir(f"{tmp}/objects")
        env = {"GIT_INDEX_FILE": f"{tmp}/index", "GIT_OBJECT_DIRECTORY": f"{tmp}/objects",
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        _git(repo, "read-tree", base, env=env)
        if patch.strip():
            Path(tmp, "candidate.patch").write_bytes(patch)
            r = _git(repo, "apply", "--cached", "--whitespace=nowarn", f"{tmp}/candidate.patch",
                     env=env, check=False)
            if r.returncode != 0:
                return GateResult("rejected:apply", r.stderr.decode("utf-8", "replace")[-1000:])
        raw = _git(repo, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-ext-diff", base, env=env)
        changes = _raw_changes(raw.stdout)
        for c in changes:
            reason = _violation(c, allowed, protected)
            if reason:
                return GateResult("rejected:gate", reason, changes)
        if reason := _odd_name(repo, base, changes):
            return GateResult("rejected:gate", reason, changes)
        tree = _git(repo, "write-tree", env=env).stdout.decode().strip()
        return GateResult(None, None, changes, tree, tree_archive(repo, tree, env))


def entries(repo: Path, treeish: str, env: dict[str, str] | None = None) -> list[tuple[str, str, str, int]]:
    """(mode, sha, path, size) of a tree's files and links. Submodules are skipped."""
    out = []
    for rec in filter(None, _git(repo, "ls-tree", "-r", "-l", "-z", "--full-tree", treeish, env=env).stdout.split(b"\0")):
        meta, path = rec.split(b"\t", 1)
        mode, kind, sha, size = meta.decode().split()
        if kind == "blob":
            out.append((mode, sha, path.decode("utf-8", "surrogateescape"), int(size)))
    return out


def tree_bytes(repo: Path, treeish: str) -> int:
    """What a project takes on a disk or in a container's memory: whole pages for each file."""
    return sum(PAGE * (size // PAGE + 1) for *_, size in entries(repo, treeish))


def tree_archive(repo: Path, treeish: str, env: dict[str, str] | None = None) -> bytes:
    """A deterministic tar of a git tree: regular files (0644/0755) and symlinks, explicit
    directory entries, root-owned, mtime 0. Submodules are skipped."""
    found = entries(repo, treeish, env)
    buf = io.BytesIO()
    with tempfile.TemporaryFile() as ids, tempfile.TemporaryFile() as err:
        ids.write(b"".join(f"{sha}\n".encode() for _, sha, _, _ in found))
        ids.seek(0)
        p = subprocess.Popen(_command(repo, "cat-file", "--batch"), stdin=ids, stdout=subprocess.PIPE, stderr=err, env=_env(env))
        timer = threading.Timer(GIT_TIMEOUT_S, p.kill)
        timer.start()
        try:
            with p, tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
                _add_entries(tar, found, p.stdout)
        except (ValueError, tarfile.TarError, OSError):
            p.kill()
            err.seek(0)
            raise RuntimeError(f"git cat-file failed: {err.read()[-500:].decode('utf-8', 'replace')}") from None
        finally:
            timer.cancel()
        if p.returncode != 0:
            err.seek(0)
            raise RuntimeError(f"git cat-file failed: {err.read()[-500:].decode('utf-8', 'replace')}")
    return buf.getvalue()


def _add_entries(tar: tarfile.TarFile, found: list[tuple[str, str, str, int]], batch) -> None:
    dirs = {"/".join(p.split("/")[:i]) for _, _, p, _ in found for i in range(1, p.count("/") + 1)}
    for d in sorted(dirs):
        info = tarfile.TarInfo(d)
        info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, 0
        tar.addfile(info)
    for mode, sha, path, size in found:
        head = batch.readline().split()
        if head != [sha.encode(), b"blob", str(size).encode()]:
            raise ValueError(f"unexpected answer for {sha}")
        info = tarfile.TarInfo(path)
        info.mtime = 0
        if mode == "120000":
            info.type, info.linkname = tarfile.SYMTYPE, batch.read(size).decode("utf-8", "surrogateescape")
            tar.addfile(info)
        else:
            info.size, info.mode = size, FILE_MODES.get(mode, 0o644)
            tar.addfile(info, batch)
        batch.read(1)
