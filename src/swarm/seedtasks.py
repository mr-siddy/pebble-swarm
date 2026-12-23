"""Seed calibration tasks (spec §10.6): build each task's git repository from its sources.

A seed task folder holds `task.toml`, `prompt.md`, `hidden/` and `source/` (the files of the
repository the agent works on). `materialize(task_dir)` turns `source/` into `task_dir/repo`, a
one-commit git repository whose commit id is fully determined by the sources: fixed author,
committer, date and message, no user/system git config, no hooks, sha1 objects, every file
mode 100644. That commit is the `base_commit` pinned in `task.toml`; a mismatch is an error
(the sources changed without updating the pin — print the new value with
`python -m swarm.seedtasks <task_dir>`).
"""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO_DIR = "repo"
SOURCE_DIR = "source"
_SKIP = {"__pycache__", ".pytest_cache", ".DS_Store", ".git"}
_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_DEFAULT_HASH": "sha1",
    "GIT_AUTHOR_NAME": "swarm seed", "GIT_AUTHOR_EMAIL": "seed@swarm.invalid",
    "GIT_COMMITTER_NAME": "swarm seed", "GIT_COMMITTER_EMAIL": "seed@swarm.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
    "LC_ALL": "C", "TZ": "UTC",
}
_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
           "-c", "core.fileMode=true", "-c", "core.symlinks=true")


class SeedTaskError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | _ENV
    r = subprocess.run(["git", "-C", str(repo), *_CONFIG, *args], capture_output=True, text=True,
                       env=env, timeout=120)
    if r.returncode != 0:
        raise SeedTaskError(f"git {args[0]} in {repo} failed: {r.stderr.strip()[-500:]}")
    return r.stdout.strip()


def _source_files(source: Path) -> list[Path]:
    if not source.is_dir():
        raise SeedTaskError(f"{source} not found")
    files = []
    for p in sorted(source.rglob("*")):
        rel = p.relative_to(source)
        if any(part in _SKIP for part in rel.parts) or p.suffix == ".pyc":
            continue
        if p.is_symlink() or (not p.is_file() and not p.is_dir()):
            raise SeedTaskError(f"{p}: only regular files are allowed in {SOURCE_DIR}/")
        if p.is_file():
            files.append(rel)
    if not files:
        raise SeedTaskError(f"{source} has no files")
    return files


def _build(task_dir: Path, dest: Path) -> str:
    """Create the repository at `dest` (must not exist); return its commit id."""
    source = task_dir / SOURCE_DIR
    files = _source_files(source)
    dest.mkdir()
    for rel in files:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((source / rel).read_bytes())
        target.chmod(0o644)
    _git(dest, "init", "-q", "-b", "main")
    _git(dest, "add", "--", *(rel.as_posix() for rel in files))
    _git(dest, "commit", "-q", "--no-verify", "-m", "Initial import")
    return _git(dest, "rev-parse", "HEAD")


def source_commit(task_dir: Path) -> str:
    """The commit id `materialize` would produce for this task's sources."""
    with tempfile.TemporaryDirectory(prefix="swarm-seed-") as tmp:
        return _build(Path(task_dir), Path(tmp) / REPO_DIR)


def pinned_commit(task_dir: Path) -> str:
    try:
        data = tomllib.loads((Path(task_dir) / "task.toml").read_text(encoding="utf-8"))
        return data["task"]["base_commit"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError) as e:
        raise SeedTaskError(f"{task_dir}/task.toml has no readable [task].base_commit: {e}") from e


def _is_good(repo: Path, commit: str) -> bool:
    if not (repo / ".git").is_dir():
        return False
    try:
        return _git(repo, "rev-parse", "HEAD") == commit and _git(repo, "status", "--porcelain") == ""
    except SeedTaskError:
        return False


def materialize(task_dir: Path) -> Path:
    """Create (or reuse) `task_dir/repo` at the task's pinned base commit; return its path.

    Idempotent: a clean repository already at the pinned commit is reused; anything else at
    that path is replaced. The new repository is built beside it and renamed into place.
    """
    task_dir = Path(task_dir)
    commit, repo = pinned_commit(task_dir), task_dir / REPO_DIR
    if _is_good(repo, commit):
        return repo
    tmp = task_dir / f".repo-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        built = _build(task_dir, tmp)
        if built != commit:
            raise SeedTaskError(
                f"{task_dir.name}: sources build commit {built} but task.toml pins base_commit {commit}")
        if _is_good(repo, commit):  # another process won the race
            return repo
        if repo.exists() or repo.is_symlink():
            shutil.rmtree(repo) if repo.is_dir() and not repo.is_symlink() else repo.unlink()
        tmp.rename(repo)
        return repo
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def task_dirs(root: Path = Path("tasks")) -> list[Path]:
    return sorted(p for p in Path(root).iterdir() if (p / "task.toml").is_file() and (p / SOURCE_DIR).is_dir())


def materialize_all(root: Path = Path("tasks")) -> list[Path]:
    """Materialize every seed task under `root` (sorted by name); return the repo paths."""
    return [materialize(d) for d in task_dirs(root)]


if __name__ == "__main__":  # print the commit each task's sources build (for pinning base_commit)
    for arg in sys.argv[1:] or [str(d) for d in task_dirs()]:
        print(f"{source_commit(Path(arg))}  {arg}")
