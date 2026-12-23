"""Starting and stopping the installed app: its Postgres container and its swarmd process.

Everything belongs to one home (swarm.install). Nothing here stops a process or container that
this home did not start. Stopping keeps all data.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import httpx
import psycopg

from swarm import install, resources, seedtasks
from swarm.config import APP
from swarm.install import Install

POSTGRES_IMAGE = "postgres:16"
PROCESS_FILE = "swarmd.json"
START_S = 1800.0        # the first start builds the Docker images
STOP_S = 90.0
RESTART = f"run `{APP} stop`, then `{APP} start`"


class ServiceError(RuntimeError):
    """Something the user has to act on; the message says what."""


class DockerDown(ServiceError):
    """Docker is not running, so none of its containers is either."""


@contextlib.contextmanager
def docker_errors(doing: str):
    """Any failure of a Docker call becomes a ServiceError."""
    from docker.errors import DockerException
    from requests.exceptions import RequestException

    try:
        yield
    except (DockerException, RequestException) as e:
        raise ServiceError(f"could not {doing}: {getattr(e, 'explanation', None) or e}") from None


def docker_client():
    import docker
    from docker.errors import DockerException
    from requests.exceptions import RequestException

    try:
        client = docker.from_env()
        client.ping()
        return client
    except (DockerException, RequestException) as e:
        if "timed out" in str(e):
            raise ServiceError("Docker does not answer. Restart Docker and try again") from None
        if "Permission denied" in str(e):
            raise ServiceError("you are not allowed to use Docker. On Linux, add yourself to the docker group: "
                               "https://docs.docker.com/engine/install/linux-postinstall/") from None
        raise DockerDown("Docker is not running. Start Docker Desktop (or the Docker service) and try again; "
                         "to install it, see https://docs.docker.com/get-docker/") from None


def _taken(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


# ---------------------------------------------------------------- Postgres

def ensure_postgres(client, inst: Install, wait_s: float = 90.0) -> Install:
    """This home's database: published on loopback only, and reachable by the gateway by name. Returns
    the install, with a new database port if another program has taken the old one.

    The data is in the volume, so a container that is not running is replaced, not restarted: it may
    be left from a failed start or belong to a network that is gone."""
    from docker.errors import NotFound

    name, net = inst.name("postgres"), inst.name("db")
    labels = {"pebble-swarm.install": inst.id}
    with docker_errors(f"start the database container {name}"):
        if not any(n.name == net for n in client.networks.list(names=[net])):
            client.networks.create(net, driver="bridge", labels=labels)
        try:
            old = client.containers.get(name)
        except NotFound:
            old = None
        if old is None or old.status != "running":
            if old is not None:
                old.remove(force=True)
            if _taken(inst.db_port):
                inst = install.save(replace(inst, db_port=install.free_port()))
            client.containers.run(
                POSTGRES_IMAGE, name=name, detach=True, labels=labels, network=net,
                environment={"POSTGRES_USER": "swarm", "POSTGRES_DB": "swarm", "POSTGRES_PASSWORD": inst.db_password},
                volumes={inst.name("pg"): {"bind": "/var/lib/postgresql/data", "mode": "rw"}},
                ports={"5432/tcp": ("127.0.0.1", inst.db_port)})
    deadline = time.monotonic() + wait_s
    while True:
        try:
            psycopg.connect(inst.database_url, connect_timeout=2).close()
            return inst
        except psycopg.OperationalError as e:
            if "password authentication failed" in str(e):
                raise ServiceError(f"the database volume {inst.name('pg')} was made with another password than the "
                                   f"one in {inst.home / install.FILE}; restore that file") from None
            if time.monotonic() > deadline:
                raise ServiceError(f"the database did not start; see `docker logs {name}`") from None
            time.sleep(0.3)


def stop_postgres(client, inst: Install) -> None:
    from docker.errors import NotFound

    with docker_errors("stop the database"), contextlib.suppress(NotFound):
        client.containers.get(inst.name("postgres")).stop(timeout=20)


# ---------------------------------------------------------------- the gateway

_ASK = ("import sys, httpx\n"        # as the gateway itself asks: no proxy, no redirects
        "try:\n"
        "    with httpx.stream('GET', sys.argv[1], timeout=10, trust_env=False):\n"
        "        pass\n"
        "except httpx.HTTPError:\n"
        "    sys.exit(1)\n")


def reaches(client, inst: Install, base_url: str) -> bool:
    """Whether the endpoint gives any HTTP answer to this home's gateway container, which is where agents'
    requests come from. ServiceError if there is no gateway to ask."""
    from swarm.daemon import INSTANCE_LABEL
    from swarm.sources import container_url

    with docker_errors("ask the app's gateway container"):
        found = client.containers.list(filters={"label": ["swarm.role=gateway", f"{INSTANCE_LABEL}={inst.id}"]})
        if not found:
            raise ServiceError("the app's gateway container is not running")
        return found[0].exec_run(["python", "-c", _ASK, container_url(base_url) + "/models"]).exit_code == 0


# ---------------------------------------------------------------- example tasks

def install_tasks(home: Path) -> None:
    """Copy the example tasks to <home>/tasks. One that is there already is the user's: left as it is."""
    root = Path(home) / "tasks"
    root.mkdir(parents=True, exist_ok=True)
    for src in seedtasks.task_dirs(resources.path("tasks")):
        dest = root / src.name
        if dest.exists():
            continue
        try:
            with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as tmp:
                new = Path(tmp) / src.name
                shutil.copytree(src, new, ignore=shutil.ignore_patterns(seedtasks.REPO_DIR, ".repo-*", "__pycache__"))
                seedtasks.materialize(new)
                new.rename(dest)
        except (OSError, seedtasks.SeedTaskError) as e:      # also: git is not installed
            raise ServiceError(f"could not copy the example task {src.name} to {root}: {e}") from None


# ---------------------------------------------------------------- swarmd's settings

def _absolute(path: str) -> str:
    return str(Path(path).expanduser().absolute())


def swarmd_env(inst: Install, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The caller's environment (provider keys are read from it) plus this home's settings. What the
    caller has set wins, except the home, the port and the database, which belong to the install.
    Relative paths are the caller's: swarmd runs in another folder. Applying it twice changes nothing."""
    env = dict(os.environ if env is None else env)
    own = {
        "SWARM_GATEWAY_CONTAINER": inst.name("gateway"),
        "SWARM_INTERNAL_NETWORK": inst.name("internal"),
        "SWARM_GATEWAY_IMAGE": f"pebble-swarm-gateway:{inst.id}",
        "SWARM_AGENT_IMAGE": resources.image_tag("pebble-swarm-agent", "images/agent", "images/task-python"),
        "PYTHONUNBUFFERED": "1",
    }
    for var in ("SWARM_RATE_FILE", "SWARM_UI_DIR"):
        if env.get(var):
            env[var] = _absolute(env[var])
    if env.get("SWARM_TASK_ROOTS"):
        env["SWARM_TASK_ROOTS"] = ":".join(_absolute(p) for p in env["SWARM_TASK_ROOTS"].split(":") if p.strip())
    if not inst.external_url:
        given = (n.strip() for n in env.get("SWARM_GATEWAY_NETWORKS", "").split(","))
        networks = [n for n in given if n and n != inst.name("db")]
        env |= {"SWARM_GATEWAY_NETWORKS": ",".join([*networks, inst.name("db")]),
                "SWARM_GATEWAY_DATABASE_URL": inst.container_database_url}
    return {**own, **env, "SWARM_DATABASE_URL": inst.database_url, "SWARM_HOME": _absolute(str(inst.home)),
            "SWARM_API_PORT": str(inst.api_port)}


# ---------------------------------------------------------------- the swarmd process

# -P: never import from the working directory, which is the home
SWARMD = [sys.executable, "-P", "-m", "swarm.daemon"]


def log_path(home: Path) -> Path:
    return Path(home) / "logs" / "swarmd.log"


def _flock(f, how: int, wait_s: float = 0.0) -> bool:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(f, how | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def _record(home: Path) -> dict | None:
    """What `_spawn` wrote about this home's running swarmd, or None if it is not running.

    swarmd inherits a lock on PROCESS_FILE and so holds it exactly as long as it lives. The pid in the
    file counts only while the lock is held: after a crash or a reboot it may be another program's."""
    try:
        with open(Path(home) / PROCESS_FILE, encoding="utf-8") as f:
            return None if _flock(f, fcntl.LOCK_SH) else json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def running(home: Path) -> int | None:
    """The pid of this home's swarmd, or None."""
    record = _record(home)
    return record and record["pid"]


def outdated(home: Path) -> bool:
    """Whether swarmd is running and was started from other code than this, as after an upgrade."""
    record = _record(home)
    return record is not None and record.get("code") != resources.code_digest()


@contextlib.contextmanager
def _locked(home: Path):
    """One start or stop at a time."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(home / ".service.lock", "w") as f:
        if not _flock(f, fcntl.LOCK_EX):
            raise ServiceError(f"another `{APP} start` or `stop` is still working on this home")
        yield


def _check_database(inst: Install | None, url: str) -> None:
    """Refuse a SWARM_DATABASE_URL that this home cannot use. No message shows it: it may hold a password."""
    if inst is not None:
        if url != inst.database_url:
            raise ServiceError("SWARM_DATABASE_URL names another database than the one this home has used since its "
                               "first start. Unset it to go on with that one, or set SWARM_HOME to another folder "
                               "to use the other")
        return
    try:        # it is kept from now on, so a mistake must show first
        psycopg.connect(url, connect_timeout=5).close()
    except psycopg.Error as e:
        raise ServiceError(f"cannot connect to the database in SWARM_DATABASE_URL ({type(e).__name__}); correct it, "
                           "or unset it to let the app run its own database") from None


def start(home: Path, port: int | None = None, say: Callable[[str], object] = lambda _: None) -> tuple[Install, bool]:
    """Start this home's app, or find it running. Returns the install and whether it was started now.
    If this is interrupted, swarmd goes on starting; the next call waits for it."""
    home = Path(home).absolute()
    with _locked(home):
        inst = install.read(home)
        url = os.environ.get("SWARM_DATABASE_URL", "")
        if url:
            _check_database(inst, url)
        if inst and running(home):
            if outdated(home):
                raise ServiceError(f"the app was upgraded while it was running: {RESTART}")
            if port not in (None, inst.api_port):
                raise ServiceError(f"already running on port {inst.api_port}; stop it first to change the port")
            if not _ready(inst):
                if _taken(inst.api_port):       # swarmd opens its port last, so it is not just starting
                    raise ServiceError(f"swarmd is running but does not work on port {inst.api_port}; see "
                                       f"{log_path(home)}, then {RESTART}")
                say("swarmd is still starting")
                _wait_up(inst)
            return inst, False
        want = port or (inst.api_port if inst else 8700)
        if _taken(want):
            raise ServiceError(f"port {want} is used by another program; choose another with --port")
        client = docker_client()
        inst = install.save(replace(inst, api_port=want)) if inst else install.create(home, want, url)
        if not inst.external_url:
            say("Starting the database")
            inst = ensure_postgres(client, inst)
        install_tasks(home)
        say("Starting swarmd (the first start builds its Docker images, which takes several minutes)")
        _spawn(inst)
        _wait_up(inst)
        return inst, True


def _spawn(inst: Install) -> None:
    log = log_path(inst.home)
    log.parent.mkdir(exist_ok=True)
    with open(inst.home / PROCESS_FILE, "a", encoding="utf-8") as f:
        if not _flock(f, fcntl.LOCK_EX, wait_s=2):      # `_record` holds it for an instant
            raise ServiceError("a swarmd of this home is running that `pebble-swarm` has no record of; "
                               "end the process `swarm.daemon` and try again")
        f.truncate(0)
        if log.exists():
            log.replace(log.with_name("swarmd.log.1"))
        code = resources.code_digest()
        with open(log, "wb") as out:
            proc = subprocess.Popen(SWARMD, cwd=inst.home, env=swarmd_env(inst), stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True, pass_fds=[f.fileno()])
        try:
            json.dump({"pid": proc.pid, "code": code}, f)
            f.flush()
        except BaseException:       # without the record nothing could stop it later
            proc.kill()
            proc.wait()
            raise


def _ready(inst: Install) -> bool:
    """Whether this home's swarmd answers on its port. Its token tells it from any other program there."""
    from swarm.api import read_api_token

    token = read_api_token(inst.home)
    try:
        r = httpx.get(f"http://127.0.0.1:{inst.api_port}/sources", timeout=5, trust_env=False,
                      headers={"Authorization": f"Bearer {token}"})
        return r.status_code == 200 and "sources" in r.json()
    except (httpx.HTTPError, ValueError):
        return False


def _wait_up(inst: Install) -> None:
    log = log_path(inst.home)
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        if running(inst.home) is None:
            end = log.read_text(errors="replace")[-2000:].strip()
            raise ServiceError(f"swarmd stopped while starting. The end of {log}:\n{end}")
        if _ready(inst):
            return
        time.sleep(0.3)
    raise ServiceError(f"swarmd is still not ready; see {log}")


def stop(home: Path) -> bool:
    """Stop this home's swarmd and database. False if swarmd was not running. Data is kept."""
    home = Path(home).absolute()
    inst = install.read(home)
    if inst is None:
        return False
    with _locked(home):
        pid = running(home)
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + STOP_S
            while running(home) is not None:
                if time.monotonic() > deadline:
                    raise ServiceError(f"swarmd (process {pid}) has not stopped yet; see {log_path(home)}")
                time.sleep(0.2)
        try:
            client = docker_client()
        except DockerDown:
            return pid is not None
        _remove_leftovers(client, inst)
        if not inst.external_url:
            stop_postgres(client, inst)
        return pid is not None


def _remove_leftovers(client, inst: Install) -> None:
    """The gateway and agents of a swarmd that was killed, or stopped before it was ready."""
    from docker.errors import NotFound

    from swarm.daemon import INSTANCE_LABEL

    with docker_errors("remove the app's containers"):
        for c in client.containers.list(all=True, ignore_removed=True,
                                        filters={"label": ["swarm=1", f"{INSTANCE_LABEL}={inst.id}"]}):
            with contextlib.suppress(NotFound):
                c.remove(force=True)
