"""`pebble-swarm doctor`: what works, what does not, and one fix for each failure. Changes nothing."""
from __future__ import annotations

import contextlib
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
import psycopg

from swarm import install, ollama, relay, resources, service, sources
from swarm.config import APP
from swarm.install import Install

MIN_DOCKER_MEMORY = 6 * 2**30        # one agent container may use 4 GiB, beside the database and gateway
START = f"run `{APP} start`"


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


def run(home: Path) -> list[Check]:
    home = Path(home)
    old = service.outdated(home)
    app, connected = _app(home, old)
    return [*_docker(images=not old), *app, *_ollama(connected)]    # a restart builds the images of the new version


def _docker(images: bool) -> list[Check]:
    try:
        client = service.docker_client()
    except service.ServiceError as e:
        return [Check("Docker", False, "not reachable", str(e))]
    try:
        with service.docker_errors("get an answer from Docker"):
            return _docker_state(client, images)
    except service.ServiceError as e:
        return [Check("Docker", False, str(e), "restart Docker and try again")]


def _docker_state(client, images: bool) -> list[Check]:
    from docker.errors import ImageNotFound

    memory = client.info().get("MemTotal", 0)
    # Docker Desktop reports a little less than the amount chosen in its settings
    out = [Check("Docker", True, "running"),
           Check("Docker memory", memory >= MIN_DOCKER_MEMORY * 0.93, f"{memory / 2**30:.1f} GiB",
                 "give Docker at least 6 GiB (Docker Desktop: Settings, Resources)")]
    if not images:
        return out
    tag = resources.image_tag("pebble-swarm-agent", "images/agent", "images/task-python")
    try:
        client.images.get(tag)
        out.append(Check("Images", True, "built"))
    except ImageNotFound:
        out.append(Check("Images", False, "not built yet", f"{START}; the first start builds them"))
    return out


def _sources(inst: Install) -> list[dict] | None:
    """The connected sources, or None if swarmd does not answer properly."""
    from swarm.api import read_api_token

    token = read_api_token(inst.home)
    try:
        r = httpx.get(f"http://127.0.0.1:{inst.api_port}/sources", timeout=5, trust_env=False,
                      headers={"Authorization": f"Bearer {token}"} if token else {})
        return r.json()["sources"] if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError, KeyError):
        return None


def _database(inst: Install) -> Check:
    try:
        psycopg.connect(inst.database_url, connect_timeout=5).close()
        return Check("Database", True, "answers")
    except psycopg.Error:       # its text is not shown: it may quote the URL, which may hold a password
        return Check("Database", False, "does not answer", "start your own database, the one SWARM_DATABASE_URL named "
                     "at the first start" if inst.external_url else service.RESTART)


def _from_container(inst: Install, rows: list[dict]) -> list[Check]:
    """Whether a container reaches each model server on this computer: agents' requests come from one."""
    local = [s for s in rows if s.get("base_url") and relay.targets([s["base_url"]])]
    if not local:
        return []
    try:
        client = service.docker_client()
    except service.ServiceError:        # the check of Docker says so
        return []
    out = []
    for s in local:
        name, url = f"Source {s['name']} from a container", s["base_url"]
        try:
            ok = service.reaches(client, inst, url)
        except service.ServiceError as e:
            out.append(Check(name, False, str(e), service.RESTART))
            continue
        out.append(Check(name, True, "reached") if ok else
                   Check(name, False, f"containers cannot reach {url}", _unreached(inst, url)))
    return out


def _unreached(inst: Install, url: str) -> str:
    (port, hosts), = relay.targets([url]).items()
    if not any(_accepts(h, port) for h in hosts):
        return (f"nothing answers there on this computer either: start the model server (Ollama: "
                f"`ollama serve`) on {url}")
    if sys.platform == "linux":
        return (f"the server runs, so a firewall probably blocks containers; with ufw: `sudo ufw allow in on "
                f"docker0 to any port {port} proto tcp`. If that does not help, see the lines with `relay` in "
                f"{service.log_path(inst.home)}")
    return f"the server runs, so restart Docker, then {service.RESTART}"


def _accepts(host: str, port: int) -> bool:
    with contextlib.suppress(OSError):
        socket.create_connection((host, port), timeout=2).close()
        return True
    return False


def _ollama(connected: list[dict]) -> list[Check]:
    """Ollama itself. Nobody has to have it, so while no source needs it, its absence is no failure."""
    needed: list[dict] = []
    try:
        here = sources.container_url(f"{ollama.url()}/v1")          # one spelling for localhost and 127.0.0.1
        needed = [s for s in connected if s.get("base_url") and sources.container_url(s["base_url"]) == here]
        version = ".".join(map(str, ollama.version()))
        gone = [s for s in needed if not ollama.exists(s["model"])]
    except ollama.OllamaError as e:
        what = {ollama.NotRunning: "not running", ollama.TooOld: "too old"}.get(type(e), "not usable")
        if needed:
            return [Check("Ollama", False, what, str(e))]
        return [Check("Ollama", True, f"{what}; only needed for a free local model")]
    return [Check("Ollama", True, f"{version} is running"),
            *(Check(f"Model of {s['name']}", False, f"Ollama does not have {s['model']} any more",
                    f"run `{APP} disconnect {s['name']}`, then `{APP} setup` or `{APP} connect ollama --model TAG`")
              for s in gone)]


def _app(home: Path, old: bool) -> tuple[list[Check], list[dict]]:
    """The checks, and the connected sources as far as they are known."""
    from swarm.api import KEY_ENV
    from swarm.rates import SUPPLIERS

    try:
        inst = install.read(home)
    except install.InstallError as e:
        return [Check("App", False, "damaged settings", str(e))], []
    if inst is None or service.running(home) is None:
        return [Check("App", False, "not running", START)], []
    database = _database(inst)
    if old:
        return [Check("App", False, "upgraded while it was running", service.RESTART), database], []
    rows = _sources(inst)
    if rows is None:
        return [Check("App", False, f"running, but does not answer properly on port {inst.api_port}",
                      "if you have just started it, wait: the first start takes several minutes. Otherwise see "
                      f"{service.log_path(home)}, then {service.RESTART}"), database], []
    out = [Check("App", True, f"running on port {inst.api_port}"), database]
    if not rows:
        out.append(Check("Sources", False, "no model or subscription is connected",
                         f"run `{APP} setup` for a free local model, or see `{APP} connect --help`"))
    for s in rows:
        name = f"Source {s['name']}"
        if not s["key_loaded"]:
            var = s["key_env"] or KEY_ENV[SUPPLIERS[s["agent"]]]      # only an endpoint names its own variable
            out.append(Check(name, False, "its API key is missing",
                             f"set {var} in this terminal, then {service.RESTART}"))
        elif s["blocked_until"]:
            out.append(Check(name, False, f"paused by a limit or an expired login until {s['blocked_until']}",
                             "wait, or connect it again if its login expired"))
        else:
            out.append(Check(name, True, "ready"))
    return out + _from_container(inst, rows), rows
