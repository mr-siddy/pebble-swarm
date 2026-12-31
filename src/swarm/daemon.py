"""swarmd: the local daemon (spec §3, §7.3/§7.4, §9.4). `main()` composes the startup steps:

1. settings; database connection; schema applied            (open_database)
2. the default rate card seeded if its version is missing    (seed_rates)
3. the Runner constructed (it takes the per-database swarmd lock: a second swarmd exits with
   code 3, "another swarmd is running", before touching any container) and recover() run
4. this instance's stale containers swept                     (sweep)
5. the internal network `swarm-internal`                     (network.ensure_internal_network)
6. the agent image built if missing                          (ensure_agent_image)
7. the gateway container started and attached as `gateway`, and its connection to the database
   checked from inside it                                    (start_gateway); on Linux, the relay
   that lets it reach models on this computer's loopback     (start_relay)
8. the API token at <home>/api-token (created on first start) and the API on 127.0.0.1:8700;
   runner.run_forever in a thread until SIGINT/SIGTERM       (Daemon)
9. shutdown, in this order: the API stops accepting requests; the runner's stop event is set;
   this instance's agent and grader containers are removed (their attempts are fenced by
   recover() on the next start anyway); runner.close() (executors shut down without waiting
   for sessions); the relay stops; the gateway container is removed; the process exits without joining
   leftover session threads (os._exit after logs are flushed).

Instances. An instance id is the one in the home's install.json, or else a short hash of (realpath of
SWARM_HOME, database URL without its password). Every container swarmd starts (gateway, agent, grader) carries `swarm=1` and
`swarm.instance=<id>` (DockerSandbox(labels=...) for agent and grader containers), and the
startup sweep and shutdown remove only containers with this instance's label. SWARM_SWEEP_LABELS
(tests) are added to the labels swarmd puts on its containers and to the filter. Containers of another swarmd on the same
Docker host, with another home or database, are never touched: if one has the gateway's name, swarmd
does not start. A gateway without an instance label (an older version's) is replaced.

Secrets. Provider API keys (ANTHROPIC_API_KEY, OPENAI_API_KEY), keys of connected endpoints (read
at start from the variables their sources name) and owner-subscription tokens
(SWARM_OWNER_TOKEN_CLAUDE, SWARM_OWNER_TOKEN_CODEX) are read from swarmd's own environment
only. They are never logged, never written to disk and never put in container labels or
commands. API keys DO live in the gateway container's environment: anyone who can run
`docker inspect swarm-gateway` on this machine (i.e. anyone with Docker access, which is
root-equivalent anyway) can read them. That is the accepted trade-off for a local,
single-owner setup (the same user can read swarmd's environment too). Agent containers never
see an API key (they get a lease token). A supplier without a key: api-mode jobs for it are
refused at submit.

The API token (<home>/api-token, 0600) guards the local API against other local users and
browsers (see swarm.api); the CLI reads it from $SWARM_HOME.

Shutdown. The gateway container is removed on a clean shutdown, so keys live in a container
only while swarmd runs; it is recreated on start (the sweep removes a leftover after a crash).
After SIGKILL, agent containers still running are left to the next start: Runner.recover()
fences their attempts and removes them, and the sweep removes anything else of this instance
(spec §9.4).

Environment knobs (mainly for tests and the crash matrix): SWARM_API_PORT, SWARM_GATEWAY_CONTAINER,
SWARM_GATEWAY_IMAGE, SWARM_INTERNAL_NETWORK, SWARM_GATEWAY_NETWORKS (extra networks to attach the
gateway to, comma-separated), SWARM_GATEWAY_DATABASE_URL (default: SWARM_DATABASE_URL with a
loopback host replaced by host.docker.internal; on Linux a container cannot reach a port published
on the host's loopback, so the database of docker-compose.yml needs both settings, see
check_gateway_database), SWARM_UPSTREAM_ANTHROPIC / SWARM_UPSTREAM_OPENAI
(passed through to the gateway), SWARM_SWEEP_LABELS (extra label filter "k=v,k2=v2", added to
the instance filter), SWARM_AGENT_IMAGE, SWARM_TASK_BASE_IMAGE, SWARM_RATE_FILE, SWARM_RUNNER_POLL_S
(runner idle poll, default 15 s), SWARM_MAX_PARALLEL_SESSIONS (the most agent sessions at once
across all jobs; by default the computer's free memory and processors decide, swarm.capacity), SWARM_AGENTS_SLICE
(Linux with systemd: a slice, like agents.slice, for the containers of agents and checks. It has to exist before
swarmd starts. Its MemoryMax then counts instead of the computer's memory), SWARM_STALE_AFTER_S (age at which an unsettled gateway
reservation is charged at worst case, default 660 s; test-only: lower it only when no live request
can be that old). API bounds and task roots: SWARM_MAX_CAP_USD, SWARM_MAX_TTL,
SWARM_MAX_SESSION_TIMEOUT, SWARM_MAX_SESSIONS, SWARM_MAX_TURNS, SWARM_TASK_ROOTS (swarm.api). Several people (swarm.people): SWARM_PEOPLE (the folder with
one folder for each; without it there is only the one who runs swarmd), SWARM_MAX_PER_PERSON (agents of one person at once).

Exit codes: 0 clean shutdown; 1 error (or the runner crashed); 3 another swarmd holds the lock.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from swarm import capacity, db, peek, relay, resources, sources
from swarm.agents import AGENT_IMAGE
from swarm.api import (DEFAULT_API_PORT, KEY_ENV, OWNER_TOKEN_ENV, ApiConfig, create_app, limits_from_env, people_from_env,
                       load_or_create_api_token, task_roots_from_env)
from swarm.capacity import Capacity
from swarm.config import Settings, instance_id, load_settings
from swarm.gateway import DEFAULT_PORT as GATEWAY_PORT
from swarm.gateway import GATEWAY_IMAGE, build_image
from swarm.network import INTERNAL_NETWORK, attach, ensure_internal_network, ensure_people_network
from swarm.rates import RateFile, load_rate_file, seed_if_missing

log = logging.getLogger("swarm.daemon")

API_HOST = "127.0.0.1"          # local only, never configurable
API_PORT = DEFAULT_API_PORT
GATEWAY_CONTAINER = "swarm-gateway"
GATEWAY_ALIAS = "gateway"
GATEWAY_URL = f"http://{GATEWAY_ALIAS}:{GATEWAY_PORT}"
TASK_BASE_IMAGE = "swarm-task-python:3"
LABELS = {"swarm": "1"}
INSTANCE_LABEL = "swarm.instance"
LOOPBACK = {"localhost", "127.0.0.1", "::1", ""}
RUNNER_JOIN_S = 10.0              # sessions' containers are gone by then; the thread is a daemon
GRACEFUL_HTTP_S = 5               # in-flight API requests at shutdown
REACH_S = 10.0                    # the relay listens within a second or two of a source being connected
EXIT_ERROR = 1
EXIT_ALREADY_RUNNING = 3
ALREADY_RUNNING = "another swarmd is running"   # the Runner's RuntimeError message


def is_already_running(exc: BaseException) -> bool:
    return isinstance(exc, RuntimeError) and ALREADY_RUNNING in str(exc)


# ---------------------------------------------------------------- configuration

@dataclass(frozen=True)
class Secrets:
    """Keys and tokens from the environment. repr shows which exist, never their values."""
    api_keys: dict[str, str] = field(default_factory=dict, repr=False)       # supplier -> key
    owner_tokens: dict[str, str] = field(default_factory=dict, repr=False)   # agent -> token
    endpoint_keys: dict[str, str] = field(default_factory=dict, repr=False)  # variable name -> key

    def __repr__(self) -> str:
        return (f"Secrets(api_keys={sorted(self.api_keys)}, owner_tokens={sorted(self.owner_tokens)}, "
                f"endpoint_keys={sorted(self.endpoint_keys)})")


def read_secrets(env=None) -> Secrets:
    env = os.environ if env is None else env
    return Secrets(
        api_keys={s: env[var] for s, var in KEY_ENV.items() if env.get(var)},
        owner_tokens={a: env[var] for a, var in OWNER_TOKEN_ENV.items() if env.get(var)},
    )


def with_endpoint_keys(conn: psycopg.Connection, secrets: Secrets, env=None) -> Secrets:
    """Add the keys of connected endpoints, from the environment variables their sources name."""
    env = os.environ if env is None else env
    names = {s.key_env for s in sources.list_all(conn) if s.key_env}
    return replace(secrets, endpoint_keys={n: env[n] for n in sorted(names) if env.get(n)})


@dataclass(frozen=True)
class DaemonOptions:
    api_port: int = API_PORT
    gateway_container: str = GATEWAY_CONTAINER
    gateway_image: str = GATEWAY_IMAGE
    internal_network: str = INTERNAL_NETWORK
    gateway_networks: tuple[str, ...] = ()
    gateway_database_url: str | None = None
    upstreams: dict[str, str] = field(default_factory=dict)
    sweep_labels: dict[str, str] = field(default_factory=dict)
    agent_image: str = AGENT_IMAGE
    task_base_image: str = TASK_BASE_IMAGE
    extra_gateway_labels: dict[str, str] = field(default_factory=dict)
    runner_poll_s: float | None = None          # None: the RunnerConfig default
    stale_after_s: int | None = None            # None: the RunnerConfig default
    max_parallel_sessions: int | None = None    # None: as many as the computer has room for
    agents_slice: str | None = None             # None: Docker's own place
    people: Path | None = None                  # None: nobody but the one who runs swarmd
    max_per_person: int | None = None


def _labels(text: str) -> dict[str, str]:
    out = {}
    for item in filter(None, (x.strip() for x in text.split(","))):
        k, _, v = item.partition("=")
        out[k] = v
    return out


def _slice(name: str) -> str | None:
    """A slice at the top: with a dash in its name systemd would put it into another one, where we do not look."""
    if name and not re.fullmatch(r"[a-z0-9_]+\.slice", name):
        raise ValueError(f"SWARM_AGENTS_SLICE must be a name like agents.slice, without a dash, not {name!r}")
    return name or None


def options_from_env(env=None) -> DaemonOptions:
    env = os.environ if env is None else env
    return DaemonOptions(
        api_port=int(env.get("SWARM_API_PORT", API_PORT)),
        gateway_container=env.get("SWARM_GATEWAY_CONTAINER", GATEWAY_CONTAINER),
        gateway_image=env.get("SWARM_GATEWAY_IMAGE", GATEWAY_IMAGE),
        internal_network=env.get("SWARM_INTERNAL_NETWORK", INTERNAL_NETWORK),
        gateway_networks=tuple(filter(None, (x.strip() for x in env.get("SWARM_GATEWAY_NETWORKS", "").split(",")))),
        gateway_database_url=env.get("SWARM_GATEWAY_DATABASE_URL") or None,
        upstreams={s: env[v] for s, v in (("anthropic", "SWARM_UPSTREAM_ANTHROPIC"),
                                          ("openai", "SWARM_UPSTREAM_OPENAI")) if env.get(v)},
        sweep_labels=_labels(env.get("SWARM_SWEEP_LABELS", "")),
        agent_image=env.get("SWARM_AGENT_IMAGE", AGENT_IMAGE),
        task_base_image=env.get("SWARM_TASK_BASE_IMAGE", TASK_BASE_IMAGE),
        runner_poll_s=float(env["SWARM_RUNNER_POLL_S"]) if env.get("SWARM_RUNNER_POLL_S") else None,
        stale_after_s=int(env["SWARM_STALE_AFTER_S"]) if env.get("SWARM_STALE_AFTER_S") else None,
        max_parallel_sessions=(max(1, int(env["SWARM_MAX_PARALLEL_SESSIONS"]))
                               if env.get("SWARM_MAX_PARALLEL_SESSIONS") else None),
        agents_slice=_slice(env.get("SWARM_AGENTS_SLICE", "")),
        people=people_from_env(env),
        max_per_person=max(1, int(env["SWARM_MAX_PER_PERSON"])) if env.get("SWARM_MAX_PER_PERSON") else None,
    )


def gateway_database_url(url: str) -> str:
    """The database URL as seen from inside a container: a loopback host becomes
    host.docker.internal (the gateway runs with extra_hosts host.docker.internal:host-gateway)."""
    if conninfo_to_dict(url).get("host", "") in LOOPBACK:
        return make_conninfo(url, host="host.docker.internal")
    return url


# ---------------------------------------------------------------- startup steps

def open_database(settings: Settings) -> psycopg.Connection:
    conn = db.connect(settings.database_url)
    db.apply_schema(conn)
    return conn


def seed_rates(conn: psycopg.Connection, rate_file: Path | None = None) -> RateFile:
    rf = load_rate_file(rate_file)
    n = seed_if_missing(conn, rf)
    if n:
        log.warning("swarmd: seeded %d rates as version %s from %s; prices change, "
                    "check them against the providers' pricing pages", n, rf.version, rf.path)
    return rf


def sweep(sandbox, labels: dict[str, str] | None = None) -> int:
    """Remove stale containers labelled swarm=1 and `labels` (swarmd passes its instance label)."""
    n = sandbox.sweep(labels or None)
    if n:
        log.info("swarmd: removed %d stale swarm container(s)", n)
    return n


def remove_instance_containers(client, labels: dict[str, str], keep: str | None = None) -> int:
    """Remove every container labelled swarm=1 and `labels`, except the one named `keep`."""
    from docker.errors import APIError, NotFound

    filters = [f"{k}={v}" for k, v in {**LABELS, **labels}.items()]
    n = 0
    for c in client.containers.list(all=True, filters={"label": filters}):
        if keep is not None and c.name == keep:
            continue
        try:
            c.remove(force=True)
            n += 1
        except (NotFound, APIError):
            log.warning("swarmd: could not remove container %s", c.name, exc_info=True)
    return n


def _image_exists(client, image: str) -> bool:
    from docker.errors import ImageNotFound

    try:
        client.images.get(image)
        return True
    except ImageNotFound:
        return False


def ensure_agent_image(client, image: str = AGENT_IMAGE, base: str = TASK_BASE_IMAGE) -> bool:
    """Build `image` from images/agent (FROM `base`) if it is missing; builds `base` from
    images/task-python first if that is missing too. Returns True if anything was built."""
    built = False
    if not _image_exists(client, base):
        log.info("swarmd: building task image %s", base)
        client.images.build(path=str(resources.path("images", "task-python")), tag=base, rm=True)
        built = True
    if not _image_exists(client, image):
        log.info("swarmd: building agent image %s (first run; downloads the agent CLIs)", image)
        client.images.build(path=str(resources.path("images", "agent")), tag=image, rm=True,
                            buildargs={"BASE_IMAGE": base})
        built = True
    return built


def _own_gateway(client, name: str, instance: str | None):
    """The container called `name`, or None. Raises RuntimeError if it belongs to another instance."""
    from docker.errors import NotFound

    try:
        container = client.containers.get(name)
    except NotFound:
        return None
    if container.labels.get(INSTANCE_LABEL, instance) != instance:
        raise RuntimeError(f"another swarmd uses the container {name}. Stop that swarmd (if it crashed, remove the "
                           f"container with `docker rm -f {name}`), or choose another name with SWARM_GATEWAY_CONTAINER")
    return container


def start_gateway(client, *, database_url: str, secrets: Secrets, name: str = GATEWAY_CONTAINER,
                  image: str = GATEWAY_IMAGE, network: str = INTERNAL_NETWORK,
                  extra_networks: tuple[str, ...] = (), upstreams: dict[str, str] | None = None,
                  labels: dict[str, str] | None = None, build: bool = True, wait_s: float = 60.0):
    """(Re)create the gateway container: default bridge (egress to the providers), plus `network`
    with alias `gateway`. Keys go only into its environment. Waits until /healthz answers,
    then checks that it reaches its database. `labels` name our instance: another one's gateway is not
    replaced (RuntimeError)."""
    instance = (labels or {}).get(INSTANCE_LABEL)
    _own_gateway(client, name, instance)        # before the build, which can take minutes
    if build:
        build_image(client, image)
    stop_gateway(client, name, instance)
    env = {"SWARM_DATABASE_URL": database_url, "PORT": str(GATEWAY_PORT)}
    env |= {KEY_ENV[s]: key for s, key in secrets.api_keys.items()}
    if secrets.endpoint_keys:
        env["SWARM_ENDPOINT_KEYS"] = json.dumps(secrets.endpoint_keys)
    env |= {f"SWARM_UPSTREAM_{s.upper()}": url for s, url in (upstreams or {}).items()}
    container = client.containers.run(
        image, name=name, detach=True, environment=env,
        labels={**LABELS, "swarm.role": "gateway", **(labels or {})},
        extra_hosts={"host.docker.internal": "host-gateway"},
        read_only=True, cap_drop=["ALL"], security_opt=["no-new-privileges"],
    )
    attach(client, network, name, [GATEWAY_ALIAS])
    for extra in extra_networks:
        attach(client, extra, name, [GATEWAY_ALIAS])
    wait_gateway(container, wait_s)
    check_gateway_database(container)
    log.info("swarmd: gateway %s up on %s as %s; keys for %s", name, network, GATEWAY_URL,
             sorted(secrets.api_keys) or "no supplier")
    return container


_HEALTH = ("import sys, urllib.request\n"
           "try:\n"
           f"    urllib.request.urlopen('http://127.0.0.1:{GATEWAY_PORT}/healthz', timeout=2)\n"
           "except Exception:\n"
           "    sys.exit(1)\n")


def wait_gateway(container, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        container.reload()
        if container.status == "exited":
            raise RuntimeError(f"gateway container exited: {container.logs(tail=20).decode(errors='replace')}")
        if container.status == "running" and container.exec_run(["python", "-c", _HEALTH]).exit_code == 0:
            return
        if time.monotonic() > deadline:
            raise RuntimeError("gateway did not become healthy in time")
        time.sleep(0.3)


_DATABASE = ("import os, sys, psycopg\n"
             "try:\n"
             "    psycopg.connect(os.environ['SWARM_DATABASE_URL'], connect_timeout=5).close()\n"
             "except Exception:\n"
             "    sys.exit(1)\n")


def check_gateway_database(container) -> None:
    """/healthz does not use the database, so connect to it from inside the container. The error leaves
    out the driver's message: for a malformed URL it can quote part of the password."""
    if container.exec_run(["python", "-c", _DATABASE]).exit_code != 0:
        raise RuntimeError(
            f"the gateway container {container.name} cannot connect to its database. On Linux, with the database of "
            "docker-compose.yml, set SWARM_GATEWAY_NETWORKS=swarm-dev-db and "
            "SWARM_GATEWAY_DATABASE_URL=postgresql://swarm:swarm@postgres:5432/swarm. With another database, set "
            "them to a Docker network and a URL that reach it from a container")


def stop_gateway(client, name: str = GATEWAY_CONTAINER, instance: str | None = None) -> None:
    """Remove the gateway container of `instance` (RuntimeError if it is another instance's)."""
    container = _own_gateway(client, name, instance)
    if container is not None:
        container.remove(force=True)


def start_relay(client, gateway, database_url: str) -> relay.Relay | None:
    """The relay for the connected endpoints, where one is needed. swarmd goes on without it if it fails."""
    conn: psycopg.Connection | None = None

    def wanted() -> dict[int, tuple[str, ...]]:
        nonlocal conn
        if conn is None or conn.closed:     # also after the database was restarted
            conn = db.connect(database_url)
        return relay.targets(s.base_url for s in sources.list_all(conn))

    try:
        where = relay.bridge(client, gateway)
        if where is None:
            return None
        r = relay.Relay(*where, wanted)
        r.start()
        return r
    except Exception:  # noqa: BLE001 - only local models need it
        log.warning("swarmd: no relay for local models", exc_info=True)
        return None


def reach_check(client, settings: Settings, instance: str, wait_s: float = REACH_S) -> Callable[[str], str]:
    """For a model that was just connected: why containers cannot reach it and what to do, or ""."""
    from swarm import doctor, install, service

    # a home without an install has what these need too: an id and a folder
    inst = install.read(settings.home) or install.Install(settings.home, instance, 0, 0, "")

    def unreached(url: str) -> str:
        deadline = time.monotonic() + wait_s
        while not service.reaches(client, inst, url):
            if time.monotonic() > deadline:
                fix = doctor._unreached(inst, url)
                if install.read(settings.home) is None:         # swarmd run by hand
                    fix = (fix.replace(service.RESTART, "start swarmd again")
                           .replace(str(service.log_path(inst.home)), "swarmd's output"))
                return f"containers cannot reach the model at {url}, so agents cannot use it yet: {fix}"
            time.sleep(0.5)
        return ""
    return unreached


def make_runner(settings: Settings, sandbox, secrets: Secrets, *, network: str = INTERNAL_NETWORK,
                gateway_url: str = GATEWAY_URL, agent_image: str = AGENT_IMAGE,
                poll_s: float | None = None, stale_after_s: int | None = None,
                max_parallel_sessions: int | None = None, room: Capacity | None = None,
                max_per_person: int | None = None):
    """Construct the job runner. Imported here so the API and CLI
    never import the runner. poll_s / stale_after_s: None keeps the RunnerConfig defaults."""
    from swarm.grader import Grader
    from swarm.objects import ObjectStore
    from swarm.receipts import load_or_create_key
    from swarm.runner import Runner, RunnerConfig

    tuning = {k: v for k, v in (("poll_s", poll_s), ("stale_after_s", stale_after_s),
                              ("max_parallel_sessions", max_parallel_sessions), ("max_per_person", max_per_person)) if v is not None}
    config = RunnerConfig(database_url=settings.database_url, home=settings.home, gateway_url=gateway_url,
                          network=network, people_network=people_network(network), agent_image=agent_image, owner_tokens=dict(secrets.owner_tokens),
                          **tuning)
    return Runner(config, sandbox, Grader(sandbox), ObjectStore(settings.objects_dir),
                  load_or_create_key(settings.home), room=room)


def people_network(internal: str) -> str:
    return f"{internal}-people"


def project_room(settings: Settings, room: Capacity) -> Callable[[], int]:
    return lambda: capacity.project_room(room.host(), shutil.disk_usage(settings.home).free, capacity.own_memory())


def api_config(settings: Settings, rf: RateFile, secrets: Secrets, agent_image: str = AGENT_IMAGE,
               port: int = API_PORT, env=None, people: Path | None = None, **more) -> ApiConfig:
    """The API's configuration; creates <home>/api-token on first start."""
    return ApiConfig(home=settings.home, rate_version=rf.version, default_models=rf.default_models,
                     subscription_models=rf.subscription_models,
                     api_key_suppliers=frozenset(secrets.api_keys),
                     owner_token_agents=frozenset(secrets.owner_tokens), agent_image=agent_image,
                     endpoint_key_envs=frozenset(secrets.endpoint_keys),
                     instance=instance_id(settings.home, settings.database_url),
                     api_token=load_or_create_api_token(settings.home), port=port,
                     limits=limits_from_env(env), task_roots=task_roots_from_env(env), people=people, **more)


# ---------------------------------------------------------------- serving

class Daemon:
    """The API (uvicorn, 127.0.0.1) in the calling thread and runner.run_forever(stop) in a
    worker thread. uvicorn handles SIGINT/SIGTERM (main thread only). When it returns (it has
    stopped accepting requests), shutdown runs in order: `stop` set; `remove_sessions()` (this
    instance's agent/grader containers); the runner thread joined briefly; runner.close(). The
    caller then removes the gateway (Started.cleanup). A runner crash shuts the API down too."""

    def __init__(self, app, runner, port: int = API_PORT, host: str = API_HOST,
                 remove_sessions: Callable[[], object] | None = None, join_s: float = RUNNER_JOIN_S) -> None:
        import uvicorn

        self.runner = runner
        self.stop = threading.Event()
        self.server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False,
                                                    log_level="info", server_header=False,
                                                    timeout_graceful_shutdown=GRACEFUL_HTTP_S))
        self.runner_error: BaseException | None = None
        self._local = getattr(app.state, "local_models", None)
        if self._local is not None:
            self._local.stopping = lambda: self.server.should_exit
        self.remove_sessions = remove_sessions
        self.join_s = join_s
        self._thread = threading.Thread(target=self._run_runner, name="swarm-runner", daemon=True)
        self._drivers = [threading.Thread(target=d.run_forever, args=(self.stop,), name=f"swarm-{name}", daemon=True)
                         for name, d in (("experiments", getattr(app.state, "experiment_driver", None)),
                                         ("chats", getattr(app.state, "chat_driver", None))) if d]

    def _run_runner(self) -> None:
        try:
            self.runner.run_forever(self.stop)
        except BaseException as e:  # noqa: BLE001 - reported, then the daemon stops
            self.runner_error = e
            log.exception("swarmd: runner crashed; shutting down")
        finally:
            self.server.should_exit = True

    def run(self) -> None:
        self._thread.start()
        for t in self._drivers:
            t.start()
        restore = self._own_signals()
        try:
            self.server.run()
        finally:
            try:
                self._shutdown()
            finally:
                restore()

    def _own_signals(self) -> Callable[[], None]:
        """uvicorn re-raises the signal that stopped it once it has shut down; with the default
        SIGTERM handler that kills the process before the shutdown steps run. Our own handlers
        (which uvicorn restores and then triggers) only ask the server to exit."""
        import signal

        if threading.current_thread() is not threading.main_thread():
            return lambda: None

        def handler(_sig, _frame) -> None:
            self.server.should_exit = True

        previous = {sig: signal.signal(sig, handler) for sig in (signal.SIGINT, signal.SIGTERM)}

        def restore() -> None:
            for sig, h in previous.items():
                signal.signal(sig, h)
        return restore

    def _shutdown(self) -> None:
        self.stop.set()
        if self._local is not None:
            self._local.stop()
        if self.remove_sessions is not None:
            try:
                n = self.remove_sessions()
                if n:
                    log.info("swarmd: removed %s running session container(s); recover() fences them on start", n)
            except Exception:  # noqa: BLE001 - keep shutting down
                log.warning("swarmd: could not remove session containers", exc_info=True)
        self._thread.join(self.join_s)
        if self._thread.is_alive():
            log.warning("swarmd: runner did not stop within %.0fs; exiting anyway", self.join_s)
        close = getattr(self.runner, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001
                log.warning("swarmd: runner.close failed", exc_info=True)

    def shutdown(self) -> None:
        self.server.should_exit = True


# ---------------------------------------------------------------- composition

@dataclass
class Started:
    app: object
    runner: object
    client: object
    options: DaemonOptions
    rate_file: RateFile
    instance: str = ""
    relay: relay.Relay | None = None

    @property
    def instance_labels(self) -> dict[str, str]:
        return {INSTANCE_LABEL: self.instance, **self.options.sweep_labels}

    def remove_sessions(self) -> int:
        """This instance's agent and grader containers (everything but the gateway)."""
        return remove_instance_containers(self.client, self.instance_labels, keep=self.options.gateway_container)

    def cleanup(self) -> None:
        try:
            if self.relay is not None:
                self.relay.stop()
        finally:
            stop_gateway(self.client, self.options.gateway_container, self.instance)


def container_of(attempt_id: UUID) -> str:
    """The name of an agent's container. The runner is loaded late here, as in `make_runner`."""
    from swarm.runner import agent_container
    return agent_container(attempt_id)


def startup(settings: Settings, options: DaemonOptions, secrets: Secrets, *, sandbox=None,
            runner_factory: Callable | None = None) -> Started:
    """Steps 1-8 (the API not yet serving). Returns what `main` serves; call .cleanup() when done.
    Raises RuntimeError("another swarmd is running ...") from the Runner before any container
    is touched."""
    from swarm.sandbox import DockerSandbox

    conn = open_database(settings)
    try:
        rf = seed_rates(conn)
        secrets = with_endpoint_keys(conn, secrets)
    finally:
        conn.close()
    instance = instance_id(settings.home, settings.database_url)
    own = {INSTANCE_LABEL: instance, **options.sweep_labels}     # on every container we start
    sandbox = sandbox or DockerSandbox(labels=own, cgroup_parent=options.agents_slice)
    client = sandbox.client
    room = Capacity.of_docker(client, options.gateway_container, options.agents_slice and capacity.CGROUPS / options.agents_slice)
    # The runner first: it takes the swarmd lock, so a second swarmd on this database stops
    # here, before its sweep or gateway could touch the first one's containers.
    runner = (runner_factory or make_runner)(settings, sandbox, secrets, network=options.internal_network,
                                             gateway_url=GATEWAY_URL, agent_image=options.agent_image,
                                             poll_s=options.runner_poll_s, stale_after_s=options.stale_after_s,
                                             max_parallel_sessions=options.max_parallel_sessions, room=room,
                                             **({"max_per_person": options.max_per_person} if options.max_per_person else {}))
    gateway_started = False
    try:
        runner.recover()
        sweep(sandbox, own)
        ensure_internal_network(client, options.internal_network)
        if options.people:
            ensure_people_network(client, people_network(options.internal_network))
        ensure_agent_image(client, options.agent_image, options.task_base_image)
        gateway_started = True
        gateway = start_gateway(
            client, database_url=options.gateway_database_url or gateway_database_url(settings.database_url),
            secrets=secrets, name=options.gateway_container, image=options.gateway_image,
            network=options.internal_network, extra_networks=options.gateway_networks,
            upstreams=options.upstreams, labels={**own, **options.extra_gateway_labels})
        app = create_app(settings, config=api_config(settings, rf, secrets, options.agent_image, options.api_port, people=options.people,
                                                              people_network=people_network(options.internal_network), agents_slice=options.agents_slice),
                         unreached=reach_check(client, settings, instance), project_room=project_room(settings, room),
                         look=peek.looker(client, container_of))
    except BaseException:
        if gateway_started:
            try:
                stop_gateway(client, options.gateway_container, instance)
            except Exception as e:  # noqa: BLE001 - the first error is the one to report
                log.warning("swarmd: did not remove the gateway: %s", e)
        close = getattr(runner, "close", None)
        if close is not None:
            close()
        raise
    return Started(app, runner, client, options, rf, instance, start_relay(client, gateway, settings.database_url))


def run_daemon(settings: Settings, options: DaemonOptions, secrets: Secrets, *,
               startup_fn: Callable[..., Started] | None = None) -> int:
    """Start, serve until SIGINT/SIGTERM, shut down. Returns the process exit code."""
    try:
        started = (startup_fn or startup)(settings, options, secrets)
    except RuntimeError as e:
        if is_already_running(e):
            log.error("swarmd: %s (same database %s); not starting. Stop the other swarmd first.",
                      e, _redacted(settings.database_url))
            return EXIT_ALREADY_RUNNING
        raise
    try:
        log.info("swarmd: instance %s; API on http://%s:%d", started.instance, API_HOST, options.api_port)
        d = Daemon(started.app, started.runner, port=options.api_port, remove_sessions=started.remove_sessions)
        d.run()
        return EXIT_ERROR if d.runner_error is not None else 0
    finally:
        started.cleanup()
        log.info("swarmd: stopped")


def _redacted(url: str) -> str:
    info = conninfo_to_dict(url)
    info.pop("password", None)
    return make_conninfo("", **info)


def main() -> None:
    """A home made by `pebble-swarm start` brings its own settings, also when swarmd is run by hand."""
    from swarm import install, service

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore", "docker", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        settings = load_settings()
        if inst := install.read(settings.home):
            os.environ.update(service.swarmd_env(inst))
            settings = load_settings()
    except install.InstallError as e:
        raise SystemExit(f"swarmd: {e}") from None
    options = options_from_env()
    secrets = read_secrets()
    log.info("swarmd: home %s; api keys for %s; owner tokens for %s", settings.home,
             sorted(secrets.api_keys) or "none", sorted(secrets.owner_tokens) or "none")
    try:
        code = run_daemon(settings, options, secrets)
    except BaseException:  # noqa: BLE001 - reported; exit non-zero
        log.exception("swarmd: failed")
        code = EXIT_ERROR
    # Hard exit: a session thread still blocked in a Docker call must not keep the process
    # alive (the interpreter would join the executor's threads at exit).
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    main()
