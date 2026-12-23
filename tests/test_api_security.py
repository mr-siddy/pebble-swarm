"""Local API abuse: DNS rebinding, cross-site requests, the bearer token,
Content-Type, bounds and task roots. Regression tests for probes1d/test_probe_api.py."""
from __future__ import annotations

import json
import os
import stat

import pytest

from swarm import api
from tests.test_api import body, client, home, job_count, make_client, rate_file, task  # noqa: F401 - fixtures


def _raw(task, **kw) -> bytes:   # noqa: F811
    return json.dumps(body(task, **kw)).encode()


# ---- Host / Origin (DNS rebinding, CSRF) ----

def test_A1_rebound_host_is_refused(client, db, task):  # noqa: F811
    """DNS rebinding: a page at attacker.example:8700 rebound to 127.0.0.1 sends a foreign Host."""
    r = client.post("/jobs", content=_raw(task),
                    headers={"Host": "attacker.example:8700", "Content-Type": "application/json"})
    assert r.status_code == 421
    r = client.post("/jobs", content=_raw(task), headers={
        "Host": "attacker.example:8700", "Origin": "http://attacker.example:8700",
        "Content-Type": "application/json"})
    assert r.status_code == 421
    assert job_count(db) == 0


def test_A2_rebound_host_refused_even_on_healthz(client):  # noqa: F811
    assert client.get("/healthz", headers={"Host": "rebind.attacker.example"}).status_code == 421
    assert client.get("/healthz", headers={"Host": "127.0.0.1:9999"}).status_code == 421   # wrong port
    for host in ("127.0.0.1:8700", "localhost:8700", "[::1]:8700", "LOCALHOST:8700"):
        assert client.get("/healthz", headers={"Host": host}).status_code == 200, host


def test_cross_origin_requests_are_refused(client, db, task):  # noqa: F811
    for origin in ("http://attacker.example", "null", "http://127.0.0.1:9999", "https://127.0.0.1:8700"):
        r = client.post("/jobs", json=body(task), headers={"Origin": origin})
        assert r.status_code == 403, origin
    assert job_count(db) == 0
    r = client.post("/jobs", json=body(task), headers={"Origin": "http://localhost:8700"})
    assert r.status_code == 200, r.text


def test_A3_cross_site_cancel_is_refused(client, db, task):  # noqa: F811
    jid = client.post("/jobs", json=body(task)).json()["job_id"]
    r = client.post(f"/jobs/{jid}/cancel", headers={"Origin": "http://attacker.example"})
    assert r.status_code == 403
    assert db.execute("SELECT cancel_requested_at FROM jobs").fetchone()["cancel_requested_at"] is None


# ---- Content-Type ----

@pytest.mark.parametrize("ctype", [None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"])
def test_A0_bodies_must_be_json(client, db, task, ctype):  # noqa: F811
    headers = {"Content-Type": ctype} if ctype else {}
    r = client.post("/jobs", content=_raw(task), headers=headers)
    assert r.status_code == 415, (ctype, r.status_code, r.text)
    assert job_count(db) == 0
    ok = client.post("/jobs", content=_raw(task), headers={"Content-Type": "application/json; charset=utf-8"})
    assert ok.status_code == 200, ok.text


# ---- bearer token ----

def test_every_endpoint_but_healthz_needs_the_token(make_client, db, task):  # noqa: F811
    anon = make_client(authed=False)
    assert anon.get("/healthz").status_code == 200
    jid = make_client().post("/jobs", json=body(task)).json()["job_id"]
    for method, path in (("POST", "/jobs"), ("GET", f"/jobs/{jid}"), ("POST", f"/jobs/{jid}/cancel"),
                         ("GET", f"/jobs/{jid}/result"), ("GET", "/nope")):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic x"}):
            r = anon.request(method, path, json=body(task) if path == "/jobs" else None, headers=headers)
            assert r.status_code == 401, (method, path, headers, r.status_code)
            assert r.headers["www-authenticate"] == "Bearer"
    assert job_count(db) == 1


def test_create_app_refuses_an_empty_token(make_client):  # noqa: F811
    with pytest.raises(ValueError, match="api_token"):
        make_client(api_token="")


def test_token_file_is_created_once_with_private_modes(tmp_path):
    home = tmp_path / "h"
    token = api.load_or_create_api_token(home)
    assert len(token) >= 43 and "=" not in token
    path = home / "api-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert api.load_or_create_api_token(home) == token == api.read_api_token(home)
    os.chmod(path, 0o644)
    api.load_or_create_api_token(home)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert api.read_api_token(tmp_path / "nowhere") is None
    assert api.load_or_create_api_token(tmp_path / "other") != token


# ---- bounds (M7 and caps) ----

def test_A4_huge_integer_ttl_is_a_400_not_a_500(client, db, task):  # noqa: F811
    for ttl in (10**12, 10**30, "99999999999h"):
        r = client.post("/jobs", json=body(task, ttl=ttl))
        assert r.status_code == 400 and "ttl" in r.json()["detail"], (ttl, r.text)
    assert job_count(db) == 0


def test_A5_huge_session_values_are_refused(client, db, task):  # noqa: F811
    for kw, word in (({"session_timeout": 10**9}, "session_timeout"), ({"idle_timeout": 10**9}, "idle_timeout"),
                     ({"max_sessions": 10**6}, "max_sessions"), ({"max_turns": 10**6}, "max_turns"),
                     ({"grade_micros_per_second": 10**30}, "grade_micros_per_second"),
                     ({"cap_usd": "100000"}, "cap")):
        r = client.post("/jobs", json=body(task, **kw))
        assert r.status_code == 400 and word in r.json()["detail"], (kw, r.text)
    assert job_count(db) == 0


@pytest.mark.parametrize("kw, ok", [
    ({"cap_usd": "50"}, True), ({"cap_usd": "50.000001"}, False),
    ({"ttl": "168h"}, True), ({"ttl": 7 * 86400 + 1}, False),
    ({"ttl": "3h", "session_timeout": "2h"}, True), ({"ttl": "3h", "session_timeout": 7201}, False),
    ({"ttl": "10m", "session_timeout": "11m"}, False),                       # session_timeout <= ttl
    ({"session_timeout": "5m", "idle_timeout": "5m"}, True), ({"session_timeout": "5m", "idle_timeout": 301}, False),
    ({"max_sessions": 50}, True), ({"max_sessions": 51}, False),
    ({"max_turns": 500}, True), ({"max_turns": 501}, False), ({"max_turns": 0}, False),
    ({"cap_usd": "1", "reserve_usd": "1"}, False),                           # reserve < cap
])
def test_bounds_edges(client, task, kw, ok):  # noqa: F811
    r = client.post("/jobs", json=body(task, **kw))
    assert (r.status_code == 200) is ok, (kw, r.status_code, r.text)


def test_bounds_apply_to_task_defaults_and_are_configurable(make_client, db, task):  # noqa: F811
    tight = api.Limits(max_cap_micros=100_000, max_sessions=1)
    r = make_client(limits=tight).post("/jobs", json=body(task))        # the task's default cap is above $0.10
    assert r.status_code == 400 and "cap" in r.json()["detail"]
    r = make_client(limits=tight).post("/jobs", json=body(task, cap_usd="0.1", reserve_usd="0.01"))
    assert r.status_code == 400 and "max_sessions" in r.json()["detail"]
    assert job_count(db) == 0


def test_limits_from_env():
    assert api.limits_from_env({}) == api.Limits()
    lim = api.limits_from_env({"SWARM_MAX_CAP_USD": "5", "SWARM_MAX_TTL": "12h", "SWARM_MAX_SESSION_TIMEOUT": "900",
                               "SWARM_MAX_SESSIONS": "3", "SWARM_MAX_TURNS": "40"})
    assert lim == api.Limits(5_000_000, 12 * 3600, 900, 3, 40)


# ---- task roots ----

def test_task_roots_confine_task_paths(make_client, db, task, tmp_path):  # noqa: F811
    root = task.root.parent
    assert make_client(task_roots=(root,)).post("/jobs", json=body(task)).status_code == 200
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    r = make_client(task_roots=(elsewhere,)).post("/jobs", json=body(task))
    assert r.status_code == 400 and "task root" in r.json()["detail"]
    link = elsewhere / "escape"                     # a symlink inside the root pointing out of it
    link.symlink_to(task.root, target_is_directory=True)
    r = make_client(task_roots=(elsewhere,)).post("/jobs", json={**body(task), "task_path": str(link)})
    assert r.status_code == 400 and "task root" in r.json()["detail"]
    assert api.task_roots_from_env({"SWARM_TASK_ROOTS": "/a:/b/c:"}) == (api.Path("/a"), api.Path("/b/c"))
    assert job_count(db) == 1
