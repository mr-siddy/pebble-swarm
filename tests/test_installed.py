"""The wheel, installed in an empty environment away from the checkout, runs a whole job against
the fake provider. No real provider, key or model is used.

SWARM_TEST_PACKAGE: a wheel or source archive to test, instead of a wheel built here."""
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from swarm import install
from tests.swarmd_stack import KEYS, Fake, _host_port, fix_turns, scrubbed_env, seed_task
from tests.test_service import clean_docker

pytestmark = [pytest.mark.docker, pytest.mark.slow]
ROOT = Path(__file__).resolve().parents[1]


def sh(*argv, **kw):
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=1800, **kw)
    assert r.returncode == 0, f"{argv}\n{r.stdout}\n{r.stderr}"
    return r.stdout


def test_install_start_job_stop(tmp_path, sandbox):
    client = sandbox.client
    before = {t for i in client.images.list() for t in i.tags}
    package = os.environ.get("SWARM_TEST_PACKAGE")
    if not package:
        sh("uv", "build", "--wheel", "-o", tmp_path / "wheel", ROOT)
        package, = (tmp_path / "wheel").glob("*.whl")
    sh("uv", "venv", "--python", "3.12", tmp_path / "venv")
    sh("uv", "pip", "install", "--python", tmp_path / "venv" / "bin" / "python", package)
    exe = tmp_path / "venv" / "bin" / "pebble-swarm"
    home, away = tmp_path / "home", tmp_path / "away"
    away.mkdir()
    env = {**scrubbed_env(), **KEYS, "SWARM_HOME": str(home), "SWARM_RUNNER_POLL_S": "0.5"}
    port = install.free_port()
    fake_name = f"pebble-swarm-fake-{port}"
    env["SWARM_UPSTREAM_ANTHROPIC"] = f"http://{fake_name}:9999"
    run = lambda *a: sh(exe, *a, cwd=away, env=env)   # noqa: E731
    fake = None
    try:
        assert "Started on" in run("start", "--no-open", "--port", port)
        inst = install.read(home)
        page = httpx.get(f"http://127.0.0.1:{port}/")
        assert page.status_code == 200 and "<div id=\"root\">" in page.text
        assert (home / "tasks" / "invoice-rounding" / "repo" / ".git").is_dir()
        gateway = client.containers.get(inst.name("gateway"))
        fake = client.containers.run(
            gateway.image.id, ["python", "-m", "swarm.fakeprovider", "--host", "0.0.0.0", "--port", "9999"],
            name=fake_name, network=inst.name("db"), detach=True, ports={"9999/tcp": ("127.0.0.1", None)})
        provider = Fake(f"http://127.0.0.1:{_host_port(fake, 9999)}")
        for _ in range(100):
            try:
                provider.requests()
                break
            except httpx.TransportError:
                time.sleep(0.2)
        task, path, fixed = seed_task(tmp_path)
        provider.script(turns=fix_turns(path, fixed))
        out = run("submit", task, "--agent", "claude", "--auth", "api", "--cap", "3", "--wait", "--poll", "1")
        assert "outcome  accepted (pass)" in out
        assert "Already running" in run("start", "--no-open")
        assert "stopped" in run("stop")
        assert client.containers.get(inst.name("postgres")).status == "exited"
        assert not client.containers.list(all=True, filters={"name": inst.name("gateway")})
    finally:
        subprocess.run([str(exe), "stop"], cwd=away, env=env, capture_output=True, timeout=180)
        if fake is not None:
            fake.remove(force=True)
        if inst := install.read(home):
            clean_docker(client, inst)
        for tag in {t for i in client.images.list() for t in i.tags if t.startswith("pebble-swarm-")} - before:
            client.images.remove(tag)
