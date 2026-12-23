from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

from swarm import install, resources

DEFAULT_DATABASE_URL = "postgresql://swarm:swarm@localhost:5435/swarm"
APP = "pebble-swarm" if resources.installed() else "uv run pebble-swarm"      # how messages name the app's command
AS_APP = False       # set by `pebble-swarm`, which is the app also in a checkout


@dataclass(frozen=True)
class Settings:
    database_url: str
    home: Path

    @property
    def objects_dir(self) -> Path:
        return self.home / "objects"


def default_home() -> Path:
    return Path.home() / (".pebble-swarm" if resources.installed() else ".swarm")


def is_app() -> bool:
    return AS_APP or resources.installed()


def command(home: Path) -> str:
    """How this home's commands start in a terminal. The swarmd that `pebble-swarm start` runs in a checkout is a
    process of its own, where AS_APP is not set, but its home has an install's record."""
    if resources.installed():
        return "pebble-swarm"
    return APP if AS_APP or install.read(home) is not None else "uv run swarm"


def load_settings() -> Settings:
    """An install's own database wins over SWARM_DATABASE_URL: it was chosen at the first start."""
    home = Path(os.environ.get("SWARM_HOME") or default_home()).expanduser()
    if inst := install.read(home):
        return Settings(inst.database_url, home)
    url = os.environ.get("SWARM_DATABASE_URL")
    if not url and is_app():
        raise install.InstallError(f"{home} is not set up yet: run `{APP} start`")
    return Settings(url or DEFAULT_DATABASE_URL, home)


def instance_id(home: Path, database_url: str) -> str:
    """Short, stable id of this swarmd: the install's own, else a hash of its home's realpath and its
    database URL sans password."""
    if inst := install.read(Path(home).expanduser()):
        return inst.id
    info = conninfo_to_dict(database_url)
    info.pop("password", None)
    db_key = "&".join(f"{k}={v}" for k, v in sorted(info.items()))
    raw = f"{os.path.realpath(Path(home).expanduser())}\n{db_key}".encode()
    return hashlib.sha256(raw).hexdigest()[:12]
