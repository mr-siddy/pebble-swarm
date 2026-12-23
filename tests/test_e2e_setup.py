"""The real `pebble-swarm setup` in a home of its own: its Postgres, swarmd, gateway, the real Codex in the agent
container and the real grader. Only Ollama is a fake, on this machine's loopback, which containers reach
through host.docker.internal (Docker Desktop; native Linux needs swarmd's relay)."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from swarm import install
from tests.fakeollama import FakeOllama, serve
from tests.swarmd_stack import PREFIX, scrubbed_env
from tests.test_service import clean_docker

pytestmark = [pytest.mark.docker, pytest.mark.slow]
TAG, MADE = "gpt-oss:20b", "pebble-gpt-oss-20b-64k"
FIX = [{"tool_calls": [{"name": "exec_command", "input": {"cmd": "sed -i 's/- 32/+ 32/' temperature.py"}}]},
       {"text": "Fixed the sign."}]
NOTHING = [{"text": "I could not find a bug."}]
# On its path, `setup` sees a computer that has room for the model, whatever this one has.
COMPUTER = """
import os, shutil
real_sysconf, real_usage = os.sysconf, shutil.disk_usage
os.sysconf = lambda name: 32 * 2**30 // real_sysconf("SC_PAGE_SIZE") if name == "SC_PHYS_PAGES" else real_sysconf(name)
shutil.disk_usage = lambda path: real_usage(path)._replace(free=100 * 10**9)
"""
SLOW = [{"tool_calls": [{"name": "exec_command", "input": {"cmd": "sleep 300", "yield_time_ms": 300_000}}]}]


@pytest.fixture
def machine(sandbox, tmp_path):
    """fake, run(*args) -> CompletedProcess, popen(*args), home, client"""
    client, home, away = sandbox.client, tmp_path / "home", tmp_path / "away"
    away.mkdir()
    (tmp_path / "computer").mkdir()
    (tmp_path / "computer" / "sitecustomize.py").write_text(COMPUTER)
    install.create(home, install.free_port())       # so as not to take port 8700
    exe = str(Path(sys.executable).with_name("pebble-swarm"))
    agent = f"{PREFIX}-agent:setup"
    fake = FakeOllama(pullable={TAG: 13_793_441_566})
    with serve(fake) as url:
        env = {**scrubbed_env(), "SWARM_HOME": str(home), "SWARM_OLLAMA_URL": url, "SWARM_RUNNER_POLL_S": "0.5",
               "SWARM_AGENT_IMAGE": agent, "PYTHONPATH": str(tmp_path / "computer")}
        fake.popen = lambda *a: subprocess.Popen([exe, *a], cwd=away, env=env, stdin=subprocess.DEVNULL, text=True,
                                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        fake.home, fake.client = home, client

        def run(*args):
            p = fake.popen(*args)
            out, _ = p.communicate(timeout=1800)
            print(f"\n$ pebble-swarm {' '.join(args)}\n{out}[exit {p.returncode}]")
            return p.returncode, out
        fake.run = run
        try:
            yield fake
        finally:
            run("stop")
            inst = install.read(home)
            clean_docker(client, inst)
            for tag in (agent, f"pebble-swarm-gateway:{inst.id}"):
                if client.images.list(tag):
                    client.images.remove(tag)


def test_setup(machine):
    machine.script.turns = FIX
    code, out = machine.run("setup", "--yes", "--model", TAG)
    assert code == 0 and "It works: gpt-oss:20b fixed the bug" in out, _log(machine)
    assert MADE in machine.run("sources")[1]
    assert f"ollama rm {MADE} {TAG}" in machine.run("disconnect", "gpt-oss-20b")[1]

    machine.script.turns = NOTHING
    code, out = machine.run("setup", "--yes")
    assert code == 1 and "did not change the code" in out and "I could not find a bug." in out, _log(machine)
    assert "nothing connected" in machine.run("sources")[1]

    machine.script.turns = SLOW         # the terminal is closed while the model works
    p = machine.popen("setup", "--yes")
    lines = []
    for line in p.stdout:
        lines.append(line)
        if "the model is working" in line:
            break
    deadline = time.monotonic() + 60
    while not _agents(machine) and time.monotonic() < deadline:
        time.sleep(0.2)
    p.stdout.close()
    os.kill(p.pid, signal.SIGHUP)
    assert p.wait(180) != 0, "".join(lines)
    assert "nothing connected" in machine.run("sources")[1] and not _agents(machine)

    machine.script.turns = FIX          # and once more
    assert machine.run("setup", "--yes")[0] == 0, _log(machine)


def _agents(machine) -> list:       # by label too: another test run may have built the same image
    return machine.client.containers.list(filters={"ancestor": f"{PREFIX}-agent:setup",
                                                   "label": f"swarm.instance={install.read(machine.home).id}"})


def _log(machine) -> str:
    return (machine.home / "logs" / "swarmd.log").read_text()[-6000:]
