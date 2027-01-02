"""Local HTTP API: submit validation, idempotency, status, cancel, result."""
from __future__ import annotations

import tomllib
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from swarm import bill, jobs, ledger, receipts, settlement, store
from swarm.api import ApiConfig, create_app, load_or_create_api_token
from swarm.config import Settings
from swarm.db import connect
from swarm.objects import ObjectStore
from swarm.rates import load_rate_file, seed
from swarm.scheduler import dispatch
from swarm.views import BaselineRecord
from tests.conftest import TEST_DATABASE_URL
from tests.task_factory import bugfix_task

TASK_IMAGE = "swarm-task-python:3"


@pytest.fixture
def task(tmp_path):
    return bugfix_task(tmp_path / "tasks", TASK_IMAGE)[0]


@pytest.fixture
def rate_file(db):
    rf = load_rate_file()
    seed(db, rf)
    return rf


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


API_BASE = "http://127.0.0.1:8700"


@pytest.fixture
def make_client(db, rate_file, home, now):
    """A TestClient over create_app (Host 127.0.0.1:8700); keyword arguments override ApiConfig
    fields. authed=True sends the home's API token on every request."""
    def _make(images=None, authed=True, unreached=None, look=None, **over):
        missing = set(images or ())
        token = load_or_create_api_token(home)
        cfg = dict(home=home, rate_version=rate_file.version, default_models=rate_file.default_models,
                   subscription_models=rate_file.subscription_models,
                   api_key_suppliers=frozenset({"anthropic", "openai"}), owner_token_agents=frozenset(),
                   api_token=token, port=8700)
        cfg.update(over)
        app = create_app(Settings(TEST_DATABASE_URL, home), config=ApiConfig(**cfg),
                         conn_factory=lambda: connect(TEST_DATABASE_URL), clock=lambda: now,
                         image_exists=lambda image: image not in missing, unreached=unreached, look=look)
        headers = {"Authorization": f"Bearer {token}"} if authed else {}
        return TestClient(app, base_url=API_BASE, headers=headers)
    return _make


@pytest.fixture
def client(make_client):
    return make_client()


def body(task, **kw):
    return {"task_path": str(task.root), "agent": "claude", "auth_mode": "api", **kw}


def job_count(db) -> int:
    return db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"]


# ---- submit ----

def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_programs_can_ask_which_version_this_is(client):
    """Requests refuse fields they do not know, so a program has to know before it sends a new one."""
    said = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["version"]
    assert client.get("/healthz").json()["version"] == said


def test_submit_creates_job_with_task_defaults(client, db, task, rate_file, now):
    r = client.post("/jobs", json=body(task, idempotency_key="k1"))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["created"] is True
    job = jobs.get_job(db, out["job_id"])
    assert job["tenant"] == "local" and job["agent"] == "claude" and job["auth_mode"] == "api"
    assert job["model"] == rate_file.default_models["claude"]
    assert job["rate_card_version"] == rate_file.version
    assert job["task_path"] == str(task.root.resolve()) and job["task_digest"] == task.digest
    assert job["cap_micros"] == task.defaults.cap_micros
    assert job["deadline"] == now + timedelta(seconds=task.defaults.ttl_s)
    assert job["settings"]["max_sessions"] == task.defaults.max_sessions
    assert job["settings"]["session_timeout_s"] == task.defaults.session_timeout_s
    assert ledger.committed(db, job["id"]) == job["grading_reserve_micros"] > 0


def test_submit_overrides(client, db, task, now):
    r = client.post("/jobs", json=body(task, agent="codex", model="gpt-5.5", cap_usd="2.5", ttl="10m",
                                       reserve_usd="0.25", max_sessions=2, session_timeout="90s",
                                       grade_micros_per_second=7))
    assert r.status_code == 200, r.text
    job = jobs.get_job(db, r.json()["job_id"])
    assert (job["cap_micros"], job["grading_reserve_micros"]) == (2_500_000, 250_000)
    assert job["deadline"] == now + timedelta(minutes=10)
    assert job["settings"]["max_sessions"] == 2 and job["settings"]["session_timeout_s"] == 90
    assert job["settings"]["grade_micros_per_second"] == 7


def test_idempotency(client, db, task):
    first = client.post("/jobs", json=body(task, idempotency_key="same")).json()
    again = client.post("/jobs", json=body(task, idempotency_key="same"))
    assert again.status_code == 200 and again.json() == {"job_id": first["job_id"], "created": False}
    conflict = client.post("/jobs", json=body(task, idempotency_key="same", cap_usd="3"))
    assert conflict.status_code == 409 and "same" in conflict.json()["detail"]
    other = client.post("/jobs", json=body(task))      # no key: a fresh one is generated
    assert other.json()["created"] is True and other.json()["job_id"] != first["job_id"]
    assert job_count(db) == 2


def test_idempotent_retry_later_keeps_the_job(make_client, db, task, now):
    """A retry with the same key after time passed is the same request (the deadline is not)."""
    first = make_client().post("/jobs", json=body(task, idempotency_key="k")).json()
    later = make_client()
    later.app.state.clock = lambda: now + timedelta(minutes=3)
    r = later.post("/jobs", json=body(task, idempotency_key="k"))
    assert r.status_code == 200 and r.json() == {"job_id": first["job_id"], "created": False}


@pytest.mark.parametrize("change, status, message", [
    ({"agent": "robot"}, 400, "agent"),
    ({"auth_mode": "stolen"}, 400, "auth"),
    ({"task_path": "/nonexistent/task"}, 400, "task"),
    ({"model": "no-such-model"}, 400, "rate card"),
    ({"cap_usd": "0.50", "reserve_usd": "0.50"}, 400, "reserve"),
    ({"cap_usd": "0.51", "reserve_usd": "0.50"}, 400, "headroom"),
    ({"cap_usd": "abc"}, 400, "cap"),
    ({"ttl": "forever"}, 400, "ttl"),
    ({"max_sessions": 0}, 400, "max_sessions"),
    ({"auth_mode": "owner_subscription"}, 400, "owner token"),
])
def test_submit_rejects_before_creating_anything(client, db, task, change, status, message):
    r = client.post("/jobs", json=body(task, **change))
    assert r.status_code == status, r.text
    assert message in r.json()["detail"]
    assert job_count(db) == 0


def test_submit_refuses_api_mode_without_supplier_key(make_client, db, task):
    r = make_client(api_key_suppliers=frozenset({"openai"})).post("/jobs", json=body(task))
    assert r.status_code == 400 and "ANTHROPIC_API_KEY" in r.json()["detail"]
    ok = make_client(api_key_suppliers=frozenset({"openai"})).post("/jobs", json=body(task, agent="codex"))
    assert ok.status_code == 200
    assert job_count(db) == 1


def test_submit_refuses_missing_images(make_client, db, task):
    r = make_client(images={TASK_IMAGE}).post("/jobs", json=body(task))
    assert r.status_code == 400 and TASK_IMAGE in r.json()["detail"]
    r = make_client(images={"swarm-agent:2"}).post("/jobs", json=body(task))
    assert r.status_code == 400 and "swarm-agent:2" in r.json()["detail"]
    assert job_count(db) == 0


def test_owner_subscription_needs_a_token_but_no_rate(make_client, db, task):
    c = make_client(owner_token_agents=frozenset({"claude"}), api_key_suppliers=frozenset())
    r = c.post("/jobs", json=body(task, auth_mode="owner_subscription", model="claude-unpriced-x"))
    assert r.status_code == 200, r.text
    r = c.post("/jobs", json=body(task, agent="codex", auth_mode="owner_subscription"))
    assert r.status_code == 400 and "SWARM_OWNER_TOKEN_CODEX" in r.json()["detail"]


def test_submit_rejects_unknown_fields(client, task):
    assert client.post("/jobs", json=body(task, surprise=1)).status_code == 422


# ---- status ----

def _explore_session(db, job_id, now, patch, verdict, charge):
    job_id = UUID(job_id)
    d = dispatch(db, jobs.add_task(db, job_id, "explore"), "anthropic", 200_000, now)
    ledger.charge(db, job_id, d.attempt_id, charge, "r1")
    store.put_artifact(db, job_id, patch, "patch", [], d.attempt_id)
    store.finish_session(db, d.attempt_id, d.epoch, None, patch, None, {"ended_by": "completed", "cli_ok": True}, now)
    store.record_evidence(db, job_id, patch, "screen", verdict, {"visible": "1/1"}, "ev")
    return d.attempt_id


def test_status_shape(client, db, task, now):
    job_id = client.post("/jobs", json=body(task)).json()["job_id"]
    r = client.get(f"/jobs/{job_id}")
    assert r.status_code == 200
    s = r.json()
    assert s["state"] == "open" and s["outcome"] is None and s["reason"] is None
    assert s["sessions"] == [] and s["best"] is None and s["baseline"] is None
    assert s["cap"] == task.defaults.cap_micros and s["spent"] == 0
    assert s["links"]["result"] == f"/jobs/{job_id}/result"

    store.record_baseline(db, job_id, BaselineRecord(True, 1.5, 1))
    a1 = _explore_session(db, job_id, now, "a" * 64, "rejected:hidden", 30_000)
    a2 = _explore_session(db, job_id, now, "b" * 64, "pass", 40_000)
    s = client.get(f"/jobs/{job_id}").json()
    assert s["baseline"]["ok"] is True
    assert [x["attempt_id"] for x in s["sessions"]] == [str(a1), str(a2)]
    assert s["sessions"][1]["screen_verdict"] == "pass" and s["sessions"][1]["cost_micros"] == 40_000
    assert s["best"]["attempt_id"] == str(a2) and s["best"]["patch_digest"] == "b" * 64
    assert s["best"]["screen_verdict"] == "pass"
    assert s["spent"] == s["charged_micros"] == 70_000
    assert s["committed_micros"] == ledger.committed(db, job_id)


def test_status_unknown_and_malformed(client):
    assert client.get("/jobs/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/jobs/not-a-uuid").status_code == 404


# ---- cancel ----

def test_cancel(client, db, task):
    job_id = client.post("/jobs", json=body(task)).json()["job_id"]
    r = client.post(f"/jobs/{job_id}/cancel")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert jobs.get_job(db, job_id)["cancel_requested_at"] is not None
    assert client.get(f"/jobs/{job_id}").json()["cancel_requested"] is True
    assert client.post("/jobs/00000000-0000-0000-0000-000000000000/cancel").status_code == 404


# ---- result ----

def close_with_bundle(db, job_id, task, home):
    """Settle and close a job the way the runner does: bill, signed receipt, bundle, close."""
    job_id = UUID(job_id)
    assert store.set_state(db, job_id, "open", "settling")
    settlement.release_all(db, job_id)
    the_bill = bill.itemise(db, job_id)
    payload = receipts.build_payload(job=store.job_row(db, job_id), task=task, image_digest="sha256:x",
                                     candidate_digest=None, evaluator_version=None, grade=None, bill=the_bill,
                                     outcome="no_candidate", reason="test", timestamps={})
    signed = receipts.sign(receipts.load_or_create_key(home), payload)
    receipts.write_bundle(home / "results" / str(job_id), signed, None, the_bill, None, task)
    assert settlement.close(db, job_id, "no_candidate", "test", signed)
    return signed


def test_result_404_until_closed_then_bundle(client, db, task, home):
    job_id = client.post("/jobs", json=body(task)).json()["job_id"]
    r = client.get(f"/jobs/{job_id}/result")
    assert r.status_code == 404 and "open" in r.json()["detail"]
    signed = close_with_bundle(db, job_id, task, home)
    r = client.get(f"/jobs/{job_id}/result")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["outcome"] == "no_candidate"
    assert Path(out["bundle_path"]) == home / "results" / job_id
    assert receipts.SignedReceipt.from_dict(out["receipt"]) == signed
    assert receipts.verify_bundle(Path(out["bundle_path"]), public_key=signed.public_key) == []
    s = client.get(f"/jobs/{job_id}").json()
    assert s["state"] == "closed" and s["outcome"] == "no_candidate" and s["reason"] == "test"
    assert client.post(f"/jobs/{job_id}/cancel").status_code == 409


def test_submit_strategy(client, db, task):
    default = task.defaults.max_sessions
    for name, sessions in (("restarted_solo", default), ("independent_branches", max(4, default)),
                           ("planning_team", 4 + default), ("adaptive_swarm", max(8, default))):
        r = client.post("/jobs", json=body(task, strategy=name))
        assert r.status_code == 200, r.text
        job = jobs.get_job(db, r.json()["job_id"])
        assert (job["strategy"], job["settings"]["max_sessions"]) == (name, sessions)
        assert client.get(f"/jobs/{r.json()['job_id']}").json()["strategy"] == name
    assert client.post("/jobs", json=body(task, strategy="magic")).status_code == 400
    r = client.post("/jobs", json=body(task, strategy="planning_team", max_sessions=1))
    assert r.status_code == 400 and "max_sessions" in r.json()["detail"]
