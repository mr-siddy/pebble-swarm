"""The web UI's side of the API: browser sign-in, static files, job list and detail."""
from __future__ import annotations

import json
from uuid import UUID

from swarm import jobs, ledger, store
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.views import BaselineRecord
from swarm.webui import CODE_S, SESSION_S, Sessions
from tests.test_api import API_BASE, body, client, home, make_client, rate_file, task  # noqa: F401


# ---- signing in ----

def test_sessions_codes_are_single_use_and_expire():
    t = [0.0]
    s = Sessions(clock=lambda: t[0])
    code = s.new_code()
    token = s.redeem(code)
    assert token and s.valid(token)
    assert s.redeem(code) is None and s.redeem("nope") is None
    assert not s.valid(code) and not s.valid("")
    late = s.new_code()
    t[0] = CODE_S + 1
    assert s.redeem(late) is None
    t[0] = SESSION_S + 1
    assert not s.valid(token)


def test_browser_sign_in(make_client):  # noqa: F811
    cli = make_client()
    browser = cli.__class__(cli.app, base_url=API_BASE)
    origin = {"Origin": API_BASE}
    assert browser.get("/jobs").status_code == 401
    assert browser.post("/ui/codes").status_code == 401
    code = cli.post("/ui/codes").json()["code"]
    # another site cannot use a code, even if it learns one
    assert browser.post("/ui/session", json={"code": code}, headers={"Origin": "http://127.0.0.1:5190"}).status_code == 403
    r = browser.post("/ui/session", json={"code": code}, headers=origin)
    assert r.status_code == 200
    auth = {**origin, "Authorization": f"Bearer {r.json()['token']}"}
    assert browser.get("/jobs", headers=auth).json() == {"jobs": []}
    assert browser.post("/ui/session", json={"code": code}, headers=origin).status_code == 403
    # a browser session cannot mint further sign-ins
    assert browser.post("/ui/codes", headers=auth).status_code == 401
    assert browser.get("/jobs", headers={"Authorization": "Bearer "}).status_code == 401


def test_static_files(make_client, tmp_path):  # noqa: F811
    ui = tmp_path / "dist"
    c = make_client(authed=False, ui_dir=ui)
    assert c.get("/").status_code == 404 and "npm run build" in c.get("/").text
    (ui / "assets").mkdir(parents=True)
    (ui / "index.html").write_text("<p>hi")
    (ui / "assets" / "a.js").write_text("1")
    (tmp_path / "secret").write_text("s")
    r = c.get("/")
    assert r.status_code == 200 and "script-src 'self'" in r.headers["content-security-policy"]
    assert c.get("/assets/a.js").status_code == 200
    for bad in ("/assets/../../secret", "/assets/%2e%2e%2f%2e%2e%2fsecret", "/assets/%2e%2e", "/assets/nope.js", "/assets/"):
        assert c.get(bad).status_code in (401, 404), bad
    assert c.post("/").status_code == 401


# ---- tasks, job list, detail ----

def test_tasks(make_client, task, tmp_path):  # noqa: F811
    got = make_client(task_roots=(task.root.parent,)).get("/tasks").json()["tasks"]
    assert [t["path"] for t in got] == [str(task.root)]
    assert got[0]["kind"] == "bugfix" and got[0]["cap_micros"] == task.defaults.cap_micros


def test_job_list_and_detail(client, db, task, home, now):  # noqa: F811
    old = client.post("/jobs", json=body(task)).json()["job_id"]
    job_id = client.post("/jobs", json=body(task, strategy="adaptive_swarm")).json()["job_id"]
    jid, objects = UUID(job_id), ObjectStore(home / "objects")
    store.record_baseline(db, jid, BaselineRecord(True, 1.5, 3))
    patch, notes = objects.put(b"--- a\n+++ b\n"), objects.put(b"# Notes\ntried x")
    a = dispatch(db, jobs.add_task(db, jid, "explore", source="claude"), "anthropic", 200_000, now)
    call_id = db.execute("INSERT INTO gateway_reservations (job_id, attempt_id, model, worst_case_micros) "
                         "VALUES (%s, %s, 'claude-sonnet-5-5', 50000) RETURNING id", (jid, a.attempt_id)).fetchone()["id"]
    d = client.get(f"/jobs/{job_id}/detail").json()
    assert d["attempts"][0]["state"] == "running" and d["attempts"][0]["ended_at"] is None
    assert d["attempts"][0]["held_micros"] == 200_000 == d["held_micros"]
    assert [c["ended_at"] for c in d["attempts"][0]["calls"]] == [None]
    db.execute("UPDATE gateway_reservations SET settled_at = now() WHERE id = %s", (call_id,))
    db.execute("INSERT INTO usage_events (attempt_id, provider_request_id, model, input_tokens, output_tokens, cost_micros) "
               "VALUES (%s, %s, 'claude-sonnet-5-5', 10, 5, 30000)", (a.attempt_id, str(call_id)))
    ledger.charge(db, jid, a.attempt_id, 30_000, "r1")
    store.put_artifact(db, jid, patch, "patch", [], a.attempt_id)
    store.put_artifact(db, jid, notes, "handoff", [patch], a.attempt_id)
    store.finish_session(db, a.attempt_id, a.epoch, None, patch, notes,
                         {"ended_by": "completed", "cli_ok": True, "summary": "done"}, now)
    store.record_evidence(db, jid, patch, "screen", "pass",
                          {"visible": {"executed": 3, "failures": 0, "stdout": "long output"}}, "ev")
    store.set_state(db, jid, "open", "grading")
    store.open_grade_task(db, jid, patch)
    store.record_evidence(db, jid, patch, "final", "pass", {"hidden": {"passed": True, "leak": "SECRET"}}, "ev")

    d = client.get(f"/jobs/{job_id}/detail").json()
    x = d["attempts"][0]
    assert (x["source"], x["patch_digest"], x["notes"], x["summary"]) == ("claude", patch, "# Notes\ntried x", "done")
    assert len(x["calls"]) == 1 and x["calls"][0]["cost_micros"] == 30_000 and x["calls"][0]["ended_at"]
    assert x["ended_at"] and x["charged_micros"] == 30_000
    assert d["kind"] == "bugfix" and d["frozen_digest"] == patch and d["state"] == "grading"
    assert d["evidence"][0]["stages"] == {"visible": {"executed": 3, "failures": 0}}
    assert d["evidence"][1]["stages"] == {} and "SECRET" not in json.dumps(d)
    topics = [e["topic"] for e in d["events"]]
    assert topics == ["job.created", "job.baseline", "attempt.start", "attempt.succeeded", "job.state"]

    listed = client.get("/jobs").json()["jobs"]
    assert {j["job_id"] for j in listed} == {old, job_id}
    j = next(j for j in listed if j["job_id"] == job_id)
    assert (j["spent_micros"], j["sessions"], j["running_sessions"], j["strategy"]) == (30_000, 1, 0, "adaptive_swarm")
    assert j["name"] == task.root.name
    assert (j["checked"], j["passed"], j["graded"]) == (1, 1, True)
    other = next(j for j in listed if j["job_id"] == old)
    assert (other["checked"], other["passed"], other["graded"]) == (0, 0, None)

    assert client.get(f"/jobs/{job_id}/patches/{patch}").text == "--- a\n+++ b\n"
    assert client.get(f"/jobs/{job_id}/patches/{notes}").status_code == 404   # not a patch
    assert client.get(f"/jobs/{old}/patches/{patch}").status_code == 404      # another job's


def test_grade_private_detail_is_never_returned(client, db, task, home, now):  # noqa: F811
    job_id = client.post("/jobs", json=body(task)).json()["job_id"]
    jid = UUID(job_id)
    store.set_state(db, jid, "open", "grading")
    g = dispatch(db, store.open_grade_task(db, jid, "a" * 64), "grader", 0, now)
    db.execute("UPDATE attempts SET result = %s WHERE id = %s",
               (json.dumps({"private_detail": {"hidden": "SECRET"}, "summary": "SECRET"}), g.attempt_id))
    r = client.get(f"/jobs/{job_id}/detail")
    assert r.status_code == 200 and "SECRET" not in r.text


def test_detail_unknown_job(client):  # noqa: F811
    assert client.get("/jobs/00000000-0000-0000-0000-000000000000/detail").status_code == 404
