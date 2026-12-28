"""GET /world: every swarm with its agents, for the graph (no containers here)."""
from __future__ import annotations

import json
from uuid import UUID

from swarm import detail, experiments, jobs, store
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.views import BaselineRecord
from tests.task_factory import diff_for
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401
from tests.test_chats import finish, new_chat, src  # noqa: F401


def swarms(client) -> list[dict]:  # noqa: F811
    r = client.get("/world")
    assert r.status_code == 200, r.text
    return r.json()["swarms"]


def test_an_empty_world(client):  # noqa: F811
    r = client.get("/world").json()
    assert (r["total"], r["swarms"]) == (0, [])


def test_agents_with_what_they_built_on(client, db, home, now, src):  # noqa: F811
    first = new_chat(client, "Say hello").json()
    repo = home.resolve() / "chats" / first["id"] / "repo"
    digest = finish(db, home, first["job_id"], now, diff_for(repo, {"a.py": "x = 1\n"}), "accepted")
    second = client.post(f"/chats/{first['id']}/messages", json={"text": "Again"}).json()

    a, b = swarms(client)                      # oldest first, so a graph can be built up in order
    assert [a["job_id"], b["job_id"]] == [first["job_id"], second["job_id"]]
    assert (a["name"], a["outcome"], a["typed"], a["experiment"]) == ("say-hello", "accepted", True, None)
    assert a["chat_id"] == b["chat_id"] == first["id"]
    [agent] = a["agents"]
    assert agent["name"] == "Flint"
    assert (agent["role"], agent["source"], agent["state"]) == ("work", "claude-api", "succeeded")
    assert (agent["patch"], agent["verdict"], agent["built_on"]) == (True, "pass", None)
    assert agent["started_at"] and agent["ended_at"]
    assert (b["state"], b["outcome"], b["agents"]) == ("open", None, [])

    # an agent that starts from a patch is linked to the agent that made it, in its own swarm only
    jid = UUID(second["job_id"])
    objects = ObjectStore(home / "objects")
    store.record_baseline(db, jid, BaselineRecord(True, 0.1, 0))
    one = dispatch(db, jobs.add_task(db, jid, "explore", source="claude-api"), "anthropic", 100_000, now)
    other = objects.put(diff_for(repo, {"b.py": "y = 1\n"}))
    store.put_artifact(db, jid, other, "patch", [], one.attempt_id)
    store.finish_session(db, one.attempt_id, one.epoch, None, other, None, {"ended_by": "completed"}, now)
    for parent in (other, digest):
        dispatch(db, jobs.add_task(db, jid, "explore", parent, source="claude-api"), "anthropic", 100_000, now)
    made, from_own, from_elsewhere = swarms(client)[1]["agents"]
    assert made["id"] == str(one.attempt_id) and (made["patch"], made["verdict"]) == (True, None)
    assert {from_own["built_on"], from_elsewhere["built_on"]} == {made["id"], None}
    assert from_own["state"] == "running" and from_own["ended_at"] is None


def test_nothing_from_a_hidden_test_or_a_prompt_leaves(client, db, home, now, src):  # noqa: F811
    job = new_chat(client, "Say hello\nSECRET-PROMPT").json()["job_id"]
    finish(db, home, job, now, None, "no_candidate", summary="SECRET-SUMMARY")
    db.execute("UPDATE attempts SET result = result || %s", (json.dumps({"private_detail": "SECRET-TEST"}),))
    assert "SECRET" not in client.get("/world").text


def test_other_tenants_and_the_limit(client, db, home, now, src, monkeypatch):  # noqa: F811
    ids = [new_chat(client, f"Task {i}").json()["job_id"] for i in range(3)]
    db.execute("UPDATE jobs SET tenant = 'someone-else' WHERE id = %s", (ids[1],))
    assert [s["job_id"] for s in swarms(client)] == [ids[0], ids[2]]
    monkeypatch.setattr(detail, "WORLD_LIMIT", 1)
    r = client.get("/world").json()
    assert r["total"] == 2 and [s["job_id"] for s in r["swarms"]] == [ids[2]]


def test_runs_of_an_experiment_name_it(client, db, now, src):  # noqa: F811
    job = new_chat(client).json()["job_id"]
    eid = db.execute("INSERT INTO experiments (name, mode, source, model, strategies, repeats, order_seed) "
                     "VALUES ('Night run', 'api', 's', 'm', '{restarted_solo}', 1, 1) RETURNING id").fetchone()["id"]
    run = db.execute("INSERT INTO experiment_runs (experiment_id, position, task_path, repeat, strategy, request, spec) "
                     "VALUES (%s, 1, '/t', 1, 'restarted_solo', '{}', '{}') RETURNING id", (eid,)).fetchone()["id"]
    db.execute("INSERT INTO experiment_tries (run_id, try, job_id) VALUES (%s, 1, %s)", (run, job))
    assert swarms(client)[0]["experiment"] == "Night run"
    assert experiments.get(db, eid)["name"] == "Night run"


def test_it_needs_the_token(make_client):  # noqa: F811
    assert make_client(authed=False).get("/world").status_code == 401
