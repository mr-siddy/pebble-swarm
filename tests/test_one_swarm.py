"""One swarm for each project: messages that wait or reach an agent at work, the person's folder, and what was before."""
from __future__ import annotations

import subprocess
from uuid import UUID, uuid4

import pytest

from swarm import chats, gate, jobs, orchestrator, store, team
from swarm.db import apply_schema
from swarm.money import Usage
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.tasks import load_task
from swarm.views import BaselineRecord
from tests.task_factory import GIT_ENV, diff_for, git, make_repo
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401
from tests.test_chats import files, finish, new_chat, patch_for, src  # noqa: F401


def text(repo, name, commit="refs/heads/main") -> str:
    return gate._git(repo, "show", f"{commit}:{name}").stdout.decode()


@pytest.fixture
def project(tmp_path):
    p = tmp_path / "shop"
    make_repo(p, {"app.py": "one\ntwo\nthree\nfour\nfive\n", "old.py": "old\n"})
    return p


@pytest.fixture
def repo(tmp_path, project):
    chats.make_repo(tmp_path / "copy" / "repo", project)
    return tmp_path / "copy" / "repo"


def keep(repo, changes) -> str:
    """A result that became a part of the swarm's copy, but is not in the folder."""
    main = chats._rev(repo, "refs/heads/main")
    git(repo, "checkout", "-q", "-f", "--detach", main)
    commit = chats.commit_patch(repo, main, diff_for(repo, changes))
    git(repo, "update-ref", "refs/heads/main", commit)
    return commit


# ---- the folder and the swarm's copy ----

def test_nothing_new_in_the_folder_means_no_new_commit(repo, project):
    main = chats._rev(repo, "refs/heads/main")
    assert chats.sync(repo, project, None) == chats.Synced(main, chats.LeftOut())
    kept = keep(repo, {"new.py": "n\n"})
    assert chats.sync(repo, project, None).base == kept          # a result nobody took yet is still what goes on


def test_what_the_person_changed_comes_in_beside_a_result(repo, project):
    keep(repo, {"app.py": "ONE\ntwo\nthree\nfour\nfive\n", "new.py": "n\n"})
    (project / "app.py").write_text("one\ntwo\nthree\nfour\nFIVE\n")
    (project / "mine.py").write_text("m\n")
    (project / "old.py").unlink()
    got = chats.sync(repo, project, None)
    assert got.facts() == {"changed": ["app.py", "mine.py", "old.py"]}
    assert files(repo, got.base) == {"app.py", "new.py", "mine.py"} and text(repo, "app.py") == "ONE\ntwo\nthree\nfour\nFIVE\n"
    assert chats.sync(repo, project, None) == chats.Synced(got.base, chats.LeftOut())


def test_a_result_that_no_longer_fits_is_set_aside_for_what_the_person_has(repo, project):
    keep(repo, {"app.py": "ONE\ntwo\nthree\nfour\nfive\n", "new.py": "n\n"})
    (project / "app.py").write_text("1\ntwo\nthree\nfour\nfive\n")
    got = chats.sync(repo, project, None)
    assert got.set_aside and got.changed == ["app.py"]
    assert text(repo, "app.py").startswith("1\n") and files(repo, got.base) == {"app.py", "old.py"}


def test_a_result_taken_and_taken_back(repo, project):
    kept = keep(repo, {"new.py": "n\n"})
    (project / "new.py").write_text("n\n")
    assert chats.sync(repo, project, None) == chats.Synced(kept, chats.LeftOut())           # it is no change of theirs
    (project / "new.py").unlink()
    got = chats.sync(repo, project, None)
    assert files(repo, got.base) == {"app.py", "old.py"} and got.changed == ["new.py"]


def test_merging_all_kinds_of_changes(repo, project):
    base = chats._rev(repo, "refs/heads/main")

    def patch(changes):
        git(repo, "checkout", "-q", "-f", "--detach", base)
        return diff_for(repo, changes)
    one = patch({"app.py": "ONE\ntwo\nthree\nfour\nfive\n", "a/b.py": "b\n", "same.py": "s\n"})
    git(repo, "checkout", "-q", "-f", "--detach", base)
    (repo / "old.py").unlink()
    one += subprocess.run(["git", "-C", str(repo), "diff", "--binary", "--", "old.py"], capture_output=True, check=True, env=GIT_ENV).stdout
    two = patch({"app.py": "one\ntwo\nthree\nfour\nFIVE\n", "a/c.py": "c\n", "same.py": "s\n"})
    got, conflicts = chats.merged_patch(repo, base, [one, two])
    c = chats.commit_patch(repo, base, got)
    assert conflicts == [] and files(repo, c) == {"app.py", "a/b.py", "a/c.py", "same.py"}
    assert text(repo, "app.py", c) == "ONE\ntwo\nthree\nfour\nFIVE\n"
    three = patch({"app.py": "uno\ntwo\nthree\nfour\nfive\n", "old.py": "changed\n", "same.py": "other\n"})
    got, conflicts = chats.merged_patch(repo, base, [one, three])
    c = chats.commit_patch(repo, base, got)
    assert conflicts == ["app.py", "old.py", "same.py"] and text(repo, "old.py", c) == "changed\n"    # nothing is lost
    assert "<<<<<<<" in text(repo, "app.py", c) and "uno" in text(repo, "app.py", c)
    assert chats.merged_patch(repo, base, [one])[1] == []


def test_putting_together_what_was_made_one_after_the_other(repo, project):
    base = chats._rev(repo, "refs/heads/main")

    def patch(changes):
        git(repo, "checkout", "-q", "-f", "--detach", base)
        return diff_for(repo, changes)
    one = patch({"app.py": "ONE\ntwo\nthree\nfour\nfive\n", "gone.py": "g\n"})
    # it started from `one`, changed the same line again, and took a file away: its patch holds both
    two = patch({"app.py": "1\ntwo\nthree\nfour\nfive\n", "two.py": "2\n"})
    three = patch({"app.py": "one\ntwo\nthree\nfour\nFIVE\n"})
    assert chats.merged_patch(repo, base, [one, two])[1] == ["app.py"]                      # as if they had not known each other
    for patches, starts in (([one, two, three], [None, one, None]), ([three, one, two], [None, None, one]), ([one, three, two], [None, None, one])):
        got, conflicts = chats.merged_patch(repo, base, patches, starts)
        c = chats.commit_patch(repo, base, got)
        assert conflicts == [] and text(repo, "app.py", c) == "1\ntwo\nthree\nfour\nFIVE\n" and files(repo, c) == {"app.py", "old.py", "two.py"}
    assert chats.merged_patch(repo, base, [one, two], [None, one])[0] == two


def test_what_a_build_writes_is_left_out_and_put_in_anew(repo, project):
    (project / "app").mkdir()
    (project / "app" / "index-old.js").write_text("old\n")
    base = chats.sync(repo, project, None).base

    def patch(changes, *gone):
        git(repo, "checkout", "-q", "-f", "--detach", base)
        for name in gone:
            (repo / name).unlink()
        for name, content in changes.items():
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text(content)
        git(repo, "add", "-A")
        return subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--binary", "--no-renames"], capture_output=True, check=True, env=GIT_ENV).stdout
    one = patch({"a.ts": "a\n", "app/index-one.js": "1\n", "app/index.html": "one\n"}, "app/index-old.js")
    two = patch({"b.ts": "b\n", "app/index-two.js": "2\n", "app/index.html": "two\n"}, "app/index-old.js")
    assert chats.merged_patch(repo, base, [one, two])[1] == ["app/index.html"]
    got, conflicts = chats.merged_patch(repo, base, [one, two], leave_out=["app"])
    c = chats.commit_patch(repo, base, got)
    assert conflicts == [] and files(repo, c) == {"app.py", "old.py", "a.ts", "b.ts", "app/index-old.js"}
    got = chats.with_folders(repo, base, got, ["app"], {"app/index-both.js": b"\x00\xff", "app/index.html": b"both\n"})
    c = chats.commit_patch(repo, base, got)
    assert files(repo, c) == {"app.py", "old.py", "a.ts", "b.ts", "app/index-both.js", "app/index.html"} and text(repo, "app/index.html", c) == "both\n"
    # one that began with another that had built, too
    three = patch({"a.ts": "a\n", "c.ts": "c\n", "app/index-three.js": "3\n", "app/index.html": "three\n"}, "app/index-old.js")
    got, conflicts = chats.merged_patch(repo, base, [one, two, three], [None, None, one], ["app"])
    assert conflicts == [] and files(repo, chats.commit_patch(repo, base, got)) == {"app.py", "old.py", "a.ts", "b.ts", "c.ts", "app/index-old.js"}


def test_what_the_project_ignores_and_a_build_writes(repo, project):
    (project / ".gitignore").write_text("*.map\n")
    (project / "app").mkdir()
    (project / "app" / ".gitignore").write_text("cache/\n")
    base = chats.sync(repo, project, None).base
    git(repo, "checkout", "-q", "-f", "--detach", base)
    (repo / "app" / "old.map").write_text("1")
    git(repo, "add", "-f", "-A")
    commit = chats._commit(repo, git(repo, "write-tree"), [base], "x")
    assert chats.ignored(repo, commit, ["app/a.js", "app/a.map", "app/cache/x", "app/old.map", "cache/y"]) == {"app/a.map", "app/cache/x"}
    assert chats.ignored(repo, commit, []) == set()


def test_marks_of_a_conflict_that_are_left(repo, project):
    base = chats._rev(repo, "refs/heads/main")

    def patch(changes):
        git(repo, "checkout", "-q", "-f", "--detach", base)
        return diff_for(repo, changes)
    both, conflicts = chats.merged_patch(repo, base, [patch({"app.py": "1\n", "new one.py": "1\n"}), patch({"app.py": "2\n", "new one.py": "2\n"})])
    assert conflicts == ["app.py", "new one.py"] == chats.unsettled(both)
    half = text(repo, "app.py", chats.commit_patch(repo, base, both)).replace("<<<<<<< one\n", "")
    assert chats.unsettled(patch({"app.py": half})) == ["app.py"]
    # one that began with both versions settled one of them, and another one beside it knew nothing of that
    some = [patch({"app.py": "1\n", "new one.py": "1\n"}), patch({"b.py": "b\n"}), patch({"app.py": "2\n", "new one.py": "2\n"})]
    git(repo, "checkout", "-q", "-f", "--detach", chats.commit_patch(repo, base, both))
    (repo / "app.py").write_text("3\n")
    git(repo, "add", "-A")
    settled = chats._difference(repo, base, chats._commit(repo, git(repo, "write-tree"), [base], "x"))
    got, conflicts = chats.merged_patch(repo, base, [*some, settled], [None, None, None, both])
    assert conflicts == ["new one.py"] and text(repo, "app.py", chats.commit_patch(repo, base, got)) == "3\n"
    assert chats.unsettled(patch({"app.py": "3\n", "doc.md": "<<<<<<< HEAD\n+++ b/x\n@@ y\n"})) == [] == chats.unsettled(b"")


# ---- messages ----

def say(client, cid, words, **kw):  # noqa: F811
    r = client.post(f"/chats/{cid}/messages", json={"text": words, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def states(client, cid):  # noqa: F811
    return [(m["text"], m["state"]) for m in client.get(f"/chats/{cid}").json()["messages"]]


def swarm_of(client):  # noqa: F811
    return client.app.state.chat_driver.of("local")


def test_a_folder_has_one_swarm_however_often_the_app_is_opened(client, db, home, now, src, project):  # noqa: F811
    first = new_chat(client, "Hello", folder=str(project)).json()
    finish(db, home, first["job_id"], now, None, "no_candidate")
    second = new_chat(client, "Hello again", folder=str(project)).json()
    assert second["id"] == first["id"] and second["state"] == "started" and second["job_id"] != first["job_id"]
    assert len(client.get("/chats").json()["chats"]) == len(client.get("/world").json()["swarms"]) == 1
    assert new_chat(client, "No folder").json()["id"] != first["id"]


def test_a_message_while_it_works_waits_its_turn(client, db, home, now, src, project):  # noqa: F811
    cid, job = (r := new_chat(client, "One", folder=str(project)).json())["id"], r["job_id"]
    two, three, four = (say(client, cid, t) for t in ("Two", "Three", "Four"))
    assert {m["state"] for m in (two, three, four)} == {"waiting"} and two["job_id"] is None
    assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 1
    assert client.delete(f"/chats/{cid}/messages/{three['message_id']}").status_code == 200
    assert client.delete(f"/chats/{cid}/messages/{three['message_id']}").status_code == 409
    swarm = swarm_of(client)
    assert swarm.start_waiting(db) == 0
    finish(db, home, job, now, patch_for(home.resolve() / "chats" / cid / "repo", {"new.py": "n\n"}), "accepted")
    assert swarm.start_waiting(db) == 1 and swarm.start_waiting(db) == 0
    assert states(client, cid) == [("One", "started"), ("Two", "started"), ("Three", "dropped"), ("Four", "waiting")]
    job = db.execute("SELECT * FROM jobs WHERE state = 'open'").fetchone()
    t = load_task(job["task_path"])
    assert "new.py" in files(home / "chats" / cid / "repo", t.base_commit) and t.prompt.rstrip().endswith("Two")
    assert client.delete(f"/chats/{cid}/messages/{two['message_id']}").status_code == 409        # it has started


def test_a_message_that_cannot_start_says_why_and_holds_up_nobody(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "One", folder=str(project)).json()
    say(client, r["id"], "Two", cap_usd="0.10")
    say(client, r["id"], "Three")
    finish(db, home, r["job_id"], now, None, "no_candidate")
    swarm_of(client).start_waiting(db)
    swarm_of(client).start_waiting(db)
    assert states(client, r["id"]) == [("One", "started"), ("Two", "failed"), ("Three", "started")]
    assert "cap" in client.get(f"/chats/{r['id']}").json()["messages"][1]["facts"]["failed"]


def test_a_project_that_cannot_go_on_does_not_hold_up_the_others(client, db, src, monkeypatch):  # noqa: F811
    first, second = (new_chat(client, "One").json() for _ in range(2))
    for r in (first, second):
        say(client, r["id"], "Two")
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate'")
    swarm, broken = swarm_of(client), []
    start = swarm._start

    def _start(conn, chat, m, **kw):
        if not broken or chat["id"] == broken[0]:
            broken[:] = [chat["id"]]
            raise OSError("No space left on device")
        return start(conn, chat, m, **kw)
    monkeypatch.setattr(swarm, "_start", _start)
    assert swarm.start_waiting(db) == 1 and swarm.start_waiting(db) == 0
    bad, good = (str(broken[0]), next(r["id"] for r in (first, second) if r["id"] != str(broken[0])))
    assert (states(client, bad)[-1], states(client, good)[-1]) == (("Two", "failed"), ("Two", "started"))
    assert "No space left" in client.get(f"/chats/{bad}").json()["messages"][-1]["facts"]["failed"]


def at_work(db, cid, job, now, kind=team.WORKER, role="work"):
    member = team.add(db, UUID(cid), kind, "claude-api", "claude")
    d = dispatch(db, jobs.add_task(db, UUID(job), "explore", source="claude-api", role=role, agent_id=member.id), "anthropic", 100_000, now)
    return member, d


def test_a_message_to_an_agent_that_works_is_told_to_it(client, db, home, now, src):  # noqa: F811
    r = new_chat(client, "One").json()
    flint, d = at_work(db, r["id"], r["job_id"], now)
    m = say(client, r["id"], "Use tabs", to=str(flint.id))
    assert (m["state"], m["job_id"]) == ("telling", None)
    [mail] = team.mail(db, d.attempt_id)
    assert mail["id"] == m["message_id"] and "Use tabs" in mail["text"]
    shown = client.get(f"/chats/{r['id']}").json()["messages"][1]
    assert (shown["state"], shown["to_name"], shown["to"]) == ("telling", "Flint", str(flint.id))
    team.told(db, d.attempt_id, m["message_id"], now)
    team.told(db, d.attempt_id, "not an id", now)
    assert team.mail(db, d.attempt_id) == [] and states(client, r["id"])[1] == ("Use tabs", "told")
    a = client.get(f"/agents/{flint.id}").json()
    assert (a["name"], a["working"], [x["text"] for x in a["messages"]]) == ("Flint", True, ["Use tabs"])
    finish(db, home, r["job_id"], now, None, "no_candidate")
    db.execute("UPDATE attempts SET state = 'lost'")
    assert swarm_of(client).start_waiting(db) == 0                        # it was told: it starts nothing


def test_a_message_that_came_too_late_is_the_agents_next_task(client, db, home, now, src):  # noqa: F811
    r = new_chat(client, "One").json()
    flint, d = at_work(db, r["id"], r["job_id"], now)
    say(client, r["id"], "Use tabs", to=str(flint.id))
    store.record_baseline(db, UUID(r["job_id"]), BaselineRecord(True, 0.1, 0))
    store.finish_session(db, d.attempt_id, d.epoch, None, None, None, {"ended_by": "completed", "cli_ok": True, "summary": "Did it."}, now)
    assert states(client, r["id"])[1] == ("Use tabs", "waiting")
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate', outcome_reason = 'answered'")
    assert swarm_of(client).start_waiting(db) == 1
    job = db.execute("SELECT id FROM jobs WHERE state = 'open'").fetchone()["id"]
    seen = store.swarm_view(db, job)
    assert seen.message == "Use tabs" and (seen.to.id, seen.to.name) == (flint.id, "Flint")
    [before] = seen.rounds
    assert before.text == "One" and before.work == (("Flint", "Did it."),) and "answered" in before.ended


def test_only_an_agent_of_this_swarm_gets_a_message(client, db, now, src):  # noqa: F811
    r, other = new_chat(client, "One").json(), new_chat(client, "Two").json()
    flint, _ = at_work(db, other["id"], other["job_id"], now)
    for to in (str(uuid4()), str(flint.id)):
        got = client.post(f"/chats/{r['id']}/messages", json={"text": "x", "to": to})
        assert got.status_code == 400 and "no such agent" in got.json()["detail"]
    assert client.get(f"/agents/{uuid4()}").status_code == 404


def test_starting_anew(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "One", folder=str(project)).json()
    flint, _ = at_work(db, r["id"], r["job_id"], now)
    assert client.post(f"/chats/{r['id']}/fresh").status_code == 409
    finish(db, home, r["job_id"], now, None, "no_candidate")
    assert client.post(f"/chats/{r['id']}/fresh").status_code == 200
    assert client.post(f"/chats/{r['id']}/messages", json={"text": "x", "to": str(flint.id)}).status_code == 400
    m = say(client, r["id"], "Two")
    seen = store.swarm_view(db, UUID(m["job_id"]))
    assert (seen.rounds, seen.agents) == ((), ()) and load_task(jobs.get_job(db, UUID(m["job_id"]))["task_path"]).prompt == "Two\n"
    assert team.add(db, UUID(r["id"]), team.WORKER, "claude-api", "claude").name == "Opal"          # no two agents with one name
    assert client.get(f"/chats/{r['id']}").json()["fresh_from"] == 1


def test_the_folder_is_looked_at_when_a_result_was_taken(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "One", folder=str(project)).json()
    repo = home.resolve() / "chats" / r["id"] / "repo"
    assert client.post(f"/chats/{r['id']}/folder").json() == {"looked": False}          # a round is open
    finish(db, home, r["job_id"], now, patch_for(repo, {"new.py": "n\n"}), "accepted")
    (project / "new.py").write_text("n\n")
    assert client.post(f"/chats/{r['id']}/folder").json() == {"looked": True}
    (project / "new.py").unlink()                                                        # taken back
    m = say(client, r["id"], "Two")
    assert "new.py" not in files(repo, load_task(jobs.get_job(db, UUID(m["job_id"]))["task_path"]).base_commit)
    assert store.swarm_view(db, UUID(m["job_id"])).changed == ("new.py",)


# ---- agents ----

def test_an_agent_keeps_its_conversation_and_loses_it_with_its_login(client, db, now, src, home):  # noqa: F811
    cid = UUID(new_chat(client, "One").json()["id"])
    boss, flint = team.add(db, cid, team.ORCHESTRATOR, "a", "claude"), team.add(db, cid, team.WORKER, "a", "claude")
    team.keep(db, flint.id, "s-1", {"m": Usage(1, 2, 3)})
    assert [m.name for m in team.of_chat(db, cid)] == ["Orchestrator", "Flint"]
    kept = team.get(db, flint.id)
    assert (kept.session, kept.spent) == ("s-1", {"m": Usage(1, 2, 3)})
    moved = team.move(db, flint.id, "b", "codex")
    assert (moved.name, moved.source, moved.cli, moved.session, moved.spent) == ("Flint", "b", "codex", "", {})
    assert team.file(home, boss).parent == home.resolve() / "chats" / str(cid) / "agents"


# ---- from the time when each start of the app made a swarm ----

def test_old_chats_of_one_folder_become_one(client, db, now, src, home, project):  # noqa: F811
    db.execute("DROP INDEX chats_one_for_each_folder")
    made = []
    for i in range(3):
        r = new_chat(client, f"Chat {i}").json()
        at = f"2026-12-20 1{i}:00+00"
        db.execute("UPDATE chats SET folder = %s, created_at = %s WHERE id = %s", (str(project), at, r["id"]))
        db.execute("UPDATE chat_messages SET created_at = %s WHERE chat_id = %s", (at, r["id"]))
        finish(db, home, r["job_id"], now, None, "no_candidate")
        made.append(r)
    db.execute("UPDATE chat_messages SET created_at = '2026-12-20 18:00+00' WHERE chat_id = %s", (made[1]["id"],))   # the last one spoken to
    apply_schema(db)
    apply_schema(db)
    kept = made[1]["id"]
    assert [c["id"] for c in client.get("/chats").json()["chats"]] == [kept]
    shown = client.get(f"/chats/{made[0]['id']}").json()            # an old link still leads there
    assert shown["id"] == kept and [(m["position"], m["text"]) for m in shown["messages"]] == [(1, "Chat 0"), (2, "Chat 2"), (3, "Chat 1")]
    [s] = client.get("/world").json()["swarms"]
    assert [a["name"] for a in s["agents"]] == ["Flint", "Opal", "Jasper"] and len(s["rounds"]) == 3      # who they were, once
    assert all(m.session == "" for m in team.of_chat(db, UUID(kept)))
    again = say(client, made[2]["id"], "More")
    assert again["id"] == kept and again["state"] == "started"


def test_the_person_never_sees_the_plan(client, db, home, now, src):  # noqa: F811
    r = new_chat(client, "One").json()
    boss, d = at_work(db, r["id"], r["job_id"], now, team.ORCHESTRATOR, "route")
    said = 'It is a shop.\n\n```swarm\n{"do": "answer"}\n```\n'
    store.finish_session(db, d.attempt_id, d.epoch, None, None, None, {"ended_by": "completed", "cli_ok": True, "summary": said}, now)
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate', outcome_reason = 'answered'")
    [a] = client.get(f"/jobs/{r['job_id']}/detail").json()["attempts"]
    assert a["summary"] == "It is a shop." == client.get(f"/agents/{boss.id}").json()["turns"][0]["summary"]
    assert chats.rounds(db, UUID(r["id"]))[0]["answer"] == "It is a shop."
    assert orchestrator.without_plan("no plan ```x``` here") == "no plan ```x``` here"
    assert ObjectStore(home / "objects")


def test_a_message_reaches_the_orchestrator_while_it_decides(client, db, now, src):  # noqa: F811
    r = new_chat(client, "One").json()
    boss, d = at_work(db, r["id"], r["job_id"], now, team.ORCHESTRATOR, "route")
    m = say(client, r["id"], "I mean two")
    assert m["state"] == "telling" and [x["id"] for x in team.mail(db, d.attempt_id)] == [m["message_id"]]
    team.told(db, d.attempt_id, m["message_id"], now)
    assert store.swarm_view(db, UUID(r["job_id"])).told == (("Orchestrator", "I mean two"),)
    page = client.get(f"/agents/{boss.id}").json()
    assert [(x["text"], x["state"]) for x in page["messages"]] == [("One", "started"), ("I mean two", "told")] and page["turns"][0]["cli"] == "claude"
    db.execute("UPDATE attempts SET state = 'succeeded'")
    assert say(client, r["id"], "And three")["state"] == "waiting"            # it has decided
    assert [x["state"] for x in client.get(f"/agents/{boss.id}").json()["messages"]] == ["started", "told", "waiting"]


def test_whether_a_round_builds_on_what_the_folder_does_not_have(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "One", folder=str(project)).json()
    repo = home.resolve() / "chats" / r["id"] / "repo"

    def ahead():
        return client.get(f"/chats/{r['id']}").json()["messages"][-1]["facts"]["ahead"]
    assert ahead() is False
    finish(db, home, r["job_id"], now, patch_for(repo, {"new.py": "n\n"}), "accepted")
    two = say(client, r["id"], "Two")
    assert ahead() is True                                   # nobody put new.py into the folder
    finish(db, home, two["job_id"], now, None, "no_candidate")
    (project / "new.py").write_text("n\n")
    say(client, r["id"], "Three")
    assert ahead() is False


def test_a_waiting_message_leaves_time_for_the_result_to_reach_the_folder(client, db, home, now, src, project):  # noqa: F811
    r = new_chat(client, "One", folder=str(project)).json()
    say(client, r["id"], "Two")
    finish(db, home, r["job_id"], now, None, "no_candidate")
    db.execute("INSERT INTO outbox (topic, payload, created_at) VALUES ('job.closed', jsonb_build_object('job_id', %s::text), %s)", (r["job_id"], now))
    assert swarm_of(client).start_waiting(db) == 0
    db.execute("UPDATE outbox SET created_at = created_at - interval '4 seconds'")
    assert swarm_of(client).start_waiting(db) == 1


def test_an_agent_of_a_job_without_a_project_can_be_looked_at(client, db, now, task):  # noqa: F811
    from tests.test_api import body
    job = client.post("/jobs", json=body(task)).json()["job_id"]
    d = dispatch(db, jobs.add_task(db, UUID(job), "explore", source="claude-api"), "anthropic", 100_000, now)
    a = client.get(f"/agents/{d.attempt_id}").json()
    assert (a["name"], a["can_talk"], a["working"], a["chat_id"], len(a["turns"])) == ("Flint", False, True, None, 1) and a["turns"][0]["task"]
