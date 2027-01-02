"""Several people on one swarmd: Ann, Bob and the one who runs it. Every way from one to what is another's has to be closed."""
from __future__ import annotations

import os
import subprocess
import threading
from dataclasses import replace
from datetime import timedelta
from inspect import signature
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from swarm import chats, daemon, library, metering, people, sources, store
from swarm.agents import CliResult
from swarm.api import create_app
from swarm.config import Settings
from swarm.db import apply_schema
from tests.conftest import TEST_DATABASE_URL
from tests.test_api import API_BASE, client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_runner import Clock, FakeGrader, new_runner
from tests.test_sources import LIMITED, OK, Sessions

ANN, BOB = "ann-1", "bob-2"


@pytest.fixture(autouse=True)
def nothing_goes_on():
    """Threads of a runner that was closed may still use the database, which the next test empties."""
    yield
    for t in threading.enumerate():
        if t.name.startswith("swarm-"):
            t.join(10)


@pytest.fixture
def root(tmp_path):
    for who in (ANN, BOB):
        shop = tmp_path / "people" / who / "shop"
        shop.mkdir(parents=True)
        (shop / "app.py").write_text(f"owner = '{who}'\n")
    return tmp_path / "people"


@pytest.fixture
def server(make_client, root, home):  # noqa: F811
    """`as_(person)`: a client that speaks for them. Everybody's CLI is signed in."""
    cfg = replace(make_client(instance="abc").app.state.config, people=root)
    asked = []
    app = create_app(Settings(TEST_DATABASE_URL, home), config=cfg, image_exists=lambda i: True,
                     logged_in=lambda agent, volume, image: asked.append(volume) or True, clock=make_client().app.state.clock)

    def as_(person=None, **headers):
        said = {people.HEADER: person} if person else {}
        return TestClient(app, base_url=API_BASE, headers={"Authorization": f"Bearer {cfg.api_token}", **said, **headers})
    as_.app, as_.asked = app, asked
    return as_


def login(c, agent="claude", **more):
    r = c.post("/sources", json={"kind": "subscription", "agent": agent, **more})
    assert r.status_code == 200, r.text
    return r.json()


def begin(c, folder, text="Do it", **more):
    return c.post("/chats", json={"id": str(uuid4()), "text": text, "folder": str(folder) if folder else None, **more})


def started(c, folder):
    r = begin(c, folder)
    assert r.status_code == 200, r.text
    return r.json()


# ---- who is asking ----

def test_nobody_else_exists_until_it_is_set_up(client, server):  # noqa: F811
    assert client.get("/chats", headers={people.HEADER: ANN}).status_code == 403
    assert server(ANN).get("/chats").status_code == 200


@pytest.mark.parametrize("said", ["", "local", "Ann", "../bob", "a.b", "a" * 64, "-a", "ann 1", "ann-1,bob-2"])
def test_an_id_that_is_none(server, said):
    assert server().get("/chats", headers={people.HEADER: said}).status_code == 400


def test_two_ids_at_once_are_refused(server):
    assert server().get("/chats", headers=[(people.HEADER, ANN), (people.HEADER, BOB)]).status_code == 400


def test_only_the_api_token_speaks_for_a_person(server):
    code = server().post("/ui/codes").json()["code"]
    token = server().post("/ui/session", json={"code": code}).json()["token"]
    page = {"Authorization": f"Bearer {token}"}
    assert server(**page).get("/chats").status_code == 200
    assert server(ANN, **page).get("/chats").status_code == 403
    assert server(ANN, Authorization="Bearer wrong").get("/chats").status_code == 401


# ---- every route ----

OPEN = {"/", "/healthz", "/ui/session", "/assets/{name}"}             # no token, nobody's data


def test_every_route_is_a_persons_or_refuses_them(server):
    """A new route is refused to people until its function takes `person`; and then it has to be in the test below."""
    ann, refused, theirs = server(ANN), set(), set()
    for r in server.app.routes:
        if r.path in OPEN:
            continue
        for method in r.methods - {"HEAD"}:
            if "person" in signature(r.endpoint).parameters:
                theirs.add((method, r.path))
                continue
            refused.add((method, r.path))
            path = r.path.format(**dict.fromkeys(r.param_convertors, "x"))
            got = ann.request(method, path, json={} if method == "POST" else None)
            assert got.status_code in (404, 422), (method, path, got.text)     # 422: the body was looked at first
    assert refused == {("GET", "/tasks"), ("POST", "/jobs"), ("POST", "/ui/codes"), ("GET", "/local-models"), ("POST", "/local-models/connect"),
                       ("GET", "/experiments"), ("POST", "/experiments"), ("GET", "/experiments/{eid}"), ("POST", "/experiments/{eid}/{action}")}
    assert theirs == {*LISTS, *(k for k, _ in THINGS), *SOURCES}


LISTS = {("GET", "/jobs"), ("GET", "/world"), ("GET", "/chats"), ("POST", "/chats"), ("GET", "/models"), ("POST", "/models"),
         ("GET", "/sources"), ("POST", "/sources"), ("GET", "/logins/{agent}"), ("POST", "/terminal"), ("GET", "/preferences"), ("POST", "/preferences")}
SOURCES = {("DELETE", "/sources/{name}"), ("POST", "/sources/{name}/check")}
THINGS = [
    (("GET", "/chats/{chat_id}"), None), (("POST", "/chats/{chat_id}/messages"), {"text": "hello"}),
    (("POST", "/chats/{chat_id}/model"), {"who": "orchestrator", "model": None}),
    (("GET", "/chats/{chat_id}/preferences"), None), (("POST", "/chats/{chat_id}/preferences"), {"text": "x"}), (("DELETE", "/chats/{chat_id}/messages/{message_id}"), None),
    (("POST", "/chats/{chat_id}/folder"), {}), (("POST", "/chats/{chat_id}/fresh"), None),
    (("GET", "/chats/{chat_id}/documents"), None), (("GET", "/chats/{chat_id}/documents/{version}"), None),
    (("GET", "/agents/{agent_id}"), None), (("GET", "/agents/{agent_id}/files"), None),
    (("GET", "/jobs/{job_id}"), None), (("GET", "/jobs/{job_id}/detail"), None), (("POST", "/jobs/{job_id}/cancel"), None), (("GET", "/jobs/{job_id}/result"), None),
    (("GET", "/jobs/{job_id}/patches/{digest}"), None), (("GET", "/jobs/{job_id}/patches/{digest}/file"), None),
    (("GET", "/jobs/{job_id}/patches/{digest}/project.zip"), None), (("GET", "/jobs/{job_id}/shots/{digest}"), None)]


PLAN = "docs/superpowers/plans/p.md"


class Lab:
    """Ann's project after a round, and one that waits."""

    def __init__(self, server, db, home, now, root) -> None:  # noqa: F811
        self.ann, self.db = server(ANN), db
        login(self.ann)
        self.made = started(self.ann, root / ANN / "shop")
        self.chat, self.job = self.made["id"], self.made["job_id"]
        self.waits = self.ann.post(f"/chats/{self.chat}/messages", json={"text": "And then this"}).json()["message_id"]
        self.plays = Sessions(lambda name, n: (PATCH, OK, 0))
        self.runner = new_runner(home, Clock(now), FakeGrader(), self.plays, max_parallel=50)
        for _ in range(200):
            if (row := db.execute("SELECT digest FROM job_artifacts WHERE job_id = %s AND kind = 'patch'", (self.job,)).fetchone()):
                break
            if not self.runner.step():
                self.runner._wake.wait(0.05)
                self.runner._wake.clear()
        assert row, self.runner.errors
        self.digest = row["digest"]
        db.execute("INSERT INTO job_artifacts (job_id, digest, kind) VALUES (%s, %s, 'shot') ON CONFLICT DO NOTHING", (self.job, self.digest))
        self.agent = db.execute("SELECT id FROM agents WHERE chat_id = %s LIMIT 1", (self.chat,)).fetchone()["id"]
        [root] = home.rglob(f"{self.chat}/repo")
        library.keep(root.parent, {PLAN: b"ann secret plan"}, "ann secret")
        self.version = library.listed(root.parent)[0]["versions"][0]["version"]

    def path(self, template: str) -> str:
        return template.format(chat_id=self.chat, message_id=self.waits, agent_id=self.agent, job_id=self.job, digest=self.digest, version=self.version) + (
            "?path=app.py" if template.endswith("/file") else f"?path={PLAN}" if template.endswith("/{version}") else "")


PATCH = b"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-owner = 'ann-1'\n+owner = 'ann secret'\n"


@pytest.fixture
def lab(server, db, home, now, root):  # noqa: F811
    made = Lab(server, db, home, now, root)
    yield made
    made.runner.close()


@pytest.mark.parametrize("who", [BOB, None])
def test_what_is_anns_does_not_exist_for_anybody_else(server, lab, who):
    """Not for Bob, nor for the one who runs swarmd through the ordinary routes: each sees exactly what is said of an id that nobody has."""
    other, before = server(who), lab.ann.get(f"/chats/{lab.chat}").json()
    login(other)
    nobody = {lab.chat: str(uuid4()), lab.job: str(uuid4()), str(lab.agent): str(uuid4()), lab.waits: str(uuid4())}
    for (method, template), sent in THINGS:
        path = lab.path(template)
        invented = path
        for real, none in nobody.items():
            invented = invented.replace(real, none)
        got, unknown = other.request(method, path, json=sent), other.request(method, invented, json=sent)
        assert got.status_code == unknown.status_code and got.status_code in (404, 409), (method, path, got.text)
        said, expected = got.text, unknown.text
        for real, none in nobody.items():
            said, expected = said.replace(real, "ID"), expected.replace(none, "ID")
        assert said == expected and "secret" not in said
    assert lab.ann.get(f"/chats/{lab.chat}").json() == before                       # and nothing was changed
    assert lab.ann.get(f"/jobs/{lab.job}").json()["cancel_requested"] is False


def test_the_same_paths_answer_ann(lab):
    """Otherwise the test above would prove nothing."""
    for path in ("/chats/{chat_id}", "/agents/{agent_id}", "/jobs/{job_id}", "/jobs/{job_id}/detail", "/jobs/{job_id}/patches/{digest}",
                 "/jobs/{job_id}/patches/{digest}/file", "/jobs/{job_id}/patches/{digest}/project.zip"):
        r = lab.ann.get(lab.path(path))
        assert r.status_code == 200, (path, r.text)
    assert "ann secret" in lab.ann.get(lab.path("/jobs/{job_id}/patches/{digest}/file")).text
    assert lab.ann.get(lab.path("/chats/{chat_id}/documents/{version}")).text == "ann secret plan"
    assert [d["path"] for d in lab.ann.get(lab.path("/chats/{chat_id}/documents")).json()["documents"]] == [PLAN]
    assert lab.ann.delete(lab.path("/chats/{chat_id}/messages/{message_id}")).status_code == 200


def test_lists_show_only_ones_own(server, lab):
    for who in (BOB, None):
        c = server(who)
        assert c.get("/jobs").json()["jobs"] == [] and c.get("/chats").json()["chats"] == [] and c.get("/sources").json()["sources"] == []
        assert c.get("/models").json()["kinds"] == [] and c.get("/world").json()["swarms"] == []
    assert len(lab.ann.get("/jobs").json()["jobs"]) == len(lab.ann.get("/chats").json()["chats"]) == 1


def test_an_id_that_ann_used_gives_bob_nothing_of_hers(server, lab, root):
    bob = server(BOB)
    login(bob)
    mine = started(bob, root / BOB / "shop")
    first = lab.db.execute("SELECT id FROM chat_messages WHERE chat_id = %s ORDER BY position LIMIT 1", (lab.chat,)).fetchone()["id"]
    r = bob.post(f"/chats/{mine['id']}/messages", json={"text": "Do it", "message_id": str(first)})
    assert r.status_code == 409 and lab.chat not in r.text and lab.job not in r.text
    r = bob.post("/chats", json={"id": lab.chat, "text": "Do it", "folder": None})
    assert r.status_code in (404, 409) and lab.job not in r.text
    r = bob.post(f"/chats/{mine['id']}/messages", json={"text": "hello", "to": str(lab.agent)})
    assert r.status_code == 400 and "no such agent" in r.text


# ---- logins ----

def test_two_people_have_a_claude_each(server, db):
    ann, bob, me = server(ANN), server(BOB), server()
    for c in (ann, bob, me):
        login(c)
    assert server.asked == ["swarm-login-abc-ann-1.claude", "swarm-login-abc-bob-2.claude", "swarm-login-abc-claude"]
    assert ann.get("/logins/claude", params={"name": "two"}).json()["volume"] == "swarm-login-abc-ann-1.claude-two"
    metering.record_throttle(db, sources.get(db, "claude", ANN).supplier, server.app.state.clock() + timedelta(hours=1), None)
    sources.refuse_model(db, "claude", "opus", ANN)
    assert ann.get("/sources").json()["sources"][0]["blocked_until"]
    assert not bob.get("/sources").json()["sources"][0]["blocked_until"] and not me.get("/sources").json()["sources"][0]["blocked_until"]
    assert sources.refused(db, ANN) == {"claude": ["opus"]} and sources.refused(db, BOB) == sources.refused(db) == {"claude": []}
    assert bob.delete("/sources/claude").json()["login_volume"] == "swarm-login-abc-bob-2.claude"
    assert bob.delete("/sources/claude").status_code == bob.post("/sources/claude/check").status_code == 404
    assert len(ann.get("/sources").json()["sources"]) == len(me.get("/sources").json()["sources"]) == 1


def test_volume_names_of_different_people_never_meet():
    of = [(who, agent, name) for who in ("local", "a", "a-claude", "claude", "codex") for agent in ("claude", "codex")
          for name in (None, "a", "a-claude", "claude-a", "claude", "codex")]
    made = {(who, agent, name or agent): sources.login_volume("i", sources.build(kind="subscription", agent=agent, model="m", name=name, tenant=who).supplier)
            for who, agent, name in of}
    # one person's own names could always meet when a login is called like the end of another; here only people count
    by_volume: dict[str, set[str]] = {}
    for (who, _, _), volume in made.items():
        by_volume.setdefault(volume, set()).add(who)
    assert all(len(whose) == 1 for whose in by_volume.values())


def test_a_person_connects_only_a_login_of_their_own(server):
    """A key belongs to the one who runs swarmd: an endpoint of somebody else could be told it."""
    for body in ({"kind": "api", "agent": "claude"}, {"kind": "endpoint", "agent": "codex", "model": "m", "name": "x", "base_url": "http://localhost:11434/v1"},
                 {"kind": "endpoint", "agent": "codex", "model": "m", "name": "x", "base_url": "https://example.com/v1", "key_env": "TEAM_KEY",
                  "input_usd_per_mtok": "0", "output_usd_per_mtok": "0"}):
        r = server(ANN).post("/sources", json=body)
        assert r.status_code == 400 and "login of your own" in r.text


def test_work_names_only_ones_own_logins(server, root):
    login(server())
    login(server(BOB), "codex")
    ann = server(ANN)
    assert "nothing is connected" in begin(ann, root / ANN / "shop").text
    login(ann)
    r = begin(ann, root / ANN / "shop", sources=["codex"])
    assert r.status_code == 400 and "connected: claude" in r.text


def test_a_job_that_names_somebody_elses_login_does_not_run(lab, server, db, root):
    """Even if the API had let it through."""
    bob = server(BOB)
    login(bob)
    job = started(bob, root / BOB / "shop")["job_id"]
    db.execute("UPDATE jobs SET settings = jsonb_set(settings, '{sources,0,supplier}', '\"subscription:claude@ann-1\"') WHERE id = %s", (job,))

    for _ in range(60):
        lab.runner.step()
        lab.runner._wake.wait(0.01)
        lab.runner._wake.clear()
    ran = {db.execute("SELECT job_id FROM attempts WHERE id = %s", (s.attempt_id,)).fetchone()["job_id"] for _, s in lab.plays.specs}
    assert job not in {str(j) for j in ran}
    ended = db.execute("SELECT state, result FROM attempts WHERE job_id = %s", (job,)).fetchall()
    assert ended and all(a["state"] != "running" and "not one of the person" in str(a["result"]) for a in ended)


def test_each_person_works_on_their_own_login_and_network(lab, server, root, db):
    bob, me = server(BOB), server()
    login(bob)
    login(me)
    jobs = {ANN: lab.job, BOB: started(bob, root / BOB / "shop")["job_id"], "local": started(me, None)["job_id"]}
    step_until(lab.runner, lambda: len({job_of(db, s) for _, s in lab.plays.specs}) == 3)
    seen = {job_of(db, s): (s.login_volume, s.network) for _, s in lab.plays.specs}
    i = lab.runner.instance
    assert seen == {jobs[ANN]: (f"swarm-login-{i}-ann-1.claude", "swarm-people"), jobs[BOB]: (f"swarm-login-{i}-bob-2.claude", "swarm-people"),
                    jobs["local"]: (f"swarm-login-{i}-claude", "bridge")}


def job_of(db, spec) -> str:
    return str(db.execute("SELECT job_id FROM attempts WHERE id = %s", (spec.attempt_id,)).fetchone()["job_id"])


def step_until(runner, done, most=300):
    for _ in range(most):
        if done():
            return
        if not runner.step():
            runner._wake.wait(0.02)
            runner._wake.clear()
    raise AssertionError(runner.errors)


def test_a_limit_of_one_person_stops_nobody_else(server, db, home, now, root):  # noqa: F811
    ann, bob = server(ANN), server(BOB)
    login(ann)
    login(bob)
    mine, theirs = started(ann, root / ANN / "shop")["job_id"], started(bob, root / BOB / "shop")["job_id"]
    plays = Sessions(lambda name, n: (b"", LIMITED, 1) if n == 1 else (b"", OK, 0))
    runner = new_runner(home, Clock(now), FakeGrader(), plays, max_parallel=50)
    try:
        step_until(runner, lambda: len({job_of(db, s) for _, s in plays.specs}) == 2)
        step_until(runner, lambda: db.execute("SELECT 1 FROM supplier_throttles").fetchone())
        assert db.execute("SELECT count(*) AS n FROM supplier_throttles").fetchone()["n"] == 1
    finally:
        runner.close()
    assert {job_of(db, s) for _, s in plays.specs} == {mine, theirs}


# ---- turns ----

def test_one_person_cannot_take_every_place(server, db, home, now, root):  # noqa: F811
    gate, ann, bob = threading.Event(), server(ANN), server(BOB)
    login(ann)
    login(bob)
    for n in range(4):
        (root / ANN / f"p{n}").mkdir()
        (root / ANN / f"p{n}" / "a.py").write_text("x = 1\n")
        started(ann, root / ANN / f"p{n}")
    late = started(bob, root / BOB / "shop")["job_id"]
    plays = Sessions(lambda name, n: gate.wait(10) and (b"", OK, 0))
    runner = new_runner(home, Clock(now), FakeGrader(), plays, max_parallel=50)
    runner.config = replace(runner.config, max_per_person=2)
    try:
        for _ in range(20):
            runner.step()
            runner._wake.wait(0.01)
            runner._wake.clear()
        by = [r.tenant for r in runner._sessions.values()]
        assert sorted(by) == [ANN, ANN, BOB]
        assert runner._why_not(1, ANN) and late in {str(r.job_id) for r in runner._sessions.values()}
    finally:
        gate.set()
        runner.close()


def test_the_one_with_least_at_work_is_asked_first(server, db, home, now, root):  # noqa: F811
    """Without any limit for a person: Ann's four projects came first, and there are two places."""
    gate, ann, bob = threading.Event(), server(ANN), server(BOB)
    login(ann)
    login(bob)
    for n in range(4):
        (root / ANN / f"p{n}").mkdir()
        (root / ANN / f"p{n}" / "a.py").write_text("x = 1\n")
        started(ann, root / ANN / f"p{n}")
    started(bob, root / BOB / "shop")
    runner = new_runner(home, Clock(now), FakeGrader(), Sessions(lambda name, n: gate.wait(10) and (b"", OK, 0)), max_parallel=2)
    try:
        step_until(runner, lambda: len(runner._sessions) == 1)
        runner.step()
        runner.step()
        assert sorted(r.tenant for r in runner._sessions.values()) == [ANN, BOB]
    finally:
        gate.set()
        runner.close()


def test_waiting_messages_of_everybody_start(server, db, home, now, root, monkeypatch):  # noqa: F811
    waiting = {}
    for who in (ANN, BOB):
        c = server(who)
        login(c)
        made = started(c, root / who / "shop")
        waiting[who] = c.post(f"/chats/{made['id']}/messages", json={"text": "next"}).json()["message_id"]
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate'")
    driver, real = server.app.state.chat_driver, chats.Chats.start_waiting

    def broken(self, conn):
        if self.tenant == ANN:
            raise ValueError("something of Ann's")
        return real(self, conn)
    monkeypatch.setattr(chats.Chats, "start_waiting", broken)
    assert driver.step(db) == 1                 # Bob's, although Ann's cannot be read
    monkeypatch.setattr(chats.Chats, "start_waiting", real)
    assert driver.step(db) == 1
    whose = db.execute("SELECT j.tenant, m.id FROM chat_messages m JOIN jobs j ON j.id = m.job_id WHERE m.id = ANY(%s::uuid[])", (list(waiting.values()),)).fetchall()
    assert {r["tenant"]: str(r["id"]) for r in whose} == waiting


# ---- files ----

def test_a_project_is_only_in_ones_own_folder(server, root, tmp_path):
    ann = server(ANN)
    login(ann)
    (tmp_path / "mine").mkdir()
    (root / ANN / "way-out").symlink_to(root / BOB / "shop")
    (root / f"{ANN}x").mkdir()
    said = set()
    for bad in (root / BOB / "shop", root / ANN / ".." / BOB / "shop", root / ANN / "way-out", root / ANN, root, tmp_path / "mine", tmp_path / "nothing",
                root / f"{ANN}x", "shop", "~/x", "/etc"):
        r = begin(ann, bad)
        assert r.status_code == 400, (bad, r.text)
        said.add(r.json()["detail"].replace(str(bad), ""))
    assert len(said) == 1                       # not even whether there is such a folder


def test_a_folder_that_became_a_link_is_not_read_again(server, db, root, home):  # noqa: F811
    ann, shop = server(ANN), root / ANN / "shop"
    login(ann)
    made = started(ann, shop)
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate'")
    os.rename(shop, root / ANN / "old")
    shop.symlink_to(root / BOB / "shop")
    r = ann.post(f"/chats/{made['id']}/messages", json={"text": "What is in it?"})
    assert r.status_code == 400 and "not the folder it was" in r.text
    repo = home.resolve() / "chats" / made["id"] / "repo"
    assert "bob" not in subprocess.run(["git", "-C", repo, "log", "-p", "--all"], capture_output=True, text=True, check=True).stdout


@pytest.mark.parametrize("swapped", ["folder", "above"])
def test_a_link_that_appears_while_it_is_read(root, tmp_path, monkeypatch, swapped):
    """The files were listed, and then a folder on the way becomes a link to Bob's."""
    ann = root / ANN / "work"
    (ann / "shop" / "lib").mkdir(parents=True)
    (ann / "shop" / "lib" / "app.py").write_text("mine\n")
    (root / BOB / "lib").mkdir()
    (root / BOB / "lib" / "app.py").write_text("bobs secret\n")
    folder, listed = ann / "shop", chats.choose_files

    def choose(f, room):
        found = listed(f, room)
        gone = folder / "lib" if swapped == "folder" else folder
        os.rename(gone, tmp_path / "away")
        gone.symlink_to(root / BOB / "lib" if swapped == "folder" else root / BOB)
        return found
    monkeypatch.setattr(chats, "choose_files", choose)
    with pytest.raises(chats.ChatError, match="cannot read"):
        chats.make_repo(tmp_path / "repo", folder, shared=True)
    assert not (tmp_path / "repo").exists()


def test_beneath_opens_only_what_is_there(tmp_path):
    top = Path(os.path.realpath(tmp_path)) / "top"
    (top / "a" / "b").mkdir(parents=True)
    (top / "a" / "b" / "f").write_text("deep")
    (top / "f").write_text("top")
    (tmp_path / "out").write_text("no")
    (top / "l").symlink_to(tmp_path / "out")
    (top / "d").symlink_to(top / "a")
    for from_top in (False, True):
        with people.beneath(top, from_top=from_top) as t:
            for name, text in (("a/b/f", b"deep"), ("f", b"top"), ("a/b/f", b"deep")):
                with open(t.open(name), "rb") as f:
                    assert f.read() == text
            assert t.link("l") == str(tmp_path / "out")
            for bad in ("l", "d/b/f", "../out", "a/../../out", "/etc/hosts", "", "a/", "a/b/none"):
                with pytest.raises(OSError):
                    t.open(bad)
    (tmp_path / "way").symlink_to(top)
    with pytest.raises(OSError):
        people.Beneath(Path(os.path.realpath(tmp_path)) / "way", from_top=True)


def test_a_repository_cannot_make_git_run_something(tmp_path):
    """A promised object that is missing would be fetched, by a command from the repository's own settings."""
    repo, ran = tmp_path / "r", tmp_path / "ran"
    repo.mkdir()

    def git(*a):
        subprocess.run(["git", "-C", repo, "-c", "user.name=a", "-c", "user.email=a@b", *a], check=True, capture_output=True)
    git("init", "-q")
    (repo / "d").mkdir()
    (repo / "d" / "f").write_text("x")
    git("add", ".")
    git("commit", "-qm", "x")
    tree = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD:d"], check=True, capture_output=True, text=True).stdout.strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    for k, v in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "evil"), ("remote.evil.promisor", "true"),
                 ("remote.evil.url", f"ext::sh -c touch% {ran}"), ("protocol.ext.allow", "always")):
        git("config", k, v)
    subprocess.run(["git", "-C", repo, "ls-tree", "-r", "HEAD"], capture_output=True)
    assert ran.exists()                         # so it does work, without our settings
    ran.unlink()
    chats.gate._git(repo, "ls-tree", "-r", "HEAD", check=False)
    chats.gate._git(repo, "ls-tree", "-r", "HEAD", check=False, env={"GIT_NO_LAZY_FETCH": "0"})       # an older git
    assert not ran.exists()


# ---- alone, as before ----

def test_a_database_from_before_keeps_its_logins(db):
    db.execute("ALTER TABLE sources DROP CONSTRAINT sources_pkey")
    db.execute("ALTER TABLE sources DROP COLUMN tenant")
    db.execute("ALTER TABLE sources ADD PRIMARY KEY (name)")
    db.execute("INSERT INTO sources (name, kind, agent, supplier, model) VALUES ('claude', 'subscription', 'claude', 'subscription:claude', 'm')")
    apply_schema(db)
    apply_schema(db)
    [s] = sources.list_all(db)
    assert (s.name, s.tenant, sources.login_volume("i", s.supplier)) == ("claude", "local", "swarm-login-i-claude")
    sources.save(db, sources.build(kind="subscription", agent="claude", model="m", tenant=ANN))
    assert len(sources.list_all(db)) == len(sources.list_all(db, ANN)) == 1


def test_options():
    off = daemon.options_from_env({})
    assert off.people is None and off.max_per_person is None
    on = daemon.options_from_env({"SWARM_PEOPLE": "/srv/people", "SWARM_MAX_PER_PERSON": "2"})
    assert (on.people, on.max_per_person) == (Path("/srv/people"), 2)
    with pytest.raises(ValueError):
        daemon.options_from_env({"SWARM_PEOPLE": "people"})
