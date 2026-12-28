"""What the terminal app remembers between two starts: whether results go into the folder by themselves, and
which are there. A file that is missing or broken is an empty memory."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

MOST = 2_000            # results remembered; the oldest are forgotten


class Kept:
    def __init__(self, home: Path) -> None:
        self.path = home / "tui.json"

    def _read(self) -> dict:
        try:
            got = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return got if isinstance(got, dict) else {}

    def _write(self, **new) -> None:
        data = self._read() | new
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tui-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)

    @property
    def ask(self) -> bool:
        """Results wait for /apply."""
        return self._read().get("ask") is True

    @ask.setter
    def ask(self, on: bool) -> None:
        self._write(ask=on)

    def applied(self) -> list[str]:
        got = self._read().get("applied")
        return [x for x in got if isinstance(x, str)] if isinstance(got, list) else []

    def mark(self, jobs: list[str], applied: bool) -> None:
        rest = [j for j in self.applied() if j not in jobs]
        self._write(applied=(rest + jobs if applied else rest)[-MOST:])
