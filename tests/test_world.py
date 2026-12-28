"""GET /world: every swarm with its agents, for the graph (no containers here)."""
from __future__ import annotations

import json
from uuid import UUID

from swarm import detail, experiments, jobs, store, team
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

    [swarm] = swarms(client)                   # one for all that is said to it
    a, b = swarm["rounds"]
    assert [a["job_id"], b["job_id"]] == [first["job_id"], second["job_id"]]
    assert (swarm["id"], swarm["chat_id"], swarm["name"], swarm["typed"], swarm["experiment"]) == (first["id"], first["id"], "Say hello", True, None)
    assert (a["text"], a["outcome"], b["text"], b["outcome"]) == ("Say hello", "accepted", "Again", None)
    assert (swarm["job_id"], swarm["state"], swarm["outcome"]) == (second["job_id"], "open", None)      # how the latest round is doing
    [agent] = swarm["agents"]
    assert a["agents"] == [agent["id"]] and b["agents"] == []
    assert agent["name"] == "Flint"
    assert (agent["role"], agent["source"], agent["state"]) == ("work", "claude-api", "succeeded")
    assert (agent["patch"], agent["verdict"], agent["built_on"]) == (True, "pass", None)
    assert agent["started_at"] and agent["ended_at"]

    # an agent that starts from a patch is linked to the agent that made it, in its own round only
    jid = UUID(second["job_id"])
    objects = ObjectStore(home / "objects")
    store.record_baseline(db, jid, BaselineRecord(True, 0.1, 0))
    one = dispatch(db, jobs.add_task(db, jid, "explore", source="claude-api"), "anthropic", 100_000, now)
    other = objects.put(diff_for(repo, {"b.py": "y = 1\n"}))
    store.put_artifact(db, jid, other, "patch", [], one.attempt_id)
    store.finish_session(db, one.attempt_id, one.epoch, None, other, None, {"ended_by": "completed"}, now)
    for parent in (other, digest):
        dispatch(db, jobs.add_task(db, jid, "explore", parent, source="claude-api"), "anthropic", 100_000, now)
    _, made, from_own, from_elsewhere = swarms(client)[0]["agents"]
    assert made["id"] == str(one.attempt_id) and (made["patch"], made["verdict"]) == (True, None)
    assert {from_own["built_on"], from_elsewhere["built_on"]} == {made["id"], None}
    assert from_own["state"] == "running" and from_own["ended_at"] is None


def test_an_agent_that_comes_back_is_the_same_one(client, db, home, now, src, tmp_path):  # noqa: F811
    (tmp_path / "shop").mkdir()
    first = new_chat(client, "Say hello", folder=str(tmp_path / "shop")).json()
    boss, flint = (team.add(db, UUID(first["id"]), kind, "claude-api", "claude") for kind in (team.ORCHESTRATOR, team.WORKER))

    def turn(job, member, role):
        t = jobs.add_task(db, UUID(job), "explore", source="claude-api", role=role, agent_id=member.id)
        return dispatch(db, t, "anthropic", 100_000, now)
    turn(first["job_id"], flint, "work")
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate'")
    db.execute("UPDATE attempts SET state = 'lost'")
    second = client.post(f"/chats/{first['id']}/messages", json={"text": "Again"}).json()
    turn(second["job_id"], boss, "route")
    last = turn(second["job_id"], flint, "work")
    [s] = swarms(client)
    assert (s["name"], s["folder"]) == ("shop", str(tmp_path / "shop"))
    assert [(a["name"], a["role"], a["turns"], a["state"]) for a in s["agents"]] == [("Orchestrator", "route", 1, "running"), ("Flint", "work", 2, "running")]
    boss_, flint_ = s["agents"]
    assert (len(boss_["worked"]), len(flint_["worked"])) == (1, 2) and flint_["worked"][0][0] == flint_["started_at"]
    assert flint_["worked"][1][1] is None and boss_["worked"][0][1] is None      # they work
    assert s["agents"][1]["attempt_id"] == str(last.attempt_id) and [r["agents"] for r in s["rounds"]] == [[str(flint.id)], [str(boss.id), str(flint.id)]]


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
