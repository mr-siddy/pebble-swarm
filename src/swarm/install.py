"""One home of the installed app: its id, ports and database, chosen at the first start and kept.

`pebble-swarm start` writes <home>/install.json (0600) once. A home without it (a checkout's
~/.swarm) keeps the settings in swarm.config.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
from dataclasses import dataclass, field
from pathlib import Path

FILE = "install.json"


class InstallError(RuntimeError):
    pass


@dataclass(frozen=True)
class Install:
    home: Path
    id: str                 # random, in every Docker name: the home may move and the ports may change
    api_port: int
    db_port: int
    db_password: str = field(repr=False)
    external_url: str = field(default="", repr=False)       # the user's own database; then no Postgres is run

    def name(self, part: str) -> str:
        return f"pebble-swarm-{self.id}-{part}"

    @property
    def database_url(self) -> str:
        return self.external_url or f"postgresql://swarm:{self.db_password}@127.0.0.1:{self.db_port}/swarm"

    @property
    def container_database_url(self) -> str:
        return f"postgresql://swarm:{self.db_password}@{self.name('postgres')}:5432/swarm"


def read(home: Path) -> Install | None:
    path = Path(home) / FILE
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return Install(Path(home), str(d["id"]), int(d["api_port"]), int(d["db_port"]), str(d["db_password"]),
                       str(d["external_url"]))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise InstallError(f"cannot read {path}: {type(e).__name__}. It holds the password of this home's "
                           "database, so restore it from a backup rather than deleting it") from None


def save(inst: Install) -> Install:
    inst.home.mkdir(parents=True, exist_ok=True)
    os.chmod(inst.home, 0o700)
    tmp = inst.home / f".{FILE}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"id": inst.id, "api_port": inst.api_port, "db_port": inst.db_port,
                   "db_password": inst.db_password, "external_url": inst.external_url}, f)
    os.replace(tmp, inst.home / FILE)
    return inst


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def create(home: Path, api_port: int, external_url: str = "") -> Install:
    return save(Install(Path(home), secrets.token_hex(6), api_port, free_port(), secrets.token_hex(24), external_url))
