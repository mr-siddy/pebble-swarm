"""Files that ship with the code but are not Python: the web app, Dockerfiles, rates, example tasks.

An installed package has them in swarm/_bundle (put there by hatch_build.py); a checkout has them at
its root. Both use the same relative paths. Nothing else may look for these files by itself.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
BUNDLE = PACKAGE / "_bundle"
CHECKOUT = PACKAGE.parents[1]


def installed() -> bool:
    return BUNDLE.is_dir()


def path(*parts: str) -> Path:
    return (BUNDLE if installed() else CHECKOUT).joinpath(*parts)


def _add(h, folder: str, root: Path) -> None:
    for f in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(f"{folder}/{f.relative_to(root).as_posix()}\0".encode())
        h.update(hashlib.sha256(f.read_bytes()).digest())


def image_tag(name: str, *folders: str) -> str:
    """`name:<digest of the build files>`, so changed files mean a new image."""
    h = hashlib.sha256()
    for folder in folders:
        _add(h, folder, path(*folder.split("/")))
    return f"{name}:{h.hexdigest()[:12]}"


def code_digest() -> str:
    """Of all the package's files, so an upgrade is noticed."""
    h = hashlib.sha256()
    _add(h, "swarm", PACKAGE)
    return h.hexdigest()[:12]
