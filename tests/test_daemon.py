"""swarmd startup steps. Docker tests use names swarm-1da-test*."""
from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import types
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from swarm import daemon, sources
from swarm.config import Settings
from swarm.network import remove_network
from swarm.sandbox import DockerSandbox, SandboxSpec
from tests import fakeollama
from tests.conftest import TEST_DATABASE_URL

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "swarm-1da-test"
KEYS = {"ANTHROPIC_API_KEY": "sk-ant-1da-DUMMY-never-real", "OPENAI_API_KEY": "sk-oai-1da-DUMMY-never-real"}
TOKENS = {"SWARM_OWNER_TOKEN_CLAUDE": "owner-claude-1da-DUMMY", "SWARM_OWNER_TOKEN_CODEX": "owner-codex-1da-DUMMY"}
SECRET_VALUES = list(KEYS.values()) + list(TOKENS.values())


class StubRunner:
    """Stands in for swarm.runner.Runner (built in parallel, package J)."""

    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.recovered = False
        self.closed = False
        self.stopped = threading.Event()

    def close(self):
        self.closed = True

    def recover(self):
        self.recovered = True

    def step(self):
        return False

    def run_forever(self, stop):
        while not stop.wait(0.05):
            pass
        self.stopped.set()


# ---- configuration (no Docker) ----

def test_read_secrets_and_repr_never_shows_values():
    s = daemon.read_secrets({**KEYS, **TOKENS, "OPENAI_API_KEY": ""})
    assert s.api_keys == {"anthropic": KEYS["ANTHROPIC_API_KEY"]}
    assert s.owner_tokens == {"claude": TOKENS["SWARM_OWNER_TOKEN_CLAUDE"], "codex": TOKENS["SWARM_OWNER_TOKEN_CODEX"]}
    text = repr(s) + str(s)
    assert "anthropic" in text and not any(v in text for v in SECRET_VALUES)


def test_gateway_database_url():
    from psycopg.conninfo import conninfo_to_dict
    assert conninfo_to_dict(daemon.gateway_database_url("postgresql://u:p@localhost:5435/swarm"))["host"] \
        == "host.docker.internal"
    d = conninfo_to_dict(daemon.gateway_database_url("postgresql://u:p@127.0.0.1:5435/swarm"))
    assert (d["host"], d["port"], d["dbname"]) == ("host.docker.internal", "5435", "swarm")
    assert daemon.gateway_database_url("postgresql://u:p@db.example:5432/x") == "postgresql://u:p@db.example:5432/x"


def test_options_from_env():
    o = daemon.options_from_env({"SWARM_API_PORT": "9001", "SWARM_GATEWAY_NETWORKS": "a, b",
                                 "SWARM_UPSTREAM_OPENAI": "http://fake:9999", "SWARM_SWEEP_LABELS": "x=1,y=2"})
    assert o.api_port == 9001 and o.gateway_networks == ("a", "b")
    assert o.upstreams == {"openai": "http://fake:9999"} and o.sweep_labels == {"x": "1", "y": "2"}
    d = daemon.options_from_env({})
    assert (d.api_port, d.gateway_container, d.internal_network) == (8700, "swarm-gateway", "swarm-internal")
    assert (d.runner_poll_s, d.stale_after_s) == (None, None)
    t = daemon.options_from_env({"SWARM_RUNNER_POLL_S": "0.5", "SWARM_STALE_AFTER_S": "5"})
    assert (t.runner_poll_s, t.stale_after_s) == (0.5, 5)
    assert d.max_parallel_sessions is None
    assert daemon.options_from_env({"SWARM_MAX_PARALLEL_SESSIONS": "4"}).max_parallel_sessions == 4
    assert d.agents_slice is None and daemon.options_from_env({"SWARM_AGENTS_SLICE": "agents.slice"}).agents_slice == "agents.slice"
    for bad in ("agents", "../x.slice", "a/b.slice", "a-b.slice", ".slice"):        # a dash would be a folder in another one
        with pytest.raises(ValueError, match="SWARM_AGENTS_SLICE"):
            daemon.options_from_env({"SWARM_AGENTS_SLICE": bad})


@dataclass(frozen=True)
class FakeRunnerConfig:
    database_url: str
    home: Path
    gateway_url: str
    network: str
    agent_image: str = "swarm-agent:2"
    poll_s: float = 15.0
    max_parallel_sessions: int = 2
    owner_tokens: dict = field(default_factory=dict)
    stale_after_s: int = 660
    max_per_person: int | None = None
    people_network: str = "swarm-people"


def test_make_runner_passes_runner_tuning(tmp_path, monkeypatch):
    fake = types.ModuleType("swarm.runner")
    fake.RunnerConfig, fake.Runner = FakeRunnerConfig, StubRunner
    monkeypatch.setitem(sys.modules, "swarm.runner", fake)
    settings = Settings(TEST_DATABASE_URL, tmp_path / "home")
    r = daemon.make_runner(settings, object(), daemon.read_secrets({}), poll_s=0.25, stale_after_s=3,
                           max_parallel_sessions=4, max_per_person=2)
    assert r.args[0].max_per_person == 2
    assert (r.args[0].poll_s, r.args[0].stale_after_s, r.args[0].max_parallel_sessions) == (0.25, 3, 4)


def test_make_runner_follows_the_runner_contract(tmp_path, monkeypatch):
    fake = types.ModuleType("swarm.runner")
    fake.RunnerConfig, fake.Runner = FakeRunnerConfig, StubRunner
    monkeypatch.setitem(sys.modules, "swarm.runner", fake)
    settings = Settings(TEST_DATABASE_URL, tmp_path / "home")
    sandbox = object()
    r = daemon.make_runner(settings, sandbox, daemon.read_secrets(TOKENS), network="net-x")
    config, sb, grader, objects, key = r.args
    assert config == FakeRunnerConfig(TEST_DATABASE_URL, tmp_path / "home", "http://gateway:8787", "net-x", people_network="net-x-people",
                                      owner_tokens={"claude": TOKENS["SWARM_OWNER_TOKEN_CLAUDE"],
                                                    "codex": TOKENS["SWARM_OWNER_TOKEN_CODEX"]})
    assert sb is sandbox and grader.sandbox is sandbox and objects.root == tmp_path / "home" / "objects"
    assert (tmp_path / "home" / "keys" / "receipt.ed25519").is_file() and key is not None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_up(url: str) -> httpx.Response:
    for _ in range(100):
        try:
            return httpx.get(url, timeout=1)
        except httpx.TransportError:
            time.sleep(0.05)
    raise AssertionError(f"{url} did not answer")


def test_daemon_serves_api_and_runs_runner_until_shutdown(db):
    from fastapi import FastAPI

    app = FastAPI()
    app.get("/healthz")(lambda: {"ok": True})
    runner = StubRunner()
    port = free_port()
    d = daemon.Daemon(app, runner, port=port)
    t = threading.Thread(target=d.run)
    t.start()
    try:
        assert _wait_up(f"http://127.0.0.1:{port}/healthz").json() == {"ok": True}
        assert d.server.config.host == "127.0.0.1"
        assert not d.stop.is_set()
    finally:
        d.shutdown()
        t.join(10)
    assert not t.is_alive() and d.stop.is_set() and runner.stopped.is_set()


def test_daemon_stops_when_the_runner_crashes():
    from fastapi import FastAPI

    class Crashing(StubRunner):
        def run_forever(self, stop):
            raise RuntimeError("boom")

    d = daemon.Daemon(FastAPI(), Crashing(), port=free_port())
    t = threading.Thread(target=d.run)
    t.start()
    t.join(10)
    assert not t.is_alive() and isinstance(d.runner_error, RuntimeError)


def test_instance_id(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    url = "postgresql://swarm:secret@localhost:5435/swarm"
    iid = daemon.instance_id(home, url)
    assert len(iid) == 12 and iid == daemon.instance_id(home, url)
    assert daemon.instance_id(home, url.replace("secret", "other")) == iid          # password ignored
    link = tmp_path / "link"
    link.symlink_to(home, target_is_directory=True)
    assert daemon.instance_id(link, url) == iid                                     # realpath
    assert daemon.instance_id(tmp_path / "home2", url) != iid
    assert daemon.instance_id(home, url.replace("/swarm", "/swarm2")) != iid


class RecordingSandbox:
    """Fails the test if startup touches Docker."""

    def __init__(self):
        self.calls = []

    @property
    def client(self):
        return self

    def __getattr__(self, name):
        self.calls.append(name)
        raise AssertionError(f"startup touched Docker ({name}) before the swarmd lock")


def test_second_swarmd_stops_before_touching_containers(db, tmp_path, caplog):
    """I3: the Runner's lock error ("another swarmd is running") surfaces before any sweep or
    gateway start (a sweep would remove the running swarmd's containers)."""
    def locked(*_a, **_k):
        raise RuntimeError("another swarmd is running (advisory lock held)")

    settings = Settings(TEST_DATABASE_URL, tmp_path / "home")
    sb = RecordingSandbox()
    with pytest.raises(RuntimeError, match="another swarmd"):
        daemon.startup(settings, daemon.DaemonOptions(), daemon.read_secrets({}), sandbox=sb, runner_factory=locked)
    assert sb.calls == []
    with caplog.at_level(logging.ERROR, logger="swarm.daemon"):
        code = daemon.run_daemon(settings, daemon.DaemonOptions(), daemon.read_secrets({}),
                                 startup_fn=lambda *a: locked())
    assert code == daemon.EXIT_ALREADY_RUNNING == 3
    assert "another swarmd is running" in caplog.text and "secret" not in caplog.text
    with pytest.raises(RuntimeError, match="other"):     # other RuntimeErrors are not exit 3
        daemon.run_daemon(settings, daemon.DaemonOptions(), daemon.read_secrets({}),
                          startup_fn=lambda *a: (_ for _ in ()).throw(RuntimeError("other")))


SHUTDOWN_SCRIPT = r"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI
from swarm import daemon

def ev(*x):
    print("EVENT", *x, flush=True)

class Runner:
    stop = None
    def __init__(self):
        self.pool = ThreadPoolExecutor(2, thread_name_prefix="swarm-session")
    def recover(self):
        pass
    def run_forever(self, stop):
        self.stop = stop
        self.pool.submit(time.sleep, 120)          # a session still running at shutdown
        ev("running")
        while not stop.wait(0.05):
            pass
    def close(self):
        ev("runner-close")
        self.pool.shutdown(wait=False, cancel_futures=True)

runner = Runner()

class Container:
    labels = {"swarm.instance": "inst1"}
    def __init__(self, name):
        self.name = name
    def remove(self, force):
        ev("remove", self.name)

class Containers:
    def list(self, all, filters):
        ev("list", json.dumps(filters), "stop_set=%s" % runner.stop.is_set())
        return [Container("agent-1"), Container("gw")]
    def get(self, name):
        return Container(name)

class Client:
    containers = Containers()

app = FastAPI()
app.get("/healthz")(lambda: {"ok": True})
options = daemon.DaemonOptions(api_port=int(sys.argv[1]), gateway_container="gw")
assert daemon.options_from_env().api_port == options.api_port
started = daemon.Started(app, runner, Client(), options, None, "inst1")
daemon.startup = lambda *a, **k: started
daemon.main()
"""


def test_shutdown_order_and_prompt_exit_with_a_running_session(tmp_path):
    """I6: SIGTERM while a session thread is busy: the API stops, the stop event is set, this
    instance's session containers go, runner.close(), then the gateway; and the process exits
    promptly instead of joining the session thread (probes1d/exit_hang.py)."""
    import os
    import signal
    import subprocess

    script = tmp_path / "shutdown_probe.py"
    script.write_text(SHUTDOWN_SCRIPT)
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SWARM_", "ANTHROPIC_", "OPENAI_"))}
    env["SWARM_HOME"] = str(tmp_path / "home")
    env["SWARM_API_PORT"] = str(port)
    proc = subprocess.Popen([sys.executable, str(script), str(port)], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, env=env)
    try:
        deadline = time.monotonic() + 60
        while True:
            assert proc.poll() is None, proc.communicate()[0]
            try:
                if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            assert time.monotonic() < deadline, "probe daemon did not come up"
            time.sleep(0.1)
        time.sleep(0.3)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        elapsed = time.monotonic() - t0
    finally:
        if proc.poll() is None:
            proc.kill()
    events = [line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("EVENT ")]
    assert proc.returncode == 0, out
    assert elapsed < 10, (elapsed, out)
    assert events[0] == "running", out
    listing = next(e for e in events if e.startswith("list"))
    assert "swarm.instance=inst1" in listing and "stop_set=True" in listing, listing
    assert events[1:] == [listing, "remove agent-1", "runner-close", "remove gw"], out


class OneContainer:
    """A Docker client with one container, `gw`."""

    def __init__(self, labels):
        self.containers = self.images = self
        self.labels, self.removed, self.built = labels, False, False

    def get(self, name):
        assert name == "gw"
        return self

    def remove(self, force):
        self.removed = True

    def build(self, **_):
        self.built = True

    def run(self, *_a, **_k):
        raise InterruptedError("far enough")


def test_the_gateway_of_another_swarmd_is_never_removed():
    def start(client):
        daemon.start_gateway(client, database_url="x", secrets=daemon.Secrets(), name="gw",
                             labels={"swarm.instance": "me"})

    theirs = OneContainer({"swarm": "1", "swarm.instance": "someone-else"})
    for act in (lambda: start(theirs), lambda: daemon.stop_gateway(theirs, "gw", "me")):
        with pytest.raises(RuntimeError, match="another swarmd uses the container gw"):
            act()
    assert not theirs.removed and not theirs.built
    for labels in ({"swarm": "1", "swarm.instance": "me"}, {"swarm": "1"}, {}):      # ours, or an older version's
        client = OneContainer(labels)
        with pytest.raises(InterruptedError):
            start(client)
        assert client.removed
        client = OneContainer(labels)
        daemon.stop_gateway(client, "gw", "me")
        assert client.removed


@pytest.mark.parametrize("relative", [False, True])
def test_swarmd_by_hand_uses_the_homes_own_settings(monkeypatch, tmp_path, relative):
    from swarm import install

    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SWARM_")]:
        monkeypatch.delenv(k)
    inst = install.create(tmp_path / "home", 8755)
    monkeypatch.setattr(os, "environ", {**os.environ, "SWARM_HOME": "home" if relative else str(inst.home)})
    seen = []
    monkeypatch.setattr(daemon, "run_daemon", lambda *a: seen.extend(a) or 0)
    monkeypatch.setattr(os, "_exit", lambda code: None)
    daemon.main()
    settings, options, _ = seen
    assert (settings.home, settings.database_url) == (Path.cwd() / "home", inst.database_url)
    assert options.gateway_container == inst.name("gateway") and options.api_port == 8755
    assert options.internal_network == inst.name("internal") and options.gateway_networks == (inst.name("db"),)


def test_swarmd_before_the_first_start_of_an_installed_app(monkeypatch, tmp_path):
    from swarm import resources

    monkeypatch.setattr(daemon, "run_daemon", lambda *a: pytest.fail("started"))
    monkeypatch.setattr(os, "_exit", lambda code: None)
    monkeypatch.setattr(resources, "BUNDLE", tmp_path)
    monkeypatch.setenv("SWARM_HOME", str(tmp_path))
    monkeypatch.delenv("SWARM_DATABASE_URL", raising=False)
    with pytest.raises(SystemExit, match="not set up yet: run `.*pebble-swarm start`"):
        daemon.main()


@pytest.mark.parametrize("installed", [False, True])
def test_reach_check_waits_for_the_relay_then_says_what_to_do(monkeypatch, tmp_path, installed):
    from swarm import doctor, install, service

    if installed:
        install.create(tmp_path, 8755)
    answers = [False, True]
    monkeypatch.setattr(service, "reaches", lambda client, inst, url: answers.pop(0))
    check = daemon.reach_check(None, Settings("postgresql://x/y", tmp_path), "inst1", wait_s=5)
    assert check("http://localhost:1/v1") == "" and answers == []
    monkeypatch.setattr(service, "reaches", lambda client, inst, url: False)
    monkeypatch.setattr(doctor, "_accepts", lambda host, port: True)
    for platform in ("linux", "darwin"):
        monkeypatch.setattr(sys, "platform", platform)
        said = daemon.reach_check(None, Settings("postgresql://x/y", tmp_path), "inst1", wait_s=0)("http://localhost:1/v1")
        assert "containers cannot reach the model" in said
        # what an install has, a swarmd run by hand has not
        assert ("pebble-swarm" in said or "swarmd.log" in said) is installed, said


def test_a_model_that_loads_does_not_hold_up_the_shutdown():
    from fastapi import FastAPI

    app = FastAPI()
    app.state.local_models = local = types.SimpleNamespace(stopped=False)
    local.stop = lambda: setattr(local, "stopped", True)
    d = daemon.Daemon(app, StubRunner())
    assert not local.stopping()
    d.shutdown()
    assert local.stopping()             # already while the last requests are answered
    d._thread = threading.Thread(target=int)
    d._thread.start()
    d._shutdown()
    assert local.stopped


def test_seed_rates_only_when_missing(db, caplog):
    with caplog.at_level(logging.WARNING, logger="swarm.daemon"):
        rf = daemon.seed_rates(db)
    assert "pricing pages" in caplog.text
    caplog.clear()
    assert daemon.seed_rates(db).version == rf.version
    assert "seeded" not in caplog.text


# ---- Docker ----

GATEWAY_TAG = f"{PREFIX}-gateway:1"
GATEWAY = f"{PREFIX}-gateway"
INTERNAL = f"{PREFIX}-internal"
TEST_LABELS = {"swarm.test": "1da"}


def _cleanup(client):
    for c in client.containers.list(all=True, filters={"name": PREFIX}):
        c.remove(force=True)
    remove_network(client, INTERNAL)
    remove_network(client, f"{INTERNAL}-people")


@pytest.mark.docker
def test_startup_with_docker(sandbox, task_image, db, tmp_path, caplog, monkeypatch):
    client = sandbox.client
    _cleanup(client)
    fake = types.ModuleType("swarm.runner")
    fake.RunnerConfig, fake.Runner = FakeRunnerConfig, StubRunner
    monkeypatch.setitem(sys.modules, "swarm.runner", fake)
    settings = Settings(TEST_DATABASE_URL, tmp_path / "home")
    iid = daemon.instance_id(settings.home, settings.database_url)
    stale = client.containers.create(task_image, ["true"], name=f"{PREFIX}-stale",
                                     labels={"swarm": "1", "swarm.instance": iid, **TEST_LABELS})
    # Another swarmd's container (other home or database) on the same Docker host: never swept.
    foreign = client.containers.create(task_image, ["true"], name=f"{PREFIX}-foreign",
                                       labels={"swarm": "1", "swarm.instance": "someone-else", **TEST_LABELS})
    options = daemon.DaemonOptions(gateway_container=GATEWAY, gateway_image=GATEWAY_TAG, internal_network=INTERNAL,
                                   sweep_labels=TEST_LABELS, agent_image=task_image, task_base_image=task_image, people=tmp_path / "people")
    secrets = daemon.read_secrets({**KEYS, **TOKENS})
    started = None
    try:
        with caplog.at_level(logging.DEBUG):
            started = daemon.startup(settings, options, secrets, sandbox=sandbox)
        assert not client.containers.list(all=True, filters={"id": stale.id})      # swept
        assert client.containers.list(all=True, filters={"id": foreign.id})        # not ours: kept
        assert started.instance == iid
        token = (settings.home / "api-token").read_text().strip()
        assert started.app.state.config.api_token == token
        assert started.runner.recovered
        assert started.runner.args[0].network == INTERNAL
        assert started.app.state.config.api_key_suppliers == {"anthropic", "openai"}
        assert started.app.state.config.owner_token_agents == {"claude", "codex"}
        net = client.networks.get(INTERNAL)
        assert net.attrs["Internal"] is True
        apart = client.networks.get(started.runner.args[0].people_network)
        assert apart.attrs["Options"]["com.docker.network.bridge.enable_icc"] == "false" and started.app.state.config.people == tmp_path / "people"

        gw = client.containers.get(GATEWAY)
        assert gw.status == "running"
        assert gw.labels["swarm.instance"] == iid and gw.labels["swarm.role"] == "gateway"
        # shutdown step: session containers of this instance go, the gateway stays until cleanup
        client.containers.create(task_image, ["true"], name=f"{PREFIX}-agent",
                                 labels={"swarm": "1", "swarm.instance": iid, **TEST_LABELS})
        assert started.remove_sessions() == 1
        assert client.containers.get(GATEWAY).status == "running"
        assert client.containers.list(all=True, filters={"id": foreign.id})
        assert "gateway" in gw.attrs["NetworkSettings"]["Networks"][INTERNAL]["Aliases"]
        # From a throwaway container on the internal network, the gateway answers as `gateway`.
        probe = client.containers.run(
            GATEWAY_TAG, ["python", "-c", "import urllib.request; "
                          "print(urllib.request.urlopen('http://gateway:8787/healthz', timeout=5).read().decode())"],
            name=f"{PREFIX}-probe", network=INTERNAL, labels={"swarm": "1", **TEST_LABELS}, remove=True)
        assert b'"ok":true' in probe.replace(b" ", b"")

        # The check of a model that was just connected asks from inside this gateway.
        with fakeollama.serve(fakeollama.FakeOllama()) as url:
            sources.save(db, sources.build(kind="endpoint", agent="codex", model="m", name="local",
                                           base_url=f"{url}/v1"))      # on Linux the relay serves only these
            assert daemon.reach_check(client, settings, iid)(f"{url}/v1") == ""
        said = daemon.reach_check(client, settings, iid, wait_s=0)(f"{url}/v1")
        assert "containers cannot reach the model" in said and "nothing answers there" in said

        # Secrets: never in logs, labels or the command line. They ARE in the gateway's env
        # (visible to `docker inspect`): the documented local trade-off; owner tokens never.
        cfg = gw.attrs["Config"]
        visible = caplog.text + repr(cfg.get("Labels")) + repr(cfg.get("Cmd")) + repr(cfg.get("Entrypoint"))
        assert not any(v in visible for v in SECRET_VALUES)
        env = "\n".join(cfg["Env"])
        assert all(v in env for v in KEYS.values())
        assert not any(v in env for v in TOKENS.values())
        assert "SWARM_DATABASE_URL=" in env and "host.docker.internal" in env
    finally:
        if started is not None:
            started.cleanup()
            assert not client.containers.list(all=True, filters={"name": GATEWAY})
        _cleanup(client)


@pytest.mark.docker
def test_startup_stops_if_the_gateway_cannot_use_its_name_or_database(sandbox, task_image, db, tmp_path):
    client = sandbox.client
    _cleanup(client)
    settings = Settings(TEST_DATABASE_URL, tmp_path / "home")
    options = daemon.DaemonOptions(gateway_container=GATEWAY, gateway_image=GATEWAY_TAG, internal_network=INTERNAL,
                                   sweep_labels=TEST_LABELS, agent_image=task_image, task_base_image=task_image,
                                   gateway_database_url="postgresql://swarm:hush@127.0.0.1:1/swarm")
    runners = []

    def start():
        daemon.startup(settings, options, daemon.read_secrets({}), sandbox=sandbox,
                       runner_factory=lambda *a, **k: runners.append(StubRunner()) or runners[-1])

    try:
        with pytest.raises(RuntimeError, match="cannot connect to its database") as e:
            start()
        assert "SWARM_GATEWAY_NETWORKS=swarm-dev-db" in str(e.value)
        assert "SWARM_GATEWAY_DATABASE_URL=postgresql://swarm:swarm@postgres:5432/swarm" in str(e.value)
        assert "hush" not in str(e.value) and runners[-1].closed
        assert not client.containers.list(all=True, filters={"name": GATEWAY})

        theirs = client.containers.create(task_image, ["true"], name=GATEWAY,
                                          labels={"swarm": "1", "swarm.instance": "someone-else", **TEST_LABELS})
        with pytest.raises(RuntimeError, match="another swarmd"):
            start()
        assert client.containers.get(GATEWAY).id == theirs.id and runners[-1].closed
    finally:
        _cleanup(client)


@pytest.mark.docker
def test_the_checkouts_database_has_the_network_the_error_names():
    import json
    import subprocess

    out = subprocess.run(["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), "config", "--format", "json"],
                         capture_output=True, text=True, check=True, timeout=30).stdout
    config = json.loads(out)
    (network, joined), = config["services"]["postgres"]["networks"].items()
    assert config["networks"][network]["name"] == "swarm-dev-db" and joined["aliases"] == ["postgres"]
    (port,) = config["services"]["postgres"]["ports"]
    assert (port["host_ip"], port["published"], port["target"]) == ("127.0.0.1", "5435", 5432)


def test_endpoint_keys_come_only_from_the_named_variables(db):
    from swarm import daemon, sources

    sources.save(db, sources.build(kind="endpoint", agent="codex", name="paid", model="m", key_env="MY_KEY",
                                   base_url="https://x.example/v1", input_per_mtok=1, output_per_mtok=1))
    s = daemon.with_endpoint_keys(db, daemon.Secrets(), env={"MY_KEY": "hush", "OTHER": "no"})
    assert s.endpoint_keys == {"MY_KEY": "hush"} and "hush" not in repr(s)
    assert daemon.with_endpoint_keys(db, daemon.Secrets(), env={}).endpoint_keys == {}


def test_every_container_goes_into_the_shared_group():
    asked = []

    class Containers:
        def run(self, *a, **kw):
            asked.append(kw)
            raise RuntimeError("enough")
    client = type("Client", (), {"containers": Containers()})()
    for group in (None, "agents.slice"):
        with pytest.raises(RuntimeError):
            DockerSandbox(client, cgroup_parent=group).create(SandboxSpec(image="x", name="y"))
    assert [kw["cgroup_parent"] for kw in asked] == [None, "agents.slice"]
