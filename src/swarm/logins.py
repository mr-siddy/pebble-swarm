"""Subscription logins: the user signs in to the unmodified CLI, which keeps its login in a Docker
volume on this machine. Nothing here (or anywhere in swarm) reads what is in the volume.

`swarm connect` runs `login_argv` attached to the user's terminal; swarmd asks the CLI itself
whether it is logged in (`logged_in`); sessions mount the volume at agents.LOGIN_DIR.
"""
from __future__ import annotations

from swarm.agents import AGENTS, CODEX_HOME, HOME, LOGIN_DIR
from swarm.people import LOCAL

_CODEX = (f"mkdir -p {CODEX_HOME} && ln -s {LOGIN_DIR}/auth.json {CODEX_HOME}/auth.json && "
          f"printf 'cli_auth_credentials_store = \"file\"\\n' > {CODEX_HOME}/config.toml && ")
# `codex login` first removes auth.json, our link, and then saves a plain file: that one goes into the volume
_KEEP = f" && {{ [ -L {CODEX_HOME}/auth.json ] || mv -f {CODEX_HOME}/auth.json {LOGIN_DIR}/auth.json; }}"
_LOGIN = {"claude": "claude auth login", "codex": _CODEX + "codex login --device-auth" + _KEEP}
_STATUS = {"claude": "claude auth status", "codex": _CODEX + "codex login status"}
_ENV = {"HOME": HOME, "CODEX_HOME": CODEX_HOME, "CLAUDE_SECURESTORAGE_CONFIG_DIR": LOGIN_DIR}


def volume_name(instance: str, agent: str, session: str = "", tenant: str = LOCAL) -> str:
    """`session` names one of several logins of the same CLI; the one called like the CLI has none. The dot after another
    person's id is in no other part, so two people never get the same name."""
    if agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r}")
    return f"swarm-login-{instance}-" + (f"{tenant}." if tenant != LOCAL else "") + agent + (f"-{session}" if session else "")


def prepare_argv(volume: str, image: str) -> list[str]:
    """Hand a new volume to uid 1000, readable by nobody else in a container."""
    return ["docker", "run", "--rm", "--network", "none", "--user", "0", "-v", f"{volume}:{LOGIN_DIR}",
            "--entrypoint", "sh", image, "-c", f"chown 1000:1000 {LOGIN_DIR} && chmod 700 {LOGIN_DIR}"]


def login_argv(agent: str, volume: str, image: str) -> list[str]:
    env = [x for k, v in _ENV.items() for x in ("-e", f"{k}={v}")]
    return ["docker", "run", "--rm", "-it", "--user", "1000", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "-v", f"{volume}:{LOGIN_DIR}", *env,
            "--entrypoint", "sh", image, "-c", _LOGIN[agent]]


def logged_in(client, agent: str, volume: str, image: str) -> bool:
    """What the CLI itself says (offline: whether a login is stored, not whether it still works)."""
    from docker.errors import ContainerError

    try:
        client.containers.run(image, ["-c", _STATUS[agent]], entrypoint="sh", remove=True, user="1000",
                              network_mode="none", cap_drop=["ALL"], security_opt=["no-new-privileges"],
                              environment=_ENV, volumes={volume: {"bind": LOGIN_DIR, "mode": "rw"}})
        return True
    except ContainerError:
        return False


def remove_argv(volume: str) -> list[str]:
    return ["docker", "volume", "rm", volume]
