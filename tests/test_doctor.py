import socket
import types

import pytest

from swarm import doctor, install, metering, service, sources
from tests.conftest import TEST_DATABASE_URL
from tests.fakeollama import FakeOllama, serve
from tests.test_api import home, make_client, rate_file  # noqa: F401 - fixtures


@pytest.fixture(autouse=True)
def no_ollama(monkeypatch):
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")


def client(memory=8 * 2**30, images=(), containers=()):
    from docker.errors import ImageNotFound

    def get(tag):
        if tag not in images:
            raise ImageNotFound(tag)
    return types.SimpleNamespace(info=lambda: {"MemTotal": memory}, images=types.SimpleNamespace(get=get),
                                 containers=types.SimpleNamespace(list=lambda **_: list(containers)))


def by_name(checks):
    return {c.name: c for c in checks}


def test_without_docker(monkeypatch, tmp_path):
    def down():
        raise service.ServiceError("Docker is not running. Start it")
    monkeypatch.setattr(service, "docker_client", down)
    missing = tmp_path / "home"
    c = by_name(doctor.run(missing))
    assert not c["Docker"].ok and "Start it" in c["Docker"].fix
    assert not c["App"].ok and "pebble-swarm start" in c["App"].fix
    assert "Images" not in c
    assert not missing.exists()      # changes nothing


@pytest.mark.parametrize("gib, ok", [(4, False), (8, True)])
def test_memory(monkeypatch, tmp_path, gib, ok):
    monkeypatch.setattr(service, "docker_client", lambda: client(gib * 2**30))
    assert by_name(doctor.run(tmp_path))["Docker memory"].ok is ok


def test_running_app_reports_its_sources(monkeypatch, tmp_path):
    install.create(tmp_path, 8700)
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda home: 1)
    source = {"name": "a", "key_loaded": True, "blocked_until": None, "key_env": None}
    monkeypatch.setattr(doctor, "_sources", lambda inst: [
        source, {**source, "name": "b", "key_loaded": False, "key_env": "MY_KEY"},
        {**source, "name": "c", "blocked_until": "2026-12-23T10:00:00Z"}])
    c = by_name(doctor.run(tmp_path))
    assert c["App"].ok and c["Source a"].ok
    assert not c["Source b"].ok and "MY_KEY" in c["Source b"].fix
    assert not c["Source c"].ok and "10:00" in c["Source c"].detail
    monkeypatch.setattr(doctor, "_sources", lambda inst: [])
    assert not by_name(doctor.run(tmp_path))["Sources"].ok
    monkeypatch.setattr(doctor, "_sources", lambda inst: None)
    assert "does not answer" in by_name(doctor.run(tmp_path))["App"].detail


def test_the_database_of_a_running_app(monkeypatch, tmp_path, db):
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda home: 1)
    monkeypatch.setattr(doctor, "_sources", lambda inst: None)
    install.create(tmp_path / "a", 8700)
    c = by_name(doctor.run(tmp_path / "a"))["Database"]
    assert not c.ok and "pebble-swarm start" in c.fix
    install.create(tmp_path / "b", 8700, "postgresql://me:secret@127.0.0.1:1/none")
    c = by_name(doctor.run(tmp_path / "b"))["Database"]
    assert not c.ok and "secret" not in c.detail + c.fix
    install.create(tmp_path / "c", 8700, TEST_DATABASE_URL)
    assert by_name(doctor.run(tmp_path / "c"))["Database"].ok


def test_an_upgrade_while_running(monkeypatch, tmp_path):
    install.create(tmp_path, 8700)
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda home: 1)
    monkeypatch.setattr(service, "outdated", lambda home: True)
    c = by_name(doctor.run(tmp_path))
    assert not c["App"].ok and "pebble-swarm stop" in c["App"].fix and "Images" not in c


@pytest.mark.parametrize("part", ["info", "images"])
def test_docker_that_stops_answering(monkeypatch, tmp_path, part):
    import requests

    def slow(*a):
        raise requests.exceptions.ReadTimeout("too slow")
    c = client()
    setattr(c, part, slow if part == "info" else types.SimpleNamespace(get=slow))
    monkeypatch.setattr(service, "docker_client", lambda: c)
    checks = [x for x in doctor.run(tmp_path) if x.name == "Docker"]
    assert not checks[-1].ok and "too slow" in checks[-1].detail and checks[-1].fix


def test_images(monkeypatch, tmp_path):
    from swarm import resources
    tag = resources.image_tag("pebble-swarm-agent", "images/agent", "images/task-python")
    monkeypatch.setattr(service, "docker_client", lambda: client(images=(tag,)))
    assert by_name(doctor.run(tmp_path))["Images"].ok
    monkeypatch.setattr(service, "docker_client", client)
    c = by_name(doctor.run(tmp_path))["Images"]
    assert not c.ok and "pebble-swarm start" in c.fix


def test_damaged_settings(monkeypatch, tmp_path):
    (tmp_path / install.FILE).write_text("{")
    monkeypatch.setattr(service, "docker_client", client)
    c = by_name(doctor.run(tmp_path))["App"]
    assert not c.ok and "backup" in c.fix


def test_against_the_real_api(monkeypatch, db, now, home, make_client):  # noqa: F811
    from datetime import timedelta

    inst = install.create(home, 8700)
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda h: 1)
    api = make_client(authed=False, api_key_suppliers=frozenset())      # started without any provider key
    monkeypatch.setattr(doctor.httpx, "get", lambda url, headers, **_: api.get(url, headers=headers))
    assert not by_name(doctor.run(home))["Sources"].ok

    paid = sources.build(kind="api", agent="codex", model="m", name="paid")
    plan = sources.build(kind="subscription", agent="claude", model="m", name="plan")
    local = sources.build(kind="endpoint", agent="codex", model="m", name="local", base_url="http://localhost:11434/v1")
    for s in (paid, plan, local):
        sources.save(db, s)
    metering.record_throttle(db, plan.supplier, now + timedelta(hours=1), None)
    c = by_name(doctor.run(home))
    assert c["App"].ok and c["Source local"].ok
    assert not c["Source paid"].ok and "OPENAI_API_KEY" in c["Source paid"].fix
    assert not c["Source plan"].ok and "13:00" in c["Source plan"].detail

    (home / "api-token").write_text("wrong")
    assert doctor._sources(inst) is None


@pytest.mark.parametrize("reached, up, platform, fix", [
    (True, True, "linux", ""), (False, False, "linux", "start"), (False, True, "linux", "ufw allow in on docker0"),
    (False, True, "darwin", "restart Docker")])
def test_a_local_model_is_asked_from_a_container(monkeypatch, tmp_path, reached, up, platform, fix):
    install.create(tmp_path, 8700)
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda home: 1)
    monkeypatch.setattr(service, "reaches", lambda client, inst, url: reached)
    monkeypatch.setattr(doctor.sys, "platform", platform)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        url = f"http://localhost:{s.getsockname()[1]}/v1"
        if up:
            s.listen()
        source = {"name": "local", "kind": "endpoint", "key_loaded": True, "blocked_until": None, "key_env": None,
                  "base_url": url}
        monkeypatch.setattr(doctor, "_sources", lambda inst: [
            source, {**source, "name": "hosted", "base_url": "https://api.example.com/v1"},
            {**source, "name": "paid", "kind": "api", "base_url": None}])
        c = by_name(doctor.run(tmp_path))
    assert [n for n in c if "container" in n] == ["Source local from a container"]
    check = c["Source local from a container"]
    assert check.ok is reached and fix in check.fix and bool(check.fix) is not reached


def test_a_missing_gateway_container(monkeypatch, tmp_path):
    install.create(tmp_path, 8700)
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda home: 1)
    monkeypatch.setattr(doctor, "_sources", lambda inst: [{
        "name": "local", "kind": "endpoint", "key_loaded": True, "blocked_until": None, "key_env": None,
        "base_url": "http://localhost:1/v1"}])
    c = by_name(doctor.run(tmp_path))["Source local from a container"]
    assert not c.ok and "gateway" in c.detail and "pebble-swarm start" in c.fix


def test_ollama(monkeypatch, tmp_path):
    install.create(tmp_path, 8700)
    monkeypatch.setattr(service, "docker_client", client)
    monkeypatch.setattr(service, "running", lambda home: 1)
    monkeypatch.setattr(service, "reaches", lambda *a: True)
    source = {"name": "mine", "kind": "endpoint", "key_loaded": True, "blocked_until": None, "key_env": None}
    rows = []
    monkeypatch.setattr(doctor, "_sources", lambda inst: rows)
    c = by_name(doctor.run(tmp_path))["Ollama"]
    assert c.ok and "not running" in c.detail       # nobody needs it
    rows.append({**source, "model": "pebble-gpt-oss-20b-64k", "base_url": "http://localhost:1/v1"})
    c = by_name(doctor.run(tmp_path))["Ollama"]
    assert not c.ok and "Start Ollama" in c.fix and "SWARM_OLLAMA_URL" in c.fix
    fake = FakeOllama(installed={"gpt-oss:20b": 1})
    with serve(fake) as url:
        monkeypatch.setenv("SWARM_OLLAMA_URL", url)
        rows[0]["base_url"] = url.replace("127.0.0.1", "localhost") + "/v1"
        c = by_name(doctor.run(tmp_path))
        assert c["Ollama"].ok and "0.13.3" in c["Ollama"].detail
        assert not c["Model of mine"].ok and "disconnect mine" in c["Model of mine"].fix
        fake.installed["pebble-gpt-oss-20b-64k:latest"] = 1
        assert "Model of mine" not in by_name(doctor.run(tmp_path))
        fake.version = "0.12.0"
        c = by_name(doctor.run(tmp_path))["Ollama"]
        assert not c.ok and c.detail == "too old" and "ollama.com/download" in c.fix


def test_ollama_while_the_app_is_not_running(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "docker_client", client)
    assert by_name(doctor.run(tmp_path))["Ollama"].ok
