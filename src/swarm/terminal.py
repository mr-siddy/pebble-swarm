"""A terminal for one of several people (swarm.people): a shell in their own folder, or the sign-in of a CLI.

swarmd starts none itself. It says how (`Terminal`), and the program that serves the people runs that attached to the person's
screen. So whatever such a program shows, what a terminal may do is decided here: no root, no Docker, nothing of the computer but
the one folder and the person's own login, limits for memory, processors and processes, a place among the agents' containers
(SWARM_AGENTS_SLICE), and a network without a way to anybody else's container.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from swarm import logins
from swarm.agents import AGENTS, HOME, LOGIN_DIR
from swarm.people import valid
from swarm.sandbox import NOFILE_LIMIT, OOM_SCORE

SHELL = "shell"
MEMORY, CPUS, PROCESSES, LARGEST_FILE, TMP = "1g", "1", 256, 5 * 10**9, "256m"
# Files stay readable for the folder's group: that is whoever runs swarmd, and the program that shows them.
# A sign-in to codex in there would lie in the folder as a plain file, so its place goes with the terminal; there is `sign_in` for that.
_CODEX = "/tmp/codex"
_SHELL = f"umask 002; mkdir -p -m 700 {_CODEX}; cd {HOME} && exec bash"


@dataclass(frozen=True)
class Terminal:
    container: str                # its name: there is one of each kind for a person at a time
    prepare: list[list[str]]      # commands to run first
    run: list[str]                # attached to a terminal; it ends with the shell


def container_name(instance: str, person: str, kind: str) -> str:
    return f"swarm-terminal-{instance}-{person}-{kind}"


def _start(instance: str, person: str, kind: str, network: str, slice_: str | None) -> list[str]:
    if not valid(person) or kind not in (SHELL, *AGENTS):
        raise ValueError(f"no terminal {kind!r} for {person!r}")
    return ["docker", "run", "--rm", "--interactive", "--tty", "--init", "--name", container_name(instance, person, kind), "--hostname", "cloud",
            "--label", f"swarm.terminal={instance}", "--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--tmpfs", f"/tmp:size={TMP},mode=1777,exec", "--memory", MEMORY, "--memory-swap", MEMORY, "--cpus", CPUS, "--pids-limit", str(PROCESSES),
            "--ulimit", f"nofile={NOFILE_LIMIT}:{NOFILE_LIMIT}", "--ulimit", f"fsize={LARGEST_FILE}:{LARGEST_FILE}", "--oom-score-adj", str(OOM_SCORE),
            "--network", network, *(["--cgroup-parent", slice_] if slice_ else []), "--env", "TERM=xterm-256color", "--env", f"HOME={HOME}"]


def shell(instance: str, person: str, folder: Path, image: str, network: str, claude_login: str, slice_: str | None = None) -> Terminal:
    """`folder` is the person's home. `claude_login`: the volume for this person's login, so `claude` works there and keeps
    its login where it belongs, not among the files."""
    if any(c in str(folder) for c in ",:"):                  # Docker would read them as something else
        raise ValueError(f"a folder with , or : in its name cannot be a home: {folder}")
    run = _start(instance, person, SHELL, network, slice_) + ["--volume", f"{folder}:{HOME}", "--volume", f"{claude_login}:{LOGIN_DIR}",
                                                              "--env", f"CLAUDE_SECURESTORAGE_CONFIG_DIR={LOGIN_DIR}", "--env", f"CODEX_HOME={_CODEX}"]
    # the folder's group stays, and new files get it. The person is in it, too: so both can change what the other one made
    group = folder.stat().st_gid
    if group:
        run += ["--group-add", str(group)]
    own = ["docker", "run", "--rm", "--network", "none", "--user", "0", "--volume", f"{folder}:{HOME}", "--entrypoint", "sh", image, "-c",
           f"chown 1000:{group} {HOME} && chmod 2770 {HOME}"]
    return Terminal(container_name(instance, person, SHELL), [logins.prepare_argv(claude_login, image), own], [*run, "--entrypoint", "sh", image, "-c", _SHELL])


def sign_in(instance: str, person: str, agent: str, volume: str, image: str, network: str, slice_: str | None = None) -> Terminal:
    """The unmodified CLI's own sign-in. What it stores goes into the volume, which nothing of ours reads."""
    run = _start(instance, person, agent, network, slice_) + ["--tmpfs", f"{HOME}:size=64m,uid=1000,gid=1000,mode=700", "--volume", f"{volume}:{LOGIN_DIR}"]
    for k, v in logins.ENV.items():
        run += ["--env", f"{k}={v}"]
    return Terminal(container_name(instance, person, agent), [logins.prepare_argv(volume, image)], [*run, "--entrypoint", "sh", image, "-c", logins.LOGIN[agent]])
