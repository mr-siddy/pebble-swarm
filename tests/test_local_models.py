"""The web app's local models: what GET /local-models says, and connecting one, against a fake Ollama."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import replace

import pytest

from swarm import config, install, models, ollama, resources, sources
from tests.fakeollama import FakeOllama, serve
from tests.test_api import API_BASE, body, client, home, make_client, rate_file, task  # noqa: F401 - fixtures

GB = 1_000_000_000
SMALL, BIG, HUGE = "qwen3.5:9b", "gpt-oss:20b", "qwen3.6:35b"


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(models, "machine_memory_gb", lambda: 24.0)
    with serve(FakeOllama(installed={"llama3:8b": 5 * GB, HUGE: 23 * GB, SMALL: 7 * GB, BIG: 14 * GB})) as url:
        monkeypatch.setenv("SWARM_OLLAMA_URL", url)
        yield url


@pytest.fixture
def state(fake, monkeypatch):
    """The fake's settings, for tests that change them."""
    found = FakeOllama(installed={BIG: 14 * GB})
    with serve(found) as url:
        monkeypatch.setenv("SWARM_OLLAMA_URL", url)
        yield found


def listed(client) -> dict:  # noqa: F811
    r = client.get("/local-models")
    assert r.status_code == 200, r.text
    return r.json()


def begin(client, tag=BIG):  # noqa: F811
    return client.post("/local-models/connect", json={"tag": tag})


def ended(client) -> dict:  # noqa: F811
    deadline = time.monotonic() + 20
    while (got := listed(client)["connecting"])["state"] == "loading":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return got


def connect(client, tag=BIG) -> dict:  # noqa: F811
    r = begin(client, tag)
    assert r.status_code == 202, r.text
    assert (r.json()["tag"], r.json()["state"]) == (tag, "loading")
    return ended(client)


# ---- the list ----

def test_list_puts_what_fits_first(client, fake):  # noqa: F811
    got = listed(client)
    assert (got["state"], got["message"]) == ("ready", None)
    assert [(m["tag"], m["suggested"]) for m in got["models"]] == [
        (BIG, True), (SMALL, True), (HUGE, False), ("llama3:8b", False)]     # HUGE needs 48 GB: listed, not suggested
    assert got["models"][0] == {"tag": BIG, "name": "gpt-oss 20B", "size_bytes": 14 * GB, "licence": "Apache 2.0",
                                "tested": "", "suggested": True, "memory_gb": 24, "connected": False}
    other = got["models"][3]
    assert (other["name"], other["licence"], other["tested"]) == ("llama3:8b", None, None)


def test_list_puts_tested_before_untested(client, fake, monkeypatch):  # noqa: F811
    ours = [replace(m, tested="7 of 9") if m.tag == SMALL else m for m in models.catalog()]
    monkeypatch.setattr(models, "catalog", lambda: ours)
    assert [m["tag"] for m in listed(client)["models"]] == [SMALL, BIG, HUGE, "llama3:8b"]


def test_no_model_is_still_ready(client, state):  # noqa: F811
    state.installed.clear()
    got = listed(client)
    assert (got["state"], got["models"]) == ("ready", [])


def test_what_is_in_the_way(client, state, monkeypatch):  # noqa: F811
    state.version = "0.13.2"
    got = listed(client)
    assert got["state"] == "too_old" and "0.13.2 is too old" in got["message"] and got["models"] == []
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    got = listed(client)
    assert got["state"] == "not_running" and "does not answer" in got["message"] and got["models"] == []
    # no Ollama that can be used is running there, and the message says which of these it is
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://example.com:11434")
    got = listed(client)
    assert got["state"] == "not_running" and "SWARM_OLLAMA_URL must be" in got["message"]
    monkeypatch.setattr(ollama, "version", lambda: (_ for _ in ()).throw(ollama._strange()))
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    got = listed(client)
    assert got["state"] == "not_running" and "does not answer like Ollama" in got["message"]


# ---- connecting ----

def test_connect_makes_an_ordinary_source(client, state):  # noqa: F811
    assert listed(client)["connecting"] is None
    got = connect(client)
    assert (got["tag"], got["state"], got["message"], got["source"]) == (BIG, "connected", None, "gpt-oss-20b")
    s, = client.get("/sources").json()["sources"]
    assert (s["name"], s["kind"], s["agent"], s["model"], s["max_parallel"], s["context_window"]) == (
        "gpt-oss-20b", "endpoint", "codex", "pebble-gpt-oss-20b-64k", 1, 65_536)
    assert [(m["tag"], m["connected"]) for m in listed(client)["models"]] == [(BIG, True)]


def test_connected_comes_with_what_to_know(make_client, state):  # noqa: F811
    asked = []
    c = make_client(unreached=lambda url: asked.append(url) or "containers cannot reach it: do this")
    state.gpu_share = 0.5
    got = connect(c)
    assert got["state"] == "connected" and asked == [f"{ollama.url()}/v1"]
    assert got["message"].startswith("Only 50% of the model is in GPU memory")
    assert got["message"].endswith(". Containers cannot reach it: do this")
    assert [s["name"] for s in c.get("/sources").json()["sources"]] == ["gpt-oss-20b"]      # a warning only


def test_a_check_that_breaks_is_only_a_warning(make_client, state):  # noqa: F811
    got = connect(make_client(unreached=lambda url: 1 / 0))
    assert got["state"] == "connected" and "could not be checked" in got["message"]


def test_connect_again_changes_nothing(client, state, db):  # noqa: F811
    connect(client)
    before = sources.list_all(db)
    assert connect(client)["state"] == "connected"
    assert connect(client, "library/GPT-OSS:20b")["state"] == "connected"       # Ollama's other spellings of it
    assert sources.list_all(db) == before


def test_a_model_connected_in_the_terminal_keeps_its_source(client, state, db):  # noqa: F811
    port = ollama.url().rpartition(":")[2]
    mine = sources.build(kind="endpoint", agent="codex", name="ollama", model=ollama.derived_name(BIG, 32_768),
                         base_url=f"http://localhost:{port}/v1", context_window=32_768, max_parallel=2)
    sources.save(db, mine)
    assert listed(client)["models"][0]["connected"]
    got = connect(client)
    assert (got["state"], got["source"]) == ("connected", "ollama")
    assert sources.list_all(db) == [mine]


def test_the_same_model_on_another_ollama_is_not_connected(client, state, db):  # noqa: F811
    sources.save(db, sources.build(kind="endpoint", agent="codex", name="far", model=ollama.derived_name(BIG),
                                   base_url="http://10.0.0.5:11434/v1", context_window=65_536))
    assert not listed(client)["models"][0]["connected"]


def test_connect_does_not_take_over_another_source(client, state, db):  # noqa: F811
    other = sources.build(kind="endpoint", agent="codex", name="gpt-oss-20b", model="m", base_url="https://x.example/v1")
    sources.save(db, other)
    r = begin(client)
    assert r.status_code == 409 and "already exists" in r.json()["detail"]
    assert sources.list_all(db) == [other] and state.checks == 0


def test_what_is_known_at_once_is_refused_at_once(client, state, db, monkeypatch):  # noqa: F811
    r = begin(client, "nope:1b")
    assert r.status_code == 400 and "not installed" in r.json()["detail"]
    state.version = "0.13.2"
    assert "too old" in begin(client).json()["detail"]
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    r = begin(client)
    assert r.status_code == 400 and "does not answer" in r.json()["detail"]
    assert client.post("/local-models/connect", json={}).status_code == 422
    assert listed(client)["connecting"] is None and sources.list_all(db) == []


def test_a_failed_model_is_never_connected_and_the_next_may_try(client, state, db, monkeypatch):  # noqa: F811
    state.answers = ["I would read it"]
    got = connect(client)
    assert got["state"] == "failed" and "valid tool call" in got["message"] and got["source"] is None
    assert sources.list_all(db) == []
    monkeypatch.setattr(ollama, "prepare", lambda *a: 1 / 0)
    got = connect(client)
    assert got["state"] == "failed" and "log" in got["message"] and sources.list_all(db) == []
    monkeypatch.undo()
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    assert begin(client).status_code == 400                 # and a refusal does not keep the place either
    assert listed(client)["connecting"]["state"] == "failed"


def test_the_answer_is_what_began_even_if_it_has_ended_already(client, state, monkeypatch):  # noqa: F811
    class AtOnce(threading.Thread):
        def start(self):
            self.run()
    monkeypatch.setattr("swarm.connecting.threading.Thread", AtOnce)
    monkeypatch.setattr(ollama, "prepare", lambda *a: 1 / 0)
    assert begin(client).json()["state"] == "loading"
    assert listed(client)["connecting"]["state"] == "failed"


def test_connect_refuses_while_a_job_uses_it(client, state, db, task):  # noqa: F811
    connect(client)
    b = body(task)
    del b["agent"], b["auth_mode"]
    job_id = client.post("/jobs", json=b).json()["job_id"]
    loads = state.checks
    r = begin(client)
    assert r.status_code == 409 and job_id in r.json()["detail"]
    assert state.checks == loads            # the job's model was left alone
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'cancelled'")
    assert connect(client)["state"] == "connected"


@contextmanager
def slow_load(monkeypatch):
    """prepare() waits until the test lets it go on."""
    started, go, real = threading.Event(), threading.Event(), ollama.prepare

    def prepare(*a, **kw):
        started.set()
        assert go.wait(20)
        return real(*a, **kw)
    monkeypatch.setattr(ollama, "prepare", prepare)
    try:
        yield started, go
    finally:
        go.set()


def test_a_long_load_blocks_nothing_but_a_second_load(client, state, db, monkeypatch):  # noqa: F811
    with slow_load(monkeypatch) as (started, go):
        begun = time.monotonic()
        assert begin(client).status_code == 202 and started.wait(10)
        assert client.get("/sources").json()["sources"] == []
        assert listed(client)["connecting"]["state"] == "loading"       # also in a second tab, or after a reload
        assert client.post("/sources", json={"kind": "api", "agent": "claude"}).status_code == 200
        r = begin(client)
        assert r.status_code == 409 and "still being connected" in r.json()["detail"]
        assert time.monotonic() - begun < 5
        # nothing of ours waits in the database meanwhile
        assert db.execute("SELECT count(*) AS n FROM pg_stat_activity WHERE datname = current_database() "
                          "AND state LIKE 'idle in transaction%'").fetchone()["n"] == 0
        go.set()
        assert ended(client)["state"] == "connected"
    assert connect(client)["state"] == "connected"          # and after it, the next may


@pytest.mark.parametrize("how", ["stop", "stopping"])
def test_nothing_is_written_once_swarmd_stops(client, state, db, monkeypatch, how):  # noqa: F811
    local = client.app.state.local_models
    with slow_load(monkeypatch) as (started, go):
        begin(client)
        assert started.wait(10)
        if how == "stop":
            begun = time.monotonic()
            local.stop()
            assert time.monotonic() - begun < 1             # it does not wait for the model
        else:
            local.stopping = lambda: True
        thread, = [t for t in threading.enumerate() if t.name == "swarm-connect"]
        assert thread.daemon
        go.set()
        thread.join(20)
        assert not thread.is_alive()
    assert sources.list_all(db) == []


# ---- access ----

def test_only_the_signed_in_page_may_ask(make_client, state, db):  # noqa: F811
    cli = make_client()
    browser = cli.__class__(cli.app, base_url=API_BASE)
    code = cli.post("/ui/codes").json()["code"]
    token = browser.post("/ui/session", json={"code": code}).json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    for method, path, sent in (("GET", "/local-models", None), ("POST", "/local-models/connect", {"tag": BIG})):
        def ask(**headers):
            return browser.request(method, path, json=sent, headers=headers).status_code
        assert ask() == 401 and ask(Authorization="Bearer wrong") == 401
        assert ask(**auth, Origin="http://attacker.example") == 403
        assert ask(**auth, Origin="http://127.0.0.1:9999") == 403
        assert ask(**auth, Host="attacker.example:8700") == 421
        assert state.checks == 0 and sources.list_all(db) == []
        assert ask(**auth, Origin=API_BASE) == (200 if method == "GET" else 202)
    ended(cli)
    r = browser.post("/local-models/connect", content=b'{"tag": "x"}', headers={**auth, "Content-Type": "text/plain"})
    assert r.status_code == 415


# ---- the commands the page shows ----

def test_commands_fit_how_swarmd_was_started(make_client, home, tmp_path, monkeypatch, state):  # noqa: F811
    monkeypatch.setattr(config, "AS_APP", False)

    def commands():
        c = make_client()
        return c.get("/healthz").json()["command"], listed(c)["setup_command"]
    state.installed.clear()
    # `pebble-swarm setup` would set up a second app, with another home
    assert commands() == ("uv run swarm", "ollama pull gpt-oss:20b")
    # `pebble-swarm start` runs swarmd as a process of its own, so only the home can tell
    install.save(install.Install(home, "abc", 8700, 5555, "pw", ""))
    assert commands() == ("uv run pebble-swarm", "uv run pebble-swarm setup")
    (home / install.FILE).unlink()
    monkeypatch.setattr(resources, "BUNDLE", resources.CHECKOUT)         # as in an installed package
    assert commands() == ("pebble-swarm", "pebble-swarm setup")


def test_a_checkout_is_told_what_ollama_needs(client, state, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AS_APP", False)
    assert listed(client)["setup_command"] is None              # there are models to choose from
    state.installed.clear()
    assert listed(client)["message"] == ("Ollama has no model yet. gpt-oss 20B fits this computer: a download of 14 GB")
    monkeypatch.setattr(models, "machine_memory_gb", lambda: 4.0)
    got = listed(client)
    assert got["setup_command"] is None and "none that we suggest fits" in got["message"]
    state.version = "0.13.2"
    got = listed(client)
    assert got["setup_command"] is None and "too old" in got["message"]
