"""Reading a patch, and applying it to the user's folder when they ask."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path


class ApplyError(Exception):
    pass


def changes(patch: bytes) -> list[tuple[str, int, int]]:
    """Each file with its added and removed lines, as git itself counts them."""
    if not patch.strip():
        return []
    r = subprocess.run(["git", "apply", "--numstat", "-z", "-"], input=patch, capture_output=True, cwd=tempfile.gettempdir())
    out = []
    for row in r.stdout.split(b"\0"):
        parts = row.split(b"\t", 2)
        if len(parts) == 3:
            plus, minus = (int(x) if x.isdigit() else 0 for x in parts[:2])
            out.append((os.fsdecode(parts[2]), plus, minus))
    return out


def apply(folder: Path, patches: list[bytes]) -> None:
    """All patches in order, or nothing at all. git refuses paths outside the folder, through links and in .git."""
    # the folder may lie inside a larger repository, where git would take the paths from that one's root
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CEILING_DIRECTORIES"] = str(folder.resolve().parent)
    # as one patch: git applies one as a whole, but of several files it would keep those before a failure
    r = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], input=b"".join(p if p.endswith(b"\n") else p + b"\n" for p in patches),
                       cwd=folder, env=env, capture_output=True)
    if r.returncode != 0:
        raise ApplyError(r.stderr.decode("utf-8", "replace").strip().splitlines()[0].removeprefix("error: ")
                         if r.stderr.strip() else "git could not apply it")
