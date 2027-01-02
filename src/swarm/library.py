"""A project's designs and plans, kept for good: a folder of its own in Pebble Swarm's home, `chats/<id>/superpowers`, with `specs`
and `plans`, and a git history in which each version is a commit.

The project has the same files in docs/superpowers, where the person and the agents work with them. This folder has all that were
ever there or were written by the orchestrator, whatever became of the round: one that failed, was stopped, or was taken out
again. Nothing is removed here. The orchestrator gets those that the project does not have any more (swarm.runner)."""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from swarm import gate
from swarm.skills import FOLDERS

log = logging.getLogger(__name__)

NAME = "superpowers"
TOP = "docs/superpowers/"                       # left out of the names in this folder
WHO = {f"GIT_{x}_{y}": v for x in ("AUTHOR", "COMMITTER") for y, v in (("NAME", "Pebble Swarm"), ("EMAIL", "swarm@localhost"))}
_writing = threading.Lock()


def make(root: Path) -> Path:
    """The folder of the project whose own copy is in `root`."""
    folder = root / NAME
    for sub in FOLDERS:
        (folder / sub.removeprefix(TOP)).mkdir(parents=True, exist_ok=True)
    if not (folder / ".git").is_dir():
        gate._git(folder, "init", "-q", "-b", "main")
    return folder


def keep(root: Path, documents: Mapping[str, bytes], why: str) -> None:
    """A version of each one that is new or has changed. `why`: what the person wrote, or where it comes from. A round never fails because of this."""
    try:
        with _writing:
            folder = make(root)
            new = []
            for path, content in documents.items():
                file = folder / path.removeprefix(TOP)
                if not file.is_file() or file.read_bytes() != content:
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_bytes(content)
                new.append(path.removeprefix(TOP))
            if new:
                gate._git(folder, "--literal-pathspecs", "add", "-f", "--", *new)
                if gate._git(folder, "diff", "--cached", "--quiet", check=False).returncode:
                    gate._git(folder, "commit", "-q", "--no-verify", "--no-gpg-sign", "-F", "-", env=WHO, stdin=(why.strip() or "No words").encode())
    except (OSError, RuntimeError) as e:
        log.error("the documents could not be kept in %s: %s", root / NAME, e)


def latest(root: Path) -> dict[str, bytes]:
    """The newest version of each, by the name it has in a project."""
    folder = root / NAME
    return {f"{TOP}{p.relative_to(folder).as_posix()}": p.read_bytes()
            for sub in FOLDERS for p in sorted((folder / sub.removeprefix(TOP)).rglob("*.md")) if p.is_file() and not p.is_symlink()}


def listed(root: Path) -> list[dict[str, Any]]:
    """Each document with its versions, the newest first."""
    with _writing:
        folder = make(root)
    if gate._git(folder, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode:
        return []
    found: dict[str, list[dict[str, str]]] = {}
    for record in gate._git(folder, "log", "--format=%x01%H%x02%cI%x02%s%x02", "--name-only", "-z", "--no-renames").stdout.split(b"\x01")[1:]:
        version, at, why, names = record.split(b"\x02", 3)
        for name in filter(None, names.replace(b"\n", b"").split(b"\0")):
            found.setdefault(TOP + os.fsdecode(name), []).append({"version": version.decode(), "at": at.decode(), "why": why.decode("utf-8", "replace")[:200]})
    return [{"path": path, "versions": versions} for path, versions in found.items()]


def read(root: Path, version: str, path: str) -> bytes | None:
    """A document as it was in this version."""
    if not path.startswith(TOP) or len(version) != 40 or not set(version) <= set("0123456789abcdef"):
        return None
    r = gate._git(make(root), "cat-file", "blob", f"{version}:{path.removeprefix(TOP)}", check=False)
    return None if r.returncode else r.stdout
