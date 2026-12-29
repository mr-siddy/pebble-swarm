"""What a person adds to a message, in swarmd: kept, told to the agents, and only what counts is sent along."""
from __future__ import annotations

import base64
from uuid import UUID

import pytest

from swarm import attached, jobs, orchestrator, store, team
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.tasks import load_task
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401
from tests.test_chats import finish, new_chat, src  # noqa: F401
from tests.test_one_swarm import project, say, swarm_of  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n rest"


def file(label="[Image #1]", name="image.png", data=PNG) -> dict:
    return {"label": label, "name": name, "data": base64.b64encode(data).decode()}


def test_a_note_says_where_the_files_are_and_comes_off_again():
    files = [{"label": "[Image #1]", "name": "1-a.png", "digest": "x", "size": 1}, {"label": "@app.py", "path": "app.py"}]
    text = attached.noted("Make it like [Image #1]", files, 3)
    assert text.endswith("\n- [Image #1]: /work/attached/3/1-a.png\n- @app.py: app.py in the project")
    assert attached.without(text) == "Make it like [Image #1]" and attached.noted("Hi", [], 3) == "Hi"
    long = attached.noted("x" * 5000, files, 3)
    assert attached.clip(long, 100).startswith("x" * 100 + "…\n\n") and "/work/attached/3/1-a.png" in attached.clip(long, 100)
    two = text + "\n\nMeanwhile they wrote to Flint: " + attached.noted("and this", files[:1], 4)
    assert "attached/3/" in attached.clip(two, 5) and "attached/4/" in attached.clip(two, 5)
    assert attached.without(two) == "Make it like [Image #1]\n\nMeanwhile they wrote to Flint: and this"
    assert orchestrator._brief(text) == "Make it like [Image #1]"


@pytest.mark.parametrize("name, want", [("../../etc/pass wd", "1-pass-wd"), ("a\n- [x]: b.png", "1-a---x-b.png"), ("", "1-file"), ("..", "1-.."), ("C:\\x\\é.png", "1-é.png")])
def test_a_name_cannot_lead_anywhere(tmp_path, name, want):
    [f] = attached.keep(ObjectStore(tmp_path), [attached.Given("a\n- b", name, b"x")])
    assert (f["name"], f["label"]) == (want, "a - b")


def test_every_agent_of_the_round_is_told_and_gets_the_files(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "Make it like [Image #1]", folder=str(project), files=[file(), {"label": "@app.py", "path": "app.py"}]).json()
    [m] = client.get(f"/chats/{r['id']}").json()["messages"]
    assert m["text"] == "Make it like [Image #1]" and m["files"] == [{"label": "[Image #1]", "size": len(PNG)}, {"label": "@app.py", "path": "app.py"}]
    row = db.execute("SELECT * FROM jobs").fetchone()
    where = "- [Image #1]: /work/attached/1/1-image.png\n- @app.py: app.py in the project"
    assert where in load_task(row["task_path"]).prompt and where in store.swarm_view(db, row["id"]).message
    objects = swarm_of(client).objects
    assert attached.of_turn(db, objects, UUID(r["id"]), row["id"]) == {"1/1-image.png": PNG}

    # a later message still knows the earlier one; what waits is not there yet
    waits = say(client, r["id"], "And @notes.pdf", files=[file("@notes.pdf", "notes.pdf", b"pdf")])
    assert waits["state"] == "waiting" and len(attached.of_turn(db, objects, UUID(r["id"]), row["id"])) == 1
    finish(db, home, r["job_id"], now, None, "no_candidate")
    assert swarm_of(client).start_waiting(db) == 1
    job = db.execute("SELECT id FROM jobs WHERE state = 'open'").fetchone()["id"]
    assert attached.of_turn(db, objects, UUID(r["id"]), job) == {"1/1-image.png": PNG, "2/1-notes.pdf": b"pdf"}
    assert where in store.swarm_view(db, job).rounds[0].text

    # after starting anew the old ones do not count
    finish(db, home, str(job), now, None, "no_candidate")
    assert client.post(f"/chats/{r['id']}/fresh").status_code == 200
    job = UUID(say(client, r["id"], "New")["job_id"])
    assert attached.of_turn(db, objects, UUID(r["id"]), job) == {}


def test_an_agent_at_work_is_told_where_the_files_are(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "One", folder=str(project)).json()
    m = say(client, r["id"], "See [Image #1]", files=[file()])
    attempt = dispatch(db, jobs.add_task(db, UUID(r["job_id"]), "explore", source="claude-api"), "anthropic", 100_000, now).attempt_id
    db.execute("UPDATE chat_messages SET attempt_id = %s WHERE id = %s", (attempt, m["message_id"]))
    [mail] = team.mail(db, attempt)
    assert "/work/attached/2/1-image.png" in mail["text"]
    assert attached.load(swarm_of(client).objects, [mail]) == {"2/1-image.png": PNG}


def test_too_much_is_refused_and_a_lost_file_stops_nobody(client, db, src, tmp_path, monkeypatch):  # noqa: F811
    assert new_chat(client, "x", files=[file(f"[Image #{i}]") for i in range(21)]).status_code == 400
    monkeypatch.setattr(attached, "MAX_BYTES", 10)
    assert "at most" in new_chat(client, "x", files=[file()]).json()["detail"]
    assert new_chat(client, "x", files=[{"label": "a", "data": "not base64!"}]).status_code == 422
    assert db.execute("SELECT count(*) AS n FROM chat_messages").fetchone()["n"] == 0
    objects = ObjectStore(tmp_path / "o")
    [here] = attached.keep(objects, [attached.Given("a", "a", b"12345")])
    gone = here | {"digest": "0" * 64}
    assert attached.load(objects, [{"position": 2, "files": [gone, here]}]) == {"2/1-a": b"12345"}
    monkeypatch.setattr(attached, "MAX_SENT", 7)
    assert list(attached.load(objects, [{"position": 2, "files": [here]}, {"position": 1, "files": [here]}])) == ["2/1-a"]
