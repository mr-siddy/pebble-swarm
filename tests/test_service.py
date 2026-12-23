import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import types
from dataclasses import replace
from pathlib import Path

import docker
import psycopg
import pytest
import requests
from docker.errors import NotFound

from swarm import daemon, install, resources, seedtasks, service
from swarm.config import instance_id
from tests.conftest import TEST_DATABASE_URL


def clean_docker(client, inst):
    for part in ("postgres", "gateway"):
        try:
            client.containers.get(inst.name(part)).remove(force=True)
        except NotFound:
            pass
    for net in client.networks.list(names=[inst.name("")]):
        net.remove()
    try:
        client.volumes.get(inst.name("pg")).remove()
    except NotFound:
        pass


@pytest.mark.docker
def test_postgres_is_private_and_keeps_its_data(tmp_path):
    client = service.docker_client()
    inst = install.create(tmp_path, 8700)
    try:
        service.ensure_postgres(client, inst)
        c = client.containers.get(inst.name("postgres"))
        assert c.attrs["NetworkSettings"]["Ports"]["5432/tcp"] == [
            {"HostIp": "127.0.0.1", "HostPort": str(inst.db_port)}]
        with psycopg.connect(inst.database_url) as conn:
            conn.execute("CREATE TABLE kept (x int)")
        service.stop_postgres(client, inst)
        service.ensure_postgres(client, inst)
        service.ensure_postgres(client, inst)     # already running: nothing to do
        with psycopg.connect(inst.database_url) as conn:
            assert conn.execute("SELECT count(*) FROM kept").fetchone() == (0,)
        # as the gateway reaches it: by name, over the private network
        out = client.containers.run(service.POSTGRES_IMAGE, ["pg_isready", "-h", inst.name("postgres")],
                                    network=inst.name("db"), remove=True)
        assert b"accepting connections" in out
        # `docker network prune` removes the network of a stopped app; a failed start leaves a dead container
        service.stop_postgres(client, inst)
        client.networks.get(inst.name("db")).remove()
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(("127.0.0.1", inst.db_port))
            other.listen()
            moved = service.ensure_postgres(client, inst)
        assert moved.db_port != inst.db_port and install.read(tmp_path) == moved
        inst = moved
        with psycopg.connect(inst.database_url) as conn:
            assert conn.execute("SELECT count(*) FROM kept").fetchone() == (0,)
        other_password = replace(inst, db_password="x")
        with pytest.raises(service.ServiceError, match="another password"):
            service.ensure_postgres(client, other_password)
    finally:
        clean_docker(client, inst)


def test_example_tasks_are_copied_once(tmp_path):
    service.install_tasks(tmp_path)
    names = {d.name for d in seedtasks.task_dirs(tmp_path / "tasks")}
    assert "invoice-rounding" in names
    task = tmp_path / "tasks" / "invoice-rounding"
    assert (task / "repo" / ".git").is_dir()
    (task / "prompt.md").write_text("mine")
    (task / "repo" / "note").write_text("mine")
    service.install_tasks(tmp_path)
    assert (task / "prompt.md").read_text() == "mine" and (task / "repo" / "note").exists()


def test_example_tasks_that_cannot_be_made_are_a_plain_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))      # no git
    with pytest.raises(service.ServiceError, match="git"):
        service.install_tasks(tmp_path)
    assert list((tmp_path / "tasks").iterdir()) == []


@pytest.mark.parametrize("cause, says", [("Permission denied", "not allowed"), ("No such file", "not running"),
                                         ("Read timed out.", "does not answer")])
def test_docker_out_of_reach(monkeypatch, cause, says):
    def fail():
        raise docker.errors.DockerException(f"Error while fetching server API version: {cause}")
    monkeypatch.setattr(docker, "from_env", fail)
    with pytest.raises(service.ServiceError, match=says):
        service.docker_client()


@pytest.mark.parametrize("error", [requests.exceptions.ReadTimeout("too slow"),
                                   docker.errors.DockerException("too slow"), docker.errors.APIError("too slow")])
def test_docker_failures_are_plain(tmp_path, error):
    inst = install.create(tmp_path, 8700)

    class Broken:
        def __getattr__(self, name):
            return self

        def __call__(self, *a, **k):
            raise error
    for call in (service.ensure_postgres, service.stop_postgres, service._remove_leftovers):
        with pytest.raises(service.ServiceError, match="too slow"):
            call(Broken(), inst)


def test_a_container_that_cannot_be_removed_is_reported(tmp_path):
    def remove(**_):
        raise docker.errors.APIError("in use")
    left = types.SimpleNamespace(name="gateway", remove=remove)
    client = types.SimpleNamespace(containers=types.SimpleNamespace(list=lambda **_: [left]))
    with pytest.raises(service.ServiceError, match="in use"):
        service._remove_leftovers(client, install.create(tmp_path, 8700))


def test_swarmd_env(tmp_path):
    inst = install.create(tmp_path, 8701)
    env = service.swarmd_env(inst, {"PATH": "/bin", "SWARM_GATEWAY_NETWORKS": "extra"})
    assert env["SWARM_HOME"] == str(tmp_path) and env["SWARM_API_PORT"] == "8701" and env["PATH"] == "/bin"
    assert env["SWARM_DATABASE_URL"] == inst.database_url
    assert env["SWARM_GATEWAY_DATABASE_URL"] == inst.container_database_url
    assert env["SWARM_GATEWAY_NETWORKS"] == f"extra,{inst.name('db')}"
    assert env["SWARM_GATEWAY_CONTAINER"] == inst.name("gateway")
    assert service.swarmd_env(inst, env) == env
    assert service.swarmd_env(inst, {"SWARM_DATABASE_URL": "postgresql://x/y"})["SWARM_DATABASE_URL"] == inst.database_url
    mine = install.create(tmp_path / "mine", 8701, "postgresql://mine/db")
    own = service.swarmd_env(mine, {})
    assert own["SWARM_DATABASE_URL"] == "postgresql://mine/db" and service.swarmd_env(mine, own) == own
    assert "SWARM_GATEWAY_DATABASE_URL" not in own and "SWARM_GATEWAY_NETWORKS" not in own


def test_swarmd_env_makes_paths_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    here = Path.cwd()
    env = service.swarmd_env(install.create(tmp_path / "home", 8700), {
        "SWARM_RATE_FILE": "r.toml", "SWARM_UI_DIR": "~/ui", "SWARM_TASK_ROOTS": "a:/b:"})
    assert env["SWARM_RATE_FILE"] == str(here / "r.toml") and env["SWARM_UI_DIR"] == str(Path.home() / "ui")
    assert env["SWARM_TASK_ROOTS"] == f"{here / 'a'}:/b"


FAKE_SWARMD = '''
import http.server, json, os, pathlib, signal, time
home = pathlib.Path(os.environ["SWARM_HOME"])
signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
print("up", flush=True)
while (home / "hold").exists():          # as while the images are built
    time.sleep(0.05)
(home / "api-token").write_text("token of " + str(home))
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ours = self.headers["Authorization"] == "Bearer token of " + str(home)
        self.send_response(500 if (home / "broken").exists() else 200 if ours else 401)
        self.end_headers()
        self.wfile.write(json.dumps({"sources": []}).encode())
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["SWARM_API_PORT"])), H).serve_forever()
'''


@pytest.fixture
def fake_swarmd(monkeypatch, tmp_path):
    """service.start with a small HTTP server for swarmd and no Docker."""
    script = tmp_path / "fake_swarmd.py"
    script.write_text(FAKE_SWARMD)
    monkeypatch.delenv("SWARM_DATABASE_URL", raising=False)
    monkeypatch.setattr(service, "SWARMD", [sys.executable, str(script)])
    monkeypatch.setattr(service, "docker_client", lambda: None)
    monkeypatch.setattr(service, "ensure_postgres", lambda client, inst: inst)
    for name in ("stop_postgres", "install_tasks", "_remove_leftovers"):
        monkeypatch.setattr(service, name, lambda *a: None)
    home = tmp_path / "home"
    yield home, script
    for h in (home, tmp_path / "other"):
        if service.running(h):
            service.stop(h)


def test_start_twice_and_stop(fake_swarmd):
    home, _ = fake_swarmd
    port = install.free_port()
    inst, started = service.start(home, port)
    assert started and inst.api_port == port and service.running(home)
    assert "up" in (home / "logs" / "swarmd.log").read_text()
    assert service.start(home) == (inst, False)
    with pytest.raises(service.ServiceError, match="stop it first"):
        service.start(home, install.free_port())
    assert service.stop(home) and service.running(home) is None
    assert not service.stop(home)
    assert service.start(home) == (inst, True)      # the port is remembered


def test_the_database_is_chosen_at_the_first_start(fake_swarmd, monkeypatch):
    home, _ = fake_swarmd
    managed = []
    monkeypatch.setattr(service, "ensure_postgres", lambda client, inst: managed.append(1) or inst)
    port = install.free_port()
    monkeypatch.setenv("SWARM_DATABASE_URL", "postgresql://me:secret@127.0.0.1:1/none")
    with pytest.raises(service.ServiceError, match="SWARM_DATABASE_URL") as e:
        service.start(home, port)
    assert "secret" not in str(e.value) and install.read(home) is None     # a mistake is not kept
    monkeypatch.setenv("SWARM_DATABASE_URL", TEST_DATABASE_URL)
    inst, _ = service.start(home, port)
    assert install.read(home).database_url == TEST_DATABASE_URL
    monkeypatch.setenv("SWARM_DATABASE_URL", "postgresql://me:secret@other/db")
    for _ in range(2):      # running, then stopped
        with pytest.raises(service.ServiceError, match="another database") as e:
            service.start(home)
        assert "secret" not in str(e.value)
        service.stop(home)
    monkeypatch.delenv("SWARM_DATABASE_URL")
    assert service.start(home) == (inst, True) and not managed


def test_a_managed_database_is_not_swapped_for_another(fake_swarmd, monkeypatch):
    home, _ = fake_swarmd
    inst, _ = service.start(home, install.free_port())
    monkeypatch.setenv("SWARM_DATABASE_URL", "postgresql://me:secret@other/db")
    with pytest.raises(service.ServiceError, match="another database"):
        service.start(home)
    monkeypatch.setenv("SWARM_DATABASE_URL", inst.database_url)
    assert service.start(home) == (inst, False)


def test_an_upgrade_while_running_asks_for_a_restart(fake_swarmd, monkeypatch):
    home, _ = fake_swarmd
    assert not service.outdated(home)
    inst, _ = service.start(home, install.free_port())
    assert not service.outdated(home)
    monkeypatch.setattr(resources, "code_digest", lambda: "new")
    assert service.outdated(home)
    with pytest.raises(service.ServiceError, match="pebble-swarm stop.*pebble-swarm start"):
        service.start(home)
    service.stop(home)
    assert not service.outdated(home) and service.start(home) == (inst, True)


def test_the_previous_log_is_kept(fake_swarmd):
    home, script = fake_swarmd
    port = install.free_port()
    script.write_text("raise SystemExit('first')")
    with pytest.raises(service.ServiceError):
        service.start(home, port)
    script.write_text("raise SystemExit('second')")
    with pytest.raises(service.ServiceError):
        service.start(home)
    logs = home / "logs"
    assert "first" in (logs / "swarmd.log.1").read_text() and "second" in (logs / "swarmd.log").read_text()


def test_a_taken_port_is_refused_and_left_alone(fake_swarmd):
    home, _ = fake_swarmd
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        with pytest.raises(service.ServiceError, match="--port"):
            service.start(home, other.getsockname()[1])
    assert install.read(home) is None


def test_a_crash_at_start_shows_the_log(fake_swarmd):
    home, script = fake_swarmd
    script.write_text("raise SystemExit('no such thing')")
    with pytest.raises(service.ServiceError, match="no such thing"):
        service.start(home, install.free_port())
    assert service.running(home) is None


def test_another_process_with_our_old_pid_is_not_ours(tmp_path):
    install.create(tmp_path, 8700)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "swarm.daemon"])
    try:
        (tmp_path / service.PROCESS_FILE).write_text(json.dumps({"pid": p.pid}))
        assert service.running(tmp_path) is None
    finally:
        p.kill()
        p.wait()


def test_start_again_after_an_interrupted_start_waits_until_it_is_ready(fake_swarmd, monkeypatch):
    home, _ = fake_swarmd
    home.mkdir()
    (home / "hold").touch()

    def ctrl_c(*a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(service, "_wait_up", ctrl_c)
        with pytest.raises(KeyboardInterrupt):
            service.start(home, install.free_port())
    pid = service.running(home)
    assert pid
    release = threading.Timer(0.5, (home / "hold").unlink)
    release.start()
    inst, started = service.start(home)
    assert not started and not (home / "hold").exists() and service.running(home) == pid
    assert service._ready(inst)


def test_an_interrupt_before_swarmd_is_recorded_leaves_nothing_running(fake_swarmd, monkeypatch):
    home, _ = fake_swarmd

    def ctrl_c(*a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(service.json, "dump", ctrl_c)
        m.setattr(service.install, "save", lambda inst: inst)      # it uses json.dump too
        with pytest.raises(KeyboardInterrupt):
            service.start(home, install.free_port())
    assert service.start(home, install.free_port())[1]


def test_a_running_app_that_fails_is_not_reported_as_running(fake_swarmd):
    home, _ = fake_swarmd
    service.start(home, install.free_port())
    (home / "broken").touch()
    with pytest.raises(service.ServiceError, match="does not work"):
        service.start(home)


def test_another_home_on_the_same_port_is_not_ours(fake_swarmd, tmp_path):
    """The port is free when `start` looks, and taken by another app while the images are built."""
    home, _ = fake_swarmd
    inst, _ = service.start(tmp_path / "other", install.free_port())
    mine = install.create(home, inst.api_port)
    (home / "api-token").write_text("mine")
    assert service._ready(inst) and not service._ready(mine)


def test_a_relative_home(fake_swarmd, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    service.start("home", install.free_port())      # swarmd runs in another directory than this one
    assert (tmp_path / "home" / "api-token").exists()


def test_one_start_at_a_time(fake_swarmd):
    home, _ = fake_swarmd
    with service._locked(home):
        with pytest.raises(service.ServiceError, match="still working"):
            service.start(home, install.free_port())
    assert home.stat().st_mode & 0o777 == 0o700


def test_stop_works_when_docker_is_down_and_after_a_crash(fake_swarmd, monkeypatch):
    home, _ = fake_swarmd
    inst, _ = service.start(home, install.free_port())

    def down():
        raise service.DockerDown("Docker is not running")

    def stuck():
        raise service.ServiceError("Docker does not answer")
    monkeypatch.setattr(service, "docker_client", stuck)       # its containers may still run
    with pytest.raises(service.ServiceError, match="does not answer"):
        service.stop(home)
    monkeypatch.setattr(service, "docker_client", lambda: None)
    service.start(home)
    monkeypatch.setattr(service, "docker_client", down)
    assert service.stop(home) and service.running(home) is None
    monkeypatch.setattr(service, "docker_client", lambda: None)
    service.start(home)
    os.kill(service.running(home), signal.SIGKILL)
    while service.running(home):
        time.sleep(0.01)
    assert not service.stop(home)
    assert service.start(home) == (inst, True)


@pytest.mark.docker
def test_stop_removes_what_a_killed_swarmd_left(monkeypatch, tmp_path):
    """The gateway holds provider keys, and agents spend money: neither may outlive `stop`."""
    monkeypatch.delenv("SWARM_DATABASE_URL", raising=False)
    client = service.docker_client()
    inst = install.create(tmp_path / "a", 8700)
    ours = instance_id(inst.home, inst.database_url)
    left = [client.containers.run(service.POSTGRES_IMAGE, ["sleep", "60"], detach=True,
                                  labels={"swarm": "1", daemon.INSTANCE_LABEL: i}) for i in (ours, "other" + inst.id)]
    try:
        assert not service.stop(inst.home)
        assert client.containers.list(all=True, filters={"label": f"{daemon.INSTANCE_LABEL}={ours}"}) == []
        left[1].reload()
        assert left[1].status == "running"
    finally:
        for c in left:
            try:
                c.remove(force=True)
            except NotFound:
                pass


def test_reaches_asks_from_this_homes_gateway(tmp_path):
    inst, asked = install.create(tmp_path, 8700), []

    def client(exit_code, n=1):
        gateway = types.SimpleNamespace(exec_run=lambda cmd: asked.append(cmd) or types.SimpleNamespace(
            exit_code=exit_code))

        def listing(filters):
            assert f"swarm.instance={inst.id}" in filters["label"] and "swarm.role=gateway" in filters["label"]
            return [gateway] * n
        return types.SimpleNamespace(containers=types.SimpleNamespace(list=listing))
    assert service.reaches(client(0), inst, "http://localhost:11434/v1") is True
    assert service.reaches(client(1), inst, "http://localhost:11434/v1") is False
    assert isinstance(asked[0], list) and asked[0][-1] == "http://host.docker.internal:11434/v1/models"
    with pytest.raises(service.ServiceError, match="gateway"):
        service.reaches(client(0, n=0), inst, "http://localhost:11434/v1")
