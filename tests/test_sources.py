"""Connected sources: rules (pure), storage, API, CLI, gateway endpoints and the runner's choice."""
from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from swarm import cli, config, jobs, metering, models, ollama, scheduler, sources, store
from swarm.agents import CliResult, build_run
from swarm.db import apply_schema
from swarm.jobs import JobSpec, create_job
from swarm.logins import login_argv, volume_name
from swarm.session import SessionResult
from swarm.sources import SourceConflict, SourceError, block_reason, build, choose, select
from tests.conftest import TEST_DATABASE_URL
from tests.fakeollama import FakeOllama, serve
from tests.test_api import body, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_cli import api, run as swarm_cli  # noqa: F401 - fixture
from tests.test_gateway import O_BODY, O_PATH, gateways  # noqa: F401 - fixture
from tests.test_runner import BAD, FIX, FakeGrader, assert_closed, bugfix, clock, new_runner, run  # noqa: F401

LOCAL = dict(kind="endpoint", agent="codex", name="ollama", model="qwen", base_url="http://localhost:11434/v1")
SUB, CODEX = build(kind="subscription", agent="claude", model="m1"), build(kind="subscription", agent="codex", model="m2")
OLLAMA = build(**LOCAL)
SUB2 = build(kind="subscription", agent="claude", model="m1", name="claude-2")
API_SRC = build(kind="api", agent="claude", model="m1")


# ---- building ----

@pytest.mark.parametrize("change", [
    {"base_url": None}, {"base_url": "ftp://x/v1"}, {"base_url": "http://u:p@x/v1"}, {"base_url": "http://x/v1?k=1"},
    {"base_url": "http://x:notaport/v1"}, {"agent": "claude"}, {"name": None}, {"name": "Bad Name"}, {"name": "a=b"},
    {"model": ""}, {"max_parallel": 0}, {"context_window": 100}, {"input_per_mtok": 5},
    {"key_env": "ANTHROPIC_API_KEY", "input_per_mtok": 1, "output_per_mtok": 1},
    {"key_env": "SWARM_DATABASE_URL", "input_per_mtok": 1, "output_per_mtok": 1},
    {"key_env": "MY_KEY"},                                                                  # no prices
    {"key_env": "MY_KEY", "input_per_mtok": 1, "output_per_mtok": 1, "base_url": "http://far.example/v1"},   # no TLS
    {"input_per_mtok": -1, "output_per_mtok": 1}, {"kind": "cookie"},
])
def test_bad_endpoints_are_refused(change):
    with pytest.raises(SourceError):
        build(**{**LOCAL, **change})


def test_endpoint_identity_covers_url_model_and_price():
    ids = {build(**{**LOCAL, **c}).supplier for c in (
        {}, {"model": "other"}, {"base_url": "http://localhost:1/v1"}, {"input_per_mtok": 1, "output_per_mtok": 1})}
    assert len(ids) == 4 and OLLAMA.supplier == build(**LOCAL, max_parallel=3).supplier


def test_loopback_is_the_docker_host_inside_a_container():
    assert sources.container_url("http://127.0.0.1:11434/v1") == "http://host.docker.internal:11434/v1"
    assert sources.container_url("https://api.example.com/v1") == "https://api.example.com/v1"


# ---- choosing ----

def picks(srcs, turns, role="work", blocked=(), running=None):
    got = [choose(srcs, role, t, set(blocked), running or {}) for t in turns]
    return [s.name if s else None for s in got]


def test_choose_rotates_and_skips_blocked():
    srcs = select([SUB, CODEX, OLLAMA], None, "independent_branches")
    assert picks(srcs, range(4)) == ["claude", "codex", "ollama", "claude"]
    assert picks(srcs, range(3), blocked=["codex"]) == ["claude", "ollama", "ollama"]
    assert picks(srcs, [0], blocked=["claude", "codex", "ollama"]) == [None]


def test_a_busy_source_hands_its_turn_to_the_freest_but_never_to_one_that_costs_money():
    logins = select([SUB, SUB2, CODEX], None, "independent_branches")
    assert picks(logins, [0], running={"claude": 2, "claude-2": 1}) == ["claude"]             # a Claude login has no limit
    assert picks(logins, [1], running={"codex": 1, "claude": 1}) == ["claude-2"]
    set_limit = [replace(s, max_parallel=2) for s in (SUB, SUB2)]
    logins = select([*set_limit, CODEX], None, "independent_branches")
    assert picks(logins, [0], running={"claude": 2, "claude-2": 1}) == ["codex"]
    assert picks(logins, [0], running={"claude": 2, "claude-2": 2, "codex": 1}) == [None]
    paid = select([set_limit[0], replace(API_SRC, max_parallel=4)], None, "independent_branches")
    assert picks(paid, [0], running={"claude": 2}) == [None]              # the plan is waited for
    assert picks(paid, [1], running={"claude-api": 4}) == ["claude"]
    # and a limit still is not dodged: claude's turn passes to codex, which is busy
    assert picks(logins, [0], blocked=["claude"], running={"codex": 1}) == [None]


def test_a_limit_is_not_dodged_with_another_login_of_the_same_provider():
    srcs = select([SUB, SUB2, CODEX], None, "independent_branches")
    assert picks(srcs, range(3)) == ["claude", "codex", "claude-2"]
    assert picks(srcs, range(3), blocked=["claude"]) == ["codex", "codex", "claude-2"]     # claude-2 keeps its own turns
    assert picks(select([SUB, SUB2], None, "adaptive_swarm"), [0, 1], blocked=["claude"]) == [None, "claude-2"]
    paid = select([SUB, API_SRC], None, "adaptive_swarm")          # a key the user chose to pay with is no such login
    assert picks(paid, [0], blocked=["claude"]) == ["claude-api"]


def test_a_codex_login_runs_one_session_at_a_time():
    assert CODEX.max_parallel == 1 and SUB.max_parallel is API_SRC.max_parallel is None
    with pytest.raises(SourceError, match="--name"):
        build(kind="subscription", agent="codex", model="m", max_parallel=2)
    assert build(kind="api", agent="codex", model="m", max_parallel=3).max_parallel == 3


def test_every_kind_of_agent_gets_a_turn_before_a_second_login_of_one():
    late = select([SUB, SUB2, CODEX], None, "adaptive_swarm")            # Codex was connected last
    assert picks(late, range(4)) == ["claude", "codex", "claude-2", "claude"]


def test_work_is_checked_by_another_kind_of_agent_if_one_is_free():
    def check(srcs, maker, blocked=(), running=None):
        got = choose(srcs, "work", 1, set(blocked), running or {}, other_than=maker)
        return got and got.name
    logins = select([SUB, SUB2, CODEX], None, "adaptive_swarm")
    assert check(logins, "claude") == check(logins, "claude-2") == "codex" and check(logins, "codex") in ("claude", "claude-2")
    assert check(logins, "claude", blocked=["codex"]) == "claude-2" and check(logins, "claude", running={"codex": 1}) == "claude"
    assert check(select([SUB], None, "adaptive_swarm"), "claude") == "claude"
    paid = select([SUB, replace(API_SRC, name="codex-api", agent="codex")], None, "adaptive_swarm")
    assert choose(paid, "work", 0, set(), {}, other_than="claude").name == "claude"      # not for money


def test_choose_respects_roles():
    srcs = select([SUB, CODEX, OLLAMA], ["plan=claude", "plan=ollama", "work=codex"], "planning_team")
    assert picks(srcs, range(3), role="plan") == ["claude", "ollama", "claude"]
    assert picks(srcs, range(3)) == ["codex"] * 3
    assert picks(srcs, [0], blocked=["codex"]) == [None]       # never a source the user did not allow


@pytest.mark.parametrize("have,wanted,strategy", [
    ([], None, "restarted_solo"), ([SUB], ["nope"], "restarted_solo"), ([SUB], ["boss=claude"], "restarted_solo"),
    ([SUB], ["plan=claude"], "planning_team"), ([SUB, CODEX], ["claude", "plan=codex"], "adaptive_swarm"),
])
def test_bad_selections_are_refused(have, wanted, strategy):
    with pytest.raises(SourceError):
        select(have, wanted, strategy)


@pytest.mark.parametrize("text,reason", [
    ("success: You've hit your session limit · resets 3pm", "usage_limit"),
    ("You've hit your usage limit. Upgrade to Pro", "usage_limit"),
    ("Not logged in · Please run /login", "login_expired"),
    ("OAuth token has expired", "login_expired"),
    ("stream disconnected before completion", None),
])
def test_block_reason(text, reason):
    assert block_reason(CliResult(False, {}, text), "completed", 1) == reason
    assert block_reason(CliResult(True, {}, text), "completed", 0) is None
    assert block_reason(CliResult(False, {}, text), "timeout", 124) is None


@pytest.mark.parametrize("text,no", [
    ("error: There's an issue with the selected model (claude-x). It may not exist or you may not have access to it.", True),
    ("The 'gpt-9' model is not supported when using Codex with a ChatGPT account.", True),
    ("You've hit your usage limit. Upgrade to Pro", False), ("The model of the shop is wrong", False), ("stream disconnected", False),
])
def test_a_refused_model(text, no):
    assert sources.refused_model(CliResult(False, {}, text), "completed", 1) is no
    assert not sources.refused_model(CliResult(True, {}, text), "completed", 0)


def test_of_kind_waits_for_a_busy_login_and_goes_elsewhere_from_a_blocked_one():
    srcs = select([SUB, SUB2, CODEX, API_SRC], None, "independent_branches")

    def got(kind, blocked=(), running=None, of=srcs):
        s = sources.of_kind(of, kind, "work", 0, set(blocked), running or {})
        return s and s.name
    assert got("codex") == "codex" and got("claude-api") == "claude-api"
    assert got("codex", running={"codex": 1}) is None                       # it is what was asked for, so it is waited for
    assert got("codex", blocked=["codex"]) in ("claude", "claude-2")
    assert got("claude", blocked=["claude", "claude-2"]) == "codex"
    assert got("codex", blocked=["codex"], of=select([CODEX, API_SRC], None, "independent_branches")) is None      # never for money


# ---- storage ----

def test_limits_that_were_a_default_go_once(db):
    db.execute("DELETE FROM sources")
    for s in (SUB, SUB2, API_SRC, CODEX, OLLAMA):
        sources.save(db, replace(s, max_parallel={"claude": 2, "claude-2": 3, "claude-api": 4}.get(s.name, 1)))
    db.execute("ALTER TABLE sources ALTER COLUMN max_parallel SET NOT NULL")
    apply_schema(db)
    assert {s.name: s.max_parallel for s in sources.list_all(db)} == {"claude": None, "claude-2": 3, "claude-api": None, "codex": 1, "ollama": 1}
    sources.save(db, replace(SUB, max_parallel=2))
    apply_schema(db)
    assert sources.get(db, "claude").max_parallel == 2                      # a limit the person set stays


def test_a_refused_model_is_remembered_until_it_works_or_the_login_changes(db):
    sources.save(db, SUB)
    for _ in range(2):
        sources.refuse_model(db, "claude", "x")
    assert sources.refused(db)["claude"] == ["x"]
    sources.allow_model(db, "claude", "x")
    assert sources.refused(db)["claude"] == []
    sources.refuse_model(db, "claude", "x")
    sources.save(db, SUB)
    assert sources.refused(db)["claude"] == []


def test_save_update_and_several_logins(db, now):
    sources.save(db, SUB)
    metering.record_throttle(db, SUB.supplier, now + timedelta(hours=1), None)
    sources.save(db, build(kind="subscription", agent="claude", model="other"))       # logged in again
    assert [s.model for s in sources.list_all(db)] == ["other"]
    assert metering.throttled_until(db, SUB.supplier, now) is None
    sources.save(db, SUB2)
    metering.record_throttle(db, SUB.supplier, now + timedelta(hours=1), None)
    both = select(sources.list_all(db), None, "independent_branches")
    assert sources.blocked_names(db, both, now) == {"claude"}                  # each login has its own limit
    with pytest.raises(SourceConflict):
        sources.save(db, build(**{**LOCAL, "name": "claude"}))


def test_a_login_from_before_sessions_had_names_is_kept(db):
    """There was one volume for each CLI, whatever the source was called."""
    sources.save(db, replace(build(kind="subscription", agent="claude", model="m", name="work"), supplier=SUB.supplier))
    sources.save(db, build(kind="subscription", agent="claude", model="other", name="work"))
    s = sources.get(db, "work")
    assert s.model == "other" and sources.login_volume("abc", s.supplier) == "swarm-login-abc-claude"
    with pytest.raises(SourceConflict, match="work"):
        sources.save(db, SUB)                       # its volume is taken
    sources.save(db, SUB2)
    assert sources.login_volume("abc", SUB2.supplier) == "swarm-login-abc-claude-claude-2"


def test_schema_update_from_one_login_per_cli(db):
    db.execute("DROP INDEX sources_login")
    db.execute("CREATE UNIQUE INDEX sources_one_subscription ON sources (agent) WHERE kind = 'subscription'")
    sources.save(db, CODEX)
    db.execute("UPDATE sources SET max_parallel = 2")
    apply_schema(db)
    apply_schema(db)
    assert sources.get(db, "codex").max_parallel == 1
    sources.save(db, build(kind="subscription", agent="codex", model="m", name="codex-2"))


def make_job(db, task, now, srcs, strategy="independent_branches", **settings):  # noqa: F811
    chosen = select(srcs, None, strategy)
    spec = JobSpec(tenant="local", task_digest=task.digest, agent=sources.common(s.agent for s in chosen),
                   auth_mode=sources.common(s.auth_mode for s in chosen), rate_card_version="v1",
                   cap_micros=5_000_000, grading_reserve_micros=1_000_000, deadline=now + timedelta(hours=4),
                   idempotency_key=uuid4().hex, strategy=strategy, task_path=str(task.root),
                   settings={"max_sessions": 4, "session_timeout_s": 600, **settings,
                             "sources": sources.snapshot(chosen)})
    return create_job(db, spec, now)[0]


def test_source_in_use_cannot_be_removed_or_repointed(db, now, bugfix):  # noqa: F811
    sources.save(db, OLLAMA)
    make_job(db, bugfix, now, [OLLAMA])
    with pytest.raises(SourceConflict):
        sources.remove(db, "ollama")
    with pytest.raises(SourceConflict):
        sources.save(db, build(**{**LOCAL, "model": "other"}))
    sources.save(db, build(**LOCAL, max_parallel=2))
    assert sources.remove(db, "unknown") is None


def test_mixed_needs_sources(db, now, bugfix):  # noqa: F811
    with pytest.raises(jobs.InvalidJob):
        create_job(db, JobSpec("t1", bugfix.digest, "mixed", "api", "v1", 5_000_000, 1_000_000,
                               now + timedelta(hours=1), "k"), now)


# ---- agents ----

def test_login_runs_never_carry_a_token():
    kw = dict(gateway_url=None, lease_token=None, owner_token=None, timeout_s=60, max_turns=5)
    c = build_run("claude", "owner_subscription", "p", "m", login=True, **kw)
    assert c.env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == "/login" and "CLAUDE_CODE_OAUTH_TOKEN" not in c.env
    x = build_run("codex", "owner_subscription", "p", "m", login=True, **kw)
    assert x.links == {"/home/runner/.codex/auth.json": "/login/auth.json"} and list(x.files) == [
        "/home/runner/.codex/config.toml"]
    with pytest.raises(ValueError):
        build_run("claude", "owner_subscription", "p", "m", login=True, **{**kw, "owner_token": "t"})
    with pytest.raises(ValueError):
        build_run("claude", "api", "p", "m", login=True, **{**kw, "gateway_url": "http://g", "lease_token": "t"})


# ---- API ----

@pytest.fixture
def client(make_client):  # noqa: F811
    return make_client(instance="abc")


def add(db, *srcs):
    for s in srcs:
        sources.save(db, s)


def test_api_connect_list_disconnect(client, db):
    r = client.post("/sources", json={**LOCAL, "max_parallel": 2})
    assert r.status_code == 200 and r.json()["max_parallel"] == 2 and r.json()["key_loaded"]
    assert client.post("/sources", json={"kind": "api", "agent": "claude"}).json()["name"] == "claude-api"
    out = client.get("/sources").json()
    assert [s["name"] for s in out["sources"]] == ["ollama", "claude-api"]
    assert client.post("/sources", json={**LOCAL, "key_env": "SWARM_X"}).status_code == 400
    assert client.delete("/sources/ollama").json() == {"name": "ollama", "login_volume": None}
    assert client.delete("/sources/ollama").status_code == 404


def test_api_subscription_must_be_logged_in(make_client, db, home):  # noqa: F811
    from fastapi.testclient import TestClient

    from swarm.api import create_app
    from swarm.config import Settings
    from tests.conftest import TEST_DATABASE_URL

    cfg, asked = make_client(instance="abc").app.state.config, []
    for answer, status in ((False, 400), (True, 200)):
        app = create_app(Settings(TEST_DATABASE_URL, home), config=cfg, image_exists=lambda i: True,
                         logged_in=lambda *a: asked.append(a) or answer)
        c = TestClient(app, base_url="http://127.0.0.1:8700", headers={"Authorization": f"Bearer {cfg.api_token}"})
        r = c.post("/sources", json={"kind": "subscription", "agent": "claude"})
        assert r.status_code == status, r.text
    assert asked[0][:2] == ("claude", "swarm-login-abc-claude")
    models = {k: c.post("/sources", json={"kind": k, "agent": "codex"}).json()["model"] for k in ("subscription", "api")}
    assert models == {"subscription": cfg.subscription_models["codex"], "api": cfg.default_models["codex"]}
    assert len(set(models.values())) == 2       # a ChatGPT plan does not offer the API's default
    assert c.delete("/sources/claude").json()["login_volume"] == "swarm-login-abc-claude"


def test_api_several_logins(make_client, db, home):  # noqa: F811
    from fastapi.testclient import TestClient

    from swarm.api import create_app
    from swarm.config import Settings

    cfg, stored = make_client(instance="abc").app.state.config, {"swarm-login-abc-codex-codex-2"}
    app = create_app(Settings(TEST_DATABASE_URL, home), config=cfg, image_exists=lambda i: True,
                     logged_in=lambda agent, volume, image: volume in stored)
    c = TestClient(app, base_url="http://127.0.0.1:8700", headers={"Authorization": f"Bearer {cfg.api_token}"})
    where = c.get("/logins/codex", params={"name": "codex-2"}).json()
    assert where == {"name": "codex-2", "volume": "swarm-login-abc-codex-codex-2", "image": cfg.agent_image}
    assert c.get("/logins/codex").json()["volume"] == "swarm-login-abc-codex"
    two = {"kind": "subscription", "agent": "codex", "name": "codex-2"}
    assert c.post("/sources", json=two).status_code == 200
    r = c.post("/sources", json={**two, "name": "codex"})
    assert r.status_code == 400 and "connect codex`" in r.json()["detail"]
    r = c.post("/sources", json={**two, "name": "codex-3"})
    assert "connect codex --name codex-3`" in r.json()["detail"]
    assert c.post("/sources/codex-2/check").json() == {"name": "codex-2", "logged_in": True}
    stored.clear()
    assert c.post("/sources/codex-2/check").json()["logged_in"] is False
    add(db, OLLAMA)
    assert c.post("/sources/ollama/check").status_code == 400
    assert c.post("/sources/nope/check").status_code == 404
    # refused before the user signs in for nothing
    assert c.get("/logins/codex", params={"name": "ollama"}).status_code == 409
    assert c.get("/logins/codex", params={"name": "Bad Name"}).status_code == 400
    assert c.get("/logins/gemini").status_code == 400
    assert c.delete("/sources/codex-2").json()["login_volume"] == "swarm-login-abc-codex-codex-2"


def submit(client, task, **kw):  # noqa: F811
    b = body(task, **kw)
    del b["agent"], b["auth_mode"]
    return client.post("/jobs", json=b)


def test_submit_uses_every_source_by_default(client, db, task, rate_file):  # noqa: F811
    assert "nothing is connected" in submit(client, task).json()["detail"]
    add(db, SUB, OLLAMA)
    r = submit(client, task, strategy="independent_branches", idempotency_key="k")
    assert r.status_code == 200, r.text
    job = jobs.get_job(db, r.json()["job_id"])
    assert (job["agent"], job["auth_mode"], job["model"]) == ("mixed", "mixed", None)
    assert [s["name"] for s in job["settings"]["sources"]] == ["claude", "ollama"]
    rate = metering.load_rate(db, rate_file.version, OLLAMA.supplier, "qwen")
    assert rate.input_per_mtok == rate.output_per_mtok == 0
    assert submit(client, task, strategy="independent_branches", idempotency_key="k").json()["created"] is False
    status = client.get(f"/jobs/{r.json()['job_id']}").json()
    assert [(s["name"], s["blocked"]) for s in status["sources"]] == [("claude", False), ("ollama", False)]


def test_submit_source_errors(client, db, task):  # noqa: F811
    add(db, SUB, build(**{**LOCAL, "name": "paid", "base_url": "https://x.example/v1", "key_env": "MY_KEY",
                          "input_per_mtok": 1, "output_per_mtok": 1}))
    for kw, text in (({"sources": ["nope"]}, "no connected source"), ({"model": "x"}, "go with an agent"),
                     ({"sources": ["paid"]}, "MY_KEY")):
        r = submit(client, task, **kw)
        assert r.status_code == 400 and text in r.json()["detail"], r.text
    assert client.post("/jobs", json=body(task, sources=["claude"])).status_code == 400
    assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0


# ---- CLI ----

def test_cli_connect_endpoint_and_submit(api, db, task, monkeypatch):  # noqa: F811
    """With --base-url (here another machine's Ollama) nothing is prepared or checked."""
    monkeypatch.setattr(cli, "_probe", lambda s: None)
    monkeypatch.setattr(ollama, "prepare", None)
    url = "http://10.0.0.2:11434/v1"
    r = swarm_cli("connect", "ollama", "--model", "qwen", "--context", "32768", "--base-url", url)
    assert r.exit_code == 0 and "connected ollama: codex with model qwen, up to 1 at once" in r.output, r.output
    assert sources.get(db, "ollama").base_url == url
    assert "ready" in swarm_cli("sources").output
    r = swarm_cli("submit", task.root, "--source", "ollama")
    assert r.exit_code == 0, r.output
    assert "source   ollama: codex qwen" in swarm_cli("status", r.output.split()[1]).output
    r = swarm_cli("disconnect", "ollama")
    assert r.exit_code == 1 and "has not finished" in r.output
    assert swarm_cli("connect", "gemini").exit_code == 1
    assert swarm_cli("connect", "ollama", "--api", "--model", "x").exit_code == 1


@pytest.fixture
def local(api, monkeypatch):  # noqa: F811
    fake = FakeOllama(installed={"gpt-oss:20b": 14_000_000_000, "mistral:latest": 4_000_000_000})
    with serve(fake) as url:
        monkeypatch.setenv("SWARM_OLLAMA_URL", url)
        fake.url = url
        yield fake


def test_cli_connect_ollama_prepares_the_model(local, db):
    r = swarm_cli("connect", "ollama", "--model", "gpt-oss:20b")
    assert r.exit_code == 0 and "not tested by us" in r.output, r.output
    s, = sources.list_all(db)
    assert (s.name, s.model, s.base_url, s.context_window, s.max_parallel) == (
        "gpt-oss-20b", "pebble-gpt-oss-20b-64k", f"{local.url}/v1", 65_536, 1)
    local.gpu_share = 0.5
    r = swarm_cli("connect", "ollama", "--model", "mistral", "--context", "32768", "--name", "m", "--parallel", "2")
    assert r.exit_code == 0 and "50%" in r.output, r.output
    s = sources.get(db, "m")
    assert (s.model, s.context_window, s.max_parallel) == ("pebble-mistral-latest-32k", 32_768, 2)
    r = swarm_cli("disconnect", "gpt-oss-20b")
    assert "ollama rm pebble-gpt-oss-20b-64k gpt-oss:20b" in r.output
    assert "ollama rm pebble-mistral-latest-32k mistral:latest" in swarm_cli("disconnect", "m").output


def test_cli_connect_ollama_tested_model(local, monkeypatch):
    monkeypatch.setattr(models, "catalog", lambda: [models.Model("gpt-oss:20b", "", "", "", 1, 1, "7 of 9 on an M4")])
    r = swarm_cli("connect", "ollama", "--model", "gpt-oss:20b")
    assert r.exit_code == 0 and "7 of 9 on an M4" in r.output and "not tested" not in r.output


def test_cli_connect_ollama_failures_connect_nothing(local, db):
    for args, says in ((["--model", "nope"], "ollama pull nope"), ([], "--model"),
                       (["--model", "mistral", "--context", "10"], "8192")):
        r = swarm_cli("connect", "ollama", *args)
        assert r.exit_code == 1 and says in r.output, r.output
    local.answers = ["words"]
    r = swarm_cli("connect", "ollama", "--model", "mistral")
    assert r.exit_code == 1 and "tool call" in r.output and sources.list_all(db) == []


def test_cli_connect_ollama_does_not_replace_another_model(local, db, task):  # noqa: F811
    assert swarm_cli("connect", "ollama", "--model", "mistral").exit_code == 0
    assert swarm_cli("connect", "ollama", "--model", "GPT-OSS:20b").exit_code == 0      # in our list's spelling
    assert [s.name for s in sources.list_all(db)] == [models.source_name("mistral"), "gpt-oss-20b"]
    local.installed["llama3:latest"] = 1
    assert swarm_cli("connect", "ollama", "--model", "llama3", "--name", "mine").exit_code == 0
    assert swarm_cli("connect", "ollama", "--model", "llama3").exit_code == 0           # already there as `mine`
    assert len(sources.list_all(db)) == 3
    sources.save(db, API_SRC)
    r = swarm_cli("submit", task.root, "--source", "gpt-oss-20b")
    job_id, local.checks = r.output.split()[1], 0
    r = swarm_cli("connect", "ollama", "--model", "gpt-oss:20b", "--context", "32768")
    assert r.exit_code == 1 and job_id in r.output and "--name" in r.output
    r = swarm_cli("connect", "ollama", "--model", "mistral", "--name", API_SRC.name)
    assert r.exit_code == 1 and "already exists" in r.output
    assert local.checks == 0            # refused before the model was loaded


@pytest.mark.parametrize("as_app, says, not_says", [
    (False, "`ollama pull TAG`, then `uv run swarm connect ollama --model TAG`", "pebble-swarm"),
    (True, "`uv run pebble-swarm setup`", "ollama pull")])
def test_hints_name_the_app_that_is_running(local, db, monkeypatch, as_app, says, not_says):
    monkeypatch.setattr(config, "AS_APP", as_app)
    monkeypatch.setenv("SWARM_DATABASE_URL", TEST_DATABASE_URL)
    for args in (["sources"], ["connect", "ollama"]):
        out = swarm_cli(*args).output
        assert says in out and not_says not in out, out


def test_cli_disconnect_says_how_to_free_the_disk_only_for_our_models(local, db, monkeypatch):
    for name, model in (("a", "pebble-mistral-latest-64k"), ("b", "pebble-mistral-latest-64k"), ("c", "qwen")):
        sources.save(db, build(**{**LOCAL, "name": name, "model": model, "context_window": 65_536}))
    assert "ollama rm" not in swarm_cli("disconnect", "c").output
    assert "ollama rm" not in swarm_cli("disconnect", "a").output       # b still uses it
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")          # Ollama is not running
    r = swarm_cli("disconnect", "b")
    assert r.exit_code == 0 and "ollama rm pebble-mistral-latest-64k" in r.output and "made from" in r.output


def test_cli_subscription_login(api, db, monkeypatch):  # noqa: F811
    ran, codes = [], [0, 1]
    monkeypatch.setattr(cli, "run_command",
                        lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, codes.pop(0)))
    r = swarm_cli("connect", "claude")
    assert r.exit_code == 1 and "nothing was connected" in r.output and sources.list_all(db) == []
    assert ran[1][:4] == ["docker", "run", "--rm", "-it"] and ran[1][-1] == "claude auth login"
    sources.save(db, SUB)
    codes[:] = [0]
    assert "login was deleted" in swarm_cli("disconnect", "claude").output
    assert ran[-1][:3] == ["docker", "volume", "rm"] and ran[-1][3].endswith("-claude")


def test_cli_second_login(api, db, monkeypatch):  # noqa: F811
    ran = []
    monkeypatch.setattr(cli, "run_command", lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 1))
    sources.save(db, OLLAMA)
    r = swarm_cli("connect", "claude", "--name", "ollama")
    assert r.exit_code == 1 and "already exists" in r.output and ran == []
    r = swarm_cli("connect", "claude", "--name", "claude-2")
    assert "claude-2" in r.output and any(x.endswith("-claude-claude-2:/login") for x in ran[0])


def test_cli_sources_check(api, db, monkeypatch):  # noqa: F811
    add(db, SUB, OLLAMA)
    real = cli._call
    monkeypatch.setattr(cli, "_call", lambda m, p, **kw: SimpleNamespace(json=lambda: {"logged_in": False})
                        if p.endswith("/check") else real(m, p, **kw))
    lines = swarm_cli("sources", "--check").output.splitlines()
    assert "not signed in" in lines[0] and "connect claude --name claude`" in lines[0] and "ready" in lines[1]
    assert "not signed in" not in swarm_cli("sources").output


def test_login_command_is_the_unmodified_cli():
    assert login_argv("codex", "v", "img")[-1].count(" && codex login --device-auth && ") == 1
    assert "v:/login" in login_argv("claude", "v", "img")


# ---- gateway ----

def endpoint_lease(db, now, bugfix, source):  # noqa: F811
    sources.save(db, source)
    metering.insert_rate(db, "v1", source.supplier, source.model, source.rate)
    job = make_job(db, bugfix, now, [source])
    task_id = jobs.add_task(db, job, "explore", source=source.name)
    return scheduler.dispatch(db, task_id, source.supplier, 1_000_000, now)


@pytest.mark.parametrize("key", [None, "MY_KEY"])
def test_gateway_forwards_to_the_endpoint(db, now, bugfix, gateways, key):  # noqa: F811
    prices = {"key_env": key, "input_per_mtok": 1_000_000, "output_per_mtok": 2_000_000} if key else {}
    d = endpoint_lease(db, now, bugfix, build(**LOCAL, context_window=16_000, **prices))
    gw = gateways(endpoint_keys={"MY_KEY": "endpoint-secret"})
    r = gw.post(O_PATH, {**O_BODY, "model": "qwen"}, d.token, auth="bearer")
    assert r.status_code == 200, r.text
    (req,) = gw.fake.state.requests
    headers = {k.lower(): v for k, v in dict(req["headers"]).items()}
    assert headers.get("authorization") == (f"Bearer endpoint-secret" if key else None)
    assert json.loads(req["body"])["max_output_tokens"] == 4_000           # a quarter of the context window
    row = db.execute("SELECT cost_micros, estimated FROM usage_events").fetchone()
    assert (row["cost_micros"] > 0) == bool(key) and not row["estimated"]


def test_gateway_endpoint_refusals(db, now, bugfix, gateways):  # noqa: F811
    d = endpoint_lease(db, now, bugfix, build(**LOCAL, key_env="MY_KEY", input_per_mtok=1, output_per_mtok=1))
    gw = gateways()
    assert gw.post(O_PATH, {**O_BODY, "model": "qwen"}, d.token).status_code == 503         # key not loaded
    assert gw.post("/anthropic/v1/messages", {}, d.token).status_code == 403
    gw = gateways(endpoint_keys={"MY_KEY": "s"})
    assert gw.post(O_PATH, O_BODY, d.token).status_code == 400                              # another model
    assert gw.fake.state.requests == []


# ---- runner ----

class Sessions:
    """fn(source, nth session on it) -> (patch, CliResult, exit code); None = finished without a patch."""

    def __init__(self, fn):
        self.fn, self.specs, self.order = fn, [], []

    def __call__(self, sandbox, db_url, spec, clock=None, **kw):  # noqa: F811
        from swarm.db import connect
        with connect(db_url) as conn:
            name = conn.execute("SELECT t.source FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.id = %s",
                                (spec.attempt_id,)).fetchone()["source"]
        self.order.append(name)
        self.specs.append((name, spec))
        patch, res, code = self.fn(name, self.order.count(name))
        return SessionResult(patch, spec.handoff, res, code, "completed", 1.0)


OK = CliResult(True, {}, "done")
LIMITED = CliResult(False, {}, "You've hit your session limit · resets 3pm")


@pytest.fixture
def go(db, home, clock, bugfix):  # noqa: F811
    made = []

    def _go(srcs, fn, grader=None, parallel=1, **kw):
        metering.insert_rate(db, "v1", "anthropic", "m1", sources.Rate(1, 1, 1, 1))
        sessions = Sessions(fn)
        runner = new_runner(home, clock, grader or FakeGrader(), sessions, max_parallel=parallel)
        made.append(runner)
        return make_job(db, bugfix, clock(), srcs, **kw), runner, sessions

    yield _go
    for r in made:
        r.close()


def test_branches_alternate_over_sources(db, go, home):  # noqa: F811
    job, runner, s = go([API_SRC, CODEX, OLLAMA], lambda n, i: (BAD, OK, 0))
    run(db, runner, job)
    row, payload = assert_closed(db, job, runner, "no_candidate", home)
    assert s.order == ["claude-api", "codex", "ollama", "claude-api"]
    assert (payload["auth_mode"], payload["agent"]) == ("mixed", "mixed")
    assert [x["name"] for x in payload["sources"]] == ["claude-api", "codex", "ollama"]
    by = dict(s.specs)
    assert by["codex"].network == "bridge" and by["codex"].login_volume == volume_name(runner.instance, "codex")
    assert "SWARM_LEASE_TOKEN" not in by["codex"].run.env
    for name in ("claude-api", "ollama"):
        assert by[name].network == "swarm-internal-test" and by[name].login_volume is None
    suppliers = {r["supplier"] for r in db.execute("SELECT supplier FROM attempts").fetchall()}
    assert {"anthropic", "subscription:codex", OLLAMA.supplier} <= suppliers


def test_limited_subscription_hands_over_to_the_next_source(db, go, home):  # noqa: F811
    job, runner, s = go([SUB, OLLAMA], lambda n, i: (b"", LIMITED, 1) if n == "claude" else (FIX, OK, 0),
                        strategy="restarted_solo")
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    assert s.order == ["claude", "ollama"]
    lost = db.execute("SELECT result FROM attempts WHERE state = 'lost'").fetchone()
    assert lost["result"]["ended_by"] == "usage_limit"


def test_each_session_uses_its_own_login(db, go, home):  # noqa: F811
    job, runner, s = go([SUB, SUB2], lambda n, i: (BAD, OK, 0))
    run(db, runner, job)
    assert_closed(db, job, runner, "no_candidate", home)
    assert {n: spec.login_volume for n, spec in s.specs} == {
        "claude": volume_name(runner.instance, "claude"), "claude-2": volume_name(runner.instance, "claude", "claude-2")}


def test_work_done_before_the_limit_is_kept(db, go, home):  # noqa: F811
    job, runner, s = go([SUB], lambda n, i: (FIX, LIMITED, 1), strategy="restarted_solo")
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)


def test_all_blocked_waits_then_resumes(db, go, clock, home):  # noqa: F811
    job, runner, s = go([SUB], lambda n, i: (b"", LIMITED, 1) if i == 1 else (FIX, OK, 0), strategy="restarted_solo")
    for _ in range(60):
        runner.step()
        runner._wake.wait(0.01)
        runner._wake.clear()
    assert s.order == ["claude"] and store.job_row(db, job)["state"] == "open"
    clock.t = clock() + timedelta(seconds=sources.BLOCK_S + 1)
    run(db, runner, job)
    assert_closed(db, job, runner, "accepted", home)
    assert s.order == ["claude"] * 2


def test_parallel_limit_of_a_source(db, go, home):  # noqa: F811
    import threading
    import time
    live, peak, lock = [0], [0], threading.Lock()

    def fn(name, i):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        with lock:
            live[0] -= 1
        return BAD, OK, 0
    job, runner, s = go([OLLAMA], fn, parallel=4)        # the runner would allow 4, a local model 1
    run(db, runner, job)
    assert_closed(db, job, runner, "no_candidate", home)
    assert len(s.order) == 4 and peak[0] == 1
