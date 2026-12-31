"""Several people on one swarmd, kept apart.

swarmd has one API token. A program that serves several people (it knows who they are and what each may do) sends for whom a
request is: `X-Swarm-Person: <id>`. Everything that request makes or sees is then that person's: the logins, the projects with
their agents and results. What belongs to somebody else answers as if it did not exist. In the database the person is the
`tenant` of `sources`, `chats` and `jobs`.

Without the header it is LOCAL, the one who runs this swarmd. On one's own computer nobody else exists: until SWARM_PEOPLE names
the folder that holds one folder for each person, the header is refused.

What only LOCAL can do is every route that does not ask for whom it is (swarm.api): submit a task folder, use API keys and local
models, run experiments, open the web app. A person has logins of their own and projects in their own folder.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCAL = "local"
HEADER = "X-Swarm-Person"
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")

_PASS = getattr(os, "O_PATH", os.O_RDONLY)      # to go through a directory, one need not be allowed to list it


def valid(person: str) -> bool:
    """As the header's value. LOCAL is meant by leaving the header out."""
    return person != LOCAL and bool(_ID.fullmatch(person))


def folder_of(root: Path, person: str, folder: Path) -> Path | None:
    """`folder` without links, if it is inside this person's own; else None."""
    if not valid(person):
        return None
    real, own = Path(os.path.realpath(folder)), Path(os.path.realpath(root)) / person
    return real if real != own and real.is_relative_to(own) else None


class Beneath:
    """Opens files of a folder without following a link on the way, whoever changes the folder meanwhile. `from_top`: nor on the way
    to the folder itself, for one that somebody else may move."""

    def __init__(self, folder: Path, *, from_top: bool = False) -> None:
        self._at: tuple[str, int] | None = None      # the last directory: files come in order
        flags = _PASS | os.O_DIRECTORY
        if not from_top:
            self._top = os.open(folder, flags)
            return
        self._top = os.open("/", flags)
        for part in Path(folder).parts[1:]:
            self._top = self._step(self._top, part)

    @staticmethod
    def _step(at: int, name: str) -> int:
        try:
            return os.open(name, _PASS | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
        finally:
            os.close(at)

    def parent(self, name: str) -> tuple[int, str]:
        """The directory of `name`, and its last part."""
        folder, _, last = name.rpartition("/")
        if last in ("", ".", "..") or name.startswith("/"):
            raise OSError(f"not a file name: {name!r}")
        if self._at is None or self._at[0] != folder:
            at = os.dup(self._top)
            for part in filter(None, folder.split("/")):
                if part == "..":
                    os.close(at)
                    raise OSError(f"not a file name: {name!r}")
                at = self._step(at, part)
            self._forget()
            self._at = (folder, at)
        return self._at[1], last

    def _forget(self) -> None:
        if self._at is not None:
            os.close(self._at[1])
            self._at = None

    def open(self, name: str, flags: int = 0) -> int:
        at, last = self.parent(name)
        return os.open(last, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=at)

    def link(self, name: str) -> str:
        at, last = self.parent(name)
        return os.readlink(last, dir_fd=at)

    def close(self) -> None:
        self._forget()
        os.close(self._top)


@contextmanager
def beneath(folder: Path, *, from_top: bool = False) -> Iterator[Beneath]:
    found = Beneath(folder, from_top=from_top)
    try:
        yield found
    finally:
        found.close()
