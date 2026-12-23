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

import io
import os
import re
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

FILE_MODES = {"100644": 0o644, "100755": 0o755}  # the only modes a candidate may produce
DELETED = "000000"
MAX_PATCH_BYTES = 8 * 1024 * 1024
GIT_TIMEOUT_S = 120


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


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, stdin: bytes | None = None,
         check: bool = True) -> subprocess.CompletedProcess[bytes]:
    base_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "LC_ALL": "C"}
    r = subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
                       input=stdin, capture_output=True, env={**base_env, **(env or {})},
                       timeout=GIT_TIMEOUT_S)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace')[-500:]}")
    return r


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


def build_candidate(repo: Path, base: str, patch: bytes, allowed: tuple[str, ...],
                    protected: tuple[str, ...]) -> GateResult:
    """Apply `patch` to `base` in a scratch index and judge the resulting change list."""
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
        tree = _git(repo, "write-tree", env=env).stdout.decode().strip()
        return GateResult(None, None, changes, tree, tree_archive(repo, tree, env))


def tree_archive(repo: Path, treeish: str, env: dict[str, str] | None = None) -> bytes:
    """A deterministic tar of a git tree: regular files (0644/0755) and symlinks, explicit
    directory entries, root-owned, mtime 0. Submodules are skipped."""
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", treeish, env=env).stdout
    entries = []
    for rec in filter(None, listing.split(b"\0")):
        meta, path = rec.split(b"\t", 1)
        mode, kind, sha = meta.decode().split()
        if kind == "blob":
            entries.append((mode, sha, path.decode("utf-8", "surrogateescape")))
    batch = _git(repo, "cat-file", "--batch", env=env,
                 stdin=b"".join(f"{sha}\n".encode() for _, sha, _ in entries)).stdout
    buf, pos = io.BytesIO(), 0
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        dirs = {"/".join(p.split("/")[:i]) for _, _, p in entries for i in range(1, p.count("/") + 1)}
        for d in sorted(dirs):
            info = tarfile.TarInfo(d)
            info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, 0
            tar.addfile(info)
        for mode, _, path in entries:
            header_end = batch.index(b"\n", pos)
            size = int(batch[pos:header_end].split()[2])
            data = batch[header_end + 1: header_end + 1 + size]
            pos = header_end + 1 + size + 1
            info = tarfile.TarInfo(path)
            info.mtime = 0
            if mode == "120000":
                info.type, info.linkname = tarfile.SYMTYPE, data.decode("utf-8", "surrogateescape")
                tar.addfile(info)
            else:
                info.size, info.mode = size, FILE_MODES.get(mode, 0o644)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()
