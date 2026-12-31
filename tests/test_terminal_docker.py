"""A real terminal container: what it can and what it cannot do."""
import os
import subprocess
import sys
import uuid

import docker
import pytest

from swarm import terminal
from swarm.agents import AGENT_IMAGE
from swarm.network import ensure_people_network, remove_network

pytestmark = pytest.mark.docker


@pytest.fixture
def place(tmp_path):
    client, tag = docker.from_env(), uuid.uuid4().hex[:8]
    try:
        client.images.get(AGENT_IMAGE)
    except docker.errors.ImageNotFound:
        pytest.skip(f"{AGENT_IMAGE} is not built")
    net = ensure_people_network(client, f"swarm-test-{tag}-people")
    volume = f"swarm-login-test{tag}-ann.claude"
    home = tmp_path / "home"
    home.mkdir()
    yield terminal.shell(f"test{tag}", "ann", home, AGENT_IMAGE, net, volume), home, client, volume
    remove_network(client, net)
    client.volumes.get(volume).remove(force=True)
    client.close()


def says(made: terminal.Terminal, script: str) -> str:
    """Without a screen of its own: the script comes from stdin."""
    run = [a for a in made.run if a != "--tty"]
    r = subprocess.run(run, input=script, capture_output=True, text=True, timeout=100)
    return r.stdout + r.stderr


def test_what_a_terminal_can_and_cannot(place):
    made, home, client, _ = place
    for argv in made.prepare:
        subprocess.run(argv, check=True, capture_output=True, timeout=100)
    (home / "given.txt").write_text("a\n")                    # as the program that shows the files does it
    (home / "given.txt").chmod(0o664)
    out = says(made, """
        echo b >> given.txt
        id -u; pwd; echo hello > note.txt; mkdir sub; echo more > sub/a
        touch /usr/x 2>/dev/null && echo WROTE-ROOT; ls /var/run/docker.sock 2>/dev/null && echo DOCKER
        grep CapEff /proc/self/status; echo pids $(cat /sys/fs/cgroup/pids.max) mem $(cat /sys/fs/cgroup/memory.max)
        touch /login/x && echo login; echo $CLAUDE_SECURESTORAGE_CONFIG_DIR; echo x > $CODEX_HOME/auth.json && echo codex; claude --version
    """)
    assert (home / "given.txt").read_text() == "a\nb\n"
    assert out.startswith("1000\n/home/runner\n") and "WROTE" not in out and "DOCKER" not in out, out
    assert "CapEff:\t0000000000000000" in out and f"pids {terminal.PROCESSES} mem {2**30}" in out and "login\n/login\ncodex\n" in out and "Claude Code" in out
    assert (home / "note.txt").read_text() == "hello\n" and (home / "sub/a").read_text() == "more\n"      # whoever runs swarmd can read it
    if sys.platform == "linux":                              # macOS shares folders with rights of its own
        assert (home / "note.txt").stat().st_gid == home.stat().st_gid and os.stat(home / "sub").st_mode & 0o060 == 0o060
    assert not [p for p in home.rglob("*") if "auth" in p.name]
    assert not client.containers.list(all=True, filters={"name": made.container})
