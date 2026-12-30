"""The decision card: what a round's result does of what was asked, from rows as the grader and the orchestrator write them
(no containers here)."""
from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from psycopg.types.json import Jsonb

from swarm import card, chats, jobs, store, team
from swarm.objects import ObjectStore
from swarm.scheduler import dispatch
from swarm.tasks import load_task
from swarm.views import BaselineRecord
from tests.task_factory import git, make_repo
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_chats import new_chat, patch_for, src  # noqa: F401 - fixture

SHOT = card.PNG + b"pixels"
GATE = {"changes": [{"status": "M", "path": "chessapp/engine.py", "mode": "100644"}, {"status": "A", "path": "a.py", "mode": "100644"}], "reason": None}
TESTS = {"tested": True, "executed": 30, "failures": 0, "errors": 0, "skipped": 0, "expected": 30, "reason": None, "failed_ids": ["SECRET-TEST"]}
PASS = {"gate": GATE, "build": {"exit_code": 0, "reason": None}, "visible": TESTS}


def says(state, why="", **more) -> dict:
    return {"proof": {"requirements": {"1": {"state": state, "why": why}}, **more}}


class Round:
    """One message, whose turns, evidence and end a test writes itself."""

    def __init__(self, client, db, home, now, sent):  # noqa: F811
        self.client, self.db, self.now, self.objects = client, db, now, ObjectStore(home / "objects")
        self.chat, self.job, self.id = sent["id"], sent["job_id"], UUID(sent["job_id"])
        self.repo, self.digest = home.resolve() / "chats" / sent["id"] / "repo", None
        store.record_baseline(db, self.id, BaselineRecord(True, 0.1, 0))

    def asks(self, *asked, assumed=()) -> None:
        for n, (words, proof, state, why) in enumerate(asked, 1):
            self.db.execute("INSERT INTO requirements (job_id, number, words, proof, state, why) VALUES (%s, %s, %s, %s, %s, %s)", (self.id, n, words, proof, state, why))
        self.db.execute("UPDATE jobs SET plan = %s WHERE id = %s", (Jsonb({"assumed": list(assumed), "interfaces": [], "owners": []}), self.id))
        self.turn("route")

    def turn(self, role="work", patch=None, told=None, done=True, agent=None, **result):
        t = jobs.add_task(self.db, self.id, "explore", source="claude-api", role=role, wave=1, agent_id=agent)
        self.db.execute("UPDATE tasks SET told = %s, kind = %s WHERE id = %s", (Jsonb(told or {}), "merge" if role == "merge" else "explore", t))
        a = dispatch(self.db, t, "anthropic", 1_000, self.now)
        digest = self.objects.put(patch) if patch else None
        if digest:
            store.put_artifact(self.db, self.id, digest, "patch", [], a.attempt_id)
        if done:
            store.finish_session(self.db, a.attempt_id, a.epoch, None, digest, None, {"ended_by": "completed", "cli_ok": True, "summary": "Did it."} | result, self.now)
        return a.attempt_id, digest

    def ends(self, outcome="accepted", verdict="pass", metrics=None, reason=None, patch={"a.py": "x = 1\n"}, **result):
        if patch:
            _, self.digest = self.turn(patch=patch_for(self.repo, patch), **result)
            store.record_evidence(self.db, self.id, self.digest, "screen", verdict or "pass", PASS, "ev")
            store.set_state(self.db, self.id, "open", "grading")
            store.open_grade_task(self.db, self.id, self.digest)
            if verdict:
                store.record_evidence(self.db, self.id, self.digest, "final", verdict, PASS | (metrics or {}), "ev")
        self.db.execute("UPDATE attempts SET state = 'lost' WHERE job_id = %s AND state = 'running'", (self.id,))
        self.db.execute("UPDATE jobs SET state = 'closed', outcome = %s, outcome_reason = %s WHERE id = %s", (outcome, reason or verdict, self.id))

    @property
    def detail(self) -> dict:
        r = self.client.get(f"/jobs/{self.job}/detail")
        assert r.status_code == 200, r.text
        return r.json()

    @property
    def card(self) -> dict | None:
        return self.detail["card"]

    def next(self, text="And now?") -> "Round":
        r = self.client.post(f"/chats/{self.chat}/messages", json={"text": text})
        assert r.status_code == 200, r.text
        return Round(self.client, self.db, self.objects.root.parent, self.now, r.json())


@pytest.fixture
def folder(tmp_path):
    make_repo(tmp_path / "shop", {"app.py": "x = 1\n"})
    return tmp_path / "shop"


@pytest.fixture
def round_(client, db, home, now, src, folder):  # noqa: F811
    return Round(client, db, home, now, new_chat(client, "Show the likely moves", folder=str(folder)).json())


def test_every_line_comes_from_what_is_stored(round_):
    round_.asks(("show the likely moves", "test", "proven", ""), ("good looking", "look", "open", ""), assumed=["three moves are enough", 3, " "])
    round_.turn("check", risks=["slow on small computers", {"not": "text"}])
    shot = round_.objects.put(SHOT)
    store.put_artifact(round_.db, round_.id, shot, "shot", [], None)
    round_.ends(metrics={
        "environment": {"key": "k", "ok": True, "reason": None}, "app": {"started": True, "url": "http://localhost:8000", "tail": ""},
        "checks": {"list": [{"name": "npm run build", "ok": True, "before": True, "changed_by_patch": False, "tail": "SECRET"}]},
        "proof": {"requirements": {"1": {"state": "proven", "why": ""}, "2": {"state": "unproven", "why": ""}}, "shots": {"2": shot, "1": "f" * 64}}}, left_out=2237)
    d = round_.detail
    assert d["card"] == {
        "tag": "unproven", "changed": {"files": 2, "paths": ["chessapp/engine.py", "a.py"]},
        "requirements": [{"n": 1, "words": "show the likely moves", "proof": "test", "expect": "", "state": "proven", "why": ""},
                         {"n": 2, "words": "good looking", "proof": "look", "expect": "", "state": "unproven", "why": "only you can tell"}],
        "assumed": ["three moves are enough"], "risks": ["slow on small computers"], "known": 0,
        "checks": [{"name": "npm run build", "ok": True, "text": "ok"}, {"name": "tests", "ok": True, "text": "30 pass"}, {"name": "app", "ok": True, "text": "starts"}],
        "shots": [{"n": 2, "digest": shot}], "left_out": 2237}
    assert "SECRET" not in str(d["card"])


@pytest.mark.parametrize("state, verdict, metrics, tag", [
    ("proven", "pass", {}, "proven"), ("unproven", "pass", {}, "unproven"), ("failed", "rejected:proof", {}, "failed"),
    ("open", "pass", says("proven"), "proven"), ("open", "pass", {}, "unproven"), ("open", "rejected:proof", says("failed"), "failed"),
    ("proven", "inconclusive", {}, "unproven"), ("proven", "rejected:correctness", {}, "failed"), ("proven", None, {}, "ungraded"),
    ("failed", None, {}, "failed"), ("proven", "baseline_failed", {}, "ungraded"), (None, "pass", {}, "unproven"), (None, "inconclusive", {}, "unproven"),
])
def test_the_tag(round_, state, verdict, metrics, tag):
    if state:
        round_.asks(("show the likely moves", "test", state, ""))
    round_.ends(verdict=verdict, metrics=metrics)
    assert round_.card["tag"] == tag and card.failed(round_.db, round_.id) == (tag == "failed" and verdict is not None)


def test_no_card_while_it_runs_or_if_nothing_changed(round_):
    round_.asks(("show the likely moves", "test", "open", ""))
    assert round_.card is None
    round_.ends("no_candidate", None, patch=None, reason="answered")
    assert round_.card is None


def test_what_a_later_round_does_to_an_earlier_card(round_):
    round_.asks(("one", "test", "unproven", "it changed its answer"), ("two", "test", "proven", ""), ("three", "test", "proven", ""), ("four", "test", "unproven", ""))
    round_.ends(metrics={"proof": {"requirements": {"1": {"state": "unproven", "why": "x"}, "2": {"state": "unproven", "why": "x"}, "3": {"state": "failed", "why": "not met"}}}})
    later = round_.next()
    round_.db.execute("UPDATE requirements SET settled_by = %s WHERE number > 1 AND job_id = %s", (later.id, round_.id))
    assert [(r["state"], r["why"]) for r in round_.card["requirements"]] == [
        ("unproven", "it changed its answer"), ("proven", "a later message settled it"), ("failed", "not met"), ("unproven", "a later message took it up")]


def test_what_failed_is_told_apart_from_what_was_expected(round_):
    """`why` of a failed one is what should be there: "Failed: make a shop (it works)" says the opposite."""
    round_.asks(("make a shop", "test", "failed", "it works"), ("sell", "test", "failed", "sell"), ("pay", "test", "failed", "something else"))
    round_.db.execute("UPDATE requirements SET expect = 'it works' WHERE number = 1 AND job_id = %s", (round_.id,))
    round_.ends("rejected", "rejected:proof")
    assert [r["why"] for r in round_.card["requirements"]] == ["expected: it works", "", "something else"]


@pytest.mark.parametrize("metrics, verdict, want", [
    ({"visible": TESTS | {"failures": 2, "reason": "2 failed, as in the original code"}}, "inconclusive", ("tests", None, "2 of 30 fail, as before")),
    ({"visible": TESTS | {"failures": 2, "reason": "2 failed, 0 errors"}}, "rejected:correctness", ("tests", False, "2 of 30 fail")),
    ({"visible": TESTS | {"executed": 3, "reason": "runs 3 tests, the original code runs 30"}}, "rejected:correctness", ("tests", False, "runs 3 tests, the original code runs 30")),
    ({"visible": {"tested": False, "reason": "timed out"}}, "rejected:correctness", ("tests", False, "timed out")),
    ({"visible": {"tested": False, "reason": "the project's tests cannot run here"}}, "pass", ("tests", None, "cannot run here")),
    ({"visible": {"tested": False, "executed": 0, "reason": None}}, "pass", ("tests", None, "none to run")),
    ({"gate": GATE | {"reason": "file mode 160000 not allowed for 'x'"}}, "rejected:gate", ("rules", False, "file mode 160000 not allowed for 'x'")),
    ({"build": {"exit_code": 1, "reason": None}}, "rejected:build", ("build", False, "fails")),
    ({"app": {"started": False}}, "pass", ("app", False, "does not start")),
    ({"environment": {"ok": False, "reason": "no network"}}, "pass", ("packages", None, "could not be installed: no network")),
    ({"checks": {"list": [{"name": "npm test", "ok": False, "before": False, "changed_by_patch": False}]}}, "pass", ("npm test", None, "fails, as before")),
    ({"checks": {"list": [{"name": "npm test", "ok": False, "before": True, "changed_by_patch": False, "lacking": True}]}}, "inconclusive",
     ("npm test", None, "fails: packages are missing here")),
    ({"visible": TESTS | {"failures": 2, "reason": "2 failed, 0 errors: packages are missing here", "lacking": True}}, "inconclusive",
     ("tests", None, "2 failed, 0 errors: packages are missing here")),
    ({"app": {"started": False, "before": True, "lacking": True}}, "inconclusive", ("app", None, "does not start: packages are missing here")),
    ({"checks": {"list": [{"name": "npm test", "ok": False, "before": True, "changed_by_patch": False}]}}, "rejected:build", ("npm test", False, "fails")),
    ({"checks": {"list": [{"name": "npm test", "ok": True, "before": True, "changed_by_patch": True}]}}, "pass", ("npm test", None, "ok, but this result changed the command itself")),
])
def test_what_the_checks_say(round_, metrics, verdict, want):
    round_.ends(verdict=verdict, metrics=metrics)
    assert want in [(c["name"], c["ok"], c["text"]) for c in round_.card["checks"]]


def test_a_picture_is_only_ever_a_picture_of_that_job(round_, make_client):  # noqa: F811
    shot, other, page = (round_.objects.put(x) for x in (SHOT, SHOT + b"!", b"<script>alert(1)</script>"))
    for digest in (shot, page):
        store.put_artifact(round_.db, round_.id, digest, "shot", [], None)
    round_.ends()
    get = lambda digest, c=round_.client, job=round_.job: c.get(f"/jobs/{job}/shots/{digest}")  # noqa: E731
    r = get(shot)
    assert (r.status_code, r.content, r.headers["content-type"], r.headers["x-content-type-options"]) == (200, SHOT, "image/png", "nosniff")
    assert "sandbox" in r.headers["content-security-policy"]
    for digest in (other, page, round_.digest, "nope", "0" * 64):           # another object, no picture, a patch, nothing
        assert get(digest).status_code == 404, digest
    assert round_.client.get(f"/jobs/{round_.job}/patches/{shot}").status_code == 404
    assert get(shot, job=str(uuid4())).status_code == 404 and get(shot, make_client(authed=False)).status_code == 401


# ---- what the next round starts from ----

def base(r: Round) -> set[str]:
    commit = load_task(Path(jobs.get_job(r.db, r.id)["task_path"])).base_commit
    return set(git(r.repo, "ls-tree", "-r", "--name-only", commit).splitlines())


@pytest.mark.parametrize("outcome, verdict, state, kept, words", [
    ("accepted", "pass", "unproven", True, "is part of the files"), ("inconclusive", "inconclusive", "unproven", True, "fail as they did before"),
    ("rejected", "rejected:proof", "failed", False, "failed its checks"), ("inconclusive", "inconclusive", "failed", False, "failed its checks"),
    ("inconclusive", None, "open", True, "not checked to the end")])
def test_a_failed_result_is_not_what_the_next_round_starts_from(round_, outcome, verdict, state, kept, words):
    round_.asks(("show the likely moves", "test", state, ""))
    round_.ends(outcome, verdict, reason=verdict or "deadline_passed")
    assert words in chats.rounds(round_.db, UUID(round_.chat))[0]["ended"]
    assert ("a.py" in base(round_.next())) == kept


def test_a_failed_result_that_the_person_took_is_their_change(round_, folder):
    round_.ends("rejected", "rejected:correctness")
    (folder / "a.py").write_text("x = 1\n")
    assert round_.client.post(f"/chats/{round_.chat}/folder").json() == {"looked": True}
    two = round_.next()
    assert "a.py" in base(two)
    facts = round_.client.get(f"/chats/{round_.chat}").json()["messages"][-1]["facts"]
    assert facts["ahead"] is False
    two.ends("rejected", "rejected:correctness", patch={"b.py": "y = 1\n"})
    (folder / "a.py").unlink()                  # and took back
    assert "a.py" not in base(two.next())


# ---- turns that are no agent's ----

def test_what_code_saw_is_told_apart_from_what_a_checker_thinks(round_):
    round_.asks(("show the likely moves", "test", "proven", ""))
    turn, _ = round_.turn("check", risks=["slow", "It was cut off."])
    round_.db.execute("UPDATE attempts SET result = result || '{\"limits\": [\"It was cut off.\"]}' WHERE id = %s", (turn,))
    round_.ends(metrics={})
    assert (round_.detail["card"]["risks"], round_.detail["card"]["known"]) == (["It was cut off.", "slow"], 1)


def test_the_proof_writer_and_the_checker_have_names_but_are_no_agents(round_, client, now):  # noqa: F811
    db, flint = round_.db, team.add(round_.db, UUID(round_.chat), team.WORKER, "claude-api", "claude")
    proof, _ = round_.turn("proof", patch=b"thrown away")
    round_.turn(agent=flint.id)
    joined, _ = round_.turn("merge", patch=b"both parts")
    checker, _ = round_.turn("check", risks=["slow"], done=False)
    d = round_.detail
    assert [(a["name"], a["agent_id"], a["kind"], bool(a["patch_digest"])) for a in d["attempts"]] == [
        ("Proof writer", None, "explore", False), ("Flint", str(flint.id), "explore", False), ("Put together", None, "merge", True), ("Checker", None, "explore", False)]
    [s] = client.get("/world").json()["swarms"]
    assert [a["name"] for a in s["agents"]] == ["Proof writer", "Flint", "Put together", "Checker"] and s["rounds"][0]["agents"] == [str(flint.id)]
    assert next(j for j in client.get("/jobs").json()["jobs"])["sessions"] == 1
    assert [(m["kind"], m["from"], m["text"]) for m in d["messages"] if str(proof) in (m["from"], m["to"])] == [
        ("task", None, "write a test for each thing that was asked"), ("done", str(proof), "tests for what was asked")]
    assert client.get(f"/jobs/{round_.job}").json()["running_sessions"] == 1
    for i, name in ((proof, "Proof writer"), (checker, "Checker"), (joined, "Put together")):
        page = client.get(f"/agents/{i}").json()
        assert (page["name"], page["project"], page["can_talk"], page["turns"][0]["patch_digest"] is None) == (name, "shop", False, name != "Put together")
    round_.ends()
    later = round_.next()                       # those of earlier rounds do not pile up
    later.turn("proof", done=False)
    [s] = client.get("/world").json()["swarms"]
    assert [a["name"] for a in s["agents"]].count("Proof writer") == 1 and "Checker" not in [a["name"] for a in s["agents"]]


def test_why_a_result_did_not_pass_says_nothing_of_the_proof(round_):
    round_.ends("rejected", "rejected:proof", says("failed", "not met"))
    assert [m["text"] for m in round_.detail["messages"] if m["kind"] == "check"] == ["does not do everything that was asked"]
